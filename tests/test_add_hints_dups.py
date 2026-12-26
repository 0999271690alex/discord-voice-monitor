"""Додавання торентів: підказка «скачай .torrent сам», теги-попередження, дублі за infohash."""
import asyncio
import json
import unittest

import kino
import kino_engine

TORRENT = b"d4:infod6:lengthi1000e4:name3:abc12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"ee"


class Resp:
    def __init__(self, code, content=b"", headers=None):
        self.status_code, self.content, self.headers = code, content, headers or {}


class Client:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc = resp, exc

    async def get(self, *a, **k):
        if self.exc:
            raise self.exc
        return self.resp


class FakeDb:
    def __init__(self, rows):
        self.rows, self.marks = rows, {}

    def meta(self, key):
        return self.marks.get(key)

    def set_meta(self, key, value):
        self.marks[key] = value

    def q(self, sql, args=()):
        return self.rows


def run(c):
    return asyncio.run(c)


class ResolveHintTests(unittest.TestCase):
    def setUp(self):
        self._ph = kino_engine._public_host
        kino_engine._public_host = lambda h: True

    def tearDown(self):
        kino_engine._public_host = self._ph

    def resolve(self, client, link="https://site.example/x.torrent"):
        return run(kino_engine.resolve(link, client))

    def test_403_gives_hint(self):
        with self.assertRaises(kino.KinoError) as cm:
            self.resolve(Client(Resp(403, b"<html>cf</html>")))
        self.assertIn("Додати .torrent файлом", str(cm.exception))

    def test_html_200_gives_hint(self):
        with self.assertRaises(kino.KinoError) as cm:
            self.resolve(Client(Resp(200, b"<html>")))
        self.assertIn("Скачай .torrent", str(cm.exception))

    def test_network_error_gives_hint(self):
        import httpx
        with self.assertRaises(kino.KinoError) as cm:
            self.resolve(Client(exc=httpx.ConnectError("x")))
        self.assertIn("Скачай .torrent", str(cm.exception))

    def test_good_torrent_ok(self):
        self.assertEqual(self.resolve(Client(Resp(200, TORRENT)))["release"], "abc")

    def test_private_host_still_blocked(self):
        kino_engine._public_host = lambda h: False
        with self.assertRaises(kino.KinoError) as cm:
            self.resolve(Client(Resp(200, TORRENT)))
        self.assertIn("локальну мережу", str(cm.exception))


class TagTests(unittest.TestCase):
    def tags(self, title):
        r = kino.Release(title=title, link="x", size=1, seeders=5, peers=5, **kino.parse_release(title))
        return kino.tags_for(r)

    def test_no_ukr_warns(self):
        self.assertIn("⚠️ в назві нема укр. озвучки", self.tags("Movie (2020) WEB-DL 1080p Eng"))
        self.assertIn("⚠️ в назві нема укр. озвучки", self.tags("Movie (2020) WEB-DL 1080p Eng | sub Ukr/Eng"))

    def test_ukr_no_warning(self):
        self.assertNotIn("⚠️ в назві нема укр. озвучки", self.tags("Movie (2020) WEB-DL 1080p Ukr/Eng"))

    def test_hardsub(self):
        self.assertIn("⚠️ вшиті субтитри", self.tags("Digger.2026.HC.1080p.WEB-DL.UKRsub"))
        self.assertIn("⚠️ вшиті субтитри", self.tags("Movie 2020 1080p Hardsub"))
        self.assertNotIn("⚠️ вшиті субтитри", self.tags("Movie (2020) WEB-DL 1080p Ukr/Eng"))
        self.assertNotIn("⚠️ вшиті субтитри", self.tags("Archer (2020) 1080p Ukr"))   # «hc» лише як окреме слово

    def test_score_unchanged(self):
        a = kino.Release(title="a", link="x", size=1, seeders=5, peers=5, **kino.parse_release("Movie (2020) 1080p Ukr"))
        self.assertEqual(kino.score(a), 30 + 15 + 5 * 0.6 + 0)


class DuplicateTests(unittest.TestCase):
    def add(self, rows, src=None):
        return run(kino_engine.add(FakeDb(rows), 1, 1, src or {"torrent": TORRENT, "magnet": None, "release": "Movie (2020) 1080p Ukr"}))

    def row(self, **kw):
        d = {"id": 7, "kind": "movie", "state": "ready", "seeding": 0, "title": "Фільм", "year": 2020, "release": "r", "hash": "h"}
        d.update(kw)
        return d

    def test_movie_dup_torrent(self):
        with self.assertRaises(kino_engine.Duplicate) as cm:
            self.add([self.row()])
        self.assertEqual(cm.exception.iid, 7)
        self.assertEqual(str(cm.exception), "Цей торент вже є в кінозалі: Фільм (2020)")

    def test_active_dup(self):
        with self.assertRaises(kino_engine.Duplicate) as cm:
            self.add([self.row(state="downloading")])
        self.assertTrue(cm.exception.active)
        self.assertIn("качається", str(cm.exception))

    def test_magnet_dup(self):
        m = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Movie+2020"
        with self.assertRaises(kino_engine.Duplicate):
            self.add([self.row()], {"torrent": None, "magnet": m, "release": "Movie (2020) 1080p Ukr"})

    def test_is_kino_error(self):
        self.assertTrue(issubclass(kino_engine.Duplicate, kino.KinoError))


def bencode(x) -> bytes:
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(x.items())) + b"e"


PACK = bencode({b"info": {b"name": b"Show", b"piece length": 16384, b"pieces": b"x" * 20, b"files": [
    {b"length": 10, b"path": [b"Show.S01E01.mkv"]}, {b"length": 10, b"path": [b"Show.S01E02.mkv"]},
    {b"length": 1, b"path": [b"sample.mkv"]}, {b"length": 1, b"path": [b"Show.nfo"]}]}})


class SeriesDupTests(unittest.TestCase):
    """Серіал з тим самим торентом: докачуємо лише коли в ньому є ще не скачане (інакше не чіпаємо роздавання)."""

    def setUp(self):
        self._qbit = kino_engine.qbit

        class Q:
            async def all(self):
                raise RuntimeError("пішли докачувати")
        kino_engine.qbit = lambda: Q()

    def tearDown(self):
        kino_engine.qbit = self._qbit

    def add(self, have, left=None):
        meta = None if left is None else json.dumps({"files": [{"n": i, "src": "k7/" + n} for i, n in enumerate(left)]})
        row = {"id": 7, "kind": "series", "state": "ready", "seeding": 1, "title": "Серіал", "year": 2020, "release": "r",
               "hash": "h", "files": json.dumps([{"name": n} for n in have]), "meta": meta}
        return run(kino_engine.add(FakeDb([row]), 1, 1, {"torrent": PACK, "magnet": None, "release": "Show S01 1080p Ukr"}))

    def test_nothing_new_is_duplicate_and_torrent_untouched(self):
        with self.assertRaises(kino_engine.Duplicate) as cm:
            self.add(["Show/Show.S01E01.mkv", "Show/Show.S01E02.mkv"])
        self.assertEqual(cm.exception.iid, 7)

    def test_missing_episode_still_downloads(self):
        with self.assertRaisesRegex(RuntimeError, "докачувати"):
            self.add(["Show/Show.S01E01.mkv"])

    def test_deleted_episode_can_be_downloaded_again(self):
        both = ["Show/Show.S01E01.mkv", "Show/Show.S01E02.mkv"]
        with self.assertRaisesRegex(RuntimeError, "докачувати"):
            self.add(both, left=["Show/Show.S01E02.mkv"])      # перша видалена з кінозалу

    def test_old_torrent_removed_only_after_mark(self):
        h = kino_engine.torrent_info(PACK)["hash"]
        row = {"id": 7, "kind": "series", "state": "ready", "seeding": 1, "title": "Серіал", "year": 2020, "release": "r",
               "hash": h, "files": json.dumps([{"name": "Show/Show.S01E01.mkv"}]), "meta": None}
        db, seen = FakeDb([row]), []

        class Q:
            async def all(self):
                return []

            async def delete(self, got, files=False):
                seen.append((kino_engine.being_readded(db, got), files))
                raise RuntimeError("досить")
        kino_engine.qbit = lambda: Q()
        with self.assertRaisesRegex(RuntimeError, "досить"):
            run(kino_engine.add(db, 1, 1, {"torrent": PACK, "magnet": None, "release": "Show S01 1080p Ukr"}))
        self.assertEqual(seen, [(True, False)])            # мітка вже стоїть; файли не стираються

    def test_unfinished_record_counts_everything_chosen(self):
        rows = [{"state": "processing", "files": json.dumps([{"name": "Show/A.mkv"}, {"name": "Show/B.mkv"}]),
                 "meta": json.dumps({"files": [{"n": 0, "src": "k1/Show/A.mkv"}]})}]
        self.assertEqual(kino_engine.present_names(FakeDb(rows), "h", 0), {"Show/A.mkv", "Show/B.mkv"})


if __name__ == "__main__":
    unittest.main()
