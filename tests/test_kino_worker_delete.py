"""/delete запису в черзі чи в роботі не валить потік воркера й не лишає теку фільму."""
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino_worker as W  # noqa: E402

INFO = {"width": 1920, "height": 1080, "audio": [], "subs": [], "vcodec": "h264", "duration": 60, "hdr": False}


class DeleteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.library = os.path.join(tmp.name, "library")
        downloads = os.path.join(tmp.name, "downloads")
        os.makedirs(self.library)
        os.makedirs(downloads)
        open(os.path.join(downloads, "m.mkv"), "wb").close()
        for name, value in (("LIBRARY", self.library), ("DOWNLOADS", downloads), ("jobs", {}), ("work", queue.Queue()),
                            ("REDO", {}), ("BIG", set()), ("CURRENT", []), ("probe", lambda _: INFO),
                            ("fix_master", lambda *_: None), ("find_intros", lambda *_: None),
                            ("find_outros", lambda *_: None)):
            p = patch.object(W, name, value)
            p.start()
            self.addCleanup(p.stop)

    def queue(self, item):
        st = W.jobs[item] = {"state": "queued", "phase": "queued", "pct": 0}
        W.work.put((item, ["m.mkv"], st))
        return st

    def start_worker(self):
        t = threading.Thread(target=W.worker, daemon=True)
        t.start()
        return t

    def wait(self, cond):
        for _ in range(500):
            if cond():
                return
            time.sleep(0.01)
        self.fail("не дочекались")

    def path(self, item):
        return os.path.join(self.library, item)

    def test_queued_item_deleted_is_skipped(self):
        self.queue("k1")
        self.queue("k2")
        self.assertTrue(W.delete_item("k1"))
        done = []
        with patch.object(W, "run_ffmpeg", lambda cmd, *a, **k: done.append(cmd)):
            t = self.start_worker()
            self.wait(lambda: W.jobs.get("k2", {}).get("state") == "done")
        self.assertEqual(len(done), 1)
        self.assertTrue(t.is_alive())
        self.assertNotIn("k1", W.jobs)
        self.assertFalse(os.path.exists(self.path("k1")))

    def test_delete_while_converting(self):
        started, release = threading.Event(), threading.Event()

        def ffmpeg(cmd, dur, st, *a, **k):
            if not started.is_set():
                started.set()
                release.wait(5)
                raise RuntimeError("ffmpeg зупинено")

        self.queue("k1")
        with patch.object(W, "run_ffmpeg", ffmpeg):
            t = self.start_worker()
            self.assertTrue(started.wait(5))
            self.assertFalse(W.delete_item("k1"))          # ще в роботі — бот повторить
            release.set()
            self.queue("k2")
            self.wait(lambda: W.jobs.get("k2", {}).get("state") == "done")
        self.assertTrue(t.is_alive())
        self.assertNotIn("k1", W.jobs)
        self.assertFalse(os.path.exists(self.path("k1")))
        self.assertTrue(W.delete_item("k1"))               # повторний /delete уже успішний

    def test_delete_after_ffmpeg_does_not_resurrect(self):
        self.queue("k1")
        with patch.object(W, "run_ffmpeg", lambda *a, **k: W.delete_item("k1")):
            W.job(*W.work.get())
        self.assertNotIn("k1", W.jobs)
        self.assertFalse(os.path.exists(self.path("k1")))

    def test_intro_job_for_deleted_item(self):
        W.REDO["k9"] = {"intro"}
        W.job("k9", None)
        self.assertNotIn("k9", W.jobs)
        self.assertNotIn("k9", W.REDO)

    def test_delete_during_intro_job(self):
        os.makedirs(self.path("k3"))
        with open(os.path.join(self.path("k3"), "meta.json"), "w") as f:
            f.write('{"files": [{"n": 0}, {"n": 1}]}')
        with patch.object(W, "find_intros", lambda *a: W.delete_item("k3")):
            W.job("k3", None)
        self.assertNotIn("k3", W.jobs)
        self.assertFalse(os.path.exists(self.path("k3")))

    def test_worker_survives_crash_in_job(self):
        calls = []

        def job(item_id, rels, st=None):
            calls.append(item_id)
            if item_id == "k1":
                raise KeyError(item_id)

        st = self.queue("k1")
        self.queue("k2")
        with patch.object(W, "job", job), patch.object(W.traceback, "print_exc"):
            t = self.start_worker()
            self.wait(lambda: len(calls) == 2)
        self.assertTrue(t.is_alive())
        self.assertEqual(st["state"], "error")


if __name__ == "__main__":
    unittest.main()
