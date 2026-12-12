"""Is the installed yt-dlp the newest one?

YouTube changes things on its side and yt-dlp ships fixes within days, so "old" doesn't matter:
"is there a newer release" does. Fixes usually land in the nightly build first, so that is
checked too. Only GitHub's public release API is contacted; nothing about the user is sent.
"""

from __future__ import annotations

import json
import os
import shutil
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from . import USER_AGENT

RELEASE_APIS = {
    "stable": "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest",
    "nightly": "https://api.github.com/repos/yt-dlp/yt-dlp-nightly-builds/releases/latest",
}


def parse_version(v: str | None) -> tuple[int, ...] | None:
    """'2026.12.06' / '2026.12.10.232943' -> comparable tuple."""
    if not v:
        return None
    try:
        return tuple(int(x) for x in v.strip().split("."))
    except ValueError:
        return None


def fetch_latest(timeout: int = 15) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for channel, url in RELEASE_APIS.items():
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https URL
                out[channel] = json.loads(r.read().decode()).get("tag_name")
        except (OSError, ValueError):
            out[channel] = None
    return out


def compare(installed: str | None, latest: dict[str, Any] | None) -> dict[str, Any]:
    """status: current | outdated (newer stable) | nightly (stable is current, nightly is newer) | unknown."""
    inst = parse_version(installed)
    stable = parse_version((latest or {}).get("stable"))
    nightly = parse_version((latest or {}).get("nightly"))
    if inst is None or (stable is None and nightly is None):
        return {"status": "unknown"}
    # Compare on the date part, so nightly 2026.12.06.1234 counts as "has 2026.12.06".
    if stable and inst[:3] < stable[:3]:
        return {"status": "outdated", "latest": latest.get("stable")}
    if nightly and inst < nightly and inst[:3] < nightly[:3]:
        return {"status": "nightly", "latest": latest.get("nightly")}
    return {"status": "current"}


def install_info(binary: str) -> dict[str, Any]:
    """How this yt-dlp was installed, and the command that updates it."""
    path = shutil.which(binary) or binary
    real = Path(path).resolve()
    info: dict[str, Any] = {"path": path, "self_update": False}
    standalone = False
    try:
        with open(real, "rb") as f:
            standalone = f.read(4) == b"\x7fELF" or zipfile.is_zipfile(real)
    except OSError:
        pass
    if standalone:
        writable = os.access(real, os.W_OK) and os.access(real.parent, os.W_OK)
        sudo = "" if writable else "sudo "
        info.update(kind="standalone", self_update=writable,
                    stable=f"{sudo}{path} -U", nightly=f"{sudo}{path} --update-to nightly")
    elif str(real).startswith("/usr/bin/"):
        info.update(kind="distro", stable="sudo apt install --only-upgrade yt-dlp",
                    nightly="Distro packages lag behind; install the official build: "
                            "https://github.com/yt-dlp/yt-dlp#installation")
    elif "pipx" in str(real):
        info.update(kind="pipx", stable="pipx upgrade yt-dlp",
                    nightly='pipx install --force --pip-args=--pre "yt-dlp[default]"')
    else:
        info.update(kind="pip", stable='python3 -m pip install -U "yt-dlp[default]"',
                    nightly='python3 -m pip install -U --pre "yt-dlp[default]"')
    return info
