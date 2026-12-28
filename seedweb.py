"""Роздача в браузері — «Разом» з телевізором і телефонами, без підготовки кінозалу.

Картинку не перестискаємо (копія 1:1), лише звук AC3/E-AC3/DTS → AAC 2.0 на льоту: ffmpeg пакує файл у
фрагментований MP4, який грає звичайний <video>. Перемотка = новий ffmpeg з потрібного ключового кадру.
Кімната та сама, що в програмі: /kino/ws/s/{hash}/{файл}.
Маршрути реєструються при імпорті (kinoweb імпортує цей модуль наприкінці)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

import kino_netlog
import kinoweb as K
from web import app, core

W = K.W
FFMPEG = os.getenv("FFMPEG", "/usr/bin/ffmpeg")
FFPROBE = os.getenv("FFPROBE", "/usr/bin/ffprobe")
AAC_KBPS = 192
HASH = re.compile(r"[0-9a-f]{40}")
_info: dict[str, tuple[float, dict]] = {}
_live: dict[tuple, asyncio.subprocess.Process] = {}      # (uid, hash, файл, вкладка) → ffmpeg; перемотка гасить старий

# Що перевіряє браузер перед запуском (canPlayType): не тягне — пропонуємо VLC або кінозал
VTYPES = {"h264": 'video/mp4; codecs="avc1.640028"', "hevc": 'video/mp4; codecs="hvc1.1.6.L150.B0"',
          "hevc10": 'video/mp4; codecs="hvc1.2.4.L150.B0"', "av1": 'video/mp4; codecs="av01.0.08M.08"',
          "vp9": 'video/mp4; codecs="vp09.00.40.08"'}
VNAMES = {"h264": "H.264", "hevc": "H.265", "av1": "AV1", "vp9": "VP9"}
COPY_AUDIO = {"aac", "mp3"}
LANGS = {"ukr": "🇺🇦", "uk": "🇺🇦", "eng": "🇬🇧", "en": "🇬🇧", "rus": "ru", "jpn": "🇯🇵", "kor": "🇰🇷"}


async def _run(*args: str, timeout: float = 20) -> str:
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return ""
    return out.decode("utf-8", "replace")


def _fps(r: str) -> float:
    try:
        a, _, b = r.partition("/")
        return round(float(a) / float(b or 1), 3) if float(b or 1) else 0.0
    except ValueError:
        return 0.0


async def probe(path: str) -> dict:
    """Тривалість, картинка і звукові доріжки файлу (ffprobe тут же, кеш 1 год)."""
    hit = _info.get(path)
    if hit and time.monotonic() - hit[0] < 3600:
        return hit[1]
    try:
        d = json.loads(await _run(FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path)
                       or "{}")
    except ValueError:
        d = {}
    v = next((s for s in d.get("streams") or [] if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    out = {"dur": float((d.get("format") or {}).get("duration") or 0), "vcodec": "", "vkey": "", "w": 0, "h": 0,
           "audio": []}
    if v:
        c = v.get("codec_name") or ""
        ten = "10" in (v.get("pix_fmt") or "") or (v.get("profile") or "").lower().startswith("main 10")
        out.update(vcodec=c, vkey="hevc10" if c == "hevc" and ten else c, w=v.get("width") or 0, h=v.get("height") or 0,
                   vbr=int(v.get("bit_rate") or (d.get("format") or {}).get("bit_rate") or 0),
                   hdr={"smpte2084": "pq", "arib-std-b67": "hlg"}.get(v.get("color_transfer") or "", ""),
                   dv=any("DOVI" in (x.get("side_data_type") or "") for x in v.get("side_data_list") or []),
                   fps=_fps(v.get("avg_frame_rate") or v.get("r_frame_rate") or ""))
    for s in d.get("streams") or []:
        if s.get("codec_type") != "audio":
            continue
        tags = s.get("tags") or {}
        lang = (tags.get("language") or "").lower()
        out["audio"].append({"index": s["index"], "codec": s.get("codec_name") or "?", "lang": lang,
                             "ch": s.get("channels") or 2, "title": (tags.get("title") or "")[:80],
                             "default": bool((s.get("disposition") or {}).get("default"))})
    _info[path] = (time.monotonic(), out)
    return out


def pick_audio(audio: list[dict]) -> int | None:
    """Українська (та, що «за замовчуванням», якщо таких кілька), далі будь-яка за замовчуванням, далі перша."""
    if not audio:
        return None
    ukr = [a for a in audio if a["lang"] in ("ukr", "uk")]
    best = (sorted(ukr, key=lambda a: (not a["default"], a["codec"] not in COPY_AUDIO)) or
            sorted(audio, key=lambda a: not a["default"]))
    return best[0]["index"]


def audio_label(a: dict) -> str:
    acn = K.ACODEC.get(a["codec"], a["codec"].upper()).split(" (")[0]
    ch = {1: "моно", 2: "2.0", 6: "5.1", 8: "7.1"}.get(a["ch"], f'{a["ch"]} к.')
    head = LANGS.get(a["lang"], a["lang"] or "?")
    return f'{head} {a["title"] or acn} · {acn} {ch}'[:90]


async def _video(uid_ok: int | None, h: str, i: int) -> dict | None:
    if uid_ok is None or not HASH.fullmatch(h):
        return None
    await W.dirs.refresh(W.guild_id())
    if not K.kino_ok(uid_ok):
        return None
    return next((v for v in await K.seed_videos(h) if v["i"] == i), None)


@app.get("/kino/api/seedweb/{h}/{i:int}")
async def seedweb_info(request: Request, h: str, i: int):
    """Для плеєра на сторінці роздачі: тривалість, чи потягне браузер, доріжки, куди ходити по потік."""
    uid = request.session.get("uid")
    v = await _video(uid, h, i)
    if not v:
        return JSONResponse({"error": "not found"}, status_code=404)
    pr = await probe(v["path"])
    if not pr["dur"] or not pr["vcodec"]:
        return JSONResponse({"error": "probe"}, status_code=500)
    tok = K.media_token(uid, "w" + h)
    conv = [a for a in pr["audio"] if a["codec"] not in COPY_AUDIO or a["ch"] > 2]
    return JSONResponse({
        "me": str(uid), "dur": round(pr["dur"], 2), "vcodec": VNAMES.get(pr["vcodec"], pr["vcodec"].upper()),
        "vtype": VTYPES.get(pr["vkey"]) or VTYPES.get(pr["vcodec"]) or "", "res": f'{pr["w"]}×{pr["h"]}',
        "w": pr["w"], "h": pr["h"], "vbr": pr.get("vbr") or 0, "fps": pr.get("fps") or 0,
        "hdr": pr.get("hdr") or "", "dv": bool(pr.get("dv")),
        "audio": [{"index": a["index"], "label": audio_label(a), "conv": a in conv} for a in pr["audio"]],
        "a": pick_audio(pr["audio"]), "aac": AAC_KBPS,
        "base": f"/kino/sw/{tok}/{h}/{i}", "ws": f"/kino/ws/s/{h}/{i}", "resume": K.seed_resume(h, uid, i),
    }, headers={"Cache-Control": "no-store"})


async def keyframe(path: str, t: float) -> float:
    """Найближчий ключовий кадр не пізніше t — з нього ffmpeg почне без перестискання (пакети, без декодування)."""
    if t <= 0.5:
        return 0.0
    out = await _run(FFPROBE, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{max(0.0, t - 15):.2f}%{t + 0.05:.2f}",
                     "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", path, timeout=10)
    best = 0.0
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                pt = float(parts[0])
            except ValueError:
                continue
            if pt <= t + 0.01:
                best = max(best, pt)
    return best


@app.get("/kino/sw/{tok}/{h}/{i:int}/seek")
async def seedweb_seek(tok: str, h: str, i: int, t: float = 0):
    v = await _video(K.media_uid(tok, "w" + h) if HASH.fullmatch(h) else None, h, i)
    if not v:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse({"kf": round(await keyframe(v["path"], max(0.0, t)), 3)}, headers={"Cache-Control": "no-store"})


def ffmpeg_args(path: str, kf: float, audio: dict | None, vcodec: str) -> list[str]:
    args = [FFMPEG, "-v", "error", "-nostdin"]
    if kf > 0:
        args += ["-ss", f"{kf:.3f}"]
    args += ["-i", path, "-map", "0:v:0", "-c:v", "copy"]
    if vcodec == "hevc":
        args += ["-tag:v", "hvc1"]                       # інакше Chrome/Safari не впізнають H.265 у MP4
    if audio:
        args += ["-map", f'0:{audio["index"]}']
        if audio["codec"] in COPY_AUDIO and audio["ch"] <= 2:
            args += ["-c:a", "copy"]
        else:
            args += ["-c:a", "aac", "-ac", "2", "-b:a", f"{AAC_KBPS}k", "-af", "aresample=async=1"]
    args += ["-sn", "-dn", "-avoid_negative_ts", "make_zero", "-max_muxing_queue_size", "1024",
             "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "2000000", "pipe:1"]
    return args


@app.get("/kino/sw/{tok}/{h}/{i:int}/live.mp4")
async def seedweb_stream(request: Request, tok: str, h: str, i: int, t: float = 0, a: int | None = None, c: str = ""):
    uid = K.media_uid(tok, "w" + h) if HASH.fullmatch(h) else None
    v = await _video(uid, h, i)
    if not v:
        return Response("Forbidden", status_code=403)
    pr = await probe(v["path"])
    audio = next((x for x in pr["audio"] if x["index"] == a), None) or next(
        (x for x in pr["audio"] if x["index"] == pick_audio(pr["audio"])), None)
    key = (uid, h, i, c[:16])                           # c — вкладка: дві вкладки однієї людини не гасять одна одну
    old = _live.pop(key, None)
    if old and old.returncode is None:
        old.kill()                                       # перемотав — попередній потік більше не потрібен
    proc = await asyncio.create_subprocess_exec(*ffmpeg_args(v["path"], max(0.0, t), audio, pr["vcodec"]),
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    _live[key] = proc
    K.watching_ping()

    async def body():
        last = time.monotonic()
        try:
            while True:
                chunk = await proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
                if time.monotonic() - last > 20:
                    last = time.monotonic()
                    K.watching_ping()                    # дивляться — роздачі пригальмовуємо
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            if _live.get(key) is proc:
                _live.pop(key, None)

    kino_netlog.mark(request.scope, uid, "w", h, i,
                     lambda: (W.dirs.name(uid), os.path.basename(v["name"]), h))
    # Accept-Ranges: none — щоб браузер не просив «шматок з середини» (потік з нуля щоразу; перемотує наш плеєр)
    return StreamingResponse(body(), media_type="video/mp4",
                             headers={"Accept-Ranges": "none", "Cache-Control": "no-store"})
