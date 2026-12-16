"""BANDWIDTH у master.m3u8: ffmpeg з кількома доріжками пише лише бітрейт звуку — виправляємо (сервер і воркер)."""
import ast
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MASTER = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="audio_1",URI="pa0.m3u8"\n'
          '#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION=1920x800,CODECS="avc1.640028",AUDIO="a"\np0.m3u8\n')


def web_ns():
    tree = ast.parse((ROOT / "kinoweb.py").read_text(encoding="utf-8"))
    want = {"master_named", "real_bandwidth"}
    names = {"RE_HLS_CODECS", "RE_HLS_BW", "RE_HLS_NAME", "_real_bw"}
    body = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in want:
            body.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            t = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(t, ast.Name) and t.id in names:
                body.append(node)
    ns = {"re": re, "os": os, "audio_tracks": lambda it, f: []}
    exec(compile(ast.Module(body=body, type_ignores=[]), "kinoweb_part", "exec"), ns)
    return ns


def make_folder(size_mb=10, dur_files=3):
    d = tempfile.mkdtemp()
    Path(d, "p0.m3u8").write_text("#EXTM3U\n")
    for i in range(dur_files):
        Path(d, f"s0_{i:05d}.m4s").write_bytes(b"0" * (size_mb * 1024 * 1024))
    return d


class ServerBandwidth(unittest.TestCase):
    def setUp(self):
        self.ns = web_ns()

    def test_small_bandwidth_is_replaced(self):
        d = make_folder()                      # 30 МБ за 30 с = 8 Мбіт/с ×1.2
        out = self.ns["master_named"](None, {"duration": 30}, MASTER.format(bw=176000), d)
        bw = int(re.search(r"BANDWIDTH=(\d+)", out).group(1))
        self.assertGreater(bw, 8_000_000)

    def test_correct_bandwidth_untouched(self):
        d = make_folder()
        text = MASTER.format(bw=9_000_000)
        out = self.ns["master_named"](None, {"duration": 30}, text, d)
        self.assertIn("BANDWIDTH=9000000", out)

    def test_no_folder_or_duration_is_safe(self):
        text = MASTER.format(bw=176000)
        self.assertIn("BANDWIDTH=176000", self.ns["master_named"](None, {"duration": 30}, text))
        self.assertIn("BANDWIDTH=176000", self.ns["master_named"](None, {"duration": 0}, text, make_folder()))
        self.assertIn("BANDWIDTH=176000", self.ns["master_named"](None, {}, text, "/no/such/dir"))

    def test_average_bandwidth_not_touched(self):
        text = '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=170000,BANDWIDTH=176000\np0.m3u8\n'
        out = self.ns["master_named"](None, {"duration": 30}, text, make_folder())
        self.assertIn("AVERAGE-BANDWIDTH=170000", out)
        self.assertNotIn("BANDWIDTH=176000", out.replace("AVERAGE-BANDWIDTH=170000", ""))


class WorkerFixMaster(unittest.TestCase):
    def test_fix_master_rewrites_small_bandwidth(self):
        sys.path.insert(0, str(ROOT))
        try:
            import kino_worker
        except Exception as e:  # noqa: BLE001
            self.skipTest(f"kino_worker не імпортується: {e}")
        d = make_folder()
        mp = Path(d, "master.m3u8")
        mp.write_text(MASTER.format(bw=176000))
        self.assertTrue(kino_worker.fix_master(d, ["ukr"], 1920, 800, 30))
        self.assertNotIn("BANDWIDTH=176000", mp.read_text())
        mp.write_text(MASTER.format(bw=9_000_000))
        self.assertFalse(kino_worker.fix_master(d, ["ukr"], 1920, 800, 30))


if __name__ == "__main__":
    unittest.main()
