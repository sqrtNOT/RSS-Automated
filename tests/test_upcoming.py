"""Scheduled streams and premieres show when they start, not when they were announced."""

import time

import pytest

from rss_automated import db, feeds
from rss_automated.gui.widgets import when_text
from rss_automated.ytdlp import BLOCKED, YtDlpError

from conftest import yt_feed
from test_service import CH_A, subscribe


@pytest.fixture
def upcoming(service):
    """One upcoming stream, announced 7 hours ago (a feed entry with no views yet)."""
    fid, _ = subscribe(service, CH_A, [("old00000001", "old")], policy="manual")
    service.ingest(service.db.feed(fid), feeds.parse(yt_feed(CH_A, [("new00000001", "Stream")], views=0)))
    item = service.db.item_by_key("youtube:new00000001")
    service.db.execute("UPDATE items SET published_at = ? WHERE id = ?", (time.time() - 7 * 3600, item["id"]))
    assert item["media_kind"] == "upcoming"
    return item["id"]


def answer(service, monkeypatch, result):
    calls = []

    def probe(url):
        calls.append(url)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(service.ytdlp, "probe", probe)
    return calls


def test_start_is_looked_up_then_followed_until_it_is_over(service, monkeypatch, upcoming):
    assert when_text(service.db.item(upcoming)) == "announced 7h ago"
    start = time.time() + 7000
    calls = answer(service, monkeypatch, {"live_status": "is_upcoming", "release_timestamp": start})
    assert service.check_upcoming() == [upcoming]
    assert when_text(service.db.item(upcoming), start - 65) == "starts in 0:01:05"
    assert service.check_upcoming() == [] and len(calls) == 1  # not asked again right away
    # Its time comes: asked again, first live, then over.
    started = time.time() - 3700
    service.db.execute("UPDATE items SET starts_at = ?, starts_checked_at = ?", (started, started))
    answer(service, monkeypatch, {"live_status": "is_live", "release_timestamp": started})
    service.check_upcoming()
    assert service.db.item(upcoming)["media_kind"] == "live"
    service.db.execute("UPDATE items SET starts_checked_at = ?", (started,))
    answer(service, monkeypatch, {"live_status": "was_live", "release_timestamp": started, "duration": 60})
    service.check_upcoming()
    item = service.db.item(upcoming)
    assert item["media_kind"] == "video" and item["duration_s"] == 60 and when_text(item) == "1h ago"
    service.db.execute("UPDATE items SET starts_checked_at = 0")
    assert service.check_upcoming() == []


def test_new_video_without_views_is_not_called_upcoming(service, monkeypatch, upcoming):
    answer(service, monkeypatch, {"live_status": "not_live"})
    service.check_upcoming()
    item = service.db.item(upcoming)
    assert item["media_kind"] == "video" and when_text(item) == "7h ago"


def test_errors_are_not_retried_in_a_loop(service, monkeypatch, upcoming):
    answer(service, monkeypatch, YtDlpError("Sign in to confirm you're not a bot", BLOCKED))
    service.check_upcoming()
    assert service.check_upcoming() == [] and service.db.item(upcoming)["media_kind"] == "upcoming"


def test_queue_and_old_placeholders_are_left_alone(service, monkeypatch, upcoming):
    calls = answer(service, monkeypatch, {"live_status": "is_upcoming"})
    service.db.execute("UPDATE items SET state = 'waiting' WHERE id = ?", (upcoming,))
    assert service.check_upcoming() == []
    service.db.execute("UPDATE items SET state = 'new', published_at = ? WHERE id = ?", (time.time() - 30 * 86400, upcoming))
    assert service.check_upcoming() == [] and calls == []


def test_late_streams():
    now = time.time()
    item = {"media_kind": "upcoming", "state": db.NEW, "starts_at": now - 60, "published_at": now - 9999}
    assert when_text(item) == "starting soon"
    assert when_text({**item, "starts_at": now - 3 * 86400 - 5}) == "was due 3d ago"
