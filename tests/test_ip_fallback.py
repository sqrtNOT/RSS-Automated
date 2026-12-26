"""A site that refuses one of the computer's two addresses (IPv4 or IPv6) gets tried over the other."""

import time

import pytest

from rss_automated import db
from rss_automated.downloads import DownloadManager
from rss_automated.ytdlp import BLOCKED, TRANSIENT, YtDlpError, is_unreachable

from test_errors_queue import manager, queued_setup  # noqa: F401 - manager is a fixture

BOT = "Sign in to confirm you're not a bot"
HOST = "youtube.com"


@pytest.fixture
def net(monkeypatch):
    families = [6, 4]
    monkeypatch.setattr("rss_automated.downloads.ip_families", lambda: list(families))
    return families


def run(service, manager, monkeypatch, item_id, answers):  # noqa: F811
    """One attempt with yt-dlp faked: answers = {ip version: error or None}. Returns the flags it ran with."""
    seen = []

    def probe(url):
        flags = [a for a in service.ytdlp.base_argv() if a in ("-4", "-6")]
        seen.extend(flags or ["default"])
        error = answers[int(flags[0][1]) if flags else 6]
        if error:
            raise YtDlpError(*error)
        return {"live_status": "is_upcoming", "release_timestamp": time.time() + 3600}  # stops before a download
    monkeypatch.setattr(service.ytdlp, "probe", probe)
    manager.hosts[item_id] = HOST
    manager._run_item(item_id)
    return seen


def test_blocked_address_falls_back_to_the_other(service, manager, monkeypatch, net):  # noqa: F811
    a, b, *_ = queued_setup(service, 2)
    service.set_items([a, b], "download")
    answers = {6: (BOT, BLOCKED), 4: None}
    assert run(service, manager, monkeypatch, a, answers) == ["default"]
    item = service.db.item(a)
    assert item["state"] == db.QUEUED and item["attempts"] == 0 and item["next_attempt_at"] is None
    assert "trying IPv4" in item["note"]
    assert manager.active_blocks() == {} and service.queue_order() == [a, b]
    assert run(service, manager, monkeypatch, a, answers) == ["-4"]
    assert service.db.item(a)["state"] == db.WAITING  # got through
    assert run(service, manager, monkeypatch, b, answers) == ["-4"]  # the next one starts with what works
    assert DownloadManager(service).host_ip == {HOST: 4}  # and so does a restarted service


def test_pauses_only_when_both_are_blocked_then_tries_both_again(service, manager, monkeypatch, net):  # noqa: F811
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    answers = {6: (BOT, BLOCKED), 4: (BOT, BLOCKED)}
    run(service, manager, monkeypatch, a, answers)
    assert run(service, manager, monkeypatch, a, answers) == ["-4"]
    block = manager.active_blocks()[HOST]
    assert block["level"] == 1 and "both" in block["ip_note"]
    manager.host_blocks[HOST]["until"] = 0
    assert run(service, manager, monkeypatch, a, answers) == ["-4"]
    assert manager.active_blocks() == {}  # IPv6 gets another go before the next pause
    assert run(service, manager, monkeypatch, a, answers) == ["-6"]
    assert manager.active_blocks()[HOST]["level"] == 2


def test_a_403_switches_address_without_spending_a_retry(service, manager, monkeypatch, net):  # noqa: F811
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    run(service, manager, monkeypatch, a, {6: ("HTTP Error 403: Forbidden", TRANSIENT), 4: None})
    assert service.db.item(a)["attempts"] == 0 and manager.host_ip[HOST] == 4


def test_unreachable_fallback_counts_as_the_original_block(service, manager, monkeypatch, net):  # noqa: F811
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    answers = {6: (BOT, BLOCKED), 4: ("Failed to establish a new connection: [Errno 101] Network is unreachable", TRANSIENT)}
    run(service, manager, monkeypatch, a, answers)
    run(service, manager, monkeypatch, a, answers)
    assert manager.active_blocks()[HOST]["reason"] == BOT
    assert service.db.item(a)["attempts"] == 0


def test_one_address_only_pauses_at_once_and_says_why(service, manager, monkeypatch, net):  # noqa: F811
    net[:] = [4]
    a, *_ = queued_setup(service, 1)
    service.set_items([a], "download")
    run(service, manager, monkeypatch, a, {6: (BOT, BLOCKED)})
    assert "only has IPv4" in manager.active_blocks()[HOST]["ip_note"]


def test_remembered_address_is_dropped_on_a_network_without_it(manager, net):  # noqa: F811
    manager.host_ip[HOST] = 6
    assert manager._ip_for(HOST) == 6
    net[:] = [4]
    assert manager._ip_for(HOST) is None


def test_flag_applies_only_inside_over(service):
    y = service.ytdlp
    with y.over(6):
        assert "-6" in y.base_argv()
        with y.over(None):
            assert "-6" not in y.base_argv()
    assert "-6" not in y.base_argv() and "-4" not in y.base_argv()
    assert is_unreachable("[Errno 101] Network is unreachable") and not is_unreachable(BOT)
