"""Музичний чат: посилання в каналі MUSIC_CHAT заграє без команди. Мережі й Діскорду немає: бот.py береться з вихідника
(лише потрібні функції), музичний бот і повідомлення підмінені."""
import ast
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import musiccontrol as m

TRACK = "https://youtu.be/dQw4w9WgXcQ"
PLAYLIST = "https://www.youtube.com/playlist?list=PL1"


def load_bot_part(ns):
    """Підтягнути з bot.py константи й функції музичного чату (сам bot.py імпортувати не можна: він підключається до БД)."""
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    names = {"MUSIC_CHAT", "MUSIC_HINT", "_NO_PINGS"}
    funcs = {"music_channel", "ensure_music_hint", "music_link_drop"}
    body = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets):
            body.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in funcs:
            node.decorator_list = []
            body.append(node)
    assert len(body) == len(names) + len(funcs), "не всі шматки знайдено в bot.py"
    exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), "bot.py", "exec"), ns)


def bot_reply(**fields):
    return httpx.Response(200, json={"ok": True, "state": "queued", "pos": 3, "channel": "Музика", "count": 1,
                                     "title": "Пісня", **fields})


class ParseTests(unittest.TestCase):
    def test_single_link(self):
        for raw in (TRACK, f"  {TRACK}\n", f"<{TRACK}>", f" <{TRACK}> ", PLAYLIST, "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
                    "https://music.youtube.com/watch?v=dQw4w9WgXcQ", "https://soundcloud.com/artist/track"):
            self.assertEqual(m.chat_link(raw), raw.strip().strip("<>").strip(), raw)

    def test_not_a_bare_link(self):
        for raw in (f"послухай {TRACK}", f"{TRACK} класна", f"{TRACK} {TRACK}", f"{TRACK}\nще", f"<{TRACK}", f"{TRACK}>",
                    "<>", "", "   ", None, 5, "https://evil.example/watch?v=1", "http://youtu.be/dQw4w9WgXcQ",
                    "https://www.youtube.com/@someone", "https://youtu.be", f"[x]({TRACK})"):
            self.assertIsNone(m.chat_link(raw), raw)


class PlayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("_last", "_recent"):
            self.enterContext(patch.dict(getattr(m, name), clear=True))
        self.enterContext(patch.object(m, "_pending", set()))
        self.post = self.enterContext(patch.object(m.httpx.AsyncClient, "post", new=AsyncMock(return_value=bot_reply())))

    async def play(self, content=TRACK, uid=7):
        m._last.clear()
        return await m.play_from_chat(uid, 5000, content)

    async def test_body_and_text(self):
        res = await self.play()
        self.assertEqual((res["ok"], res["text"]), (True, "Додано в чергу: Пісня · 3-й у черзі"))
        self.assertEqual(self.post.call_args.kwargs["json"], {"guild": 5000, "user": 7, "url": TRACK})
        m._recent.clear()
        self.post.return_value = bot_reply(state="started")
        self.assertEqual((await self.play(f"<{TRACK}>"))["text"], "Увімкнено в #Музика: Пісня")

    async def test_single_track_from_playlist_link(self):
        await self.play("https://www.youtube.com/watch?v=abc&list=PLxxx&index=4")
        self.assertEqual(self.post.call_args.kwargs["json"]["url"], "https://www.youtube.com/watch?v=abc")
        self.assertNotIn("all", self.post.call_args.kwargs["json"])

    async def test_playlist(self):
        self.post.return_value = bot_reply(count=12)
        res = await self.play(PLAYLIST)
        self.assertEqual(res["text"], "Додано в чергу: 12 треків")
        self.assertEqual(self.post.call_args.kwargs["json"], {"guild": 5000, "user": 7, "url": PLAYLIST, "all": True})

    async def test_bot_errors(self):
        cases = [(409, {"ok": False, "error": "not in voice"}, "not in voice"),
                 (404, {"ok": False, "error": "not found"}, "not found"),
                 (409, {"ok": False, "error": "queue full"}, "queue full"),
                 (502, {"ok": False, "error": "weird"}, "offline")]
        for status, payload, code in cases:
            self.post.return_value = httpx.Response(status, json=payload)
            res = await self.play()
            self.assertEqual((res["ok"], res["text"]), (False, m.error_text(code)), code)
            m._recent.clear()
        self.post.return_value = httpx.Response(409, json={"ok": False, "error": "busy", "channel": "Інший"})
        self.assertEqual((await self.play())["text"], "Бот вже грає в #Інший. Зайди туди або дочекайся, поки він звільниться.")
        self.post.side_effect = httpx.ConnectError("down")
        self.assertEqual((await self.play("https://youtu.be/a1"))["text"], m.error_text("offline"))
        self.post.side_effect = httpx.ReadTimeout("slow")
        self.assertEqual((await self.play("https://youtu.be/a2"))["text"], m.error_text("timeout"))

    async def test_rate_and_duplicate(self):
        self.assertTrue((await self.play())["ok"])
        res = await m.play_from_chat(7, 5000, "https://youtu.be/other")            # частіше ніж раз на 3 с
        self.assertEqual((res["ok"], res["error"], res["text"]), (False, "rate", m.error_text("rate")))
        res = await self.play()                                                     # той самий трек за 10 с
        self.assertEqual((res["error"], res["text"]), ("duplicate", m.error_text("duplicate")))
        self.assertTrue((await self.play("https://youtu.be/other1"))["ok"])
        self.assertTrue((await self.play(uid=8))["ok"])                             # інша людина
        self.assertEqual(self.post.await_count, 3)

    async def test_ledger_shared_with_site(self):
        """Той самий облік, що й для сайту: трек, щойно додано з чату, сайт теж вважає дублем."""
        await self.play()
        self.assertIn((7, TRACK), m._recent)

    async def test_not_a_link_never_reaches_bot(self):
        res = await self.play(f"глянь {TRACK}")
        self.assertEqual((res["ok"], res["error"]), (False, "bad url"))
        self.post.assert_not_called()

    async def test_pending_blocks_parallel(self):
        m._pending.add(7)
        self.assertEqual((await self.play())["error"], "rate")
        self.post.assert_not_called()


class FakeMessage:
    def __init__(self, content="", author_bot=False, guild=True, channel="music"):
        self.content = content
        self.author = SimpleNamespace(bot=author_bot, id=77)
        self.guild = SimpleNamespace(id=5000) if guild else None
        self.channel = SimpleNamespace(name=channel, id=9)
        self.replies = []

    async def reply(self, text, **kw):
        note = FakeNote(text)
        self.replies.append((text, kw, note))
        return note


class FakeNote:
    def __init__(self, content):
        self.content = content
        self.edits = []

    async def edit(self, **kw):
        self.edits.append(kw)


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.play = AsyncMock(return_value={"ok": True, "text": "Додано в чергу: Пісня · 3-й у черзі"})
        self.view = object()
        mc = SimpleNamespace(chat_link=m.chat_link, play_from_chat=self.play, error_text=m.error_text)
        self.ns = {"discord": discord, "os": SimpleNamespace(getenv=lambda k, d=None: d), "musiccontrol": mc,
                   "bot": SimpleNamespace(intents=SimpleNamespace(message_content=True)),
                   "site_view": lambda path, label: self.view if path == "/music" else None,
                   "log": SimpleNamespace(warning=lambda *a, **k: None, exception=lambda *a, **k: None,
                                          info=lambda *a, **k: None)}
        load_bot_part(self.ns)
        self.handler = self.ns["music_link_drop"]

    async def test_success(self):
        msg = FakeMessage(f"<{TRACK}>")
        await self.handler(msg)
        text, kw, note = msg.replies[0]
        self.assertEqual((text, kw["mention_author"]), ("⏳ Шукаю трек…", False))
        self.play.assert_awaited_once_with(77, 5000, f"<{TRACK}>")
        self.assertEqual(note.edits[0]["content"], "🎶 Додано в чергу: Пісня · 3-й у черзі")
        self.assertIs(note.edits[0]["view"], self.view)
        self.assertNotIn("delete_after", note.edits[0])

    async def test_error_disappears_after_minute(self):
        self.play.return_value = {"ok": False, "error": "not in voice", "text": m.error_text("not in voice")}
        msg = FakeMessage(TRACK)
        await self.handler(msg)
        edit = msg.replies[0][2].edits[0]
        self.assertEqual((edit["content"], edit["delete_after"]), ("⚠ " + m.error_text("not in voice"), 60))

    async def test_crash_still_answers(self):
        self.play.side_effect = RuntimeError("boom")
        msg = FakeMessage(TRACK)
        await self.handler(msg)
        edit = msg.replies[0][2].edits[0]
        self.assertEqual((edit["content"], edit["delete_after"]), ("⚠ " + m.error_text("offline"), 60))

    async def test_ignored(self):
        cases = [FakeMessage(TRACK, author_bot=True), FakeMessage(TRACK, guild=False), FakeMessage(TRACK, channel="general"),
                 FakeMessage(f"послухай {TRACK}"), FakeMessage("привіт всім"), FakeMessage(""),
                 FakeMessage("https://evil.example/watch?v=1")]
        for msg in cases:
            await self.handler(msg)
            self.assertEqual(msg.replies, [], msg.content)
        self.play.assert_not_awaited()
        self.ns["bot"].intents.message_content = False            # без Message Content Intent бот тексту не бачить
        msg = FakeMessage(TRACK)
        await self.handler(msg)
        self.assertEqual(msg.replies, [])
        self.play.assert_not_awaited()

    async def test_reply_failure_does_not_play(self):
        class Broken(FakeMessage):
            async def reply(self, *a, **k):
                raise discord.HTTPException(SimpleNamespace(status=403, reason="no"), "no")
        await self.handler(Broken(TRACK))
        self.play.assert_not_awaited()


class FakeHintMessage:
    def __init__(self, mid, pinned=False, fail=None):
        self.id = mid
        self.pinned = pinned
        self.edits = []
        self.pins = 0
        self.fail = fail

    async def edit(self, **kw):
        self.edits.append(kw)

    async def pin(self, **kw):
        if self.fail:
            raise self.fail
        self.pins += 1
        self.pinned = True


class FakeChannel:
    def __init__(self, cid=9, name="music"):
        self.id, self.name = cid, name
        self.sent = []
        self.messages = {}
        self.next_id = 100
        self.pin_fail = None

    async def send(self, text, **kw):
        msg = FakeHintMessage(self.next_id, fail=self.pin_fail)
        self.next_id += 1
        self.sent.append((text, kw))
        self.messages[msg.id] = msg
        return msg

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="nf"), "gone")
        return self.messages[mid]


class HintTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.meta = {}
        self.db = SimpleNamespace(meta=self.meta.get, set_meta=lambda k, v: self.meta.__setitem__(k, str(v)))
        self.view = object()
        self.logs = []
        self.ns = {"discord": discord, "os": SimpleNamespace(getenv=lambda k, d=None: d), "db": self.db,
                   "musiccontrol": m, "bot": SimpleNamespace(), "site_view": lambda path, label: self.view,
                   "log": SimpleNamespace(warning=lambda *a, **k: self.logs.append(a), exception=lambda *a, **k: None,
                                          info=lambda *a, **k: self.logs.append(a))}
        load_bot_part(self.ns)
        self.ch = FakeChannel()
        self.guild = SimpleNamespace(id=5000, text_channels=[FakeChannel(1, "general"), self.ch])
        self.hint = self.ns["ensure_music_hint"]

    async def test_creates_and_pins(self):
        await self.hint(self.guild)
        self.assertEqual(len(self.ch.sent), 1)
        text, kw = self.ch.sent[0]
        self.assertTrue(text.startswith("🎵 Музика: встав сюди посилання на YouTube, YouTube Music, SoundCloud чи Spotify"))
        self.assertIn("/play теж працює.", text)
        self.assertIs(kw["view"], self.view)
        self.assertEqual(self.meta["music_hint:5000"], "9:100")
        self.assertEqual((self.ch.messages[100].pins, self.ch.messages[100].pinned), (1, True))

    async def test_second_start_edits_not_resends(self):
        await self.hint(self.guild)
        await self.hint(self.guild)
        self.assertEqual(len(self.ch.sent), 1)
        msg = self.ch.messages[100]
        self.assertEqual(len(msg.edits), 1)
        self.assertEqual(msg.pins, 1)                   # уже закріплено: нового системного «закріпив» не створюємо

    async def test_deleted_message_is_resent(self):
        await self.hint(self.guild)
        del self.ch.messages[100]
        await self.hint(self.guild)
        self.assertEqual(len(self.ch.sent), 2)
        self.assertEqual(self.meta["music_hint:5000"], "9:101")
        self.assertTrue(self.ch.messages[101].pinned)

    async def test_channel_changed_or_garbage_meta(self):
        for saved in ("77:100", "garbage", "9:", ":", "9:x"):
            self.meta["music_hint:5000"] = saved
            self.ch.sent.clear()
            await self.hint(self.guild)
            self.assertEqual(len(self.ch.sent), 1, saved)
            self.assertTrue(self.meta["music_hint:5000"].startswith("9:"), saved)

    async def test_no_pin_permission_only_logs(self):
        self.ch.pin_fail = discord.Forbidden(SimpleNamespace(status=403, reason="no"), "no")
        await self.hint(self.guild)
        self.assertEqual(self.meta["music_hint:5000"], "9:100")
        self.assertTrue(any("pin skipped" in str(a[0]) for a in self.logs))

    async def test_pin_limit_only_logs(self):
        self.ch.pin_fail = discord.HTTPException(SimpleNamespace(status=400, reason="50 pins"), "limit")
        await self.hint(self.guild)
        self.assertTrue(any("pin failed" in str(a[0]) for a in self.logs))

    async def test_no_channel_does_nothing(self):
        self.guild.text_channels = [FakeChannel(1, "general")]
        await self.hint(self.guild)
        self.assertEqual(self.meta, {})


if __name__ == "__main__":
    unittest.main()
