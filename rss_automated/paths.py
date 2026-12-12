"""XDG locations. Every directory can be redirected with RSSA_HOME for tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

APP_DIR = "rss-automated"


def _xdg(var: str, default: str) -> Path:
    base = os.environ.get("RSSA_HOME")
    if base:
        return Path(base) / var.lower().removeprefix("xdg_").removesuffix("_home")
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / default


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / APP_DIR


def data_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / APP_DIR


def cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / APP_DIR


def config_file() -> Path:
    return config_dir() / "config.toml"


def db_file() -> Path:
    return data_dir() / "rssa.db"


def archive_file() -> Path:
    """yt-dlp --download-archive file the app manages (second guard against dupes)."""
    return data_dir() / "download-archive.txt"


def thumbs_dir() -> Path:
    return cache_dir() / "thumbnails"


def logs_dir() -> Path:
    return cache_dir() / "logs"


def temp_download_dir() -> Path:
    return cache_dir() / "partial"


def videos_dir() -> Path:
    try:
        out = subprocess.run(["xdg-user-dir", "VIDEOS"], capture_output=True, text=True, timeout=5)
        path = out.stdout.strip()
        # Some setups point VIDEOS at $HOME itself; don't fill the home folder with channel dirs.
        if out.returncode == 0 and path and Path(path).resolve() != Path.home().resolve():
            return Path(path)
    except (OSError, subprocess.SubprocessError):
        pass
    return Path.home() / "Videos"


def ensure_dirs() -> None:
    for d in (config_dir(), data_dir(), cache_dir(), thumbs_dir(), logs_dir(), temp_download_dir()):
        d.mkdir(parents=True, exist_ok=True)
