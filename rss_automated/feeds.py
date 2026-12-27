"""Fetching and parsing feeds, and turning a pasted URL into a feed URL."""

from __future__ import annotations

import calendar
import html
import logging
import time
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import feedparser

from . import USER_AGENT
from .canonical import youtube_id
from .ytdlp import YtDlp

log = logging.getLogger(__name__)

MAX_FEED_BYTES = 10 * 1024 * 1024
YT_FEED = "https://www.youtube.com/feeds/videos.xml"
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
NICO_RE = re.compile(r"^https?://(?:www\.)?nicovideo\.jp/(user/\d+/video|mylist/\d+|user/\d+/mylist/\d+)")
VIDEO_HOSTS = ("youtube.com", "youtu.be", "nicovideo.jp", "nico.ms", "vimeo.com", "dailymotion.com", "twitch.tv",
               "bilibili.com", "rumble.com", "odysee.com", "bitchute.com", "streamable.com")


class FeedError(RuntimeError):
    pass


# ---------------------------------------------------------------- fetching
@dataclass
class FetchResult:
    status: int
    content: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    retry_after: float | None = None
    final_url: str | None = None
    content_type: str = ""


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        return parsedate_to_datetime(value).timestamp() - time.time()
    except (TypeError, ValueError):
        return None


def fetch(url: str, etag: str | None = None, last_modified: str | None = None, timeout: int = 30) -> FetchResult:
    if urlsplit(url).scheme not in ("http", "https"):
        raise FeedError(f"unsupported URL scheme: {url}")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/atom+xml, application/rss+xml, application/xml;q=0.9, text/html;q=0.5, */*;q=0.1"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_FEED_BYTES + 1)
            if len(data) > MAX_FEED_BYTES:
                raise FeedError("feed is larger than 10 MB")
            return FetchResult(resp.status, data, resp.headers.get("ETag"), resp.headers.get("Last-Modified"),
                               None, resp.geturl(), resp.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return FetchResult(304, etag=etag, last_modified=last_modified)
        return FetchResult(e.code, retry_after=_retry_after(e.headers.get("Retry-After")) if e.headers else None)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FeedError(f"network error: {getattr(e, 'reason', e)}") from None


# ----------------------------------------------------------------- parsing
@dataclass
class Entry:
    guid: str
    url: str
    title: str = ""
    author: str | None = None
    description: str | None = None
    thumbnail: str | None = None
    published: float | None = None
    yt_video_id: str | None = None
    views: int | None = None
    media_kind: str = "video"
    duration: int | None = None
    page_url: str | None = None  # the entry's <link>, when the media URL is an enclosure


@dataclass
class ParsedFeed:
    title: str = ""
    site_url: str | None = None
    icon_url: str | None = None
    entries: list[Entry] = field(default_factory=list)
    is_feed: bool = False


def _ts(struct: Any) -> float | None:
    try:
        return float(calendar.timegm(struct)) if struct else None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_video_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS)


# Bump when parse() extracts more from the same feed XML: stored ETags are then dropped once
# so existing items get re-parsed instead of the server answering 304 Not Modified.
PARSER_VERSION = 6

IMG_TAG = re.compile(r"<img\b[^>]*>", re.I)


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf"""\b{name}\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", tag, re.I)
    return None if m is None else html.unescape(next(g for g in m.groups() if g is not None))


def _img_text(m: re.Match) -> str:
    """An image keeps its hover text (title, else alt): for a comic that's often the punchline."""
    text = _attr(m.group(0), "title") or _attr(m.group(0), "alt") or ""
    return f"\n{text}\n" if text else ""


def _duration(value: str | None) -> int | None:
    """itunes:duration: seconds, MM:SS or HH:MM:SS."""
    parts = (value or "").strip().split(":")
    if not parts[0] or len(parts) > 3 or not all(p.strip().isdigit() for p in parts):
        return None
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + int(p)
    return seconds or None


def _absolute(base_url: str, url: str) -> str | None:
    """A link from an entry as an absolute URL; None if it's malformed ("http://[broken", "https://host:abc")."""
    try:
        url = urljoin(base_url, url)
        urlsplit(url).port  # only checked when it's read
    except ValueError:
        return None
    return url


def _first_image(text: str | None, base_url: str) -> str | None:
    for tag in IMG_TAG.findall(text or ""):
        src = _attr(tag, "src")
        if not src or src.startswith("data:"):
            continue
        if _attr(tag, "width") == "1" or _attr(tag, "height") == "1":
            continue  # tracking pixel
        return _absolute(base_url, src)
    return None


def _strip_html(text: str | None) -> str | None:
    if not text:
        return text
    text = IMG_TAG.sub(lambda m: _img_text(m).replace("<", "&lt;"), text)
    text = re.sub(r"(?i)<br\s*/?>|</p>", "\n", text)
    text = re.sub(r"</?[a-zA-Z!?][^>]*>", "", text)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _title(d: Any) -> str:
    """A feed's or entry's title as plain text. feedparser leaves entities and tags in HTML titles."""
    title = d.get("title", "") or ""
    if (d.get("title_detail") or {}).get("type") in ("text/html", "application/xhtml+xml"):
        title = _strip_html(title) or ""
    return title


def parse(content: bytes, base_url: str = "") -> ParsedFeed:
    d = feedparser.parse(content)
    feed = d.get("feed", {})
    is_feed = bool(d.get("version")) or bool(d.get("entries"))
    out = ParsedFeed(
        title=_title(feed),
        site_url=feed.get("link"),
        icon_url=(feed.get("image") or {}).get("href") or feed.get("icon") or feed.get("logo"),
        is_feed=is_feed,
    )
    for e in d.get("entries", []):
        link = e.get("link") or ""
        kind = "article"
        # Upstream rule: an attached video/audio file beats the page link.
        media_url = None
        for l in e.get("links", []) or []:
            t = (l.get("type") or "").lower()
            if t.startswith(("video/", "audio/")):
                media_url = l.get("href")
                kind = "audio" if t.startswith("audio/") else "video"
                break
        url = media_url or link
        url = _absolute(base_url, url) if url else None
        if not url:
            continue
        yt_vid = e.get("yt_videoid")
        if yt_vid or _is_video_host(url):
            kind = "video"
        yt = youtube_id(url)
        if yt and yt[1] == "short":
            kind = "short"
        views = None
        stats = e.get("media_statistics")
        if isinstance(stats, dict) and stats.get("views") is not None:
            try:
                views = int(stats["views"])
            except (TypeError, ValueError):
                pass
        if yt_vid and views == 0 and kind == "video":
            # The feed can't tell upcoming premieres from live streams; yt-dlp decides before download.
            kind = "upcoming"
        thumb = None
        if e.get("media_thumbnail"):
            thumb = e["media_thumbnail"][0].get("url")
        elif e.get("image") and isinstance(e["image"], dict):
            thumb = e["image"].get("href")
        description = e.get("media_description") or e.get("summary") or None
        if not thumb:
            for l in e.get("links", []) or []:
                if (l.get("type") or "").lower().startswith("image/") and l.get("href"):
                    thumb = _absolute(base_url, l["href"])
                    break
        if not thumb:
            html_parts = [c.get("value") for c in e.get("content", []) or []] + [description]
            thumb = next((t for t in (_first_image(h, url) for h in html_parts) if t), None)
        if description and "<" in description:
            description = _strip_html(description)
        elif description and "&" in description:
            description = html.unescape(description).strip()  # entities without tags (Substack CDATA)
        out.entries.append(Entry(
            guid=e.get("id") or e.get("guid") or url,
            url=url,
            title=_title(e),
            author=e.get("author"),
            description=description,
            thumbnail=thumb,
            published=_ts(e.get("published_parsed") or e.get("updated_parsed")),
            yt_video_id=yt_vid,
            views=views,
            media_kind=kind,
            duration=_duration(e.get("itunes_duration")),
            page_url=_absolute(base_url, link) if link and media_url else None,
        ))
    return out


# ------------------------------------------------------- YouTube feed URLs
def youtube_channel_feed(channel_id: str) -> str:
    return f"{YT_FEED}?channel_id={channel_id}"


def youtube_playlist_feed(playlist_id: str) -> str:
    return f"{YT_FEED}?playlist_id={playlist_id}"


def youtube_no_shorts_feed(channel_id: str) -> str:
    """Uploads playlist minus Shorts: UULF + the channel id without its UC prefix."""
    return youtube_playlist_feed("UULF" + channel_id[2:])


def youtube_uploads_playlist_url(feed: dict[str, Any]) -> str | None:
    """Playlist yt-dlp can page through for backfill."""
    source = feed.get("source_id") or ""
    if feed.get("kind") == "youtube_channel" and CHANNEL_ID_RE.match(source):
        return f"https://www.youtube.com/playlist?list=UU{source[2:]}"
    if feed.get("kind") == "youtube_playlist" and source:
        return f"https://www.youtube.com/playlist?list={source}"
    return None


# YouTube keeps one upload playlist per type, each with its own feed. They don't overlap,
# and together they cover the channel's uploads, so they tell videos, Shorts and streams apart.
TYPE_PLAYLIST_PREFIX = {"video": "UULF", "short": "UUSH", "live": "UULV"}


def youtube_channel_id(feed: dict[str, Any]) -> str | None:
    """The UC… id behind a channel feed or one of its upload-playlist feeds."""
    source = feed.get("source_id") or ""
    if feed.get("kind") == "youtube_channel" and CHANNEL_ID_RE.match(source):
        return source
    if feed.get("kind") == "youtube_playlist":
        for prefix in ("UULF", "UUSH", "UULV", "UU"):
            if source.startswith(prefix) and CHANNEL_ID_RE.match("UC" + source[len(prefix):]):
                return "UC" + source[len(prefix):]
    return None


def youtube_type_feed(channel_id: str, content_type: str) -> str:
    return youtube_playlist_feed(TYPE_PLAYLIST_PREFIX[content_type] + channel_id[2:])


def parse_youtube_feed_url(url: str) -> tuple[str, str] | None:
    """('youtube_channel', UC…) / ('youtube_playlist', PL…) for a feeds/videos.xml URL."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in ("www.youtube.com", "youtube.com") or parts.path != "/feeds/videos.xml":
        return None
    q = parse_qs(parts.query)
    if q.get("channel_id"):
        return "youtube_channel", q["channel_id"][0]
    if q.get("playlist_id"):
        return "youtube_playlist", q["playlist_id"][0]
    return None


# -------------------------------------------------------- adding a feed
@dataclass
class Candidate:
    """What a pasted URL resolved to. `variants` lets the UI offer All / Exclude Shorts."""

    url: str
    kind: str
    source_id: str | None = None
    title: str = ""
    variants: dict[str, str] = field(default_factory=dict)


def _youtube_candidate(url: str, ytdlp: YtDlp) -> Candidate:
    feed = parse_youtube_feed_url(url)
    if feed:
        kind, source = feed
        if kind == "youtube_channel":
            return Candidate(url, kind, source, variants={"all": url, "no_shorts": youtube_no_shorts_feed(source)})
        if source.startswith("UULF"):
            ch = "UC" + source[4:]
            return Candidate(url, kind, source, variants={"all": youtube_channel_feed(ch), "no_shorts": url})
        return Candidate(url, kind, source)
    parts = urlsplit(url)
    m = re.match(r"^/channel/(UC[A-Za-z0-9_-]{22})", parts.path)
    if m:
        ch = m.group(1)
        return Candidate(youtube_channel_feed(ch), "youtube_channel", ch,
                         variants={"all": youtube_channel_feed(ch), "no_shorts": youtube_no_shorts_feed(ch)})
    list_id = parse_qs(parts.query).get("list", [None])[0]
    if parts.path == "/playlist" and list_id:
        info = ytdlp.resolve_channel(url) if not list_id.startswith("UU") else {}
        return Candidate(youtube_playlist_feed(list_id), "youtube_playlist", list_id,
                         title=info.get("playlist_title") or "")
    info = ytdlp.resolve_channel(url)
    ch = info["channel_id"]
    return Candidate(youtube_channel_feed(ch), "youtube_channel", ch, title=info["title"],
                     variants={"all": youtube_channel_feed(ch), "no_shorts": youtube_no_shorts_feed(ch)})


def discover_links(html: bytes, base_url: str) -> list[str]:
    """<link rel="alternate" type="application/rss+xml"> autodiscovery."""
    try:
        import lxml.html
        doc = lxml.html.fromstring(html)
        hrefs = doc.xpath('//link[@rel="alternate"][contains(@type,"rss") or contains(@type,"atom")]/@href')
    except Exception:  # noqa: BLE001 - lxml optional; fall back to a regex
        hrefs = re.findall(
            rb'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]*href=["\']([^"\']+)', html, re.I)
        hrefs = [h.decode("utf-8", "replace") for h in hrefs]
    return [urljoin(base_url, h) for h in hrefs]


def resolve(url: str, ytdlp: YtDlp) -> Candidate:
    """Turn whatever the user pasted into a subscribable feed URL (spec 6.1)."""
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith(("youtube.com", "youtu.be", "youtube-nocookie.com")):
        return _youtube_candidate(url, ytdlp)
    m = NICO_RE.match(url)
    if m and "rss=" not in url:
        return Candidate(f"https://www.nicovideo.jp/{m.group(1)}?rss=2.0", "generic")
    res = fetch(url)
    if res.status != 200:
        raise FeedError(f"HTTP {res.status} fetching {url}")
    parsed = parse(res.content, res.final_url or url)
    if parsed.is_feed and (parsed.entries or parsed.title):
        return Candidate(res.final_url or url, "generic", title=parsed.title)
    links = discover_links(res.content, res.final_url or url)
    if not links:
        raise FeedError("no RSS or Atom feed found at that address")
    return Candidate(links[0], "generic")
