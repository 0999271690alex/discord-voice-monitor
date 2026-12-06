"""Кіно-воркер: живе в контейнері kino (CT 102) поруч із qBittorrent і робить важку роботу з файлами.

- перевіряє скачане (ffprobe): роздільність, кодек, доріжки звуку й субтитрів;
- 4K/2K (ширше за 1920) — відмовляє;
- перепаковує у HLS для браузера: відео КОПІЮЄТЬСЯ без перестискання, звук → AAC стерео
  (кожна доріжка окремо, щоб у плеєрі можна було вибрати мову), текстові субтитри → WebVTT;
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
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.getenv("KINO_ROOT", "/srv/kino")
DOWNLOADS = os.path.join(ROOT, "downloads")
LIBRARY = os.path.join(ROOT, "library")
TOKEN = os.getenv("KINO_WORKER_TOKEN", "")
BIND = os.getenv("KINO_WORKER_BIND", "0.0.0.0")
PORT = int(os.getenv("KINO_WORKER_PORT", "8090"))
MAX_WIDTH = 1920
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg"}
TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
LANG_NAMES = {"ukr": "Українська", "uk": "Українська", "eng": "English", "en": "English", "rus": "Російська",
              "ru": "Російська", "pol": "Polski", "jpn": "日本語", "fre": "Français", "ger": "Deutsch"}

jobs: dict[str, dict] = {}          # id → стан
work: "queue.Queue[tuple[str, list[str]]]" = queue.Queue()
lock = threading.Lock()


def safe_join(base: str, rel: str) -> str:
    """Шлях усередині base (без ../ і абсолютних шляхів)."""
    p = os.path.realpath(os.path.join(base, rel))
    if not (p == os.path.realpath(base) or p.startswith(os.path.realpath(base) + os.sep)):
        raise ValueError("шлях поза теками кіно")
    return p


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
                          "channels": s.get("channels"), "default": bool((s.get("disposition") or {}).get("default"))})
        elif s.get("codec_type") == "subtitle":
            subs.append({"index": s["index"], "codec": s.get("codec_name"), "lang": lang, "title": title,
                         "text": s.get("codec_name") in TEXT_SUBS})
    hdr = (v.get("color_transfer") in ("smpte2084", "arib-std-b67"))
    return {"width": v.get("width") or 0, "height": v.get("height") or 0, "vcodec": v.get("codec_name"),
            "hdr": hdr, "duration": float(d.get("format", {}).get("duration") or 0), "audio": audio, "subs": subs}


def label(t: dict, n: int) -> str:
    name = LANG_NAMES.get(t["lang"], t["lang"] if t["lang"] != "und" else f"Доріжка {n}")
    return (name + (f" · {t['title']}" if t["title"] else ""))[:60]


def run_ffmpeg(cmd: list[str], dur: float, st: dict, base: float, share: float) -> None:
    """ffmpeg з прогресом у st['pct'] (base..base+share)."""
    p = subprocess.Popen(cmd + ["-progress", "pipe:1", "-nostats", "-loglevel", "error"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in p.stdout:
        if line.startswith("out_time_us=") and dur:
            try:
                st["pct"] = round(base + share * min(1.0, int(line.split("=")[1]) / 1e6 / dur), 1)
            except ValueError:
                pass
    err = p.stderr.read()
    if p.wait():
        raise RuntimeError("ffmpeg: " + err.strip()[-400:])


def sub_label(rest: str, lang: str) -> str:
    """Назва зовнішніх субтитрів із хвоста імені файлу: «.ukr» → «Українські», «.Forced.eng» → «Forced.eng»."""
    rest = rest.strip(" ._-")
    if not rest or rest.lower() in ("ukr", "uk", "ua", "укр"):
        return "Українські" if lang == "ukr" else "Субтитри"
    return rest[:40]


BROWSER_AUDIO = {"aac", "mp3"}         # грають усі браузери без перегонки


def convert(item_id: str, rels: list[str]) -> None:
    st = jobs[item_id]
    out_root = os.path.join(LIBRARY, item_id)
    os.makedirs(out_root, exist_ok=True)
    files = []
    total = len(rels)
    for n, rel in enumerate(rels):
        src = safe_join(DOWNLOADS, rel)
        st.update(state="probing", file=n + 1, files=total)
        info = probe(src)
        if info["width"] > MAX_WIDTH or info["height"] > 1200:
            raise RuntimeError(f"4K/2K: {info['width']}×{info['height']} — беремо лише до 1080p")
        dst = os.path.join(out_root, str(n))
        shutil.rmtree(dst, ignore_errors=True)
        os.makedirs(dst)
        audio = info["audio"][:6]
        # Є українська, яку браузер грає як є (AAC/MP3)? Тоді звук не перегоняємо взагалі:
        # беремо лише сумісні доріжки, решту (AC3/DTS…) пропускаємо й пишемо про це на сайті.
        ok_ukr = any(a["lang"] in ("ukr", "uk") and a["codec"] in BROWSER_AUDIO for a in audio)
        skipped = []
        if ok_ukr:
            skipped = [{"lang": a["lang"], "label": label(a, i + 1), "codec": a["codec"]}
                       for i, a in enumerate(audio) if a["codec"] not in BROWSER_AUDIO]
            audio = [a for a in audio if a["codec"] in BROWSER_AUDIO]
        copy_audio = ok_ukr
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
        if audio and copy_audio:
            cmd += ["-c:a", "copy"]
        elif audio:
            cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "160k"]
        default_a = next((i for i, a in enumerate(audio) if a["lang"] in ("ukr", "uk")), 0)
        vmap = "v:0" + (",agroup:aud" if audio else "")
        amap = " ".join(f"a:{i},agroup:aud,language:{a['lang']},name:a{i}" + (",default:yes" if i == default_a else "")
                        for i, a in enumerate(audio))
        cmd += ["-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
                "-hls_flags", "independent_segments", "-master_pl_name", "master.m3u8",
                "-hls_segment_filename", os.path.join(dst, "s%v_%05d.m4s"),
                "-var_stream_map", (vmap + " " + amap).strip(), os.path.join(dst, "p%v.m3u8")]
        st.update(state="converting")
        run_ffmpeg(cmd, info["duration"], st, 100 * n / total, 100 / total * 0.9)
        subs = []
        for j, s in enumerate(x for x in info["subs"] if x["text"]):
            vtt = os.path.join(dst, f"sub{j}.vtt")
            r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-map", f"0:{s['index']}", vtt],
                               capture_output=True, text=True, timeout=600)
            if r.returncode == 0:
                subs.append({"file": f"sub{j}.vtt", "lang": s["lang"], "label": label(s, j + 1)})
        # зовнішні .srt поруч із відео (часто так у роздачах)
        stem = os.path.splitext(os.path.basename(src))[0]
        for f in sorted(os.listdir(os.path.dirname(src))):
            if f.lower().endswith(".srt") and f.startswith(stem[:20]):
                j = len(subs)
                vtt = os.path.join(dst, f"sub{j}.vtt")
                r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", os.path.join(os.path.dirname(src), f), vtt],
                                   capture_output=True, text=True, timeout=300)
                if r.returncode == 0:
                    lang = "ukr" if re.search(r"ukr|укр|\.uk\.", f, re.I) else "und"
                    subs.append({"file": f"sub{j}.vtt", "lang": lang, "label": sub_label(f[len(stem):-4], lang)})
        files.append({"n": n, "src": rel, "width": info["width"], "height": info["height"], "vcodec": info["vcodec"],
                      "hdr": info["hdr"], "duration": round(info["duration"]),
                      "audio": [{"i": i, "lang": a["lang"], "label": label(a, i + 1)} for i, a in enumerate(audio)],
                      "skipped_audio": skipped,
                      "subs": subs})
    meta = {"id": item_id, "files": files, "ts": int(time.time())}
    with open(os.path.join(out_root, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    st.update(state="done", pct=100, meta=meta)


def worker() -> None:
    while True:
        item_id, rels = work.get()
        try:
            convert(item_id, rels)
        except Exception as e:  # noqa: BLE001 — помилку віддаємо боту текстом
            jobs[item_id].update(state="error", error=str(e)[:500])
            shutil.rmtree(os.path.join(LIBRARY, item_id), ignore_errors=True)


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


def toloka_fetch(t: int) -> dict:
    """Сторінка роздачі на Толоці → назва й .torrent (через сесію, яку тримає Jackett для акаунта кіноклубу)."""
    if not 0 < t < 10**8:
        raise ValueError("неправильний номер роздачі")
    cfg = {x["id"]: x for x in json.load(open(JACKETT_TOLOKA, encoding="utf-8"))}
    head = {"Cookie": cfg["cookieheader"]["value"], "User-Agent": "Mozilla/5.0 (kino)"}
    req = urllib.request.Request(f"https://toloka.to/t{t}", headers=head)
    page = urllib.request.urlopen(req, timeout=25).read(3_000_000).decode("utf-8", "replace")
    if "logout" not in page:
        raise RuntimeError("login")                     # бот попросить Jackett перелогінитись і спробує ще
    m = re.search(r'class="maintitle"[^>]*>([^<]+)<', page)
    dl = re.search(r"download\.php\?id=(\d+)", page)
    if not m or not dl:
        raise RuntimeError("на сторінці немає торента (тема без роздачі?)")
    title = html.unescape(m.group(1)).strip()
    req = urllib.request.Request(f"https://toloka.to/download.php?id={dl.group(1)}", headers=head)
    data = urllib.request.urlopen(req, timeout=25).read(10_000_000)
    if not data.startswith(b"d"):
        raise RuntimeError("Толока не віддала .torrent (ліміт завантажень чи рейтинг?)")
    return {"title": title, "torrent": base64.b64encode(data).decode()}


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
                self.reply(200, jobs.get(safe_id(args.get("id", "")), {"state": "unknown"}))
            elif path == "/disk":
                self.reply(200, {"downloads": du(DOWNLOADS), "library": du(LIBRARY),
                                 "free": shutil.disk_usage(ROOT).free})
            elif path == "/health":
                self.reply(200, {"ok": True, "queue": work.qsize()})
            else:
                self.reply(404, {"error": "not found"})
        except ValueError as e:
            self.reply(400, {"error": str(e)})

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
                    if jobs.get(item_id, {}).get("state") in ("queued", "probing", "converting"):
                        return self.reply(200, jobs[item_id])
                    jobs[item_id] = {"state": "queued", "pct": 0}
                work.put((item_id, rels))
                self.reply(200, jobs[item_id])
            elif self.path == "/probe":
                self.reply(200, probe(safe_join(DOWNLOADS, str(d.get("file")))))
            elif self.path == "/toloka":
                self.reply(200, toloka_fetch(int(d.get("t") or 0)))
            elif self.path == "/delete":
                item_id = safe_id(str(d.get("id")))
                shutil.rmtree(os.path.join(LIBRARY, item_id), ignore_errors=True)
                jobs.pop(item_id, None)
                self.reply(200, {"ok": True})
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
    threading.Thread(target=worker, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), H).serve_forever()
