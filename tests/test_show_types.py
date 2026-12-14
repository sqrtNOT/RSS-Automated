"""Per-channel Videos / Shorts / Live switches: classified from YouTube's per-type feeds, hidden everywhere."""

from rss_automated import db, feeds
from rss_automated.downloads import DownloadManager

from conftest import yt_feed
from test_service import CH_A, CH_B, subscribe

VIDEO, SHORT, LIVE = ("vidvidvid01", "a video"), ("shortshort1", "a short"), ("livelivel01", "a stream")


def serve_types(service, channel, videos=(), shorts=(), lives=()):
    for ctype, entries in (("video", videos), ("short", shorts), ("live", lives)):
        url = feeds.youtube_type_feed(channel, ctype)
        if entries:
            service.fake.pages[url] = (200, yt_feed(channel, list(entries)))
        else:
            service.fake.pages.pop(url, None)  # 404: the channel has none of this type


def new_uploads(service, channel, url, feed_id):
    serve_types(service, channel, [VIDEO], [SHORT], [LIVE])
    service.fake.pages[url] = (200, yt_feed(channel, [VIDEO, SHORT, LIVE]))
    service.refresh_feed(feed_id)


def item(service, vid):
    return service.db.one("SELECT * FROM items WHERE canonical_key = ?", (f"youtube:{vid}",))


def visible(service, view="all", **scope):
    return sorted(r["title"] for r in db.list_items(service.db, view, **scope))


def test_hidden_types_never_show_or_download(service):
    feed_id, url = subscribe(service, CH_A, [], policy="auto", filters={"show": ["video"]})
    new_uploads(service, CH_A, url, feed_id)
    assert item(service, VIDEO[0])["state"] == db.QUEUED
    for vid in (SHORT[0], LIVE[0]):
        it = item(service, vid)
        assert it["hidden"] == 1 and it["state"] == db.NEW
    assert [item(service, v)["content_type"] for v in (VIDEO[0], SHORT[0], LIVE[0])] == ["video", "short", "live"]
    assert visible(service) == ["a video"]
    assert visible(service, "feed", feed_id=feed_id) == ["a video"]
    assert db.list_items(service.db, "all", search="stream") == []
    assert service.db.counts()["feeds"].get(feed_id) == 1


def test_switching_a_type_back_on_brings_its_videos_back(service):
    feed_id, url = subscribe(service, CH_A, [], policy="manual", filters={"show": ["video"]})
    new_uploads(service, CH_A, url, feed_id)
    assert visible(service, "review") == ["a video"]
    service.update_feed(feed_id, {"filters": {}})
    assert visible(service, "all") == ["a short", "a stream", "a video"]


def test_turning_off_a_type_classifies_existing_items(service):
    feed_id, url = subscribe(service, CH_A, [], policy="manual")
    service.fake.pages[url] = (200, yt_feed(CH_A, [VIDEO, SHORT, LIVE]))
    service.refresh_feed(feed_id)  # no switch off yet: nothing is classified, everything shows
    assert len(visible(service)) == 3
    serve_types(service, CH_A, [VIDEO], [SHORT], [LIVE])
    service.update_feed(feed_id, {"filters": {"show": ["short", "live"]}})
    assert visible(service) == ["a short", "a stream"]


def test_a_video_shown_by_another_channel_stays_visible(service):
    fa, ua = subscribe(service, CH_A, [], policy="manual", filters={"show": ["video"]})
    fb, ub = subscribe(service, CH_B, [], policy="manual")
    new_uploads(service, CH_A, ua, fa)
    assert item(service, LIVE[0])["hidden"] == 1
    service.fake.pages[ub] = (200, yt_feed(CH_B, [LIVE]))
    service.refresh_feed(fb)  # the same stream turns up in a channel that shows everything
    assert item(service, LIVE[0])["hidden"] == 0
    service.remove_feed(fb)
    assert item(service, LIVE[0])["hidden"] == 1


def test_a_queued_item_whose_type_was_switched_off_is_skipped(service):
    feed_id, url = subscribe(service, CH_A, [], policy="auto")
    service.fake.pages[url] = (200, yt_feed(CH_A, [LIVE]))
    service.refresh_feed(feed_id)
    it = item(service, LIVE[0])
    assert it["state"] == db.QUEUED
    serve_types(service, CH_A, lives=[LIVE])
    service.update_feed(feed_id, {"filters": {"show": ["video", "short"]}})
    DownloadManager(service)._process(it["id"])  # returns before any yt-dlp call
    it = item(service, LIVE[0])
    assert it["state"] == db.NEW and "switched off" in it["note"]


def test_show_validation_and_channel_id():
    from rss_automated.policy import validate_filters
    assert validate_filters({"show": ["video", "short"]}) == []
    assert validate_filters({"show": ["podcast"]})
    assert feeds.youtube_channel_id({"kind": "youtube_playlist", "source_id": "UULF" + "a" * 22}) == "UC" + "a" * 22
    assert feeds.youtube_channel_id({"kind": "youtube_playlist", "source_id": "PLxyz"}) is None


def test_every_channel_gets_types_for_new_uploads(service):
    feed_id, url = subscribe(service, CH_A, [], policy="manual")  # nothing switched off
    new_uploads(service, CH_A, url, feed_id)
    assert [item(service, v)["content_type"] for v in (VIDEO[0], SHORT[0], LIVE[0])] == ["video", "short", "live"]
    assert visible(service, "all", media_kind="live") == ["a stream"]
    assert visible(service, "all", media_kind="video") == ["a video"]


def test_type_feeds_are_not_refetched_every_refresh(service):
    feed_id, url = subscribe(service, CH_A, [], policy="manual")
    new_uploads(service, CH_A, url, feed_id)
    type_urls = {feeds.youtube_type_feed(CH_A, t) for t in ("video", "short", "live")}
    fetched = []
    real = service.fetch
    service.fetch = lambda u, *a: (fetched.append(u), real(u, *a))[1]
    service.db.execute("UPDATE feeds SET etag = NULL")
    service.refresh_feed(feed_id)  # same uploads, all labelled: no type requests
    assert not type_urls & set(fetched)
    # One upload the per-type feeds don't list: checked once, then not again within a day.
    serve_types(service, CH_A)
    service.db.execute("UPDATE items SET content_type = NULL WHERE canonical_key = ?", (f"youtube:{VIDEO[0]}",))
    service.refresh_feed(feed_id)
    assert type_urls <= set(fetched)
    fetched.clear()
    service.refresh_feed(feed_id)
    assert not type_urls & set(fetched)


def test_type_label():
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from rss_automated.gui.widgets import type_label
    yt = {"canonical_key": "youtube:x"}
    assert type_label({**yt, "media_kind": "video", "content_type": "live"}) == "Livestream"
    assert type_label({**yt, "media_kind": "video", "content_type": None}) == ""  # unknown: don't guess
    assert type_label({**yt, "media_kind": "short", "content_type": None}) == "Short"
    assert type_label({**yt, "media_kind": "upcoming", "content_type": "live"}) == "Upcoming"
    assert type_label({"canonical_key": "url:x", "media_kind": "video"}) == "Video"
    assert type_label({"canonical_key": "url:x", "media_kind": "audio"}) == "Audio"
    assert type_label({"canonical_key": "url:x", "media_kind": "article"}) == ""
