import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own config/data/cache dirs."""
    monkeypatch.setenv("RSSA_HOME", str(tmp_path / "home"))
    # Not whatever network the tests happen to run on.
    monkeypatch.setattr("rss_automated.downloads.ip_families", lambda: [4])
    yield tmp_path


@pytest.fixture
def service(tmp_path):
    from rss_automated.config import Config
    from rss_automated.db import Database
    from rss_automated.service import Service

    cfg = Config()
    cfg.set("downloads", "root", str(tmp_path / "videos"))
    database = Database(tmp_path / "test.db")
    fake = FakeFetcher()
    svc = Service(database, cfg, fetcher=fake)
    svc.fake = fake
    events = []
    svc.emit = lambda kind, payload: events.append((kind, payload))
    svc.events = events
    yield svc
    database.close()


class FakeFetcher:
    """Serves canned feed XML per URL."""

    def __init__(self):
        self.pages: dict[str, tuple[int, bytes]] = {}
        self.calls: list[str] = []

    def __call__(self, url, etag=None, last_modified=None, timeout=30):
        from rss_automated.feeds import FetchResult

        self.calls.append(url)
        status, body = self.pages.get(url, (404, b""))
        return FetchResult(status, body, final_url=url)


def yt_feed(channel_id: str, videos: list[tuple[str, str]], title: str = "Test Channel", views: int = 100) -> bytes:
    """A YouTube-style Atom feed. videos = [(video_id, title)], newest first."""
    entries = []
    for i, (vid, vtitle) in enumerate(videos):
        link = f"https://www.youtube.com/shorts/{vid}" if vtitle.startswith("#short") else f"https://www.youtube.com/watch?v={vid}"
        entries.append(f"""
 <entry>
  <id>yt:video:{vid}</id>
  <yt:videoId>{vid}</yt:videoId>
  <yt:channelId>{channel_id}</yt:channelId>
  <title>{vtitle}</title>
  <link rel="alternate" href="{link}"/>
  <author><name>{title}</name></author>
  <published>2026-12-{10 - i:02d}T12:00:00+00:00</published>
  <updated>2026-12-{10 - i:02d}T12:00:00+00:00</updated>
  <media:group>
   <media:title>{vtitle}</media:title>
   <media:thumbnail url="https://i.ytimg.com/vi/{vid}/hqdefault.jpg" width="480" height="360"/>
   <media:description>About {vtitle}</media:description>
   <media:community><media:statistics views="{views}"/></media:community>
  </media:group>
 </entry>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <title>{title}</title>
 <link rel="alternate" href="https://www.youtube.com/channel/{channel_id}"/>
 {''.join(entries)}
</feed>""".encode()
