import runpy
from pathlib import Path
import unittest

UI = runpy.run_path(str(Path(__file__).resolve().parents[1] / "stats_ui.py"))


class StatsMonoTests(unittest.TestCase):
    def test_pages_in_scope(self):
        for path in UI["STATS_PATHS"] | {"/u/123456789", "/games/accounts?p=7"}:
            with self.subTest(path=path):
                self.assertTrue(UI["stats_shell"](path, ""))

    def test_music_never_gets_mono(self):
        for path in ("/music", "/music?p=7", "/music/now", "/music/picks"):
            for active in ("", "/music"):
                with self.subTest(path=path, active=active):
                    self.assertFalse(UI["stats_shell"](path, active))

    def test_movies_and_other_paths_stay_out(self):
        for path in ("/kino", "/kino/", "/kino/15", "/kino/discover?q=x",
                     "/kino/api/history", "/music/picks", "/music/now", "/login-page",
                     "/unknown", "/u/not-a-user"):
            with self.subTest(path=path):
                self.assertFalse(UI["stats_shell"](path, ""))
        self.assertFalse(UI["stats_shell"]("/", "/kino"))
        self.assertFalse(UI["stats_shell"]("/", "/music"))

    def test_menu_keeps_accessible_text(self):
        item = UI["nav_label"]("/kino", "🎬 Кіно")
        self.assertIn('aria-hidden="true"', item)
        self.assertTrue(item.endswith("Кіно"))
        self.assertEqual(UI["nav_label"]("", '🔗 <тест>'), "&lt;тест&gt;")

    def test_layout_omits_blank_slots(self):
        pair = UI["overview_pair"]
        self.assertEqual(pair("", "<section>live</section>"), "<section>live</section>")
        self.assertEqual(pair("first", "second"), '<div class="stats-overview-pair">firstsecond</div>')


if __name__ == "__main__":
    unittest.main()
