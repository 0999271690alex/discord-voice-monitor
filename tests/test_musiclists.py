"""Власні плейлисти (musiclists) і «Моя історія»: права, ліміти, порядок, «▶ усе», CSRF. Без мережі й Діскорду."""
import sqlite3
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import musiccontrol as mc
import musiclists as ml
import musicview

GUILD = 5000
A, B = 11, 12


class FakeDB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.c.row_factory = sqlite3.Row
        ml.init(self)
        ml.init(self)                                   # міграція ідемпотентна

    def q(self, sql, params=()):
        return self.c.execute(sql, params).fetchall()

    def x(self, sql, params=()):
        return self.c.execute(sql, params).lastrowid


class FakeRequest:
    def __init__(self, data, csrf="tok", origin=None):
        self.headers = {"content-type": "application/json", "host": "site.test", **({"origin": origin} if origin else {})}
        self.session = {"kcsrf": csrf}
        self._data = data

    async def json(self):
        return self._data


def names(uid):
    return {A: "Аня", B: "Богдан"}.get(uid, "?")


def plays_table():
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    mem.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY, guild_id, user_id, title, url, uploader, started, played, skipped)")
    rows = [
        (1, GUILD, A, "Перша", "https://www.youtube.com/watch?v=aaaaaaaaaaa", "Гурт", 100),
        (2, GUILD, A, "Друга <b>x</b>", "https://youtu.be/bbbbbbbbbbb", "Хтось", 200),
        (3, GUILD, A, "Чужий хост", "https://evil.example/x", "", 300),
        (4, GUILD, A, "📻 Ефір", "https://youtu.be/ccccccccccc", "", 400),
        (5, GUILD, B, "Трек Б", "https://youtu.be/ddddddddddd", "Б", 500),
        (6, GUILD, A, "З плейлиста", "https://www.youtube.com/watch?v=eeeeeeeeeee&list=PL1&index=4", "", 600),
        (7, 6000, A, "Інший сервер", "https://youtu.be/fffffffffff", "", 700),
    ]
    mem.executemany("INSERT INTO plays VALUES(?,?,?,?,?,?,?,0,0)", rows)

    def query(sql, params=()):
        return mem.execute(sql, params).fetchall()
    return query


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fake = types.SimpleNamespace(same_origin=lambda r: r.headers.get("origin", "http://site.test").endswith("site.test"))
        self.enterContext(patch.dict(sys.modules, {"kinoweb": fake}))
        for cache in (mc._last, mc._recent, ml._hits):
            self.enterContext(patch.dict(cache, clear=True))
        self.db = FakeDB()
        self.music_q = plays_table()
        self.bot = self.enterContext(patch.object(mc.httpx.AsyncClient, "post", new=AsyncMock(
            return_value=httpx.Response(200, json={"ok": True, "state": "queued", "pos": 2, "channel": "Музика",
                                                   "count": 1, "title": "Т"}))))

    async def call(self, action, uid=A, csrf="tok", origin=None, **data):
        ml._hits.clear()
        mc._last.clear()
        result = await ml.post(action, FakeRequest({**data, "csrf": csrf}, origin=origin), uid, GUILD, self.db,
                               self.music_q, names)
        return result if isinstance(result, dict) else (result.status_code, __import__("json").loads(result.body))

    async def ok(self, action, **kw):
        result = await self.call(action, **kw)
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result["ok"])
        return result

    async def bad(self, status, action, **kw):
        result = await self.call(action, **kw)
        self.assertIsInstance(result, tuple, result)
        self.assertEqual(result[0], status, result)
        self.assertFalse(result[1]["ok"])
        return result[1]

    async def new_list(self, name="Мій", uid=A):
        return (await self.ok("create", name=name, uid=uid))["list"]["id"]


class Names(unittest.TestCase):
    def test_clean_name(self):
        self.assertEqual(ml.clean_name("  Вечірка \n 2026 "), "Вечірка 2026")
        self.assertEqual(ml.clean_name("<img src=x onerror=alert(1)>"), "<img src=x onerror=alert(1)>")  # зберігаємо як текст
        self.assertEqual(ml.clean_name("я" * 40), "я" * 40)
        for bad in ("", "   ", "я" * 41, "a\x00b", "a\u200bb", "a\u202eb", None, 5, ["x"]):
            self.assertIsNone(ml.clean_name(bad), bad)


class Lists(Base):
    async def test_create_rename_delete_limits(self):
        lid = await self.new_list("Спокійне")
        renamed = await self.ok("rename", list=lid, name="  Нове   імʼя ")
        self.assertEqual(renamed["list"]["name"], "Нове імʼя")
        for bad in ("", "x" * 41, "a\x00", 5):
            await self.bad(400, "create", name=bad)
            await self.bad(400, "rename", list=lid, name=bad)
        for n in range(19):
            await self.new_list(f"L{n}")
        self.assertEqual((await self.bad(409, "create", name="21-й"))["error"], "lists limit")
        await self.new_list("Інша людина", uid=B)                 # ліміт на людину, не загальний
        await self.ok("delete", list=lid)
        await self.new_list("Знову можна")
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_list_items")[0]["n"], 0)

    async def test_delete_removes_items(self):
        lid = await self.new_list()
        await self.ok("add", list=lid, play=1)
        await self.ok("delete", list=lid)
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_list_items")[0]["n"], 0)
        await self.bad(404, "delete", list=lid)

    async def test_add_sources_and_rules(self):
        lid = await self.new_list()
        await self.ok("add", list=lid, play=1)
        again = await self.bad(409, "add", list=lid, play=1)
        self.assertEqual(again["error"], "dup")
        await self.ok("add", list=lid, play=2)
        added = await self.ok("add", list=lid, play=6)               # посилання з list=… → лише трек
        self.assertEqual(added["list"]["count"], 3)
        urls = [r["url"] for r in self.db.q("SELECT url FROM music_list_items ORDER BY pos")]
        self.assertEqual(urls[2], "https://www.youtube.com/watch?v=eeeeeeeeeee")
        await self.bad(404, "add", list=lid, play=3)                 # хост не з білого списку
        await self.bad(404, "add", list=lid, play=4)                 # радіо
        await self.bad(404, "add", list=lid, play=7)                 # інший сервер
        await self.bad(404, "add", list=lid, play=999)
        await self.bad(400, "add", list=lid, play="1")
        await self.bad(400, "add", list=lid, play=True)
        await self.bad(400, "add", list=lid, url="https://youtu.be/ddddddddddd")   # довільне посилання від браузера не приймаємо
        await self.bad(404, "add", list=lid, token="aaaaaaaaaaa")    # токен не з показаних добірок
        with patch.object(mc.ytm_public, "_known", {"zzzzzzzzzzz"}), patch.object(mc.ytm_public, "_sections", {
                "t": {"tracks": [{"id": "zzzzzzzzzzz", "title": "Хіт", "artist": "Він", "cover": "https://i.ytimg.com/a.jpg"},
                                 ]}}):
            await self.ok("add", list=lid, token="zzzzzzzzzzz")
        last = self.db.q("SELECT * FROM music_list_items ORDER BY pos DESC LIMIT 1")[0]
        self.assertEqual((last["title"], last["artist"], last["url"], last["pos"]),
                         ("Хіт", "Він", "https://www.youtube.com/watch?v=zzzzzzzzzzz", 4))

    async def test_add_current_track(self):
        lid = await self.new_list()
        snap = [{"title": "Грає", "url": "https://youtu.be/nnnnnnnnnnn", "artist": "Гурт", "cover": ""}]
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=snap)):
            await self.ok("add", list=lid, now=True)
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=[])):
            self.assertEqual((await self.bad(404, "add", list=lid, now=True))["error"], "silent")
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=None)):
            self.assertEqual((await self.bad(502, "add", list=lid, now=True))["error"], "offline")

    async def test_item_limit(self):
        lid = await self.new_list()
        for n in range(ml.MAX_ITEMS - 1):
            self.db.x("INSERT INTO music_list_items(list_id,pos,title,url) VALUES(?,?,?,?)", (lid, n + 1, "t", f"https://youtu.be/x{n}"))
        await self.ok("add", list=lid, play=1)
        self.assertEqual((await self.bad(409, "add", list=lid, play=2))["error"], "items limit")

    async def test_order_and_remove(self):
        lid = await self.new_list()
        for play in (1, 2, 6):
            await self.ok("add", list=lid, play=play)

        def order():
            return [r["title"] for r in self.db.q("SELECT title FROM music_list_items WHERE list_id=? ORDER BY pos", (lid,))]
        ids = {r["title"]: r["id"] for r in self.db.q("SELECT id, title FROM music_list_items")}
        self.assertEqual(order(), ["Перша", "Друга <b>x</b>", "З плейлиста"])
        await self.ok("move", list=lid, item=ids["З плейлиста"], dir=-1)
        self.assertEqual(order(), ["Перша", "З плейлиста", "Друга <b>x</b>"])
        await self.ok("move", list=lid, item=ids["Перша"], dir=-1)           # з краю: нічого не міняється
        await self.ok("move", list=lid, item=ids["Друга <b>x</b>"], dir=1)
        self.assertEqual(order(), ["Перша", "З плейлиста", "Друга <b>x</b>"])
        await self.ok("move", list=lid, item=ids["Перша"], dir=1)
        self.assertEqual(order(), ["З плейлиста", "Перша", "Друга <b>x</b>"])
        for bad in (0, 2, "1", None, True):
            await self.bad(400, "move", list=lid, item=ids["Перша"], dir=bad)
        removed = await self.ok("remove", list=lid, item=ids["Перша"])
        self.assertEqual([i["title"] for i in removed["list"]["items"]], ["З плейлиста", "Друга <b>x</b>"])
        self.assertEqual([r["pos"] for r in self.db.q("SELECT pos FROM music_list_items ORDER BY pos")], [1, 2])
        await self.bad(404, "remove", list=lid, item=ids["Перша"])
        await self.bad(400, "remove", list=lid, item="x")

    async def test_save_queue(self):
        snap = [{"title": f"Т{n % 3}", "url": f"https://youtu.be/q{n % 3:010d}", "artist": "", "cover": ""} for n in range(6)]
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=snap)):
            made = await self.ok("save-queue", name="Моя черга")
        self.assertEqual((made["list"]["name"], made["list"]["count"]), ("Моя черга", 3))      # однакові треки злито
        self.assertEqual(made["text"], "Чергу збережено як «Моя черга»: 3 треки")
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=snap)):
            auto = await self.ok("save-queue")
            self.assertTrue(auto["list"]["name"].startswith("Черга "))
            await self.bad(400, "save-queue", name="x" * 41)
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=[])):
            self.assertEqual((await self.bad(404, "save-queue"))["error"], "silent")
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=None)):
            self.assertEqual((await self.bad(502, "save-queue"))["error"], "offline")
        self.assertEqual(len(ml.overview(self.db, GUILD, A, names)["mine"]), 2)

    async def test_xss_names_are_plain_text(self):
        evil = "<script>alert(1)</script>"
        lid = await self.new_list(evil)
        data = ml.overview(self.db, GUILD, A, names)
        self.assertEqual(data["mine"][0]["name"], evil)                  # JSON віддає рядок як є; сторінка ставить textContent
        self.assertEqual(ml.detail(self.db, GUILD, A, lid, names)["list"]["name"], evil)
        self.assertEqual(names(A), "Аня")


class Access(Base):
    async def asyncSetUp(self):
        self.lid = await self.new_list("Приватний")
        await self.ok("add", list=self.lid, play=1)
        self.item = self.db.q("SELECT id FROM music_list_items")[0]["id"]

    async def test_private_list_is_invisible(self):
        self.assertIsNone(ml.detail(self.db, GUILD, B, self.lid, names))
        self.assertEqual(ml.overview(self.db, GUILD, B, names)["friends"], [])
        self.assertEqual(ml.overview(self.db, GUILD, B, names)["mine"], [])
        for action, extra in (("rename", {"name": "Хак"}), ("delete", {}), ("share", {"shared": True}),
                              ("add", {"play": 2}), ("remove", {"item": self.item}), ("move", {"item": self.item, "dir": 1}),
                              ("play", {}), ("play", {"item": self.item})):
            result = await self.bad(404, action, uid=B, list=self.lid, **extra)
            self.assertEqual(result["error"], "missing", action)
        self.bot.assert_not_called()
        self.assertEqual(self.db.q("SELECT name, shared FROM music_lists")[0]["name"], "Приватний")
        self.assertEqual(len(self.db.q("SELECT * FROM music_list_items")), 1)

    async def test_other_guild_is_invisible(self):
        self.assertIsNone(ml.detail(self.db, 6000, A, self.lid, names))

    async def test_shared_list_readable_playable_not_editable(self):
        shared = await self.ok("share", list=self.lid, shared=True)
        self.assertTrue(shared["list"]["shared"])
        friends = ml.overview(self.db, GUILD, B, names)["friends"]
        self.assertEqual([(f["name"], f["author"], f["author_id"], f["mine"]) for f in friends], [("Приватний", "Аня", str(A), False)])
        self.assertEqual(ml.overview(self.db, GUILD, A, names)["friends"], [])          # свої в блоці друзів не дублюються
        seen = ml.detail(self.db, GUILD, B, self.lid, names)["list"]
        self.assertEqual((seen["mine"], [i["title"] for i in seen["items"]]), (False, ["Перша"]))
        for action, extra in (("rename", {"name": "Хак"}), ("delete", {}), ("share", {"shared": False}),
                              ("add", {"play": 2}), ("remove", {"item": self.item}), ("move", {"item": self.item, "dir": 1})):
            result = await self.bad(403, action, uid=B, list=self.lid, **extra)
            self.assertEqual(result["error"], "not yours", action)
        self.assertEqual(len(self.db.q("SELECT * FROM music_list_items")), 1)
        played = await self.ok("play", uid=B, list=self.lid)
        self.assertTrue(played["ok"])
        self.assertEqual(self.bot.call_args.kwargs["json"]["user"], B)                  # грає від імені того, хто натиснув
        await self.ok("share", list=self.lid, shared=False)
        self.assertEqual(ml.overview(self.db, GUILD, B, names)["friends"], [])
        await self.bad(404, "play", uid=B, list=self.lid)

    async def test_item_of_other_list_is_not_reachable(self):
        mine = await self.new_list("Мій Б", uid=B)
        await self.bad(404, "remove", uid=B, list=mine, item=self.item)                 # item чужого плейлиста
        await self.bad(404, "move", uid=B, list=mine, item=self.item, dir=1)
        await self.bad(404, "play", uid=B, list=mine, item=self.item)

    async def test_csrf_origin_session(self):
        await self.bad(403, "create", csrf="wrong", name="x")
        await self.bad(403, "create", csrf="", name="x")
        await self.bad(403, "delete", csrf="wrong", list=self.lid)
        await self.bad(403, "play", csrf="wrong", list=self.lid)
        await self.bad(403, "create", origin="https://evil.example", name="x")
        await self.bad(403, "create", uid=0, name="x")
        req = FakeRequest({"name": "x"})                                                # без csrf у тілі
        self.assertEqual((await ml.post("create", req, A, GUILD, self.db, self.music_q, names)).status_code, 403)
        req = FakeRequest({"name": "x", "csrf": "tok"})
        req.headers["content-type"] = "text/plain"
        self.assertEqual((await ml.post("create", req, A, GUILD, self.db, self.music_q, names)).status_code, 400)
        await self.bad(404, "nonsense", name="x")
        self.assertEqual(len(self.db.q("SELECT * FROM music_lists")), 1)

    async def test_rate_limit(self):
        ml._hits.clear()
        results = []
        for _ in range(ml.RATE_N + 1):
            results.append(await ml.post("rename", FakeRequest({"list": self.lid, "name": "Н", "csrf": "tok"}), A, GUILD,
                                         self.db, self.music_q, names))
        self.assertTrue(all(isinstance(r, dict) for r in results[:-1]))
        self.assertEqual(results[-1].status_code, 429)
        self.assertIsInstance(await ml.post("rename", FakeRequest({"list": self.lid, "name": "Н", "csrf": "tok"}), B, GUILD,
                                            self.db, self.music_q, names), type(results[-1]))   # у B свій ліміт (чужий плейлист → 404)


class PlayAll(Base):
    async def fill(self, count=3):
        lid = await self.new_list()
        for n in range(count):
            self.db.x("INSERT INTO music_list_items(list_id,pos,title,url,artist,cover) VALUES(?,?,?,?,?,?)",
                      (lid, n + 1, f"Т{n}", f"https://youtu.be/{n:011d}", "Гурт", ""))
        return lid

    async def test_whole_list_in_order(self):
        lid = await self.fill(5)
        first = self.db.q("SELECT id FROM music_list_items ORDER BY pos")[0]["id"]
        await self.ok("move", list=lid, item=first, dir=1)                              # Т1, Т0, Т2, Т3, Т4
        self.bot.reset_mock()
        self.bot.return_value = httpx.Response(200, json={"ok": True, "state": "started", "channel": "Музика", "count": 5, "title": "Т1"})
        result = await self.ok("play", list=lid)
        body = self.bot.call_args.kwargs["json"]
        self.assertEqual([i["title"] for i in body["items"]], ["Т1", "Т0", "Т2", "Т3", "Т4"])
        self.assertEqual((body["guild"], body["user"]), (GUILD, A))
        self.assertNotIn("url", body)
        self.assertEqual(result["text"], "Увімкнено в #Музика: 5 треків")
        self.assertEqual(self.bot.await_count, 1)  # один запит, не 5

    async def test_single_item_and_trim(self):
        lid = await self.fill(3)
        second = self.db.q("SELECT id FROM music_list_items ORDER BY pos")[1]["id"]
        await self.ok("play", list=lid, item=second)
        self.assertEqual(self.bot.call_args.kwargs["json"], {"guild": GUILD, "user": A, "url": "https://youtu.be/00000000001"})
        big = await self.fill(150)
        self.bot.return_value = httpx.Response(200, json={"ok": True, "state": "queued", "pos": 2, "channel": "М", "count": 100, "title": "Т"})
        result = await self.ok("play", list=big)
        self.assertEqual(len(self.bot.call_args.kwargs["json"]["items"]), 100)
        self.assertIn("лише перші 100", result["text"])

    async def test_empty_throttle_duplicate_and_errors(self):
        empty = await self.new_list("Порожній")
        self.assertEqual((await self.bad(404, "play", list=empty))["error"], "empty")
        lid = await self.fill(2)
        await self.ok("play", list=lid)
        again = await ml.post("play", FakeRequest({"list": lid, "csrf": "tok"}), A, GUILD, self.db, self.music_q, names)
        self.assertEqual(again.status_code, 429)                                        # частіше ніж раз на 3 с
        mc._last.clear()
        again = await ml.post("play", FakeRequest({"list": lid, "csrf": "tok"}), A, GUILD, self.db, self.music_q, names)
        self.assertEqual(again.status_code, 429)                                        # той самий плейлист за 10 с
        mc._recent.clear()
        self.bot.return_value = httpx.Response(409, json={"ok": False, "error": "not in voice"})
        self.assertEqual((await self.bad(409, "play", list=lid))["text"], "Спершу зайди в голосовий канал у Діскорді 🎧")
        mc._recent.clear()
        self.bot.side_effect = httpx.ConnectError("down")
        await self.bad(502, "play", list=lid)
        await self.bad(404, "play", list=10**9)
        await self.bad(404, "play", list="1")
        await self.bad(404, "play", list=None)


class Texts(Base):
    async def test_messages(self):
        lid = await self.new_list("Вечір")
        await self.ok("add", list=lid, play=1)
        item = self.db.q("SELECT id FROM music_list_items")[0]["id"]
        removed = await self.ok("remove", list=lid, item=item)
        self.assertEqual((removed["title"], removed["text"]), ("Перша", "Прибрано з «Вечір»: Перша"))
        self.assertEqual((await self.bad(404, "remove", list=lid, item=item))["error"], "gone")
        self.assertEqual((await self.bad(404, "move", list=lid, item=item, dir=1))["error"], "gone")
        self.assertEqual((await self.bad(404, "play", list=lid, item=item))["error"], "gone")
        self.assertEqual((await self.ok("share", list=lid, shared=True))["text"], "Тепер плейлист бачать друзі")
        self.assertEqual((await self.ok("share", list=lid, shared=False))["text"], "Тепер плейлист бачиш тільки ти")
        self.bot.return_value = httpx.Response(400, json={"ok": False, "error": "bad request"})
        await self.ok("add", list=lid, play=1)
        bad = await self.bad(400, "play", list=lid)
        self.assertIn("Бот не прийняв цей плейлист", bad["text"])

    async def test_nfc_and_partial_snapshot(self):
        self.assertEqual(ml.clean_name("a\u0301"), "\u00e1")          # нормалізація NFC
        snap = mc.Snapshot([{"title": "Т", "url": "https://youtu.be/aaaaaaaaaaa", "artist": "", "cover": ""}])
        snap.partial = True
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=snap)):
            made = await self.ok("save-queue", name="Ч")
        self.assertIn("Це не вся черга", made["text"])
        raw = {"playing": True, "title": "А", "url": "https://youtu.be/aaaaaaaaaaa", "queue_total": 30,
               "queue": [{"title": "Б", "url": "https://youtu.be/bbbbbbbbbbb"}] * 5}
        with patch.object(mc.httpx.AsyncClient, "get", new=AsyncMock(return_value=httpx.Response(200, json=raw))):
            self.assertTrue((await mc.queue_snapshot(GUILD)).partial)


class Ids(Base):
    async def test_snowflake_is_string_and_radio_is_refused(self):
        big = 351234567890123457
        self.db.x("INSERT INTO music_lists(guild_id,user_id,name,shared,created_at) VALUES(?,?,?,1,1)", (GUILD, big, "Великий id"))
        data = ml.overview(self.db, GUILD, A, names)
        self.assertEqual(data["friends"][0]["author_id"], "351234567890123457")
        self.assertEqual(__import__("json").loads(__import__("json").dumps(data))["friends"][0]["author_id"], "351234567890123457")
        lid = await self.new_list()
        radio = mc.Snapshot([{"title": "Далі", "url": "https://youtu.be/bbbbbbbbbbb", "artist": "", "cover": ""}])
        radio.radio_now = True
        with patch.object(mc, "queue_snapshot", AsyncMock(return_value=radio)):
            result = await self.bad(404, "add", list=lid, now=True)
        self.assertEqual(result["error"], "bad track")
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_list_items")[0]["n"], 0)
        raw = {"playing": True, "title": "📻 Радіо", "url": "https://youtu.be/aaaaaaaaaaa", "queue": [{"title": "Далі", "url": "https://youtu.be/bbbbbbbbbbb"}]}
        with patch.object(mc.httpx.AsyncClient, "get", new=AsyncMock(return_value=httpx.Response(200, json=raw))):
            snap = await mc.queue_snapshot(GUILD)
        self.assertTrue(snap.radio_now)
        self.assertEqual([t["title"] for t in snap], ["Далі"])


class Snapshot(unittest.IsolatedAsyncioTestCase):
    async def test_parsing(self):
        raw = {"playing": True, "title": "Зараз", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa&list=PL1", "artist": "Гурт",
               "thumb": "https://i.ytimg.com/x.jpg", "queue": [
                   {"title": "Далі", "url": "https://youtu.be/bbbbbbbbbbb", "artist": "Х", "thumb": "https://evil.example/a.jpg"},
                   {"title": "📻 Радіо", "url": "https://youtu.be/ccccccccccc"},
                   {"title": "Радіо 2", "url": "https://youtu.be/ddddddddddd", "radio": True},
                   {"title": "Чужий", "url": "https://evil.example/a"}, {"title": "", "url": "https://youtu.be/eeeeeeeeeee"}, "x"]}
        with patch.object(mc.httpx.AsyncClient, "get", new=AsyncMock(return_value=httpx.Response(200, json=raw))) as get:
            out = await mc.queue_snapshot(GUILD)
        self.assertEqual(get.call_args.kwargs["params"], {"guild": GUILD, "full": 1})
        self.assertEqual([t["title"] for t in out], ["Зараз", "Далі"])
        self.assertEqual(out[0]["url"], "https://www.youtube.com/watch?v=aaaaaaaaaaa")  # без list=
        self.assertEqual((out[0]["cover"], out[1]["cover"]), ("https://i.ytimg.com/x.jpg", ""))
        for reply, expected in ((httpx.Response(200, json={"playing": False}), []), (httpx.Response(500, json={}), None),
                                (httpx.Response(200, content=b"<html>"), None), (httpx.Response(200, json=[1]), None)):
            with patch.object(mc.httpx.AsyncClient, "get", new=AsyncMock(return_value=reply)):
                self.assertEqual(await mc.queue_snapshot(GUILD), expected)
        with patch.object(mc.httpx.AsyncClient, "get", new=AsyncMock(side_effect=httpx.ConnectError("x"))):
            self.assertIsNone(await mc.queue_snapshot(GUILD))


class History(unittest.TestCase):
    def test_only_own_deduped_and_escaped(self):
        query = plays_table()
        html = musicview.history_html(query, GUILD, A, str)
        self.assertIn("Друга &lt;b&gt;x&lt;/b&gt;", html)
        self.assertNotIn("<b>x</b>", html)
        self.assertNotIn("Трек Б", html)                    # чужа історія
        self.assertNotIn("Інший сервер", html)
        self.assertNotIn("Ефір", html)                      # радіо
        self.assertLess(html.index("З плейлиста"), html.index("Перша"))   # найновіше зверху
        self.assertIn('data-play="1"', html)
        self.assertEqual(html.count('class="m-play"'), 4)    # ▶ є в усіх рядках цієї людини
        self.assertIn("Тут зʼявляться", musicview.history_html(query, GUILD, 99, str))
        self.assertIn("Тут зʼявляться", musicview.history_html(query, GUILD, 0, str))

    def test_limit_50_and_consecutive_duplicates(self):
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        mem.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY, guild_id, user_id, title, url, uploader, started)")
        for n in range(120):
            mem.execute("INSERT INTO plays VALUES(?,?,?,?,?,?,?)", (n + 1, GUILD, A, f"Т{n}", f"https://youtu.be/{n // 2:011d}", "", n))
        html = musicview.history_html(lambda s, p=(): mem.execute(s, p).fetchall(), GUILD, A, str)
        self.assertEqual(html.count('class="m-row"'), 50)   # однакові поспіль (по два) зведено в один


if __name__ == "__main__":
    unittest.main()
