"""Substack podcast posts that also have a video download the video."""

import time

from rss_automated import db, substack
from rss_automated.downloads import DownloadManager

from test_service import preview

FEED = b"""<?xml version="1.0"?><rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel><title>Pod</title><link>https://pod.substack.com</link>
<item><title>Has video</title><link>https://pod.substack.com/p/has-video</link><guid>1</guid>
<enclosure url="https://api.substack.com/feed/podcast/1/aaa/transcoded.mp3" type="audio/mpeg"/></item>
<item><title>Audio only</title><link>https://pod.substack.com/p/audio-only</link><guid>2</guid>
<enclosure url="https://api.substack.com/feed/podcast/2/bbb/transcoded.mp3" type="audio/mpeg"/></item>
</channel></rss>"""

POSTS = {
    "https://pod.substack.com/api/v1/posts/has-video": {"videoUpload": {"id": "vid1", "state": "transcoded", "duration": 2650.1}},
    "https://pod.substack.com/api/v1/posts/audio-only": {"videoUpload": None},
}


def test_find_video():
    v = substack.find_video("https://pod.substack.com/p/has-video", POSTS.__getitem__)
    assert v.stream_url == "https://pod.substack.com/api/v1/video/upload/vid1/src?type=hls" and v.duration == 2650
    assert substack.find_video("https://pod.substack.com/p/audio-only", POSTS.__getitem__) is None
    assert substack.find_video("https://pod.substack.com/p/missing", POSTS.__getitem__) is None  # KeyError -> None
    assert substack.post_api_url("https://example.com/about") is None


def test_feed_items_become_videos_and_download_the_stream(service, monkeypatch):
    monkeypatch.setattr(substack, "_get_json", POSTS.__getitem__)
    monkeypatch.setattr(substack.find_video, "__defaults__", (POSTS.__getitem__,))
    url = "https://pod.substack.com/feed"
    service.fake.pages[url] = (200, FEED)
    feed_id = service.add_feed(url, {"policy": "manual", "resolved": preview(url, kind="generic")})
    items = {r["title"]: r for r in db.list_items(service.db, "feed", feed_id=feed_id)}
    assert items["Has video"]["media_kind"] == "video"
    assert items["Has video"]["canonical_url"] == "https://pod.substack.com/p/has-video"
    assert items["Has video"]["duration_s"] == 2650
    assert items["Audio only"]["media_kind"] == "audio"
    assert items["Audio only"]["canonical_url"].endswith("transcoded.mp3")
    assert DownloadManager._media_url(items["Has video"]) == "https://pod.substack.com/api/v1/video/upload/vid1/src?type=hls"
    assert DownloadManager._media_url(items["Audio only"]) == items["Audio only"]["canonical_url"]


def test_generic_downloads_are_not_merged_by_file_name(service, monkeypatch):
    """Every Substack MP3 is 'transcoded.mp3': yt-dlp's generic id must not merge them."""
    from rss_automated import downloads as dl_mod
    url = "https://pod.substack.com/feed"
    service.fake.pages[url] = (200, FEED)
    monkeypatch.setattr(substack.find_video, "__defaults__", (lambda u: {},))
    feed_id = service.add_feed(url, {"policy": "manual", "resolved": preview(url, kind="generic")})
    ids = [r["id"] for r in db.list_items(service.db, "feed", feed_id=feed_id)]
    monkeypatch.setattr(service.ytdlp, "probe", lambda u: {"extractor_key": "Generic", "id": "transcoded"})
    monkeypatch.setattr(dl_mod, "build_download_argv", lambda *a, **k: (_ for _ in ()).throw(ValueError("stop")))
    for i in ids:
        service.set_items([i], "download")
        DownloadManager(service)._process(i)
    assert all(service.db.item(i) for i in ids)


def test_text_posts_on_an_auto_feed_are_not_queued(service, monkeypatch):
    monkeypatch.setattr(substack.find_video, "__defaults__", (POSTS.__getitem__,))
    url = "https://pod.substack.com/feed"
    service.fake.pages[url] = (200, FEED)
    feed_id = service.add_feed(url, {"policy": "auto", "resolved": preview(url, kind="generic")})
    text = FEED.replace(b"</channel>", b"""<item><title>Essay</title><link>https://pod.substack.com/p/essay</link>
        <guid>3</guid><description>words</description></item></channel>""")
    service.fake.pages[url] = (200, text)
    service.db.execute("UPDATE feeds SET etag = NULL")
    service.refresh_feed(feed_id)
    essay = next(r for r in db.list_items(service.db, "feed", feed_id=feed_id) if r["title"] == "Essay")
    assert essay["state"] == db.NEW and essay["read"] == 0 and essay["media_kind"] == "article"


def test_bare_link_downloads_get_a_short_file_id(service, tmp_path):
    from rss_automated.downloads import short_id
    from rss_automated.ytdlp import build_download_argv
    assert short_id("https://pod.substack.com/p/bare-minimum-or-prince-treatment") == "bare-minimum-or-prince-treatment"
    assert short_id("https://traffic.libsyn.com/secure/nodumbqs/NDQ_237_v4_1.mp3?dest-id=465911") == "NDQ_237_v4_1"
    argv = build_download_argv(service.ytdlp, "https://pod.substack.com/api/v1/video/upload/x/src?type=hls",
                               root=tmp_path, folder="Pod", profile=service.db.profiles()[0], temp_dir=tmp_path / "t",
                               archive=None, title="Episode", file_id=short_id("https://pod.substack.com/p/ep-one"),
                               published=time.mktime((2026, 12, 9, 12, 0, 0, 0, 0, -1)))
    assert argv[argv.index("-o") + 1] == "Pod/2026-12-09 - Episode [ep-one].%(ext)s"


def test_entities_without_tags_are_decoded():
    from rss_automated import feeds
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>p</title><item><title>t</title>
    <link>https://p.example/1</link><guid>1</guid><description><![CDATA[a &#8220;quoted&#8221; word]]></description>
    </item></channel></rss>"""
    assert feeds.parse(rss).entries[0].description == "a “quoted” word"
