"""Ремонт fMP4-сегментів HLS, які ffmpeg нарізає з HEVC/H.264 «копією» без перекодування.

Проблема: у частини сегментів один із кадрів після ключового (CRA) має РІВНО той самий PTS, що й ключовий кадр.
Chrome (MSE) відкидає весь такий сегмент (~10 с), hls.js перескакує «дірку», а в кімнаті «Разом» цей перескік
іде всім як перемотка. Лікування: для кожного не першого дубля збільшуємо composition offset у trun на +1 тік.
Розмір файлу не змінюється, змінюються лише 4 байти на кадр. Лише stdlib.

Одноразовий прохід по бібліотеці:
    python kino_fmp4.py --dry-run /srv/kino/library/k*/*     # лише порахувати
    python kino_fmp4.py /srv/kino/library/k*/*               # виправити
"""
from __future__ import annotations

import glob
import os
import shutil
import struct
import sys


def _boxes(b, off: int, end: int):
    """Перелік box-ів на рівні [off, end): (тип, початок, початок тіла, кінець). Битий розмір — зупиняємось."""
    while off + 8 <= end:
        size, typ = struct.unpack(">I4s", b[off:off + 8])
        hdr = 8
        if size == 1:
            if off + 16 > end:
                return
            size = struct.unpack(">Q", b[off + 8:off + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - off
        if size < hdr or off + size > end:
            return
        yield typ.decode("latin1"), off, off + hdr, off + size
        off += size


def _find(b, path: list[str], off: int = 0, end: int | None = None) -> list[tuple[int, int, int]]:
    """Усі box-и за шляхом вкладення: [(початок, початок тіла, кінець)]."""
    end = len(b) if end is None else end
    out = []
    for typ, s, body, e in _boxes(b, off, end):
        if typ == path[0]:
            if len(path) == 1:
                out.append((s, body, e))
            else:
                out += _find(b, path[1:], body, e)
    return out


def timescale(init: bytes) -> int:
    """Timescale першої доріжки з init-сегмента (mdhd); 0, якщо не знайшли."""
    hit = _find(init, ["moov", "trak", "mdia", "mdhd"])
    if not hit:
        return 0
    body = hit[0][1]
    ver = init[body]
    o = body + (20 if ver == 1 else 12)
    return struct.unpack(">I", init[o:o + 4])[0]


def _fix_traf(seg: bytearray, traf_b: int, traf_e: int, report: list, ts: int) -> None:
    tfhd = _find(seg, ["tfhd"], traf_b, traf_e)
    tfdt = _find(seg, ["tfdt"], traf_b, traf_e)
    if not tfhd or not tfdt:
        return
    fl = struct.unpack(">I", seg[tfhd[0][1]:tfhd[0][1] + 4])[0] & 0xFFFFFF
    p = tfhd[0][1] + 8                                  # version/flags + track_id
    if fl & 1:
        p += 8                                          # base_data_offset
    if fl & 2:
        p += 4                                          # sample_description_index
    def_dur = struct.unpack(">I", seg[p:p + 4])[0] if fl & 8 else 0
    have_def = bool(fl & 8)
    ver = seg[tfdt[0][1]]
    base = struct.unpack(">Q" if ver == 1 else ">I", seg[tfdt[0][1] + 4:tfdt[0][1] + (12 if ver == 1 else 8)])[0]
    dts = base
    seen: dict[int, int] = {}                           # pts -> номер кадра (на весь traf, trun-ів може бути кілька)
    k = 0
    for _tr_s, tr_b, tr_e in _find(seg, ["trun"], traf_b, traf_e):
        vf = struct.unpack(">I", seg[tr_b:tr_b + 4])[0]
        tver, tfl = vf >> 24, vf & 0xFFFFFF
        n = struct.unpack(">I", seg[tr_b + 4:tr_b + 8])[0]
        p = tr_b + 8
        if tfl & 1:
            p += 4                                      # data_offset
        if tfl & 4:
            p += 4                                      # first_sample_flags
        per = 4 * sum(1 for m in (0x100, 0x200, 0x400, 0x800) if tfl & m)     # байт на кадр
        if not (tfl & 0x100 or have_def):               # тривалість кадру ніде не задана — dts не порахувати, не чіпаємо traf
            return
        if not tfl & 0x800 or p + per * n > tr_e:       # без composition offset або обрізаний trun — не чіпаємо
            dts += def_dur * n                          # але dts проганяємо далі, щоб наступні trun мали правильний
            continue
        for _i in range(n):
            q, dur = p, def_dur
            if tfl & 0x100:
                dur = struct.unpack(">I", seg[q:q + 4])[0]
                q += 4
            if tfl & 0x200:
                q += 4
            if tfl & 0x400:
                q += 4
            cto = struct.unpack(">i" if tver else ">I", seg[q:q + 4])[0]
            pts = dts + cto
            if pts in seen:
                # дубль: зсуваємо не-перший кадр (у порядку декодування він не ключовий), поки PTS не стане унікальним
                newc = cto + 1
                while dts + newc in seen:
                    newc += 1
                if tver == 0 and newc > 0xFFFFFFFF:
                    newc = cto
                else:
                    struct.pack_into(">i" if tver else ">I", seg, q, newc)
                    report.append((k, round(pts / ts, 4) if ts else pts, round((dts + newc) / ts, 4) if ts else dts + newc))
                    seen[dts + newc] = k
            else:
                seen[pts] = k
            dts += dur
            p = q + 4
            k += 1


def fix(init: bytes, seg: bytes) -> tuple[bytes, list, int]:
    """(виправлений сегмент, звіт [(кадр, старий pts с, новий pts с)], timescale).
    Будь-який збій розбору або нестандартний box — повертаємо сегмент без змін і порожній звіт."""
    try:
        ts = timescale(init)
        buf = bytearray(seg)
        report: list = []
        for _s, moof_b, moof_e in _find(buf, ["moof"]):
            for _ts_, traf_b, traf_e in _find(buf, ["traf"], moof_b, moof_e):
                _fix_traf(buf, traf_b, traf_e, report, ts)
        if not report:
            return bytes(seg), [], ts
        return bytes(buf), report, ts
    except (struct.error, IndexError, ValueError, OverflowError):
        return bytes(seg), [], 0


def _read(path: str) -> bytes:
    with open(path, "rb") as f:                         # читаємо файл повністю, не лише початок
        return f.read()


def fix_dir(d: str, dry_run: bool = False) -> int:
    """Проходить s0_*.m4s у каталозі серії (з init_0.mp4). Повертає кількість сегментів із дублями
    (при dry_run нічого не пише). Запис через tmp + os.replace — читач ніколи не бачить половину файлу."""
    init_path = next((p for p in (os.path.join(d, "init_0.mp4"), os.path.join(d, "init.mp4")) if os.path.isfile(p)), None)
    if not init_path:
        return 0
    init = _read(init_path)
    fixed = 0
    g = glob.escape(d)
    paths = sorted(set(glob.glob(os.path.join(g, "s0_*.m4s")) +                       # відео з аудіо-доріжками (s1_* — звук, не чіпаємо)
                       [x for x in glob.glob(os.path.join(g, "s[0-9]*.m4s")) if "_" not in os.path.basename(x)]))   # відео без звуку: sN.m4s
    for path in paths:
        tmp = path + ".fix.tmp"
        try:
            seg = _read(path)
            out, report, _ts = fix(init, seg)
            if not report:
                continue
            if not dry_run:
                if len(out) != len(seg):                 # розмір мусить лишитись той самий
                    continue
                st = os.stat(path)
                with open(tmp, "wb") as f:
                    f.write(out)
                shutil.copymode(path, tmp)               # режим і власник — як в оригіналу (на Linux від root)
                try:
                    os.chown(tmp, st.st_uid, st.st_gid)
                except (AttributeError, OSError):
                    pass
                os.replace(tmp, path)
            fixed += 1
        except OSError as e:
            print(f"помилка {path}: {e}", file=sys.stderr, flush=True)
        finally:
            try:
                os.unlink(tmp)                           # лишився тільки при збої (після replace файлу вже нема)
            except OSError:
                pass
    return fixed


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    dirs = [a for a in argv if not a.startswith("--")]
    total = 0
    for d in dirs:
        if not os.path.isdir(d):
            continue
        n = fix_dir(d, dry_run=dry)
        if n:
            print(f"{d}: {'знайдено' if dry else 'виправлено'} {n}", flush=True)
        total += n
    print(f"разом {'з дублями' if dry else 'виправлено'}: {total}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
