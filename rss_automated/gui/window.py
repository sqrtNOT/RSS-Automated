"""Main window: sidebar | item list | detail pane (spec section 8)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango

from .. import db as dbm
from .. import paths
from ..config import Config, player_argv
from .dialogs import POLICY_LABELS, POLICY_NAMES, AddFeedDialog, FeedSettingsDialog, PreferencesDialog
from .proxy import DaemonProxy
from . import zoom as zoomlib
from .widgets import (STATE_LABELS, ItemRow, SizedPicture, Thumbnails, countdown, duration, linkify, scheduled_at,
                      size, type_label, until, when_text)

PAGE_SIZE = 300
# Actions that take an item out of a view: its row goes at once instead of after the daemon reports.
LEAVES_VIEW = {"review": {"dismiss", "download"}, "failed": {"dismiss", "download"}, "downloads": {"cancel"},
               "downloaded": {"delete_local"}}
RELOAD_COALESCE_MS = 30  # long enough to merge a burst of change signals, too short to notice
LEAVING_GRACE_S = 5.0  # how long a reload keeps hiding such a row while the daemon catches up
SCROLLBAR_GUTTER = 12  # px between list content and the overlay scrollbar

SMART_VIEWS = [
    ("review", "Review", "mail-unread-symbolic"),
    ("downloads", "Downloading", "folder-download-symbolic"),
    ("downloaded", "Downloaded", "emblem-ok-symbolic"),
    ("failed", "Failed", "dialog-warning-symbolic"),
    ("all", "All Items", "view-grid-symbolic"),
]
POLICY_ICONS = {"auto": "folder-download-symbolic", "manual": "view-reveal-symbolic", "read_only": "x-office-document-symbolic"}
EMPTY_TEXT = {
    "review": ("Nothing to review", "New items from feeds set to Manual review show up here."),
    "downloads": ("No downloads running", "Queued and active downloads show up here."),
    "downloaded": ("Nothing downloaded yet", "Downloaded items show up here."),
    "failed": ("No failed downloads", ""),
}


def clear_listbox(lb: Gtk.ListBox) -> None:
    """Remove every row. Unlike ListBox.remove_all(), this can't spin forever when the
    list also has a non-row child such as a popover (GTK then refuses to remove it)."""
    child = lb.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        if isinstance(child, Gtk.ListBoxRow):
            lb.remove(child)
        else:
            child.unparent()
        child = nxt


class SidebarRow(Gtk.ListBoxRow):
    def __init__(self, view: tuple[str, Any], label: str, icon: str | None = None, indent: int = 0,
                 tooltip: str = ""):
        super().__init__()
        self.view = view
        box = Gtk.Box(spacing=8, margin_start=6 + indent * 18, margin_end=6, margin_top=2, margin_bottom=2)
        if icon:
            box.append(Gtk.Image(icon_name=icon))
        self.label = Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        box.append(self.label)
        self.warning = Gtk.Image(icon_name="dialog-warning-symbolic", visible=False, css_classes=["warning"])
        box.append(self.warning)
        self.badge = Gtk.Label(css_classes=["badge"], visible=False)
        box.append(self.badge)
        self.set_child(box)
        self._base_tooltip = tooltip
        self.add_css_class("source-row")
        if tooltip:
            self.set_tooltip_text(tooltip)

    def set_count(self, n: int) -> None:
        self.badge.set_text(str(n))
        self.badge.set_visible(n > 0)
        if self.view[0] in ("feed", "folder", "tag"):
            # Sources with unread items stand out; quiet ones recede.
            self.set_css_classes([c for c in self.get_css_classes() if c not in ("has-new", "no-new")]
                                 + ["has-new" if n > 0 else "no-new"])
            if n > 0:
                self.set_tooltip_text(f"{self._base_tooltip}\n{n} new" if self._base_tooltip else f"{n} new")
            else:
                self.set_tooltip_text(self._base_tooltip or None)

    def set_match_count(self, n: int) -> None:
        """While searching, the badge counts matches instead of unread items."""
        self.badge.set_text(str(n))
        self.badge.set_visible(n > 0)
        if self.view[0] in ("feed", "folder", "tag"):
            self.set_css_classes([c for c in self.get_css_classes() if c not in ("has-new", "no-new")]
                                 + ["has-new" if n > 0 else "no-new"])
            label = f"{n} match{'es' if n != 1 else ''}"
            self.set_tooltip_text(f"{self._base_tooltip}\n{label}" if self._base_tooltip else label)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="RSS-automated", default_width=1280, default_height=820)
        self.set_icon_name("io.github.rss_automated")
        self.proxy = DaemonProxy(on_error=self.toast)
        self.proxy.ensure_running()
        self.db = dbm.Database(paths.db_file(), readonly=True)
        self.thumbs = Thumbnails()
        self.status: dict[str, Any] = {}
        self.view: tuple[str, Any] = ("review", None)
        self.rows: dict[int, ItemRow] = {}
        self.sidebar_rows: dict[tuple[str, Any], SidebarRow] = {}
        self.search_text = ""
        self._leaving: dict[int, float] = {}
        self._pre_search_view: tuple[str, Any] | None = None
        self._sidebar_headers: dict[str, Gtk.ListBoxRow] = {}
        self.kind_filter = ""
        self.limit = PAGE_SIZE
        self._reload_pending = False
        self._sidebar_pending = False
        self._read_timer = 0
        self._detail_id: int | None = None
        self._zoom_save = 0
        self._detail_countdown: tuple[Gtk.Label, list[str], int, float] | None = None
        self._detail_meta: tuple[Gtk.Label, dict[str, Any], str] | None = None
        self.zoom = zoomlib.Zoom()
        self.zoom.set(Config().get("general", "zoom"))  # read here: the GUI may start before the daemon

        self._build()
        self._install_actions()
        self.zoom.on_change = self._zoom_changed
        self._update_zoom_actions()
        self._subscribe()
        self.refresh_status()
        self.reload_sidebar()
        self.select_view(("review", None))

    # =============================================================== layout
    def _build(self) -> None:
        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        self.split = Adw.NavigationSplitView(min_sidebar_width=220, max_sidebar_width=320, sidebar_width_fraction=0.22)
        self.toasts.set_child(self.split)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        bp.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(bp)

        # --- sidebar
        side_view = Adw.ToolbarView()
        side_header = Adw.HeaderBar()
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add Feed (Ctrl+N)", action_name="win.add-feed")
        side_header.pack_start(add)
        menu = Gio.Menu()
        zoom_section = Gio.Menu()
        zoom_item = Gio.MenuItem.new(None, None)
        zoom_item.set_attribute_value("custom", GLib.Variant("s", "zoom"))
        zoom_section.append_item(zoom_item)
        menu.append_section(None, zoom_section)
        menu.append("Refresh All Feeds", "win.refresh-all")
        menu.append("Preferences", "win.preferences")
        imp = Gio.Menu()
        imp.append("OPML…", "win.import::opml")
        imp.append("YouTube Takeout…", "win.import::takeout")
        imp.append("Claws Mail…", "win.import::claws")
        imp.append("yt-dlp Archive…", "win.import::archive")
        menu.append_submenu("Import", imp)
        menu.append("Export OPML…", "win.export")
        section = Gio.Menu()
        section.append("Keyboard Shortcuts", "win.shortcuts")
        section.append("About RSS-automated", "win.about")
        menu.append_section(None, section)
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                  tooltip_text="Main Menu")
        menu_btn.get_popover().add_child(self._zoom_row(), "zoom")
        side_header.pack_end(menu_btn)
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh All (F5)",
                                      action_name="win.refresh-all")
        side_header.pack_end(self.refresh_btn)
        side_view.add_top_bar(side_header)

        # margin_end: overlay scrollbars sit on the content's edge; keep badges and buttons clear of them.
        self.sidebar = Gtk.ListBox(css_classes=["navigation-sidebar"], selection_mode=Gtk.SelectionMode.SINGLE,
                                   margin_end=SCROLLBAR_GUTTER)
        self.sidebar.connect("row-selected", self._on_sidebar_selected)
        click = Gtk.GestureClick(button=3)
        click.connect("pressed", self._on_sidebar_right_click)
        self.sidebar.add_controller(click)
        self.sidebar_scroller = Gtk.ScrolledWindow(child=self.sidebar, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        side_view.set_content(self.sidebar_scroller)
        # Rebuilding the sidebar resets its scroll; put it back once the new rows are laid out.
        self._sidebar_scroll_target: float | None = None
        self.sidebar_scroller.get_vadjustment().connect("changed", self._restore_sidebar_scroll)

        footer = Gtk.Box(spacing=6, margin_start=12, margin_end=12, margin_top=6, margin_bottom=6)
        self.status_spinner = Adw.Spinner(visible=False)
        self.status_label = Gtk.Label(xalign=0, hexpand=True, css_classes=["dim-label", "caption"],
                                      ellipsize=Pango.EllipsizeMode.END)
        footer.append(self.status_spinner)
        footer.append(self.status_label)
        side_view.add_bottom_bar(footer)
        self.split.set_sidebar(Adw.NavigationPage(title="RSS-automated", child=side_view))

        # --- content
        content_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title="Review")
        header.set_title_widget(self.window_title)
        self.search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text="Search (Ctrl+F)")
        header.pack_end(self.search_btn)
        self.mark_read_btn = Gtk.Button(icon_name="checkbox-checked-symbolic", tooltip_text="Mark All as Read",
                                        action_name="win.mark-all-read")
        header.pack_end(self.mark_read_btn)
        self.pause_btn = Gtk.ToggleButton(icon_name="media-playback-pause-symbolic", tooltip_text="Pause Downloads")
        self.pause_handler = self.pause_btn.connect("toggled", self._on_pause_toggled)
        header.pack_end(self.pause_btn)
        self.retry_all_btn = Gtk.Button(label="Retry All", tooltip_text="Queue every failed download again",
                                        visible=False)
        self.retry_all_btn.connect("clicked", lambda *_: self.retry_all_failed())
        header.pack_end(self.retry_all_btn)
        self.clear_failed_btn = Gtk.Button(label="Clear All", tooltip_text="Dismiss every failed download",
                                           visible=False)
        self.clear_failed_btn.connect("clicked", lambda *_: self.clear_all_failed())
        header.pack_end(self.clear_failed_btn)
        content_view.add_top_bar(header)

        self.banner = Adw.Banner(title="The background service isn't running", button_label="Start")
        self.banner.connect("button-clicked", lambda *_: self._start_daemon())
        content_view.add_top_bar(self.banner)
        self.block_banner = Adw.Banner(button_label="Try Now")
        self._banner_update_channel: str | None = None
        self._banner_command: str | None = None
        self.block_banner.connect("button-clicked", lambda *_: self._on_block_banner())
        content_view.add_top_bar(self.block_banner)
        # Queued downloads held back by low disk space or a metered connection (not a user pause).
        self.held_banner = Adw.Banner(button_label="Preferences", action_name="win.preferences", use_markup=False)
        content_view.add_top_bar(self.held_banner)

        self.search_bar = Gtk.SearchBar()
        sbox = Gtk.Box(spacing=6)
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search everything: titles, descriptions, links, channels", hexpand=True)
        self.search_entry.connect("search-changed", self._on_search)
        sbox.append(self.search_entry)
        self.kind_dropdown = Gtk.DropDown.new_from_strings(["All kinds", "Videos", "Shorts", "Live", "Upcoming", "Audio", "Articles"])
        self.kind_dropdown.connect("notify::selected", self._on_kind)
        sbox.append(self.kind_dropdown)
        self.search_bar.set_child(Adw.Clamp(child=sbox, maximum_size=720))
        self.search_bar.connect_entry(self.search_entry)
        self.search_btn.bind_property("active", self.search_bar, "search-mode-enabled",
                                      GObject.BindingFlags.BIDIRECTIONAL)
        content_view.add_top_bar(self.search_bar)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE, activate_on_single_click=False,
                                css_classes=["item-list"], margin_end=SCROLLBAR_GUTTER)
        self.list.connect("selected-rows-changed", self._on_selection)
        self.list.connect("row-activated", lambda _l, row: self._activate(row))
        drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        drop.connect("motion", self._on_queue_drag_motion)
        drop.connect("leave", lambda *_: self.list.drag_unhighlight_row())
        drop.connect("drop", self._on_queue_drop)
        self.list.add_controller(drop)
        self.list_stack = Gtk.Stack()
        self.list_scroller = Gtk.ScrolledWindow(child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.list_scroller.get_vadjustment().connect("value-changed", self._maybe_load_more)
        self.list_stack.add_named(self.list_scroller, "list")
        self.empty = Adw.StatusPage(icon_name="mail-read-symbolic")
        self.list_stack.add_named(self.empty, "empty")

        self.detail_scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
                                                  css_classes=["detail"])
        self.detail_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.detail_scroller.set_child(Adw.Clamp(child=self.detail_box, maximum_size=640, margin_top=18,
                                                 margin_bottom=18, margin_start=18, margin_end=18))

        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=560, wide_handle=True,
                               shrink_start_child=False, shrink_end_child=True,
                               resize_start_child=False, resize_end_child=True)
        self.paned.set_start_child(self.list_stack)
        self.paned.set_end_child(self.detail_scroller)
        content_view.set_content(self.paned)

        self.bulk_bar = Gtk.ActionBar(revealed=False)
        self.bulk_label = Gtk.Label()
        self.bulk_bar.pack_start(self.bulk_label)
        for label, action, cls in (("Download", "download", "suggested-action"), ("Dismiss", "dismiss", ""),
                                   ("Mark Read", "read", ""), ("Move to Trash", "delete_local", "destructive-action")):
            b = Gtk.Button(label=label, css_classes=[cls] if cls else [])
            b.connect("clicked", lambda _b, a=action: self.item_action(self.selected_ids(), a))
            self.bulk_bar.pack_end(b)
        content_view.add_bottom_bar(self.bulk_bar)

        self.content_page = Adw.NavigationPage(title="Items", child=content_view)
        self.split.set_content(self.content_page)
        self._show_detail(None)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        scroll = Gtk.EventControllerScroll(propagation_phase=Gtk.PropagationPhase.CAPTURE,
                                           flags=Gtk.EventControllerScrollFlags.VERTICAL | Gtk.EventControllerScrollFlags.DISCRETE)
        scroll.connect("scroll", self._on_ctrl_scroll)
        self.add_controller(scroll)

    # ============================================================== actions
    def _install_actions(self) -> None:
        def add(name: str, cb: Callable[..., None], ptype: str | None = None) -> None:
            act = Gio.SimpleAction.new(name, GLib.VariantType(ptype) if ptype else None)
            act.connect("activate", lambda _a, p: cb(p.unpack() if p is not None else None))
            self.add_action(act)

        add("add-feed", lambda _: AddFeedDialog(self).present(self))
        add("refresh-all", lambda _: self.proxy.call("Refresh", []))
        add("preferences", lambda _: PreferencesDialog(self).present(self))
        add("import", lambda kind: self.import_file(kind), "s")
        add("export", lambda _: self.export_opml())
        add("about", lambda _: self._about())
        add("shortcuts", lambda _: self._shortcuts())
        add("zoom-in", lambda _: self.set_zoom(zoomlib.step(self.zoom.level, 1)))
        add("zoom-out", lambda _: self.set_zoom(zoomlib.step(self.zoom.level, -1)))
        add("zoom-reset", lambda _: self.set_zoom(zoomlib.DEFAULT))
        add("search", lambda _: self.search_btn.set_active(not self.search_btn.get_active()))
        add("mark-all-read", lambda _: self.mark_all_read())
        add("feed-settings", lambda fid: self.feed_settings(fid), "x")
        add("refresh-feed", lambda fid: self.proxy.call("Refresh", [fid]), "x")
        add("mark-feed-read", lambda fid: self.proxy.call("MarkAllRead", "feed", json.dumps({"feed_id": fid}),
                                                          on_result=lambda n: self.toast(f"Marked {n} read")), "x")
        add("backfill", lambda fid: self.backfill(fid), "x")
        add("unsubscribe", lambda fid: self.confirm_unsubscribe(self.db.feed(fid)), "x")
        add("set-policy", self._set_policy, "s")
        add("download-as", self.download_as, "s")

    def _set_policy(self, target: str) -> None:
        fid, policy = target.split(":", 1)
        self.proxy.call("UpdateFeed", int(fid), json.dumps({"policy": policy}),
                        on_result=lambda _: self.toast(f"Now {POLICY_LABELS[POLICY_NAMES.index(policy)]}"))

    # =========================================================== D-Bus events
    def _subscribe(self) -> None:
        p = self.proxy
        p.subscribe("ItemsChanged", lambda ids: self.schedule_reload())
        p.subscribe("FeedsChanged", lambda ids: self.schedule_reload(sidebar=True))
        p.subscribe("ProfilesChanged", lambda: None)
        p.subscribe("DownloadProgress", self._on_progress)
        p.subscribe("RefreshStarted", lambda: self.refresh_status())
        p.subscribe("RefreshFinished", self._on_refresh_finished)
        p.subscribe("StatusChanged", lambda s: self._set_status(json.loads(s)))
        p.watch_name(lambda: self.banner.set_revealed(False), lambda: self.banner.set_revealed(True))
        GLib.timeout_add_seconds(30, lambda: (self.refresh_status(), True)[1])
        self._tick()

    def _start_daemon(self) -> None:
        try:
            self.proxy.ensure_running()
        except Exception as e:  # noqa: BLE001
            self.toast(str(e))

    def _on_progress(self, item_id: int, pct: float, speed: str, eta: str) -> None:
        row = self.rows.get(item_id)
        if row:
            row.set_progress(pct, speed, eta)
        if self._detail_id == item_id and hasattr(self, "_detail_progress"):
            self._detail_progress.set_fraction(max(0, min(pct, 100)) / 100)
            self._detail_progress.set_text(f"{pct:.0f}%  {speed}  ETA {eta}")

    def _on_refresh_finished(self, stats_json: str) -> None:
        stats = json.loads(stats_json)
        self.refresh_status()
        bits = []
        if stats.get("new"):
            bits.append(f"{stats['new']} new")
        if stats.get("review"):
            bits.append(f"{stats['review']} to review")
        if stats.get("queued"):
            bits.append(f"{stats['queued']} downloading")
        if stats.get("errors"):
            bits.append(f"{stats['errors']} failed")
        if bits:
            self.toast("Feeds checked: " + ", ".join(bits))

    def refresh_status(self) -> None:
        self.proxy.call("GetStatus", on_result=self._set_status, on_error=lambda _m: None)

    def _set_status(self, s: dict[str, Any]) -> None:
        self.status = s
        dl = s.get("downloads", {})
        refreshing = s.get("refreshing") or []
        self.status_spinner.set_visible(bool(refreshing))
        if refreshing:
            text = f"Checking {len(refreshing)} feed{'s' if len(refreshing) != 1 else ''}…"
        elif not s.get("network_available", True):
            text = "Offline"
        elif s.get("next_refresh"):
            text = f"Next check {until(s['next_refresh'])}"
        else:
            text = "No feeds yet"
        if dl.get("blocked"):
            text += f" · {dl['blocked']}"
        held = bool(dl.get("blocked")) and not dl.get("paused") and bool(dl.get("queued"))
        if held:
            self.held_banner.set_title(dl["blocked"])
        self.held_banner.set_revealed(held)
        tip = text
        blocks = dl.get("host_blocks") or {}
        for host, b in blocks.items():
            resume = time.strftime("%H:%M", time.localtime(b["until"]))
            text += f" · {host} paused until {resume}"
            tip += f"\n{host} is blocking downloads; resuming at {resume}." + (f"\n{b['diagnosis']}" if b.get("diagnosis") else "")
        self.status_label.set_text(text)
        self.status_label.set_tooltip_text(tip)
        if blocks:
            host, b = min(blocks.items(), key=lambda kv: kv[1]["until"])
            resume = time.strftime("%H:%M", time.localtime(b["until"]))
            kind = b.get("kind")
            if kind == "outdated":
                title = f"yt-dlp is out of date ({b.get('latest')} is out). Downloads from {host} paused until {resume}"
            elif kind == "nightly":
                title = f"yt-dlp needs the nightly build ({b.get('latest')}) for {host}. Paused until {resume}"
            elif kind == "broken":
                title = f"A YouTube change broke yt-dlp; no fix released yet. Retrying {host} at {resume}"
            else:
                title = f"{host} is blocking downloads; trying again at {resume}. Other sites carry on"
            fixable = kind in ("outdated", "nightly") and b.get("self_update")
            self._banner_update_channel = b.get("channel") if fixable else None
            self._banner_command = b.get("command") if kind in ("outdated", "nightly") and not fixable else None
            self.block_banner.set_button_label("Update yt-dlp" if fixable else
                                               "Copy Update Command" if self._banner_command else "Try Now")
            self.block_banner.set_title(GLib.markup_escape_text(title))
            # Hover for the full diagnosis, including the update command when the app can't run it.
            self.block_banner.set_tooltip_text(b.get("diagnosis") or "")
        self.block_banner.set_revealed(bool(blocks))
        self.refresh_btn.set_sensitive(not refreshing)
        self.pause_btn.handler_block(self.pause_handler)
        self.pause_btn.set_active(bool(dl.get("paused")))
        self.pause_btn.set_tooltip_text("Resume Downloads" if dl.get("paused") else "Pause Downloads")
        self.pause_btn.handler_unblock(self.pause_handler)

    def _on_pause_toggled(self, btn: Gtk.ToggleButton) -> None:
        self.proxy.call("QueueControl", "pause" if btn.get_active() else "resume", 0)

    def schedule_reload(self, sidebar: bool = False) -> None:
        """Coalesce bursts of change signals into one reload."""
        self._sidebar_pending = self._sidebar_pending or sidebar
        if self._reload_pending:
            return
        self._reload_pending = True

        def run() -> bool:
            self._reload_pending = False
            if self._sidebar_pending:
                self._sidebar_pending = False
                self.reload_sidebar()
            else:
                self.update_counts()
            self.reload_list(keep=True)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(RELOAD_COALESCE_MS, run)

    def reload_all(self, select: tuple[str, Any] | None = None) -> None:
        self.reload_sidebar()
        if select:
            self.select_view(select)
        else:
            self.reload_list(keep=True)

    # =============================================================== sidebar
    def _restore_sidebar_scroll(self, adj: Gtk.Adjustment) -> None:
        if self._sidebar_scroll_target is not None:
            adj.set_value(min(self._sidebar_scroll_target, max(0.0, adj.get_upper() - adj.get_page_size())))

    def _sidebar_plan(self) -> list[tuple]:
        """What the sidebar should contain, in order: ("header", text) or
        ("row", view, label, icon, indent, feed-or-None)."""
        plan: list[tuple] = [("row", (key, None), label, icon, 0, None) for key, label, icon in SMART_VIEWS]
        feeds = self.db.feeds()
        folders = self.db.folders()
        folder_ids = {fo["id"] for fo in folders}
        if feeds:
            plan.append(("header", "Feeds"))
        for folder in folders:
            members = [f for f in feeds if f["folder_id"] == folder["id"]]
            if members:
                plan.append(("row", ("folder", folder["id"]), folder["name"], "folder-symbolic", 0, None))
                plan += [self._feed_entry(f, 1) for f in members]
        plan += [self._feed_entry(f, 0) for f in feeds if f["folder_id"] not in folder_ids]
        tags = sorted({t for f in feeds for t in f["tags"]}, key=str.lower)
        if tags:
            plan.append(("header", "Tags"))
            plan += [("row", ("tag", t), t, "tag-symbolic", 0, None) for t in tags]
        return plan

    @staticmethod
    def _feed_entry(f: dict[str, Any], indent: int) -> tuple:
        return ("row", ("feed", f["id"]), f["alt_name"] or f["title"] or f["url"], POLICY_ICONS.get(f["policy"]), indent, f)

    def _menu_open(self) -> bool:
        menu = getattr(self, "_feed_menu", None)
        return menu is not None and menu.get_parent() is not None and menu.get_visible()

    def reload_sidebar(self) -> None:
        plan = self._sidebar_plan()
        key = [entry[:5] for entry in plan]
        if key == getattr(self, "_sidebar_key", None):
            # Same feeds in the same places (the usual case after a refresh): update in place,
            # so an open right-click menu, the selection and the scroll position are untouched.
            for entry in plan:
                if entry[0] == "row" and entry[5] is not None:
                    self._style_feed_row(self.sidebar_rows[entry[1]], entry[5])
            self.update_counts()
            return
        if self._menu_open():
            # Rebuilding would close the menu under the pointer; do it when the menu closes.
            self._sidebar_dirty = True
            self.update_counts()
            return
        self._sidebar_dirty = False
        self._sidebar_key = key

        adj = self.sidebar_scroller.get_vadjustment()
        self._sidebar_scroll_target = adj.get_value()

        def done_restoring() -> bool:
            self._sidebar_scroll_target = None
            return GLib.SOURCE_REMOVE
        GLib.timeout_add(500, done_restoring)
        current = self.view
        menu = getattr(self, "_feed_menu", None)
        if menu is not None and menu.get_parent() is not None:
            menu.popdown()
            menu.unparent()
        self._feed_menu = None
        self.sidebar.handler_block_by_func(self._on_sidebar_selected)
        clear_listbox(self.sidebar)
        self.sidebar_rows.clear()
        self._sidebar_headers = {}
        for entry in plan:
            if entry[0] == "header":
                self._add_header(entry[1])
                continue
            _, view, label, icon, indent, feed = entry
            row = SidebarRow(view, label, icon, indent)
            if feed is not None:
                self._style_feed_row(row, feed)
            self._add_sidebar_row(row)
        self.update_counts()
        row = self.sidebar_rows.get(current)
        if row:
            self.sidebar.select_row(row)
        self.sidebar.handler_unblock_by_func(self._on_sidebar_selected)

    @staticmethod
    def _style_feed_row(row: SidebarRow, f: dict[str, Any]) -> None:
        name = f["alt_name"] or f["title"] or f["url"]
        policy = POLICY_LABELS[POLICY_NAMES.index(f["policy"])]
        row._base_tooltip = f"{name}\n{policy}" + (f"\n⚠ {f['last_error']}" if f["consecutive_failures"] else "")
        row.set_tooltip_text(row._base_tooltip)
        row.warning.set_visible(f["consecutive_failures"] >= 3)
        if f["enabled"]:
            row.label.remove_css_class("dim-label")
        else:
            row.label.add_css_class("dim-label")

    def _add_header(self, text: str) -> None:
        row = Gtk.ListBoxRow(selectable=False, activatable=False)
        self._sidebar_headers[text] = row
        row.set_child(Gtk.Label(label=text, xalign=0, css_classes=["heading", "dim-label"], margin_top=12,
                                margin_start=6, margin_bottom=2))
        self.sidebar.append(row)

    def _add_sidebar_row(self, row: SidebarRow) -> None:
        self.sidebar_rows[row.view] = row
        self.sidebar.append(row)

    def update_counts(self) -> None:
        c = self.db.counts()
        mapping = {"review": c["pending_review"],
                   "downloads": c["queued"] + c["downloading"] + c["waiting"], "failed": c["failed"] + c.get("needs_auth", 0)}
        for b in (self.retry_all_btn, self.clear_failed_btn):
            b.set_sensitive(mapping["failed"] > 0)
        for (kind, ident), row in self.sidebar_rows.items():
            if kind in mapping:
                row.set_count(mapping[kind])
            elif kind == "feed":
                row.set_count(c["feeds"].get(ident, 0))
            elif kind == "folder":
                row.set_count(c["folders"].get(ident, 0))
            elif kind == "tag":
                row.set_count(c["tags"].get(ident, 0))
            else:  # all, downloaded: no badge of their own, but a search may have left its match count
                row.set_count(0)
        self._apply_search_filter()

    def _apply_search_filter(self) -> None:
        """While searching, the sidebar shows only what matches: channels whose name matches or that
        have a matching item, plus the folders and tags holding them. Badges count matches."""
        text = self.search_text
        if not text:
            for row in [*self.sidebar_rows.values(), *self._sidebar_headers.values()]:
                row.set_visible(True)
            return
        m = dbm.search_matches(self.db, text)
        feeds = self.db.feeds()
        shown = {f["id"] for f in feeds if f["id"] in m["feeds"] or f["id"] in m["named"]}
        folder_n: dict[int, int] = {}
        tag_n: dict[str, int] = {}
        for f in feeds:
            if f["id"] in shown:
                n = m["feeds"].get(f["id"], 0)
                if f["folder_id"] is not None:
                    folder_n[f["folder_id"]] = folder_n.get(f["folder_id"], 0) + n
                for t in f["tags"]:
                    tag_n[t] = tag_n.get(t, 0) + n
        for (kind, ident), row in self.sidebar_rows.items():
            if kind == "feed":
                row.set_visible(ident in shown)
                row.set_match_count(m["feeds"].get(ident, 0))
            elif kind == "folder":
                row.set_visible(ident in folder_n)
                row.set_match_count(folder_n.get(ident, 0))
            elif kind == "tag":
                row.set_visible(ident in tag_n)
                row.set_match_count(tag_n.get(ident, 0))
            else:  # smart views: how many matches each one holds
                row.set_visible(True)
                row.set_match_count(dbm.list_items(self.db, kind, search=text, count_only=True))
        if "Feeds" in self._sidebar_headers:
            self._sidebar_headers["Feeds"].set_visible(bool(shown))
        if "Tags" in self._sidebar_headers:
            self._sidebar_headers["Tags"].set_visible(bool(tag_n))

    def _on_sidebar_selected(self, _lb: Gtk.ListBox, row: SidebarRow | None) -> None:
        if row is not None and hasattr(row, "view"):
            self.select_view(row.view, from_sidebar=True)

    def select_view(self, view: tuple[str, Any], from_sidebar: bool = False) -> None:
        self.view = view
        self.limit = PAGE_SIZE
        if not from_sidebar:
            row = self.sidebar_rows.get(view)
            if row:
                self.sidebar.handler_block_by_func(self._on_sidebar_selected)
                self.sidebar.select_row(row)
                self.sidebar.handler_unblock_by_func(self._on_sidebar_selected)
        self.pause_btn.set_visible(view[0] in ("downloads", "downloaded", "review"))
        self.retry_all_btn.set_visible(view[0] == "failed")
        self.clear_failed_btn.set_visible(view[0] == "failed")
        self.reload_list(keep=False)
        self.split.set_show_content(True)

    def _on_sidebar_right_click(self, gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        row = self.sidebar.get_row_at_y(int(y))
        if not isinstance(row, SidebarRow) or row.view[0] != "feed":
            return
        fid = row.view[1]
        feed = self.db.feed(fid)
        menu = Gio.Menu()

        def item(label: str, action: str, target: GLib.Variant) -> Gio.MenuItem:
            mi = Gio.MenuItem.new(label, None)
            mi.set_action_and_target_value(action, target)
            return mi

        menu.append_item(item("Refresh", "win.refresh-feed", GLib.Variant("x", fid)))
        menu.append_item(item("Mark All as Read", "win.mark-feed-read", GLib.Variant("x", fid)))
        pol = Gio.Menu()
        for name, label in zip(POLICY_NAMES, POLICY_LABELS):
            pol.append_item(item(("✓ " if feed and feed["policy"] == name else "") + label, "win.set-policy",
                                 GLib.Variant("s", f"{fid}:{name}")))
        menu.append_submenu("When New Items Arrive", pol)
        if feed and feed["kind"].startswith("youtube"):
            menu.append_item(item("Check for Missed Videos", "win.backfill", GLib.Variant("x", fid)))
        menu.append_item(item("Settings…", "win.feed-settings", GLib.Variant("x", fid)))
        menu.append_item(item("Unsubscribe…", "win.unsubscribe", GLib.Variant("x", fid)))
        pop = Gtk.PopoverMenu.new_from_model(menu)
        # Parent the menu to the row, not the ListBox: a non-row child in a ListBox makes
        # the sidebar rebuild loop (the cause of the "Tried to remove non-child" freeze).
        pop.set_parent(row)
        self._feed_menu = pop
        ok, point = self.sidebar.compute_point(row, Graphene.Point().init(x, y))
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(point.x if ok else x), int(point.y if ok else 0), 1, 1
        pop.set_pointing_to(rect)
        pop.set_has_arrow(False)
        def closed(p: Gtk.PopoverMenu) -> None:
            def later() -> bool:
                if p.get_parent() is not None:
                    p.unparent()
                if getattr(self, "_sidebar_dirty", False):
                    self.reload_sidebar()
                return GLib.SOURCE_REMOVE
            GLib.idle_add(later)
        pop.connect("closed", closed)
        pop.popup()

    # ================================================================== list
    def _query(self) -> list[dict[str, Any]]:
        kind, ident = self.view
        scope: dict[str, Any] = {}
        if kind == "feed":
            scope["feed_id"] = ident
        elif kind == "folder":
            scope["folder_id"] = ident
        elif kind == "tag":
            scope["tag"] = ident
        return dbm.list_items(self.db, kind, search=self.search_text, media_kind=self.kind_filter,
                              limit=self.limit, **scope)

    def view_title(self) -> str:
        kind, ident = self.view
        if kind == "feed":
            f = self.db.feed(ident)
            return (f["alt_name"] or f["title"]) if f else "Feed"
        if kind == "folder":
            return next((fo["name"] for fo in self.db.folders() if fo["id"] == ident), "Folder")
        if kind == "tag":
            return f"#{ident}"
        return dict((k, label) for k, label, _ in SMART_VIEWS).get(kind, kind)

    def reload_list(self, keep: bool = True) -> None:
        now = time.monotonic()
        self._leaving = {i: t for i, t in self._leaving.items() if now - t < LEAVING_GRACE_S}
        items = [it for it in self._query() if it["id"] not in self._leaving]
        new_ids = [i["id"] for i in items]
        old_ids = [r.item_id for r in self._list_rows()]
        reorder = self.view[0] == "downloads"
        selected = set(self.selected_ids())
        self.list.handler_block_by_func(self._on_selection)
        if keep and new_ids == old_ids:
            for it in items:
                self.rows[it["id"]].update(it)
        elif keep and reorder:
            self._patch_rows(items, reorder)
        elif keep:
            self._bind_rows(items, selected)
        else:
            clear_listbox(self.list)
            self.rows.clear()
            for it in items:
                row = ItemRow(it, self.thumbs, self.item_action)
                if reorder:
                    self._make_draggable(row)
                self.rows[it["id"]] = row
                self.list.append(row)
            GLib.idle_add(lambda: self.list_scroller.get_vadjustment().set_value(0) and False)
        self.list.handler_unblock_by_func(self._on_selection)
        title = self.view_title()
        self.window_title.set_title(title)
        count = f"{len(items)}{'+' if len(items) >= self.limit else ''}"
        if self.search_text:
            self.window_title.set_subtitle(f"{count} match{'es' if count != '1' else ''} for “{self.search_text}”")
        else:
            self.window_title.set_subtitle(f"{count} items" if items else "")
        self.content_page.set_title(title)
        if items:
            self.list_stack.set_visible_child_name("list")
        else:
            heading, desc = EMPTY_TEXT.get(self.view[0], ("No items", "Nothing here yet."))
            if self.search_text:
                heading, desc = "No results", "Try a different search."
            if not self.db.feeds():
                heading, desc = "No feeds yet", "Press + to add a YouTube channel, playlist or any RSS feed."
            self.empty.set_title(heading)
            self.empty.set_description(desc)
            self.list_stack.set_visible_child_name("empty")
        self._on_selection(self.list)

    def _patch_rows(self, items: list[dict[str, Any]], reorder: bool) -> None:
        wanted = {it["id"] for it in items}
        for row in self._list_rows():
            if row.item_id not in wanted:
                self.list.remove(row)
                self.rows.pop(row.item_id, None)
        for pos, it in enumerate(items):
            row = self.rows.get(it["id"])
            if row is None:
                row = ItemRow(it, self.thumbs, self.item_action)
                self.rows[it["id"]] = row
                self.list.insert(row, pos)
            else:
                if row.get_index() != pos:
                    was_selected = row.is_selected()
                    self.list.remove(row)
                    self.list.insert(row, pos)
                    if was_selected:
                        self.list.select_row(row)
                row.update(it)
            if reorder and not row.reorderable:
                self._make_draggable(row)

    def _bind_rows(self, items: list[dict[str, Any]], selected: set[int]) -> None:
        """Show these items in the rows already there, by position, adding or removing rows only
        at the end. When an item leaves, the rows below keep their widgets and take the next
        item. That matters for clicking: GTK sends a click to the widget the pointer last moved
        over, so if the row under a still pointer were replaced, the next click on its X would
        go to the list (selecting the row) and not to the new button."""
        rows = self._list_rows()
        for pos, it in enumerate(items):
            if pos < len(rows):
                rows[pos].update(it)
            else:
                row = ItemRow(it, self.thumbs, self.item_action)
                self.list.append(row)
        for row in rows[len(items):]:
            self.list.remove(row)
        self.rows = {r.item_id: r for r in self._list_rows()}
        self._apply_selection(selected)

    def _apply_selection(self, ids: set[int]) -> None:
        for row in self.rows.values():
            if (row.item_id in ids) != row.is_selected():
                (self.list.select_row if row.item_id in ids else self.list.unselect_row)(row)

    def _drop_rows(self, ids: list[int]) -> None:
        """Take items out now, for an action that moves them out of this view."""
        rows = self._list_rows()
        positions = [n for n, r in enumerate(rows) if r.item_id in ids]
        if not positions:
            return
        now = time.monotonic()
        for n in positions:
            self._leaving[rows[n].item_id] = now
        # An item may be back while still hidden, e.g. a retry that failed at once: look again after that.
        GLib.timeout_add(int(LEAVING_GRACE_S * 1000), self.schedule_reload)
        remaining = [r.item for r in rows if r.item_id not in ids]
        selected = set(self.selected_ids())
        if selected & set(ids):
            selected -= set(ids)
            if remaining:  # the next item takes its place
                selected.add(remaining[min(positions[0], len(remaining) - 1)]["id"])
        self.list.handler_block_by_func(self._on_selection)
        if self.view[0] == "downloads":
            self._patch_rows(remaining, True)
            self._apply_selection(selected)
        else:
            self._bind_rows(remaining, selected)
        self.list.handler_unblock_by_func(self._on_selection)
        self._on_selection(self.list)

    def _list_rows(self) -> list[ItemRow]:
        out, child = [], self.list.get_first_child()
        while child is not None:
            if isinstance(child, ItemRow):
                out.append(child)
            child = child.get_next_sibling()
        return out

    def _maybe_load_more(self, adj: Gtk.Adjustment) -> None:
        if len(self.rows) >= self.limit and adj.get_value() + adj.get_page_size() >= adj.get_upper() - 200:
            self.limit += PAGE_SIZE
            self.reload_list(keep=True)

    def selected_ids(self) -> list[int]:
        return [r.item_id for r in self.list.get_selected_rows() if isinstance(r, ItemRow)]

    def _on_selection(self, _lb: Gtk.ListBox) -> None:
        ids = self.selected_ids()
        self.bulk_bar.set_revealed(len(ids) > 1)
        self.bulk_label.set_text(f"{len(ids)} selected")
        item_id = ids[0] if len(ids) == 1 else None
        self._show_detail(item_id)
        if self._read_timer:
            GLib.source_remove(self._read_timer)
            self._read_timer = 0
        if item_id is not None and not self.rows[item_id].item["read"]:
            def mark() -> bool:
                self._read_timer = 0
                if self.selected_ids() == [item_id]:
                    self.proxy.call("SetItemState", [item_id], "read", "{}")
                return GLib.SOURCE_REMOVE
            self._read_timer = GLib.timeout_add(1500, mark)

    def _on_search(self, entry: Gtk.SearchEntry) -> None:
        text = entry.get_text().strip()
        starting, ending = bool(text) and not self.search_text, not text and bool(self.search_text)
        self.search_text = text
        self.limit = PAGE_SIZE
        if starting:
            # Search everything, not just the view you happened to be in.
            self._pre_search_view = self.view
            self._apply_search_filter()
            self.select_view(("all", None))
            return
        self._apply_search_filter()
        if ending:
            back, self._pre_search_view = self._pre_search_view, None
            self.update_counts()
            if back and self.view == ("all", None):
                self.select_view(back)
                return
        self.reload_list(keep=False)

    def _on_kind(self, dd: Gtk.DropDown, *_: Any) -> None:
        self.kind_filter = ["", "video", "short", "live", "upcoming", "audio", "article"][dd.get_selected()]
        self.reload_list(keep=False)

    def mark_all_read(self) -> None:
        kind, ident = self.view
        scope = {"feed": {"feed_id": ident}, "folder": {"folder_id": ident}, "tag": {"tag": ident}}.get(kind, {})
        scope.update(search=self.search_text, media_kind=self.kind_filter)  # only what the list shows
        self.proxy.call("MarkAllRead", kind, json.dumps(scope), on_result=lambda n: self.toast(f"Marked {n} read"))

    # ================================================================ detail
    def _show_detail_meta(self) -> None:
        if not self._detail_meta:
            return
        label, item, source = self._detail_meta
        when = when_text(item)
        if item["media_kind"] == "upcoming" and item.get("starts_at"):
            when += time.strftime(" (%a %-d %b, %H:%M)", time.localtime(item["starts_at"])) if when else ""
        label.set_label(" · ".join(m for m in (source, type_label(item), when, duration(item["duration_s"])) if m))

    def _show_detail(self, item_id: int | None) -> None:
        self._detail_countdown = None
        self._detail_meta = None
        self._detail_id = item_id
        while (child := self.detail_box.get_first_child()) is not None:
            self.detail_box.remove(child)
        item = self.db.item(item_id) if item_id is not None else None
        if item is None:
            page = Adw.StatusPage(icon_name="video-x-generic-symbolic", title="No item selected",
                                  description="j/k move · d download · x dismiss · m read/unread · o open in browser · Enter play · Delete move a download to the trash",
                                  vexpand=True)
            self.detail_box.append(page)
            return
        box = self.detail_box
        box.set_spacing(12)

        pic = SizedPicture(640, shrink=True, css_classes=["detail-thumb"])
        if item["thumbnail_url"]:
            frame = Gtk.Frame(child=pic, css_classes=["thumb"])
            box.append(frame)
            self.thumbs.get(item["thumbnail_url"], pic.set_paintable)

        title = Gtk.Label(label=item["title"] or item["canonical_url"], wrap=True, xalign=0, selectable=True,
                          css_classes=["title-2"])
        box.append(title)
        sources = self.db.item_feeds(item["id"])
        meta = Gtk.Label(xalign=0, css_classes=["dim-label", "numeric"], wrap=True)
        box.append(meta)
        self._detail_meta = (meta, item, ", ".join((f["alt_name"] or f["title"]) for f in sources[:1]))
        self._show_detail_meta()

        state_label, _cls = STATE_LABELS.get(item["state"], (item["state"], ""))
        status_bits = [state_label] if state_label else []
        if item["state"] == "downloaded" and item["download_bytes"]:
            status_bits.append(size(item["download_bytes"]))
        scheduled = scheduled_at(item)
        if scheduled:
            countdown_at = len(status_bits)
            status_bits.append("")  # filled in, and ticked, below
        elif item["state"] == "waiting" and item["next_attempt_at"]:
            status_bits.append(f"checking again {until(item['next_attempt_at'])}")
        if item["state"] == "queued":
            order = [r["id"] for r in self.db.query("SELECT id FROM items WHERE state = 'queued' ORDER BY queue_pos, id")]
            if item["id"] in order:
                status_bits.append(f"#{order.index(item['id']) + 1} of {len(order)} in the queue")
        if item["state"] == "queued" and item["next_attempt_at"] and item["error"]:
            status_bits.append(f"retry {item['attempts']} {until(item['next_attempt_at'])}")
        self._detail_countdown = None
        if status_bits:
            status = Gtk.Label(label=" · ".join(status_bits), xalign=0, css_classes=["heading", "numeric"])
            box.append(status)
            if scheduled:
                self._detail_countdown = (status, status_bits, countdown_at, scheduled)
                self._tick_detail()
        if item["state"] == "downloading":
            self._detail_progress = Gtk.ProgressBar(show_text=True, text="Starting…")
            box.append(self._detail_progress)
        for text, cls in ((item["note"], "dim-label"), (item["error"], "error")):
            if text:
                box.append(Gtk.Label(label=text, xalign=0, wrap=True, selectable=True, css_classes=[cls]))

        buttons = Adw.WrapBox(child_spacing=8, line_spacing=8, margin_top=6)
        buttons.add_css_class("detail-actions")
        st = item["state"]

        def btn(label: str, action: str, *classes: str) -> None:
            b = Gtk.Button(label=label, css_classes=list(classes))
            b.connect("clicked", lambda *_: self.item_action([item["id"]], action))
            buttons.append(b)

        if st == "needs_auth":
            cookies = Gtk.Button(label="Set Up Browser Cookies…", css_classes=["suggested-action"],
                                 action_name="win.preferences")
            buttons.append(cookies)
        if st in ("pending_review", "new", "failed", "dismissed", "deleted_local", "needs_auth"):
            dl = Adw.SplitButton(label="Retry" if st in ("failed", "needs_auth") else "Download",
                                 css_classes=[] if st == "needs_auth" else ["suggested-action"])
            dl.connect("clicked", lambda *_: self.item_action([item["id"]], "download"))
            menu = Gio.Menu()
            for p in self.db.profiles():
                mi = Gio.MenuItem.new(f"Download as {p['name']}", None)
                mi.set_action_and_target_value("win.download-as", GLib.Variant("s", f"{item['id']}:{p['id']}"))
                menu.append_item(mi)
            dl.set_menu_model(menu)
            buttons.append(dl)
        if st in ("pending_review", "new", "failed", "needs_auth"):
            btn("Dismiss", "dismiss")
        if st == "dismissed":
            btn("Back to Review", "restore")
        if st == "waiting" and item.get("live_status") == "is_live":
            btn("Record Now", "record", "suggested-action")
        if st in ("queued", "downloading", "waiting"):
            btn("Cancel", "cancel", "destructive-action")
        if st == "queued":
            btn("Download Next", "top")
            moves = Gtk.Box(css_classes=["linked"])
            for icon, tip, action in (("go-top-symbolic", "Move to Top", "top"), ("go-up-symbolic", "Move Up (Alt+↑)", "up"),
                                      ("go-down-symbolic", "Move Down (Alt+↓)", "down"),
                                      ("go-bottom-symbolic", "Move to End", "bottom")):
                b = Gtk.Button(icon_name=icon, tooltip_text=tip)
                b.connect("clicked", lambda _b, a=action: self.item_action([item["id"]], a))
                moves.append(b)
            buttons.append(moves)
        if st == "downloaded" and item["local_path"]:
            btn("Play", "play", "suggested-action")
            btn("Show in Files", "show")
        if st == "downloaded":
            btn("Move to Trash", "delete_local", "destructive-action")
        btn("Open in Browser", "browser")
        btn("Mark Unread" if item["read"] else "Mark Read", "unread" if item["read"] else "read", "flat")
        box.append(buttons)

        if item["description"]:
            desc = Gtk.Label(wrap=True, xalign=0, selectable=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                             margin_top=6)
            desc.set_markup(linkify(item["description"][:20000]))
            box.append(desc)

        if len(sources) > 1:
            box.append(Gtk.Label(label="Seen in", xalign=0, css_classes=["heading"], margin_top=12))
            lb = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
            for f in sources:
                lb.append(Adw.ActionRow(title=GLib.markup_escape_text(f["alt_name"] or f["title"]),
                                        subtitle=POLICY_LABELS[POLICY_NAMES.index(f["policy"])]))
            box.append(lb)

        if st in ("failed", "queued", "needs_auth") and item["error"]:
            last = self.db.one("SELECT log_path FROM downloads WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item["id"],))
            if last and last["log_path"] and Path(last["log_path"]).exists():
                exp = Gtk.Expander(label="yt-dlp log", margin_top=12)
                text = Path(last["log_path"]).read_text(errors="replace")[-8000:]
                view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                    css_classes=["card"], top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
                view.get_buffer().set_text(text)
                exp.set_child(view)
                box.append(exp)

        url_label = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["dim-label", "caption"], margin_top=12)
        url_label.set_markup(linkify(item["canonical_url"]))
        box.append(url_label)
        if item["local_path"]:
            box.append(Gtk.Label(label=item["local_path"], xalign=0, wrap=True, selectable=True,
                                 css_classes=["dim-label", "caption"]))

    # =========================================================== item actions
    def item_action(self, ids: list[int], action: str) -> None:
        if not ids:
            return
        if action in ("top", "bottom", "up", "down"):
            for i in ids:
                self.proxy.call("QueueControl", action, i)
            return
        if action in ("play", "show", "browser"):
            item = self.db.item(ids[0])
            if not item:
                return
            if action == "play":
                self.play(item)
            elif action == "show" and item["local_path"]:
                Gtk.FileLauncher.new(Gio.File.new_for_path(item["local_path"])).open_containing_folder(self, None, None)
            elif action == "browser":
                Gtk.UriLauncher.new(item["canonical_url"]).launch(self, None, None)
                self.proxy.call("SetItemState", [item["id"]], "read", "{}")
            return
        if action == "delete_local":
            ids = [i for i in ids if (self.db.item(i) or {}).get("state") == "downloaded"]
            if not ids:
                return
            if len(ids) == 1:
                heading = f"Move “{self.db.item(ids[0])['title']}” to the trash?"
                body = "You can restore it from the trash."
            else:
                heading, body = f"Move {len(ids)} downloaded videos to the trash?", "You can restore them from the trash."

            def failed(msg: str) -> None:
                # What couldn't be trashed is still downloaded: stop hiding it.
                for i in ids:
                    self._leaving.pop(i, None)
                self.reload_list(keep=True)
                self.toast(msg)

            def go() -> None:
                self.proxy.call("SetItemState", ids, action, "{}", on_error=failed)
                self._leave_view(ids, action)
            self._confirm(heading, body, "Move to Trash", go)
            return
        self.proxy.call("SetItemState", ids, action, "{}")
        self._leave_view(ids, action)

    def _leave_view(self, ids: list[int], action: str) -> None:
        if not self.search_text and action in LEAVES_VIEW.get(self.view[0], ()):
            self._drop_rows(ids)

    def _on_block_banner(self) -> None:
        channel = self._banner_update_channel
        if self._banner_command:
            self.get_clipboard().set(self._banner_command)
            self.toast(f"Copied: {self._banner_command}. Run it in a terminal, then the app retries the site at the time shown")
            return
        if not channel:
            self.proxy.call("QueueControl", "unblock", 0)
            return
        self.toast("Updating yt-dlp…")
        self.proxy.call("UpdateYtDlp", channel, on_result=lambda _o: (self.toast("yt-dlp updated; downloads resume"),
                                                                      self.refresh_status()))

    def clear_all_failed(self) -> None:
        n = self.db.counts().get("failed", 0) + self.db.counts().get("needs_auth", 0)
        if not n:
            return
        self._confirm(f"Dismiss {n} failed download{'s' if n != 1 else ''}?",
                      "They stay in All Items and their channel's list, where you can still download them.", "Dismiss All",
                      lambda: self.proxy.call("DismissAllFailed", on_result=lambda k: self.toast(
                          f"Dismissed {k} failed download{'s' if k != 1 else ''}")))

    def retry_all_failed(self) -> None:
        self.proxy.call("RetryAllFailed", on_result=lambda n: self.toast(f"Queued {n} download{'s' if n != 1 else ''} again"))

    # ========================================================= queue reorder
    def _make_draggable(self, row: ItemRow) -> None:
        if row.item["state"] != "queued":
            return
        row.reorderable = True
        row.update(row.item)
        src = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        src.connect("prepare", lambda *_: Gdk.ContentProvider.new_for_value(f"item:{row.item_id}"))
        src.connect("drag-begin", lambda s, _d: s.set_icon(Gtk.WidgetPaintable.new(row), 20, 20))
        row.add_controller(src)

    def _drop_spot(self, y: float) -> tuple[Gtk.ListBoxRow | None, int | None, bool]:
        """(row under the pointer, id to insert before (None = end), whether the spot is valid)."""
        row = self.list.get_row_at_y(int(y))
        if not isinstance(row, ItemRow):
            return None, None, False
        queued = [r for r in self._list_rows() if r.item["state"] == "queued"]
        if not queued:
            return row, None, False
        if row.item["state"] == "downloading":
            return row, queued[0].item_id, True
        if row.item["state"] != "queued":
            return row, None, True
        ok, pt = row.compute_point(self.list, Graphene.Point())
        lower = ok and y - pt.y > row.get_height() / 2
        if not lower:
            return row, row.item_id, True
        i = queued.index(row)
        return row, queued[i + 1].item_id if i + 1 < len(queued) else None, True

    def _on_queue_drag_motion(self, _target: Gtk.DropTarget, _x: float, y: float) -> Gdk.DragAction:
        if self.view[0] != "downloads":
            return Gdk.DragAction(0)
        row, _before, ok = self._drop_spot(y)
        if ok and row is not None:
            self.list.drag_highlight_row(row)
            return Gdk.DragAction.MOVE
        self.list.drag_unhighlight_row()
        return Gdk.DragAction(0)

    def _on_queue_drop(self, _target: Gtk.DropTarget, value: str, _x: float, y: float) -> bool:
        self.list.drag_unhighlight_row()
        if self.view[0] != "downloads" or not isinstance(value, str) or not value.startswith("item:"):
            return False
        item_id = int(value.split(":", 1)[1])
        _row, before, ok = self._drop_spot(y)
        if not ok or before == item_id:
            return False
        self.proxy.call("MoveInQueue", item_id, before or 0)
        return True

    def play(self, item: dict[str, Any]) -> None:
        path = item.get("local_path")
        if not path or not Path(path).exists():
            self.toast("The downloaded file is missing")
            return
        player = (self.status.get("config", {}).get("general", {}) or {}).get("player")
        if player:
            try:
                subprocess.Popen(player_argv(player, path), start_new_session=True, stdin=subprocess.DEVNULL)
            except (OSError, ValueError) as e:
                self.toast(f"Couldn't start {player}: {e}")
                return
        else:
            Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(self, None, None)
        self.proxy.call("SetItemState", [item["id"]], "watched", "{}")

    def _activate(self, row: Gtk.ListBoxRow) -> None:
        if isinstance(row, ItemRow):
            if row.item["state"] == "downloaded":
                self.item_action([row.item_id], "play")
            else:
                self.item_action([row.item_id], "browser")

    def _on_key(self, _ctrl: Gtk.EventControllerKey, keyval: int, _code: int, state: Gdk.ModifierType) -> bool:
        focus = self.get_focus()
        if self.get_visible_dialog() or isinstance(focus, (Gtk.Text, Gtk.TextView, Gtk.Editable)):
            return False
        ids = self.selected_ids()
        if (state & Gdk.ModifierType.ALT_MASK and keyval in (Gdk.KEY_Up, Gdk.KEY_Down)
                and self.view[0] == "downloads" and len(ids) == 1):
            self.item_action(ids, "up" if keyval == Gdk.KEY_Up else "down")
            return True
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        rows = self._list_rows()
        if keyval in (Gdk.KEY_j, Gdk.KEY_k) and rows:
            cur = rows.index(self.rows[ids[-1]]) if ids and ids[-1] in self.rows else -1
            nxt = min(len(rows) - 1, cur + 1) if keyval == Gdk.KEY_j else max(0, cur - 1)
            self.list.unselect_all()
            self.list.select_row(rows[nxt])
            rows[nxt].grab_focus()
            return True
        if not ids:
            return False
        if keyval == Gdk.KEY_d:
            self.item_action(ids, "download")
        elif keyval == Gdk.KEY_x:
            self.item_action(ids, "dismiss")
        elif keyval == Gdk.KEY_m:
            unread = any(not self.rows[i].item["read"] for i in ids if i in self.rows)
            self.item_action(ids, "read" if unread else "unread")
        elif keyval == Gdk.KEY_o:
            self.item_action(ids[:1], "browser")
        elif keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self.item_action(ids, "delete_local")
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and ids[0] in self.rows and not isinstance(focus, Gtk.Button):
            self._activate(self.rows[ids[0]])
        else:
            return False
        return True

    # ================================================================ feeds
    def feed_settings(self, feed_id: int) -> None:
        feed = self.db.feed(feed_id)
        if feed:
            FeedSettingsDialog(self, feed).present(self)

    def backfill(self, feed_id: int) -> None:
        self.toast("Looking for missed videos…")

        def done(r: dict[str, int]) -> None:
            self.toast(f"Found {r['new']} missed: {r['queued']} downloading, {r['review']} to review"
                       if r.get("new") else "No missed videos")
        self.proxy.call("Backfill", feed_id, on_result=done)

    def confirm_unsubscribe(self, feed: dict[str, Any] | None, after: Callable[[], None] | None = None,
                            parent: Gtk.Widget | None = None) -> None:
        if not feed:
            return
        name = feed["alt_name"] or feed["title"]

        def go() -> None:
            # Where to land afterwards: the feed below this one in the sidebar (or above, if it was last).
            feed_views = [r.view for r in self.sidebar_rows.values() if r.view[0] == "feed"]
            me = ("feed", feed["id"])
            neighbour = None
            if me in feed_views:
                i = feed_views.index(me)
                rest = feed_views[i + 1:] + feed_views[:i][::-1]
                neighbour = rest[0] if rest else None
            was_viewing = self.view == me

            def removed(_: Any) -> None:
                self.toast(f"Unsubscribed from {name}")
                self.reload_sidebar()
                if was_viewing:
                    self.select_view(neighbour or ("review", None))
                if after:
                    after()

            self.proxy.call("RemoveFeed", feed["id"], on_result=removed)

        self._confirm(f"Unsubscribe from {name}?", "Downloaded files are kept.", "Unsubscribe", go, parent)

    def _confirm(self, heading: str, body: str, label: str, on_yes: Callable[[], None],
                 parent: Gtk.Widget | None = None) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("yes", label)
        dialog.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.connect("response", lambda _d, r: on_yes() if r == "yes" else None)
        dialog.present(parent or self)

    # ======================================================= import/export
    def import_file(self, kind: str, parent: Gtk.Widget | None = None) -> None:
        dialog = Gtk.FileDialog(title={"opml": "Import OPML", "takeout": "Import YouTube Takeout subscriptions.csv",
                                       "claws": "Import Claws Mail folderlist.xml",
                                       "archive": "Import yt-dlp download archive"}[kind])

        def done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            self.toast("Importing…")
            self.proxy.call("Import", kind, f.get_path(), "{}", on_result=lambda r: (
                self.toast(f"Imported {r['added']}, skipped {r['skipped']} already present"), self.reload_sidebar()))

        dialog.open(self, None, done)

    def export_opml(self, parent: Gtk.Widget | None = None) -> None:
        dialog = Gtk.FileDialog(title="Export Subscriptions", initial_name="rss-automated.opml")

        def done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            self.proxy.call("Export", "opml", f.get_path(), on_result=lambda n: self.toast(f"Exported {n} feeds"))

        dialog.save(self, None, done)

    # ================================================================= misc
    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    def _about(self) -> None:
        from .. import __version__
        Adw.AboutDialog(application_name="RSS-automated", application_icon="io.github.rss_automated",
                        version=__version__, comments="A feed reader that downloads new videos with yt-dlp.",
                        website="https://github.com/sqrtnot/RSS-automated", license_type=Gtk.License.MIT_X11,
                        developer_name="RSS-automated contributors").present(self)

    # ============================================================ countdowns
    def _tick(self) -> bool:
        """Once a second: scheduled streams count down, in the list and the detail pane."""
        for row in self.rows.values():
            row.tick()
        self._tick_detail()
        if self._detail_meta and self._detail_meta[1]["media_kind"] == "upcoming":
            self._show_detail_meta()
        # Next tick just after the clock's next second, so the count never skips or stutters.
        GLib.timeout_add(1000 - int(time.time() * 1000) % 1000 + 5, self._tick)
        return GLib.SOURCE_REMOVE

    def _tick_detail(self) -> None:
        if not self._detail_countdown:
            return
        label, bits, at, when = self._detail_countdown
        left = countdown(when)
        bits[at] = "downloading now" if left == "now" else f"downloads in {left}"
        label.set_label(" · ".join(b for b in bits if b))

    # ================================================================== zoom
    def _zoom_row(self) -> Gtk.Widget:
        """The "−  100%  +" row at the top of the main menu."""
        box = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, margin_top=3, margin_bottom=3)
        box.append(Gtk.Button(icon_name="zoom-out-symbolic", action_name="win.zoom-out", tooltip_text="Zoom Out (Ctrl+−)",
                              css_classes=["flat", "circular"]))
        self.zoom_label = Gtk.Button(label=zoomlib.label(self.zoom.level), action_name="win.zoom-reset",
                                     tooltip_text="Reset Zoom (Ctrl+0)", css_classes=["flat", "numeric"], width_request=72)
        box.append(self.zoom_label)
        box.append(Gtk.Button(icon_name="zoom-in-symbolic", action_name="win.zoom-in", tooltip_text="Zoom In (Ctrl++)",
                              css_classes=["flat", "circular"]))
        return box

    def _update_zoom_actions(self) -> None:
        level = self.zoom.level
        for action, enabled in (("zoom-in", level < zoomlib.LEVELS[-1]), ("zoom-out", level > zoomlib.LEVELS[0])):
            act = self.lookup_action(action)
            if act:
                act.set_enabled(enabled)

    def _on_ctrl_scroll(self, ctrl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        if not ctrl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK or dy == 0:
            return False
        self.set_zoom(zoomlib.step(self.zoom.level, -1 if dy > 0 else 1))
        return True

    def set_zoom(self, level: float) -> None:
        self.zoom.set(level)

    def _zoom_changed(self, level: float) -> None:
        if hasattr(self, "zoom_label"):
            self.zoom_label.set_label(zoomlib.label(level))
        self._update_zoom_actions()
        for row in self._list_rows():
            row.picture.queue_resize()
        if self._detail_id is not None:
            self._show_detail(self._detail_id)  # its picture is sized when it's made
        # Save once the keys stop: the config file belongs to the daemon.
        if self._zoom_save:
            GLib.source_remove(self._zoom_save)

        def save() -> bool:
            self._zoom_save = 0
            self.proxy.call("SetConfig", "general", "zoom", json.dumps(level))
            return GLib.SOURCE_REMOVE
        self._zoom_save = GLib.timeout_add(600, save)

    def _shortcuts(self) -> None:
        dialog = Adw.Dialog(title="Keyboard Shortcuts", content_width=420)
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        for title, keys in (("Items", [("j / k", "Next / previous item"), ("d", "Download"), ("x", "Dismiss"),
                                        ("m", "Toggle read"), ("o", "Open in browser"), ("Enter", "Play or open")]),
                            ("App", [("Ctrl+N", "Add feed"), ("F5 / Ctrl+R", "Refresh all"), ("Ctrl+F", "Search"),
                                     ("Ctrl+,", "Preferences"), ("Ctrl+Q", "Quit")]),
                            ("Zoom", [("Ctrl+Plus", "Zoom in"), ("Ctrl+Minus", "Zoom out"), ("Ctrl+0", "Reset zoom"),
                                      ("Ctrl+Scroll", "Zoom in or out")])):
            g = Adw.PreferencesGroup(title=title)
            for k, desc in keys:
                row = Adw.ActionRow(title=desc)
                row.add_suffix(Gtk.Label(label=k, css_classes=["dim-label"]))
                g.add(row)
            page.add(g)
        view.set_content(page)
        dialog.set_child(view)
        dialog.present(self)

    def download_as(self, target: str) -> None:
        item_id, profile_id = (int(x) for x in target.split(":"))
        self.proxy.call("SetItemState", [item_id], "download", json.dumps({"profile_id": profile_id}))
