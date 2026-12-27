"""SQLite storage. The daemon is the only writer; the GUI opens it read-only."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import paths

SCHEMA_VERSION = 6

# Item states (spec section 7)
NEW = "new"
PENDING_REVIEW = "pending_review"
DISMISSED = "dismissed"
QUEUED = "queued"
WAITING = "waiting"
DOWNLOADING = "downloading"
DOWNLOADED = "downloaded"
FAILED = "failed"
NEEDS_AUTH = "needs_auth"  # 18+ / members-only / private: needs browser cookies
DELETED_LOCAL = "deleted_local"

ALL_STATES = (NEW, PENDING_REVIEW, DISMISSED, QUEUED, WAITING, DOWNLOADING, DOWNLOADED, FAILED, NEEDS_AUTH,
              DELETED_LOCAL)

POLICIES = ("auto", "manual", "read_only")

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    parent_id   INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    sort_order  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS output_profiles (
    id                INTEGER PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE,
    format            TEXT NOT NULL DEFAULT '',
    output_template   TEXT NOT NULL DEFAULT '',
    audio_only        INTEGER NOT NULL DEFAULT 0,
    audio_format      TEXT NOT NULL DEFAULT 'opus',
    merge_format      TEXT NOT NULL DEFAULT 'mkv',
    embed_metadata    INTEGER NOT NULL DEFAULT 1,
    embed_thumbnail   INTEGER NOT NULL DEFAULT 1,
    embed_chapters    INTEGER NOT NULL DEFAULT 1,
    embed_subs        INTEGER NOT NULL DEFAULT 0,
    sub_langs         TEXT NOT NULL DEFAULT 'en.*',
    write_info_json   INTEGER NOT NULL DEFAULT 0,
    write_thumbnail   INTEGER NOT NULL DEFAULT 0,
    write_description INTEGER NOT NULL DEFAULT 0,
    sponsorblock      TEXT NOT NULL DEFAULT '',
    extra_args_json   TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS feeds (
    id                    INTEGER PRIMARY KEY,
    url                   TEXT NOT NULL UNIQUE,
    kind                  TEXT NOT NULL DEFAULT 'generic',
    source_id             TEXT,
    title                 TEXT NOT NULL DEFAULT '',
    alt_name              TEXT,
    site_url              TEXT,
    icon_url              TEXT,
    folder_id             INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    policy                TEXT NOT NULL DEFAULT 'read_only',
    refresh_interval      INTEGER,
    filters_json          TEXT NOT NULL DEFAULT '{}',
    retention_json        TEXT NOT NULL DEFAULT '{}',
    output_profile_id     INTEGER REFERENCES output_profiles(id) ON DELETE SET NULL,
    enabled               INTEGER NOT NULL DEFAULT 1,
    initial_synced        INTEGER NOT NULL DEFAULT 0,
    download_latest       INTEGER NOT NULL DEFAULT 0,
    created_at            REAL NOT NULL,
    last_fetch_at         REAL,
    last_success_at       REAL,
    next_fetch_at         REAL,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    last_error            TEXT,
    failing_notified      INTEGER NOT NULL DEFAULT 0,
    etag                  TEXT,
    last_modified         TEXT
);

CREATE TABLE IF NOT EXISTS tags (
    feed_id  INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    tag      TEXT NOT NULL,
    PRIMARY KEY (feed_id, tag)
);

CREATE TABLE IF NOT EXISTS items (
    id               INTEGER PRIMARY KEY,
    canonical_key    TEXT NOT NULL UNIQUE,
    canonical_url    TEXT NOT NULL,
    title            TEXT NOT NULL DEFAULT '',
    author           TEXT,
    description      TEXT,
    thumbnail_url    TEXT,
    published_at     REAL,
    duration_s       INTEGER,
    media_kind       TEXT NOT NULL DEFAULT 'video',
    state            TEXT NOT NULL DEFAULT 'new',
    read             INTEGER NOT NULL DEFAULT 0,
    watched          INTEGER NOT NULL DEFAULT 0,
    watched_at       REAL,
    local_path       TEXT,
    download_bytes   INTEGER,
    downloaded_at    REAL,
    error            TEXT,
    note             TEXT,
    first_seen_at    REAL NOT NULL,
    priority         INTEGER NOT NULL DEFAULT 0,
    queue_pos        REAL,
    content_type     TEXT,              -- YouTube upload type: video / short / live (NULL = unknown)
    hidden           INTEGER NOT NULL DEFAULT 0,  -- its type is switched off in every feed it came from
    queued_at        REAL,
    next_attempt_at  REAL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    profile_id       INTEGER REFERENCES output_profiles(id) ON DELETE SET NULL,
    probed           INTEGER NOT NULL DEFAULT 0,
    live_status      TEXT,
    starts_at        REAL,              -- a stream's or premiere's start time, per yt-dlp
    starts_checked_at REAL,             -- when yt-dlp was last asked for it
    live_record      INTEGER NOT NULL DEFAULT 0  -- Record Now: record this stream while it's live
);
CREATE INDEX IF NOT EXISTS items_state ON items(state);
CREATE INDEX IF NOT EXISTS items_published ON items(published_at);

-- Every key an item is known by: its canonical key plus yt-dlp extractor:id aliases.
CREATE TABLE IF NOT EXISTS item_keys (
    key      TEXT PRIMARY KEY,
    item_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS item_sources (
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    feed_id     INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    entry_guid  TEXT NOT NULL,
    raw_url     TEXT,
    seen_at     REAL NOT NULL,
    UNIQUE (feed_id, entry_guid)
);
CREATE INDEX IF NOT EXISTS item_sources_item ON item_sources(item_id);
CREATE INDEX IF NOT EXISTS item_sources_feed ON item_sources(feed_id);

CREATE TABLE IF NOT EXISTS downloads (
    id                     INTEGER PRIMARY KEY,
    item_id                INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    status                 TEXT NOT NULL,
    started_at             REAL NOT NULL,
    finished_at            REAL,
    attempt                INTEGER NOT NULL,
    exit_code              INTEGER,
    log_path               TEXT,
    error                  TEXT,
    profile_snapshot_json  TEXT
);
CREATE INDEX IF NOT EXISTS downloads_item ON downloads(item_id);

CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title, description, content='items', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, description) VALUES (new.id, new.title, coalesce(new.description, ''));
END;
CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, description) VALUES ('delete', old.id, old.title, coalesce(old.description, ''));
END;
CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE OF title, description ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, description) VALUES ('delete', old.id, old.title, coalesce(old.description, ''));
    INSERT INTO items_fts(rowid, title, description) VALUES (new.id, new.title, coalesce(new.description, ''));
END;
"""

# Queue order (schema v2). Items entering the queue go to the end unless placed explicitly;
# leaving the queue (other than to downloading/waiting) clears the position.
QUEUE_SQL = """
CREATE INDEX IF NOT EXISTS items_queue_pos ON items(queue_pos);
CREATE TRIGGER IF NOT EXISTS items_queue_ins AFTER INSERT ON items
WHEN new.state = 'queued' AND new.queue_pos IS NULL BEGIN
    UPDATE items SET queue_pos = (SELECT coalesce(max(queue_pos), 0) + 1 FROM items
                                  WHERE state IN ('queued', 'downloading', 'waiting')) WHERE id = new.id;
END;
CREATE TRIGGER IF NOT EXISTS items_queue_upd AFTER UPDATE OF state ON items
WHEN new.state = 'queued' AND new.queue_pos IS NULL BEGIN
    UPDATE items SET queue_pos = (SELECT coalesce(max(queue_pos), 0) + 1 FROM items
                                  WHERE state IN ('queued', 'downloading', 'waiting')) WHERE id = new.id;
END;
CREATE TRIGGER IF NOT EXISTS items_queue_clear AFTER UPDATE OF state ON items
WHEN new.state NOT IN ('queued', 'downloading', 'waiting') AND new.queue_pos IS NOT NULL BEGIN
    UPDATE items SET queue_pos = NULL WHERE id = new.id;
END;
"""

DEFAULT_PROFILES = [
    {
        "name": "Default video",
        "format": "bv*[height<=?1080][fps<=?30]+ba/b",
        "merge_format": "mkv",
        "embed_subs": 1,
    },
    {
        "name": "Audio only",
        "format": "ba/b",
        "audio_only": 1,
        "audio_format": "opus",
        "embed_chapters": 0,
        # Thumbnails in opus need yt-dlp's optional mutagen module, which many installs lack.
        "embed_thumbnail": 0,
    },
    {
        "name": "Archive",
        "format": "bv*+ba/b",
        "merge_format": "mkv",
        "embed_subs": 1,
        "write_info_json": 1,
        "write_thumbnail": 1,
        "write_description": 1,
    },
]

DEFAULT_OUTPUT_TEMPLATE = "{feed}/%(upload_date>%Y-%m-%d)s - %(title).150B [%(id)s].%(ext)s"


def now() -> float:
    return time.time()


def dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict[str, Any]:
    return {d[0]: row[i] for i, d in enumerate(cursor.description)}


class Database:
    """Thread-safe wrapper: one connection, one lock, used by the daemon's worker threads."""

    def __init__(self, path: Path | None = None, readonly: bool = False):
        self.path = path or paths.db_file()
        self.readonly = readonly
        self._lock = threading.RLock()
        if readonly:
            uri = f"file:{self.path}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=10)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30, isolation_level=None)
        self.conn.row_factory = dict_factory
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 10000")
        if not readonly:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
            self._migrate()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ------------------------------------------------------------------ core
    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()["user_version"]
        if version >= SCHEMA_VERSION:
            return
        # executescript commits any open transaction, so the schema runs as its own script.
        self.conn.executescript("BEGIN;" + SCHEMA + "COMMIT;")
        if version < 2:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
            if "queue_pos" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN queue_pos REAL")
            self.conn.executescript("BEGIN;" + QUEUE_SQL + "COMMIT;")
            # Existing queue keeps its old effective order (priority, then age).
            with self.tx():
                ids = [r["id"] for r in self.conn.execute(
                    "SELECT id FROM items WHERE state IN ('queued', 'downloading', 'waiting') "
                    "ORDER BY priority DESC, queued_at, id")]
                self.conn.executemany("UPDATE items SET queue_pos = ? WHERE id = ?",
                                      [(i + 1, item_id) for i, item_id in enumerate(ids)])
        if version < 3:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
            if "content_type" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN content_type TEXT")
            if "hidden" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
        if version < 4:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
            if "live_record" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN live_record INTEGER NOT NULL DEFAULT 0")
        if version < 5:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
            if "watched_at" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN watched_at REAL")
            # When these were watched wasn't recorded; counting from today never deletes one early.
            self.conn.execute("UPDATE items SET watched_at = ? WHERE watched AND watched_at IS NULL", (now(),))
        if version < 6:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
            for col in ("starts_at", "starts_checked_at"):
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE items ADD COLUMN {col} REAL")
        with self.tx():
            if version < 1:
                for p in DEFAULT_PROFILES:
                    cols = ", ".join(p)
                    marks = ", ".join("?" for _ in p)
                    self.conn.execute(
                        f"INSERT OR IGNORE INTO output_profiles ({cols}) VALUES ({marks})", tuple(p.values())
                    )
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction."""
        with self._lock:
            if self.conn.in_transaction:
                yield self.conn
                return
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: tuple | dict = ()) -> Any:
        row = self.one(sql, params)
        return next(iter(row.values())) if row else None

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.tx() as c:
            return c.execute(sql, params)

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, value))

    # ----------------------------------------------------------------- feeds
    def feed(self, feed_id: int) -> dict[str, Any] | None:
        f = self.one("SELECT * FROM feeds WHERE id = ?", (feed_id,))
        if f:
            f["tags"] = [r["tag"] for r in self.query("SELECT tag FROM tags WHERE feed_id = ? ORDER BY tag", (feed_id,))]
            f["filters"] = json.loads(f["filters_json"] or "{}")
            f["retention"] = json.loads(f["retention_json"] or "{}")
        return f

    def feeds(self) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM feeds ORDER BY lower(coalesce(alt_name, title, url))")
        tags: dict[int, list[str]] = {}
        for r in self.query("SELECT feed_id, tag FROM tags ORDER BY tag"):
            tags.setdefault(r["feed_id"], []).append(r["tag"])
        for f in rows:
            f["tags"] = tags.get(f["id"], [])
            f["filters"] = json.loads(f["filters_json"] or "{}")
            f["retention"] = json.loads(f["retention_json"] or "{}")
        return rows

    def feed_by_url(self, url: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM feeds WHERE url = ?", (url,))

    def profile(self, profile_id: int | None) -> dict[str, Any] | None:
        if profile_id is None:
            return None
        return self.one("SELECT * FROM output_profiles WHERE id = ?", (profile_id,))

    def profile_by_name(self, name: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM output_profiles WHERE name = ?", (name,))

    def profiles(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM output_profiles ORDER BY id")

    def folder_id(self, name: str, create: bool = True) -> int | None:
        row = self.one("SELECT id FROM folders WHERE name = ? AND parent_id IS NULL", (name,))
        if row:
            return row["id"]
        if not create:
            return None
        return self.execute("INSERT INTO folders(name) VALUES (?)", (name,)).lastrowid

    def folders(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM folders ORDER BY sort_order, lower(name)")

    # ----------------------------------------------------------------- items
    def item(self, item_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM items WHERE id = ?", (item_id,))

    def item_by_key(self, key: str) -> dict[str, Any] | None:
        return self.one("SELECT i.* FROM item_keys k JOIN items i ON i.id = k.item_id WHERE k.key = ?", (key,))

    def item_feeds(self, item_id: int) -> list[dict[str, Any]]:
        return self.query(
            "SELECT f.* FROM item_sources s JOIN feeds f ON f.id = s.feed_id WHERE s.item_id = ? ORDER BY s.seen_at",
            (item_id,),
        )

    def counts(self) -> dict[str, Any]:
        """Sidebar badge counts."""
        out: dict[str, Any] = {s: 0 for s in ALL_STATES}
        for r in self.query("SELECT state, count(*) AS n FROM items GROUP BY state"):
            out[r["state"]] = r["n"]
        out["pending_review"] = self.scalar(
            "SELECT count(*) FROM items WHERE state = 'pending_review' AND hidden = 0") or 0
        out["all"] = self.scalar("SELECT count(*) FROM items WHERE hidden = 0") or 0
        out["feeds"] = {
            r["feed_id"]: r["n"]
            for r in self.query(
                "SELECT s.feed_id, count(DISTINCT i.id) AS n FROM item_sources s JOIN items i ON i.id = s.item_id "
                "WHERE i.read = 0 AND i.state != 'dismissed' AND i.hidden = 0 GROUP BY s.feed_id"
            )
        }
        # Distinct items, so a video carried by two feeds in one folder counts once.
        out["folders"] = {
            r["folder_id"]: r["n"]
            for r in self.query(
                "SELECT f.folder_id, count(DISTINCT i.id) AS n FROM item_sources s JOIN items i ON i.id = s.item_id "
                "JOIN feeds f ON f.id = s.feed_id WHERE f.folder_id IS NOT NULL AND i.read = 0 "
                "AND i.state != 'dismissed' AND i.hidden = 0 GROUP BY f.folder_id"
            )
        }
        out["tags"] = {
            r["tag"]: r["n"]
            for r in self.query(
                "SELECT t.tag, count(DISTINCT i.id) AS n FROM item_sources s JOIN items i ON i.id = s.item_id "
                "JOIN tags t ON t.feed_id = s.feed_id WHERE i.read = 0 AND i.state != 'dismissed' AND i.hidden = 0 "
                "GROUP BY t.tag"
            )
        }
        return out


ITEM_LIST_SQL = """
SELECT i.*,
       (SELECT coalesce(f.alt_name, f.title) FROM item_sources s JOIN feeds f ON f.id = s.feed_id
         WHERE s.item_id = i.id ORDER BY s.seen_at LIMIT 1) AS feed_name
FROM items i
"""


def list_items(db: Database, view: str, *, feed_id: int | None = None, folder_id: int | None = None,
               tag: str | None = None, search: str = "", media_kind: str = "", state: str = "",
               limit: int = 300, offset: int = 0, count_only: bool = False) -> Any:
    """Queries behind every list view in the GUI and `rssa list` (count_only: just the number)."""
    where: list[str] = []
    params: list[Any] = []
    order = "coalesce(i.published_at, i.first_seen_at) DESC"
    if view == "review":
        where.append("i.state = 'pending_review'")
    elif view == "downloads":
        where.append("i.state IN ('queued', 'downloading', 'waiting')")
        order = "CASE i.state WHEN 'downloading' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, i.queue_pos, i.id"
    elif view == "downloaded":
        where.append("i.state = 'downloaded'")
        order = "i.downloaded_at DESC"
    elif view == "failed":
        where.append("i.state IN ('failed', 'needs_auth')")
    if view not in ("downloads", "downloaded", "failed"):
        # Types you switched off for a channel stay out of sight; your downloads always show.
        where.append("i.hidden = 0")
    if view == "feed" and feed_id is not None:
        where.append("i.id IN (SELECT item_id FROM item_sources WHERE feed_id = ?)")
        params.append(feed_id)
    elif view == "folder" and folder_id is not None:
        where.append("i.id IN (SELECT s.item_id FROM item_sources s JOIN feeds f ON f.id = s.feed_id WHERE f.folder_id = ?)")
        params.append(folder_id)
    elif view == "tag" and tag:
        where.append("i.id IN (SELECT s.item_id FROM item_sources s JOIN tags t ON t.feed_id = s.feed_id WHERE t.tag = ?)")
        params.append(tag)
    if search:
        clause, args = search_clause(search)
        where.append(clause)
        params += args
    if media_kind in ("short", "live"):
        # The upload type from YouTube's per-type feeds, or what the feed/yt-dlp said.
        where.append("(i.content_type = ? OR i.media_kind = ?)")
        params += [media_kind, media_kind]
    elif media_kind == "video":
        where.append("(i.content_type = 'video' OR (i.content_type IS NULL AND i.media_kind = 'video'))")
    elif media_kind:
        where.append("i.media_kind = ?")
        params.append(media_kind)
    if state:
        where.append("i.state = ?")
        params.append(state)
    if count_only:
        return db.scalar("SELECT count(*) FROM items i" + (" WHERE " + " AND ".join(where) if where else ""),
                         tuple(params)) or 0
    sql = ITEM_LIST_SQL
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order} LIMIT ? OFFSET ?"
    params += [limit, offset]
    return db.query(sql, tuple(params))


def search_terms(text: str) -> list[str]:
    return [w for w in (t.strip('"') for t in text.split()) if w]


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search_clause(text: str, alias: str = "i") -> tuple[str, list[Any]]:
    """Every word must appear somewhere in the item's text: title, description, link, or the name of
    any channel it came from. Substring match, so "leaflit" also finds "@LeaflitAsari" in a link."""
    parts, params = [], []
    for term in search_terms(text):
        pat = _like(term)
        parts.append(
            f"({alias}.title LIKE ? ESCAPE '\\' OR coalesce({alias}.description, '') LIKE ? ESCAPE '\\' "
            f"OR {alias}.canonical_url LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM item_sources ss "
            f"JOIN feeds ff ON ff.id = ss.feed_id WHERE ss.item_id = {alias}.id AND "
            f"(ff.title LIKE ? ESCAPE '\\' OR coalesce(ff.alt_name, '') LIKE ? ESCAPE '\\')))")
        params += [pat] * 5
    return (" AND ".join(parts) or "1"), params


def search_matches(db: Database, text: str) -> dict[str, Any]:
    """For the sidebar while searching: matching items per feed, and feeds whose own name matches."""
    clause, params = search_clause(text)
    feeds = {r["feed_id"]: r["n"] for r in db.query(
        f"SELECT s.feed_id, count(DISTINCT i.id) AS n FROM items i JOIN item_sources s ON s.item_id = i.id "
        f"WHERE i.hidden = 0 AND {clause} GROUP BY s.feed_id", tuple(params))}
    name_parts, name_params = [], []
    for term in search_terms(text):
        name_parts.append("(f.title LIKE ? ESCAPE '\\' OR coalesce(f.alt_name, '') LIKE ? ESCAPE '\\' "
                          "OR f.url LIKE ? ESCAPE '\\')")
        name_params += [_like(term)] * 3
    named = {r["id"] for r in db.query(
        f"SELECT f.id FROM feeds f WHERE {' AND '.join(name_parts) or '1'}", tuple(name_params))}
    return {"feeds": feeds, "named": named}


# An item is hidden when its upload type is known and every feed it came from has that type
# switched off (filters.show lists the types a feed shows; no list = everything).
HIDDEN_EXPR = """
CASE WHEN items.content_type IS NOT NULL
      AND EXISTS (SELECT 1 FROM item_sources s WHERE s.item_id = items.id)
      AND NOT EXISTS (
        SELECT 1 FROM item_sources s JOIN feeds f ON f.id = s.feed_id
         WHERE s.item_id = items.id
           AND (json_type(f.filters_json, '$.show') IS NULL
                OR EXISTS (SELECT 1 FROM json_each(f.filters_json, '$.show') j WHERE j.value = items.content_type)))
     THEN 1 ELSE 0 END"""


def recompute_hidden(c: Any, *, item_ids: list[int] | None = None, feed_id: int | None = None) -> list[int]:
    """Refresh items.hidden; returns the ids whose value changed."""
    if item_ids is not None:
        if not item_ids:
            return []
        scope, params = f"id IN ({','.join('?' * len(item_ids))})", tuple(item_ids)
    elif feed_id is not None:
        scope, params = "id IN (SELECT item_id FROM item_sources WHERE feed_id = ?)", (feed_id,)
    else:
        scope, params = "1", ()
    changed = [r["id"] for r in c.execute(
        f"SELECT id FROM items WHERE {scope} AND hidden != ({HIDDEN_EXPR})", params).fetchall()]
    if changed:
        c.execute(f"UPDATE items SET hidden = ({HIDDEN_EXPR}) WHERE id IN ({','.join('?' * len(changed))})",
                  tuple(changed))
    return changed
