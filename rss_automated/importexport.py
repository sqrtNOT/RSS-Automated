"""OPML, YouTube Takeout, Claws Mail and yt-dlp archive import/export (spec 8.4)."""

from __future__ import annotations

import csv
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from . import feeds
from .canonical import key_from_archive_line
from .service import Service

RSSA_NS = "https://github.com/sqrtnot/RSS-automated/ns"


def _safe_xml(path: Path) -> ET.Element:
    data = path.read_bytes()
    if b"<!ENTITY" in data.upper():
        raise ValueError("refusing XML with entity declarations")
    return ET.fromstring(data)


def import_opml(service: Service, path: Path, default_policy: str | None = None) -> dict[str, int]:
    root = _safe_xml(path)
    added = skipped = 0
    body = root.find("body")
    if body is None:
        raise ValueError("not an OPML file")

    def walk(node: ET.Element, folder: str | None) -> None:
        nonlocal added, skipped
        for o in node.findall("outline"):
            url = o.get("xmlUrl")
            if not url:
                walk(o, o.get("title") or o.get("text") or folder)
                continue
            if service.db.feed_by_url(url):
                skipped += 1
                continue
            policy = o.get(f"{{{RSSA_NS}}}policy") or default_policy
            tags = [t for t in (o.get("category") or "").replace(",", "/").split("/") if t]
            title = o.get("title") or o.get("text") or ""
            service.add_feed_direct(url, title, policy=policy, folder=folder,
                                    alt_name=o.get(f"{{{RSSA_NS}}}alt_name"), tags=tags)
            added += 1

    walk(body, None)
    return {"added": added, "skipped": skipped}


def export_opml(service: Service, path: Path) -> int:
    ET.register_namespace("rssa", RSSA_NS)
    root = ET.Element("opml", version="2.0")
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = "RSS-automated subscriptions"
    ET.SubElement(head, "dateCreated").text = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
    body = ET.SubElement(root, "body")
    folders = {f["id"]: f["name"] for f in service.db.folders()}
    folder_nodes: dict[int, ET.Element] = {}
    feeds_ = service.db.feeds()
    for f in feeds_:
        parent = body
        if f["folder_id"] in folders:
            if f["folder_id"] not in folder_nodes:
                name = folders[f["folder_id"]]
                folder_nodes[f["folder_id"]] = ET.SubElement(body, "outline", text=name, title=name)
            parent = folder_nodes[f["folder_id"]]
        attrs = {"type": "rss", "text": f["alt_name"] or f["title"], "title": f["title"], "xmlUrl": f["url"],
                 f"{{{RSSA_NS}}}policy": f["policy"]}
        if f["site_url"]:
            attrs["htmlUrl"] = f["site_url"]
        if f["alt_name"]:
            attrs[f"{{{RSSA_NS}}}alt_name"] = f["alt_name"]
        if f["tags"]:
            attrs["category"] = ",".join(f["tags"])
        ET.SubElement(parent, "outline", attrs)
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
    return len(feeds_)


def import_takeout(service: Service, path: Path, default_policy: str = "manual") -> dict[str, int]:
    """Google Takeout `subscriptions.csv` (Channel Id, Channel Url, Channel Title)."""
    added = skipped = 0
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.reader(fh):
            if not row or not row[0].startswith("UC"):
                continue  # header or blank
            channel_id = row[0].strip()
            title = row[2].strip() if len(row) > 2 else ""
            url = feeds.youtube_channel_feed(channel_id)
            if service.db.feed_by_url(url) or service.db.feed_by_url(feeds.youtube_no_shorts_feed(channel_id)):
                skipped += 1
                continue
            service.add_feed_direct(url, title, policy=default_policy)
            added += 1
    return {"added": added, "skipped": skipped}


def import_claws(service: Service, path: Path, default_policy: str | None = None) -> dict[str, int]:
    """Claws Mail RSSyl folderlist.xml: the folder path becomes tags, as upstream's rssyl_parser.py did."""
    root = _safe_xml(path)
    added = skipped = 0
    for folder in root.iter("folder"):
        if folder.get("type") != "rssyl":
            continue
        for item in folder.iter("folderitem"):
            uri = item.get("uri")
            if not uri:
                continue  # a folder, not a feed
            if service.db.feed_by_url(uri):
                skipped += 1
                continue
            name = item.get("name") or ""
            title = item.get("official_title") or name
            # ignore the root item and the feed's own name for tagging
            tags = [t for t in (item.get("path") or "").split("/")[1:-1] if t]
            service.add_feed_direct(uri, title, policy=default_policy,
                                    alt_name=name if name and name != title else None, tags=tags)
            added += 1
    return {"added": added, "skipped": skipped}


def import_archive(service: Service, path: Path) -> dict[str, int]:
    """Mark ids from an existing yt-dlp --download-archive as already downloaded."""
    added = known = 0
    now = time.time()
    with service.db.tx() as c:
        for line in path.read_text(errors="replace").splitlines():
            keys = key_from_archive_line(line)
            if not keys:
                continue
            row = None
            for k in keys:
                row = c.execute("SELECT item_id FROM item_keys WHERE key = ?", (k,)).fetchone()
                if row:
                    break
            if row:
                c.execute("UPDATE items SET state = 'downloaded', note = 'Downloaded outside the app (archive import)' "
                          "WHERE id = ? AND state IN ('new', 'pending_review', 'queued', 'failed')", (row["item_id"],))
                for k in keys:
                    c.execute("INSERT OR IGNORE INTO item_keys (key, item_id) VALUES (?, ?)", (k, row["item_id"]))
                known += 1
                continue
            extractor, vid = line.split(None, 1)
            vid = vid.strip()
            url = f"https://www.youtube.com/watch?v={vid}" if extractor.lower() == "youtube" else f"{extractor}:{vid}"
            item_id = c.execute(
                "INSERT INTO items (canonical_key, canonical_url, title, state, read, first_seen_at, note) "
                "VALUES (?,?,?,?,?,?,?)",
                (keys[0], url, f"{extractor} {vid}", "downloaded", 1, now, "Downloaded outside the app (archive import)"),
            ).lastrowid
            for k in keys:
                c.execute("INSERT OR IGNORE INTO item_keys (key, item_id) VALUES (?, ?)", (k, item_id))
            added += 1
    # Merge into the app's own archive so yt-dlp skips them too.
    from . import paths
    own = paths.archive_file()
    own.parent.mkdir(parents=True, exist_ok=True)
    existing = set(own.read_text().splitlines()) if own.exists() else set()
    new_lines = [ln.strip() for ln in path.read_text(errors="replace").splitlines()
                 if ln.strip() and ln.strip() not in existing]
    if new_lines:
        with open(own, "a") as fh:
            fh.write("\n".join(new_lines) + "\n")
    service.emit("items_changed", [])
    return {"added": added, "skipped": known}


IMPORTERS = {"opml": import_opml, "takeout": import_takeout, "claws": import_claws, "archive": import_archive}


def run_import(service: Service, kind: str, path: str, options: dict[str, Any] | None = None) -> dict[str, int]:
    if kind not in IMPORTERS:
        raise ValueError(f"unknown import kind {kind!r}")
    p = Path(path).expanduser()
    if kind == "archive":
        return import_archive(service, p)
    policy = (options or {}).get("policy")
    if kind == "takeout":
        return import_takeout(service, p, policy or "manual")
    return IMPORTERS[kind](service, p, policy)
