"""Ліміти Discord (/monhelp, /roles list, /achievements) і картка «Зараз дивляться», що переживає рестарт.
bot.py імпортується з тимчасовою базою; Discord підмінений."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
with patch.dict(os.environ, {"DB_PATH": os.path.join(_TMP.name, "t.db")}):
    import bot


def embed_ok(case, e):
    case.assertLessEqual(len(e), 6000)
    case.assertLessEqual(len(e.description or ""), 4096)
    case.assertLessEqual(len(e.fields), 25)
    for f in e.fields:
        case.assertTrue(1 <= len(f.value) <= 1024, len(f.value))


class ProfileTests(unittest.TestCase):
    @patch.object(bot, "WEB_URL", "https://example.org")
    def test_static_profile(self):
        link = "🎬 Кінозал: https://example.org/kino"
        old = "🎬 Зараз дивляться Серіал S04E05 — приєднуйся: https://example.org/kino/6?n=5"
        for text in ("", old, link, old + "\n\n" + link):
            self.assertEqual(bot.kino_profile_text(text), link)
        base = "🎬 Наш клуб\n\nПро нас"
        self.assertEqual(bot.kino_profile_text(base + "\n\n" + old), base + "\n\n" + link)
        self.assertEqual(bot.kino_profile_text("a" * 395), "a" * 395)


class LimitTests(unittest.TestCase):
    def test_chunk_lines(self):
        self.assertEqual(bot.chunk_lines(["aaa", "bbb", "ccc"], 7), ["aaa\nbbb", "ccc"])
        self.assertEqual(bot.chunk_lines(["x" * 25], 10), ["x" * 10, "x" * 10, "x" * 5])
        self.assertEqual(bot.chunk_lines([], 10), [])

    def test_monhelp(self):
        views = bot.monhelp_views()
        for v in views:
            self.assertLessEqual(v.content_length(), 4000)
            self.assertLessEqual(len(list(v.walk_children())), 40)
        text = "".join(i.content for v in views for i in v.walk_children() if isinstance(i, discord.ui.TextDisplay))
        for part in (bot.HELP_INTRO, bot.HELP_FUN, bot.HELP_SETUP, bot.HELP_ACCESS):
            self.assertIn(part, text)
        self.assertIn(f"роздає {len(bot.ROLE_DEFS)} рол", bot.HELP_ROLES)

    def test_monhelp_growth(self):
        with patch.object(bot, "HELP_FUN", "\n".join(["x" * 100] * 120)):
            for v in bot.monhelp_views():
                self.assertLessEqual(v.content_length(), 4000)

    def test_roles_list_all_held(self):
        role = SimpleNamespace(members=[SimpleNamespace(mention="<@123456789012345678>")])
        for defs in (bot.ROLE_DEFS, bot.ROLE_DEFS * 8):
            with patch.object(bot, "role_for", return_value=role), patch.object(bot, "ROLE_DEFS", defs):
                embeds = bot.roles_list_embeds(SimpleNamespace(id=1))
            for e in embeds:
                embed_ok(self, e)
            self.assertEqual(sum(f.value.count("**") // 2 for e in embeds for f in e.fields), len(defs))

    def test_achievements(self):
        user = SimpleNamespace(id=5, display_name="Я" * 32, display_avatar=SimpleNamespace(url="https://x/a.png"))
        keys = [a.key for a in bot.ACHIEVEMENTS]
        for have in ([], keys[:25], keys):
            earned = {k: 1765000000 for k in have}
            with patch.object(bot, "earned", return_value=earned), patch.object(bot, "fake_achs", return_value=set(have)):
                embeds = bot.achievements_embeds(1, user)
            for e in embeds:
                embed_ok(self, e)
            text = "\n".join([e.description or "" for e in embeds] + [f.value for e in embeds for f in e.fields])
            for a in bot.ACHIEVEMENTS:
                if a.key in earned or not a.secret:
                    self.assertIn(a.name, text)

    def test_send_embeds(self):
        inter = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()),
                                followup=SimpleNamespace(send=AsyncMock()))
        view = object()
        asyncio.run(bot.send_embeds(inter, [discord.Embed(), discord.Embed()], view=view))
        self.assertNotIn("view", inter.response.send_message.call_args.kwargs)
        self.assertIs(inter.followup.send.call_args.kwargs["view"], view)


def http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "x")


class LiveCardTests(unittest.TestCase):
    def setUp(self):
        bot.KINO_LIVE.clear()
        bot.db.x("DELETE FROM meta WHERE key LIKE 'live_card:%'")
        self.msg = SimpleNamespace(id=77, channel=SimpleNamespace(id=9), edit=AsyncMock())
        self.ch = SimpleNamespace(id=9, get_partial_message=lambda mid: self.msg,
                                  send=AsyncMock(return_value=self.msg))
        self.g = SimpleNamespace(id=1, unavailable=False, get_member=lambda u: None)
        self.rows = []
        real_q = bot.db.q
        self.patches = [
            patch.object(bot.db, "q", lambda sql, p=(): self.rows if "kino_live" in sql else real_q(sql, p)),
            patch.object(bot.db, "settings", lambda gid: {"kino_channel": 9}),
            patch.object(bot.bot, "get_guild", lambda gid: self.g),
            patch.object(bot.bot, "get_channel", lambda cid: self.ch),
            patch.object(bot.bot, "change_presence", AsyncMock()),
            patch.object(bot, "kino_bio", AsyncMock()),
            patch.object(bot, "now_ts", lambda: self.now),
        ]
        for p in self.patches:
            p.start()
        self.now = 100000

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def watching(self, started=None):
        self.rows = [dict(item_id=3, n=1, uids="[5]", playing=1, started=started or self.now - 120, ts=self.now,
                          title="Фільм", kind="movie", meta="{}", guild_id=1, poster=None, overview="")]

    def tick(self):
        asyncio.run(bot.kino_live_loop.coro())

    def restart(self):
        bot.KINO_LIVE.clear()

    def saved(self):
        return bot.db.meta("live_card:3:1")

    def test_reused_after_restart(self):
        self.watching()
        self.tick()
        started = json.loads(self.saved())["started"]
        self.restart()
        self.now += 60
        self.watching(started=self.now - 5)                  # сайт теж перезапустився — новий started
        self.tick()
        self.ch.send.assert_awaited_once()                   # другої картки немає
        self.msg.edit.assert_awaited_once()
        self.assertIn(f"<t:{started}:R>", [f.value for f in self.msg.edit.call_args.kwargs["embed"].fields])
        self.assertFalse(self.msg.edit.call_args.kwargs["allowed_mentions"].users)

    def test_closed_while_bot_was_down(self):
        self.watching()
        self.tick()
        self.restart()
        self.now += 600
        self.rows = []
        self.tick()                                          # ще чекаємо, чи не повернеться кімната
        self.msg.edit.assert_not_awaited()
        self.now += bot.LIVE_STALE + 1
        self.tick()
        kw = self.msg.edit.call_args.kwargs
        self.assertIn("Подивились", kw["embed"].title)
        self.assertEqual(kw["embed"].fields[1].value, "2 хв")        # простій бота в тривалість не входить
        self.assertIsNone(self.saved())
        self.assertFalse(bot.KINO_LIVE)

    def test_old_card_closed_and_new_posted(self):
        self.watching()
        self.tick()
        self.restart()
        self.now += bot.LIVE_REUSE + 100
        self.watching()
        self.tick()
        self.assertIn("Подивились", self.msg.edit.call_args.kwargs["embed"].title)
        self.assertEqual(self.ch.send.await_count, 2)

    def test_deleted_message(self):
        self.watching()
        self.tick()
        self.restart()
        self.msg.edit.side_effect = http_error(discord.NotFound, 404)
        self.tick()
        self.tick()
        self.ch.send.assert_awaited_once()
        self.rows = []
        self.tick()
        self.assertIsNone(self.saved())

    def test_missing_channel(self):
        self.watching()
        self.tick()
        self.restart()
        self.rows = []
        with patch.object(bot.bot, "get_channel", lambda cid: None):
            self.tick()
        self.assertIsNone(self.saved())
        self.assertFalse(bot.KINO_LIVE)

    def test_final_edit_retried_then_given_up(self):
        self.watching()
        self.tick()
        self.rows = []
        self.msg.edit.side_effect = http_error(discord.HTTPException, 503)
        self.tick()
        self.assertIsNotNone(self.saved())
        self.now += bot.LIVE_GIVE_UP + 1
        self.tick()
        self.assertIsNone(self.saved())


if __name__ == "__main__":
    unittest.main()
