"""Item rows, thumbnails and small formatting helpers."""

from __future__ import annotations

import hashlib
import html
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from gi.repository import Gdk, GLib, Gtk, Pango

from .. import USER_AGENT, paths
from .zoom import Zoom

STATE_LABELS = {
    "new": ("", ""),
    "pending_review": ("Review", "review"),
    "dismissed": ("Dismissed", "dim"),
    "queued": ("Queued", "dim"),
    "waiting": ("Waiting", "warning"),
    "downloading": ("Downloading", "accent"),
    "downloaded": ("✓ Downloaded", "success"),
    "failed": ("⚠ Failed", "error"),
    "needs_auth": ("🔒 Needs sign-in", "warning"),
    "deleted_local": ("File deleted", "dim"),
}

TYPE_LABELS = {"video": "Video", "short": "Short", "live": "Livestream"}


def type_label(item: dict[str, Any]) -> str:
    """What an item is, for the line under its title: Video / Short / Livestream / Upcoming / Audio."""
    kind = item.get("media_kind") or ""
    if kind == "upcoming":
        return "Upcoming"
    if kind == "live":  # live right now, per yt-dlp
        return "Livestream"
    if item.get("content_type") in TYPE_LABELS:
        return TYPE_LABELS[item["content_type"]]
    if kind == "short":
        return "Short"
    if kind == "video" and not (item.get("canonical_key") or "").startswith("youtube:"):
        return "Video"
    # A YouTube upload not classified yet could be any of the three: say nothing rather than guess.
    return "Audio" if kind == "audio" else ""


def ago(ts: float | None) -> str:
    if not ts:
        return ""
    d = time.time() - ts
    if d < 0:
        return "soon"
    for unit, size in (("y", 365 * 86400), ("mo", 30 * 86400), ("d", 86400), ("h", 3600), ("m", 60)):
        if d >= size:
            return f"{int(d // size)}{unit} ago"
    return "just now"


def until(ts: float | None) -> str:
    if not ts:
        return ""
    d = ts - time.time()
    if d <= 0:
        return "now"
    if d < 3600:
        return f"in {max(1, int(d // 60))} min"
    if d < 86400:
        n = int(d // 3600)
        return f"in {n} hour{'s' if n != 1 else ''}"
    n = int(d // 86400)
    return f"in {n} day{'s' if n != 1 else ''}"


def countdown(ts: float, now: float | None = None) -> str:
    """A ticking time left: '9:41:05', or '2d 03:41:05' past a day."""
    left = int(ts - (now if now is not None else time.time()))
    if left <= 0:
        return "now"
    days, rest = divmod(left, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    clock = f"{h}:{m:02d}:{s:02d}" if not days else f"{days}d {h:02d}:{m:02d}:{s:02d}"
    return clock


def scheduled_at(item: dict[str, Any]) -> float | None:
    """When a scheduled stream or premiere downloads, if this item is one."""
    if item.get("state") == "waiting" and item.get("live_status") == "is_upcoming" and item.get("next_attempt_at"):
        return item["next_attempt_at"]
    return None


def when_text(item: dict[str, Any], now: float | None = None) -> str:
    """The time in the line under a title: how long ago it came out, or when it starts."""
    now = now if now is not None else time.time()
    start, published = item.get("starts_at"), item.get("published_at") or item.get("first_seen_at")
    if item.get("media_kind") != "upcoming":
        return ago(start if start and start <= now else published)
    if scheduled_at(item):
        return ""  # its label counts down already
    if not start:
        return f"announced {ago(published)}" if published else ""
    if start > now:
        return f"starts in {countdown(start, now)}"
    return "starting soon" if now - start < 6 * 3600 else f"was due {ago(start)}"


def duration(seconds: int | None) -> str:
    if not seconds:
        return ""
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def size(n: int | None) -> str:
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


URL_RE = re.compile(r"https?://[^\s<>\"]+")


def linkify(text: str) -> str:
    """Plain text -> Pango markup with clickable links. Nothing from the feed is treated as markup."""
    out, pos = [], 0
    for m in URL_RE.finditer(text):
        out.append(html.escape(text[pos:m.start()], quote=False))
        url = m.group(0).rstrip(".,);]")
        out.append(f'<a href="{html.escape(url)}">{html.escape(url, quote=False)}</a>')
        pos = m.start() + len(url)
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out)


class Thumbnails:
    """Downloads thumbnails into the cache dir off the main thread."""

    MAX_BYTES = 3 * 1024 * 1024

    def __init__(self) -> None:
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="thumbs")
        self.dir = paths.thumbs_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.textures: dict[str, Gdk.Texture] = {}
        self.pending: dict[str, list[Callable[[Gdk.Texture], None]]] = {}
        self.lock = threading.Lock()

    def path_for(self, url: str) -> Path:
        return self.dir / (hashlib.sha1(url.encode()).hexdigest() + ".img")

    def get(self, url: str | None, callback: Callable[[Gdk.Texture], None]) -> None:
        if not url or urlsplit(url).scheme not in ("http", "https"):
            return
        if url in self.textures:
            callback(self.textures[url])
            return
        with self.lock:
            if url in self.pending:
                self.pending[url].append(callback)
                return
            self.pending[url] = [callback]
        self.pool.submit(self._load, url)

    def _load(self, url: str) -> None:
        path = self.path_for(url)
        try:
            if not path.exists():
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = resp.read(self.MAX_BYTES + 1)
                if len(data) > self.MAX_BYTES:
                    raise ValueError("thumbnail too large")
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
            # Decode here, not on the UI thread, where a screenful of thumbnails stalls clicks.
            texture = Gdk.Texture.new_from_filename(str(path))
        except Exception:  # noqa: BLE001 - a missing thumbnail is cosmetic
            with self.lock:
                self.pending.pop(url, None)
            return
        GLib.idle_add(self._deliver, url, texture)

    def _deliver(self, url: str, texture: Gdk.Texture) -> bool:
        with self.lock:
            callbacks = self.pending.pop(url, [])
        self.textures[url] = texture
        for cb in callbacks:
            cb(texture)
        return GLib.SOURCE_REMOVE


class SizedPicture(Gtk.Picture):
    """A Picture that asks for a fixed width and keeps 16:9, instead of the image's own size."""

    def __init__(self, width: int, shrink: bool = False, **kwargs: Any):
        super().__init__(content_fit=Gtk.ContentFit.COVER, can_shrink=True, **kwargs)
        self.base_width = width
        self.shrink = shrink

    @property
    def width(self) -> int:
        return round(self.base_width * Zoom.factor)

    def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            return (0 if self.shrink else self.width), self.width, -1, -1
        # Only the shrinkable (detail) picture follows the offered width; row thumbnails stay fixed.
        w = min(for_size, self.width) if (self.shrink and for_size > 0) else self.width
        h = round(w * 9 / 16)
        return h, h, -1, -1


REPEAT_CLICK_S = 2.0


class ItemRow(Gtk.ListBoxRow):
    """One row in the item list."""

    def __init__(self, item: dict[str, Any], thumbs: Thumbnails,
                 on_action: Callable[[list[int], str], None]):
        super().__init__()
        self.item_id: int = item["id"]
        self.item: dict[str, Any] = item
        self.on_action = on_action
        self.add_css_class("item-row")
        self.reorderable = False
        self._buttons_key: tuple | None = None
        self.countdown_to: float | None = None
        self._sent: tuple[int, str, float] = (0, "", 0.0)  # the last action clicked: item, action, when

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        self.set_child(box)

        frame = Gtk.Frame(css_classes=["thumb"])
        self.picture = SizedPicture(128)
        frame.set_child(self.picture)
        self.duration_label = Gtk.Label(css_classes=["duration-badge"], halign=Gtk.Align.END, valign=Gtk.Align.END,
                                        visible=False)
        overlay = Gtk.Overlay(child=frame, valign=Gtk.Align.CENTER)
        overlay.add_overlay(self.duration_label)
        box.append(overlay)
        self.thumb_url = None

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True, valign=Gtk.Align.CENTER)
        self.title = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, lines=2,
                               ellipsize=Pango.EllipsizeMode.END)
        self.subtitle = Gtk.Label(xalign=0, css_classes=["dim-label", "caption"], ellipsize=Pango.EllipsizeMode.END)
        chips = Gtk.Box(spacing=6)
        self.state_chip = Gtk.Label(css_classes=["chip"])
        chips.append(self.state_chip)
        self.progress = Gtk.ProgressBar(visible=False, show_text=False, valign=Gtk.Align.CENTER, hexpand=True)
        chips.append(self.progress)
        text.append(self.title)
        text.append(self.subtitle)
        text.append(chips)
        box.append(text)

        self.buttons = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        box.append(self.buttons)
        self.thumbs = thumbs
        self.update(item)

    def _button(self, icon: str, tooltip: str, action: str, *classes: str) -> Gtk.Button:
        b = Gtk.Button(icon_name=icon, tooltip_text=tooltip, css_classes=["flat", "circular", *classes],
                       valign=Gtk.Align.CENTER)
        b.connect("clicked", self._on_button, action)
        return b

    def _on_button(self, _b: Gtk.Button, action: str) -> None:
        # Never make the buttons insensitive here to block a second click: GTK then moves the
        # pointer off them, and with the mouse held still the next click goes to the list.
        if action not in ("play", "delete_local"):
            now = time.monotonic()
            if self._sent[:2] == (self.item_id, action) and now - self._sent[2] < REPEAT_CLICK_S:
                return  # a double click on the same item; the first one is on its way
            self._sent = (self.item_id, action, now)
        self.on_action([self.item_id], action)

    def update(self, item: dict[str, Any]) -> None:
        """Show this item. It may be a different item than before: lists reuse rows."""
        self.item = item
        self.item_id = item["id"]
        title = html.escape(item["title"] or item["canonical_url"])
        self.title.set_markup(title if item["read"] else f"<b>{title}</b>")
        self._show_subtitle()
        label, cls = STATE_LABELS.get(item["state"], (item["state"], ""))
        self.countdown_to = scheduled_at(item)
        if self.countdown_to:
            label = self._countdown_text()
        self.state_chip.set_text(label)
        self.state_chip.set_visible(bool(label))
        self.state_chip.set_css_classes(["chip", cls] if cls else ["chip"])
        d = duration(item.get("duration_s"))
        self.duration_label.set_text(d)
        self.duration_label.set_visible(bool(d))
        self.progress.set_visible(item["state"] == "downloading")
        if item.get("thumbnail_url") != self.thumb_url:
            self.thumb_url = item.get("thumbnail_url")
            self.picture.set_paintable(None)
            url = self.thumb_url
            # The row may show another item by the time a slow thumbnail arrives.
            self.thumbs.get(url, lambda texture: url == self.thumb_url and self._set_thumb(texture))

        # Rebuild the buttons only when they change: replacing a button between a click's press
        # and release (a reload lands every time the daemon reports a change) loses the click.
        key = (item["state"], item.get("live_status"), bool(item.get("local_path")), self.reorderable)
        if key == self._buttons_key:
            return
        self._buttons_key = key
        while (child := self.buttons.get_first_child()) is not None:
            self.buttons.remove(child)
        state = item["state"]
        if state in ("pending_review", "new", "failed", "deleted_local", "dismissed", "needs_auth"):
            retry = state in ("failed", "needs_auth")
            self.buttons.append(self._button("view-refresh-symbolic" if retry else "folder-download-symbolic",
                                             "Retry (d)" if retry else "Download (d)", "download"))
        if state in ("pending_review", "new", "failed", "needs_auth"):
            self.buttons.append(self._button("window-close-symbolic", "Dismiss (x)", "dismiss"))
        if state == "waiting" and item.get("live_status") == "is_live":
            self.buttons.append(self._button("media-record-symbolic", "Record Now, from the start", "record"))
        if state in ("queued", "downloading", "waiting"):
            self.buttons.append(self._button("process-stop-symbolic", "Cancel", "cancel"))
        if state == "downloaded" and item.get("local_path"):
            self.buttons.append(self._button("media-playback-start-symbolic", "Play (Enter)", "play"))
        if state == "downloaded":
            self.buttons.append(self._button("user-trash-symbolic", "Move to Trash (Delete)", "delete_local"))
        if self.reorderable and state == "queued":
            handle = Gtk.Image(icon_name="list-drag-handle-symbolic", css_classes=["dim-label", "drag-handle"],
                               tooltip_text="Drag to reorder (Alt+↑/↓)", valign=Gtk.Align.CENTER, margin_start=4)
            self.buttons.append(handle)

    def _show_subtitle(self) -> None:
        item = self.item
        bits = [item.get("feed_name") or "", type_label(item), when_text(item)]
        if item.get("download_bytes") and item["state"] == "downloaded":
            bits.append(size(item["download_bytes"]))
        self.subtitle.set_text(" · ".join(b for b in bits if b))

    def _countdown_text(self) -> str:
        left = countdown(self.countdown_to) if self.countdown_to else ""
        return "Downloading now" if left == "now" else f"Downloads in {left}"

    def tick(self) -> None:
        """Once a second, for a scheduled stream: count down."""
        if self.item.get("media_kind") == "upcoming":
            self._show_subtitle()
        if self.countdown_to:
            self.state_chip.set_text(self._countdown_text())

    def _set_thumb(self, texture: Gdk.Texture) -> None:
        self.picture.set_paintable(texture)

    def set_progress(self, pct: float, speed: str, eta: str) -> None:
        self.progress.set_visible(True)
        if pct >= 0:
            self.progress.set_fraction(min(pct, 100) / 100)
        self.state_chip.set_text(f"{pct:.0f}%" + (f" · {speed}" if speed and speed != "NA" else ""))
        self.state_chip.set_css_classes(["chip", "accent"])
