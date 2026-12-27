"""Regressions: cancelling while yt-dlp looks a video up, option checks, bad settings, titles, retention, backfill."""

import json
import sqlite3
import time
from pathlib import Path

import pytest

from rss_automated import daemon, db, feeds, paths
from rss_automated.db import Database
from rss_automated.service import ServiceError
from rss_automated.ytdlp import (DownloadResult, YtDlpError, build_download_argv, join_passed_on, safe_dirname,
                                 validate_extra_args)

from conftest import yt_feed
from test_errors_queue import manager, queued_setup  # noqa: F401 - manager is a fixture
from test_service import CH_A, subscribe


# ------------------------------------------------------------------ cancel and dismiss
def start(manager, item_id):  # noqa: F811
    manager.hosts[item_id] = "youtube.com"
    manager.jobs[item_id] = None
    manager._run_item(item_id)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("dismiss", [False, True])
def test_cancel_during_the_lookup_sticks(service, manager, monkeypatch, fails, dismiss):  # noqa: F811
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")

    def probe(url):
        manager.cancel(a, dismiss=dismiss)
        if dismiss:
            service.set_items([a], "dismiss")
        if fails:
            raise YtDlpError("HTTP Error 500", "transient")
        return {"live_status": None}
    monkeypatch.setattr(service.ytdlp, "probe", probe)
    monkeypatch.setattr("rss_automated.ytdlp.DownloadJob.run", lambda job: pytest.fail("downloaded anyway"))
    start(manager, a)
    assert service.db.item(a)["state"] == (db.DISMISSED if dismiss else db.PENDING_REVIEW)


def test_cancel_just_before_the_download_starts_sticks(service, manager, monkeypatch):  # noqa: F811
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    monkeypatch.setattr(service.ytdlp, "probe", lambda url: {})

    def argv(*args, **kw):
        manager.cancel(a)
        return ["true"]
    monkeypatch.setattr("rss_automated.downloads.build_download_argv", argv)
    monkeypatch.setattr("rss_automated.ytdlp.DownloadJob.run", lambda job: pytest.fail("downloaded anyway"))
    start(manager, a)
    assert service.db.item(a)["state"] == db.PENDING_REVIEW
    assert not (paths.temp_download_dir() / f"item-{a}").exists()


def test_dismissing_a_running_download(service, manager, monkeypatch):  # noqa: F811
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    monkeypatch.setattr(service.ytdlp, "probe", lambda url: {})

    def run(job):
        manager.cancel(a, dismiss=True)
        assert job._cancelled.is_set()
        return DownloadResult(ok=False, cancelled=True)
    monkeypatch.setattr("rss_automated.ytdlp.DownloadJob.run", run)
    start(manager, a)
    assert service.db.item(a)["state"] == db.DISMISSED


def test_dismissing_a_waiting_retry_removes_its_partial_files(service):
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    temp = paths.temp_download_dir() / f"item-{a}"
    temp.mkdir(parents=True)
    service.set_items([a], "dismiss")
    assert not temp.exists()


# ------------------------------------------------------------------ yt-dlp options
@pytest.mark.parametrize("args", [
    ["--exec", "x"], ["--exe", "x"], ["--exec=x"], ["-oNAME"], ["-xoNAME"], ["-Uo"], ["--alias", "a,b", "x"],
    ["--use-postprocessor", "Exec"], ["--config-loc", "x"], ["-a", "list"], ["-f", "--ppa", "x", "-o", "y"]])
def test_denied_options(args):
    assert validate_extra_args(args)


@pytest.mark.parametrize("args", [
    ["--embed-subs"], ["-S", "res:720"], ["-N4"], ["--print", "title"], ["--netrc"], ["--sub-langs", "en,-live_chat"],
    ["--postprocessor-args", "-ac 2"], ["--ppa", "-o x"], ["--cookies-from-browser", "firefox"], ["-ic"]])
def test_allowed_options(args):
    assert validate_extra_args(args) == []


def test_passed_on_values_cannot_become_options():
    assert join_passed_on(["-f", "--ppa", "--exec x"]) == ["-f", "--ppa=--exec x"]


def argv_for(service, tmp_path, **kw):
    return build_download_argv(service.ytdlp, "https://example.com/v", root=tmp_path, folder=kw.pop("folder", "Ch"),
                               profile=service.db.profiles()[0], temp_dir=tmp_path, archive=None, **kw)


def test_speed_limit_is_passed_as_bytes(service, tmp_path):
    argv = argv_for(service, tmp_path, rate_limit="5MB")
    assert argv[argv.index("--limit-rate") + 1] == str(5 << 20)


@pytest.mark.parametrize("channel_folders", [True, False])
def test_long_japanese_names_fit_the_file_system(service, tmp_path, channel_folders):
    assert len(safe_dirname("あ" * 200).encode()) <= 255
    argv = argv_for(service, tmp_path, folder="あ" * 100, title="い" * 200, file_id="0123456789ab",
                    published=1.7e9, channel_folders=channel_folders)
    template = argv[argv.index("-o") + 1]
    # Leave room for ".fNNN.webm.part-Frag1234.part" and the like.
    assert len(Path(template).name.encode()) <= 230 and "あ" in template and "い" in template


# ------------------------------------------------------------------ settings
def test_unreadable_disk_limit_is_explained(service, manager):  # noqa: F811
    service.config.set("downloads", "min_free_space", "lots")
    assert "lots" in manager._blocked() and manager._blocked() and "size like" in manager._blocked()


def test_set_config_refuses_a_bad_size(service):
    d = daemon.Daemon.__new__(daemon.Daemon)
    d.config = service.config
    with pytest.raises(ValueError):
        d.dbus_SetConfig("downloads", "rate_limit", json.dumps("fast"))
    assert service.config.get("downloads", "rate_limit") == ""


def test_player_command(service, tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(daemon.subprocess, "Popen", lambda argv, **kw: ran.append(argv))
    spaced = tmp_path / "my player"
    spaced.write_text("#!/bin/sh\n")
    spaced.chmod(0o755)
    for player in ("mpv --fs", str(spaced), "", 'mpv "oops'):
        service.config.set("general", "player", player)
        daemon.play("/v.mkv", service.config)
    assert ran == [["mpv", "--fs", "--", "/v.mkv"], [str(spaced), "--", "/v.mkv"], ["xdg-open", "/v.mkv"]]


# ------------------------------------------------------------------ feeds
def rss(*entries):
    return ("<rss version='2.0'><channel><title>C</title>" + "".join(
        f"<item><guid>{n}</guid><title>{t}</title><link>{u}</link></item>" for n, (t, u) in enumerate(entries))
        + "</channel></rss>").encode()


@pytest.mark.parametrize("xml, title", [
    ("Q&amp;amp;A", "Q&A"), ("&lt;b&gt;Bold&lt;/b&gt; move", "Bold move"), ("I &lt;3 you", "I <3 you"),
    ("a &lt; b &amp;amp; c &gt; d", "a < b & c > d")])
def test_html_titles_become_plain_text(xml, title):
    assert feeds.parse(rss((xml, "https://a.example/1"))).entries[0].title == title


def test_one_malformed_link_does_not_lose_the_feed():
    parsed = feeds.parse(rss(("bad", "http://[broken"), ("port", "https://a.example:abc/"), ("good", "https://a.example/1")))
    assert [e.title for e in parsed.entries] == ["good"]


def test_auto_feeds_do_not_queue_articles(service):
    url = "https://blog.example/rss"
    service.fake.pages[url] = (200, rss(("post", "https://blog.example/1")))
    service.add_feed(url, {"policy": "auto", "download_latest": 1,
                           "resolved": {"url": url, "kind": "rss", "source_id": None, "title": "Blog", "variants": {}}})
    assert service.db.query("SELECT state FROM items")[0]["state"] == db.NEW


def test_backfill_finds_a_gap_below_newer_videos(service, monkeypatch):
    fid, _ = subscribe(service, CH_A, [("old00000001", "old")], policy="manual")
    service.db.execute("UPDATE item_sources SET seen_at = seen_at - 1000")
    feed = service.db.feed(fid)
    service.ingest(feed, feeds.parse(yt_feed(CH_A, [("new00000009", "new")])))
    playlist = [{"id": i, "title": i} for i in ("new00000009", "gap00000005", "old00000001", "backlog0000")]
    monkeypatch.setattr(service.ytdlp, "flat_playlist", lambda url, limit: playlist)
    assert service.backfill(fid)["new"] == 1
    assert service.db.item_by_key("youtube:gap00000005") and not service.db.item_by_key("youtube:backlog0000")


# ------------------------------------------------------------------ library
def downloaded(service, tmp_path, n, age_days):
    ids = queued_setup(service, n)
    for i in ids:
        f = tmp_path / f"{i}.mkv"
        f.write_text("x")
        service.db.execute("UPDATE items SET state = 'downloaded', local_path = ?, downloaded_at = ? WHERE id = ?",
                           (str(f), time.time() - age_days * 86400, i))
    return ids


def test_retention_counts_from_when_it_was_watched(service, tmp_path, monkeypatch):
    monkeypatch.setattr("rss_automated.service.trash", lambda p: Path(p).unlink() or True)
    a, b, c = downloaded(service, tmp_path, 3, age_days=30)
    service.db.execute("UPDATE feeds SET retention_json = ?", (json.dumps({"delete_watched_after_days": 7}),))
    service.set_items([a, b], "watched")
    assert service.apply_retention() == []
    service.db.execute("UPDATE items SET watched_at = ? WHERE id = ?", (time.time() - 8 * 86400, a))
    service.db.execute("UPDATE items SET watched_at = NULL WHERE id = ?", (b,))  # marked by an older version
    assert service.apply_retention() == [a]


def test_one_file_that_cannot_be_trashed_does_not_stop_the_rest(service, tmp_path, monkeypatch):
    a, b = downloaded(service, tmp_path, 2, age_days=0)
    monkeypatch.setattr("rss_automated.service.trash", lambda p: not p.endswith(f"/{a}.mkv"))
    with pytest.raises(ServiceError, match=f"{a}.mkv"):
        service.set_items([a, b], "delete_local")
    assert service.db.item(a)["state"] == db.DOWNLOADED and service.db.item(b)["state"] == db.DELETED_LOCAL


def test_forget_archive_matches_any_case(service):
    a, *_ = queued_setup(service, 1)
    service.add_alias(a, "Vimeo", "AbC")
    paths.archive_file().parent.mkdir(parents=True, exist_ok=True)
    paths.archive_file().write_text("vimeo AbC\nyoutube other000001\n")
    service.forget_archive(a)
    assert paths.archive_file().read_text() == "youtube other000001\n"


def test_migration_starts_the_watched_clock_now(tmp_path):
    path = tmp_path / "old.db"
    d = Database(path)
    d.execute("INSERT INTO items (canonical_key, canonical_url, watched, first_seen_at) VALUES ('k', 'u', 1, 0)")
    d.close()
    conn = sqlite3.connect(path)
    conn.executescript("ALTER TABLE items DROP COLUMN watched_at; PRAGMA user_version = 4;")
    conn.close()
    d = Database(path)
    assert time.time() - d.scalar("SELECT watched_at FROM items") < 60
    d.close()
