"""GUI helpers: zoom levels and the scheduled-stream countdown (the GTK side is checked by hand)."""

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")

from rss_automated.gui import zoom  # noqa: E402


def test_steps_stop_at_the_ends():
    assert zoom.step(1.0, 1) == 1.1
    assert zoom.step(1.0, -1) == 0.9
    assert zoom.step(zoom.LEVELS[-1], 1) == zoom.LEVELS[-1]
    assert zoom.step(zoom.LEVELS[0], -1) == zoom.LEVELS[0]


@pytest.mark.parametrize("value, expected", [(1.0, 1.0), (1.3, 1.25), (9, 3.0), (0.1, 0.5), ("x", 1.0), (None, 1.0)])
def test_clamp_snaps_to_a_level(value, expected):
    assert zoom.clamp(value) == expected


def test_label():
    assert zoom.label(1.25) == "125%"
    assert zoom.label(0.67) == "67%"


def test_zoom_saved_in_config(tmp_path):
    from rss_automated.config import Config
    c = Config(tmp_path / "config.toml")
    assert c.get("general", "zoom") == 1.0
    c.set("general", "zoom", 1.5)
    c.save()
    assert Config(tmp_path / "config.toml").get("general", "zoom") == 1.5


def test_countdown_format():
    from rss_automated.gui.widgets import countdown, scheduled_at
    now = 1_000_000.0
    assert countdown(now + 9 * 3600 + 41 * 60 + 5, now) == "9:41:05"
    assert countdown(now + 65, now) == "0:01:05"
    assert countdown(now + 2 * 86400 + 3 * 3600 + 7, now) == "2d 03:00:07"
    assert countdown(now - 1, now) == "now"
    assert scheduled_at({"state": "waiting", "live_status": "is_upcoming", "next_attempt_at": 5.0}) == 5.0
    assert scheduled_at({"state": "waiting", "live_status": "is_live", "next_attempt_at": 5.0}) is None
