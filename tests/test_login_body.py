"""Форма входу ще без сесії: великий запит відкидаємо, не читаючи його в пам'ять повністю."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["DB_PATH"] = os.path.join(_TMP.name, "t.db")
os.environ.pop("WATCHDOG_USER", None)
sys.path.insert(0, str(ROOT))

import web as W  # noqa: E402,F401
import kinoweb as K  # noqa: E402


class Huge:
    """Запит, що віддає тіло шматками по 1 МБ і рахує, скільки з нього прочитали."""
    def __init__(self):
        self.pulled, self.session = 0, {}

    async def stream(self):
        for _ in range(1000):
            self.pulled += 1
            yield b"x" * 2**20

    async def body(self):
        raise AssertionError("тіло не можна читати цілим")


class LoginBody(unittest.TestCase):
    def test_huge_body_is_cut_after_first_chunk(self):
        saved = K.same_origin
        K.same_origin = lambda request: True
        K.REQ.set(None)
        try:
            req = Huge()
            resp = asyncio.run(K.kino_login_start(req))
        finally:
            K.same_origin = saved
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(req.pulled, 1)


if __name__ == "__main__":
    unittest.main()
