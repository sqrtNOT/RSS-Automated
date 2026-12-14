import json
import time

import pytest

from rss_automated import db, feeds
from rss_automated.service import ServiceError

from conftest import yt_feed

CH_A = "UC" + "a" * 22
CH_B = "UC" + "b" * 22


def preview(url, title="Chan", kind="youtube_channel", source=None):
    return {"url": url, "kind": kind, "source_id": source, "title": title, "variants": {}, "existing_feed_id": None}


def subscribe(service, channel, videos, policy="auto", **opts):
    url = feeds.youtube_channel_feed(channel)
    service.fake.pages[url] = (200, yt_feed(channel, videos))
    return service.add_feed(url, {"policy": policy, "resolved": preview(url, source=channel), **opts}), url


def states(service):
    return {r["canonical_key"]: r["state"] for r in service.db.query("SELECT canonical_key, state FROM items")}


def test_initial_sync_does_not_download_backlog(service):
    subscribe(service, CH_A, [("aaaaaaaaaa1", "one"), ("aaaaaaaaaa2", "two")])
    assert set(states(service).values()) == {db.NEW}
    # backlog is marked seen
    assert service.db.scalar("SELECT count(*) FROM items WHERE read = 0") == 0


def test_initial_sync_download_latest_n(service):
    subscribe(service, CH_A, [("aaaaaaaaaa1", "one"), ("aaaaaaaaaa2", "two"), ("aaaaaaaaaa3", "three")],
              download_latest=1)
    s = states(service)
    assert s["youtube:aaaaaaaaaa1"] == db.QUEUED
    assert s["youtube:aaaaaaaaaa2"] == db.NEW


@pytest.mark.parametrize("policy,expected", [("auto", db.QUEUED), ("manual", db.PENDING_REVIEW), ("read_only", db.NEW)])
def test_new_entries_follow_policy(service, policy, expected):
    feed_id, url = subscribe(service, CH_A, [("aaaaaaaaaa1", "old")], policy=policy)
    service.fake.pages[url] = (200, yt_feed(CH_A, [("aaaaaaaaaa2", "new"), ("aaaaaaaaaa1", "old")]))
    stats = service.refresh_feed(feed_id)
    assert stats["new"] == 1
    assert states(service)["youtube:aaaaaaaaaa2"] == expected
    assert states(service)["youtube:aaaaaaaaaa1"] == db.NEW


def test_same_video_in_two_feeds_is_one_item(service):
    shared = "sharedvid01"
    fa, ua = subscribe(service, CH_A, [], policy="manual")
    fb, ub = subscribe(service, CH_B, [], policy="manual")
    service.fake.pages[ua] = (200, yt_feed(CH_A, [(shared, "collab")]))
    service.fake.pages[ub] = (200, yt_feed(CH_B, [(shared, "collab")]))
    service.refresh_feed(fa)
    service.refresh_feed(fb)
    assert service.db.scalar("SELECT count(*) FROM items") == 1
    item = service.db.item_by_key(f"youtube:{shared}")
    assert [f["id"] for f in service.db.item_feeds(item["id"])] == [fa, fb]


def test_auto_wins_over_manual(service):
    shared = "sharedvid01"
    fm, um = subscribe(service, CH_A, [], policy="manual")
    fa, ua = subscribe(service, CH_B, [], policy="auto")
    service.fake.pages[um] = (200, yt_feed(CH_A, [(shared, "collab")]))
    service.fake.pages[ua] = (200, yt_feed(CH_B, [(shared, "collab")]))
    service.refresh_feed(fm)
    assert states(service)[f"youtube:{shared}"] == db.PENDING_REVIEW
    service.refresh_feed(fa)
    assert states(service)[f"youtube:{shared}"] == db.QUEUED


def test_generic_feed_dedups_on_normalised_url(service):
    url = "https://blog.example/feed.xml"
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title>
      <item><guid>a</guid><title>Post</title><link>https://blog.example/p/1?utm_source=rss</link></item>
      <item><guid>b</guid><title>Post again</title><link>http://www.blog.example/p/1/</link></item>
    </channel></rss>"""
    service.fake.pages[url] = (200, rss)
    service.add_feed(url, {"policy": "read_only", "resolved": preview(url, kind="generic")})
    assert service.db.scalar("SELECT count(*) FROM items") == 1
    assert service.db.scalar("SELECT count(*) FROM item_sources") == 2


def test_enclosure_beats_page_link(service):
    url = "https://pod.example/feed"
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Pod</title>
      <item><guid isPermaLink="false">ep1</guid><title>Ep 1</title><link>https://pod.example/ep1</link>
        <enclosure url="https://cdn.pod.example/ep1.mp3" type="audio/mpeg" length="1"/></item>
    </channel></rss>"""
    service.fake.pages[url] = (200, rss)
    service.add_feed(url, {"policy": "manual", "resolved": preview(url, kind="generic")})
    item = service.db.one("SELECT * FROM items")
    assert item["canonical_url"] == "https://cdn.pod.example/ep1.mp3"
    assert item["media_kind"] == "audio"


def test_shorts_filter_sends_auto_item_to_review(service):
    feed_id, url = subscribe(service, CH_A, [], filters={"shorts": "exclude"})
    service.fake.pages[url] = (200, yt_feed(CH_A, [("shortvid001", "#shorts clip"), ("longvid0001", "long")]))
    service.refresh_feed(feed_id)
    s = states(service)
    assert s["youtube:shortvid001"] == db.PENDING_REVIEW
    assert s["youtube:longvid0001"] == db.QUEUED
    note = service.db.item_by_key("youtube:shortvid001")["note"]
    assert "Shorts" in note


def test_title_filters(service):
    feed_id, url = subscribe(service, CH_A, [], filters={"title_exclude": "(?i)podcast"})
    service.fake.pages[url] = (200, yt_feed(CH_A, [("aaaaaaaaaa1", "The Podcast ep 3"), ("aaaaaaaaaa2", "Real video")]))
    service.refresh_feed(feed_id)
    s = states(service)
    assert s["youtube:aaaaaaaaaa1"] == db.PENDING_REVIEW
    assert s["youtube:aaaaaaaaaa2"] == db.QUEUED


def test_invalid_filter_regex_rejected(service):
    url = feeds.youtube_channel_feed(CH_A)
    with pytest.raises(ServiceError):
        service.add_feed(url, {"resolved": preview(url), "filters": {"title_include": "("}})


def test_zero_views_marks_upcoming(service):
    feed_id, url = subscribe(service, CH_A, [])
    service.fake.pages[url] = (200, yt_feed(CH_A, [("premiere001", "Premiere")], views=0))
    service.refresh_feed(feed_id)
    assert service.db.item_by_key("youtube:premiere001")["media_kind"] == "upcoming"


def test_failure_backoff_and_recovery(service):
    feed_id, url = subscribe(service, CH_A, [("aaaaaaaaaa1", "one")])
    service.fake.pages[url] = (503, b"")
    before = time.time()
    service.refresh_feed(feed_id)
    service.refresh_feed(feed_id)
    f = service.db.feed(feed_id)
    assert f["consecutive_failures"] == 2
    assert f["enabled"] == 1  # never auto-disabled
    assert f["next_fetch_at"] > before + 15 * 60 * 3  # 30m * 2^2 with jitter, well past 45m
    service.fake.pages[url] = (200, yt_feed(CH_A, [("aaaaaaaaaa1", "one")]))
    service.refresh_feed(feed_id)
    assert service.db.feed(feed_id)["consecutive_failures"] == 0


def test_youtube_interval_floor(service):
    service.config.set("refresh", "default_interval", "5m")
    assert service.interval_for({"kind": "youtube_channel"}) == 15 * 60
    assert service.interval_for({"kind": "generic"}) == 5 * 60


def test_duplicate_subscription_rejected(service):
    subscribe(service, CH_A, [])
    url = feeds.youtube_channel_feed(CH_A)
    with pytest.raises(ServiceError):
        service.add_feed(url, {"resolved": preview(url, source=CH_A)})


def test_alias_merge(service):
    url = "https://vids.example/feed"
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>V</title>
      <item><guid>1</guid><title>Clip</title><link>https://vids.example/watch/123</link></item>
      <item><guid>2</guid><title>Clip</title><link>https://vids.example/v/123</link></item>
    </channel></rss>"""
    service.fake.pages[url] = (200, rss)
    service.add_feed(url, {"policy": "manual", "resolved": preview(url, kind="generic")})
    a, b = [r["id"] for r in service.db.query("SELECT id FROM items ORDER BY id")]
    assert service.add_alias(a, "VidsExample", "123") == a
    assert service.add_alias(b, "VidsExample", "123") == a
    assert service.db.scalar("SELECT count(*) FROM items") == 1
    assert service.db.scalar("SELECT count(*) FROM item_sources WHERE item_id = ?", (a,)) == 2


def test_item_actions(service):
    feed_id, url = subscribe(service, CH_A, [], policy="manual")
    service.fake.pages[url] = (200, yt_feed(CH_A, [("aaaaaaaaaa1", "one")]))
    service.refresh_feed(feed_id)
    item = service.db.item_by_key("youtube:aaaaaaaaaa1")
    service.set_items([item["id"]], "dismiss")
    assert service.db.item(item["id"])["state"] == db.DISMISSED
    service.set_items([item["id"]], "download")
    it = service.db.item(item["id"])
    assert it["state"] == db.QUEUED and it["priority"] == 10


def test_remove_feed_keeps_downloaded(service):
    feed_id, url = subscribe(service, CH_A, [("aaaaaaaaaa1", "one"), ("aaaaaaaaaa2", "two")])
    keep = service.db.item_by_key("youtube:aaaaaaaaaa1")["id"]
    service.db.execute("UPDATE items SET state = 'downloaded' WHERE id = ?", (keep,))
    service.remove_feed(feed_id)
    assert [r["id"] for r in service.db.query("SELECT id FROM items")] == [keep]


def test_search_and_views(service):
    feed_id, url = subscribe(service, CH_A, [], policy="manual")
    service.fake.pages[url] = (200, yt_feed(CH_A, [("aaaaaaaaaa1", "Linear algebra"), ("aaaaaaaaaa2", "Calculus")]))
    service.refresh_feed(feed_id)
    assert len(db.list_items(service.db, "review")) == 2
    hits = db.list_items(service.db, "all", search="linear")
    assert [h["title"] for h in hits] == ["Linear algebra"]
    assert hits[0]["feed_name"] == "Chan"


def test_image_only_description_keeps_hover_text_and_thumbnail():
    """xkcd-style posts: the whole description is one <img>, with the joke in its title attribute."""
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>c</title><link>https://c.example/</link>
    <item><title>Comic</title><link>https://c.example/1/</link><description>&lt;img src="/comics/one.png"
    title="the &amp;quot;punchline&amp;quot;" alt="alt text" /&gt;</description><guid>1</guid></item>
    <item><title>Pixel</title><link>https://c.example/2/</link><description>Words &lt;img src="https://t.example/p.gif"
    width="1" height="1"&gt;</description><guid>2</guid></item></channel></rss>"""
    comic, pixel = feeds.parse(rss, "https://c.example/rss.xml").entries
    assert comic.description == 'the "punchline"'
    assert comic.thumbnail == "https://c.example/comics/one.png"
    assert pixel.description == "Words" and pixel.thumbnail is None


def test_parser_change_drops_etags_once(service):
    from rss_automated.service import Service
    feed_id, url = subscribe(service, CH_A, [])
    service.db.execute("UPDATE feeds SET etag = 'x'")
    Service(service.db, service.config, fetcher=service.fetch)  # same parser version: kept
    assert service.db.scalar("SELECT etag FROM feeds") == "x"
    service.db.set_meta("parser_version", "1")
    Service(service.db, service.config, fetcher=service.fetch)
    assert service.db.scalar("SELECT etag FROM feeds") is None


def test_podcast_enclosure_and_itunes_duration():
    rss = b"""<?xml version="1.0"?><rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
    <channel><title>p</title><item><title>Ep 1</title><link>https://p.example/1</link>
    <enclosure url="https://cdn.example/ep1.mp3" type="audio/mpeg" length="1"/><itunes:duration>01:05:38</itunes:duration>
    <guid>1</guid></item><item><title>Ep 2</title><enclosure url="https://cdn.example/ep2.mp3" type="audio/mpeg"/>
    <itunes:duration>3398</itunes:duration><guid>2</guid></item></channel></rss>"""
    one, two = feeds.parse(rss).entries
    assert (one.url, one.media_kind, one.duration) == ("https://cdn.example/ep1.mp3", "audio", 3938)
    assert two.duration == 3398
    assert feeds._duration("56:29") == 3389 and feeds._duration("n/a") is None
