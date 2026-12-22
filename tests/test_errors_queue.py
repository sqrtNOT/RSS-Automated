"""Error categories, host block cooldowns, needs-sign-in, and the user-ordered download queue."""

import time

import pytest

from rss_automated import db
from rss_automated.downloads import BLOCK_BASE, BLOCK_MAX, DownloadManager, block_seconds, host_of
from rss_automated.ytdlp import AUTH, BLOCKED, PERMANENT, TRANSIENT, classify_error, is_403

from test_service import CH_A, subscribe

VIDS = [(f"vid{i:08d}", f"video {i}") for i in range(1, 6)]


@pytest.mark.parametrize("stderr, category", [
    ("ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies", BLOCKED),
    ("ERROR: unable to download video data: HTTP Error 429: Too Many Requests", BLOCKED),
    ("ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users.", AUTH),
    ("ERROR: [youtube] abc: Join this channel to get access to members-only content like this video", AUTH),
    ("ERROR: [youtube] abc: Video unavailable. This video has been removed by the uploader", PERMANENT),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", TRANSIENT),
    ("ERROR: Unable to download webpage: <urlopen error [Errno -3] Temporary failure in name resolution>", TRANSIENT),
])
def test_classify_error(stderr, category):
    assert classify_error("WARNING: something\n" + stderr)[1] == category


def test_is_403():
    assert is_403("HTTP Error 403: Forbidden")
    assert not is_403("HTTP Error 404: Not Found")


def test_host_of():
    assert host_of("https://www.youtube.com/watch?v=x") == "youtube.com"
    assert host_of("https://youtu.be/x") == "youtube.com"
    assert host_of("https://m.youtube.com/watch?v=x") == "youtube.com"
    assert host_of("https://vimeo.com/1") == "vimeo.com"


def test_block_backoff_doubles_and_caps():
    assert block_seconds(1) == BLOCK_BASE
    assert block_seconds(2) == 2 * BLOCK_BASE
    assert block_seconds(20) == BLOCK_MAX


# ------------------------------------------------------------------ queue order
def items(service):
    return [r["id"] for r in service.db.query("SELECT id FROM items ORDER BY id")]


def queued_setup(service, n=5):
    subscribe(service, CH_A, VIDS[:n], policy="manual")
    return items(service)


def test_manual_downloads_queue_in_click_order_ahead_of_auto(service):
    a, b, c, d, e = queued_setup(service)
    # Two automatic items get queued first...
    service.db.execute("UPDATE items SET state = 'queued', priority = 0 WHERE id IN (?, ?)", (d, e))
    # ...then the user clicks Download on three others.
    for i in (c, a, b):
        service.set_items([i], "download")
    assert service.queue_order() == [c, a, b, d, e]


def test_move_and_step(service):
    ids = queued_setup(service)
    for i in ids:
        service.set_items([i], "download")
    a, b, c, d, e = ids
    assert service.queue_order() == ids
    service.move_in_queue(e, a)
    assert service.queue_order() == [e, a, b, c, d]
    service.move_in_queue(e, None)
    assert service.queue_order() == [a, b, c, d, e]
    service.queue_step(c, "up")
    assert service.queue_order() == [a, c, b, d, e]
    service.queue_step(c, "down")
    assert service.queue_order() == [a, b, c, d, e]
    service.queue_step(d, "top")
    assert service.queue_order() == [d, a, b, c, e]
    service.queue_step(d, "bottom")
    assert service.queue_order() == [a, b, c, e, d]
    service.queue_step(a, "up")  # already first: no-op
    service.queue_step(d, "down")  # already last: no-op
    assert service.queue_order() == [a, b, c, e, d]


def test_position_kept_through_download_and_retry(service):
    a, b, c, *_ = queued_setup(service, 3)
    for i in (a, b, c):
        service.set_items([i], "download")
    service.db.execute("UPDATE items SET state = 'downloading' WHERE id = ?", (b,))
    service.db.execute("UPDATE items SET state = 'queued' WHERE id = ?", (b,))
    assert service.queue_order() == [a, b, c]
    service.db.execute("UPDATE items SET state = 'downloaded' WHERE id = ?", (a,))
    assert service.db.item(a)["queue_pos"] is None


def test_downloads_view_follows_queue_order(service):
    a, b, c, *_ = queued_setup(service, 3)
    for i in (a, b, c):
        service.set_items([i], "download")
    service.move_in_queue(c, a)
    service.db.execute("UPDATE items SET state = 'downloading' WHERE id = ?", (b,))
    assert [r["id"] for r in db.list_items(service.db, "downloads")] == [b, c, a]


def test_retry_all_failed_includes_needs_auth(service):
    a, b, c, *_ = queued_setup(service, 3)
    service.db.execute("UPDATE items SET state = 'failed', attempts = 3 WHERE id = ?", (a,))
    service.db.execute("UPDATE items SET state = 'needs_auth' WHERE id = ?", (b,))
    assert service.retry_all_failed() == 2
    assert {service.db.item(i)["state"] for i in (a, b)} == {db.QUEUED}
    assert service.db.item(c)["state"] == db.NEW


def test_migration_adds_queue_pos(tmp_path):
    path = tmp_path / "old.db"
    d = db.Database(path)
    d.execute("INSERT INTO items (canonical_key, canonical_url, title, state, priority, queued_at, first_seen_at) "
              "VALUES ('url:a', 'https://a.example/1', 'a', 'queued', 0, 2, 0), "
              "('url:b', 'https://a.example/2', 'b', 'queued', 10, 5, 0)")
    # Turn it back into a version 1 database.
    for stmt in ("DROP TRIGGER items_queue_ins", "DROP TRIGGER items_queue_upd", "DROP TRIGGER items_queue_clear",
                 "DROP INDEX IF EXISTS items_queue_pos", "ALTER TABLE items DROP COLUMN queue_pos",
                 "PRAGMA user_version = 1"):
        d.execute(stmt)
    d.close()
    d = db.Database(path)
    assert d.scalar("PRAGMA user_version") == db.SCHEMA_VERSION
    order = [r["title"] for r in d.query("SELECT title FROM items WHERE state = 'queued' ORDER BY queue_pos")]
    assert order == ["b", "a"]  # manual (priority 10) first
    d.close()


# --------------------------------------------------------- download manager
@pytest.fixture
def manager(service):
    m = DownloadManager(service)
    m.blocked_events = []
    m.on_host_blocked = lambda host, block: m.blocked_events.append((host, block["level"]))
    m._diagnose = lambda host: None  # would run the real yt-dlp
    return m


def test_auth_error_waits_for_cookies(service, manager):
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    manager._handle_failure(service.db.item(a), "Sign in to confirm your age", AUTH)
    item = service.db.item(a)
    assert item["state"] == db.NEEDS_AUTH and "Cookies from browser" in item["note"]
    assert service.db.counts()["needs_auth"] == 1
    assert [r["id"] for r in db.list_items(service.db, "failed")] == [a]
    assert service.requeue_needs_auth() == 1
    assert service.db.item(a)["state"] == db.QUEUED


def test_block_pauses_host_without_spending_retries(service, manager):
    a, b, *_ = queued_setup(service, 2)
    service.set_items([a, b], "download")
    before = service.db.item(a)["attempts"]
    manager._handle_failure(service.db.item(a), "Sign in to confirm you're not a bot", BLOCKED)
    item = service.db.item(a)
    assert item["state"] == db.QUEUED and item["attempts"] == before
    assert service.queue_order() == [a, b]  # kept its place
    blocks = manager.active_blocks()
    assert blocks["youtube.com"]["level"] == 1
    assert abs(blocks["youtube.com"]["until"] - time.time() - BLOCK_BASE) < 5
    assert manager.blocked_events == [("youtube.com", 1)]
    # A parallel job hitting the same block doesn't double the wait.
    manager._handle_failure(service.db.item(b), "HTTP Error 429", BLOCKED)
    assert manager.active_blocks()["youtube.com"]["level"] == 1
    # Persisted: a new manager (daemon restart) still knows.
    assert DownloadManager(service).active_blocks()["youtube.com"]["level"] == 1
    # Expired, then blocked again: the wait doubles.
    manager.host_blocks["youtube.com"]["until"] = time.time() - 1
    manager._handle_failure(service.db.item(a), "HTTP Error 429", BLOCKED)
    assert manager.active_blocks()["youtube.com"]["level"] == 2
    manager.clear_host("youtube.com")
    assert manager.active_blocks() == {}


def test_one_403_retries_two_block(service, manager):
    a, b, *_ = queued_setup(service, 2)
    service.set_items([a, b], "download")
    manager._handle_failure(service.db.item(a), "HTTP Error 403: Forbidden", TRANSIENT)
    item = service.db.item(a)
    assert item["attempts"] == 1 and item["next_attempt_at"] > time.time()
    assert manager.active_blocks() == {}
    manager._handle_failure(service.db.item(b), "HTTP Error 403: Forbidden", TRANSIENT)
    assert "youtube.com" in manager.active_blocks()
    assert service.db.item(b)["attempts"] == 0


def test_permanent_fails_transient_retries(service, manager):
    a, b, *_ = queued_setup(service, 2)
    service.set_items([a, b], "download")
    manager._handle_failure(service.db.item(a), "Video unavailable", PERMANENT)
    assert service.db.item(a)["state"] == db.FAILED
    manager._handle_failure(service.db.item(b), "timed out", TRANSIENT)
    assert service.db.item(b)["state"] == db.QUEUED and service.db.item(b)["attempts"] == 1


def _started(manager, monkeypatch):
    started = []
    monkeypatch.setattr(manager, "_run_item", lambda item_id: started.append(item_id))
    monkeypatch.setattr(manager, "_blocked", lambda: None)
    return started


def wait_for(started, n):
    for _ in range(100):
        if len(started) >= n:
            return
        time.sleep(0.01)


def test_start_jobs_follows_queue_and_skips_blocked_host(service, manager, monkeypatch):
    a, b, c, *_ = queued_setup(service, 3)
    service.set_items([a, b, c], "download")
    service.move_in_queue(c, a)
    other = service.db.execute(
        "INSERT INTO items (canonical_key, canonical_url, title, state, first_seen_at) "
        "VALUES ('url:v', 'https://vimeo.com/1', 'v', 'queued', 0)").lastrowid
    started = _started(manager, monkeypatch)
    manager.config.set("downloads", "host_delay", 0)
    manager._next_check = 15
    manager._start_jobs()
    wait_for(started, 2)
    assert started == [c, other]  # first in queue order; one per host

    started.clear()
    manager.jobs.clear()
    manager.hosts.clear()
    manager.block_host("youtube.com", "bot check")
    manager._next_check = 15
    manager._start_jobs()
    wait_for(started, 1)
    assert started == [other]  # other sites carry on


def test_host_delay_spaces_out_downloads(service, manager, monkeypatch):
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    started = _started(manager, monkeypatch)
    manager.config.set("downloads", "host_delay", 30)
    manager.host_last_finished["youtube.com"] = time.time()
    manager._next_check = 15
    manager._start_jobs()
    time.sleep(0.05)
    assert started == []
    manager.host_last_finished["youtube.com"] = time.time() - 31
    manager._start_jobs()
    wait_for(started, 1)
    assert started == [a]


def test_shutdown_keeps_partials_user_cancel_removes_them(tmp_path):
    import sys
    from rss_automated.ytdlp import DownloadJob
    for keep in (True, False):
        temp = tmp_path / f"t{keep}"
        temp.mkdir()
        (temp / "video.part").write_bytes(b"x")
        job = DownloadJob([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path / "log", temp)
        import threading
        threading.Timer(0.3, lambda: job.cancel(keep_partials=keep)).start()
        result = job.run()
        assert result.cancelled
        assert (temp / "video.part").exists() is keep


# ------------------------------------------------------------ yt-dlp update check
def test_compare_versions():
    from rss_automated.ytdlp_update import compare
    latest = {"stable": "2026.12.06", "nightly": "2026.12.10.232943"}
    assert compare("2026.10.26", latest)["status"] == "outdated"  # only 47 days old, but a newer one is out
    assert compare("2026.12.06", latest)["status"] == "nightly"
    assert compare("2026.12.10.232943", latest)["status"] == "current"
    assert compare("2026.12.06", {"stable": "2026.12.06", "nightly": "2026.12.06.101010"})["status"] == "current"
    assert compare("2026.12.06", None)["status"] == "unknown"
    assert compare(None, latest)["status"] == "unknown"


def test_install_info_standalone(tmp_path):
    import zipfile
    from rss_automated.ytdlp_update import install_info
    binary = tmp_path / "yt-dlp"
    with zipfile.ZipFile(binary, "w") as z:
        z.writestr("__main__.py", "")
    info = install_info(str(binary))
    assert info["kind"] == "standalone" and info["self_update"]
    assert info["stable"] == f"{binary} -U" and info["nightly"].endswith("--update-to nightly")


def _diag_manager(service, monkeypatch, installed, selftest):
    m = DownloadManager(service)
    m.events = []
    m.on_host_blocked = lambda host, block: m.events.append(dict(block))
    monkeypatch.setattr(service, "ytdlp_latest", lambda max_age=0: {"stable": "2026.12.06", "nightly": "2026.12.10.232943"})
    monkeypatch.setattr(service, "ytdlp_version", lambda: installed)
    monkeypatch.setattr(service.ytdlp, "selftest", lambda: selftest)
    m.host_blocks["youtube.com"] = {"level": 1, "until": time.time() + 60}
    m._diagnose("youtube.com")
    return m.host_blocks["youtube.com"]


@pytest.mark.parametrize("installed, selftest, kind, channel", [
    ("2026.10.26", (True, "OK", ""), "outdated", "stable"),
    ("2026.12.06", (False, "media download fails: HTTP Error 403", TRANSIENT), "nightly", "nightly"),
    ("2026.12.06", (True, "OK", ""), "blocked", "nightly"),          # suggests nightly if it keeps happening
    ("2026.12.10.232943", (False, "nsig extraction failed", TRANSIENT), "broken", None),
    ("2026.12.10.232943", (False, "not a bot", BLOCKED), "blocked", None),
])
def test_block_diagnosis(service, monkeypatch, installed, selftest, kind, channel):
    b = _diag_manager(service, monkeypatch, installed, selftest)
    assert b["kind"] == kind
    assert b.get("channel") == channel
    if channel:
        assert b["command"]


def test_block_lifts_when_ytdlp_changes(service, manager, monkeypatch):
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    manager.host_blocks["youtube.com"] = {"level": 1, "until": time.time() + 999, "kind": "outdated",
                                          "ytdlp_stamp": "old"}
    started = _started(manager, monkeypatch)
    monkeypatch.setattr(service, "ytdlp_stamp", lambda: "new")
    manager.config.set("downloads", "host_delay", 0)
    manager._next_check = 15
    manager._start_jobs()
    wait_for(started, 1)
    assert started == [a] and manager.active_blocks() == {}


@pytest.mark.parametrize("channel_folders, expected", [
    (True, "My Chan/%(upload_date>%Y-%m-%d)s - %(title).150B [%(id)s].%(ext)s"),
    (False, "My Chan - %(upload_date>%Y-%m-%d)s - %(title).150B [%(id)s].%(ext)s"),
])
def test_channel_folders_option(service, tmp_path, channel_folders, expected):
    from rss_automated.ytdlp import build_download_argv
    argv = build_download_argv(service.ytdlp, "https://www.youtube.com/watch?v=abcdefghijk", root=tmp_path,
                               folder="My Chan", profile=service.db.profiles()[0], temp_dir=tmp_path / "t",
                               archive=None, channel_folders=channel_folders)
    assert argv[argv.index("-o") + 1] == expected


def test_delete_local_trashes_the_file_or_leaves_it_downloaded(service, tmp_path, monkeypatch):
    from rss_automated import service as service_mod
    subscribe(service, CH_A, [("vidvidvid01", "a video")], policy="manual")
    it = service.db.one("SELECT * FROM items")
    f = tmp_path / "a video.mkv"
    f.write_text("x")
    service.db.execute("UPDATE items SET state = 'downloaded', local_path = ? WHERE id = ?", (str(f), it["id"]))

    monkeypatch.setattr(service_mod, "trash", lambda p: False)
    with pytest.raises(service_mod.ServiceError, match="trash"):
        service.set_items([it["id"]], "delete_local")
    assert service.db.one("SELECT state FROM items")["state"] == db.DOWNLOADED

    trashed = []
    monkeypatch.setattr(service_mod, "trash", lambda p: trashed.append(p) or True)
    service.set_items([it["id"]], "delete_local")
    assert trashed == [str(f)]
    assert service.db.one("SELECT state FROM items")["state"] == "deleted_local"
    assert db.list_items(service.db, "downloaded") == []


def test_feed_title_names_bare_file_downloads(service, tmp_path):
    from rss_automated.ytdlp import build_download_argv
    argv = build_download_argv(service.ytdlp, "https://cdn.example/NDQ_236_v1.mp3", root=tmp_path,
                               folder="No Dumb Questions", profile=service.db.profiles()[0], temp_dir=tmp_path / "t",
                               archive=None, title="236 -  Fast 16: 100% / done")
    assert argv[argv.index("-o") + 1] == (
        "No Dumb Questions/%(upload_date>%Y-%m-%d)s - 236 - Fast 16: 100%% _ done [%(id)s].%(ext)s")


def test_dismissing_failures(service):
    from rss_automated import paths
    subscribe(service, CH_A, [("vidvidvid01", "one"), ("vidvidvid02", "two"), ("vidvidvid03", "three")], policy="manual")
    a, b, c = [r["id"] for r in service.db.query("SELECT id FROM items ORDER BY id")]
    service.db.execute("UPDATE items SET state = 'failed', next_attempt_at = 1 WHERE id IN (?, ?)", (a, b))
    service.db.execute("UPDATE items SET state = 'needs_auth' WHERE id = ?", (c,))
    partial = paths.temp_download_dir() / f"item-{a}"
    partial.mkdir(parents=True)
    (partial / "x.part").write_text("x")

    service.set_items([a], "dismiss")
    assert service.db.item(a)["state"] == db.DISMISSED and service.db.item(a)["next_attempt_at"] is None
    assert not partial.exists()
    assert sorted(r["id"] for r in db.list_items(service.db, "failed")) == [b, c]
    assert a in [r["id"] for r in db.list_items(service.db, "all")]

    assert service.dismiss_all_failed() == 2
    assert db.list_items(service.db, "failed") == []


def test_live_stream_waits_unless_record_now(service, monkeypatch):
    from rss_automated import downloads as dl_mod
    subscribe(service, CH_A, [("livelivel01", "a stream")], policy="manual")
    item_id = service.db.one("SELECT id FROM items")["id"]
    started = time.time() - 7200
    monkeypatch.setattr(service.ytdlp, "probe", lambda url: {
        "live_status": "is_live", "release_timestamp": started, "extractor_key": "Youtube", "id": "livelivel01"})
    seen = {}

    def fake_argv(*a, **kw):
        seen.update(kw)
        raise ValueError("stop before running yt-dlp")
    monkeypatch.setattr(dl_mod, "build_download_argv", fake_argv)
    manager = DownloadManager(service)

    service.set_items([item_id], "download")
    manager._process(item_id)
    it = service.db.item(item_id)
    assert it["state"] == db.WAITING and not seen
    assert it["note"].startswith("Live now (since ") and "Record Now" in it["note"]

    service.set_items([item_id], "record")
    assert service.db.item(item_id)["state"] == db.QUEUED and service.db.item(item_id)["live_record"] == 1
    manager._process(item_id)
    assert seen["live_from_start"] is True

    service.set_items([item_id], "download")  # a plain Download again goes back to waiting
    assert service.db.item(item_id)["live_record"] == 0


def test_live_wait_note_wording():
    from rss_automated.downloads import live_wait_note
    assert live_wait_note("post_live", None).startswith("The stream has ended")
    assert live_wait_note("is_live", None).startswith("Live now. ")


def test_live_from_start_flag(service, tmp_path):
    from rss_automated.ytdlp import build_download_argv
    kw = dict(root=tmp_path, folder="C", profile=service.db.profiles()[0], temp_dir=tmp_path / "t", archive=None)
    url = "https://www.youtube.com/watch?v=livelivel01"
    assert "--live-from-start" in build_download_argv(service.ytdlp, url, live_from_start=True, **kw)
    assert "--live-from-start" not in build_download_argv(service.ytdlp, url, **kw)


def test_low_disk_reason_and_kind(service, monkeypatch):
    import shutil
    from collections import namedtuple
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100e9, 96e9, 4.0e9))
    service.config.set("downloads", "min_free_space", "5G")
    manager = DownloadManager(service)
    manager.blocked_reason = manager._blocked()
    assert manager.blocked_reason.startswith("Only 4.0 GB free") and "at least 5G" in manager.blocked_reason
    assert manager.held_kind() == "disk"
    service.config.set("downloads", "paused", True)
    manager.blocked_reason = manager._blocked()
    assert manager.held_kind() == "paused"


def test_js_runtime_enabled_when_only_node_is_installed(service, monkeypatch):
    import shutil
    from rss_automated import ytdlp as ytdlp_mod
    installed = {"node": "/usr/bin/node"}
    monkeypatch.setattr(shutil, "which", lambda name: installed.get(name))
    monkeypatch.setattr(ytdlp_mod.YtDlp, "_has_option", lambda self, opt: True)
    assert service.ytdlp.js_runtime_args() == ["--js-runtimes", "node:/usr/bin/node"]
    installed["deno"] = "/usr/bin/deno"  # yt-dlp's default: nothing to add
    assert service.ytdlp.js_runtime_args() == []
    del installed["deno"]
    monkeypatch.setattr(ytdlp_mod.YtDlp, "_has_option", lambda self, opt: False)  # older yt-dlp
    assert service.ytdlp.js_runtime_args() == []


@pytest.mark.parametrize("message, seconds", [
    ("[youtube] WNg8TZ-Vw-0: Premieres in 10 hours", 10 * 3600),
    ("ERROR: [youtube] abc: This live event will begin in 3 days.", 3 * 86400),
    ("[youtube] abc: Premieres in 45 minutes", 45 * 60),
    ("[youtube] abc: This live event will begin in a few moments.", 5 * 60),
    ("[youtube] abc: Premiere will begin shortly", 5 * 60),
    ("[youtube] abc: Video unavailable", None),
    ("HTTP Error 403: Forbidden", None),
])
def test_scheduled_start_delay(message, seconds):
    from rss_automated.ytdlp import scheduled_start_delay
    assert scheduled_start_delay(message) == seconds


def test_scheduled_stream_error_waits_instead_of_failing(service, manager):
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    manager._handle_failure(service.db.item(a), "[youtube] WNg8TZ-Vw-0: Premieres in 10 hours", TRANSIENT)
    it = service.db.item(a)
    assert it["state"] == db.WAITING and it["live_status"] == "is_upcoming"
    assert it["attempts"] == 0 and it["error"] is None
    assert abs(it["next_attempt_at"] - (time.time() + 10 * 3600 + 600)) < 5  # starts, plus a little grace
    assert it["note"].startswith("Scheduled to start ")


def test_upcoming_probe_waits_until_start_and_late_streams_dont_loop(service, monkeypatch):
    subscribe(service, CH_A, [("upcoming001", "a premiere")], policy="manual")
    item_id = service.db.one("SELECT id FROM items")["id"]
    manager = DownloadManager(service)
    starts = time.time() + 17 * 3600
    monkeypatch.setattr(service.ytdlp, "probe", lambda url: {
        "live_status": "is_upcoming", "release_timestamp": starts, "extractor_key": "Youtube", "id": "upcoming001"})
    service.set_items([item_id], "download")
    manager._process(item_id)
    it = service.db.item(item_id)
    assert it["state"] == db.WAITING and abs(it["next_attempt_at"] - (starts + 600)) < 1

    # Past its start time but still not on: look again in a few minutes, not right away.
    monkeypatch.setattr(service.ytdlp, "probe", lambda url: {
        "live_status": "is_upcoming", "release_timestamp": time.time() - 3600, "extractor_key": "Youtube", "id": "upcoming001"})
    service.db.execute("UPDATE items SET state = 'queued' WHERE id = ?", (item_id,))
    manager._process(item_id)
    assert service.db.item(item_id)["next_attempt_at"] >= time.time() + 4 * 60


def test_scheduled_labels():
    gi = pytest.importorskip("gi")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from rss_automated.gui.widgets import until
    assert until(time.time() + 17 * 3600 + 60) == "in 17 hours"
    assert until(time.time() + 3600 + 60) == "in 1 hour"
    assert until(time.time() + 2 * 86400 + 60) == "in 2 days"
