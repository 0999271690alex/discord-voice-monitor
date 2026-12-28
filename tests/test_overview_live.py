"""Check authenticated overview and help routes with an isolated bot database."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class OverviewTest(unittest.TestCase):
    def test_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DB_PATH=os.path.join(tmp, "test.db"), GUILD_ID="5000")
            subprocess.run([sys.executable, "-c", """
import web
from fastapi.testclient import TestClient

client = TestClient(web.app, base_url="https://testserver", follow_redirects=False)
assert client.get("/overview/live").status_code == 403
assert client.get("/guide").status_code != 200

async def member(request):
    return {"id": 123}, None

web.gate = member
overview = client.get("/?p=7")
assert overview.status_code == 200
for anchor in ("overview-live", "overview-stats", "overview-charts"):
    assert overview.text.count(f'id="{anchor}"') == 1, anchor
assert '?p=7#overview-stats' in overview.text
assert 'href="/guide"' in overview.text
guide = client.get("/guide")
assert guide.status_code == 200 and 'id="music"' in guide.text
fragment = client.get("/overview/live")
assert fragment.status_code == 200 and fragment.headers["cache-control"] == "no-store"
assert 'id="overview-live"' in fragment.text and '<html' not in fragment.text
for page, module in [(guide, 'serverguide'), (overview, 'liveview')]:
    for ext in ('.css', '.js'):
        url = web.asset(module + ext)
        assert url in page.text and client.get(url).status_code == 200
assert client.get(web.asset('forest.svg')).status_code == 200
"""], cwd=Path(__file__).resolve().parents[1], env=env, check=True)
