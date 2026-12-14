"""Інструкція Tailscale для «Тесту швидкості»: посилання лише з середовища, повідомлення вміщується в Discord."""
import ast
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def guide_fn(owner=123):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "kinospeed.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name == "_ts_guide")
             or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "TS_PREFIX")]
    ns = {"os": os, "W": SimpleNamespace(dirs=SimpleNamespace(owner=owner))}
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), "<ts>", "exec"), ns)
    return ns["_ts_guide"]


class TailscaleGuideTests(unittest.TestCase):
    def test_link_comes_from_env_and_message_fits(self):
        link = "https://login.tailscale.com/admin/invite/TESTLINK"
        with patch.dict(os.environ, {"TAILSCALE_INVITE_URL": link}):
            text = guide_fn()()
        self.assertIn(link, text)
        self.assertLessEqual(len(text), 1990)

    def test_foreign_or_missing_link_is_not_sent(self):
        for value in ("", "https://evil.example/x"):
            with patch.dict(os.environ, {"TAILSCALE_INVITE_URL": value}):
                text = guide_fn()()
            self.assertNotIn("evil.example", text)
            self.assertIn("<@123>", text)

    def test_no_owner_still_gives_a_hint(self):
        with patch.dict(os.environ, {"TAILSCALE_INVITE_URL": ""}):
            self.assertIn("власника сервера", guide_fn(owner=0)())


if __name__ == "__main__":
    unittest.main()
