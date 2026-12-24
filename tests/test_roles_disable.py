"""/roles disable забуває лише ролі тижня: решта ролей бота не мають здублюватись."""
import asyncio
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

GID = 990001


class RolesDisable(unittest.TestCase):
    def test_keeps_other_roles_and_failed_deletions(self):
        weekly, stuck = bot.ROLE_DEFS[0].key, bot.ROLE_DEFS[1].key
        keys = {weekly: 1, stuck: 2, "bday": 3, "lvl5": 4, "ach_example": 5}
        bot.db.x("DELETE FROM auto_roles WHERE guild_id=?", (GID,))
        for key, rid in keys.items():
            bot.db.x("INSERT INTO auto_roles(guild_id, key, role_id) VALUES(?, ?, ?)", (GID, key, rid))
        roles = {rid: SimpleNamespace(delete=AsyncMock()) for rid in keys.values()}
        roles[2].delete.side_effect = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "x")
        inter = SimpleNamespace(guild_id=GID, user="t", guild=SimpleNamespace(id=GID, get_role=roles.get),
                                response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        asyncio.run(bot.roles_disable.callback(inter))
        left = {r["key"] for r in bot.db.q("SELECT key FROM auto_roles WHERE guild_id=?", (GID,))}
        self.assertEqual(left, {stuck, "bday", "lvl5", "ach_example"})
        for rid in (3, 4, 5):
            roles[rid].delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
