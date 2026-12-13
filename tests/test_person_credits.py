"""Перевірка фільмографії без мережі й бази сайту."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch


class PersonTests(unittest.IsolatedAsyncioTestCase):
    async def test_skip_shows_before_deduplication(self):
        spec = importlib.util.spec_from_file_location("tmdb_test", Path(__file__).resolve().parents[1] / "kinotmdb.py")
        tmdb = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {k: Mock() for k in ("httpx", "web", "kino", "kinorecs")}):
            spec.loader.exec_module(tmdb)
        cast = [
            dict(id=1, media_type="tv", name="Шоу", genre_ids=[35, 10767]),
            dict(id=2, media_type="tv", name="Новини", genre_ids=[10763]),
            dict(id=3, media_type="tv", name="Реаліті", genre_ids=[10764]),
            dict(id=4, media_type="tv", name="Jeopardy!", character="Self - Clue Presenter"),
            dict(id=5, media_type="tv", name="Серіал", character="Self - Guest"),
            dict(id=5, media_type="tv", name="Серіал", character="Rue"),
            dict(id=6, media_type="movie", title="Фільм", character="MJ"),
            dict(id=7, media_type="movie", title="Мультфільм", genre_ids=[16], character="Lola (voice)"),
            dict(id=8, media_type="tv", name="Мультсеріал", genre_ids=[16], character="Self (voice)"),
            dict(id=9, media_type="movie", title="Камео", genre_ids=[35], character="Self"),
        ]
        tmdb._get = AsyncMock(return_value=dict(name="Зендея", biography="…", combined_credits=dict(cast=cast)))
        person = await tmdb._fetch_person(None, 505710)
        self.assertEqual({r["id"]: r["role"] for r in person["credits"]},
                         {5: "Rue", 6: "MJ", 7: "Lola (voice)", 8: "Self (voice)", 9: "Self"})
