"""rssa: command-line client for the daemon (spec 4.1)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import db as dbm
from . import paths
from .dbus_api import Client, DaemonError


def _age(ts: float | None) -> str:
    if not ts:
        return "-"
    d = time.time() - ts
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if abs(d) >= size:
            return f"{int(d // size)}{unit}"
    return "now"


def _read_db() -> dbm.Database:
    return dbm.Database(paths.db_file(), readonly=True)


def cmd_add(c: Client, a: argparse.Namespace) -> None:
    preview = c.call("PreviewFeed", a.url)
    if preview.get("existing_feed_id"):
        sys.exit(f"Already subscribed (feed {preview['existing_feed_id']})")
    opts: dict[str, Any] = {"resolved": preview, "policy": a.policy}
    if a.no_shorts:
        if "no_shorts" not in preview["variants"]:
            sys.exit("--no-shorts only works for YouTube channels")
        opts["variant"] = "no_shorts"
    for key in ("folder", "alt_name"):
        if getattr(a, key):
            opts[key] = getattr(a, key)
    if a.tag:
        opts["tags"] = a.tag
    if a.download_latest:
        opts["download_latest"] = a.download_latest
    feed_id = c.call("AddFeed", a.url, json.dumps(opts))
    print(f"Subscribed to {preview['title']} (feed {feed_id}, {a.policy})")


def cmd_feeds(_c: Client | None, a: argparse.Namespace) -> None:
    d = _read_db()
    counts = d.counts()["feeds"]
    rows = d.feeds()
    if a.json:
        print(json.dumps(rows, indent=2, default=str))
        return
    for f in rows:
        warn = " ⚠ " + (f["last_error"] or "") if f["consecutive_failures"] else ""
        print(f"{f['id']:>4}  {f['policy']:<9} {counts.get(f['id'], 0):>4} unread  "
              f"{(f['alt_name'] or f['title'])[:50]:<50}  next {_until(f['next_fetch_at'])}{warn}")


def _until(ts: float | None) -> str:
    if not ts:
        return "-"
    d = ts - time.time()
    if d <= 0:
        return "due"
    return "in " + ("%dh" % (d // 3600) if d >= 3600 else "%dm" % max(1, d // 60))


def cmd_list(_c: Client | None, a: argparse.Namespace) -> None:
    d = _read_db()
    rows = dbm.list_items(d, a.view, feed_id=a.feed, search=a.search or "", limit=a.limit)
    if a.json:
        print(json.dumps(rows, indent=2, default=str))
        return
    for r in rows:
        state = r["state"]
        if state == "waiting" and r.get("live_status") == "is_upcoming" and r.get("next_attempt_at"):
            state = f"dl {_until(r['next_attempt_at'])}"  # a scheduled stream: when it downloads
        starts = r.get("starts_at") if r["media_kind"] == "upcoming" else None
        age = _until(starts) if starts and starts > time.time() else _age(r["published_at"])
        print(f"{r['id']:>6}  {state:<14} {age:>6}  {(r['feed_name'] or '')[:20]:<20}  {r['title'][:70]}")


def cmd_refresh(c: Client, a: argparse.Namespace) -> None:
    c.call("Refresh", a.feed or [])
    print("Refresh started" + (f" for {len(a.feed)} feed(s)" if a.feed else " for all feeds"))


def _item_action(action: str):
    def run(c: Client, a: argparse.Namespace) -> None:
        args: dict[str, Any] = {}
        if getattr(a, "profile", None):
            prof = _read_db().profile_by_name(a.profile)
            if not prof:
                sys.exit(f"No profile named {a.profile!r}")
            args["profile_id"] = prof["id"]
        if getattr(a, "all_failed", False):
            if action == "dismiss":
                n = c.call("DismissAllFailed")
                print(f"dismiss: {n} failed item(s) cleared")
            else:
                n = c.call("RetryAllFailed")
                print(f"retry: {n} failed item(s) queued again")
            return
        if not a.items:
            sys.exit("Give item ids" + (" or --all-failed" if action in ("retry", "dismiss") else ""))
        c.call("SetItemState", a.items, action, json.dumps(args))
        print(f"{action}: {len(a.items)} item(s)")
    return run


def cmd_status(c: Client, a: argparse.Namespace) -> None:
    s = c.call("GetStatus")
    if a.json:
        print(json.dumps(s, indent=2))
        return
    d = _read_db()
    counts = d.counts()
    dl = s["downloads"]
    env = s["environment"]
    print(f"rssa-daemon {s['version']}")
    print(f"  feeds: {len(d.feeds())}, next refresh {_until(s['next_refresh'])}"
          + (f", refreshing {len(s['refreshing'])}" if s["refreshing"] else ""))
    print(f"  review: {counts['pending_review']}  queued: {dl['queued']}  "
          f"waiting: {dl['waiting']}  downloaded: {counts['downloaded']}  failed: {counts['failed']}"
          + (f"  needs sign-in: {counts['needs_auth']}" if counts.get("needs_auth") else ""))
    for item_id, (pct, speed, eta) in dl["progress"].items():
        it = d.item(int(item_id))
        print(f"  ⬇ {pct:5.1f}% {speed:>11} ETA {eta:<8} {it['title'][:60] if it else item_id}")
    if dl["paused"] or dl["blocked"]:
        print(f"  downloads: {dl['blocked'] or 'paused'}")
    for host, b in (dl.get("host_blocks") or {}).items():
        print(f"  ⛔ {host} is blocking downloads; resuming {_until(b['until'])}"
              + (f"\n     {b['diagnosis']}" if b.get("diagnosis") else ""))
    upd = env.get("ytdlp_update") or {}
    note = {"outdated": f"  ⚠ OUT OF DATE: {upd.get('stable')} is out; run: {(upd.get('install') or {}).get('stable')}",
            "nightly": f" (newest stable; nightly {upd.get('nightly')} is newer)",
            "current": " (up to date)"}.get(upd.get("status"), "")
    print(f"  yt-dlp {env['ytdlp_version'] or 'NOT FOUND'}" + note
          + ("" if env["ffmpeg"] else "  ⚠ ffmpeg not found"))
    print(f"  library: {s['download_root']}")


def cmd_queue(c: Client, a: argparse.Namespace) -> None:
    if a.action in ("top", "bottom", "up", "down", "move", "cancel") and not a.item:
        sys.exit(f"rssa queue {a.action} needs an item id (see `rssa list downloads`)")
    if a.action == "move":
        c.call("MoveInQueue", a.item, a.before or 0)
    else:
        c.call("QueueControl", a.action, a.item or 0)


def cmd_import(c: Client, a: argparse.Namespace) -> None:
    opts = {"policy": a.policy} if a.policy else {}
    res = c.call("Import", a.kind, str(Path(a.path).expanduser().resolve()), json.dumps(opts))
    print(f"Imported {res['added']}, skipped {res['skipped']} already present")


def cmd_export(c: Client, a: argparse.Namespace) -> None:
    n = c.call("Export", "opml", str(Path(a.path).expanduser().resolve()))
    print(f"Exported {n} feeds to {a.path}")


def cmd_backfill(c: Client, a: argparse.Namespace) -> None:
    res = c.call("Backfill", a.feed)
    print(f"Found {res['new']} missed item(s): {res['queued']} queued, {res['review']} for review")


def cmd_set_policy(c: Client, a: argparse.Namespace) -> None:
    c.call("UpdateFeed", a.feed, json.dumps({"policy": a.policy}))
    print(f"Feed {a.feed} is now {a.policy}")


def cmd_show(c: Client, a: argparse.Namespace) -> None:
    from . import feeds as feedsmod, policy as pol
    feed = _read_db().feed(a.feed)
    if not feed:
        sys.exit(f"No feed {a.feed}")
    name = feed["alt_name"] or feed["title"]
    if not a.types:
        print(f"{name} shows: {', '.join(sorted(pol.shown_types(feed['filters']))) or 'nothing'}")
        return
    if not feedsmod.youtube_channel_id(feed):
        sys.exit("Showing or hiding videos, Shorts and live streams only works for YouTube channels")
    filters = dict(feed["filters"])
    types = [t.rstrip("s") if t != "all" else t for t in a.types]  # "shorts" -> "short"
    if "all" in types:
        filters.pop("show", None)
    else:
        bad = [t for t in types if t not in pol.CONTENT_TYPES]
        if bad:
            sys.exit(f"Unknown type(s): {', '.join(bad)}. Use video, short, live or all")
        filters["show"] = sorted(set(types))
    c.call("UpdateFeed", a.feed, json.dumps({"filters": filters}))
    print(f"{name} now shows: {', '.join(sorted(pol.shown_types(filters))) or 'nothing'}")


def cmd_remove(c: Client, a: argparse.Namespace) -> None:
    c.call("RemoveFeed", a.feed)
    print(f"Unsubscribed feed {a.feed}")


def cmd_selftest(c: Client, _a: argparse.Namespace) -> None:
    r = c.call("SelfTest")
    print(("✓ " if r["ok"] else "✗ ") + r["message"])
    if not r["ok"]:
        sys.exit(1)


def cmd_ytdlp(c: Client, a: argparse.Namespace) -> None:
    if a.action == "check":
        upd = c.call("CheckYtDlp")
        inst = upd.get("install") or {}
        print(f"stable: {upd.get('stable') or '?'}  nightly: {upd.get('nightly') or '?'}  status: {upd.get('status')}")
        if upd.get("status") in ("outdated", "nightly"):
            ch = "stable" if upd["status"] == "outdated" else "nightly"
            print(f"update with: rssa ytdlp update{' --nightly' if ch == 'nightly' else ''}"
                  if inst.get("self_update") else f"update with: {inst.get(ch)}")
    else:
        print(c.call("UpdateYtDlp", "nightly" if a.nightly else "stable"))


def cmd_config(c: Client, a: argparse.Namespace) -> None:
    from .config import Config
    cfg = Config()
    if not a.key:
        for section, values in cfg.data.items():
            for k, v in values.items():
                print(f"{section}.{k} = {json.dumps(v)}")
        return
    section, _, key = a.key.partition(".")
    if a.value is None:
        print(json.dumps(cfg.get(section, key)))
        return
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        value = a.value  # bare strings don't need quotes
    c.call("SetConfig", section, key, json.dumps(value))
    print(f"{a.key} = {json.dumps(value)}")


def cmd_stop(c: Client, _a: argparse.Namespace) -> None:
    c.call("Quit")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rssa", description="RSS-automated command-line client")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("add", help="subscribe to a feed, YouTube channel, playlist or site")
    s.add_argument("url")
    s.add_argument("-p", "--policy", choices=dbm.POLICIES, default="manual")
    s.add_argument("--no-shorts", action="store_true", help="YouTube: subscribe to uploads without Shorts")
    s.add_argument("--folder")
    s.add_argument("--alt-name")
    s.add_argument("-t", "--tag", action="append")
    s.add_argument("--download-latest", type=int, default=0, metavar="N")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("feeds", help="list subscriptions")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_feeds, offline=True)

    s = sub.add_parser("list", help="list items")
    s.add_argument("view", nargs="?", default="review",
                   choices=["review", "downloads", "downloaded", "failed", "all", "feed"])
    s.add_argument("--feed", type=int)
    s.add_argument("-s", "--search")
    s.add_argument("-n", "--limit", type=int, default=50)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list, offline=True)

    s = sub.add_parser("refresh", help="refresh all feeds, or the given feed ids")
    s.add_argument("feed", nargs="*", type=int)
    s.set_defaults(func=cmd_refresh)

    for name, action, helptext in [
        ("download", "download", "download items now"),
        ("record", "record", "record live streams now, from the start, instead of waiting for the recording"), ("dismiss", "dismiss", "dismiss items from Review or Failed"),
        ("retry", "retry", "retry failed items"), ("read", "read", "mark read"), ("watched", "watched", "mark watched"),
        ("cancel", "cancel", "cancel downloads"), ("delete-local", "delete_local", "move downloaded files to the trash"),
    ]:
        s = sub.add_parser(name, help=helptext)
        s.add_argument("items", nargs="*" if action in ("retry", "dismiss") else "+", type=int)
        if action in ("retry", "dismiss"):
            s.add_argument("--all-failed", action="store_true",
                           help=f"{action} everything in Failed (and Needs sign-in)")
        if action == "download":
            s.add_argument("--profile")
        s.set_defaults(func=_item_action(action))

    s = sub.add_parser("status", help="daemon, queue and environment status")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("queue", help="pause/resume downloads, reorder the queue (`rssa list downloads` shows the order)",
                       description="top/bottom/up/down ID moves an item; `move ID --before ID2` puts it before another "
                                   "(no --before = the end); unblock lifts a site's block cooldown now.")
    s.add_argument("action", choices=["pause", "resume", "top", "bottom", "up", "down", "move", "cancel", "unblock"])
    s.add_argument("item", nargs="?", type=int)
    s.add_argument("--before", type=int)
    s.set_defaults(func=cmd_queue)

    s = sub.add_parser("import", help="import subscriptions or a yt-dlp archive")
    s.add_argument("kind", choices=["opml", "takeout", "claws", "archive"])
    s.add_argument("path")
    s.add_argument("-p", "--policy", choices=dbm.POLICIES)
    s.set_defaults(func=cmd_import)

    s = sub.add_parser("export", help="export subscriptions as OPML")
    s.add_argument("path")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("backfill", help="look for videos a YouTube feed missed")
    s.add_argument("feed", type=int)
    s.set_defaults(func=cmd_backfill)

    s = sub.add_parser("policy", help="change a feed's download policy")
    s.add_argument("feed", type=int)
    s.add_argument("policy", choices=dbm.POLICIES)
    s.set_defaults(func=cmd_set_policy)

    s = sub.add_parser("show", help="YouTube channel: which uploads to show (video, short, live, or all)",
                       description="`rssa show 12 video` hides Shorts and live streams from channel 12; "
                                   "`rssa show 12 all` shows everything again; no types prints the current setting.")
    s.add_argument("feed", type=int)
    s.add_argument("types", nargs="*")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("remove", help="unsubscribe")
    s.add_argument("feed", type=int)
    s.set_defaults(func=cmd_remove)

    sub.add_parser("selftest", help="check yt-dlp can fetch metadata and media from YouTube").set_defaults(func=cmd_selftest)

    s = sub.add_parser("ytdlp", help="check for a newer yt-dlp (stable and nightly), or update it")
    s.add_argument("action", choices=["check", "update"])
    s.add_argument("--nightly", action="store_true", help="update to the nightly build")
    s.set_defaults(func=cmd_ytdlp)
    s = sub.add_parser("config", help="show or change a global setting, e.g. rssa config downloads.max_parallel 3")
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s.set_defaults(func=cmd_config)

    sub.add_parser("stop", help="stop the background service").set_defaults(func=cmd_stop)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if getattr(args, "offline", False):
            if not paths.db_file().exists():
                sys.exit("No database yet; add a feed first.")
            args.func(None, args)
        else:
            args.func(Client(), args)
    except DaemonError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
