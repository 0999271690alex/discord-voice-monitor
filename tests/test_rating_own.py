"""«Статистика роздач»: додане в кінозал людьми теж рахується, а «тиждень» не приписує йому все, що віддано раніше."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(prefix="vm-own-"), "t.db"))    # лише тимчасова база
os.environ.setdefault("GUILD_ID", "5000")

try:
    import bot as core
    import kinonew
except Exception:  # noqa: BLE001 — сайт може не імпортуватись без залежностей/оточення
    kinonew = None

OWN, AUTO, ALIEN = ("%040x" % i for i in (41, 42, 43))


def torrent(h, up, tags="", added=None, name="Dune.Part.Two.2024.1080p"):
    return {"hash": h, "uploaded": up, "tags": tags, "size": 4 << 30, "name": name, "progress": 1,
            "added_on": int(added if added is not None else time.time() - 30 * 86400)}


@unittest.skipIf(kinonew is None, "сайт не імпортується в цьому оточенні")
class OwnUploads(unittest.TestCase):
    def setUp(self):
        self.assertIn("vm-", os.environ["DB_PATH"])
        core.db.x("DELETE FROM meta WHERE key LIKE 'seedlog:%' OR key LIKE 'upday:%' OR key LIKE 'autoseed_tmdb3:%'")
        core.db.x("DELETE FROM kino_items")
        self.engine = kinonew.kino_engine
        self.item(1, OWN)

    def item(self, iid, h, title="Дюна: Частина друга", state="ready"):
        core.db.x("INSERT INTO kino_items(id,guild_id,title,year,kind,state,ts,hash,tmdb_id,release,poster)"
                  " VALUES(?,5000,?,2024,'movie',?,?,?,693134,'x','https://image.tmdb.org/t/p/w342/d.jpg')",
                  (iid, title, state, int(time.time()), h))

    def snap(self, *ts):
        self.engine.snap_uploads(core.db, list(ts), {"alltime_ul": 0, "alltime_dl": 0})

    def row(self, h):
        return json.loads(core.db.meta(f"seedlog:{h}") or "{}")

    def test_library_torrents_are_logged_next_to_autoseeds(self):
        self.snap(torrent(OWN, 5 << 30), torrent(AUTO, 1 << 30, "autoseed, tl7"), torrent(ALIEN, 9 << 30))
        self.assertEqual((self.row(OWN)["own"], self.row(OWN)["up0"], self.row(OWN).get("auto")), (1, 5 << 30, None))
        self.assertEqual((self.row(AUTO)["auto"], self.row(AUTO).get("own")), (1, None))
        self.assertEqual(self.row(ALIEN), {})                    # торент не з кінозалу й не автороздача
        day = json.loads(core.db.meta("upday:" + time.strftime("%Y-%m-%d")))
        self.assertEqual(set(day["t"]), {OWN, AUTO})
        self.snap(torrent(OWN, 7 << 30))
        self.assertEqual(self.row(OWN)["up0"], 5 << 30)          # точка відліку не зсувається

    def test_removed_then_added_again(self):
        self.snap(torrent(OWN, 5 << 30), torrent(AUTO, 1, "autoseed"))
        self.snap(torrent(AUTO, 1, "autoseed"))
        self.assertGreater(self.row(OWN)["gone"], 0)
        self.snap(torrent(OWN, 1 << 20, added=time.time()))      # додали знову: лічильник qBittorrent почався з нуля
        r = self.row(OWN)                                       # «за весь час» не губиться
        self.assertEqual((r["gone"], r["up"], r["up0"], self.row(AUTO)["gone"]), (0, (5 << 30) + (1 << 20), 5 << 30, 0))
        day = json.loads(core.db.meta("upday:" + time.strftime("%Y-%m-%d")))
        self.assertEqual(day["t"][OWN], r["up"])

    def test_counter_restart_keeps_history(self):
        first = time.time() - 30 * 86400
        self.snap(torrent(OWN, 30 << 30, added=first))
        self.snap(torrent(OWN, 3 << 30, added=time.time()))      # додали серії: торент видалили й додали знову
        self.assertEqual(self.row(OWN)["up"], 33 << 30)
        self.snap(torrent(OWN, 4 << 30, added=self.row(OWN)["added"]))
        self.assertEqual(self.row(OWN)["up"], 34 << 30)          # перенесене не додається вдруге
        self.engine.seedlog_gone(core.db, torrent(OWN, 4 << 30, added=self.row(OWN)["added"]))
        self.assertEqual(self.row(OWN)["up"], 34 << 30)

    def test_counter_rolled_back_after_crash_is_not_doubled(self):
        added = time.time() - 30 * 86400
        self.snap(torrent(OWN, 30 << 30, added=added))
        self.snap(torrent(OWN, 29 << 30, added=added))           # той самий торент, лічильник трохи відкотився
        self.assertEqual(self.row(OWN)["up"], 29 << 30)

    def test_empty_answer_marks_nothing_gone(self):
        self.snap(torrent(OWN, 5 << 30))
        self.snap()
        self.assertEqual(self.row(OWN)["gone"], 0)

    def test_adopted_autoseed_stays_auto(self):
        core.db.set_meta(f"seedlog:{AUTO}", json.dumps({"name": "a", "up": 2 << 30, "size": 1, "gone": 0}))  # рядок старого коду
        self.item(2, AUTO)
        self.snap(torrent(AUTO, 3 << 30), torrent(OWN, 1))
        r = self.row(AUTO)
        self.assertEqual((r["auto"], r["own"], r["up0"], r["page"]), (1, 1, 3 << 30, 0))   # тегу нема — і сторінки роздачі нема

    def page(self, period, ts):
        K = kinonew.K

        class Q:
            async def call(self, *a, **k):
                return type("R", (), {"json": lambda s: {"server_state": {"alltime_ul": 30 << 30, "alltime_dl": 8 << 30}}})()

            async def all(self):
                return ts
        req = type("Req", (), {"url": type("U", (), {"query": ""})(), "headers": {}, "session": {}, "scope": {}})()
        tl = {"ratio": "2.5", "up": "1 GB", "down": "1 GB", "bonus": "0 B"}
        with mock.patch.object(K, "kgate", mock.AsyncMock(return_value=({"id": 1}, None))), \
                mock.patch.object(kinonew.kino_engine, "qbit", lambda: Q()), \
                mock.patch.object(kinonew.kino, "worker", mock.AsyncMock(return_value=tl)), \
                mock.patch.object(kinonew.W.dirs, "is_admin", return_value=False), \
                mock.patch.object(K, "kpage", lambda title, body, user: body):
            return asyncio.run(kinonew.kino_rating(req, period))

    def test_page_lists_library_film_without_claiming_old_uploads_for_the_week(self):
        week_ago = time.strftime("%Y-%m-%d", time.localtime(time.time() - 8 * 86400))
        core.db.set_meta(f"upday:{week_ago}", json.dumps({"ul": 1 << 30, "dl": 0, "t": {AUTO: 0}}))    # знімок старого коду
        auto = torrent(AUTO, 5 << 30, "autoseed", name="Other.Film.2023.1080p")
        html = self.page("all", [torrent(OWN, 20 << 30), auto])
        self.assertIn("Дюна: Частина друга", html)
        self.assertIn('href="/kino/1"', html)
        self.assertIn("20,0", html)                                  # за весь час — усе, що віддав торент
        self.assertIn("Зараз роздаємо <b>2</b>", html)
        self.assertNotIn("забрали в кінозал", html)                  # додали самі, а не забрали з роздач сервера
        def top(html):                                               # лише список «Що віддали найбільше», без «Технічних деталей»
            return html.split("Що віддали найбільше")[-1].split('<details class="kn-tech"')[0]
        week = top(self.page("week", [torrent(OWN, 20 << 30), auto]))
        self.assertIn("5,0", week)
        self.assertNotIn("20,0", week)                               # віддане до того, як почали рахувати, — не «за тиждень»
        self.assertIn("3,0", top(self.page("week", [torrent(OWN, 23 << 30), auto])))

    def test_film_taken_from_seeds_before_tracking_is_not_called_idle(self):
        week_ago = time.strftime("%Y-%m-%d", time.localtime(time.time() - 8 * 86400))
        core.db.set_meta(f"upday:{week_ago}", json.dumps({"ul": 1 << 30, "dl": 0, "t": {AUTO: 0}}))
        core.db.set_meta(f"seedlog:{OWN}", json.dumps({"name": "x", "up": 40 << 30, "size": 4 << 30, "gone": 0,  # старий код
                                                       "added": int(time.time() - 30 * 86400)}))
        html = self.page("week", [torrent(OWN, 40 << 30), torrent(AUTO, 5 << 30, "autoseed", name="Other.Film.2023.1080p")])
        self.assertNotIn("майже не качали", html)               # за тиждень про нього ще нічого не відомо
        self.assertIn("Додане в кінозал рахуємо з", html)

    def test_autoseed_taken_into_library_still_counts_as_taken(self):
        core.db.set_meta(f"seedlog:{AUTO}", json.dumps({"name": "Film.2024", "up": 1 << 30, "size": 4 << 30, "gone": 0,
                                                        "added": int(time.time())}))
        self.item(2, AUTO, title="Інший фільм")
        html = self.page("all", [torrent(AUTO, 2 << 30, added=time.time())])
        self.assertIn("забрали в кінозал за весь час: <b>1</b>", html)

    def test_title_and_poster_come_from_library(self):
        x = {"hash": OWN, "name": "Dune.Part.Two.2024.1080p", "meta": {}}
        it, _ = kinonew.K.seed_item(x)
        self.assertEqual((it["title"], it["tmdb_id"], it["year"]), ("Дюна: Частина друга", 693134, 2024))
        self.assertTrue(it["poster"].startswith("https://image.tmdb.org/"))
        it, _ = kinonew.K.seed_item({**x, "meta": {"tmdb": {"title": "Дюна 2", "id": 5}}})   # в автороздачі є свій опис
        self.assertEqual(it["title"], "Дюна 2")


if __name__ == "__main__":
    unittest.main()
