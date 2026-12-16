import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import kino_worker as worker


class WorkerStagesTests(unittest.TestCase):
    def test_conversion_reports_phases(self):
        with tempfile.TemporaryDirectory() as root:
            downloads = os.path.join(root, "downloads")
            library = os.path.join(root, "library")
            os.makedirs(downloads)
            open(os.path.join(downloads, "movie.mkv"), "wb").close()
            states = []
            item = "k123"
            worker.jobs[item] = {"state": "queued", "phase": "queued", "pct": 0}
            info = {"width": 1920, "height": 1080, "audio": [], "subs": [
                {"text": True, "index": 2, "lang": "ukr", "title": ""}],
                "vcodec": "h264", "duration": 60, "hdr": False}

            def probe(_):
                states.append(worker.jobs[item]["phase"])
                return info

            def ffmpeg(*_, **__):
                states.append(worker.jobs[item]["phase"])

            def subtitles(*_):
                states.append(worker.jobs[item]["phase"])
                return SimpleNamespace(returncode=0)

            with patch.object(worker, "DOWNLOADS", downloads), patch.object(worker, "LIBRARY", library), \
                 patch.object(worker, "probe", probe), patch.object(worker, "run_ffmpeg", ffmpeg), \
                 patch.object(worker, "extract_subtitle", subtitles), patch.object(worker, "fix_master"), \
                 patch.object(worker, "find_intros"), patch.object(worker, "find_outros"):
                worker.convert(item, ["movie.mkv"])
            self.assertEqual(states, ["probing", "video", "subtitles"])
            self.assertEqual(worker.jobs[item]["state"], "done")
            self.assertTrue(os.path.exists(os.path.join(downloads, "movie.mkv")))
            worker.jobs.pop(item, None)

    def test_failed_job_keeps_downloaded_original(self):
        with tempfile.TemporaryDirectory() as root:
            item = "k124"
            library = os.path.join(root, "library")
            downloads = os.path.join(root, "downloads")
            os.makedirs(downloads)
            original = os.path.join(downloads, "movie.mkv")
            open(original, "wb").close()
            os.makedirs(os.path.join(library, item))
            worker.jobs[item] = {"state": "converting", "phase": "subtitles"}
            with patch.object(worker, "DOWNLOADS", downloads), patch.object(worker, "LIBRARY", library), \
                 patch.object(worker, "convert", side_effect=RuntimeError("обробка")):
                worker.job(item, ["movie.mkv"])
            self.assertEqual(worker.jobs[item]["state"], "error")
            self.assertTrue(os.path.exists(original))
            self.assertFalse(os.path.exists(os.path.join(library, item)))
            worker.jobs.pop(item, None)


if __name__ == "__main__":
    unittest.main()
