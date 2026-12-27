"""Картка «Усе в кінозалі»: призупинений торент не має виглядати як «качається… чекаю сідів»."""
import ast
import asyncio
import json
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

NAMES = {"item_status", "pause_kind", "bar_html", "_auto_paused", "resume_pending", "_ensure_loop", "_resume_after_restart"}


def load(meta):
    source = Path(__file__).resolve().parents[1] / "kinoweb.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    body = [n for n in tree.body
            if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in ("STATE_UA", "PROCESS_STAGE_UA", "HOLD_KEY", "AUTO_KEY")
                                                  for t in n.targets))]
    db = types.SimpleNamespace(meta=lambda k: meta.get(k))
    import kino
    ns = dict(kino=kino, PAUSE_TEXT=kino.PAUSE_TEXT, core=types.SimpleNamespace(db=db, fmt_dur=lambda s: f"{s}с"), json=json, asyncio=asyncio, _thr={"task": None, "last": 0.0},
              fmt_time=lambda s: f"{s}с", _throttle_loop=Mock())
    exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), str(source), "exec"), ns)
    return ns


class Row(dict):
    def keys(self):
        return list(super().keys())


def row(**kw):
    base = dict(state="downloading", pct=0.65, speed=0, eta=0, stage=None, error=None, hash="h1")
    base.update(kw)
    return Row(base)


class ItemStatusPause(unittest.TestCase):
    def test_waiting_for_seeds_unchanged(self):
        st, pct, bar = load({})["item_status"](row())
        self.assertIn("чекаю сідів", st)
        self.assertEqual((pct, bar), (65, True))

    def test_pause_kind_matrix(self):
        """(у списку автопаузи, hold, speed<0) → вид паузи для запису."""
        cases = [
            (True, False, 0, "auto"), (True, False, -1, "auto"),
            (True, True, 0, "hold"), (True, True, -1, "hold"),
            (False, False, -1, "qbit"), (False, True, -1, "qbit"),
            (False, False, 0, None), (False, True, 0, None),
        ]
        for inlist, hold, speed, want in cases:
            meta = {"seed_paused": json.dumps(["h1"] if inlist else ["zzz"])}
            if hold:
                meta["seed_hold"] = "1"
            ns = load(meta)
            with self.subTest(inlist=inlist, hold=hold, speed=speed):
                self.assertEqual(ns["pause_kind"](row(speed=speed)), want)
                st, pct, _ = ns["item_status"](row(speed=speed))
                if want:
                    self.assertTrue(st.startswith("На паузі 65% · "), st)
                    self.assertIn(ns["PAUSE_TEXT"][want][0], st)
                    self.assertNotIn("чекаю сідів", st)
                    self.assertNotIn("качається", st)
                    self.assertIn('class="bar paused"', ns["bar_html"](row(speed=speed), pct))
                else:
                    self.assertNotIn("На паузі", st)
                    self.assertNotIn("paused", ns["bar_html"](row(speed=speed), pct))

    def test_texts(self):
        t = load({})["PAUSE_TEXT"]
        self.assertEqual(t["auto"][0], "чекає, поки диск встигне")
        self.assertEqual(t["hold"][0], "зупинено вручну")
        self.assertEqual(t["qbit"][0], "зупинено на сервері")
        for k, (short, full) in t.items():
            self.assertNotIn("qBittorrent", short + full)
        self.assertIn("Бот напише в Діскорді", t["auto"][1])          # обіцянка Діскорду лише для автопаузи
        self.assertNotIn("Діскорд", t["hold"][1] + t["qbit"][1])

    def test_not_downloading_never_paused(self):
        self.assertIsNone(load({"seed_paused": json.dumps(["h1"])})["pause_kind"](row(state="ready", speed=-1)))

    def test_other_hash_not_paused(self):
        st, _, _ = load({"seed_paused": json.dumps(["zzz"])})["item_status"](row(speed=2 * 2**20, eta=60))
        self.assertIn("качається 65%", st)
        self.assertIn("МБ/с", st)


class ResumeAfterRestart(unittest.IsolatedAsyncioTestCase):
    async def test_pending_starts_loop(self):
        ns = load({"seed_paused": json.dumps(["h1"])})
        started = []
        ns["_throttle_loop"] = lambda: started.append(1) or asyncio.sleep(0)
        await ns["_resume_after_restart"]()
        await asyncio.sleep(0)
        self.assertEqual(started, [1])

    async def test_nothing_pending_or_hold_does_nothing(self):
        for meta in ({}, {"seed_paused": "[]"}, {"seed_hold": "1", "seed_paused": json.dumps(["h1"])}):
            ns = load(meta)
            ns["_throttle_loop"] = Mock(side_effect=AssertionError)
            await ns["_resume_after_restart"]()


EMBED_META = {}


class RealImportAndEmbed(unittest.IsolatedAsyncioTestCase):
    def test_startup_hook_registered_in_real_app(self):
        import kinoweb
        import web
        hooks = list(getattr(web.app.router, "on_startup", []))
        self.assertIn(kinoweb._resume_after_restart, hooks)

    async def test_startup_hook_starts_loop_when_pending(self):
        import kinoweb
        started = []
        saved = (kinoweb.resume_pending, kinoweb._ensure_loop)
        kinoweb.resume_pending = lambda: True
        kinoweb._ensure_loop = lambda: started.append(1)
        try:
            await kinoweb._resume_after_restart()
        finally:
            kinoweb.resume_pending, kinoweb._ensure_loop = saved
        self.assertEqual(started, [1])

    def test_discord_embed_paused(self):
        source = Path(__file__).resolve().parents[1] / "bot.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("kino_bar", "kino_embed")]
        emb = types.SimpleNamespace(description=None, color=None, set_thumbnail=lambda **k: None)
        ns = dict(discord=types.SimpleNamespace(Embed=lambda **k: emb), KINO_COLOR=0, kino=types.SimpleNamespace(gb=lambda b: "1 ГБ", PAUSE_TEXT=__import__("kino").PAUSE_TEXT),
                  kino_new_eps=lambda it: "", fmt_dur=lambda s: f"{s}с", json=json, db=types.SimpleNamespace(meta=lambda k: EMBED_META.get(k)), sqlite3=types.SimpleNamespace(Row=dict))
        exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), str(source), "exec"), ns)
        base = dict(title="T", year=None, kind="movie", state="downloading", poster=None, added_by=1, size=1, pct=0.5, eta=0, release=None, channel_id=1, msg_id=1, overview=None, error=None, stage=None)
        base["hash"] = "h1"
        it = Row(base, speed=-1)
        import kino
        for meta, why in (({}, kino.PAUSE_TEXT["qbit"][0]), ({"seed_paused": '["h1"]'}, kino.PAUSE_TEXT["auto"][0]),
                          ({"seed_paused": '["h1"]', "seed_hold": "1"}, kino.PAUSE_TEXT["hold"][0])):
            EMBED_META.clear()
            EMBED_META.update(meta)
            ns["kino_embed"](it)
            self.assertIn("На паузі", emb.description)
            self.assertIn(why, emb.description)
            self.assertNotIn("МБ/с", emb.description)
        EMBED_META.clear()
        ns["kino_embed"](Row(base, speed=2 * 2**20, eta=60))
        self.assertIn("Качається", emb.description)
        self.assertNotIn("-", emb.description.split("\n")[-1].split("МБ/с")[0][-4:])


if __name__ == "__main__":
    unittest.main()
