import glob
import os
import shutil
import struct
import subprocess
import tempfile
import unittest

import kino_fmp4

TS = 1000


def box(typ: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), typ) + body


def make_init(ts: int = TS) -> bytes:
    mdhd = box(b"mdhd", struct.pack(">IIIII", 0, 0, 0, ts, 0) + b"\x00\x00\x00\x00")
    return box(b"ftyp", b"isom\0\0\0\0") + box(b"moov", box(b"trak", box(b"mdia", mdhd)))


def make_seg(base: int, samples: list[tuple[int, int]], ver: int = 0) -> bytes:
    """samples: [(duration, composition offset)]; trun з прапорами duration+cto (0x100|0x800)."""
    fmt = ">I" if ver == 0 else ">i"
    body = struct.pack(">II", (ver << 24) | 0x000900, len(samples))
    for dur, cto in samples:
        body += struct.pack(">I", dur) + struct.pack(fmt, cto)
    tfhd = box(b"tfhd", struct.pack(">II", 0, 1))
    tfdt = box(b"tfdt", struct.pack(">II", 0, base))
    traf = box(b"traf", tfhd + tfdt + box(b"trun", body))
    return box(b"styp", b"msdh\0\0\0\0") + box(b"moof", box(b"mfhd", struct.pack(">II", 0, 1)) + traf) + box(b"mdat", b"\xAA" * 32)


def read_pts(init: bytes, seg: bytes) -> list[int]:
    """pts кадрів у тіках, розібрані окремо від fix (для перевірки)."""
    moof = kino_fmp4._find(seg, ["moof"])[0]
    traf = kino_fmp4._find(seg, ["traf"], moof[1], moof[2])[0]
    base = struct.unpack(">I", seg[kino_fmp4._find(seg, ["tfdt"], traf[1], traf[2])[0][1] + 4:][:4])[0]
    tr = kino_fmp4._find(seg, ["trun"], traf[1], traf[2])[0][1]
    vf, n = struct.unpack(">II", seg[tr:tr + 8])
    out, dts, p = [], base, tr + 8
    for _ in range(n):
        dur, cto = struct.unpack(">Ii" if vf >> 24 else ">II", seg[p:p + 8])
        out.append(dts + cto)
        dts += dur
        p += 8
    return out


class FixTest(unittest.TestCase):
    def test_removes_duplicate_pts(self):
        init = make_init()
        # кадр 0 (ключовий): pts=1000; кадр 1: dts=1000, cto=0 -> pts=1000 (дубль)
        seg = make_seg(0, [(1000, 1000), (1000, 0), (1000, 1000), (1000, 0)])
        before = read_pts(init, seg)
        self.assertNotEqual(len(set(before)), len(before))
        out, report, ts = kino_fmp4.fix(init, seg)
        self.assertEqual(ts, TS)
        self.assertEqual(len(out), len(seg))
        after = read_pts(init, out)
        self.assertEqual(len(set(after)), len(after))
        self.assertEqual(after[0], before[0])            # ключовий кадр не зсувається
        self.assertTrue(report)
        self.assertEqual(report[0][0], 1)                # зсунуто не перший, а другий

    def test_signed_trun_version1(self):
        init = make_init()
        seg = make_seg(0, [(1000, 1000), (1000, 0)], ver=1)
        out, report, _ = kino_fmp4.fix(init, seg)
        self.assertEqual(len(report), 1)
        self.assertEqual(len(out), len(seg))

    def test_idempotent(self):
        init = make_init()
        out, rep, _ = kino_fmp4.fix(init, make_seg(0, [(1000, 1000), (1000, 0)]))
        self.assertTrue(rep)
        out2, rep2, _ = kino_fmp4.fix(init, out)
        self.assertEqual(rep2, [])
        self.assertEqual(out2, out)

    def test_clean_segment_unchanged(self):
        init = make_init()
        seg = make_seg(0, [(1000, 2000), (1000, 0), (1000, 1000)])
        out, rep, _ = kino_fmp4.fix(init, seg)
        self.assertEqual((out, rep), (seg, []))

    def test_garbage_does_not_raise(self):
        init = make_init()
        seg = make_seg(0, [(1000, 1000), (1000, 0)])
        for bad_seg in (b"", b"\x00", b"garbage" * 10, seg[:40], seg[:70]):
            out, rep, _ = kino_fmp4.fix(init, bad_seg)
            self.assertEqual(out, bad_seg)
        for bad_init in (b"", b"xx", b"\xff" * 64):
            out, rep, _ = kino_fmp4.fix(bad_init, seg)
            self.assertIsInstance(out, bytes)
        # n у trun більше, ніж даних: не чіпаємо і не падаємо
        trun_n = bytearray(seg)
        i = bytes(trun_n).find(b"trun") + 8
        struct.pack_into(">I", trun_n, i, 0xFFFFFFF0)
        out, rep, _ = kino_fmp4.fix(init, bytes(trun_n))
        self.assertEqual((out, rep), (bytes(trun_n), []))

    def test_fix_dir(self):
        init = make_init()
        bad = make_seg(0, [(1000, 1000), (1000, 0)])
        good = make_seg(2000, [(1000, 0), (1000, 0)])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(kino_fmp4.fix_dir(d), 0)    # без init_0.mp4
            open(os.path.join(d, "init_0.mp4"), "wb").write(init)
            open(os.path.join(d, "s0_00000.m4s"), "wb").write(bad)
            open(os.path.join(d, "s0_00001.m4s"), "wb").write(good)
            open(os.path.join(d, "s1_00000.m4s"), "wb").write(bad)     # аудіо-доріжки не чіпаємо
            self.assertEqual(kino_fmp4.fix_dir(d, dry_run=True), 1)
            self.assertEqual(open(os.path.join(d, "s0_00000.m4s"), "rb").read(), bad)
            self.assertEqual(kino_fmp4.fix_dir(d), 1)
            fixed = open(os.path.join(d, "s0_00000.m4s"), "rb").read()
            self.assertEqual(len(fixed), len(bad))
            self.assertNotEqual(fixed, bad)
            self.assertEqual(open(os.path.join(d, "s0_00001.m4s"), "rb").read(), good)
            self.assertEqual(open(os.path.join(d, "s1_00000.m4s"), "rb").read(), bad)
            self.assertEqual(kino_fmp4.fix_dir(d), 0)
            self.assertEqual(glob.glob(os.path.join(d, "*.tmp")), [])


def _encoders() -> str:
    try:
        return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, timeout=30).stdout.decode("utf8", "ignore")
    except (OSError, subprocess.SubprocessError):
        return ""


def _pts_list(path: str) -> list[str]:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=pts", "-of", "csv=p=0", path], capture_output=True, timeout=60)
    return [x for x in r.stdout.decode().split() if x]


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and "libx265" in _encoders(), "немає ffmpeg з libx265")
class FfmpegTest(unittest.TestCase):
    def test_real_hevc_hls_fmp4(self):
        """x265 з B-кадрами дає справжні дублі PTS у сегментах (відтворює баг) — ремонт їх прибирає."""
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x96:rate=24:duration=14",
                 "-c:v", "libx265", "-g", "48", "-bf", "2", "-tag:v", "hvc1", "-f", "hls", "-hls_time", "6",
                 "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init_0.mp4",
                 "-hls_segment_filename", "s0_%05d.m4s", "p0.m3u8"],
                capture_output=True, timeout=120, cwd=d)       # відносні імена: init_0.mp4 лягає поруч із сегментами
            self.assertEqual(r.returncode, 0, r.stderr)
            init = open(os.path.join(d, "init_0.mp4"), "rb").read()
            segs = sorted(glob.glob(os.path.join(d, "s0_*.m4s")))
            self.assertGreaterEqual(len(segs), 2)

            def dups() -> int:
                n = 0
                for s in segs:
                    one = os.path.join(d, "one.mp4")
                    with open(one, "wb") as f:
                        f.write(init + open(s, "rb").read())
                    pts = _pts_list(one)
                    n += len(pts) - len(set(pts))
                return n

            sizes = [os.path.getsize(s) for s in segs]
            self.assertGreater(dups(), 0)                      # без ремонту дублі є
            self.assertGreater(kino_fmp4.fix_dir(d), 0)
            self.assertEqual(dups(), 0)                        # після ремонту ffprobe бачить унікальні PTS
            self.assertEqual([os.path.getsize(s) for s in segs], sizes)
            self.assertEqual(kino_fmp4.fix_dir(d), 0)          # повторний прохід нічого не міняє


if __name__ == "__main__":
    unittest.main()
