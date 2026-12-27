"""Global settings in ~/.config/rss-automated/config.toml.

Per-feed settings live in the database; this file only holds global defaults.
"""

from __future__ import annotations

import copy
import re
import shlex
import shutil
import tomllib
from pathlib import Path
from typing import Any

from . import paths

DEFAULTS: dict[str, dict[str, Any]] = {
    "refresh": {
        "default_interval": "30m",
        "youtube_min_interval": "15m",
        "max_parallel": 4,
        "jitter_percent": 10,
    },
    "downloads": {
        "root": "",  # empty = $(xdg-user-dir VIDEOS)/RSS
        "max_parallel": 2,
        "rate_limit": "",  # e.g. "5M", passed to --limit-rate
        "pause_on_metered": True,
        "min_free_space": "5G",
        "default_profile": "Default video",
        "paused": False,
        "host_delay": 5,
        "channel_folders": True,  # false = all files directly in the library folder  # seconds between two downloads from the same site
    },
    "ytdlp": {
        "binary": "yt-dlp",
        # The user's own yt-dlp config is ignored so its -o / -P / downloader
        # options can't move files outside the app's library.
        "use_user_config": False,
        "cookies_from_browser": "",  # opt-in, e.g. "firefox"
        "selftest_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
    },
    "general": {
        "notify_new_review": True,
        "notify_downloaded": True,
        "notify_feed_failing": True,
        "player": "",  # empty = xdg-open
        "zoom": 1.0,  # the window's size: Ctrl+Plus / Ctrl+Minus / Ctrl+0
    },
}

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.I)
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*$", re.I)


def parse_duration(value: str | int | float) -> int:
    """'30m' -> 1800 seconds. Bare numbers are seconds."""
    if isinstance(value, (int, float)):
        return int(value)
    m = _DURATION_RE.match(value)
    if not m:
        raise ValueError(f"bad duration: {value!r}")
    mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2).lower()]
    return int(float(m.group(1)) * mult)


def format_duration(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0 and seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def parse_size(value: str | int) -> int:
    """'5G' -> bytes."""
    if isinstance(value, int):
        return value
    if not value:
        return 0
    m = _SIZE_RE.match(value)
    if not m:
        raise ValueError(f"bad size: {value!r}")
    mult = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[m.group(2).upper()]
    return int(float(m.group(1)) * mult)


def player_argv(player: str, path: str) -> list[str]:
    """The command that plays a file. Raises ValueError for a setting with an unclosed quote."""
    # The whole setting may be one program whose path has spaces in it.
    return [*([player] if shutil.which(player) else shlex.split(player)), "--", path]


class Config:
    def __init__(self, path: Path | None = None):
        self.path = path or paths.config_file()
        self.data: dict[str, dict[str, Any]] = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self) -> None:
        self.data = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            with open(self.path, "rb") as fh:
                user = tomllib.load(fh)
            for section, values in user.items():
                if isinstance(values, dict):
                    self.data.setdefault(section, {}).update(values)

    def get(self, section: str, key: str) -> Any:
        return self.data.get(section, {}).get(key, DEFAULTS.get(section, {}).get(key))

    def set(self, section: str, key: str, value: Any) -> None:
        self.data.setdefault(section, {})[key] = value

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(dump_toml(self.data))
        tmp.replace(self.path)

    # Convenience accessors -------------------------------------------------
    @property
    def download_root(self) -> Path:
        root = self.get("downloads", "root")
        return Path(root).expanduser() if root else paths.videos_dir() / "RSS"

    @property
    def default_interval(self) -> int:
        return parse_duration(self.get("refresh", "default_interval"))

    @property
    def youtube_min_interval(self) -> int:
        return parse_duration(self.get("refresh", "youtube_min_interval"))


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def dump_toml(data: dict[str, dict[str, Any]]) -> str:
    """Minimal writer for the flat section/key layout this file uses."""
    out = ["# RSS-automated global settings. Per-feed settings are in the app."]
    for section, values in data.items():
        out.append(f"\n[{section}]")
        for k, v in values.items():
            out.append(f"{k} = {_toml_value(v)}")
    return "\n".join(out) + "\n"
