"""Перемикання автодокачування під час завантаження нової серії."""
import ast
import pathlib
import types
import unittest
from unittest.mock import AsyncMock, Mock

import kino_auto_state


class ToggleTests(unittest.IsolatedAsyncioTestCase):
    async def test_enable_targets_latest_active_item(self):
        source = pathlib.Path(__file__).resolve().parents[1].joinpath("kinoweb.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "kino_auto_toggle")
        function.decorator_list = []
        engine = Mock()
        ready = {"id": 1, "kind": "series", "guild_id": 1, "src": "https://toloka.to/t1"}
        downloading = {"id": 2, "kind": "series", "guild_id": 1, "src": "https://toloka.to/t2"}
        engine.group_items.return_value = [ready, downloading]
        engine.group_key.return_value = "group"
        db = Mock()
        scope = {"Request": object, "kgate": AsyncMock(return_value=({"id": 1}, None)),
                 "kino_limited": lambda uid: False, "post_form": AsyncMock(return_value={"on": ["1"]}),
                 "item": lambda iid: ready, "kino_engine": engine, "core": types.SimpleNamespace(db=db),
                 "flash": Mock(), "RedirectResponse": Mock(), "json": __import__("json"),
                 "find_src": AsyncMock(), "kino": types.SimpleNamespace(KinoError=Exception),
                 "httpx": types.SimpleNamespace(HTTPError=Exception), "kino_auto_state": kino_auto_state,
                 "NO_AUTO": ""}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])), str(pathlib.Path(__file__)), "exec"), scope)
        await scope["kino_auto_toggle"](object(), 1)
        engine.group_items.assert_called_once_with(db, ready, states=("ready", "downloading", "processing"))
        self.assertEqual(db.x.call_args_list[1].args[1][-1], 2)


if __name__ == "__main__":
    unittest.main()
