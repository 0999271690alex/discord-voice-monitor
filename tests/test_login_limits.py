"""Вхід за ніком: ліміт на клієнта, однакові відповіді для будь-якого ніка чужим, 10 хв тиші після «Ні».
Справжній застосунок через httpx.ASGITransport, тимчасова база, ЛС підмінені."""
import asyncio
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
with patch.dict(os.environ, {"DB_PATH": os.path.join(_TMP.name, "t.db")}):
    import httpx
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    import bot
    import kinoweb as K
    import web as W

GUILD, OWNER, OLYA, MAKS = 5000, 1000, 1001, 1002
PEOPLE = {OWNER: ("Власник", "boss"), OLYA: ("Оля", "olia_ua"), MAKS: ("Максим", "maks")}
TV_UA = "Mozilla/5.0 (Linux; Android 9) AppleWebKit/537.36 KinoTV/1 v15 TV"
HOME, OTHER, TAILNET = "203.0.113.5", "198.51.100.7", "100.100.1.2"


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        W.dirs.members = {u: {"name": n, "avatar": None, "roles": [1], "user": nick} for u, (n, nick) in PEOPLE.items()}
        W.dirs.role_names, W.dirs.roles, W.dirs.owner = {1: W.KINOLOH_ROLE}, {}, OWNER
        W.dirs.ts = time.time() + 10 ** 7                  # довідник «свіжий» — до Discord не ходимо
        K._login_rate.clear()
        bot.db.x("DELETE FROM kino_login")
        bot.db.x("DELETE FROM meta")
        self.dms, self.dm_ok = [], True

        async def send(uid, token, code, where="кінозал"):
            self.dms.append((uid, token))
            return self.dm_ok

        for target, name, value in ((W, "guild_id", lambda: GUILD), (K, "send_login_dm", send)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def client(self, ip=HOME, app=None, **headers):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app or W.app, client=(ip, 5000)),
                              base_url="https://testserver", headers=headers)
        self.addAsyncCleanup(c.aclose)
        return c

    async def login(self, c, nick=None, uid=None, **headers):
        page = await c.get("/kino/login", headers=headers)
        csrf = re.search(r'(?:name="csrf" value|data-csrf)="([^"]+)"', page.text).group(1)   # другий — клавіатура ТВ
        data = {"csrf": csrf, **({"nick": nick} if uid is None else {"uid": str(uid)})}
        r = await c.post("/kino/login", data=data, headers=headers)
        await asyncio.gather(*K._tasks)                    # ЛС чужим ідуть у фоні
        return r

    async def look(self, c, **headers):
        """Те, що бачить людина після POST: сторінка очікування без коду й ключів + відповідь перевірки."""
        page = (await c.get("/kino/login/wait", headers=headers)).text
        page = re.sub(r'(name="csrf" value=")[^"]+|(class="k-code">)[^<]+', r"\1\2…", page)
        # відлік секунд у двох запитів може різнитись на межі секунди — порівнюємо сторінки без нього
        page = re.sub(r'(data-ttl=")\d+|(data-cd=)\d+|\b\d:\d\d\b', r"\1\2…", page)
        return page, (await c.get("/kino/login/check")).json()

    def older(self, seconds):
        bot.db.x("UPDATE kino_login SET ts=ts-?", (seconds,))

    async def press(self, uid, verdict, token):
        edit = AsyncMock()
        inter = SimpleNamespace(type=bot.discord.InteractionType.component, user=SimpleNamespace(id=uid),
                                data={"custom_id": f"kinologin:{verdict}:{token}"},
                                response=SimpleNamespace(edit_message=edit))
        await bot.kino_login_button(inter)
        return edit.await_args.kwargs["content"]

    # ─── однакові відповіді ─────────────────────────────────────────────────

    async def test_known_and_unknown_nick_look_the_same(self):
        for ua in ("Mozilla/5.0", TV_UA):
            K._login_rate.clear()
            bot.db.x("DELETE FROM kino_login")
            seen = []
            for nick, ip in (("olia_ua", HOME), ("nobody_here", OTHER)):
                c = self.client(ip)
                r = await self.login(c, nick, **{"user-agent": ua})
                first = (r.status_code, r.headers.get("location"), r.content)
                page, check = await self.look(c, **{"user-agent": ua})
                again = await self.login(c, nick, **{"user-agent": ua})          # той самий браузер ще раз
                other = await self.login(self.client("192.0.2.9"), nick, **{"user-agent": ua})   # інший, за <60 с
                seen.append((first, page.replace(nick, "НІК"), check, again.status_code,
                             again.headers.get("location"), other.status_code, other.text))
            self.assertEqual(seen[0], seen[1], ua)
            self.assertEqual(seen[0][0][:2], (303, "/kino/login/wait"))
            self.assertEqual(seen[0][5], 429)
        self.assertEqual({u for u, _ in self.dms}, {OLYA})          # вигаданому ніку ЛС нема кому слати

    async def test_tv_resend_keeps_typed_nick_not_the_members_name(self):
        c = self.client()
        await self.login(c, "olia_ua", **{"user-agent": TV_UA})
        page = (await c.get("/kino/login/wait", headers={"user-agent": TV_UA})).text
        self.assertIn('name="nick" value="olia_ua"', page)
        self.assertNotIn("Оля", page)
        self.assertIn(K.LOGIN_HINT, page)

    async def test_public_response_does_not_wait_for_discord_or_show_dm_failure(self):
        gate = asyncio.Event()

        async def slow(uid, token, code, where="кінозал"):
            await gate.wait()
            return False

        with patch.object(K, "send_login_dm", slow):
            c = self.client()
            page = await c.get("/kino/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            r = await asyncio.wait_for(c.post("/kino/login", data={"csrf": csrf, "nick": "olia_ua"}), 5)
            self.assertEqual((r.status_code, r.headers["location"]), (303, "/kino/login/wait"))
            with self.assertLogs(W.core.log, "WARNING"):
                gate.set()
                await asyncio.gather(*K._tasks)
        self.assertEqual((await c.get("/kino/login/check")).json(), {"state": "pending"})

    async def test_tailnet_keeps_old_errors(self):
        c = self.client(TAILNET)
        r = await self.login(c, "nobody_here")
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/kino/login?e=nick"))
        self.dm_ok = False
        r = await self.login(c, "olia_ua")
        self.assertEqual(r.status_code, 502)
        self.assertEqual(bot.db.q("SELECT COUNT(*) FROM kino_login")[0][0], 0)
        self.dm_ok = True
        self.assertEqual((await self.login(c, uid=MAKS)).headers["location"], "/kino/login/wait")

    async def test_confirmed_login_still_works(self):
        c = self.client()
        await self.login(c, "olia_ua")
        self.assertIn("підтверджено", await self.press(OLYA, "ok", self.dms[0][1]))
        self.assertEqual((await c.get("/kino/login/check")).json(), {"state": "ok", "next": "/kino"})

    # ─── «Ні» → 10 хвилин ───────────────────────────────────────────────────

    async def test_no_blocks_new_requests_for_ten_minutes(self):
        c = self.client()
        await self.login(c, "olia_ua")
        self.assertIn("10 хвилин", await self.press(OLYA, "no", self.dms[0][1]))
        page, check = await self.look(c)
        self.assertEqual(check, {"state": "pending"})                 # чужому «Ні» не показуємо
        self.assertNotIn("відхилено", page)
        self.assertEqual((await self.login(c, "olia_ua")).headers["location"], "/kino/login/wait")
        self.older(61)
        r = await self.login(self.client(OTHER), "olia_ua")          # відповідь звичайна, а ЛС не йде
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/kino/login/wait"))
        self.older(61)
        tail = self.client(TAILNET)
        r = await self.login(tail, uid=OLYA)
        self.assertEqual(r.status_code, 429)
        self.assertIn("нещодавно натиснули", r.text)
        self.assertEqual(len(self.dms), 1)
        await self.login(tail, uid=MAKS)                             # інших це не зачіпає
        bot.db.set_meta(f"kino_login_no:{OLYA}", int(time.time()) - K.LOGIN_NO_BLOCK - 1)
        self.older(61)
        self.assertEqual((await self.login(self.client(OTHER), "olia_ua")).status_code, 303)
        self.assertEqual([u for u, _ in self.dms], [OLYA, MAKS, OLYA])

    async def test_tailnet_sees_its_own_rejection(self):
        c = self.client(TAILNET)
        await self.login(c, "olia_ua")
        await self.press(OLYA, "no", self.dms[0][1])
        self.assertEqual((await c.get("/kino/login/check")).json(), {"state": "no"})
        self.assertIn("Вхід відхилено", (await c.get("/kino/login/wait")).text)

    async def test_finished_wait_page_stops_polling(self):
        c = self.client()
        await self.login(c, "nobody_here")
        self.assertIn('id="kwait"', (await c.get("/kino/login/wait")).text)
        self.older(K.LOGIN_TTL + 1)
        page = (await c.get("/kino/login/wait")).text
        self.assertIn("Час вийшов", page)
        self.assertNotIn('id="kwait"', page)          # інакше kino.js перезавантажував би її без кінця
        with patch.object(K.kinonew, "on_tv", return_value=True):     # ТВ-вигляд тієї ж сторінки
            tv = (await c.get("/kino/login/wait")).text
        self.assertIn("Надіслати ще раз", tv)
        self.assertNotIn('id="kwait"', tv)

    async def test_late_no_also_blocks(self):
        await self.login(self.client(), "olia_ua")
        self.older(600)
        self.assertIn("застарів", await self.press(OLYA, "no", self.dms[0][1]))
        self.assertIsNotNone(bot.db.meta(f"kino_login_no:{OLYA}"))

    # ─── ліміти ─────────────────────────────────────────────────────────────

    async def test_limit_is_per_client(self):
        noisy = self.client(HOME)
        for i in range(K.LOGIN_PER_CLIENT):
            self.assertEqual((await self.login(noisy, f"guess{i}")).status_code, 303)
        r = await self.login(noisy, "guess_more")
        self.assertEqual(r.status_code, 429)
        self.assertIn("Із цієї мережі", r.text)
        self.assertNotIn("уже надіслано", r.text)
        self.assertEqual((await self.login(self.client(OTHER), "olia_ua")).status_code, 303)
        self.assertEqual([u for u, _ in self.dms], [OLYA])

    async def test_ipv6_network_is_one_client(self):
        for i in range(K.LOGIN_PER_CLIENT):
            await self.login(self.client(f"2001:db8:1:2::{i + 1:x}"), f"guess{i}")
        self.assertEqual((await self.login(self.client("2001:db8:1:2:ffff::9"), "olia_ua")).status_code, 429)
        self.assertEqual((await self.login(self.client("2001:db8:1:3::1"), "olia_ua")).status_code, 303)

    async def test_global_backstop_is_honest(self):
        now = time.time()
        K._login_rate.extend((now, f"10.9.0.{i}") for i in range(K.LOGIN_PER_ALL))
        for nick in ("olia_ua", "nobody_here"):
            r = await self.login(self.client(), nick)
            self.assertEqual(r.status_code, 429)
            self.assertIn("Зараз надто багато спроб входу", r.text)
        self.assertEqual(self.dms, [])
        K._login_rate[:] = [(t - 601, c) for t, c in K._login_rate]        # минуло 10 хв
        self.assertEqual((await self.login(self.client(), "olia_ua")).status_code, 303)

    async def test_client_address_cannot_be_spoofed_by_header(self):
        app = ProxyHeadersMiddleware(W.app, trusted_hosts="127.0.0.1")      # як uvicorn --proxy-headers
        cases = (("127.0.0.1", "203.0.113.77", "203.0.113.77"),            # tailscaled пише справжню адресу
                 ("127.0.0.1", "100.100.1.1, 203.0.113.78", "203.0.113.78"),   # дописана клієнтом — не береться
                 ("198.51.100.9", "100.100.1.1", "198.51.100.9"))             # напряму заголовку не віримо
        for peer, forwarded, want in cases:
            bot.db.x("DELETE FROM kino_login")
            c = self.client(peer, app=app, **{"x-forwarded-for": forwarded})
            self.assertEqual((await self.login(c, "olia_ua")).status_code, 303)
            self.assertEqual(bot.db.q("SELECT ip FROM kino_login")[0]["ip"], want)
            self.assertEqual(K._login_rate[-1][1], want)


if __name__ == "__main__":
    unittest.main()
