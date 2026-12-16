"""Substack video podcasts.

A Substack podcast feed only links each episode's audio (an MP3 on api.substack.com), even when
the post also has a video. The post API says whether it does:
`https://<publication>/api/v1/posts/<slug>` has `videoUpload` {id, state, duration}, and
`https://<publication>/api/v1/video/upload/<id>/src?type=hls` redirects to the stream.
yt-dlp's own Substack extractor can't always read the post page, so the app asks the API itself.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from . import USER_AGENT

log = logging.getLogger(__name__)

POST_PATH = re.compile(r"^/p/([^/?#]+)/?$")
AUDIO_HOSTS = ("api.substack.com", "substackcdn.com")


@dataclass
class Video:
    stream_url: str
    duration: int | None


def is_podcast_audio(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in AUDIO_HOSTS)


def post_api_url(post_url: str) -> str | None:
    """`https://pub.substack.com/p/slug` (or a custom domain) -> its post API URL."""
    parts = urlsplit(post_url)
    m = POST_PATH.match(parts.path or "")
    if parts.scheme not in ("http", "https") or not parts.hostname or not m:
        return None
    return f"https://{parts.hostname}/api/v1/posts/{m.group(1)}"


def _get_json(url: str, timeout: float = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310 - https only, built above
        return json.loads(res.read(2_000_000))


def find_video(post_url: str, get_json: Callable[[str], Any] = _get_json) -> Video | None:
    """The post's video, if it has a finished one. Any error means "no video"."""
    api = post_api_url(post_url)
    if not api:
        return None
    try:
        post = get_json(api)
    except Exception as e:  # noqa: BLE001 - network or format trouble: fall back to the audio
        log.info("substack: no post data for %s (%s)", post_url, e)
        return None
    upload = post.get("videoUpload") if isinstance(post, dict) else None
    if not isinstance(upload, dict) or not upload.get("id") or upload.get("state") not in (None, "transcoded"):
        return None
    host = urlsplit(post_url).hostname
    duration = upload.get("duration")
    return Video(stream_url=f"https://{host}/api/v1/video/upload/{upload['id']}/src?type=hls",
                 duration=int(duration) if isinstance(duration, (int, float)) and duration > 0 else None)
