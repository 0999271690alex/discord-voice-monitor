import sqlite3
import unittest
from unittest.mock import patch

import httpx
import rustnames
import steam


class RustNames(unittest.IsolatedAsyncioTestCase):
    async def test_lookup_and_cache(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(steam.SCHEMA)
        server = "8.8.8.8:28015"
        db.execute("INSERT INTO rust_servers VALUES(1,1,?,100,NULL)", (server,))
        item = dict(addr="8.8.8.8:28017", gameport=28015, appid=252490, players=0,
                    max_players=100, name="Example", map="Procedural")
        data = {"response": {"servers": [dict(item, gameport=1234, name="Wrong"), item]}}
        with patch("steam._get", side_effect=[data, httpx.ConnectError("offline")]) as api:
            await rustnames.refresh(db, None, 100)
            self.assertEqual(api.call_args.kwargs["filter"], r"\appid\252490\gameaddr\8.8.8.8:28015")
            self.assertEqual(rustnames.display(db, server), "Example")
            self.assertIn("0/100", rustnames.status(db, server, 100))
            self.assertEqual(rustnames.status(db, server, 800), "")
            await rustnames.refresh(db, None, 190)
            self.assertEqual(api.await_count, 1)
            db.execute("UPDATE rust_servers SET seen=500")
            await rustnames.refresh(db, None, 500)
            self.assertEqual(api.await_count, 2)
            self.assertEqual(rustnames.display(db, server), "Example")
            self.assertEqual(rustnames.status(db, server, 500), "")
