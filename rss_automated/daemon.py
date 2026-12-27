"""rssa-daemon: the background service (spec 4.1).

Runs a GLib main loop for D-Bus, a scheduler tick, a thread pool for feed
refreshes and blocking D-Bus calls, and the download manager.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import APP_ID, DBUS_IFACE, DBUS_NAME, DBUS_PATH, __version__, paths  # noqa: E402
from .config import Config, parse_size, player_argv  # noqa: E402
from .db import Database  # noqa: E402
from .dbus_api import ERROR_NAME, INTROSPECTION_XML  # noqa: E402
from .downloads import DownloadManager  # noqa: E402
from .importexport import export_opml, run_import  # noqa: E402
from .service import Service, ServiceError  # noqa: E402
from .ytdlp import YtDlpError  # noqa: E402

log = logging.getLogger("rssa.daemon")

TICK_SECONDS = 30
MAINTENANCE_SECONDS = 24 * 3600
VERSION_CHECK_SECONDS = 6 * 3600
HOST_SPACING = 2.0  # seconds between requests to one host
FAILING_NOTIFY_AFTER = 24 * 3600


class Notifier:
    """org.freedesktop.Notifications; clicking a notification opens the app."""

    def __init__(self, conn: Gio.DBusConnection):
        self.conn = conn
        self.actions: dict[int, Callable[[], None]] = {}
        conn.signal_subscribe("org.freedesktop.Notifications", "org.freedesktop.Notifications", "ActionInvoked",
                              "/org/freedesktop/Notifications", None, Gio.DBusSignalFlags.NONE, self._on_action)

    def notify(self, summary: str, body: str = "", on_click: Callable[[], None] | None = None,
               replaces: int = 0) -> int:
        actions = ["default", "Open"] if on_click else []
        hints = {"desktop-entry": GLib.Variant("s", APP_ID)}
        try:
            res = self.conn.call_sync(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                "Notify", GLib.Variant("(susssasa{sv}i)", ("RSS-automated", replaces, "folder-videos-symbolic",
                                                          summary, body, actions, hints, -1)),
                GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None)
            nid = res.unpack()[0]
            if on_click:
                self.actions[nid] = on_click
            return nid
        except GLib.Error as e:
            log.debug("notification failed: %s", e.message)
            return 0

    def _on_action(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        nid, _key = params.unpack()
        cb = self.actions.pop(nid, None)
        if cb:
            cb()


def open_gui(view: str = "") -> None:
    args = [sys.executable, "-m", "rss_automated.gui.app"] + (["--view", view] if view else [])
    subprocess.Popen(args, start_new_session=True, stdin=subprocess.DEVNULL)


class Daemon:
    def __init__(self) -> None:
        paths.ensure_dirs()
        self.config = Config()
        self.db = Database()
        self.loop = GLib.MainLoop()
        self.conn: Gio.DBusConnection | None = None
        self.notifier: Notifier | None = None
        self.service = Service(self.db, self.config, emit=self._emit)
        self.network = Gio.NetworkMonitor.get_default()
        self.downloads = DownloadManager(
            self.service,
            is_metered=lambda: bool(self.network.get_network_metered()),
            on_progress=lambda *a: self._signal("DownloadProgress", "(xdss)", a),
            on_finished=self._download_finished,
            on_status=self._status_changed,
            on_host_blocked=self._host_blocked,
        )
        self.refresh_pool = ThreadPoolExecutor(max_workers=int(self.config.get("refresh", "max_parallel") or 4),
                                               thread_name_prefix="refresh")
        self.call_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dbus")
        self.in_flight: set[int] = set()
        self.in_flight_lock = threading.Lock()
        self.host_last: dict[str, float] = {}
        self.host_lock = threading.Lock()
        self.round_stats = {"new": 0, "review": 0, "queued": 0, "errors": 0, "feeds": 0}
        self.review_notification = 0
        self.last_maintenance = 0.0
        self.last_version_check = 0.0
        self.checking_upcoming = threading.Lock()

    # ======================================================== D-Bus plumbing
    def run(self) -> int:
        Gio.bus_own_name(Gio.BusType.SESSION, DBUS_NAME, Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
                         self._on_bus_acquired, self._on_name_acquired, self._on_name_lost)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.quit)
        self.loop.run()
        return 0

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        self.conn = conn
        node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        conn.register_object(DBUS_PATH, node.interfaces[0], self._on_method_call, None, None)

    def _on_name_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        log.info("rssa-daemon %s running (db %s)", __version__, self.db.path)
        self.notifier = Notifier(conn)
        self.downloads.start()
        self.network.connect("network-changed", self._on_network_changed)
        self._watch_sleep()
        GLib.timeout_add_seconds(TICK_SECONDS, self._tick)
        GLib.idle_add(self._tick_once)

    def _on_name_lost(self, _conn: Any, _name: str) -> None:
        if self.conn is None:
            log.error("could not connect to the session bus")
        else:
            log.error("another rssa-daemon is already running")
        self.loop.quit()

    def quit(self) -> bool:
        log.info("shutting down")
        self.downloads.stop()
        self.refresh_pool.shutdown(wait=False, cancel_futures=True)
        self.call_pool.shutdown(wait=False, cancel_futures=True)
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def _signal(self, name: str, sig: str | None, args: tuple = ()) -> None:
        """Emit a D-Bus signal from any thread."""
        def emit() -> bool:
            if self.conn:
                self.conn.emit_signal(None, DBUS_PATH, DBUS_IFACE, name, GLib.Variant(sig, args) if sig else None)
            return GLib.SOURCE_REMOVE
        GLib.idle_add(emit)

    def _emit(self, kind: str, payload: Any) -> None:
        if kind == "items_changed":
            self._signal("ItemsChanged", "(ax)", ([int(i) for i in payload],))
            self.downloads.wake()
        elif kind == "feeds_changed":
            self._signal("FeedsChanged", "(ax)", ([int(i) for i in payload],))
        elif kind == "profiles_changed":
            self._signal("ProfilesChanged", None)

    HELD_NOTIFY_GAP = 3600  # don't re-notify if free space hovers around the limit

    def _status_changed(self) -> None:
        kind = self.downloads.held_kind()
        if kind != getattr(self, "_held_kind", None):
            self._held_kind = kind
            last = getattr(self, "_held_notified_at", 0.0)
            if kind in ("disk", "metered") and self.notifier and time.time() - last > self.HELD_NOTIFY_GAP \
                    and self.db.scalar("SELECT count(*) FROM items WHERE state = 'queued'"):
                self._held_notified_at = time.time()
                self.notify("Downloads are on hold", self.downloads.blocked_reason or "")
        self._signal("StatusChanged", "(s)", (json.dumps(self.status()),))

    def _on_method_call(self, _conn, _sender, _path, _iface, method: str, params: GLib.Variant,
                        invocation: Gio.DBusMethodInvocation) -> None:
        args = params.unpack()
        handler = getattr(self, f"dbus_{method}", None)
        if handler is None:
            invocation.return_dbus_error(ERROR_NAME, f"unknown method {method}")
            return

        def work() -> None:
            try:
                result = handler(*args)
                reply = self._reply(invocation, result)
            except (ServiceError, YtDlpError, ValueError, OSError) as e:
                msg = str(e)
                GLib.idle_add(_error, invocation, msg)
                return
            except Exception as e:  # noqa: BLE001
                log.exception("D-Bus method %s failed", method)
                GLib.idle_add(_error, invocation, f"internal error: {e}")
                return
            GLib.idle_add(reply)

        self.call_pool.submit(work)

    @staticmethod
    def _reply(invocation: Gio.DBusMethodInvocation, result: Any) -> Callable[[], bool]:
        out_args = invocation.get_method_info().out_args
        if not out_args:
            value = None
        else:
            sig = out_args[0].signature
            if sig == "s" and not isinstance(result, str):
                result = json.dumps(result)
            value = GLib.Variant(f"({sig})", (result,))

        def reply() -> bool:
            invocation.return_value(value)
            return GLib.SOURCE_REMOVE
        return reply

    # ======================================================= D-Bus methods
    def dbus_PreviewFeed(self, url: str) -> dict[str, Any]:
        return self.service.preview_feed(url)

    def dbus_AddFeed(self, url: str, options: str) -> int:
        return self.service.add_feed(url, json.loads(options or "{}"))

    def dbus_UpdateFeed(self, feed_id: int, options: str) -> None:
        self.service.update_feed(feed_id, json.loads(options or "{}"))

    def dbus_RemoveFeed(self, feed_id: int) -> None:
        self.service.remove_feed(feed_id)

    def dbus_Refresh(self, feed_ids: list[int]) -> None:
        ids = list(feed_ids) or [f["id"] for f in self.db.query("SELECT id FROM feeds WHERE enabled = 1")]
        self._start_refresh(ids)

    def dbus_Backfill(self, feed_id: int) -> dict[str, int]:
        return self.service.backfill(feed_id)

    def dbus_SetItemState(self, item_ids: list[int], action: str, args: str) -> None:
        ids = list(item_ids)
        if action == "cancel":
            for i in ids:
                self.downloads.cancel(i)
            return
        if action == "dismiss":
            for i in ids:
                if i in self.downloads.jobs:
                    self.downloads.cancel(i, dismiss=True)
        self.service.set_items(ids, action, json.loads(args or "{}"))
        self.downloads.wake()

    def dbus_MarkAllRead(self, view: str, scope: str) -> int:
        return self.service.mark_all_read(view, **json.loads(scope or "{}"))

    def dbus_QueueControl(self, action: str, item_id: int) -> None:
        if action == "pause":
            self.downloads.set_paused(True)
        elif action == "resume":
            self.downloads.set_paused(False)
        elif action == "cancel":
            self.downloads.cancel(item_id)
        elif action in ("top", "bottom", "up", "down"):
            self.downloads.move(item_id, action)
        elif action == "unblock":
            for host in list(self.downloads.active_blocks()):
                self.downloads.clear_host(host)
        else:
            raise ServiceError(f"unknown queue action {action!r}")

    def dbus_MoveInQueue(self, item_id: int, before_id: int) -> None:
        self.service.move_in_queue(item_id, before_id or None)
        self.downloads.wake()

    def dbus_DismissAllFailed(self) -> int:
        return self.service.dismiss_all_failed()

    def dbus_RetryAllFailed(self) -> int:
        n = self.service.retry_all_failed()
        self.downloads.wake()
        return n

    def dbus_CheckYtDlp(self) -> dict[str, Any]:
        return self._check_ytdlp(force=True)

    def dbus_UpdateYtDlp(self, channel: str) -> str:
        out = self.service.update_ytdlp(channel)
        # Blocks blamed on the old yt-dlp can be lifted straight away.
        for host, b in self.downloads.active_blocks().items():
            if b.get("kind") in ("outdated", "nightly", "broken"):
                self.downloads.clear_host(host)
        self._check_ytdlp()
        return out

    def dbus_Import(self, kind: str, path: str, options: str) -> dict[str, int]:
        result = run_import(self.service, kind, path, json.loads(options or "{}"))
        if kind != "archive":
            GLib.idle_add(self._tick_once)
        return result

    def dbus_Export(self, kind: str, path: str) -> int:
        if kind != "opml":
            raise ServiceError("only OPML export is supported")
        return export_opml(self.service, Path(path).expanduser())

    def dbus_GetStatus(self) -> dict[str, Any]:
        return self.status()

    def dbus_SaveProfile(self, profile: str) -> int:
        return self.service.save_profile(json.loads(profile))

    def dbus_DeleteProfile(self, profile_id: int) -> None:
        self.service.delete_profile(profile_id)

    def dbus_SetConfig(self, section: str, key: str, value: str) -> None:
        new = json.loads(value)
        if section == "downloads" and key in ("min_free_space", "rate_limit"):
            parse_size(new)  # refuse what the download queue couldn't read
        old = self.config.get(section, key)
        self.config.set(section, key, new)
        self.config.save()
        if (section, key) == ("ytdlp", "cookies_from_browser") and new and new != old:
            n = self.service.requeue_needs_auth()
            if n:
                log.info("cookies configured; retrying %d sign-in-walled items", n)
        self._status_changed()
        self.downloads.wake()

    def dbus_SelfTest(self) -> dict[str, Any]:
        ok, message, category = self.service.ytdlp.selftest()
        result = {"ok": ok, "message": message, "category": category, "at": time.time()}
        self.db.set_meta("selftest", json.dumps(result))
        return result

    def dbus_Quit(self) -> None:
        GLib.timeout_add(300, self.quit)  # let the reply go out first

    # ============================================================ status
    def status(self) -> dict[str, Any]:
        nxt = self.db.scalar("SELECT min(next_fetch_at) FROM feeds WHERE enabled = 1")
        with self.in_flight_lock:
            refreshing = sorted(self.in_flight)
        return {
            "version": __version__,
            "refreshing": refreshing,
            "next_refresh": nxt,
            "network_available": bool(self.network.get_network_available()),
            "network_metered": bool(self.network.get_network_metered()),
            "downloads": self.downloads.status(),
            "environment": self.service.environment(),
            "config": self.config.data,
            "download_root": str(self.config.download_root),
        }

    # ========================================================= scheduling
    def _tick(self) -> bool:
        try:
            if self.network.get_network_available():
                due = self.service.due_feeds()
                if due:
                    self._start_refresh(due)
            if time.time() - self.last_maintenance > MAINTENANCE_SECONDS:
                self.last_maintenance = time.time()
                self.call_pool.submit(self._maintenance)
            if self.network.get_network_available() and time.time() - self.last_version_check > VERSION_CHECK_SECONDS:
                self.last_version_check = time.time()
                self.call_pool.submit(self._check_ytdlp)
            if self.network.get_network_available():
                self.call_pool.submit(self._check_upcoming)
            self._check_failing_feeds()
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        return GLib.SOURCE_CONTINUE

    def _tick_once(self) -> bool:
        self._tick()
        return GLib.SOURCE_REMOVE

    def _start_refresh(self, feed_ids: list[int]) -> None:
        with self.in_flight_lock:
            fresh = [i for i in feed_ids if i not in self.in_flight]
            starting = not self.in_flight and bool(fresh)
            self.in_flight.update(fresh)
        if starting:
            self.round_stats = {"new": 0, "review": 0, "queued": 0, "errors": 0, "feeds": 0}
            self._signal("RefreshStarted", None)
        for fid in fresh:
            self.refresh_pool.submit(self._refresh_one, fid)
        if fresh:
            self._status_changed()

    def _polite_wait(self, feed_id: int) -> None:
        feed = self.db.feed(feed_id)
        host = (urlsplit(feed["url"]).hostname or "") if feed else ""
        while True:
            with self.host_lock:
                wait = self.host_last.get(host, 0) + HOST_SPACING - time.monotonic()
                if wait <= 0:
                    self.host_last[host] = time.monotonic()
                    return
            time.sleep(wait)

    def _refresh_one(self, feed_id: int) -> None:
        stats: dict[str, Any] = {}
        try:
            self._polite_wait(feed_id)
            stats = self.service.refresh_feed(feed_id)
        except Exception:  # noqa: BLE001
            log.exception("refresh of feed %s failed", feed_id)
            stats = {"error": "internal error"}
        finally:
            with self.in_flight_lock:
                self.in_flight.discard(feed_id)
                done = not self.in_flight
                for k in ("new", "review", "queued"):
                    self.round_stats[k] += int(stats.get(k) or 0)
                self.round_stats["errors"] += int(bool(stats.get("error")))
                self.round_stats["feeds"] += 1
            if done:
                GLib.idle_add(self._round_finished)
            self._status_changed()
            self.downloads.wake()

    def _round_finished(self) -> bool:
        stats = dict(self.round_stats)
        log.info("refresh finished: %s", stats)
        self._signal("RefreshFinished", "(s)", (json.dumps(stats),))
        if stats["review"] and self.notifier and self.config.get("general", "notify_new_review"):
            pending = self.db.scalar("SELECT count(*) FROM items WHERE state = 'pending_review'")
            self.review_notification = self.notifier.notify(
                f"{stats['review']} new video{'s' if stats['review'] != 1 else ''} to review",
                f"{pending} waiting in Review", lambda: open_gui("review"), replaces=self.review_notification)
        return GLib.SOURCE_REMOVE

    def _check_failing_feeds(self) -> None:
        if not self.notifier or not self.config.get("general", "notify_feed_failing"):
            return
        cutoff = time.time() - FAILING_NOTIFY_AFTER
        rows = self.db.query(
            "SELECT id, coalesce(alt_name, title) AS name, last_error FROM feeds WHERE consecutive_failures > 0 "
            "AND failing_notified = 0 AND coalesce(last_success_at, created_at) < ?", (cutoff,))
        for r in rows:
            self.notifier.notify(f"Feed failing: {r['name']}", f"No successful refresh for over a day ({r['last_error']})",
                                 lambda: open_gui())
            self.db.execute("UPDATE feeds SET failing_notified = 1 WHERE id = ?", (r["id"],))

    def _maintenance(self) -> None:
        try:
            self.service.check_local_files()
            self.service.apply_retention()
            last = json.loads(self.db.get_meta("selftest") or "{}")
            if time.time() - float(last.get("at") or 0) > MAINTENANCE_SECONDS:
                self.dbus_SelfTest()
                self._status_changed()
        except Exception:  # noqa: BLE001
            log.exception("maintenance failed")

    def _host_blocked(self, host: str, block: dict[str, Any]) -> None:
        if not self.notifier:
            return
        if block.get("kind"):  # called again once the diagnosis is in
            if block["kind"] not in ("outdated", "nightly", "broken"):
                return
            summary = {"outdated": "yt-dlp is out of date", "nightly": "yt-dlp needs the nightly build",
                       "broken": "yt-dlp is broken by a YouTube change"}[block["kind"]]
            body = block.get("diagnosis") or ""
        elif block.get("level") == 1:  # once per episode, not on every doubling
            when = time.strftime("%H:%M", time.localtime(block["until"]))
            summary, body = f"{host} is blocking downloads", f"Pausing downloads from {host} until {when}; other sites carry on."
        else:
            return

        def show() -> bool:
            self.notifier.notify(summary, body, lambda: open_gui("downloads"))
            return GLib.SOURCE_REMOVE
        GLib.idle_add(show)

    def _check_upcoming(self) -> None:
        if "youtube.com" in self.downloads.active_blocks() or not self.checking_upcoming.acquire(blocking=False):
            return
        try:
            with self.service.ytdlp.over(self.downloads._ip_for("youtube.com")):
                self.service.check_upcoming()
        except Exception:  # noqa: BLE001
            log.exception("looking up stream start times failed")
        finally:
            self.checking_upcoming.release()

    def _check_ytdlp(self, force: bool = False) -> dict[str, Any]:
        """Is a newer yt-dlp out? Tell the user once per new stable release."""
        try:
            latest = self.service.ytdlp_latest(max_age=0 if force else VERSION_CHECK_SECONDS)
            upd = self.service.ytdlp_update_status(latest)
        except Exception:  # noqa: BLE001
            log.exception("yt-dlp version check failed")
            return {"status": "unknown"}
        if upd["status"] == "outdated" and self.db.get_meta("ytdlp_notified") != upd["stable"]:
            self.db.set_meta("ytdlp_notified", upd["stable"])
            if self.notifier:
                body = (f"{upd['stable']} is out (you have {self.service.ytdlp_version()}). YouTube changes often "
                        f"break older versions. Update with: {upd['install']['stable']}")
                GLib.idle_add(lambda: self.notifier.notify("yt-dlp update available", body,
                                                           lambda: open_gui()) and False)
        GLib.idle_add(lambda: self._status_changed() and False)
        return upd

    def _download_finished(self, item_id: int, ok: bool, error: str) -> None:
        self._signal("DownloadFinished", "(xbs)", (item_id, ok, error or ""))
        if ok and self.notifier and self.config.get("general", "notify_downloaded"):
            item = self.db.item(item_id)
            if item and item["local_path"]:
                path = item["local_path"]
                title = item["title"]

                def show() -> bool:
                    self.notifier.notify("Downloaded", title, lambda: play(path, self.config))
                    return GLib.SOURCE_REMOVE
                GLib.idle_add(show)

    # ================================================== network and sleep
    def _on_network_changed(self, _monitor: Any, available: bool) -> None:
        if available:
            GLib.timeout_add_seconds(5, self._tick_once)
        self.downloads.wake()
        self._status_changed()

    def _watch_sleep(self) -> None:
        """Refresh overdue feeds after resume (systemd-logind PrepareForSleep)."""
        try:
            system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error:
            return

        def on_sleep(_c, _s, _p, _i, _sig, params) -> None:
            going_to_sleep = params.unpack()[0]
            if not going_to_sleep:
                log.info("resumed from sleep; checking feeds")
                GLib.timeout_add_seconds(10, self._tick_once)

        system.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager", "PrepareForSleep",
                                "/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE, on_sleep)
        self._system_bus = system


def _error(invocation: Gio.DBusMethodInvocation, message: str) -> bool:
    invocation.return_dbus_error(ERROR_NAME, message)
    return GLib.SOURCE_REMOVE


def play(path: str, config: Config) -> None:
    player = config.get("general", "player")
    try:
        argv = player_argv(player, path) if player else ["xdg-open", path]
        subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL)
    except (OSError, ValueError):  # ValueError: an unclosed quote in the setting
        log.warning("could not start player %s", player or "xdg-open")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rssa-daemon", description="RSS-automated background service")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    return Daemon().run()


if __name__ == "__main__":
    sys.exit(main())
