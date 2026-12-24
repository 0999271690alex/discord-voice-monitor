"""Імпорт PUBG без доступу до API та справжньої бази."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import httpx
import pubg
import pubgdata


class MatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(pubg.SCHEMA * 2)
        self.url = "https://telemetry-cdn.pubg.com/steam/game-telemetry.json"
        self.mids = {"A": ["m"], "B": ["m"], "C": ["m"]}
        self.calls = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.addAsyncCleanup(self.client.aclose)
        self.enterContext(patch("pubgdata.asyncio.sleep"))

    def respond(self, request):
        path = request.url.path
        self.calls.append(path)
        if path.endswith("/players"):
            ids = request.url.params["filter[playerIds]"].split(",")
            return httpx.Response(200, json={"data": [
                {"id": a, "relationships": {"matches": {"data": [{"id": m} for m in self.mids[a]]}}}
                for a in ids if a in self.mids]})
        self.assertNotIn("authorization", request.headers)
        if path.endswith("/missing"):
            return httpx.Response(404)
        if request.url.host == "telemetry-cdn.pubg.com":
            return httpx.Response(200, json=[
                {"_T": "LogPlayerAttack", "attacker": {"accountId": "A"}, "attackType": "Weapon",
                 "weapon": {"itemId": "Item_Weapon_HK416_C"}},
                {"_T": "LogPlayerRevive", "reviver": {"accountId": "A"}, "victim": {"accountId": "B"}},
                {"_T": "LogMatchEnd"}])
        inc = [{"id": "event", "type": "asset", "attributes": {"name": "telemetry", "URL": self.url}}]
        for rank, players in enumerate([["A", "B", "unknown-id"], ["C"]], 1):
            inc.append({"type": "roster", "id": str(rank), "attributes": {"stats": {"rank": rank}},
                        "relationships": {"participants": {"data": [{"id": a} for a in players]}}})
            for a in players:
                inc.append({"type": "participant", "id": a, "attributes": {"stats": {
                    "name": "friend" if a == "unknown-id" else a, "playerId": a, "winPlace": 0 if a == "A" else rank,
                    "kills": 5, "damageDealt": 205, "timeSurvived": 130}}})
        attrs = {"matchType": "official", "isCustomMatch": path.endswith("/custom"), "gameMode": "squad-fpp",
                 "createdAt": "2026-01-01T14:00:00Z", "duration": 240, "mapName": "Erangel_Main"}
        return httpx.Response(200, json={"data": {"attributes": attrs, "relationships": {
            "assets": {"data": [{"id": "event"}]}}}, "included": inc})

    async def test_late_link_and_rosters(self):
        await pubgdata.sync(self.db, self.client, ["A"])
        await pubgdata.sync(self.db, self.client, ["A", "B", "C"])
        await pubgdata.sync(self.db, self.client, ["A", "B", "C"])
        self.assertEqual(sum("/matches/" in p for p in self.calls), 2)
        self.assertEqual(self.db.execute("SELECT account_id,place,team_rank,roster FROM pubg_matches "
                                        "JOIN pubg_details USING(match_id,account_id) ORDER BY account_id").fetchall(),
                         [("A", 0, 1, "1"), ("B", 1, 1, "1"), ("C", 2, 2, "2")])
        team, revives, weapons = self.db.execute("SELECT team,revives,weapons FROM pubg_details "
                                                 "WHERE account_id='A'").fetchone()
        self.assertNotIn("unknown-id", team)
        self.assertEqual(len(json.loads(team)), 3)
        self.assertEqual(revives, 1)
        self.assertEqual(json.loads(weapons), {"M416": 1})

    async def test_missing_account_skip_retry_and_pending(self):
        self.mids["A"] = ["custom", "missing", "m"]
        await pubgdata.sync(self.db, self.client, ["A", "B", "D"])
        await pubgdata.sync(self.db, self.client, ["A", "B", "D"])
        self.assertEqual(sum(p.endswith("/custom") for p in self.calls), 1)
        self.assertEqual(sum(p.endswith("/missing") for p in self.calls), 2)
        self.assertEqual(self.db.execute("SELECT account_id,status,pending FROM pubg_health ORDER BY account_id").fetchall(),
                         [("A", "partial", 1), ("B", "ok", 0), ("D", "error", 0)])
        del self.mids["B"]
        await pubgdata.sync(self.db, self.client, ["B"])
        last_ok, status = self.db.execute("SELECT last_ok,status FROM pubg_health WHERE account_id='B'").fetchone()
        self.assertGreater(last_ok, 0)
        self.assertEqual(status, "error")

    async def test_bad_asset_and_backfill(self):
        self.url = "https://telemetry-cdn.pubg.com.example.org/a.json"
        self.db.execute("INSERT INTO pubg_matches(match_id,account_id,mode) VALUES ('m','A','duo')")
        await pubgdata.sync(self.db, self.client, ["A"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.db.execute("SELECT duration,revives,weapons FROM pubg_details").fetchone(),
                         (240, None, None))
        self.assertEqual(self.db.execute("SELECT status FROM pubg_health").fetchone(), ("ok",))

    async def test_capped_and_incomplete_telemetry(self):
        with patch("pubgdata.LIMIT", 2), self.assertRaises(ValueError):
            await pubgdata._telemetry(self.client, self.url, {"A"})
        with self.assertRaises(ValueError):
            pubgdata._events(b"[]", {"A"})
