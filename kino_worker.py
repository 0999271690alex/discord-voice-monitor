"""Кіно-воркер: живе в контейнері kino (CT 102) поруч із qBittorrent і робить важку роботу з файлами.

- перевіряє скачане (ffprobe): роздільність, кодек, доріжки звуку й субтитрів;
- 4K (ширше за 2560) — відмовляє;
- перепаковує у HLS для браузера: відео КОПІЮЄТЬСЯ без перестискання, звук → AAC стерео
  (кожна доріжка окремо, щоб у плеєрі можна було вибрати мову), текстові субтитри → WebVTT;
- шукає заставку серіалу (однаковий звук на початку серій), щоб її можна було пропустити;
- готує кожен файл на SSD і переносить у бібліотеку вже готовим (HDD не читає й не пише водночас);
- видаляє готові фільми, рахує місце.

Лише стандартна бібліотека + ffmpeg. Слухає локальну мережу, кожен запит — з токеном (KINO_WORKER_TOKEN).
Одночасно обробляє один фільм (процесор слабкий), решта чекає в черзі.

    KINO_WORKER_TOKEN=... python3 kino_worker.py
"""
from __future__ import annotations

import base64
import html
import json
import os
import queue
import re
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.getenv("KINO_ROOT", "/srv/kino")
DOWNLOADS = os.path.join(ROOT, "downloads")
LIBRARY = os.path.join(ROOT, "library")
SSD = os.getenv("KINO_SSD", "/srv/ssd")     # окремий SSD-том; не змонтований — пишемо одразу в бібліотеку
STAGE = os.path.join(SSD, "stage")
STAGE_RESERVE = 5 * 2**30                   # понад найбільший очікуваний вихід на SSD має лишатись стільки
STAGE_FLOOR = 256 * 2**20                   # після підготовки лишилось менше — SSD закінчився, вихід міг обрізатись
TOKEN = os.getenv("KINO_WORKER_TOKEN", "")
BIND = os.getenv("KINO_WORKER_BIND", "0.0.0.0")
PORT = int(os.getenv("KINO_WORKER_PORT", "8090"))
MAX_WIDTH = 2560                 # до 2K (1440p); 4K не беремо
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg"}
TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
LANG_NAMES = {"ukr": "Українська", "uk": "Українська", "eng": "English", "en": "English", "rus": "Російська",
              "ru": "Російська", "pol": "Polski", "jpn": "日本語", "fre": "Français", "ger": "Deutsch"}

jobs: dict[str, dict] = {}          # id → стан
work: "queue.Queue[tuple[str, list[str] | None, dict | None]]" = queue.Queue()   # (id, файли, стан із jobs)
CURRENT: list[str] = []            # id, над яким зараз працює потік worker()
BIG: set[str] = set()              # записи, для яких 4K дозволили свідомо (автороздача → «хочу глянути»)
MOVING = threading.Event()         # перенесення з SSD: ffmpeg не працює, але перезапуск зіпсував би роботу
lock = threading.Lock()


class Cancelled(Exception):
    """Запис видалили (/delete), поки він був у роботі."""


def check_cancel(st: dict) -> None:
    if st.get("cancel"):
        raise Cancelled()


SUBS_JOB: list[dict] = []          # st фільму, чиї субтитри зараз витягуються (щоб /delete зупинив ffmpeg)


def run_subtitle_ffmpeg(cmd: list[str], timeout: int):
    """Як subprocess.run, але видалення запису вбиває ffmpeg одразу (→ Cancelled). Без SUBS_JOB скасовувати нема чого."""
    if not SUBS_JOB:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    st = SUBS_JOB[0]
    check_cancel(st)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    deadline = time.monotonic() + timeout
    try:
        while True:
            check_cancel(st)
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                out, err = p.communicate(timeout=min(1.0, left))     # повторний виклик не губить уже прочитане
                return subprocess.CompletedProcess(cmd, p.returncode, out, err)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate()


def remove_files(paths: list[str]) -> None:
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def extract_subtitle(cmd: list[str], destination: str | list[str], timeout: int, tries: int = 2):
    """Повторюємо лише таймаут; після останньої невдачі — TimeoutExpired. destination — один файл або кілька."""
    for attempt in range(tries):
        try:
            return run_subtitle_ffmpeg(cmd, timeout * (attempt + 1))
        except subprocess.TimeoutExpired:
            remove_files([destination] if isinstance(destination, str) else destination)
            if attempt + 1 == tries:
                raise
            print("kino worker: таймаут витягування субтитрів, повторюю один раз", flush=True)


def extract_together(src: str, tracks: list[dict], vtts: list[str]) -> bool:
    """Усі доріжки субтитрів за одне читання файлу. False — не вийшло: витягати по одній."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src]
    for s, vtt in zip(tracks, vtts):
        cmd += ["-map", f"0:{s['index']}", vtt]
    try:                                 # одна спроба з лімітом повторної: повільний диск; далі все одно по одній
        r = extract_subtitle(cmd, vtts, 3600, 1)
    except subprocess.TimeoutExpired:
        print("kino worker: субтитри разом — таймаут, витягую по одній", flush=True)
        return False
    if r.returncode:
        remove_files(vtts)
        print(f"kino worker: субтитри разом не вийшли, витягую по одній: {(r.stderr or '').strip()[-300:]}", flush=True)
        return False
    return True


def safe_join(base: str, rel: str) -> str:
    """Шлях усередині base (без ../ і абсолютних шляхів)."""
    p = os.path.realpath(os.path.join(base, ondisk(base, rel)))
    if not (p == os.path.realpath(base) or p.startswith(os.path.realpath(base) + os.sep)):
        raise ValueError("шлях поза теками кіно")
    return p


def ondisk(base: str, rel: str) -> str:
    """qBittorrent під LANG=C пише на диск кирилицю точками («[Далі Буде]» → «[.... ....]»), а в списку файлів
    торента лишається справжня назва. Якщо шляху нема — шукаємо той самий, де кожен не-ASCII символ = «.»."""
    if os.path.exists(os.path.join(base, rel)):
        return rel
    cur, out = base, []
    for part in rel.replace("\\", "/").split("/"):
        cand = re.sub(r"[^\x00-\x7f]", ".", part)
        for name in (part, cand):
            if name and os.path.exists(os.path.join(cur, name)):
                part = name
                break
        out.append(part)
        cur = os.path.join(cur, part)
    return "/".join(out)


def safe_id(i: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i or ""):
        raise ValueError("поганий id")
    return i


def probe(path: str) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                         capture_output=True, text=True, timeout=120)
    if out.returncode:
        raise RuntimeError("ffprobe: " + out.stderr.strip()[-300:])
    d = json.loads(out.stdout)
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    if not v:
        raise RuntimeError("у файлі немає відео")
    audio, subs = [], []
    for s in d.get("streams", []):
        tags = s.get("tags") or {}
        lang = (tags.get("language") or "und").lower()
        title = tags.get("title") or ""
        if s.get("codec_type") == "audio":
            audio.append({"index": s["index"], "codec": s.get("codec_name"), "lang": lang, "title": title,
                          "channels": s.get("channels"), "default": bool((s.get("disposition") or {}).get("default")),
                          "profile": s.get("profile") or "", "br": int(s.get("bit_rate") or 0)})
        elif s.get("codec_type") == "subtitle":
            subs.append({"index": s["index"], "codec": s.get("codec_name"), "lang": lang, "title": title,
                         "text": s.get("codec_name") in TEXT_SUBS})
    hdr = (v.get("color_transfer") in ("smpte2084", "arib-std-b67"))
    fmt = d.get("format") or {}
    try:
        a_, b_ = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1").split("/")
        fps = round(int(a_) / int(b_), 3) if int(b_) else 0
    except ValueError:
        fps = 0
    bits = int(v.get("bits_per_raw_sample") or 0) or (10 if "10" in (v.get("pix_fmt") or "") else 8)
    dv = any((x.get("side_data_type") or "").startswith("DOVI") for x in v.get("side_data_list") or [])
    return {"width": v.get("width") or 0, "height": v.get("height") or 0, "vcodec": v.get("codec_name"),
            "hdr": hdr, "duration": float(fmt.get("duration") or 0), "audio": audio, "subs": subs,
            "fps": fps, "bits": bits, "dv": dv, "hlg": v.get("color_transfer") == "arib-std-b67",
            "vprofile": v.get("profile") or "", "vbr": int(v.get("bit_rate") or 0),
            "br": int(fmt.get("bit_rate") or 0), "size": int(fmt.get("size") or 0)}


def label(t: dict, n: int) -> str:
    name = LANG_NAMES.get(t["lang"], t["lang"] if t["lang"] != "und" else f"Доріжка {n}")
    return (name + (f" · {t['title']}" if t["title"] else ""))[:60]


def run_ffmpeg(cmd: list[str], dur: float, st: dict, base: float, share: float, transcode: bool = False) -> None:
    """ffmpeg з прогресом у st['pct'] (base..base+share).
    stderr іде у тимчасовий файл (повний пайп на 64 КБ підвішував би ffmpeg, а з ним і воркер), а сторож
    вбиває ffmpeg, якщо прогрес стоїть (STALL) або вичерпано загальний ліміт часу. Для перекодування
    (AV1/VP9/MPEG-2…) ліміт залежить від тривалості фільму: софтове декодування+x264 буває повільнішим за 1×."""
    stall = 900                           # і для копіювання: повільний диск / перевірка хешів у qBittorrent
    limit = max(7200.0, dur * 8) if transcode else max(3600.0, dur * 2)
    if not dur:
        limit = 6 * 3600.0                 # ffprobe не дав тривалість — великий запас
    t0 = time.monotonic()
    mark = [t0]
    why: list[str] = []
    done = threading.Event()
    with tempfile.TemporaryFile() as errf:
        p = subprocess.Popen(cmd + ["-progress", "pipe:1", "-nostats", "-loglevel", "error"],
                             stdout=subprocess.PIPE, stderr=errf, text=True)

        def guard() -> None:
            while not done.wait(2):
                now = time.monotonic()
                if st.get("cancel"):
                    why.append("запис видалено")
                elif now - t0 > limit:
                    why.append(f"перевищено ліміт часу {int(limit // 60)} хв")
                elif now - mark[0] > stall:
                    why.append(f"немає прогресу {stall // 60} хв")
                else:
                    continue
                p.kill()
                return

        threading.Thread(target=guard, daemon=True).start()
        try:
            for line in p.stdout:
                if line.startswith("out_time_us="):
                    mark[0] = time.monotonic()
                    if dur:
                        try:
                            pct = round(base + share * min(1.0, int(line.split("=")[1]) / 1e6 / dur), 1)
                            st["pct"] = max(st.get("pct", 0), pct)     # out_time на старті буває відʼємним
                        except ValueError:
                            pass
            code = p.wait()
        finally:
            done.set()
            if p.poll() is None:
                p.kill()
                p.wait()
        errf.seek(0)
        err = errf.read(1_000_000).decode("utf-8", "replace")
    if why and code != 0:                  # сторож міг спізнитись: після нормального завершення це не помилка
        raise RuntimeError("ffmpeg зупинено: " + why[0] + " " + err.strip()[-300:])
    if code:
        raise RuntimeError("ffmpeg: " + err.strip()[-400:])


def sub_label(rest: str, lang: str) -> str:
    """Назва зовнішніх субтитрів із хвоста імені файлу: «.ukr» → «Українські», «.Forced.eng» → «Forced.eng»."""
    rest = rest.strip(" ._-")
    if not rest or rest.lower() in ("ukr", "uk", "ua", "укр"):
        return "Українські" if lang == "ukr" else "Субтитри"
    return rest[:40]


BROWSER_AUDIO = {"aac", "mp3"}         # грають усі браузери без перегонки

# ─── Загальний відсоток і «скільки лишилось» ────────────────────────────────
# Вага кроку ≈ його відносний час; 1 = секунда фільму, коли відео копіюється.
TRANSCODE_W = 8.0                      # перекодування на слабкому процесорі — у рази довше за копіювання
SUB_W = 0.4                            # прохід по субтитрах (усі доріжки разом): ffmpeg читає весь файл
MOVE_W = 0.4                           # перенесення з SSD: один послідовний прохід по файлу, тепер запис на HDD
INTRO_W, OUTRO_W = 0.02, 0.04          # пошук заставки й кінцевих титрів
NO_DUR = 2700.0                        # ffprobe не дав тривалість — рахуємо як типову серію


def weights(info: dict) -> tuple[float, float]:
    """Ваги кроків одного файлу: (прохід відео, прохід по субтитрах)."""
    d = info["duration"] or NO_DUR
    return d * (1.0 if info["vcodec"] in ("h264", "hevc") else TRANSCODE_W), d * SUB_W


def move_weight(info: dict) -> float:
    return (info["duration"] or NO_DUR) * MOVE_W


def file_weight(info: dict, staged: bool) -> float:
    """Вага всіх кроків одного файлу."""
    video, sub = weights(info)
    return video + (sub if any(x["text"] for x in info["subs"]) else 0) + (move_weight(info) if staged else 0)


class Overall:
    """st["pct"] росте по всіх файлах і кроках від 0 до 99 (100 — лише «done»). Кроки без власного прогресу
    (субтитри, заставки) набирають свої відсотки за часом — їх дораховує status_view()."""

    def __init__(self, st: dict, infos: list[dict], staged: list[bool] | None = None):
        self.st, self.done = st, 0.0
        self.search = sum(i["duration"] or NO_DUR for i in infos) if len(infos) > 1 else 0.0
        self.total = self.search * (INTRO_W + OUTRO_W)
        self.total += sum(file_weight(i, s) for i, s in zip(infos, staged or [False] * len(infos)))
        st["t0"] = time.monotonic()

    def step(self, weight: float, timed: bool = False) -> tuple[float, float]:
        """Почати наступний крок → (з якого відсотка, скільки відсотків він займає)."""
        base, share = 99 * self.done / self.total, 99 * weight / self.total
        self.done += weight
        self.st["pct"] = max(self.st.get("pct", 0), round(base, 1))
        if timed and base:                  # очікуваний час кроку — за темпом уже зробленого
            now = time.monotonic()
            self.st["timed"] = [base, share, now, share * (now - self.st["t0"]) / base]
        else:
            self.st.pop("timed", None)
        return base, share


def status_view(st: dict) -> dict:
    """Відповідь /status: відсоток і eta — скільки ще секунд (0 — поки невідомо). Рахуємо в момент запиту:
    поки витягуються субтитри, потік worker() чекає на ffmpeg і сам нічого не оновить."""
    out = dict(st)                          # копія: worker() пише в st паралельно
    t0, timed = out.pop("t0", None), out.pop("timed", None)
    out["eta"] = 0
    if t0 is None or out.get("state") not in ("converting", "intro", "outro"):
        return out
    now, pct = time.monotonic(), out.get("pct") or 0
    if timed:
        base, share, start, expect = timed
        x = (now - start) / expect if expect > 0 else 0
        # довше, ніж чекали, — сповільнюємось, але не стоїмо й не доходимо до кінця кроку
        pct = out["pct"] = max(pct, round(base + share * (x if x < 0.8 else 1 - 0.16 / x), 1))
    if now - t0 >= 60 and pct >= 1:
        out["eta"] = int((now - t0) * (100 - pct) / pct)
    return out


def make_hls(item_id: str, n: int, src: str, dst: str, info: dict, st: dict, overall: Overall) -> list[dict]:
    """HLS одного файлу в теку dst (відео, звук, субтитри) → список субтитрів для meta.json."""
    video_w, sub_w = weights(info)
    audio = info["audio"][:6]
    cmd = ["ffmpeg", "-y", "-i", src, "-map", "0:v:0"]
    for a in audio:
        cmd += ["-map", f"0:{a['index']}"]
    if info["vcodec"] in ("h264", "hevc"):
        cmd += ["-c:v", "copy"]
        if info["vcodec"] == "hevc":
            cmd += ["-tag:v", "hvc1"]
    else:                                    # XviD/DivX/MPEG-2…: браузер не грає — перестискаємо у H.264
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                "-force_key_frames", "expr:gte(t,n_forced*6)"]
    # Сумісний звук копіюємо, решту переводимо в AAC, зберігаючи порядок доріжок.
    for i, a in enumerate(audio):
        if a["codec"] in BROWSER_AUDIO:
            cmd += [f"-c:a:{i}", "copy"]
        else:
            cmd += [f"-c:a:{i}", "aac", f"-ac:a:{i}", "2", f"-b:a:{i}", "160k"]
    default_a = next((i for i, a in enumerate(audio) if a["lang"] in ("ukr", "uk")), 0)
    vmap = "v:0" + (",agroup:aud" if audio else "")
    amap = " ".join(f"a:{i},agroup:aud,language:{a['lang']},name:a{i}" + (",default:yes" if i == default_a else "")
                    for i, a in enumerate(audio))
    cmd += ["-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
            "-hls_flags", "independent_segments", "-master_pl_name", "master.m3u8",
            "-hls_segment_filename", os.path.join(dst, "s%v_%05d.m4s"),
            "-var_stream_map", (vmap + " " + amap).strip(), os.path.join(dst, "p%v.m3u8")]
    check_cancel(st)
    st.update(state="converting", phase="video", file=n + 1)
    run_ffmpeg(cmd, info["duration"], st, *overall.step(video_w),
               transcode=info["vcodec"] not in ("h264", "hevc"))
    fix_master(dst, [a["lang"] for a in audio], info["width"], info["height"], info["duration"])
    if info["vcodec"] in ("h264", "hevc"):          # копія потоку: дублі PTS після CRA ламають сегмент у Chrome
        try:
            import kino_fmp4
            fixed = kino_fmp4.fix_dir(dst)
            if fixed:
                print(f"kino worker: {item_id}/{n}: виправлено дублі PTS у {fixed} сегментах", flush=True)
        except Exception as e:  # noqa: BLE001 — збій ремонту не повинен провалити нарізку
            print(f"kino worker: ремонт PTS не вдався: {e}", flush=True)
    check_cancel(st)
    st.update(phase="subtitles")
    SUBS_JOB[:] = [st]
    try:
        return make_subs(src, dst, info, overall, sub_w)
    finally:
        SUBS_JOB.clear()


def make_subs(src: str, dst: str, info: dict, overall: Overall, sub_w: float) -> list[dict]:
    """Текстові субтитри з файлу та зовнішні .srt → WebVTT у dst; список для meta.json."""
    tracks = [x for x in info["subs"] if x["text"]]
    vtts = [os.path.join(dst, f"sub{j}.vtt") for j in range(len(tracks))]
    together = False
    if len(tracks) > 1:
        overall.step(sub_w, timed=True)
        together = extract_together(src, tracks, vtts)
        if not together:
            overall.total += sub_w * len(tracks)      # ще по проходу на доріжку — інакше відсоток вийшов би за 99
    subs = []
    for j, (s, vtt) in enumerate(zip(tracks, vtts)):
        if not together:
            overall.step(sub_w, timed=True)
            r = extract_subtitle(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-map", f"0:{s['index']}", vtt], vtt, 1800)
            if r.returncode:
                continue
        subs.append({"file": f"sub{j}.vtt", "lang": s["lang"], "label": label(s, j + 1)})
    # зовнішні .srt поруч із відео (часто так у роздачах)
    stem = os.path.splitext(os.path.basename(src))[0]
    for f in sorted(os.listdir(os.path.dirname(src))):
        if f.lower().endswith(".srt") and f.startswith(stem[:20]):
            j = max([len(tracks)] + [int(x["file"][3:-4]) + 1 for x in subs])   # не затерти доріжку з тим самим номером
            vtt = os.path.join(dst, f"sub{j}.vtt")
            r = extract_subtitle(["ffmpeg", "-y", "-loglevel", "error", "-i", os.path.join(os.path.dirname(src), f), vtt], vtt, 900)
            if r.returncode == 0:
                lang = "ukr" if re.search(r"ukr|укр|\.uk\.", f, re.I) else "und"
                subs.append({"file": f"sub{j}.vtt", "lang": lang, "label": sub_label(f[len(stem):-4], lang)})
    return subs


# ─── SSD: готуємо там, у бібліотеку переносимо вже готове ───────────────────

def stage_need(src: str, info: dict) -> int:
    """Найбільший очікуваний вихід одного файлу, байти. Копія відео й AAC/MP3 не більша за оригінал; кожна
    перетиснута в AAC доріжка — ще до 160 кбіт/с; перестиснуте відео (XviD, AV1, VP9…) буває в рази більшим."""
    size = os.path.getsize(src)
    dur = info["duration"] or 3 * 3600
    if info["vcodec"] not in ("h264", "hevc"):
        fps = min(info.get("fps") or 30, 60)
        size = max(2 * size, (info["width"] or 1920) * (info["height"] or 1080) * fps * 0.25 / 8 * dur)
    aac = sum(a["codec"] not in BROWSER_AUDIO for a in info["audio"][:6])
    return int((size + aac * 160_000 / 8 * dur) * 1.05)


def fits_stage(src: str, info: dict) -> bool:
    """SSD справді змонтований (інакше писали б на малий кореневий диск) і файл із запасом на нього влазить."""
    try:
        return os.path.ismount(SSD) and shutil.disk_usage(SSD).free >= stage_need(src, info) + STAGE_RESERVE
    except OSError:
        return False


def stage_full(error: str = "") -> bool:
    """Чи скінчилось місце на SSD. Дивимось на вільне місце: коли HLS нема куди писати, ffmpeg виходить
    з кодом 0 і нічого не каже."""
    try:
        return "No space left on device" in error or shutil.disk_usage(SSD).free < STAGE_FLOOR
    except OSError:
        return True


def drop_temps(dst: str) -> None:
    """Залишки перенесення, яке обірвав перезапуск."""
    for suffix in (".new", ".old", ".trash"):
        shutil.rmtree(dst + suffix, ignore_errors=True)


def discard_old(dst: str) -> None:
    """Прибрати стару серію після вдалої заміни. Спершу перейменувати: напівстерту .old restore_old прийняв би за копію."""
    try:
        os.rename(dst + ".old", dst + ".trash")
    except OSError:
        pass
    shutil.rmtree(dst + ".trash", ignore_errors=True)


def move_to_library(work_dir: str, dst: str, st: dict, base: float, share: float) -> None:
    """Копія в тимчасову теку поруч на HDD, тоді rename: читач бачить або стару серію, або вже цілу нову."""
    check_cancel(st)
    st.update(phase="moving")                        # бот і сайт показують «Готую до перегляду»
    new, old = dst + ".new", dst + ".old"
    MOVING.set()
    try:
        drop_temps(dst)
        os.makedirs(new)
        sizes = {name: os.path.getsize(os.path.join(work_dir, name)) for name in sorted(os.listdir(work_dir))}
        total, copied = sum(sizes.values()) or 1, 0
        for name, size in sizes.items():
            check_cancel(st)
            shutil.copyfile(os.path.join(work_dir, name), os.path.join(new, name))
            copied += size
            st["pct"] = max(st.get("pct", 0), round(base + share * copied / total, 1))
        check_cancel(st)
        had = os.path.isdir(dst)
        if had:
            os.rename(dst, old)
        try:
            os.rename(new, dst)
        except OSError:
            if had:
                os.rename(old, dst)
            raise
        discard_old(dst)
    finally:
        MOVING.clear()
        shutil.rmtree(new, ignore_errors=True)


def via_ssd(item_id: str, n: int, src: str, dst: str, info: dict, st: dict, overall: Overall) -> list[dict] | None:
    """Файл готуємо на SSD й переносимо в бібліотеку → субтитри для meta.json.
    None — SSD не годиться (не змонтований, не вмістив): готувати треба одразу в бібліотеці."""
    if not fits_stage(src, info):
        return None
    work_dir = os.path.join(STAGE, item_id, str(n))
    try:
        try:
            shutil.rmtree(work_dir, ignore_errors=True)
            os.makedirs(work_dir)
        except OSError as e:
            print(f"kino worker: тека на SSD недоступна: {e}", flush=True)
            return None
        try:
            subs = make_hls(item_id, n, src, work_dir, info, st, overall)
            full = stage_full()
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 — помилка не через місце йде далі, як і раніше
            if not stage_full(str(e)):
                raise
            full = True
        if full:
            print(f"kino worker: {item_id}/{n}: на SSD забракло місця — готую одразу в бібліотеці", flush=True)
            return None
        move_to_library(work_dir, dst, st, *overall.step(move_weight(info)))
        return subs
    finally:
        shutil.rmtree(os.path.join(STAGE, item_id), ignore_errors=True)


def wipe_stage() -> None:
    """Раз при старті: прибрати залишки перерваної роботи. Лише вміст теки stage і лише на змонтованому SSD."""
    if not os.path.ismount(SSD):
        print(f"kino worker: SSD {SSD} не змонтовано — готую одразу в бібліотеці", flush=True)
        return
    try:
        with os.scandir(STAGE) as entries:
            for e in list(entries):
                if e.is_dir(follow_symlinks=False):
                    shutil.rmtree(e.path, ignore_errors=True)
                else:
                    os.remove(e.path)
        print(f"kino worker: готую на SSD ({STAGE}), вільно {shutil.disk_usage(SSD).free // 2**30} ГБ", flush=True)
    except OSError as e:
        print(f"kino worker: тека на SSD недоступна: {e}", flush=True)


def ready_dirs(out_root: str) -> set[str]:
    """Теки серій, які вже можна дивитись (вони в meta.json з минулого успішного разу). Порожньо — готового нема."""
    try:
        with open(os.path.join(out_root, "meta.json"), encoding="utf-8") as f:
            return {str(int(x["n"])) for x in json.load(f).get("files") or []}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def restore_old(dst: str) -> None:
    """Повернути відкладену стару серію (dst.old), якщо нову зробити не вдалось або перезапуск обірвав роботу."""
    if os.path.isdir(dst + ".old"):
        shutil.rmtree(dst, ignore_errors=True)
        os.rename(dst + ".old", dst)


def drop_unready(out_root: str) -> None:
    """Після невдалої підготовки: прибрати лише те, чого не було готовим. Без готових серій — усю теку."""
    keep = ready_dirs(out_root)
    if not keep:
        shutil.rmtree(out_root, ignore_errors=True)
        return
    try:
        for n in keep:
            restore_old(os.path.join(out_root, n))
        with os.scandir(out_root) as entries:
            for e in list(entries):
                if e.is_dir(follow_symlinks=False) and e.name not in keep:
                    shutil.rmtree(e.path, ignore_errors=True)
    except OSError as e:
        print(f"kino worker: прибирання після помилки: {e}", flush=True)


def convert(item_id: str, rels: list[str], st: dict | None = None) -> None:
    st = jobs[item_id] if st is None else st      # свій словник: /delete прибирає запис із jobs, поки ми працюємо
    out_root = os.path.join(LIBRARY, item_id)
    os.makedirs(out_root, exist_ok=True)
    ready = ready_dirs(out_root)
    files = []
    total = len(rels)
    infos = []
    for n, rel in enumerate(rels):          # спершу всі ffprobe: без тривалостей і доріжок не порахувати відсоток
        check_cancel(st)
        st.update(state="probing", phase="probing", file=n + 1, files=total)
        info = probe(safe_join(DOWNLOADS, rel))
        if item_id not in BIG and (info["width"] > MAX_WIDTH or info["height"] > 1600):
            raise RuntimeError(f"4K: {info['width']}×{info['height']} — беремо до 2K")
        infos.append(info)
    staged = [fits_stage(safe_join(DOWNLOADS, rel), info) for rel, info in zip(rels, infos)]
    overall = Overall(st, infos, staged)
    for n, (rel, info) in enumerate(zip(rels, infos)):
        check_cancel(st)
        src = safe_join(DOWNLOADS, rel)
        dst = os.path.join(out_root, str(n))
        start = overall.done
        if str(n) in ready:
            restore_old(dst)
        subs = via_ssd(item_id, n, src, dst, info, st, overall) if staged[n] else None
        if subs is None:                      # без SSD — одразу в бібліотеку
            check_cancel(st)
            overall.done = start              # після невдалої спроби ті самі кроки йдуть заново
            drop_temps(dst)
            kept = str(n) in ready and os.path.isdir(dst)
            if kept:                          # стару серію не стираємо, поки нова не готова
                os.rename(dst, dst + ".old")
            else:
                shutil.rmtree(dst, ignore_errors=True)
            try:
                os.makedirs(dst)
                subs = make_hls(item_id, n, src, dst, info, st, overall)
                # на повному диску ffmpeg виходить з кодом 0 — обрізану серію не міняємо на цілу стару
                if kept and shutil.disk_usage(LIBRARY).free < STAGE_FLOOR:
                    raise RuntimeError("на диску бібліотеки забракло місця")
            except BaseException:
                if kept:
                    restore_old(dst)
                raise
            if kept:
                discard_old(dst)
        overall.done = start + file_weight(info, staged[n])
        files.append({"n": n, "src": rel, "width": info["width"], "height": info["height"], "vcodec": info["vcodec"],
                      "hdr": info["hdr"], "duration": round(info["duration"]),
                      "audio": [{"i": i, "lang": a["lang"], "label": label(a, i + 1)}
                                for i, a in enumerate(info["audio"][:6])],
                      "subs": subs})
    check_cancel(st)
    overall.step(overall.search * INTRO_W, timed=True)
    try:
        find_intros(out_root, files, st)
    except Exception:  # noqa: BLE001 — без заставки теж можна дивитись
        pass
    overall.step(overall.search * OUTRO_W, timed=True)
    try:
        find_outros(out_root, files, st)
    except Exception:  # noqa: BLE001
        pass
    ts = int(time.time())
    meta = {"id": item_id, "files": files, "ts": ts, "intro_done": 1, "outro_done": 1, "intro_ts": ts}
    with lock:
        check_cancel(st)
        tmp = os.path.join(out_root, "meta.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:          # обрив запису не має зіпсувати попередній meta.json
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(out_root, "meta.json"))
        st.update(state="done", pct=100, meta=meta)


def fix_master(dst: str, langs: list, width, height, duration) -> bool:
    """ffmpeg з однією звуковою доріжкою пише master.m3u8 без рядка про відео (#EXT-X-STREAM-INF) —
    плеєр тоді вічно крутиться. Дописуємо master самі. → чи довелось виправляти."""
    path = os.path.join(dst, "master.m3u8")
    text = ""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        pass
    if not os.path.exists(os.path.join(dst, "p0.m3u8")):
        return False
    if "#EXT-X-STREAM-INF" in text:
        # ffmpeg з кількома доріжками пише бітрейт лише звуку (~176 кбіт/с) — hls.js тоді хоче 600 с буфера
        # і впирається в ліміт Chrome (ривок). Підставляємо справжній, якщо записаний менший за половину.
        m0 = re.search(r"#EXT-X-STREAM-INF:(?:[^\n]*?,)?BANDWIDTH=(\d+)", text)
        try:
            dur = float(duration or 0)
        except (TypeError, ValueError):
            dur = 0
        if not m0 or int(m0.group(1)) >= 400000 or dur <= 0:    # підозріло малий лише такий; без тривалості не рахуємо
            return False
        vsize = sum(e.stat().st_size for e in os.scandir(dst) if e.name.startswith("s0_"))
        bw = max(64000, int(vsize * 8 / dur * 1.2))
        def _bw(m):
            return m.group(1) + str(bw) if int(m.group(2)) < bw // 2 else m.group(0)
        new = re.sub(r"(#EXT-X-STREAM-INF:(?:[^\n]*?,)?BANDWIDTH=)(\d+)", _bw, text)
        if new == text:
            return False
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new)
        os.replace(tmp, path)
        return True
    vsize = sum(e.stat().st_size for e in os.scandir(dst) if e.name.startswith("s0_"))
    bw = max(64000, int(vsize * 8 / max(float(duration or 0), 1) * 1.2))
    pas = sorted((int(m.group(1)) for m in (re.fullmatch(r"pa(\d+)\.m3u8", e.name) for e in os.scandir(dst)) if m))
    default = next((i for i in pas if i < len(langs) and langs[i] in ("ukr", "uk")), pas[0] if pas else 0)
    lines = ["#EXTM3U", "#EXT-X-VERSION:7"]
    for i in pas:
        lang = langs[i] if i < len(langs) else "und"
        lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="group_aud",NAME="audio_{i + 1}",'
                     f'DEFAULT={"YES" if i == default else "NO"},LANGUAGE="{lang}",URI="pa{i}.m3u8"')
    res = f",RESOLUTION={width}x{height}" if width and height else ""
    lines.append(f"#EXT-X-STREAM-INF:BANDWIDTH={bw}{res}" + (',AUDIO="group_aud"' if pas else ""))
    lines.append("p0.m3u8")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    return True


def repair_masters() -> None:
    """Раз при старті: полагодити master.m3u8 у вже перетворених серіях."""
    fixed = 0
    for d in sorted(os.listdir(LIBRARY)) if os.path.isdir(LIBRARY) else []:
        try:
            with open(os.path.join(LIBRARY, d, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        for x in meta.get("files") or []:
            try:
                fixed += fix_master(os.path.join(LIBRARY, d, str(x.get("n"))), [a.get("lang") for a in x.get("audio") or []],
                                    x.get("width"), x.get("height"), x.get("duration"))
            except OSError:
                pass
    if fixed:
        print(f"repair_masters: виправлено {fixed}", flush=True)


# ─── Заставка серіалу ───────────────────────────────────────────────────────
# Як в Intro Skipper для Jellyfin: аудіовідбиток (chromaprint) початку кожної серії, вирівнюємо сусідні серії
# й шукаємо найдовший однаковий шматок звуку — це заставка. Беремо оригінальну доріжку: на дубляжі поверх
# музики заставки часто начитують назву, і збіг розмивається.
FP_STEP = 0.1238            # секунд на одне значення chromaprint
INTRO_MIN = 5.0             # коротше — не заставка (у «Менталіста» ~8 с)
INTRO_MAX = 150.0
FP_BITS = 6                 # скільки з 32 біт можуть відрізнятись, щоб «звучало однаково»
FP_GAP = int(3.5 / FP_STEP)
INTRO_REL = 0.4             # коротше за 40% медіани серіалу — не заставка, а спільна заставочка студії/озвучки


def fingerprint(path: str, secs: float, start: float = 0) -> list[int]:
    # перемотка до -i на HLS-звуку дає порожній відбиток — тож -ss після -i (звук декодується швидко)
    post = ["-ss", f"{start:.1f}"] if start > 0 else []
    r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-loglevel", "error", "-i", path, *post, "-t", str(int(secs)),
                        "-ac", "1", "-f", "chromaprint", "-fp_format", "raw", "-"], capture_output=True, timeout=900)
    b = r.stdout
    return [int.from_bytes(b[i:i + 4], "little") for i in range(0, len(b) - 3, 4)]


def _longest(a: list[int], b: list[int], off: int):
    best = None
    start = last = None
    for i in range(max(0, off), min(len(a), len(b) + off)):
        if bin(a[i] ^ b[i - off]).count("1") <= FP_BITS:
            if start is None or i - last > FP_GAP:
                if start is not None and (best is None or last - start > best[1] - best[0]):
                    best = (start, last)
                start = i
            last = i
    if start is not None and (best is None or last - start > best[1] - best[0]):
        best = (start, last)
    return best


def fp_match(a: list[int], b: list[int], lo: float = INTRO_MIN, hi: float = INTRO_MAX):
    """Найдовший спільний шматок двох відбитків: ((a_from, a_to), (b_from, b_to)) у секундах або None."""
    idx: dict[int, list[int]] = {}
    for j, v in enumerate(b):
        idx.setdefault(v, []).append(j)
    cnt: dict[int, int] = {}
    for i, v in enumerate(a):
        for j in idx.get(v, ()):
            cnt[i - j] = cnt.get(i - j, 0) + 1
    best = None
    for off in sorted(cnt, key=cnt.get, reverse=True)[:10]:
        r = _longest(a, b, off)
        if r and (best is None or r[1] - r[0] > best[0][1] - best[0][0]):
            best = ((r[0], r[1]), (r[0] - off, r[1] - off))
    if not best:
        return None
    (a0, a1), (b0, b1) = best
    if not lo <= (a1 - a0) * FP_STEP <= hi:
        return None
    return (round(a0 * FP_STEP, 1), round(a1 * FP_STEP, 1)), (round(b0 * FP_STEP, 1), round(b1 * FP_STEP, 1))


def find_intros(out_root: str, files: list[dict], st: dict | None = None) -> None:
    """Дописує files[k]["intro"] = [від, до] (секунди) там, де знайшлась заставка."""
    if len(files) < 2:
        return
    fps = []
    for k, f in enumerate(files):
        if st is not None:
            st.update(state="intro", phase="intro", file=k + 1, files=len(files))
        audio = f.get("audio") or []
        a = next((x["i"] for x in audio if x["lang"] not in ("ukr", "uk")), audio[0]["i"] if audio else None)
        pl = os.path.join(out_root, str(f["n"]), f"pa{a}.m3u8" if a is not None else "p0.m3u8")
        secs = min(600, max(60, (f.get("duration") or 0) * 0.35))
        try:
            fps.append(fingerprint(pl, secs) if os.path.exists(pl) else [])
        except (OSError, subprocess.TimeoutExpired):
            fps.append([])
    found: dict[int, tuple] = {}
    for k in range(len(files)):
        for j in (k + 1, k + 2):                     # сусідні серії: заставка може змінитись між сезонами
            if j >= len(files) or not fps[k] or not fps[j]:
                continue
            m = fp_match(fps[k], fps[j])
            if not m:
                continue
            for idx, seg in ((k, m[0]), (j, m[1])):
                if idx not in found or seg[1] - seg[0] > found[idx][1] - found[idx][0]:
                    found[idx] = seg
    found = drop_short(found)
    for f in files:                                  # повторний пошук: старе значення не лишаємо
        f.pop("intro", None)
    for k, seg in found.items():
        files[k]["intro"] = list(seg)


def drop_short(found: dict[int, tuple]) -> dict[int, tuple]:
    """Прибирає «заставки», значно коротші за типову в серіалі. Приклад: на початку кожної серії аніме —
    11 с логотипу релізера, а опенінг (~90 с) є не в усіх серіях; там, де його нема, найдовшим спільним
    шматком лишається логотип — пропускати його як заставку не варто. Короткі заставки (у «Менталіста» ~8 с)
    не чіпає: поріг рахується від медіани самого серіалу."""
    if not found:
        return found
    lim = INTRO_REL * statistics.median(s[1] - s[0] for s in found.values())
    return {k: s for k, s in found.items() if s[1] - s[0] >= lim}


OUTRO_TAIL = 300.0          # титри шукаємо в останніх 5 хв
OUTRO_END = 45.0            # однаковий шматок має закінчуватись не раніше, ніж за стільки с до кінця


def find_outros(out_root: str, files: list[dict], st: dict | None = None) -> None:
    """Дописує files[k]["outro"] = секунда, з якої починаються титри (однакова музика в кінці сусідніх серій)."""
    if len(files) < 2:
        return
    tails = []
    for k, f in enumerate(files):
        if st is not None:
            st.update(state="outro", phase="outro", file=k + 1, files=len(files))
        audio = f.get("audio") or []
        a = next((x["i"] for x in audio if x["lang"] not in ("ukr", "uk")), audio[0]["i"] if audio else None)
        pl = os.path.join(out_root, str(f["n"]), f"pa{a}.m3u8" if a is not None else "p0.m3u8")
        dur = float(f.get("duration") or 0)
        start = max(0.0, dur - OUTRO_TAIL)
        try:
            tails.append((start, dur, fingerprint(pl, OUTRO_TAIL + 5, start) if os.path.exists(pl) and dur > 600 else []))
        except (OSError, subprocess.TimeoutExpired):
            tails.append((start, dur, []))
    found: dict[int, float] = {}
    for k in range(len(files)):
        for j in (k + 1, k + 2):
            if j >= len(files) or not tails[k][2] or not tails[j][2]:
                continue
            m = fp_match(tails[k][2], tails[j][2], 8.0, OUTRO_TAIL)
            if not m:
                continue
            for idx, seg in ((k, m[0]), (j, m[1])):
                s0, d = tails[idx][0], tails[idx][1]
                if s0 + seg[1] < d - OUTRO_END:          # спільне, але не під кінець — це не титри
                    continue
                at = round(s0 + seg[0], 1)
                if idx not in found or at < found[idx]:
                    found[idx] = at
    for f in files:
        f.pop("outro", None)
    for k, at in found.items():
        files[k]["outro"] = at


REDO: dict[str, set[str]] = {}       # id → що шукати заново ({"intro"}, {"intro", "outro"}) — POST /redetect


def intro_job(item_id: str) -> None:
    """Для вже готових серіалів (перетворених до появи пошуку заставки) і для повторного пошуку (/redetect)."""
    with lock:
        st = jobs.setdefault(item_id, {})
    out_root = os.path.join(LIBRARY, item_id)
    path = os.path.join(out_root, "meta.json")
    with open(path, encoding="utf-8") as f:
        meta = json.load(f)
    with lock:
        redo = REDO.pop(item_id, set())
    for k in redo:
        meta.pop(f"{k}_done", None)
    if not meta.get("intro_done") or not meta.get("outro_done"):
        if not meta.get("intro_done"):
            find_intros(out_root, meta.get("files") or [], st)
        if not meta.get("outro_done"):
            find_outros(out_root, meta.get("files") or [], st)
        meta["intro_done"] = meta["outro_done"] = 1
        meta["intro_ts"] = int(time.time())       # сайт бачить, що результат змінився, і переносить його в базу
        with lock:                  # поки шукали, могли видалити сезон — зниклих серій назад не пишемо
            check_cancel(st)
            meta["files"] = [x for x in meta.get("files") or []
                             if os.path.isdir(os.path.join(out_root, str(x.get("n"))))]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False)
            os.replace(tmp, path)
    st.update(state="done", pct=100, meta=meta)


def intro_scan() -> None:
    for d in sorted(os.listdir(LIBRARY)):
        try:
            with open(os.path.join(LIBRARY, d, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if not (meta.get("intro_done") and meta.get("outro_done")) and len(meta.get("files") or []) > 1:
            work.put((d, None, None))


BUSY = threading.Event()                              # зараз щось перекодовуємо / шукаємо заставку
NEXT = os.path.abspath(__file__) + ".next"            # нова версія від ship.sh — ставимо, коли вільні
TRIAL = os.path.join(ROOT, ".worker-trial")           # «нова версія ще не довела, що працює» (див. kino-worker-swap.sh)


def self_update() -> None:
    """Нова версія лежить поруч → дочекатись, поки нічого не перекодовується, і перезапуститись.
    Підміняє файл systemd (ExecStartPre=kino-worker-swap.sh), він же повертає попередню, якщо нова не встоїть."""
    time.sleep(15)
    try:
        os.remove(TRIAL)                                  # протрималась 15 с — нова версія робоча
    except OSError:
        pass
    while True:
        time.sleep(20)
        if os.path.exists(NEXT) and not BUSY.is_set() and work.empty():
            print("нова версія воркера — перезапуск", flush=True)
            os._exit(75)                                  # не 0: Restart=on-failure підніме знову


def worker() -> None:
    while True:
        item_id, rels, st = work.get()
        BUSY.set()
        try:
            job(item_id, rels, st)
        except Exception as e:  # noqa: BLE001 — потік worker() не сміє впасти: тоді стала б уся черга
            traceback.print_exc()
            broken = st or jobs.get(item_id)
            if broken is not None:
                broken.update(state="error", error=str(e)[:500] or type(e).__name__)
        finally:
            BUSY.clear()


def job(item_id: str, rels, st: dict | None = None) -> None:
    """st — словник, створений разом із позицією в черзі. Якщо в jobs уже не він (видалили) — пропускаємо."""
    path = os.path.join(LIBRARY, item_id)
    with lock:
        if rels is None:
            if not os.path.exists(os.path.join(path, "meta.json")):
                REDO.pop(item_id, None)
                return
        else:
            st = jobs.get(item_id) if st is None else st
            if st is None or st.get("cancel"):
                return
        CURRENT[:] = [item_id]
    try:
        if rels is None:                              # пошук заставки у вже готовому серіалі
            try:
                intro_job(item_id)
            except Cancelled:
                pass
            except Exception as e:  # noqa: BLE001
                with lock:
                    if item_id in jobs:
                        jobs[item_id].update(state="done", intro_error=str(e)[:200])
        else:
            try:
                convert(item_id, rels, st)
            except Cancelled:
                pass
            except Exception as e:  # noqa: BLE001 — помилку віддаємо боту текстом
                phase = st.get("phase")
                if isinstance(e, subprocess.TimeoutExpired) and phase == "subtitles":
                    error = "Не вдалося обробити субтитри за відведений час. Звернись до адміністратора."
                else:
                    error = str(e)[:500] or type(e).__name__
                st.update(state="error", error=error)
                drop_unready(path)
    finally:
        with lock:
            CURRENT.clear()
            gone = bool(st and st.get("cancel"))
            if rels is None:                          # intro_job бере словник із jobs сам
                gone = not os.path.exists(os.path.join(path, "meta.json"))
        if gone:                                      # видалили під час роботи: не лишаємо напівготову теку
            shutil.rmtree(path, ignore_errors=True)


def delete_item(item_id: str) -> bool:
    """/delete: скасувати чергу й роботу, прибрати готове. False — потік ще зупиняється, бот повторить пізніше."""
    with lock:
        st = jobs.pop(item_id, None)
        if st is not None:
            st["cancel"] = True                       # черга це пропустить, ffmpeg зупинить сторож у run_ffmpeg
        REDO.pop(item_id, None)
        BIG.discard(item_id)
        busy = item_id in CURRENT
    path = os.path.join(LIBRARY, item_id)
    shutil.rmtree(path, ignore_errors=True)
    if busy:
        return False
    if os.path.lexists(path):
        raise OSError("не вдалося видалити теку фільму")
    return True


def du(path: str) -> int:
    total = 0
    for dp, _, fs in os.walk(path):
        for f in fs:
            try:
                total += os.lstat(os.path.join(dp, f)).st_blocks * 512
            except OSError:
                pass
    return total


JACKETT_TOLOKA = os.path.expanduser("~/.config/Jackett/Indexers/toloka.json")
JACKETT_SERVER = os.path.expanduser("~/.config/Jackett/ServerConfig.json")


RE_VOICE = re.compile(r"(?:озвуч\w*|переклад\w*|дубляж\w*)\s*:\s*(.+)", re.I)
RE_AUDIO_N = re.compile(r"^\s*(?:аудіо|audio|звук|доріжка)\s*(?:#|№)?\s*\d+", re.I)


def parse_voices(page: str) -> list[str]:
    """Озвучки з опису роздачі (лише перший пост) по порядку доріжок: «Аудіо #1: озвучення: багатоголосе | Цікава Ідея»
    → «Цікава Ідея». Без студії — вид озвучки; оригінал — порожній рядок (щоб номери доріжок збігались)."""
    parts = page.split('class="postbody"')
    if len(parts) < 2:
        return []
    body = re.sub(r"<br\s*/?>|</(?:div|p|li|span)>", "\n", parts[1][:60000])
    txt = html.unescape(re.sub(r"<[^>]+>", "", body))
    lines, buf = [], ""
    for line in txt.splitlines():                  # «Аудіо #1:» / «озвучення:» / «… | Студія» — часто окремими рядками
        line = line.strip()
        if not line:
            continue
        buf = f"{buf} {line}" if buf else line
        if not buf.endswith(":"):
            lines.append(buf)
            buf = ""
    out, pending = [], False
    for line in lines:
        if RE_AUDIO_N.match(line):
            pending = True
        m = RE_VOICE.search(line)
        if not m or not (pending or RE_AUDIO_N.match(line)):
            continue
        pending = False
        v = m.group(1).strip()
        kind, _, studio = v.partition("|")
        def tidy(x: str) -> str:                   # без «1-9 Серія», «(S1)» і подвійних пробілів
            x = re.sub(r"\s*\d+\s*[-–]\s*\d+\s*сер\w*.*$|\s*\(.*?\)\s*$", "", x, flags=re.I)
            return re.sub(r"\s{2,}", " ", x).strip(" .,;-")
        studio, kind = tidy(studio), tidy(kind)
        if re.search(r"commentary|коментар", v, re.I):   # коментар режисера — не озвучка
            out.append("")
        elif not studio and re.search(r"оригінал|original", kind, re.I):
            out.append("")
        else:
            out.append((studio or kind)[:40])
        if len(out) >= 8:
            break
    return out


def toloka_page(t: int) -> tuple[str, dict]:
    if not 0 < t < 10**8:
        raise ValueError("неправильний номер роздачі")
    cfg = {x["id"]: x for x in json.load(open(JACKETT_TOLOKA, encoding="utf-8"))}
    head = {"Cookie": cfg["cookieheader"]["value"], "User-Agent": "Mozilla/5.0 (kino)"}
    req = urllib.request.Request(f"https://toloka.to/t{t}", headers=head)
    page = urllib.request.urlopen(req, timeout=25).read(3_000_000).decode("utf-8", "replace")
    if "logout" not in page:
        raise RuntimeError("login")                     # бот попросить Jackett перелогінитись і спробує ще
    return page, head


INFO_CACHE: dict[int, tuple[float, dict]] = {}


def toloka_info(t: int) -> dict:
    """Назва роздачі й озвучки без скачування .torrent (для списку вибору й перевірки нових серій)."""
    hit = INFO_CACHE.get(t)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    page, _ = toloka_page(t)
    m = re.search(r'class="maintitle"[^>]*>([^<]+)<', page)
    d = {"title": html.unescape(m.group(1)).strip() if m else "", "voices": parse_voices(page), "card": toloka_card(page)}
    INFO_CACHE[t] = (time.time(), d)
    return d


def toloka_card(page: str) -> dict:
    """Перший пост роздачі: код IMDb, постер, сюжет, трейлер з YouTube — коли TMDB за назвою не знаходить."""
    a = page.find('class="postbody"')
    if a < 0:
        return {}
    b = page.find('class="postbody"', a + 20)
    post = page[a:b if b > 0 else a + 60000]
    m = (re.search(r"(?:hurtom\.com/imdb|dingsbums\.click)/(tt\d{6,10})", post)
         or re.search(r"imdb\.com/title/(tt\d{6,10})", post))
    imdb = m.group(1) if m and m.group(1) != "tt0000000" else None
    img = re.search(r'<var class="postImg[^"]*" title="([^"]+)"', post) or re.search(r'<img[^>]+src="([^"]+)"', post)
    poster = html.unescape(img.group(1)) if img else None
    if poster and poster.startswith("//"):
        poster = "https:" + poster
    yt = re.search(r"(?:youtube\.com/(?:watch\?v=|embed/)|youtu\.be/)([\w-]{11})", post)
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<br\s*/?>", " ", re.sub(r"<[^>]+>", " ", post))))
    labels = ("Жанр|Країна|Кінокомпанія|Студія|Режисер|Актори|У ролях|Ролі озвучують|Сюжет|Опис|Тривалість|Якість|"
              "Відео|Аудіо|Субтитри|Формат|Скріншоти|Рейтинг|Мова|Реліз|Розмір|Примітк\\w*|Сезон|Серії|Кількість серій|"
              "Переклад|Озвучення|Озвучено|Рік виходу|Вік")

    def field(name: str, limit: int = 300) -> str:
        m = re.search(r"(?:" + name + r")\s*:\s*(.+?)(?=\s(?:" + labels + r")\s*:|$)", text)
        return m.group(1).strip(" .;")[:limit] if m else ""
    first = text.split(" / ")[0].replace('class="postbody">', "").strip()
    return {"imdb": imdb, "poster": poster, "plot": field("Сюжет|Опис", 900), "youtube": yt.group(1) if yt else None,
            "title": first[:120] if 0 < len(first) < 120 else "",
            "genre": field("Жанр", 120), "country": field("Країна", 80), "director": field("Режисер", 120),
            "cast": field("Актори|У ролях|Ролі озвучують", 300), "runtime": field("Тривалість", 40)}


def toloka_fetch(t: int) -> dict:
    """Сторінка роздачі на Толоці → назва, озвучки й .torrent (через сесію, яку тримає Jackett для акаунта кіноклубу)."""
    page, head = toloka_page(t)
    m = re.search(r'class="maintitle"[^>]*>([^<]+)<', page)
    dl = re.search(r"download\.php\?id=(\d+)", page)
    if not m or not dl:
        raise RuntimeError("на сторінці немає торента (тема без роздачі?)")
    title = html.unescape(m.group(1)).strip()
    req = urllib.request.Request(f"https://toloka.to/download.php?id={dl.group(1)}", headers=head)
    data = urllib.request.urlopen(req, timeout=25).read(10_000_000)
    if not data.startswith(b"d"):
        raise RuntimeError("Толока не віддала .torrent (ліміт завантажень чи рейтинг?)")
    return {"title": title, "voices": parse_voices(page), "torrent": base64.b64encode(data).decode()}


RE_RATING = re.compile(r'Рейтинг:</b>&nbsp;\(<span class="seedsmall">([^<]*)</span>\s*\+\s*<span class="seedsmall">([^<]*)</span>\)'
                       r'\s*/\s*<span class="leechsmall">([^<]*)</span>&nbsp;\[<b>([^<]*)</b>\]')


_ME: dict = {}

RELOGIN_EVERY = 300                     # Толока обмежує часті запити — вхід поновлюємо не частіше
_relogin_lock = threading.Lock()
_relogin_at = 0.0                       # коли почали останній пошук
_relogin_done = 0.0                     # коли він успішно закінчився


def jackett_relogin(since: float) -> bool:
    """Вхід на Толоку тримає Jackett і поновлює його, коли щось шукає. True — можна пробувати ще раз."""
    global _relogin_at, _relogin_done
    with _relogin_lock:
        if _relogin_done > since:       # поки чекали на замок, інший запит уже поновив
            return True
        if time.time() - _relogin_at < RELOGIN_EVERY:
            return False
        _relogin_at = time.time()
        try:
            with open(JACKETT_SERVER, encoding="utf-8") as f:
                cfg = json.load(f)
            # cache=false: інакше Jackett віддасть відповідь із памʼяті й на Толоку не піде
            q = urllib.parse.urlencode({"apikey": cfg["APIKey"], "t": "search", "q": "кіно", "cache": "false"})
            url = f"http://127.0.0.1:{cfg.get('Port') or 9117}/api/v2.0/indexers/toloka/results/torznab/api?{q}"
            with urllib.request.urlopen(url, timeout=40) as r:
                r.read()
        except (OSError, ValueError, KeyError) as e:
            print(f"kino worker: не вдалося поновити вхід на Толоку: {type(e).__name__}", flush=True)
            return False
        _relogin_done = time.time()
        return True


def toloka_me() -> dict:
    """Статистика акаунта; вхід прострочився — один раз поновлюємо й пробуємо ще."""
    since = time.time()
    try:
        return _toloka_stats()
    except RuntimeError as e:
        if str(e) != "login" or not jackett_relogin(since):
            raise
        return _toloka_stats()


def _toloka_stats() -> dict:
    """Статистика акаунта кіноклубу на Толоці — з його Torrent-профілю (лічильник у шапці сайту показує 0, хоча
    трекер усе рахує): роздано, бонус за сідування, скачано, рейтинг; плюс те саме за сьогодні."""
    cfg = {x["id"]: x for x in json.load(open(JACKETT_TOLOKA, encoding="utf-8"))}
    head = {"Cookie": cfg["cookieheader"]["value"], "User-Agent": "Mozilla/5.0 (kino)"}

    def get(url: str) -> str:
        return urllib.request.urlopen(urllib.request.Request(url, headers=head),
                                      timeout=25).read(3_000_000).decode("utf-8", "replace")
    if not _ME.get("uid"):
        page = get("https://toloka.to/profile.php?mode=editprofile")
        if "logout" not in page:
            raise RuntimeError("login")
        m = re.search(r'/(u\d+)"[^>]*>\s*(?:Мій профіль|Профіль)', page)
        if not m:
            raise RuntimeError("не знайшов свій профіль")
        _ME["uid"] = m.group(1)
    page = get(f"https://toloka.to/{_ME['uid']}")
    if "logout" not in page:
        _ME.clear()
        raise RuntimeError("login")

    def row(label: str) -> list[str]:
        m = re.search(label + r":</b></span></td>(.*?)</tr>", page, re.S)
        cells = re.findall(r"<b>([^<]*)</b>", m.group(1)) if m else []
        return [html.unescape(c).replace(" ", " ").strip() for c in cells]
    up, down, bonus = row("Віддано"), row("Завантажено"), row("Бонус за сідування")
    rm = re.search(r"UL/DL рейтинг:</b></span></td>\s*<td><span class=\"gen\"><b>([^<]*)</b>", page)
    if not up or not down:
        raise RuntimeError("не знайшов статистику в профілі")
    ratio = html.unescape(rm.group(1)).replace(" ", " ").strip() if rm else "-"
    return {"up": up[0], "down": down[0], "bonus": bonus[0] if bonus else "0", "ratio": ratio,
            "up_today": up[1] if len(up) > 1 else "", "down_today": down[1] if len(down) > 1 else ""}


STARTED = time.time()


def encoding_now() -> bool:
    """Чи зараз іде перекодування (ffmpeg) або перенесення з SSD — тоді перезапуск зіпсував би роботу."""
    return MOVING.is_set() or subprocess.run(["pgrep", "-x", "ffmpeg"], stdout=subprocess.DEVNULL).returncode == 0


class H(BaseHTTPRequestHandler):
    def reply(self, code: int, data) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authed(self) -> bool:
        if TOKEN and self.headers.get("Authorization") == f"Bearer {TOKEN}":
            return True
        self.reply(401, {"error": "unauthorized"})
        return False

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):  # noqa: N802
        if not self.authed():
            return
        path, _, qs = self.path.partition("?")
        args = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
        try:
            if path == "/status":
                self.reply(200, status_view(jobs.get(safe_id(args.get("id", "")), {"state": "unknown"})))
            elif path == "/disk":
                self.reply(200, {"downloads": du(DOWNLOADS), "library": du(LIBRARY),
                                 "free": shutil.disk_usage(ROOT).free})
            elif path == "/health":
                self.reply(200, {"ok": True, "queue": work.qsize(), "encoding": encoding_now(),
                                 "free": shutil.disk_usage(ROOT).free, "up": int(time.time() - STARTED)})
            elif path == "/meta":
                with open(os.path.join(LIBRARY, safe_id(args.get("id", "")), "meta.json"), encoding="utf-8") as f:
                    self.reply(200, json.load(f))
            elif path == "/toloka_me":
                self.reply(200, toloka_me())
            else:
                self.reply(404, {"error": "not found"})
        except (ValueError, OSError) as e:
            self.reply(400, {"error": str(e)[:300]})
        except RuntimeError as e:           # «login» тощо від Толоки: відповідь з помилкою, а не обірваний звʼязок
            self.reply(502, {"error": str(e)[:300]})

    def do_POST(self):  # noqa: N802
        if not self.authed():
            return
        try:
            d = self.body()
            if self.path == "/prepare":
                item_id = safe_id(str(d.get("id")))
                rels = [str(r) for r in d.get("files") or []]
                for r in rels:
                    safe_join(DOWNLOADS, r)
                if not rels:
                    raise ValueError("немає файлів")
                with lock:
                    if jobs.get(item_id, {}).get("state") in ("queued", "probing", "converting", "intro", "outro"):
                        return self.reply(200, jobs[item_id])
                    jobs[item_id] = {"state": "queued", "phase": "queued", "pct": 0}
                    st = jobs[item_id]
                    if d.get("big"):
                        BIG.add(item_id)
                work.put((item_id, rels, st))
                self.reply(200, st)
            elif self.path == "/probe":
                self.reply(200, probe(safe_join(DOWNLOADS, str(d.get("file")))))
            elif self.path == "/toloka":
                self.reply(200, toloka_fetch(int(d.get("t") or 0)))
            elif self.path == "/toloka_info":
                self.reply(200, toloka_info(int(d.get("t") or 0)))
            elif self.path == "/redetect":         # шукати заставку (і, з "outro": true, титри) заново
                item_id = safe_id(str(d.get("id")))
                if not os.path.exists(os.path.join(LIBRARY, item_id, "meta.json")):
                    raise ValueError("нема такого готового запису")
                with lock:
                    if jobs.get(item_id, {}).get("state") in ("queued", "probing", "converting"):
                        return self.reply(409, {"error": "ще перетворюється"})
                    queued = item_id in REDO
                    REDO.setdefault(item_id, set()).update({"intro", "outro"} if d.get("outro") else {"intro"})
                if not queued:
                    work.put((item_id, None, None))
                self.reply(200, {"ok": True, "queue": work.qsize()})
            elif self.path == "/delete":
                item_id = safe_id(str(d.get("id")))
                if delete_item(item_id):
                    self.reply(200, {"ok": True})
                else:
                    self.reply(409, {"error": "ще перетворюється — зупиняю"})
            elif self.path == "/restart":          # бот-адмін: перезапуск (systemd піднімає знову, Restart=on-failure)
                if encoding_now() and not d.get("force"):
                    self.reply(409, {"error": "encoding"})
                else:
                    self.reply(200, {"ok": True})
                    threading.Timer(0.5, lambda: os._exit(3)).start()
            elif self.path == "/delete_files":       # окремі серії (напр. цілий сезон): теки library/{id}/{n} + meta.json
                item_id = safe_id(str(d.get("id")))
                ns = {int(x) for x in d.get("ns") or []}
                root = os.path.join(LIBRARY, item_id)
                path = os.path.join(root, "meta.json")
                with lock:
                    with open(path, encoding="utf-8") as f:
                        meta = json.load(f)
                    for n in ns:
                        shutil.rmtree(os.path.join(root, str(n)), ignore_errors=True)
                    meta["files"] = [x for x in meta.get("files") or [] if int(x.get("n", -1)) not in ns]
                    tmp = path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(meta, f, ensure_ascii=False)
                    os.replace(tmp, path)
                self.reply(200, {"ok": True, "left": len(meta["files"])})
            else:
                self.reply(404, {"error": "not found"})
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired, KeyError) as e:
            self.reply(400, {"error": str(e)[:500]})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("KINO_WORKER_TOKEN не задано")
    os.makedirs(LIBRARY, exist_ok=True)
    wipe_stage()
    repair_masters()
    intro_scan()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=self_update, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), H).serve_forever()
