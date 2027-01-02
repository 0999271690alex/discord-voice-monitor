"""Субтитри: усі доріжки одним ffmpeg, запасний шлях по одній, скасування вбиває процес."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino_worker as W  # noqa: E402

TRACKS = [{"text": True, "index": i, "lang": lang, "title": ""} for i, lang in ((2, "ukr"), (3, "eng"), (4, "pol"))]
INFO = {"duration": 100.0, "vcodec": "h264", "subs": TRACKS}


class Fake(unittest.TestCase):
    """ffmpeg підмінений: fail — які виклики впали, calls — усі команди."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dst = os.path.join(tmp.name, "out")
        os.makedirs(self.dst)
        self.src = os.path.join(tmp.name, "m.mkv")
        open(self.src, "wb").close()
        self.calls, self.outcome = [], lambda cmd: 0
        p = patch.object(W.subprocess, "run", self.run_ffmpeg)
        p.start()
        self.addCleanup(p.stop)

    def run_ffmpeg(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs["timeout"]))
        outputs = [a for a in cmd if a.endswith(".vtt")]
        for path in outputs:
            with open(path, "w", encoding="utf-8") as f:
                f.write("WEBVTT")
        code = self.outcome(cmd)
        if code == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, code, "", "bad track")

    def make(self):
        st = {"pct": 0}
        overall = W.Overall(st, [INFO])
        subs = W.make_subs(self.src, self.dst, INFO, overall, W.weights(INFO)[1])
        return subs, st, overall

    def test_one_run_for_all_tracks(self):
        subs, _, overall = self.make()
        self.assertEqual(len(self.calls), 1)
        cmd = self.calls[0][0]
        self.assertEqual([cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"], ["0:2", "0:3", "0:4"])
        self.assertEqual([x["file"] for x in subs], ["sub0.vtt", "sub1.vtt", "sub2.vtt"])
        self.assertAlmostEqual(overall.done, W.weights(INFO)[1])

    def check_fallback(self, combined):
        def outcome(cmd):
            if cmd.count("-map") > 1:
                return combined
            return 1 if "0:3" in cmd else 0          # одна погана доріжка не губить решту

        self.outcome = outcome
        subs, st, overall = self.make()
        self.assertEqual([x["file"] for x in subs], ["sub0.vtt", "sub2.vtt"])
        self.assertEqual([t for _, t in self.calls], [3600, 1800, 1800, 1800])
        self.assertLessEqual(overall.done, overall.total)
        self.assertLess(st["pct"], 99)

    def test_combined_error_falls_back(self):
        self.check_fallback(1)

    def test_combined_timeout_falls_back(self):
        self.check_fallback("timeout")

    def test_per_track_timeout_twice_is_still_an_error(self):
        self.outcome = lambda cmd: "timeout"
        with self.assertRaises(subprocess.TimeoutExpired):
            self.make()
        self.assertEqual([t for _, t in self.calls], [3600, 1800, 3600])
        self.assertFalse(os.path.exists(os.path.join(self.dst, "sub0.vtt")))


class Cancel(unittest.TestCase):
    def test_delete_kills_running_process(self):
        st, procs, real_popen = {}, [], subprocess.Popen

        def popen(*a, **k):
            procs.append(real_popen(*a, **k))
            return procs[-1]

        timer = threading.Timer(1.5, st.update, kwargs={"cancel": True})
        timer.start()
        self.addCleanup(timer.cancel)
        t0 = time.monotonic()
        with patch.object(W, "SUBS_JOB", [st]), patch.object(W.subprocess, "Popen", popen), \
                self.assertRaises(W.Cancelled):
            W.extract_subtitle([sys.executable, "-c", "import time; time.sleep(60)"], "none.vtt", 60)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIsNotNone(procs[0].poll())

    def test_timeout_with_job_kills_and_retries(self):
        with patch.object(W, "SUBS_JOB", [{}]), self.assertRaises(subprocess.TimeoutExpired):
            W.extract_subtitle([sys.executable, "-c", "import time; time.sleep(60)"], "none.vtt", 1)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "нема ffmpeg")
class RealSubtitles(unittest.TestCase):
    def test_combined_equals_per_track(self):
        with tempfile.TemporaryDirectory() as root:
            cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                   "-f", "lavfi", "-i", "testsrc=duration=12:size=160x120:rate=10"]
            for n in range(3):
                srt = os.path.join(root, f"in{n}.srt")
                with open(srt, "w", encoding="utf-8") as f:
                    f.write(f"1\n00:00:0{n + 1},000 --> 00:00:0{n + 5},000\nДоріжка {n}\n")
                cmd += ["-i", srt]
            film = os.path.join(root, "film")
            os.makedirs(film)
            src = os.path.join(film, "film.mkv")
            subprocess.run(cmd + ["-map", "0:v", "-map", "1", "-map", "2", "-map", "3", "-c:v", "mpeg4",
                                  "-c:s:0", "srt", "-c:s:1", "ass", "-c:s:2", "srt", src], check=True, timeout=60)
            info = W.probe(src)
            results = {}
            for mode in ("together", "single"):
                dst = os.path.join(root, mode)
                os.makedirs(dst)
                overall = W.Overall({"pct": 0}, [info])
                context = patch.object(W, "extract_together", lambda *_: False) if mode == "single" \
                    else patch.object(W, "SUBS_JOB", [{}])          # «разом» — через Popen, як у воркері
                with context:
                    subs = W.make_subs(src, dst, info, overall, 1.0)
                self.assertEqual(len(subs), 3)
                results[mode] = [Path(dst, x["file"]).read_text(encoding="utf-8") for x in subs]
            self.assertEqual(results["together"], results["single"])
            for n, text in enumerate(results["together"]):
                self.assertIn(f"Доріжка {n}", text)


if __name__ == "__main__":
    unittest.main()
