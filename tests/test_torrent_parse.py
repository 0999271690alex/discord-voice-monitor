"""Розбір .torrent не зависає й не падає несподівано на сміттєвих файлах (додавання файлом приймає що завгодно)."""
import unittest

import kino_engine


class TorrentParseTests(unittest.TestCase):
    def test_garbage_raises_quickly(self):
        for bad in (b"d-3:", b"dl-3:", b"d" * 5000, b"l" * 5000, b"xxx", b"d3:foo3:bare", b"d4:infod5:filesli1eeee"):
            with self.assertRaises((ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError)):
                kino_engine.torrent_info(bad)

    def test_valid_minimal(self):
        data = b"d4:infod6:lengthi1000e4:name3:abc12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"ee"
        i = kino_engine.torrent_info(data)
        self.assertEqual((i["name"], i["size"]), ("abc", 1000))


if __name__ == "__main__":
    unittest.main()
