"""Core operations: subscribing, refreshing, ingesting entries, item actions.

The daemon wraps this with threads, a scheduler and D-Bus. Nothing in here
blocks on a GUI, so it is also what the tests drive directly.
"""

from __future__ import annotations

import json
import logging
import random
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import db, feeds, paths, policy, substack, ytdlp_update
from .canonical import alias_key, canonicalize, key_from_archive_line
from .config import Config
from .db import Database
from .ytdlp import BLOCKED, YtDlp, YtDlpError, scheduled_start_delay, validate_extra_args, check_output_template

log = logging.getLogger(__name__)

MAX_BACKOFF = 24 * 3600
FAILING_BADGE_AFTER = 3
UPCOMING_RECHECK = 6 * 3600  # start times get moved
STARTED_RECHECK = 15 * 60  # due or live: until it's over
UPCOMING_GIVE_UP = 14 * 86400  # old placeholders that never went live

Emit = Callable[[str, Any], None]


class ServiceError(RuntimeError):
    pass


class Service:
    def __init__(self, database: Database, config: Config, ytdlp: YtDlp | None = None,
                 emit: Emit | None = None, fetcher: Callable[..., feeds.FetchResult] | None = None):
        self.db = database
        self.config = config
        self.ytdlp = ytdlp or YtDlp(config)
        self.emit: Emit = emit or (lambda kind, payload: None)
        self.fetch = fetcher or feeds.fetch
        if not database.readonly:
            self._reparse_after_parser_change()

    def _reparse_after_parser_change(self) -> None:
        """A newer parser may read more out of the same XML (images, hover text). Servers answer
        304 Not Modified to a stored ETag, so forget those once to fetch and re-parse every feed."""
        if self.db.get_meta("parser_version") == str(feeds.PARSER_VERSION):
            return
        self.db.execute("UPDATE feeds SET etag = NULL, last_modified = NULL")
        self.db.set_meta("parser_version", str(feeds.PARSER_VERSION))

    # ================================================================ feeds
    def preview_feed(self, url: str) -> dict[str, Any]:
        """Resolve a pasted URL and show what subscribing would give (Add feed dialog)."""
        try:
            cand = feeds.resolve(url, self.ytdlp)
        except (feeds.FeedError, YtDlpError) as e:
            raise ServiceError(str(e)) from None
        existing = self.db.feed_by_url(cand.url)
        for v in cand.variants.values():
            existing = existing or self.db.feed_by_url(v)
        res = self.fetch(cand.url)
        if res.status != 200:
            raise ServiceError(f"The feed returned HTTP {res.status}")
        parsed = feeds.parse(res.content, cand.url)
        title = cand.title or parsed.title
        if cand.kind == "youtube_channel" or cand.variants:
            # Playlist feeds are titled after the playlist ("Uploads from X"); prefer the channel name.
            title = cand.title or (parsed.entries[0].author if parsed.entries and parsed.entries[0].author else parsed.title)
        return {
            "url": cand.url,
            "kind": cand.kind,
            "source_id": cand.source_id,
            "title": title,
            "site_url": parsed.site_url,
            "variants": cand.variants,
            "existing_feed_id": existing["id"] if existing else None,
            "entries": [
                {"title": e.title, "url": e.url, "published": e.published, "media_kind": e.media_kind,
                 "thumbnail": e.thumbnail}
                for e in parsed.entries[:5]
            ],
        }

    def add_feed(self, url: str, options: dict[str, Any] | None = None) -> int:
        """Subscribe. options: policy, variant, alt_name, folder, tags, profile_id,
        refresh_interval, download_latest, filters, resolved (a preview_feed result)."""
        o = dict(options or {})
        preview = o.get("resolved") or self.preview_feed(url)
        if preview.get("existing_feed_id"):
            raise ServiceError(f"Already subscribed (feed {preview['existing_feed_id']})")
        feed_url = preview["variants"].get(o.get("variant"), preview["url"])
        kind, source = preview["kind"], preview["source_id"]
        yt = feeds.parse_youtube_feed_url(feed_url)
        if yt:
            kind, source = yt
        policy_name = o.get("policy", "manual" if kind.startswith("youtube") else "read_only")
        if policy_name not in db.POLICIES:
            raise ServiceError(f"unknown policy {policy_name!r}")
        filters = o.get("filters") or {}
        problems = policy.validate_filters(filters)
        if problems:
            raise ServiceError("; ".join(problems))
        folder_id = self.db.folder_id(o["folder"]) if o.get("folder") else o.get("folder_id")
        with self.db.tx() as c:
            if c.execute("SELECT 1 FROM feeds WHERE url = ?", (feed_url,)).fetchone():
                raise ServiceError("Already subscribed to that feed")
            feed_id = c.execute(
                "INSERT INTO feeds (url, kind, source_id, title, alt_name, site_url, folder_id, policy, "
                "refresh_interval, filters_json, output_profile_id, download_latest, created_at, next_fetch_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (feed_url, kind, source, preview.get("title") or feed_url, o.get("alt_name") or None,
                 preview.get("site_url"), folder_id, policy_name, o.get("refresh_interval"),
                 json.dumps(filters), o.get("profile_id"), int(o.get("download_latest") or 0), time.time(),
                 time.time()),
            ).lastrowid
            for tag in o.get("tags") or []:
                c.execute("INSERT OR IGNORE INTO tags (feed_id, tag) VALUES (?, ?)", (feed_id, tag.strip()))
        self.emit("feeds_changed", [feed_id])
        try:
            self.refresh_feed(feed_id)
        except Exception:  # noqa: BLE001 - the subscription stands even if the first fetch fails
            log.exception("initial refresh of feed %s failed", feed_id)
        return feed_id

    def add_feed_direct(self, url: str, title: str = "", **options: Any) -> int:
        """Subscribe without network resolution (imports). Duplicates return the existing id."""
        existing = self.db.feed_by_url(url)
        if existing:
            return existing["id"]
        yt = feeds.parse_youtube_feed_url(url)
        kind, source = yt if yt else ("generic", None)
        preview = {"url": url, "kind": kind, "source_id": source, "title": title or url, "variants": {}}
        options = dict(options, resolved=preview)
        feed_id = self._insert_without_refresh(url, preview, options)
        return feed_id

    def _insert_without_refresh(self, url: str, preview: dict[str, Any], o: dict[str, Any]) -> int:
        folder_id = self.db.folder_id(o["folder"]) if o.get("folder") else None
        policy_name = o.get("policy") or ("manual" if preview["kind"].startswith("youtube") else "read_only")
        with self.db.tx() as c:
            feed_id = c.execute(
                "INSERT INTO feeds (url, kind, source_id, title, alt_name, folder_id, policy, created_at, next_fetch_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, preview["kind"], preview["source_id"], preview["title"], o.get("alt_name") or None,
                 folder_id, policy_name, time.time(), time.time() + random.uniform(0, 120)),
            ).lastrowid
            for tag in o.get("tags") or []:
                c.execute("INSERT OR IGNORE INTO tags (feed_id, tag) VALUES (?, ?)", (feed_id, tag.strip()))
        self.emit("feeds_changed", [feed_id])
        return feed_id

    def update_feed(self, feed_id: int, options: dict[str, Any]) -> None:
        feed = self.db.feed(feed_id)
        if not feed:
            raise ServiceError("no such feed")
        cols: dict[str, Any] = {}
        for key in ("alt_name", "policy", "refresh_interval", "enabled", "output_profile_id", "folder_id", "title", "url"):
            if key in options:
                cols[key] = options[key]
        if "policy" in cols and cols["policy"] not in db.POLICIES:
            raise ServiceError("unknown policy")
        if "folder" in options:
            cols["folder_id"] = self.db.folder_id(options["folder"]) if options["folder"] else None
        if "filters" in options:
            problems = policy.validate_filters(options["filters"])
            if problems:
                raise ServiceError("; ".join(problems))
            cols["filters_json"] = json.dumps(options["filters"])
        if "retention" in options:
            cols["retention_json"] = json.dumps(options["retention"])
        if "url" in cols:
            yt = feeds.parse_youtube_feed_url(cols["url"])
            cols["kind"], cols["source_id"] = yt if yt else ("generic", None)
            cols["etag"] = cols["last_modified"] = None
        show_changed = "filters" in options and options["filters"].get("show") != feed["filters"].get("show")
        with self.db.tx() as c:
            if cols:
                sets = ", ".join(f"{k} = ?" for k in cols)
                c.execute(f"UPDATE feeds SET {sets} WHERE id = ?", (*cols.values(), feed_id))
            if "tags" in options:
                c.execute("DELETE FROM tags WHERE feed_id = ?", (feed_id,))
                for tag in options["tags"]:
                    if tag.strip():
                        c.execute("INSERT OR IGNORE INTO tags (feed_id, tag) VALUES (?, ?)", (feed_id, tag.strip()))
            if "refresh_interval" in cols:
                c.execute("UPDATE feeds SET next_fetch_at = ? WHERE id = ?",
                          (time.time() + self.interval_for({**feed, **cols}), feed_id))
        self.emit("feeds_changed", [feed_id])
        if show_changed:
            updated = self.db.feed(feed_id)
            types = self.classify(updated) if updated and "show" in updated["filters"] else {}
            if types:
                self.apply_types(feed_id, types)
            else:
                with self.db.tx() as c:
                    changed = db.recompute_hidden(c, feed_id=feed_id)
                if changed:
                    self.emit("items_changed", changed)

    def remove_feed(self, feed_id: int) -> None:
        """Unsubscribe. Items only this feed carried are removed unless they were downloaded
        (those stay so the dedup history and local files remain tracked)."""
        with self.db.tx() as c:
            shared = [r["item_id"] for r in c.execute("SELECT item_id FROM item_sources WHERE feed_id = ?", (feed_id,))]
            orphans = [r["item_id"] for r in c.execute(
                "SELECT s.item_id FROM item_sources s JOIN items i ON i.id = s.item_id WHERE s.feed_id = ? "
                "AND i.state NOT IN ('downloaded', 'downloading', 'deleted_local') "
                "AND NOT EXISTS (SELECT 1 FROM item_sources s2 WHERE s2.item_id = s.item_id AND s2.feed_id != ?)",
                (feed_id, feed_id)).fetchall()]
            c.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))
            c.executemany("DELETE FROM items WHERE id = ?", [(i,) for i in orphans])
            # Videos other channels also carry may be visible again (or newly hidden).
            db.recompute_hidden(c, item_ids=[i for i in shared if i not in set(orphans)])
        self.emit("feeds_changed", [feed_id])
        self.emit("items_changed", orphans)

    def interval_for(self, feed: dict[str, Any]) -> int:
        interval = feed.get("refresh_interval") or self.config.default_interval
        if str(feed.get("kind", "")).startswith("youtube"):
            interval = max(interval, self.config.youtube_min_interval)
        return int(interval)

    def _next_fetch(self, feed: dict[str, Any], failures: int, retry_after: float | None) -> float:
        interval = self.interval_for(feed)
        if failures:
            interval = min(interval * (2 ** failures), MAX_BACKOFF)
        if retry_after:
            interval = max(interval, retry_after)
        jitter = interval * float(self.config.get("refresh", "jitter_percent") or 0) / 100
        return time.time() + interval + random.uniform(-jitter, jitter)

    # ============================================================== refresh
    def refresh_feed(self, feed_id: int) -> dict[str, Any]:
        feed = self.db.feed(feed_id)
        if not feed:
            raise ServiceError("no such feed")
        started = time.time()
        stats = {"feed_id": feed_id, "new": 0, "review": 0, "queued": 0, "error": None}
        try:
            res = self.fetch(feed["url"], feed["etag"], feed["last_modified"])
        except feeds.FeedError as e:
            res = None
            stats["error"] = str(e)
        if res is not None and res.status not in (200, 304):
            stats["error"] = f"HTTP {res.status}"
        if stats["error"]:
            failures = feed["consecutive_failures"] + 1
            self.db.execute(
                "UPDATE feeds SET last_fetch_at = ?, consecutive_failures = ?, last_error = ?, next_fetch_at = ? WHERE id = ?",
                (started, failures, stats["error"], self._next_fetch(feed, failures, res.retry_after if res else None), feed_id))
            self.emit("feeds_changed", [feed_id])
            return stats
        assert res is not None
        new_ids: list[int] = []
        if res.status == 200:
            parsed = feeds.parse(res.content, feed["url"])
            self._substack_videos(feed_id, parsed)
            if not parsed.is_feed:
                failures = feed["consecutive_failures"] + 1
                self.db.execute(
                    "UPDATE feeds SET last_fetch_at = ?, consecutive_failures = ?, last_error = ?, next_fetch_at = ? WHERE id = ?",
                    (started, failures, "not a valid feed", self._next_fetch(feed, failures, None), feed_id))
                stats["error"] = "not a valid feed"
                self.emit("feeds_changed", [feed_id])
                return stats
            types = self.classify(feed) if self._wants_types(feed, parsed) else {}
            new_ids, counts = self.ingest(feed, parsed, types)
            stats.update(counts)
            if types:
                self.apply_types(feed_id, types)
            title = feed["title"]
            if (not title or title == feed["url"]) and parsed.title:
                title = parsed.title
            self.db.execute(
                "UPDATE feeds SET title = ?, site_url = coalesce(site_url, ?), icon_url = coalesce(icon_url, ?) WHERE id = ?",
                (title, parsed.site_url, parsed.icon_url, feed_id))
        self.db.execute(
            "UPDATE feeds SET last_fetch_at = ?, last_success_at = ?, consecutive_failures = 0, last_error = NULL, "
            "failing_notified = 0, etag = ?, last_modified = ?, next_fetch_at = ? WHERE id = ?",
            (started, started, res.etag, res.last_modified, self._next_fetch(feed, 0, None), feed_id))
        self.emit("feeds_changed", [feed_id])
        if new_ids:
            self.emit("items_changed", new_ids)
        return stats

    def ingest(self, feed: dict[str, Any], parsed: feeds.ParsedFeed,
               types: dict[str, str] | None = None) -> tuple[list[int], dict[str, int]]:
        """Upsert entries into items by canonical key (spec 6.3). types: YouTube id -> video/short/live."""
        types = types or {}
        initial = not feed["initial_synced"]
        filters = feed["filters"]
        latest_n = int(feed.get("download_latest") or 0) if initial else 0
        entries = sorted(parsed.entries, key=lambda e: e.published or 0, reverse=True)
        changed: list[int] = []
        counts = {"new": 0, "review": 0, "queued": 0}
        now = time.time()
        with self.db.tx() as c:
            for idx, entry in enumerate(entries):
                if policy.too_old(entry.published, filters, now):
                    continue
                canon = canonicalize(entry.url, entry.yt_video_id)
                kind = canon.media_kind if canon.media_kind else entry.media_kind
                ctype = types.get(entry.yt_video_id or "") or ("short" if kind == "short" else None)
                hidden_here = policy.type_hidden(filters, ctype)
                src = c.execute("SELECT item_id FROM item_sources WHERE feed_id = ? AND entry_guid = ?",
                                (feed["id"], entry.guid)).fetchone()
                if src:
                    self._refresh_item_metadata(c, src["item_id"], entry, kind)
                    continue
                row = c.execute("SELECT i.* FROM item_keys k JOIN items i ON i.id = k.item_id WHERE k.key = ?",
                                (canon.key,)).fetchone()
                if row:
                    # Same content seen through another feed or URL form: just record the source.
                    c.execute("INSERT OR IGNORE INTO item_sources (item_id, feed_id, entry_guid, raw_url, seen_at) "
                              "VALUES (?,?,?,?,?)", (row["id"], feed["id"], entry.guid, entry.url, now))
                    if ctype and not row["content_type"]:
                        c.execute("UPDATE items SET content_type = ? WHERE id = ?", (ctype, row["id"]))
                    if (feed["policy"] == "auto" and not initial and row["state"] in (db.PENDING_REVIEW, db.NEW)
                            and not hidden_here and not policy.check_feed_filters(row, filters)
                            and not (row["media_kind"] == kind == "article")):
                        # Auto wins over manual (spec 6.3 rule 6).
                        c.execute("UPDATE items SET state = 'queued', queued_at = ?, note = NULL WHERE id = ?",
                                  (now, row["id"]))
                        counts["queued"] += 1
                    changed.append(row["id"])
                    continue
                item = {"title": entry.title, "media_kind": kind}
                failure = policy.check_feed_filters(item, filters)
                if initial:
                    state = db.QUEUED if (idx < latest_n and not failure and kind != "article") else db.NEW
                    read = 0 if state == db.QUEUED or feed["policy"] == "read_only" else 1
                else:
                    state = policy.state_for_new_item(feed["policy"], failure, kind)
                    read = 0
                note = f"Held for review: {failure}" if failure and feed["policy"] == "auto" and not initial else None
                if hidden_here:
                    # A type switched off for this channel: recorded (for dedup) but never queued or shown.
                    state, read, note = db.NEW, 1, None
                item_id = c.execute(
                    "INSERT INTO items (canonical_key, canonical_url, title, author, description, thumbnail_url, "
                    "published_at, media_kind, state, read, first_seen_at, queued_at, note, profile_id, content_type, duration_s) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (canon.key, canon.url, entry.title, entry.author, entry.description, entry.thumbnail,
                     entry.published, kind, state, read, now, now if state == db.QUEUED else None, note,
                     feed.get("output_profile_id"), ctype, entry.duration),
                ).lastrowid
                c.execute("INSERT INTO item_keys (key, item_id) VALUES (?, ?)", (canon.key, item_id))
                c.execute("INSERT INTO item_sources (item_id, feed_id, entry_guid, raw_url, seen_at) VALUES (?,?,?,?,?)",
                          (item_id, feed["id"], entry.guid, entry.url, now))
                changed.append(item_id)
                if hidden_here:
                    continue
                if not initial:
                    counts["new"] += 1
                if state == db.PENDING_REVIEW:
                    counts["review"] += 1
                elif state == db.QUEUED:
                    counts["queued"] += 1
            if initial:
                c.execute("UPDATE feeds SET initial_synced = 1 WHERE id = ?", (feed["id"],))
            db.recompute_hidden(c, item_ids=changed)
        return changed, counts

    # ======================================================== upload types
    def classify(self, feed: dict[str, Any]) -> dict[str, str]:
        """YouTube id -> video / short / live, from the channel's three per-type upload feeds.
        A 404 means the channel has none of that type. Errors just leave items unclassified."""
        channel = feeds.youtube_channel_id(feed)
        if not channel:
            return {}
        out: dict[str, str] = {}
        for ctype in policy.CONTENT_TYPES:
            try:
                res = self.fetch(feeds.youtube_type_feed(channel, ctype))
            except feeds.FeedError:
                continue
            if res.status != 200:
                continue
            for e in feeds.parse(res.content, feed["url"]).entries:
                if e.yt_video_id:
                    out[e.yt_video_id] = ctype
        return out

    def _substack_videos(self, feed_id: int, parsed: feeds.ParsedFeed) -> None:
        """A Substack podcast feed links only the audio; posts that also have a video become
        video items pointing at the post (see substack.py). Only asked for entries not seen yet."""
        for e in parsed.entries:
            if not (e.page_url and substack.is_podcast_audio(e.url)):
                continue
            if self.db.one("SELECT 1 FROM item_sources WHERE feed_id = ? AND entry_guid = ?", (feed_id, e.guid)):
                continue
            video = substack.find_video(e.page_url)
            if video:
                e.url, e.media_kind = e.page_url, "video"
                e.duration = video.duration or e.duration

    TYPES_RECHECK_SECONDS = 24 * 3600

    def _wants_types(self, feed: dict[str, Any], parsed: feeds.ParsedFeed) -> bool:
        """Label uploads as video / short / live (three extra small requests). Always when a type is
        switched off; otherwise when the feed has new uploads, and for items still unlabelled
        (older than the per-type feeds reach) at most once a day."""
        if not feeds.youtube_channel_id(feed):
            return False
        if "show" in feed["filters"]:
            return True
        keys = [f"youtube:{e.yt_video_id}" for e in parsed.entries if e.yt_video_id]
        if not keys:
            return False
        rows = self.db.query(f"SELECT k.key, i.content_type FROM item_keys k JOIN items i ON i.id = k.item_id "
                             f"WHERE k.key IN ({','.join('?' * len(keys))})", tuple(keys))
        known = {r["key"]: r["content_type"] for r in rows}
        if any(k not in known for k in keys):
            return True
        if all(known[k] for k in keys):
            return False
        meta_key = f"types_checked:{feed['id']}"
        last = float(self.db.get_meta(meta_key) or 0)
        if time.time() - last < self.TYPES_RECHECK_SECONDS:
            return False
        self.db.set_meta(meta_key, str(time.time()))
        return True

    def apply_types(self, feed_id: int, types: dict[str, str]) -> list[int]:
        """Label this feed's items with their upload type, then refresh what's hidden."""
        with self.db.tx() as c:
            c.executemany(
                "UPDATE items SET content_type = ? WHERE canonical_key = ? AND coalesce(content_type, '') != ? "
                "AND id IN (SELECT item_id FROM item_sources WHERE feed_id = ?)",
                [(t, f"youtube:{vid}", t, feed_id) for vid, t in types.items()])
            changed = db.recompute_hidden(c, feed_id=feed_id)
        if changed:
            self.emit("items_changed", changed)
        return changed

    @staticmethod
    def _refresh_item_metadata(c: Any, item_id: int, entry: feeds.Entry, kind: str) -> None:
        """Titles and thumbnails change; an upcoming premiere becomes a video once it has views."""
        row = c.execute("SELECT title, media_kind, thumbnail_url, description, duration_s, probed FROM items WHERE id = ?",
                        (item_id,)).fetchone()
        if not row:
            return
        # Stored before entities were decoded (e.g. "&#8220;"): take the feed's decoded text.
        stale_desc = bool(entry.description and row["description"] and re.search(r"&#?\w+;", row["description"])
                          and not re.search(r"&#?\w+;", entry.description))
        new_kind = row["media_kind"]
        if row["media_kind"] == "upcoming" and kind == "video" and not row["probed"]:
            new_kind = "video"
        if (row["title"] != entry.title or new_kind != row["media_kind"] or (entry.thumbnail and not row["thumbnail_url"])
                or (entry.description and not row["description"]) or (entry.duration and not row["duration_s"])
                or stale_desc):
            c.execute("UPDATE items SET title = ?, media_kind = ?, thumbnail_url = coalesce(thumbnail_url, ?), "
                      "description = CASE WHEN ? THEN ? ELSE coalesce(nullif(description, ''), ?) END, "
                      "duration_s = coalesce(duration_s, ?) WHERE id = ?",
                      (entry.title or row["title"], new_kind, entry.thumbnail, int(stale_desc), entry.description,
                       entry.description, entry.duration, item_id))

    def due_feeds(self, now: float | None = None) -> list[int]:
        return [r["id"] for r in self.db.query(
            "SELECT id FROM feeds WHERE enabled = 1 AND (next_fetch_at IS NULL OR next_fetch_at <= ?) ORDER BY next_fetch_at",
            (now or time.time(),))]

    # ================================================ scheduled streams
    def check_upcoming(self, limit: int = 5) -> list[int]:
        """The feed gives only when a stream or premiere was announced (and calls any video with no
        views yet upcoming), so ask yt-dlp when it starts, and later whether it's live or over.
        Items being downloaded are left to the download queue, which asks for itself."""
        now = time.time()
        rows = self.db.query(
            "SELECT id, canonical_url FROM items WHERE media_kind IN ('upcoming', 'live') AND hidden = 0 "
            "AND state NOT IN ('queued', 'downloading', 'waiting') AND canonical_key LIKE 'youtube:%' "
            "AND coalesce(starts_at, published_at, first_seen_at) > ? AND (starts_checked_at IS NULL OR starts_checked_at <= "
            "CASE WHEN starts_at <= ? OR media_kind = 'live' THEN ? ELSE ? END) "
            "ORDER BY starts_checked_at IS NOT NULL, coalesce(starts_at, published_at) DESC LIMIT ?",
            (now - UPCOMING_GIVE_UP, now, now - STARTED_RECHECK, now - UPCOMING_RECHECK, limit))
        changed: list[int] = []
        for row in rows:
            cols: dict[str, Any] = {"starts_checked_at": time.time()}
            blocked = False
            try:
                info = self.ytdlp.probe(row["canonical_url"])
            except YtDlpError as e:
                log.info("no start time for item %s: %s", row["id"], e)
                blocked = e.category == BLOCKED
                delay = scheduled_start_delay(str(e))
                if delay is not None:
                    cols["starts_at"] = time.time() + delay
            else:
                live = info.get("live_status")
                cols["live_status"] = live
                cols["media_kind"] = {"is_upcoming": "upcoming", "is_live": "live"}.get(live, "video")
                if live in ("is_upcoming", "is_live", "was_live", "post_live") or info.get("release_timestamp"):
                    cols["starts_at"] = info.get("release_timestamp")
                if info.get("duration"):
                    cols["duration_s"] = info["duration"]
            sets = ", ".join(f"{k} = ?" for k in cols)
            self.db.execute(f"UPDATE items SET {sets} WHERE id = ? AND state NOT IN ('queued', 'downloading', 'waiting')",
                            (*cols.values(), row["id"]))
            changed.append(row["id"])
            if blocked:
                break
        if changed:
            self.emit("items_changed", changed)
        return changed

    # ============================================================ backfill
    def backfill(self, feed_id: int, limit: int = 100) -> dict[str, int]:
        """Page through the uploads playlist with yt-dlp for videos the 15-entry feed missed (spec 6.5)."""
        feed = self.db.feed(feed_id)
        if not feed:
            raise ServiceError("no such feed")
        url = feeds.youtube_uploads_playlist_url(feed)
        if not url:
            raise ServiceError("Backfill only works for YouTube feeds")
        try:
            entries = self.ytdlp.flat_playlist(url, limit)
        except YtDlpError as e:
            raise ServiceError(str(e)) from None
        # What the first sync stored was there when you subscribed: everything older is backlog, not missed.
        # Later videos can be newer than the gap (a refresh stores the latest 15 first), so those are skipped.
        backlog = {r["key"] for r in self.db.query(
            "SELECT k.key FROM item_keys k JOIN item_sources s ON s.item_id = k.item_id WHERE s.feed_id = ? "
            "AND s.seen_at = (SELECT min(seen_at) FROM item_sources WHERE feed_id = ?)", (feed_id, feed_id))}
        missing: list[feeds.Entry] = []
        for e in entries:
            vid = e["id"]
            if f"youtube:{vid}" in backlog:
                break
            if self.db.item_by_key(f"youtube:{vid}"):
                continue
            missing.append(feeds.Entry(
                guid=f"yt:video:{vid}", url=f"https://www.youtube.com/watch?v={vid}", title=e.get("title") or "",
                author=feed.get("title"), description=e.get("description"),
                thumbnail=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                published=float(e["timestamp"]) if e.get("timestamp") else None,
                yt_video_id=vid, media_kind="short" if "/shorts/" in (e.get("url") or "") else "video"))
        if not missing:
            return {"new": 0, "review": 0, "queued": 0}
        feed["initial_synced"] = 1
        ids, counts = self.ingest(feed, feeds.ParsedFeed(entries=missing, is_feed=True))
        self.emit("items_changed", ids)
        return counts

    # =========================================================== item actions
    def set_items(self, item_ids: list[int], action: str, args: dict[str, Any] | None = None) -> list[int]:
        """download, record, retry, dismiss, read, unread, watched, unwatched, delete_local, restore.
        record = download, and if it's a stream that's live now, record it from the start instead of
        waiting for the recording."""
        args = args or {}
        changed: list[int] = []
        not_trashed: list[str] = []
        now = time.time()
        for item_id in item_ids:
            item = self.db.item(item_id)
            if not item:
                continue
            if action in ("download", "retry", "record"):
                if item["state"] == db.DOWNLOADING:
                    continue
                if item["state"] == db.DOWNLOADED and item["local_path"] and Path(item["local_path"]).exists() \
                        and not args.get("force"):
                    continue
                if item["state"] in (db.DOWNLOADED, db.DELETED_LOCAL):
                    self.forget_archive(item_id)
                priority = item["priority"] if args.get("keep_priority") else int(args.get("priority", 10))
                self.db.execute(
                    "UPDATE items SET state = 'queued', priority = ?, queued_at = ?, attempts = 0, next_attempt_at = NULL, "
                    "error = NULL, note = NULL, profile_id = coalesce(?, profile_id), read = 1, live_record = ? "
                    "WHERE id = ?",
                    (priority, now, args.get("profile_id"), int(action == "record"), item_id))
                if priority >= 10 and not args.get("keep_priority") and item["state"] != db.QUEUED:
                    self.place_manual(item_id)
            elif action == "dismiss":
                if item["state"] in (db.DOWNLOADING, db.DOWNLOADED):
                    continue
                self.db.execute("UPDATE items SET state = 'dismissed', read = 1, next_attempt_at = NULL "
                                "WHERE id = ?", (item_id,))
                if item["state"] in (db.FAILED, db.NEEDS_AUTH, db.QUEUED, db.WAITING):
                    # A transient failure keeps its partial download for the next retry; there won't be one.
                    shutil.rmtree(paths.temp_download_dir() / f"item-{item_id}", ignore_errors=True)
            elif action == "restore":
                if item["state"] == db.DISMISSED:
                    self.db.execute("UPDATE items SET state = 'pending_review' WHERE id = ?", (item_id,))
            elif action in ("read", "unread"):
                self.db.execute("UPDATE items SET read = ? WHERE id = ?", (int(action == "read"), item_id))
            elif action in ("watched", "unwatched"):
                self.db.execute("UPDATE items SET watched = ?, watched_at = ?, read = CASE WHEN ? THEN 1 ELSE read END WHERE id = ?",
                                (int(action == "watched"), now if action == "watched" else None,
                                 int(action == "watched"), item_id))
            elif action == "delete_local":
                if item["local_path"] and not trash(item["local_path"]):
                    # Leave it marked as downloaded: the file is still there.
                    not_trashed.append(Path(item["local_path"]).name)
                    continue
                if item["state"] == db.DOWNLOADED:
                    self.db.execute("UPDATE items SET state = 'deleted_local' WHERE id = ?", (item_id,))
            else:
                raise ServiceError(f"unknown action {action!r}")
            changed.append(item_id)
        self.emit("items_changed", changed)
        if not_trashed:
            raise ServiceError(f"Couldn't move {', '.join(not_trashed)} to the trash")
        return changed

    # ============================================================ queue order
    def queue_order(self) -> list[int]:
        """Queued item ids in the order they will download."""
        return [r["id"] for r in self.db.query(
            "SELECT id FROM items WHERE state = 'queued' ORDER BY queue_pos, id")]

    def _renumber(self, order: list[int]) -> None:
        with self.db.tx() as c:
            c.executemany("UPDATE items SET queue_pos = ? WHERE id = ?", [(i + 1, x) for i, x in enumerate(order)])

    def place_manual(self, item_id: int) -> None:
        """Downloads you start go after other downloads you started, ahead of automatic ones."""
        order = [i for i in self.queue_order() if i != item_id]
        manual = {r["id"] for r in self.db.query("SELECT id FROM items WHERE state = 'queued' AND priority >= 10")}
        idx = 0
        for n, other in enumerate(order):
            if other in manual:
                idx = n + 1
        order.insert(idx, item_id)
        self._renumber(order)

    def move_in_queue(self, item_id: int, before_id: int | None) -> None:
        """Put item_id just before before_id (None or 0 = at the end)."""
        order = self.queue_order()
        if item_id not in order:
            raise ServiceError("that item isn't in the download queue")
        order.remove(item_id)
        if before_id and before_id in order:
            order.insert(order.index(before_id), item_id)
        else:
            order.append(item_id)
        self._renumber(order)
        self.emit("items_changed", [item_id])

    def queue_step(self, item_id: int, action: str) -> None:
        """top / bottom / up / down."""
        order = self.queue_order()
        if item_id not in order:
            raise ServiceError("that item isn't in the download queue")
        i = order.index(item_id)
        if action == "top":
            before: int | None = order[0] if order[0] != item_id else None
            if before is None:
                return
        elif action == "bottom":
            before = None
        elif action == "up":
            if i == 0:
                return
            before = order[i - 1]
        elif action == "down":
            if i >= len(order) - 1:
                return
            before = order[i + 2] if i + 2 < len(order) else None
        else:
            raise ServiceError(f"unknown queue action {action!r}")
        self.move_in_queue(item_id, before)

    def retry_all_failed(self) -> int:
        ids = [r["id"] for r in self.db.query("SELECT id FROM items WHERE state IN ('failed', 'needs_auth') ORDER BY id")]
        self.set_items(ids, "retry", {"keep_priority": True})
        return len(ids)

    def dismiss_all_failed(self) -> int:
        ids = [r["id"] for r in self.db.query("SELECT id FROM items WHERE state IN ('failed', 'needs_auth') ORDER BY id")]
        self.set_items(ids, "dismiss")
        return len(ids)

    def requeue_needs_auth(self) -> int:
        """Cookies were just configured: give sign-in-walled videos another go."""
        ids = [r["id"] for r in self.db.query("SELECT id FROM items WHERE state = 'needs_auth'")]
        if ids:
            self.db.execute(
                f"UPDATE items SET state = 'queued', attempts = 0, next_attempt_at = NULL, error = NULL, note = NULL "
                f"WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
            self.emit("items_changed", ids)
        return len(ids)

    def mark_all_read(self, view: str, **scope: Any) -> int:
        ids = [r["id"] for r in db.list_items(self.db, view, limit=100000, **scope) if not r["read"]]
        self.set_items(ids, "read")
        return len(ids)

    def forget_archive(self, item_id: int) -> None:
        """Drop an item's lines from the download archive so it can be fetched again."""
        archive = paths.archive_file()
        if not archive.exists():
            return
        keys = {r["key"] for r in self.db.query("SELECT key FROM item_keys WHERE item_id = ?", (item_id,))}
        lines = archive.read_text().splitlines()
        keep = [ln for ln in lines if keys.isdisjoint(key_from_archive_line(ln))]
        if len(keep) != len(lines):
            archive.write_text("\n".join(keep) + ("\n" if keep else ""))

    def add_alias(self, item_id: int, extractor_key: str, video_id: str) -> int:
        """Record yt-dlp's extractor id for an item. If another item already owns that key,
        merge this one into it and return the surviving id."""
        key = alias_key(extractor_key, video_id)
        with self.db.tx() as c:
            row = c.execute("SELECT item_id FROM item_keys WHERE key = ?", (key,)).fetchone()
            if row is None:
                c.execute("INSERT INTO item_keys (key, item_id) VALUES (?, ?)", (key, item_id))
                return item_id
            if row["item_id"] == item_id:
                return item_id
            survivor = row["item_id"]
            c.execute("UPDATE OR IGNORE item_sources SET item_id = ? WHERE item_id = ?", (survivor, item_id))
            c.execute("UPDATE OR IGNORE item_keys SET item_id = ? WHERE item_id = ?", (survivor, item_id))
            c.execute("DELETE FROM items WHERE id = ?", (item_id,))
        self.emit("items_changed", [item_id, survivor])
        return survivor

    # ========================================================= profiles
    def save_profile(self, profile: dict[str, Any]) -> int:
        extra = profile.get("extra_args_json", "[]")
        try:
            extra_list = json.loads(extra) if isinstance(extra, str) else list(extra)
        except json.JSONDecodeError:
            raise ServiceError("extra args must be a JSON list of strings") from None
        problems = validate_extra_args(extra_list)
        if problems:
            raise ServiceError("; ".join(problems))
        if profile.get("output_template"):
            try:
                check_output_template(profile["output_template"])
            except ValueError as e:
                raise ServiceError(str(e)) from None
        fields = {k: v for k, v in profile.items() if k not in ("id",)}
        fields["extra_args_json"] = json.dumps(extra_list)
        if profile.get("id"):
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.db.execute(f"UPDATE output_profiles SET {sets} WHERE id = ?", (*fields.values(), profile["id"]))
            pid = int(profile["id"])
        else:
            cols = ", ".join(fields)
            marks = ", ".join("?" for _ in fields)
            pid = self.db.execute(f"INSERT INTO output_profiles ({cols}) VALUES ({marks})", tuple(fields.values())).lastrowid
        self.emit("profiles_changed", [pid])
        return pid

    def delete_profile(self, profile_id: int) -> None:
        self.db.execute("DELETE FROM output_profiles WHERE id = ?", (profile_id,))
        self.emit("profiles_changed", [profile_id])

    # ======================================================= maintenance
    def check_local_files(self) -> list[int]:
        """Files deleted outside the app move to deleted_local (spec 6.8)."""
        gone = [r["id"] for r in self.db.query("SELECT id, local_path FROM items WHERE state = 'downloaded' AND local_path IS NOT NULL")
                if not Path(r["local_path"]).exists()]
        if gone:
            self.db.execute(f"UPDATE items SET state = 'deleted_local' WHERE id IN ({','.join('?' * len(gone))})", tuple(gone))
            self.emit("items_changed", gone)
        return gone

    def apply_retention(self) -> list[int]:
        """Per-feed retention: keep_last N downloads, and/or delete watched items after N days. Uses the trash."""
        trashed: list[int] = []
        now = time.time()
        for feed in self.db.feeds():
            r = feed["retention"]
            keep_last = int(r.get("keep_last") or 0)
            watched_days = float(r.get("delete_watched_after_days") or 0)
            if not keep_last and not watched_days:
                continue
            rows = self.db.query(
                "SELECT DISTINCT i.* FROM items i JOIN item_sources s ON s.item_id = i.id WHERE s.feed_id = ? "
                "AND i.state = 'downloaded' ORDER BY i.downloaded_at DESC", (feed["id"],))
            for idx, item in enumerate(rows):
                expired = keep_last and idx >= keep_last
                # A file downloaded again after it was watched counts from the new download.
                if watched_days and item["watched"] and item["downloaded_at"] \
                        and now - max(item["watched_at"] or now, item["downloaded_at"]) > watched_days * 86400:
                    expired = True
                if expired:
                    trashed.append(item["id"])
        if trashed:
            self.set_items(trashed, "delete_local")
        return trashed

    _version_cache: tuple[float, str, str | None] = (0.0, "", None)

    def ytdlp_stamp(self) -> str:
        """Binary path + mtime: changes the moment yt-dlp is updated, and costs only a stat()."""
        path = shutil.which(self.ytdlp.binary) or self.ytdlp.binary
        try:
            return f"{path}:{Path(path).resolve().stat().st_mtime}"
        except OSError:
            return path

    def ytdlp_version(self) -> str | None:
        """`yt-dlp --version` costs a second of CPU, so it's cached until the binary changes (or an hour)."""
        at, stamp, version = self._version_cache
        now_stamp = self.ytdlp_stamp()
        if stamp != now_stamp or time.time() - at > 3600:
            version = self.ytdlp.version()
            self._version_cache = (time.time(), now_stamp, version)
        return version

    def ytdlp_latest(self, max_age: float = 6 * 3600) -> dict[str, Any] | None:
        """Newest stable/nightly yt-dlp from GitHub, cached in the db. Does network I/O when stale."""
        try:
            cached = json.loads(self.db.get_meta("ytdlp_latest") or "{}")
        except ValueError:
            cached = {}
        if cached and time.time() - float(cached.get("checked_at") or 0) < max_age:
            return cached
        found = ytdlp_update.fetch_latest()
        if not any(found.values()):
            return cached or None  # offline or rate-limited: keep what we knew
        found["checked_at"] = time.time()
        self.db.set_meta("ytdlp_latest", json.dumps(found))
        return found

    def ytdlp_update_status(self, latest: dict[str, Any] | None = None) -> dict[str, Any]:
        """Installed vs latest yt-dlp, plus how to update. Uses only the cached release info."""
        if latest is None:
            try:
                latest = json.loads(self.db.get_meta("ytdlp_latest") or "null")
            except ValueError:
                latest = None
        out = ytdlp_update.compare(self.ytdlp_version(), latest)
        out["install"] = ytdlp_update.install_info(self.ytdlp.binary)
        out["checked_at"] = (latest or {}).get("checked_at")
        out["stable"] = (latest or {}).get("stable")
        out["nightly"] = (latest or {}).get("nightly")
        return out

    def update_ytdlp(self, channel: str) -> str:
        """Run yt-dlp's own updater; only offered for a standalone build the user can write to."""
        if channel not in ("stable", "nightly"):
            raise ServiceError(f"unknown yt-dlp channel {channel!r}")
        info = ytdlp_update.install_info(self.ytdlp.binary)
        if not info["self_update"]:
            raise ServiceError(f"This yt-dlp can't update itself from here. Run: {info[channel]}")
        try:
            r = subprocess.run([info["path"], "--update-to", channel], capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as e:
            raise ServiceError(f"yt-dlp update failed: {e}") from None
        self._version_cache = (0.0, "", None)
        output = (r.stdout + r.stderr).strip()
        if r.returncode != 0:
            raise ServiceError(f"yt-dlp update failed: {output[-500:]}")
        return output[-500:] or "updated"

    def environment(self) -> dict[str, Any]:
        """Dependency checks shown in Preferences (spec 11)."""
        version = self.ytdlp_version()
        age_days = None
        if version:
            try:
                y, m, d = (int(x) for x in version.split(".")[:3])
                age_days = int((time.time() - time.mktime((y, m, d, 0, 0, 0, 0, 0, -1))) / 86400)
            except ValueError:
                pass
        return {
            "ytdlp_version": version,
            "ytdlp_age_days": age_days,
            "ytdlp_path": shutil.which(self.ytdlp.binary) or self.ytdlp.binary,
            "ffmpeg": shutil.which("ffmpeg"),
            "selftest": self.db.get_meta("selftest"),
            "ytdlp_update": self.ytdlp_update_status(),
        }


def trash(path: str) -> bool:
    """Move a file to the desktop trash, never delete it outright."""
    p = Path(path)
    if not p.exists():
        return True
    try:
        from gi.repository import Gio
        return bool(Gio.File.new_for_path(str(p)).trash(None))
    except Exception:  # noqa: BLE001 - fall back to the gio CLI
        try:
            return subprocess.run(["gio", "trash", "--", str(p)], timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            log.warning("could not move %s to the trash", p)
            return False
