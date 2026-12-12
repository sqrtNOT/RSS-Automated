"""Canonical keys for deduplication (spec section 6.3).

Every piece of content gets one key. YouTube links in any form collapse to
`youtube:<id>`; other links are normalised (tracking params stripped etc.).
After yt-dlp has seen an item, its `<extractor> <id>` pair is added as an alias.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com", "youtu.be", "www.youtu.be",
}
YT_PATH_PREFIXES = ("/shorts/", "/live/", "/embed/", "/v/", "/e/")

TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "si", "feature", "ref", "ref_src",
                   "igshid", "spm", "_hsenc", "_hsmi", "yclid"}
TRACKING_PREFIXES = ("utm_",)


@dataclass(frozen=True)
class Canonical:
    key: str
    url: str
    media_kind: str | None = None  # "short" / "live" when the URL form says so


def youtube_id(url: str) -> tuple[str, str | None] | None:
    """Return (video_id, kind_hint) for any YouTube video URL form, else None."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host not in YT_HOSTS:
        return None
    path = parts.path
    if host.endswith("youtu.be"):
        vid = path.lstrip("/").split("/")[0]
        return (vid, None) if YT_ID_RE.match(vid) else None
    if path in ("/watch", "/watch/"):
        vid = dict(parse_qsl(parts.query)).get("v", "")
        return (vid, None) if YT_ID_RE.match(vid) else None
    for prefix in YT_PATH_PREFIXES:
        if path.startswith(prefix):
            vid = path[len(prefix):].split("/")[0]
            if YT_ID_RE.match(vid):
                hint = {"/shorts/": "short", "/live/": "live"}.get(prefix)
                return vid, hint
    return None


def youtube_canonical(video_id: str, hint: str | None = None) -> Canonical:
    return Canonical(f"youtube:{video_id}", f"https://www.youtube.com/watch?v={video_id}", hint)


def normalize_url(url: str) -> str:
    """Generic URL normalisation: lowercase scheme/host, drop default port,
    fragment, tracking params and trailing slash; sort the query."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower() or "http"
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)
    ]
    query.sort()
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    # http and https point at the same content for dedup purposes.
    if scheme == "http":
        scheme = "https"
    return urlunsplit((scheme, host, path, urlencode(query), ""))


def canonicalize(url: str, youtube_video_id: str | None = None) -> Canonical:
    """Canonical form of a feed entry's content URL.

    `youtube_video_id` is the feed's `yt:videoId`, which wins when present.
    """
    if youtube_video_id and YT_ID_RE.match(youtube_video_id):
        hint = youtube_id(url)[1] if youtube_id(url) else None
        return youtube_canonical(youtube_video_id, hint)
    yt = youtube_id(url)
    if yt:
        return youtube_canonical(*yt)
    norm = normalize_url(url)
    return Canonical(f"url:{norm}", url.strip())


def alias_key(extractor_key: str, video_id: str) -> str:
    """Key in yt-dlp download-archive form, e.g. 'youtube dQw4w9WgXcQ'."""
    return f"{extractor_key.lower()} {video_id}"


def key_from_archive_line(line: str) -> list[str]:
    """Keys implied by one line of a yt-dlp --download-archive file."""
    parts = line.strip().split(None, 1)
    if len(parts) != 2:
        return []
    extractor, vid = parts[0].lower(), parts[1].strip()
    keys = [alias_key(extractor, vid)]
    if extractor == "youtube" and YT_ID_RE.match(vid):
        keys.insert(0, f"youtube:{vid}")
    return keys


def is_safe_media_url(url: str) -> bool:
    """Only http(s) URLs are handed to yt-dlp, and never anything that could parse as an option."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and not url.startswith("-")
