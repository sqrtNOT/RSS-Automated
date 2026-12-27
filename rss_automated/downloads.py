"""Download queue (spec 6.6): user-ordered queue, global and per-host limits, live/premiere
handling, retries with backoff, disk and metered-network guards.

Failures are handled by category (see ytdlp.classify_error):
  auth       -> 'needs_auth' (age/members/private); waits for browser cookies, no retries spent
  blocked    -> try the other of IPv4/IPv6 first: sites often block only one of a computer's two
                addresses. When both are blocked (or there's only one), the whole host cools down (30 min doubling to 12 h); items keep their place
  permanent  -> 'failed'
  transient  -> retried after 5 min, 30 min, 2 h
Two 403s in a row from one host count as a block; a single 403 is just a transient error."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import db, paths, policy, substack
from .config import parse_size
from .service import Service
from .ytdlp import AUTH, BLOCKED, PERMANENT, DownloadJob, YtDlpError, build_download_argv, ip_families, is_403, is_unreachable, scheduled_start_delay

log = logging.getLogger(__name__)

RETRY_DELAYS = [5 * 60, 30 * 60, 2 * 3600]
MANUAL_PRIORITY = 10  # user-started downloads skip filters and jump the queue
LIVE_RECHECK = 30 * 60


def short_id(url: str) -> str:
    """Last path segment without extension: 'NDQ_237_v4_1', or a Substack post's slug."""
    from urllib.parse import urlsplit
    name = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name)[:40]


def scheduled_note(starts_at: float, now: float | None = None) -> str:
    """Why a scheduled stream or premiere is waiting, in words."""
    t, today = time.localtime(starts_at), time.localtime(now or time.time())
    fmt = "%H:%M" if t[:3] == today[:3] else "%a %b %-d, %H:%M"
    return f"Scheduled to start {time.strftime(fmt, t)}. It downloads by itself once it's on."


def live_wait_note(live: str, started: float | None, now: float | None = None) -> str:
    """Why a stream is waiting, in words: shown under the item's status."""
    if live == "post_live":
        return "The stream has ended. Waiting for YouTube to finish processing the recording, then it downloads."
    since = ""
    if started:
        t, today = time.localtime(started), time.localtime(now or time.time())
        fmt = "%H:%M" if t[:3] == today[:3] else "%a %H:%M"
        since = f" (since {time.strftime(fmt, t)})"
    return (f"Live now{since}. It downloads by itself once the stream ends and YouTube posts the recording, "
            "or press Record Now to record it from the start.")
PREMIERE_GRACE = 10 * 60
UPCOMING_MIN_RECHECK = 5 * 60  # a stream that's late to start: look again this often, not in a loop
BLOCK_BASE = 30 * 60
BLOCK_MAX = 12 * 3600
AUTH_NOTE = ("This video needs a signed-in account (age-restricted, members-only or private). "
             "Set Preferences → yt-dlp → Cookies from browser to a browser where you're signed in; "
             "it will be retried automatically.")


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").removeprefix("www.").removeprefix("m.")
    return "youtube.com" if host in ("youtu.be", "youtube-nocookie.com", "music.youtube.com") else host


def block_seconds(level: int) -> int:
    return min(BLOCK_BASE * 2 ** max(level - 1, 0), BLOCK_MAX)


class DownloadManager:
    def __init__(self, service: Service, *, is_metered: Callable[[], bool] = lambda: False,
                 on_progress: Callable[[int, float, str, str], None] = lambda *a: None,
                 on_finished: Callable[[int, bool, str], None] = lambda *a: None,
                 on_status: Callable[[], None] = lambda: None,
                 on_host_blocked: Callable[[str, dict[str, Any]], None] = lambda *a: None):
        self.service = service
        self.db = service.db
        self.config = service.config
        self.is_metered = is_metered
        self.on_progress = on_progress
        self.on_finished = on_finished
        self.on_status = on_status
        self.on_host_blocked = on_host_blocked
        # host -> {"level", "until", "reason", "diagnosis"}; kept in the db so a restart doesn't hammer the site
        try:
            self.host_blocks: dict[str, dict[str, Any]] = json.loads(self.db.get_meta("host_blocks") or "{}")
        except ValueError:
            self.host_blocks = {}
        self.host_403: dict[str, int] = {}
        # host -> the IP version (4 or 6) that worked after the other was blocked; used until it's blocked too
        try:
            self.host_ip: dict[str, int] = json.loads(self.db.get_meta("host_ip") or "{}")
        except ValueError:
            self.host_ip = {}
        self.host_ip_refused: dict[str, dict[int, str]] = {}  # host -> {IP version: why} since the last success or pause
        self.host_last_finished: dict[str, float] = {}
        self.jobs: dict[int, DownloadJob | None] = {}  # item_id -> job (None while probing)
        self.hosts: dict[int, str] = {}
        self.progress: dict[int, tuple[float, str, str]] = {}
        self.blocked_reason: str | None = None
        self._lock = threading.Lock()
        self._job = threading.local()  # .ip: the IP version this thread's download is forced to
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ----------------------------------------------------------- lifecycle
    def start(self) -> None:
        # A crash mid-download leaves rows in 'downloading'; put them back in the queue.
        self.db.execute("UPDATE items SET state = 'queued' WHERE state = 'downloading'")
        self._thread = threading.Thread(target=self._loop, name="downloads", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            jobs = [j for j in self.jobs.values() if j]
        for j in jobs:
            j.cancel(keep_partials=True)  # shutting down, not the user cancelling: resume on next start
        if self._thread:
            self._thread.join(timeout=10)
        self.db.execute("UPDATE items SET state = 'queued' WHERE state = 'downloading'")

    def wake(self) -> None:
        self._wake.set()

    @property
    def paused(self) -> bool:
        return bool(self.config.get("downloads", "paused"))

    def set_paused(self, paused: bool) -> None:
        self.config.set("downloads", "paused", paused)
        self.config.save()
        self.on_status()
        self.wake()

    def cancel(self, item_id: int, dismiss: bool = False) -> None:
        """Stop a running or queued download; the item goes back to the Review inbox.
        dismiss=True: a running one is dismissed as soon as it has stopped."""
        with self._lock:
            job = self.jobs.get(item_id)
        if job:
            job.dismiss = dismiss
            job.cancel()
        else:
            cur = self.db.execute("UPDATE items SET state = 'pending_review', note = 'Download cancelled' "
                                  "WHERE id = ? AND state IN ('queued', 'waiting', 'downloading')", (item_id,))
            if cur.rowcount:  # it may have been waiting to resume an earlier attempt
                shutil.rmtree(paths.temp_download_dir() / f"item-{item_id}", ignore_errors=True)
            self.service.emit("items_changed", [item_id])

    def move(self, item_id: int, action: str) -> None:
        self.service.queue_step(item_id, action)
        self.wake()

    # ----------------------------------------------------------- host blocks
    def active_blocks(self) -> dict[str, dict[str, Any]]:
        now = time.time()
        with self._lock:
            return {h: dict(b) for h, b in self.host_blocks.items() if b.get("until", 0) > now}

    def _save_blocks(self) -> None:
        with self._lock:
            data = json.dumps(self.host_blocks)
        self.db.set_meta("host_blocks", data)

    def block_host(self, host: str, reason: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            b = self.host_blocks.get(host) or {"level": 0}
            if b.get("until", 0) > now:
                return dict(b)  # a parallel job hit the same block; don't double the wait
            b["level"] = int(b.get("level", 0)) + 1
            b["until"] = now + block_seconds(b["level"])
            b["reason"] = reason
            b.setdefault("diagnosis", None)
            self.host_blocks[host] = b
            self.host_403.pop(host, None)
            refused = self.host_ip_refused.pop(host, {})  # after the pause, both get another chance
            b["ip_note"] = self._ip_note(host, refused)
            block = dict(b)
        self._save_blocks()
        log.warning("%s is blocking downloads (%s); pausing it for %d min", host, reason, block_seconds(block["level"]) // 60)
        if block["level"] == 1 or not block.get("diagnosis"):
            threading.Thread(target=self._diagnose, args=(host,), name="diagnose", daemon=True).start()
        self.on_host_blocked(host, block)
        self.on_status()
        return block

    @staticmethod
    def _ip_note(host: str, refused: dict[int, str]) -> str:
        if len(refused) > 1:
            return f"{host} refused both the IPv4 and the IPv6 address."
        only = ip_families()
        if len(only) == 1:
            return (f"This network only has IPv{only[0]}, so there was no IPv{10 - only[0]} address to try instead.")
        return ""

    def _ip_for(self, host: str) -> int | None:
        """The IP version to force for this host, or None to leave it to the system."""
        version = self.host_ip.get(host)
        return version if version and version in ip_families() else None  # networks change

    def _switch_ip(self, host: str, reason: str, used: int | None) -> bool:
        """The host refused us over one IP version: use the other from now on, if there is one that
        hasn't been refused too. True if it's worth trying again right away."""
        available = ip_families()
        if not available:
            return False
        used = used or available[0]
        with self._lock:
            refused = self.host_ip_refused.setdefault(host, {})
            refused.setdefault(used, reason)
            other = next((v for v in available if v not in refused), None)
            if other is None:
                return False
            self.host_ip[host] = other
            data = json.dumps(self.host_ip)
        self.db.set_meta("host_ip", data)
        log.warning("%s refused IPv%d (%s); trying IPv%d", host, used, reason[:120], other)
        return True

    def clear_host(self, host: str) -> None:
        """Lift a block now (the user asked, or a download from the host worked)."""
        with self._lock:
            changed = self.host_blocks.pop(host, None) is not None
            self.host_403.pop(host, None)
            self.host_ip_refused.pop(host, None)
        if changed:
            self._save_blocks()
            self.on_status()
            self.wake()

    def _diagnose(self, host: str) -> None:
        """A YouTube change breaks every yt-dlp but the newest one, and the old ones get 403s that look
        exactly like a block. So: compare with the latest stable and nightly releases, and run the self-test
        (metadata and a few KB of media)."""
        extra: dict[str, Any] = {}
        try:
            latest = self.service.ytdlp_latest(max_age=1800)
            upd = self.service.ytdlp_update_status(latest)
            installed = self.service.ytdlp_version() or "?"
            cmds = upd["install"]
            ok, message, category = self.service.ytdlp.selftest()
            self.db.set_meta("selftest", json.dumps({"ok": ok, "message": message, "category": category,
                                                     "at": time.time()}))
            broken = not ok and category != BLOCKED
            if upd["status"] == "outdated":
                kind, extra = "outdated", {"channel": "stable", "latest": upd["stable"]}
                text = (f"yt-dlp {installed} is out of date: {upd['stable']} is out. When YouTube changes something "
                        "only the newest yt-dlp keeps working, and older ones get 403s that look like a block. "
                        f"Update with: {cmds['stable']}")
            elif upd["status"] == "nightly" and broken:
                kind, extra = "nightly", {"channel": "nightly", "latest": upd["nightly"]}
                text = (f"You have the newest stable yt-dlp ({installed}) but the self-test fails ({message}). "
                        "YouTube probably changed something and so far only the nightly build "
                        f"({upd['nightly']}) has the fix. Switch with: {cmds['nightly']}")
            elif broken:
                kind = "broken"
                text = (f"The yt-dlp self-test fails ({message})"
                        + (" and no newer yt-dlp is out yet. YouTube probably changed something; a fix usually "
                           "lands in the nightly build within days (https://github.com/yt-dlp/yt-dlp/issues)."
                           if upd["status"] == "current" else
                           ". Couldn't check for a newer yt-dlp; updating it usually fixes this."))
            else:
                kind = "blocked"
                text = ("The self-test is blocked too, so this looks like an IP block. Waiting it out; cookies from "
                        "a signed-in browser can help." if not ok else
                        "yt-dlp still works (self-test passes), so this looks like a temporary block. Waiting it out.")
                if upd["status"] == "nightly":
                    text += f" If it keeps happening, the nightly yt-dlp ({upd['nightly']}) may already have a fix: {cmds['nightly']}"
                    extra = {"channel": "nightly", "latest": upd["nightly"]}
            extra["self_update"] = bool(cmds.get("self_update"))
            if extra.get("channel"):
                extra["command"] = cmds.get(extra["channel"])
            extra["ytdlp_stamp"] = self.service.ytdlp_stamp()
        except Exception as e:  # noqa: BLE001
            log.exception("diagnosis failed")
            text, kind = f"Couldn't run the self-test: {e}", "unknown"
        with self._lock:
            if host in self.host_blocks:
                if kind == "blocked" and self.host_blocks[host].get("ip_note"):
                    text = f"{self.host_blocks[host]['ip_note']} {text}"
                self.host_blocks[host].update(diagnosis=text, kind=kind, **extra)
                block = dict(self.host_blocks[host])
            else:
                block = None
        self._save_blocks()
        if block:
            self.on_host_blocked(host, block)
        self.on_status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = list(self.jobs)
        return {
            "host_blocks": self.active_blocks(),
            "paused": self.paused,
            "blocked": self.blocked_reason,
            "active": active,
            "progress": {str(k): v for k, v in self.progress.items()},
            "queued": self.db.scalar("SELECT count(*) FROM items WHERE state = 'queued'"),
            "waiting": self.db.scalar("SELECT count(*) FROM items WHERE state = 'waiting'"),
        }

    # ---------------------------------------------------------------- loop
    def _loop(self) -> None:
        while not self._stop.is_set():
            self._next_check = 15.0
            try:
                self._release_waiting()
                self._start_jobs()
            except Exception:  # noqa: BLE001 - never let the queue thread die
                log.exception("download loop error")
            self._wake.wait(timeout=max(1.0, self._next_check))
            self._wake.clear()

    def _release_waiting(self) -> None:
        now = time.time()
        due = [r["id"] for r in self.db.query(
            "SELECT id FROM items WHERE state = 'waiting' AND next_attempt_at <= ?", (now,))]
        if due:
            self.db.execute(f"UPDATE items SET state = 'queued', next_attempt_at = NULL WHERE id IN ({','.join('?' * len(due))})",
                            tuple(due))
            self.service.emit("items_changed", due)

    def _blocked(self) -> str | None:
        if self.paused:
            return "Downloads are paused"
        if self.config.get("downloads", "pause_on_metered") and self.is_metered():
            return "Paused on a metered connection"
        root = self.config.download_root
        probe_dir = root if root.exists() else next((p for p in root.parents if p.exists()), Path.home())
        free = shutil.disk_usage(probe_dir).free
        limit = self.config.get("downloads", "min_free_space") or "0"
        try:
            need = parse_size(limit)
        except (TypeError, ValueError):
            return f"Can't read “{limit}” as the disk space to keep free; downloads wait until it's a size like 5G or 5.5G"
        if free < need:
            shown = f"~/{root.relative_to(Path.home())}" if root.is_relative_to(Path.home()) else str(root)
            return (f"Only {free / 1e9:.1f} GB free on the disk with {shown}; downloads wait until there's "
                    f"at least {self.config.get('downloads', 'min_free_space')}")
        return None

    def held_kind(self) -> str | None:
        """Why queued downloads aren't starting, as a stable word: paused / metered / disk."""
        r = self.blocked_reason or ""
        return None if not r else "paused" if r == "Downloads are paused" else \
            "metered" if "metered" in r else "disk"

    def _start_jobs(self) -> None:
        reason = self._blocked()
        if reason != self.blocked_reason:
            self.blocked_reason = reason
            self.on_status()
        if reason:
            return
        limit = int(self.config.get("downloads", "max_parallel") or 2)
        delay = float(self.config.get("downloads", "host_delay") or 0)
        now = time.time()
        blocks = self.active_blocks()
        stamp = None
        for host, b in list(blocks.items()):
            if b.get("kind") in ("outdated", "nightly", "broken") and b.get("ytdlp_stamp"):
                stamp = stamp or self.service.ytdlp_stamp()
                if stamp != b["ytdlp_stamp"]:
                    log.info("yt-dlp changed; lifting the block on %s", host)
                    self.clear_host(host)
                    del blocks[host]
        for b in blocks.values():
            self._next_check = min(self._next_check, b["until"] - now + 1)
        candidates = self.db.query(
            "SELECT id, canonical_url FROM items WHERE state = 'queued' AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "ORDER BY queue_pos, id", (now,))
        for item in candidates:
            host = host_of(item["canonical_url"])
            if host in blocks:
                continue  # this site is cooling down; other sites carry on
            gap = self.host_last_finished.get(host, 0) + delay - now
            if gap > 0:
                self._next_check = min(self._next_check, gap)
                continue  # optional pause between two downloads from the same site
            with self._lock:
                if len(self.jobs) >= limit:
                    return
                if item["id"] in self.jobs:
                    continue
                if host in self.hosts.values():
                    continue  # one download per host at a time
                self.jobs[item["id"]] = None
                self.hosts[item["id"]] = host
            threading.Thread(target=self._run_item, args=(item["id"],), name=f"dl-{item['id']}", daemon=True).start()

    # ------------------------------------------------------------- one job
    def _run_item(self, item_id: int) -> None:
        try:
            with self._lock:
                host = self.hosts[item_id]
            self._job.ip = self._ip_for(host)
            with self.service.ytdlp.over(self._job.ip):
                self._process(item_id)
        except Exception as e:  # noqa: BLE001
            log.exception("download of item %s crashed", item_id)
            self._fail(item_id, str(e))
        finally:
            with self._lock:
                self.jobs.pop(item_id, None)
                host = self.hosts.pop(item_id, None)
            if host is not None:
                self.host_last_finished[host] = time.time()
            self.progress.pop(item_id, None)
            self.on_status()
            self.wake()

    @staticmethod
    def _media_url(item: dict[str, Any]) -> str:
        """What yt-dlp fetches: the item's URL, except a Substack post with a video (whose page
        yt-dlp can't always read) goes straight to the video stream."""
        url = item["canonical_url"]
        if item["media_kind"] == "video" and substack.post_api_url(url):
            video = substack.find_video(url)
            if video:
                return video.stream_url
        return url

    def _set(self, item_id: int, **cols: Any) -> None:
        sets = ", ".join(f"{k} = ?" for k in cols)
        self.db.execute(f"UPDATE items SET {sets} WHERE id = ?", (*cols.values(), item_id))
        self.service.emit("items_changed", [item_id])

    def _still_wanted(self, item_id: int) -> bool:
        """False once the user cancelled: during the probe there's no job to stop, only the state changes."""
        return self.db.scalar("SELECT state FROM items WHERE id = ?", (item_id,)) == db.DOWNLOADING

    def _process(self, item_id: int) -> None:
        item = self.db.item(item_id)
        if not item or item["state"] != db.QUEUED:
            return
        sources = self.db.item_feeds(item_id)
        feed = sources[0] if sources else None
        filters = self.db.feed(feed["id"])["filters"] if feed else {}
        manual = item["priority"] >= MANUAL_PRIORITY
        if item["hidden"] and not manual:
            # Queued automatically before its type was switched off for this channel.
            self._set(item_id, state=db.NEW, read=1, note="Not downloaded: this type is switched off for the channel")
            return
        self._set(item_id, state=db.DOWNLOADING, error=None, note=None)

        # 1. Metadata probe: live status, duration filters, extractor alias.
        try:
            media_url = self._media_url(item)
            info = self.service.ytdlp.probe(media_url)
        except YtDlpError as e:
            if self._still_wanted(item_id):
                self._handle_failure(item, str(e), e.category)
            return
        if not self._still_wanted(item_id):
            return
        kind = item["media_kind"]
        live = info.get("live_status")
        if live == "is_upcoming":
            kind = "upcoming"
        elif live == "is_live":
            kind = "live"
        elif kind in ("upcoming", "live"):
            kind = "video"
        self._set(item_id, duration_s=info.get("duration") or item["duration_s"], live_status=live, probed=1, media_kind=kind,
                  starts_at=info.get("release_timestamp") or item["starts_at"],
                  published_at=item["published_at"] or info.get("timestamp") or info.get("release_timestamp"))
        if not item["content_type"] and live in ("is_live", "is_upcoming", "was_live", "post_live"):
            # The feed said "video"; yt-dlp knows it's a stream. Respect the channel's Live switch.
            with self.db.tx() as c:
                c.execute("UPDATE items SET content_type = 'live' WHERE id = ?", (item_id,))
                db.recompute_hidden(c, item_ids=[item_id])
            if self.db.item(item_id)["hidden"] and not manual:
                self._set(item_id, state=db.NEW, read=1,
                          note="Not downloaded: live streams are switched off for this channel")
                return
        if info.get("extractor_key") and info.get("id") and info["extractor_key"].lower() != "generic":
            # (A plain file link's "id" is its file name: every Substack MP3 is "transcoded".)
            survivor = self.service.add_alias(item_id, info["extractor_key"], str(info["id"]))
            if survivor != item_id:
                log.info("item %s is a duplicate of %s; merged", item_id, survivor)
                other = self.db.item(survivor)
                if other and other["state"] in (db.NEW, db.PENDING_REVIEW):
                    self._set(survivor, state=db.QUEUED, queued_at=time.time())
                return

        live_mode = filters.get("live_mode", "wait")
        if live == "is_upcoming":
            self._wait_for_start(item_id, info.get("release_timestamp") or time.time() + 3600)
            return
        record = live == "is_live" and (live_mode == "record" or bool(item["live_record"]))
        if (live == "is_live" and not record) or live == "post_live":
            self._set(item_id, state=db.WAITING, next_attempt_at=time.time() + LIVE_RECHECK,
                      note=live_wait_note(live, info.get("release_timestamp") or info.get("timestamp")))
            return
        if not manual:
            failure = policy.check_probe_filters(info, filters)
            if failure:
                self._set(item_id, state=db.PENDING_REVIEW, note=f"Held for review: {failure}")
                return

        # 2. Download.
        generic = (info.get("extractor_key") or "").lower() == "generic"
        profile = (self.db.profile(item["profile_id"]) or (self.db.profile(feed["output_profile_id"]) if feed else None)
                   or self.db.profile_by_name(self.config.get("downloads", "default_profile"))
                   or self.db.profiles()[0])
        folder = (feed["alt_name"] or feed["title"]) if feed else (info.get("uploader") or "Other")
        root = self.config.download_root
        root.mkdir(parents=True, exist_ok=True)
        # One temp dir per item: retries resume from it, and it is removed when the item is finished.
        temp = paths.temp_download_dir() / f"item-{item_id}"
        temp.mkdir(parents=True, exist_ok=True)
        try:
            argv = build_download_argv(
                self.service.ytdlp, media_url, root=root, folder=folder, profile=profile,
                temp_dir=temp,
                # The archive would hold only a plain file link's name, and skip every other "transcoded.mp3".
                archive=None if generic else paths.archive_file(),
                rate_limit=self.config.get("downloads", "rate_limit") or "",
                channel_folders=self.config.get("downloads", "channel_folders") is not False,
                title=item["title"] if generic else None,
                file_id=short_id(item["canonical_url"]) if generic else None,
                published=item["published_at"] if generic else None,
                live_from_start=record)
        except (YtDlpError, ValueError) as e:
            self._fail(item_id, str(e))
            return
        attempt = item["attempts"] + 1
        last_emit = [0.0]

        def progress(pct: float, speed: str, eta: str) -> None:
            self.progress[item_id] = (pct, speed, eta)
            now = time.monotonic()
            if now - last_emit[0] >= 0.5 or pct >= 100:
                last_emit[0] = now
                self.on_progress(item_id, pct, speed, eta)

        log_path = paths.logs_dir() / f"item-{item_id}-attempt-{attempt}.log"
        job = DownloadJob(argv, log_path, temp, on_progress=progress)
        with self._lock:
            self.jobs[item_id] = job
        # From here a cancel stops the job itself; one that came just before only changed the state.
        if not self._still_wanted(item_id):
            shutil.rmtree(temp, ignore_errors=True)
            return
        dl_id = self.db.execute(
            "INSERT INTO downloads (item_id, status, started_at, attempt, log_path, profile_snapshot_json) VALUES (?,?,?,?,?,?)",
            (item_id, "running", time.time(), attempt, str(log_path), json.dumps(profile))).lastrowid
        result = job.run()
        self.db.execute("UPDATE downloads SET status = ?, finished_at = ?, exit_code = ?, error = ? WHERE id = ?",
                        ("ok" if result.ok else ("cancelled" if result.cancelled else "failed"), time.time(),
                         result.exit_code, result.error, dl_id))
        if result.cancelled and self._stop.is_set():
            self._set(item_id, state=db.QUEUED, note=None)
            return
        if result.cancelled:
            self._set(item_id, state=db.PENDING_REVIEW, note="Download cancelled", attempts=attempt)
            if job.dismiss:
                self.service.set_items([item_id], "dismiss")
            self.on_finished(item_id, False, "cancelled")
            return
        if result.ok or result.category in (PERMANENT, AUTH):
            shutil.rmtree(temp, ignore_errors=True)
        if result.ok:
            host = host_of(item["canonical_url"])
            with self._lock:
                self.host_403.pop(host, None)
                self.host_ip_refused.pop(host, None)
                had_block = host in self.host_blocks
            if had_block:
                self.clear_host(host)
            size = None
            if result.filepath and Path(result.filepath).exists():
                size = Path(result.filepath).stat().st_size
            self._set(item_id, state=db.DOWNLOADED, local_path=result.filepath, download_bytes=size,
                      downloaded_at=time.time(), attempts=attempt, error=None, read=1,
                      note="Already in the yt-dlp download archive" if result.already_archived else None)
            self.on_finished(item_id, True, "")
            return
        self._handle_failure(item, result.error or "download failed", result.category)

    def _wait_for_start(self, item_id: int, starts_at: float) -> None:
        """A scheduled stream or premiere: download it after it starts, not fail now."""
        when = max(starts_at + PREMIERE_GRACE, time.time() + UPCOMING_MIN_RECHECK)
        self._set(item_id, state=db.WAITING, next_attempt_at=when, error=None, live_status="is_upcoming",
                  note=scheduled_note(starts_at))

    def _handle_failure(self, item: dict[str, Any], error: str, category: str) -> None:
        delay = scheduled_start_delay(error)
        if delay is not None:
            self._wait_for_start(item["id"], time.time() + delay)
            return
        host = host_of(item["canonical_url"])
        attempts = item["attempts"] + 1
        if category == AUTH:
            self._set(item["id"], state=db.NEEDS_AUTH, attempts=attempts, error=error, note=AUTH_NOTE)
            self.on_finished(item["id"], False, error)
            return
        used = getattr(self._job, "ip", None)
        refused = self.host_ip_refused.get(host, {})
        if used and refused and used not in refused and category != BLOCKED and is_unreachable(error):
            # The fallback address can't get through at all: what counts is the refusal before it.
            error, category = next(iter(refused.values())), BLOCKED
            refused[used] = "unreachable"
        if (category == BLOCKED or is_403(error)) and self._switch_ip(host, error, used):
            # Straight back in the queue, at the same place and with its retries: the other address may work.
            self._set(item["id"], state=db.QUEUED, error=None, next_attempt_at=None,
                      note=f"{host} refused this computer's IPv{10 - self.host_ip[host]} address; trying IPv{self.host_ip[host]}")
            return
        if category != BLOCKED and is_403(error):
            with self._lock:
                self.host_403[host] = self.host_403.get(host, 0) + 1
                streak = self.host_403[host]
            if streak >= 2:
                category = BLOCKED
        if category == BLOCKED:
            block = self.block_host(host, error)
            # Not the video's fault: it keeps its place and its retries.
            self._set(item["id"], state=db.QUEUED, error=error,
                      note=f"{host} is blocking downloads; resuming at {time.strftime('%H:%M', time.localtime(block['until']))}")
            return
        if category == PERMANENT or attempts > len(RETRY_DELAYS):
            self._fail(item["id"], error, attempts)
            return
        self._set(item["id"], state=db.QUEUED, attempts=attempts, error=error,
                  next_attempt_at=time.time() + RETRY_DELAYS[attempts - 1])

    def _fail(self, item_id: int, error: str, attempts: int | None = None) -> None:
        cols: dict[str, Any] = {"state": db.FAILED, "error": error}
        if attempts is not None:
            cols["attempts"] = attempts
        self._set(item_id, **cols)
        self.on_finished(item_id, False, error)
