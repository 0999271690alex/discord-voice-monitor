"""Підготовка на SSD: файл робиться в stage, у бібліотеку переносить уже готовим; без SSD — як раніше.
ffmpeg підмінений (крім RealFfmpeg), «змонтованість» і вільне місце на SSD задає тест."""
import errno
import filecmp
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino_worker as W  # noqa: E402

GB = 2**30
SUB = {"text": True, "index": 2, "lang": "ukr", "title": ""}


def info(vcodec="h264", duration=2700, subs=1):
    return {"width": 1920, "height": 1080, "audio": [], "subs": [SUB] * subs, "vcodec": vcodec,
            "duration": duration, "hdr": False, "fps": 24}


def write(path, text="x"):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class Base(unittest.TestCase):
    OUTPUT = ["init_0.mp4", "master.m3u8", "p0.m3u8", "s0_00000.m4s", "s0_00001.m4s", "s0_00002.m4s"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.downloads, self.library = os.path.join(self.root, "downloads"), os.path.join(self.root, "library")
        self.ssd = os.path.join(self.root, "ssd")
        self.stage = os.path.join(self.ssd, "stage")
        for d in (self.downloads, self.library, self.stage):
            os.makedirs(d)
        for name in ("m.mkv", "e2.mkv"):
            write(os.path.join(self.downloads, name), "source" * 100)
        self.mounted, self.free = True, 90 * GB
        self.runs: list[str] = []              # куди ffmpeg писав: "stage" / "library"
        self.on_ffmpeg = lambda where, out, st: None
        self.info = info()
        real_ismount = os.path.ismount
        for target, name, value in (
                (W, "DOWNLOADS", self.downloads), (W, "LIBRARY", self.library), (W, "SSD", self.ssd),
                (W, "STAGE", self.stage), (W, "jobs", {}), (W, "work", queue.Queue()), (W, "REDO", {}),
                (W, "BIG", set()), (W, "CURRENT", []), (W, "probe", lambda _: self.info),
                (W, "fix_master", lambda *_: False), (W, "find_intros", lambda *_: None),
                (W, "find_outros", lambda *_: None), (W, "run_ffmpeg", self.ffmpeg),
                (W, "extract_subtitle", self.subtitle),
                (W.os.path, "ismount", lambda p: self.mounted if p == self.ssd else real_ismount(p)),
                (W.shutil, "disk_usage", lambda p: SimpleNamespace(total=98 * GB, used=0, free=self.free))):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def where(self, path):
        return "stage" if os.path.abspath(path).startswith(os.path.abspath(self.stage) + os.sep) else "library"

    def ffmpeg(self, cmd, dur, st, base, share, transcode=False):
        out = os.path.dirname(cmd[-1])
        where = self.where(out)
        self.runs.append(where)
        for name in self.OUTPUT:
            write(os.path.join(out, name), f"run {len(self.runs)} {name}")
        st["pct"] = max(st.get("pct", 0), round(base + share, 1))
        self.on_ffmpeg(where, out, st)

    def subtitle(self, cmd, destination, timeout):
        write(destination, "WEBVTT")
        return SimpleNamespace(returncode=0)

    def run_job(self, item="k1", rels=("m.mkv",)):
        st = W.jobs[item] = {"state": "queued", "phase": "queued", "pct": 0}
        W.job(item, list(rels), st)
        return st

    def episode(self, item="k1", n=0):
        return os.path.join(self.library, item, str(n))

    def assert_episode(self, run, item="k1", n=0):
        d = self.episode(item, n)
        self.assertEqual(sorted(os.listdir(d)), sorted(self.OUTPUT + ["sub0.vtt"]))
        self.assertEqual(read(os.path.join(d, "p0.m3u8")), f"run {run} p0.m3u8")

    def assert_clean(self, item="k1"):
        self.assertEqual(os.listdir(self.stage), [])
        left = os.listdir(os.path.join(self.library, item)) if os.path.isdir(os.path.join(self.library, item)) else []
        self.assertFalse([x for x in left if x.endswith((".new", ".old", ".trash"))], left)
        self.assertFalse(W.MOVING.is_set())


class Staging(Base):
    def test_produced_on_ssd_then_moved(self):
        st = self.run_job()
        self.assertEqual(self.runs, ["stage"])
        self.assertEqual((st["state"], st["pct"]), ("done", 100))
        self.assert_episode(1)
        self.assertEqual(st["meta"]["files"][0]["subs"], [{"file": "sub0.vtt", "lang": "ukr", "label": "Українська"}])
        self.assertTrue(os.path.isfile(os.path.join(self.library, "k1", "meta.json")))
        self.assert_clean()

    def test_series_keeps_only_one_file_on_ssd_at_a_time(self):
        seen = []

        def look(where, out, st):
            seen.append([os.path.relpath(p, self.stage) for p, _, files in os.walk(self.stage) if files])

        self.on_ffmpeg = look
        st = self.run_job(rels=("m.mkv", "e2.mkv"))
        self.assertEqual(st["state"], "done")
        self.assertEqual(seen, [[os.path.join("k1", "0")], [os.path.join("k1", "1")]])
        self.assert_episode(1, n=0)
        self.assert_episode(2, n=1)
        self.assert_clean()

    def test_not_mounted_writes_straight_to_library(self):
        self.mounted = False
        st = self.run_job()
        self.assertEqual(self.runs, ["library"])
        self.assertEqual(st["state"], "done")
        self.assertEqual(os.listdir(self.stage), [])     # тека є, але без монтування це корневий диск
        self.assert_episode(1)

    def test_no_room_writes_straight_to_library(self):
        self.free = W.STAGE_RESERVE                      # на сам файл із запасом уже не вистачає
        st = self.run_job()
        self.assertEqual(self.runs, ["library"])
        self.assertEqual(st["state"], "done")
        self.assert_episode(1)

    def test_room_is_checked_per_file(self):
        with open(os.path.join(self.downloads, "big.mkv"), "wb") as f:
            f.truncate(20 * 2**20)
        self.free = W.STAGE_RESERVE + 10 * 2**20         # маленький влазить, великий — ні
        st = self.run_job(rels=("big.mkv", "m.mkv"))
        self.assertEqual(self.runs, ["library", "stage"])
        self.assertEqual((st["state"], st["pct"]), ("done", 100))
        self.assert_episode(1, n=0)
        self.assert_episode(2, n=1)
        self.assert_clean()

    def test_unusable_stage_folder_writes_straight_to_library(self):
        os.rmdir(self.stage)
        write(self.stage, "не тека")
        st = self.run_job()
        self.assertEqual(self.runs, ["library"])
        self.assertEqual(st["state"], "done")

    def check_redone(self, st):
        self.assertEqual(self.runs, ["stage", "library"])
        self.assertEqual((st["state"], st["pct"]), ("done", 100))
        self.assert_episode(2)
        self.assert_clean()

    def test_ssd_filled_silently_is_redone_in_library(self):
        """ffmpeg на повному диску виходить з кодом 0 — ловимо за вільним місцем."""
        pcts = []

        def fill(where, out, st):
            pcts.append(st["pct"])
            self.free = 0 if where == "stage" else 90 * GB
            if where == "library":
                self.assertEqual(os.listdir(self.stage), [])     # місце звільнено ще до повтору

        self.on_ffmpeg = fill
        st = self.run_job()
        self.check_redone(st)
        self.assertEqual(pcts, sorted(pcts))
        self.assertLess(pcts[-1], 100)

    def test_no_space_errors_are_redone_in_library(self):
        for error in (RuntimeError("ffmpeg: av_interleaved_write_frame(): No space left on device"),
                      OSError(errno.ENOSPC, "No space left on device")):
            with self.subTest(error=type(error).__name__):
                self.runs.clear()

                def fail(where, out, st, error=error):
                    if where == "stage":
                        raise error

                self.on_ffmpeg = fail
                self.check_redone(self.run_job())

    def test_other_error_is_not_retried(self):
        def fail(where, out, st):
            raise RuntimeError("ffmpeg: Invalid data found when processing input")

        self.on_ffmpeg = fail
        st = self.run_job()
        self.assertEqual(self.runs, ["stage"])
        self.assertEqual(st["state"], "error")
        self.assertIn("Invalid data", st["error"])
        self.assertEqual(os.listdir(self.stage), [])
        self.assertFalse(os.path.exists(os.path.join(self.library, "k1")))    # як і раніше

    def test_old_version_stays_until_new_one_is_ready(self):
        os.makedirs(self.episode())
        write(os.path.join(self.episode(), "old.m4s"))
        checks = []
        real_copy = shutil.copyfile

        def old_is_whole(*_):
            checks.append(os.listdir(self.episode()))

        def copy(src, dst):
            old_is_whole()
            return real_copy(src, dst)

        self.on_ffmpeg = old_is_whole
        with patch.object(W.shutil, "copyfile", copy):
            st = self.run_job()
        self.assertEqual(st["state"], "done")
        self.assertEqual(len(checks), 1 + len(self.OUTPUT) + 1)      # ffmpeg + кожен файл, і vtt
        self.assertTrue(all(c == ["old.m4s"] for c in checks), checks)
        self.assert_episode(1)                                       # нова серія цілком, старого файлу нема
        self.assert_clean()

    def test_failed_swap_puts_old_version_back(self):
        work_dir = os.path.join(self.stage, "w")
        os.makedirs(work_dir)
        write(os.path.join(work_dir, "new.m4s"))
        os.makedirs(self.episode())
        write(os.path.join(self.episode(), "old.m4s"))
        real_rename = os.rename

        def rename(a, b):
            if a.endswith(".new"):
                raise OSError("rename")
            real_rename(a, b)

        with patch.object(W.os, "rename", rename), self.assertRaises(OSError):
            W.move_to_library(work_dir, self.episode(), {}, 0, 10)
        self.assertEqual(os.listdir(self.episode()), ["old.m4s"])
        self.assertEqual(os.listdir(os.path.join(self.library, "k1")), ["0"])
        self.assertFalse(W.MOVING.is_set())

    def test_leftovers_of_an_interrupted_move_are_removed(self):
        for mounted in (True, False):
            with self.subTest(mounted=mounted):
                self.mounted = mounted
                for suffix in (".new", ".old"):
                    os.makedirs(self.episode() + suffix, exist_ok=True)
                    write(os.path.join(self.episode() + suffix, "half.m4s"))
                self.assertEqual(self.run_job()["state"], "done")
                self.assert_clean()

    def test_delete_during_move(self):
        real_copy, calls = shutil.copyfile, []

        def copy(src, dst):
            real_copy(src, dst)
            calls.append(dst)
            if len(calls) == 2:
                self.assertFalse(W.delete_item("k1"))        # ще в роботі — бот повторить

        with patch.object(W.shutil, "copyfile", copy):
            self.run_job()
        self.assertEqual(len(calls), 2)                      # копіювання одразу припинилось
        self.assertNotIn("k1", W.jobs)
        self.assertFalse(os.path.exists(os.path.join(self.library, "k1")))
        self.assert_clean()
        self.assertTrue(W.delete_item("k1"))

    def test_delete_while_ffmpeg_writes_to_ssd(self):
        def delete(where, out, st):
            W.delete_item("k1")
            raise RuntimeError("ffmpeg зупинено: запис видалено")

        self.on_ffmpeg = delete
        self.run_job()
        self.assertEqual(self.runs, ["stage"])
        self.assertFalse(os.path.exists(os.path.join(self.library, "k1")))
        self.assert_clean()

    def test_full_library_disk_during_move_is_an_error(self):
        def copy(src, dst):
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(W.shutil, "copyfile", copy):
            st = self.run_job()
        self.assertEqual(st["state"], "error")
        self.assertIn("No space left", st["error"])
        self.assert_clean()

    def test_restart_guard_sees_the_move(self):
        seen = []
        real_copy = shutil.copyfile

        def copy(src, dst):
            seen.append((W.encoding_now(), dict(W.jobs["k1"])["phase"]))
            return real_copy(src, dst)

        no_ffmpeg = SimpleNamespace(returncode=1)
        with patch.object(W.shutil, "copyfile", copy), patch.object(W.subprocess, "run", lambda *a, **k: no_ffmpeg):
            self.run_job()
            self.assertFalse(W.encoding_now())
        self.assertTrue(seen)
        self.assertEqual(set(seen), {(True, "moving")})


class Progress(Base):
    """Відсоток і «скільки лишилось», поки файл переїжджає: дві серії, копіювання — сотні файлів."""
    OUTPUT = ["init_0.mp4", "master.m3u8", "p0.m3u8"] + [f"s0_{i:05d}.m4s" for i in range(150)]

    def test_percent_and_eta_during_move(self):
        class Clock:
            now = 1000.0

            def monotonic(self):
                return self.now

            def time(self):
                return self.now

        clock, seen = Clock(), []
        self.info = info(subs=1)
        real_copy = shutil.copyfile
        files = len(self.OUTPUT) + 1
        state = {"state": "queued", "phase": "queued", "pct": 0}

        def look():
            seen.append((clock.now - 1000, W.status_view(state)))

        def ffmpeg(cmd, dur, st, base, share, transcode=False):
            self.ffmpeg(cmd, dur, {}, base, share)       # лише файли
            for t in range(5, 421, 5):                   # 7 хв на відео, як у замірах
                clock.now += 5
                st["pct"] = max(st["pct"], round(base + share * t / 420, 1))
                look()

        def subtitle(cmd, destination, timeout):
            for _ in range(34):                          # ~170 с
                clock.now += 5
                look()
            return self.subtitle(cmd, destination, timeout)

        def copy(src, dst):
            clock.now += 170 / files                     # запис на HDD — як один прохід по файлу
            look()
            return real_copy(src, dst)

        def search(*_):                                  # заставки, потім титри
            for _ in range(5):
                clock.now += 5
                look()

        with patch.object(W, "time", clock), patch.object(W, "run_ffmpeg", ffmpeg), \
                patch.object(W, "extract_subtitle", subtitle), patch.object(W.shutil, "copyfile", copy), \
                patch.object(W, "find_intros", search), patch.object(W, "find_outros", search):
            W.jobs["k1"] = state
            W.convert("k1", ["m.mkv", "e2.mkv"], state)
        end = clock.now - 1000
        pcts = [v["pct"] for _, v in seen]
        self.assertEqual(pcts, sorted(pcts))
        self.assertLess(pcts[-1], 100)
        moving = [v for _, v in seen if v["phase"] == "moving"]
        self.assertGreater(len({v["pct"] for v in moving}), 20)          # відсоток рухається, а не стрибає
        for t, v in seen:
            if t > 60 and end - t > 240:
                self.assertAlmostEqual(v["eta"], end - t, delta=(end - t) / 4, msg=f"на {t:.0f} с: {v}")
        self.assertEqual((state["state"], state["pct"]), ("done", 100))


class Estimate(unittest.TestCase):
    def test_copy_and_reencode(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "a.mkv")
            with open(src, "wb") as f:
                f.truncate(GB)
            copy = W.stage_need(src, info())
            self.assertTrue(GB < copy < 1.1 * GB, copy)
            tracks = [{"codec": "ac3"}] * 3 + [{"codec": "aac"}]
            aac = W.stage_need(src, {**info(), "audio": tracks})
            self.assertAlmostEqual(aac - copy, 1.05 * 3 * 160_000 / 8 * 2700, delta=10)
            # 45 хв 1080p24 з AV1 у H.264: до ~12,4 Мбіт/с, хай оригінал і 1 ГБ
            self.assertGreater(W.stage_need(src, info("av1")), 4 * GB)
            self.assertGreater(W.stage_need(src, info("av1", duration=0)), W.stage_need(src, info("av1")))
            self.assertGreaterEqual(W.stage_need(src, {**info("mpeg4"), "width": 0, "height": 0, "fps": 0}), 2 * GB)


class Wipe(Base):
    def fill(self):
        os.makedirs(os.path.join(self.stage, "k9", "0"))
        write(os.path.join(self.stage, "k9", "0", "s0_00000.m4s"))
        write(os.path.join(self.stage, "stray.tmp"))
        write(os.path.join(self.ssd, "keep.txt"))
        os.makedirs(self.episode("k9"))

    def test_only_the_inside_of_stage_is_wiped(self):
        self.fill()
        W.wipe_stage()
        self.assertEqual(os.listdir(self.stage), [])
        self.assertEqual(sorted(os.listdir(self.ssd)), ["keep.txt", "stage"])
        self.assertTrue(os.path.isdir(self.episode("k9")))

    def test_not_mounted_is_not_touched(self):
        self.fill()
        self.mounted = False
        W.wipe_stage()
        self.assertEqual(sorted(os.listdir(self.stage)), ["k9", "stray.tmp"])

    def test_missing_stage_folder_does_not_stop_the_start(self):
        os.rmdir(self.stage)
        W.wipe_stage()


@unittest.skipUnless(os.name == "posix" and shutil.which("ffmpeg") and shutil.which("ffprobe"), "Linux з ffmpeg")
class RealFfmpeg(unittest.TestCase):
    """Справжні ffmpeg/ffprobe на маленькому ролику: перенесене з SSD грає й не відрізняється від прямого.
    Лише Linux: на Windows ffmpeg не бачить теку в шляху з «\\» і кладе init-сегменти в поточну."""

    def test_moved_output_equals_direct_output_and_plays(self):
        with tempfile.TemporaryDirectory() as root:
            downloads, ssd = os.path.join(root, "downloads"), os.path.join(root, "ssd")
            stage = os.path.join(ssd, "stage")
            os.makedirs(downloads)
            os.makedirs(stage)
            srt = os.path.join(root, "a.srt")
            write(srt, "1\n00:00:01,000 --> 00:00:03,000\nПривіт\n")
            write(os.path.join(downloads, "film.ukr.srt"), read(srt))
            src = os.path.join(downloads, "film.mkv")
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                            "-f", "lavfi", "-i", "testsrc=duration=14:size=320x240:rate=25",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=14", "-i", srt,
                            "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
                            "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-pix_fmt", "yuv420p",
                            "-c:a:0", "aac", "-c:a:1", "ac3", "-c:s", "srt",
                            "-metadata:s:a:0", "language=ukr", "-metadata:s:a:1", "language=eng",
                            "-metadata:s:s:0", "language=ukr", src], check=True, timeout=120)
            results, real_ismount = {}, os.path.ismount
            for mode in ("direct", "ssd"):
                library = os.path.join(root, "library-" + mode)
                moved = []
                real_copy = shutil.copyfile
                with patch.object(W, "DOWNLOADS", downloads), patch.object(W, "LIBRARY", library), \
                        patch.object(W, "SSD", ssd), patch.object(W, "STAGE", stage), \
                        patch.object(W, "STAGE_RESERVE", 0), patch.object(W, "STAGE_FLOOR", 0), \
                        patch.object(W.os.path, "ismount",
                                     lambda p, m=mode: m == "ssd" if p == ssd else real_ismount(p)), \
                        patch.object(W.shutil, "copyfile", lambda a, b: (moved.append(a), real_copy(a, b))[1]):
                    st = {"state": "queued", "phase": "queued", "pct": 0}
                    W.convert("k1", ["film.mkv"], st)
                self.assertEqual(st["state"], "done")
                self.assertEqual(bool(moved), mode == "ssd")
                self.assertTrue(all(p.startswith(stage + os.sep) for p in moved))
                results[mode] = (os.path.join(library, "k1", "0"), st["meta"]["files"])
                self.assertEqual(os.listdir(stage), [])
            (direct, direct_meta), (staged, staged_meta) = results["direct"], results["ssd"]
            self.assertEqual(staged_meta, direct_meta)
            names = sorted(os.listdir(direct))
            self.assertEqual(sorted(os.listdir(staged)), names)
            self.assertTrue({"master.m3u8", "p0.m3u8", "pa0.m3u8", "pa1.m3u8", "init_0.mp4", "init_1.mp4",
                             "init_2.mp4", "sub0.vtt", "sub1.vtt"} <= set(names), names)
            match, mismatch, errors = filecmp.cmpfiles(direct, staged, names, shallow=False)
            self.assertEqual((mismatch, errors), ([], []))
            for name in names:
                if name.endswith(".m3u8"):
                    self.assertNotIn("stage", read(os.path.join(staged, name)), name)
            for playlist in ("master.m3u8", "p0.m3u8", "pa0.m3u8", "pa1.m3u8"):
                r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", os.path.join(staged, playlist),
                                    "-map", "0", "-f", "null", "-"], capture_output=True, text=True, timeout=120)
                self.assertEqual((r.returncode, r.stderr.strip()), (0, ""), playlist)


class KeepReady(Base):
    """Помилка повторної підготовки не стирає вже готові серії."""

    def ready_then_fail(self, mounted, fail_on):
        self.mounted = mounted
        self.run_job(rels=("m.mkv",))
        first = read(os.path.join(self.episode(), "p0.m3u8"))
        meta = read(os.path.join(self.library, "k1", "meta.json"))
        done = len(self.runs)

        def fail(where, out, st):
            if len(self.runs) - done == fail_on:
                raise RuntimeError("ffmpeg упав")

        self.on_ffmpeg = fail
        st = self.run_job(rels=("m.mkv", "e2.mkv"))
        self.assertEqual(st["state"], "error")
        self.assertEqual(read(os.path.join(self.library, "k1", "meta.json")), meta)
        self.assertEqual(sorted(os.listdir(os.path.join(self.library, "k1"))), ["0", "meta.json"])
        self.assertEqual(len(os.listdir(self.episode())), len(self.OUTPUT) + 1)
        self.assert_clean()
        return first, read(os.path.join(self.episode(), "p0.m3u8"))

    def test_direct_rebuild_fails_old_episode_returns(self):
        first, now = self.ready_then_fail(mounted=False, fail_on=1)
        self.assertEqual(now, first)

    def test_new_episode_fails_ready_one_stays(self):
        for mounted in (False, True):
            with self.subTest(mounted=mounted):
                if os.path.isdir(os.path.join(self.library, "k1")):
                    W.shutil.rmtree(os.path.join(self.library, "k1"))
                self.ready_then_fail(mounted=mounted, fail_on=2)

    def test_full_disk_keeps_old_episode(self):
        self.mounted = False
        self.run_job()
        first = read(os.path.join(self.episode(), "p0.m3u8"))
        self.free = 0                                        # ffmpeg «успішний», а писати не було куди
        self.assertEqual(self.run_job()["state"], "error")
        self.assertEqual(read(os.path.join(self.episode(), "p0.m3u8")), first)

    def test_leftover_old_copy_is_restored(self):
        self.mounted = False
        self.run_job()
        os.rename(self.episode(), self.episode() + ".old")   # перезапуск посеред перебудови
        os.makedirs(self.episode())

        def fail(where, out, st):
            raise RuntimeError("ffmpeg упав")

        self.on_ffmpeg = fail
        self.run_job()
        self.assertEqual(len(os.listdir(self.episode())), len(self.OUTPUT) + 1)

    def test_first_attempt_failure_removes_everything(self):
        def fail(where, out, st):
            raise RuntimeError("ffmpeg упав")

        self.on_ffmpeg = fail
        self.run_job()
        self.assertFalse(os.path.exists(os.path.join(self.library, "k1")))


if __name__ == "__main__":
    unittest.main()
