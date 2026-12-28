import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import serverguide


class GuideParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class ServerGuideTests(unittest.TestCase):
    def setUp(self):
        self.html = serverguide.render()
        parser = GuideParser()
        parser.feed(self.html)
        self.tags = parser.tags

    def test_topics_work_without_script(self):
        topics = ['stats', 'games', 'music', 'awards', 'people', 'access']
        panels = [attrs for tag, attrs in self.tags if tag == 'section']
        self.assertEqual([attrs['id'] for attrs in panels], topics)
        self.assertTrue(all('hidden' not in attrs for attrs in panels))
        anchors = [attrs['href'] for tag, attrs in self.tags if tag == 'a' and attrs['href'].startswith('#')]
        self.assertEqual(anchors, ['#' + topic for topic in topics])
        self.assertEqual(sum(tag == 'li' for tag, _ in self.tags), 3 * len(topics))
        self.assertGreaterEqual(sum(tag == 'summary' for tag, _ in self.tags), 3 * len(topics))
        for command in ('/play', '/radio', '/skip', '/stop', '/pause'):
            self.assertIn(f'<code>{command}</code>', self.html)

    def test_local_destinations_and_no_inline_script(self):
        paths = [attrs['href'] for tag, attrs in self.tags if tag == 'a' and not attrs['href'].startswith('#')]
        self.assertCountEqual(paths, ['/', '/leaderboard', '/games/pick', '/music', '/records', '/graph', '/login-page'])
        for tag, attrs in self.tags:
            self.assertNotIn(tag, ('script', 'style'))
            self.assertFalse(any(key.startswith('on') or key == 'style' for key in attrs))


if __name__ == '__main__':
    unittest.main()
