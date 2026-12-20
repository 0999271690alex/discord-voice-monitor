"""«UKRsub»/«sub Ukr/Eng» у назві релізу — це субтитри, а не українська озвучка."""
import unittest

import kino


class ReleaseUkrTests(unittest.TestCase):
    def ukr(self, title):
        return kino.parse_release(title)["ukr"]

    def test_subtitles_are_not_dubbing(self):
        for t in ("Digger.2026.HC.1080p.WEB-DL.AAC5.1.H.264.UKRsub.SviySUB.mkv",
                  "Копач / Digger (2026) WEBDLRip 1080p Eng | sub Ukr/Eng",
                  "Movie (2020) WEB-DL 1080p Eng, sub.ukr",
                  "Movie 2020 1080p ukr sub"):
            self.assertEqual(self.ukr(t), 0, t)

    def test_real_dubbing_still_detected(self):
        self.assertEqual(self.ukr("Фільм (2020) WEB-DL 1080p Ukr/Eng"), 1)
        self.assertEqual(self.ukr("Фільм (2020) BDRip 1080p 2xUkr/Eng"), 2)
        self.assertEqual(self.ukr("Фільм (2020) WEB-DL 1080p Ukr | sub Eng"), 1)


if __name__ == "__main__":
    unittest.main()
