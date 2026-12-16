import asyncio
import ast
import pathlib
import json
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import httpx
import freegames


class GamerPowerTests(unittest.TestCase):
    def test_active_games_and_deduplication(self):
        data = [
            {"id": 1, "title": "Example (Steam) Giveaway", "type": "Game", "status": "Active",
             "gamerpower_url": "https://www.gamerpower.com/example", "platforms": "PC, Steam"},
            {"id": 2, "title": "Another (itch.io) Giveaway", "type": "Game", "status": "Active",
             "gamerpower_url": "https://www.gamerpower.com/another", "platforms": "PC, Itch.io"},
            {"id": 3, "title": "Bonus", "type": "Loot", "status": "Active",
             "gamerpower_url": "https://www.gamerpower.com/bonus"},
            {"id": 4, "title": "Bad URL", "type": "Game", "status": "Active",
             "gamerpower_url": "https://bad.example/giveaway"},
            {"id": 5, "title": "Skull and Bones Deluxe Edition (Epic Games) Giveaway", "type": "Game",
             "status": "Active", "gamerpower_url": "https://www.gamerpower.com/skull",
             "platforms": "PC, Epic Games Store"},
            {"id": 6, "title": "Another Epic (Epic Games) Giveaway", "type": "Game", "status": "Active",
             "gamerpower_url": "https://www.gamerpower.com/another-epic", "platforms": "PC, Epic Games"},
        ]
        async def steam(_):
            return [{"id": "steam:1", "store": "Steam", "title": "Example", "now": True}]
        async def epic(_):
            return [{"id": "epic:1", "store": "Epic Games", "title": "Skull and Bones Deluxe Edition", "now": True},
                    {"id": "epic:2", "store": "Epic Games", "title": "Another Epic", "now": True}]
        async def run():
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json=data))
            async with httpx.AsyncClient(transport=transport) as client:
                with patch.object(freegames, "steam", steam), patch.object(freegames, "epic", epic):
                    return await freegames.all_free(client)
        games, errors = asyncio.run(run())
        self.assertEqual(errors, [])
        self.assertEqual([g["id"] for g in games], ["epic:1", "epic:2", "steam:1"])

    def test_bad_payload_does_not_hide_other_sources(self):
        async def source(_):
            return [{"id": "ok"}]
        async def run():
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"error": "broken"}))
            async with httpx.AsyncClient(transport=transport) as client:
                with patch.object(freegames, "steam", source), patch.object(freegames, "epic", source):
                    return await freegames.all_free(client)
        games, errors = asyncio.run(run())
        self.assertEqual(len(games), 2)
        self.assertEqual(errors, [])

    def test_command_sends_every_page(self):
        source = pathlib.Path(__file__).resolve().parents[1] / "bot.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        command = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "freegames_cmd")
        command.decorator_list = []
        sent = []

        async def get_games(_):
            return ([{"id": str(i), "now": True, "start": None} for i in range(23)], [])

        async def defer(**_):
            pass

        async def send(**kwargs):
            sent.append(kwargs["embed"])

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        namespace = {"discord": types.SimpleNamespace(Interaction=object),
                     "httpx": types.SimpleNamespace(AsyncClient=Client),
                     "freegames": types.SimpleNamespace(all_free=get_games),
                     "free_embed": lambda games, title: [g["id"] for g in games]}
        exec(compile(ast.Module(body=[command], type_ignores=[]), str(source), "exec"), namespace)
        interaction = types.SimpleNamespace(response=types.SimpleNamespace(defer=defer),
                                            followup=types.SimpleNamespace(send=send))
        asyncio.run(namespace["freegames_cmd"](interaction))
        self.assertEqual([len(page) for page in sent], [10, 10, 3])

    def test_failed_delivery_is_retried_per_server(self):
        source = pathlib.Path(__file__).resolve().parents[1] / "bot.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        poll = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "free_poll")
        poll.decorator_list = []
        helpers = [node for node in tree.body if getattr(node, "name", None) == "free_send"
                   or (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in ("FREE_PER_MSG", "FREE_MSGS_MAX"))]
        data = {}

        class DB:
            def meta(self, key):
                return data.get(key)
            def set_meta(self, key, value):
                data[key] = value
            def settings(self, guild_id):
                return {"free_channel": guild_id, "summary_channel": None, "log_channel": None}

        class SendError(Exception):
            pass
        class Channel:
            def __init__(self, fail):
                self.fail = fail
            async def send(self, **_):
                if self.fail:
                    raise SendError("failed")
        class Client:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_):
                pass
        async def get_games(_):
            return ([{"id": "g1", "now": True}], [])

        channels = {1: Channel(False), 2: Channel(True)}
        namespace = {"FREE_ON": True, "httpx": types.SimpleNamespace(AsyncClient=Client),
                     "freegames": types.SimpleNamespace(all_free=get_games), "json": json, "DAY": 86400,
                     "now_ts": lambda: 100, "db": DB(), "log": types.SimpleNamespace(warning=lambda *_: None),
                     "bot": types.SimpleNamespace(guilds=[types.SimpleNamespace(id=1), types.SimpleNamespace(id=2)],
                                                  get_channel=channels.get),
                     "discord": types.SimpleNamespace(HTTPException=SendError,
                         AllowedMentions=types.SimpleNamespace(none=lambda: None)),
                     "free_embed": lambda games, title: games}
        exec(compile(ast.Module(body=helpers + [poll], type_ignores=[]), str(source), "exec"), namespace)
        asyncio.run(namespace["free_poll"]())
        self.assertEqual(json.loads(data["free_posted:1"]), {"g1": 100})
        self.assertEqual(json.loads(data["free_posted:2"]), {})


if __name__ == "__main__":
    unittest.main()
