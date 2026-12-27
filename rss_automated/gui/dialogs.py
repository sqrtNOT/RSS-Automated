"""Add feed, feed settings, preferences and profile dialogs."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Callable

from gi.repository import Adw, Gio, GLib, Gtk

from .. import feeds, policy
from ..config import format_duration, parse_duration
from .widgets import ago

if TYPE_CHECKING:
    from .window import MainWindow

POLICY_NAMES = ["auto", "manual", "read_only"]
POLICY_LABELS = ["Auto-download", "Manual review", "Read only"]
POLICY_HELP = {
    "auto": "New items download straight away",
    "manual": "New items wait in Review for you to decide",
    "read_only": "A normal feed: nothing is downloaded unless you ask",
}


def string_list(items: list[str]) -> Gtk.StringList:
    return Gtk.StringList.new(items)


def combo(title: str, labels: list[str], selected: int = 0, subtitle: str = "") -> Adw.ComboRow:
    row = Adw.ComboRow(title=title, model=string_list(labels), subtitle=subtitle)
    row.set_selected(max(0, selected))
    return row


def entry(title: str, text: str = "") -> Adw.EntryRow:
    row = Adw.EntryRow(title=title)
    row.set_text(text or "")
    return row


def spin(title: str, value: float, lower: float, upper: float, step: float = 1, subtitle: str = "") -> Adw.SpinRow:
    row = Adw.SpinRow.new_with_range(lower, upper, step)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    row.set_value(value)
    return row


def switch(title: str, active: bool, subtitle: str = "") -> Adw.SwitchRow:
    row = Adw.SwitchRow(title=title, subtitle=subtitle)
    row.set_active(bool(active))
    return row


# ======================================================================= Add
class AddFeedDialog(Adw.Dialog):
    """Paste any URL → look it up → choose policy, folder, tags → subscribe (spec 6.1)."""

    def __init__(self, win: MainWindow, initial_url: str = ""):
        super().__init__(title="Add Feed", content_width=560, content_height=640)
        self.win = win
        self.preview: dict[str, Any] | None = None

        view = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        header.pack_start(cancel)
        self.subscribe_btn = Gtk.Button(label="Subscribe", css_classes=["suggested-action"], sensitive=False)
        self.subscribe_btn.connect("clicked", self._subscribe)
        header.pack_end(self.subscribe_btn)
        view.add_top_bar(header)

        page = Adw.PreferencesPage()
        view.set_content(page)
        self.set_child(view)

        url_group = Adw.PreferencesGroup(
            description="A YouTube channel (@handle, /channel/ or any of its videos), a playlist, "
                        "an RSS/Atom feed, or a website that advertises one.")
        self.url_row = Adw.EntryRow(title="Address", show_apply_button=True)
        self.url_row.set_text(initial_url)
        self.url_row.connect("apply", self._lookup)
        self.url_row.connect("entry-activated", self._lookup)
        self.url_row.connect("changed", self._address_changed)
        self.spinner = Adw.Spinner(visible=False)
        self.url_row.add_suffix(self.spinner)
        url_group.add(self.url_row)
        page.add(url_group)

        self.result_group = Adw.PreferencesGroup(title="Feed", visible=False)
        self.title_row = Adw.ActionRow(title="", subtitle="")
        self.title_row.add_css_class("property")
        self.result_group.add(self.title_row)
        self.variant_row = combo("Uploads", ["All uploads", "Exclude Shorts"],
                                 subtitle="Exclude Shorts subscribes to the channel's long-form uploads playlist")
        self.result_group.add(self.variant_row)
        self.policy_row = combo("When new items arrive", POLICY_LABELS, 1)
        self.policy_row.connect("notify::selected", self._policy_changed)
        self.result_group.add(self.policy_row)
        self.latest_row = spin("Also download the latest", 0, 0, 15, 1,
                               subtitle="Items already in the feed are otherwise marked as seen")
        self.result_group.add(self.latest_row)
        page.add(self.result_group)

        self.organise_group = Adw.PreferencesGroup(title="Organise", visible=False)
        self.alt_row = entry("Nickname (optional)")
        self.folder_row = entry("Folder (optional)")
        self.tags_row = entry("Tags, comma separated (optional)")
        for r in (self.alt_row, self.folder_row, self.tags_row):
            self.organise_group.add(r)
        page.add(self.organise_group)

        self.entries_group = Adw.PreferencesGroup(title="Latest items", visible=False)
        page.add(self.entries_group)
        self._entry_rows: list[Gtk.Widget] = []
        self._policy_changed()
        if initial_url:
            GLib.idle_add(lambda: self._lookup() and False)

    def _policy_changed(self, *_: Any) -> None:
        self.policy_row.set_subtitle(POLICY_HELP[POLICY_NAMES[self.policy_row.get_selected()]])

    def _address_changed(self, *_: Any) -> None:
        """The preview belongs to the old address; Subscribe waits until the new one is looked up."""
        self.preview = None
        self.spinner.set_visible(False)
        self.subscribe_btn.set_sensitive(False)

    def _lookup(self, *_: Any) -> None:
        url = self.url_row.get_text().strip()
        if not url:
            return
        self.spinner.set_visible(True)
        self.subscribe_btn.set_sensitive(False)
        self.win.proxy.call("PreviewFeed", url, on_result=lambda p: self._show_preview(url, p),
                            on_error=self._lookup_failed)

    def _lookup_failed(self, msg: str) -> None:
        self.spinner.set_visible(False)
        self.win.toast(f"Couldn't find a feed: {msg}")

    def _show_preview(self, url: str, p: dict[str, Any]) -> None:
        if url != self.url_row.get_text().strip():
            return  # the address was changed during the lookup
        self.spinner.set_visible(False)
        self.preview = p
        self.title_row.set_title(GLib.markup_escape_text(p["title"] or p["url"]))
        self.title_row.set_subtitle(GLib.markup_escape_text(p["url"]))
        is_yt = p["kind"].startswith("youtube")
        self.variant_row.set_visible(bool(p.get("variants")))
        self.variant_row.set_selected(int(p["url"] == p.get("variants", {}).get("no_shorts")))
        self.policy_row.set_selected(1 if is_yt else 2)
        self.result_group.set_visible(True)
        self.organise_group.set_visible(True)
        for r in self._entry_rows:
            self.entries_group.remove(r)
        self._entry_rows = []
        for e in p["entries"]:
            row = Adw.ActionRow(title=GLib.markup_escape_text(e["title"] or e["url"]),
                                subtitle=ago(e.get("published")))
            self.entries_group.add(row)
            self._entry_rows.append(row)
        self.entries_group.set_visible(bool(p["entries"]))
        if p.get("existing_feed_id"):
            self.win.toast("You're already subscribed to this feed")
            self.subscribe_btn.set_sensitive(False)
        else:
            self.subscribe_btn.set_sensitive(True)

    def _subscribe(self, *_: Any) -> None:
        if not self.preview:
            return
        opts: dict[str, Any] = {
            "resolved": self.preview,
            "policy": POLICY_NAMES[self.policy_row.get_selected()],
            "variant": "no_shorts" if self.variant_row.get_visible() and self.variant_row.get_selected() == 1 else "all",
            "download_latest": int(self.latest_row.get_value()),
        }
        if self.alt_row.get_text().strip():
            opts["alt_name"] = self.alt_row.get_text().strip()
        if self.folder_row.get_text().strip():
            opts["folder"] = self.folder_row.get_text().strip()
        tags = [t.strip() for t in self.tags_row.get_text().split(",") if t.strip()]
        if tags:
            opts["tags"] = tags
        self.subscribe_btn.set_sensitive(False)
        title = self.preview["title"]

        def done(feed_id: int) -> None:
            self.win.toast(f"Subscribed to {title}")
            self.win.reload_all(select=("feed", feed_id))
            self.close()

        def failed(msg: str) -> None:
            self.subscribe_btn.set_sensitive(True)
            self.win.toast(msg)

        self.win.proxy.call("AddFeed", self.preview["url"], json.dumps(opts), on_result=done, on_error=failed)


# ============================================================ Feed settings
class FeedSettingsDialog(Adw.PreferencesDialog):
    """Everything about one feed (spec 8.4). Changes are saved when the dialog closes."""

    def __init__(self, win: MainWindow, feed: dict[str, Any]):
        super().__init__(title=feed["alt_name"] or feed["title"], search_enabled=False)
        self.win = win
        self.feed = feed
        f = feed["filters"]
        r = feed["retention"]

        general = Adw.PreferencesPage(title="General", icon_name="emblem-system-symbolic")
        g = Adw.PreferencesGroup()
        self.url_row = entry("Feed address", feed["url"])
        self.alt_row = entry("Nickname", feed["alt_name"] or "")
        folders = [""] + [fo["name"] for fo in win.db.folders()]
        current_folder = next((fo["name"] for fo in win.db.folders() if fo["id"] == feed["folder_id"]), "")
        self.folder_row = entry("Folder", current_folder)
        self.tags_row = entry("Tags, comma separated", ", ".join(feed["tags"]))
        for row in (self.url_row, self.alt_row, self.folder_row, self.tags_row):
            g.add(row)
        general.add(g)
        del folders

        # YouTube channels: hide whole kinds of upload (classified from YouTube's per-type feeds).
        self.is_channel = feeds.youtube_channel_id(feed) is not None
        self.type_rows: dict[str, Adw.SwitchRow] = {}
        if self.is_channel:
            shown = policy.shown_types(f)
            tg = Adw.PreferencesGroup(
                title="Show from this channel",
                description="Switched-off types are hidden here and in Review, All Items and search, and never "
                            "download. Turn one back on and its videos come back.")
            for ctype, label in (("video", "Videos"), ("short", "Shorts"), ("live", "Live streams")):
                row = switch(label, ctype in shown)
                self.type_rows[ctype] = row
                tg.add(row)
            general.add(tg)

        p = Adw.PreferencesGroup(title="Downloads")
        self.policy_row = combo("When new items arrive", POLICY_LABELS, POLICY_NAMES.index(feed["policy"]))
        self.policy_row.set_subtitle(POLICY_HELP[feed["policy"]])
        self.policy_row.connect("notify::selected", lambda *_: self.policy_row.set_subtitle(
            POLICY_HELP[POLICY_NAMES[self.policy_row.get_selected()]]))
        p.add(self.policy_row)
        profiles = win.db.profiles()
        self.profile_ids = [None] + [pr["id"] for pr in profiles]
        default_name = win.status.get("config", {}).get("downloads", {}).get("default_profile", "")
        self.profile_row = combo("Output profile", [f"Default ({default_name})"] + [pr["name"] for pr in profiles],
                                 self.profile_ids.index(feed["output_profile_id"]) if feed["output_profile_id"] in self.profile_ids else 0)
        p.add(self.profile_row)
        general.add(p)

        s = Adw.PreferencesGroup(title="Refresh")
        self.enabled_row = switch("Refresh this feed", feed["enabled"])
        default_min = parse_duration(win.status.get("config", {}).get("refresh", {}).get("default_interval", "30m")) // 60
        self.interval_row = spin("Refresh every (minutes)", (feed["refresh_interval"] or 0) // 60, 0, 10080, 5,
                                 subtitle=f"0 uses the default ({default_min} min). YouTube feeds are never checked more than every 15 min.")
        s.add(self.enabled_row)
        s.add(self.interval_row)
        status = Adw.ActionRow(title="Last checked", subtitle=(
            (ago(feed["last_fetch_at"]) or "never") + (f" — {feed['last_error']}" if feed["last_error"] else "")))
        s.add(status)
        general.add(s)
        self.add(general)

        filters = Adw.PreferencesPage(title="Filters", icon_name="funnel-symbolic")
        fg = Adw.PreferencesGroup(
            description="With Auto-download, items that don't pass these filters go to Review instead of downloading.")
        self.shorts_row = switch("Include Shorts", f.get("shorts") != "exclude")
        self.live_row = switch("Include live streams and premieres", f.get("live") != "exclude")
        self.live_mode_row = combo("Live streams", ["Wait for the recording", "Record while live"],
                                   1 if f.get("live_mode") == "record" else 0)
        self.inc_row = entry("Title must match (regex)", f.get("title_include", ""))
        self.exc_row = entry("Title must not match (regex)", f.get("title_exclude", ""))
        self.min_row = spin("Minimum length (minutes)", float(f.get("min_duration") or 0) / 60, 0, 1440, 1)
        self.max_row = spin("Maximum length (minutes)", float(f.get("max_duration") or 0) / 60, 0, 1440, 1,
                            subtitle="0 = no limit. Length checks ask yt-dlp for metadata before downloading.")
        self.age_row = spin("Ignore entries older than (days)", f.get("max_age_days") or 0, 0, 3650, 1,
                            subtitle="0 = no limit")
        rows = [self.live_mode_row, self.inc_row, self.exc_row, self.min_row, self.max_row, self.age_row]
        if not self.is_channel:  # channels use the Show switches on the General page instead
            rows = [self.shorts_row, self.live_row] + rows
        for row in rows:
            fg.add(row)
        filters.add(fg)
        self.add(filters)

        storage = Adw.PreferencesPage(title="Storage", icon_name="drive-harddisk-symbolic")
        rg = Adw.PreferencesGroup(title="Retention",
                                  description="Old downloads go to the trash, never deleted outright.")
        self.keep_row = spin("Keep only the newest downloads", r.get("keep_last") or 0, 0, 10000, 1, subtitle="0 = keep all")
        self.watched_row = spin("Delete watched downloads after (days)", r.get("delete_watched_after_days") or 0, 0, 3650, 1,
                                subtitle="0 = never")
        rg.add(self.keep_row)
        rg.add(self.watched_row)
        storage.add(rg)

        ag = Adw.PreferencesGroup(title="Actions")
        if feed["kind"].startswith("youtube"):
            backfill = Adw.ButtonRow(title="Check for Missed Videos", start_icon_name="view-refresh-symbolic")
            backfill.connect("activated", lambda *_: win.backfill(feed["id"]))
            ag.add(backfill)
        unsub = Adw.ButtonRow(title="Unsubscribe…", css_classes=["destructive-action"])
        unsub.connect("activated", self._unsubscribe)
        ag.add(unsub)
        storage.add(ag)
        self.add(storage)

        self.removed = False
        self.connect("closed", self._save)

    def _unsubscribe(self, *_: Any) -> None:
        def go() -> None:
            self.removed = True
            self.close()
        self.win.confirm_unsubscribe(self.feed, go, parent=self)

    def _save(self, *_: Any) -> None:
        if self.removed:
            return
        filters = dict(self.feed["filters"])
        if self.is_channel:
            show = [t for t, row in self.type_rows.items() if row.get_active()]
            if len(show) == len(self.type_rows):
                filters.pop("show", None)
            else:
                filters["show"] = show
        else:
            filters.update({
                "shorts": "include" if self.shorts_row.get_active() else "exclude",
                "live": "include" if self.live_row.get_active() else "exclude",
            })
        filters.update({
            "live_mode": "record" if self.live_mode_row.get_selected() == 1 else "wait",
            "title_include": self.inc_row.get_text().strip(),
            "title_exclude": self.exc_row.get_text().strip(),
            "min_duration": int(self.min_row.get_value() * 60) or None,
            "max_duration": int(self.max_row.get_value() * 60) or None,
            "max_age_days": int(self.age_row.get_value()) or None,
        })
        # The service refuses the whole update over one bad field, and by now the dialog is gone:
        # leave that field as it was so the other changes are still saved.
        for key in ("title_include", "title_exclude"):
            problems = policy.validate_filters({key: filters[key]})
            if problems:
                self.win.toast(f"Not saved: {problems[0]}")
                filters[key] = self.feed["filters"].get(key)
        filters = {k: v for k, v in filters.items() if v is not None and v != ""}
        opts = {
            "url": self.url_row.get_text().strip() or self.feed["url"],
            "alt_name": self.alt_row.get_text().strip() or None,
            "folder": self.folder_row.get_text().strip(),
            "tags": [t.strip() for t in self.tags_row.get_text().split(",") if t.strip()],
            "policy": POLICY_NAMES[self.policy_row.get_selected()],
            "output_profile_id": self.profile_ids[self.profile_row.get_selected()],
            "enabled": int(self.enabled_row.get_active()),
            "refresh_interval": int(self.interval_row.get_value() * 60) or None,
            "filters": filters,
            "retention": {k: v for k, v in {
                "keep_last": int(self.keep_row.get_value()),
                "delete_watched_after_days": int(self.watched_row.get_value()),
            }.items() if v},
        }
        if opts["url"] == self.feed["url"]:
            del opts["url"]
        elif self.win.db.feed_by_url(opts["url"]):
            self.win.toast("Feed address not saved: already subscribed to that feed")
            del opts["url"]
        self.win.proxy.call("UpdateFeed", self.feed["id"], json.dumps(opts),
                            on_result=lambda _: self.win.reload_all())


# ============================================================ Preferences
class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, win: MainWindow):
        super().__init__(title="Preferences")
        self.win = win
        cfg = win.status.get("config", {})
        env = win.status.get("environment", {})

        def setter(section: str, key: str) -> Callable[[Any], None]:
            return lambda value: win.proxy.call("SetConfig", section, key, json.dumps(value),
                                                on_result=lambda _: win.refresh_status(),
                                                on_error=lambda m: self.add_toast(Adw.Toast(title=GLib.markup_escape_text(m))))

        # --- General
        general = Adw.PreferencesPage(title="General", icon_name="emblem-system-symbolic")
        g = Adw.PreferencesGroup(title="Refresh")
        interval = spin("Check feeds every (minutes)",
                        parse_duration(cfg.get("refresh", {}).get("default_interval", "30m")) // 60, 15, 1440, 5,
                        subtitle="Feeds can override this. YouTube caches its feeds for 15 minutes.")
        interval.connect("notify::value", lambda r, *_: setter("refresh", "default_interval")(format_duration(int(r.get_value()) * 60)))
        g.add(interval)
        general.add(g)
        n = Adw.PreferencesGroup(title="Notifications")
        for key, title in (("notify_new_review", "New items to review"), ("notify_downloaded", "Download finished"),
                           ("notify_feed_failing", "A feed has been failing for a day")):
            row = switch(title, cfg.get("general", {}).get(key, True))
            row.connect("notify::active", lambda r, *_, k=key: setter("general", k)(r.get_active()))
            n.add(row)
        general.add(n)
        pl = Adw.PreferencesGroup(title="Playback")
        player = entry("Player command (empty = system default)", cfg.get("general", {}).get("player", ""))
        player.set_show_apply_button(True)
        player.connect("apply", lambda r: setter("general", "player")(r.get_text().strip()))
        pl.add(player)
        general.add(pl)
        self.add(general)

        # --- Downloads
        dl = Adw.PreferencesPage(title="Downloads", icon_name="folder-download-symbolic")
        d = Adw.PreferencesGroup(title="Library")
        self.root_row = Adw.ActionRow(title="Download folder", subtitle=win.status.get("download_root", ""))
        choose = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"])
        choose.connect("clicked", self._choose_root)
        self.root_row.add_suffix(choose)
        d.add(self.root_row)
        dcfg = cfg.get("downloads", {})
        profiles = win.db.profiles()
        names = [p["name"] for p in profiles]
        prof = combo("Default profile", names, names.index(dcfg.get("default_profile")) if dcfg.get("default_profile") in names else 0)
        prof.connect("notify::selected", lambda r, *_: setter("downloads", "default_profile")(names[r.get_selected()]))
        d.add(prof)
        folders = switch("Put each channel in its own folder", dcfg.get("channel_folders", True),
                         subtitle="Off: every file goes straight into the library folder, named "
                                  "“Channel - date - title [id]”")
        folders.connect("notify::active", lambda r, *_: setter("downloads", "channel_folders")(r.get_active()))
        d.add(folders)
        dl.add(d)
        q = Adw.PreferencesGroup(title="Queue")
        par = spin("Downloads at once", dcfg.get("max_parallel", 2), 1, 8, 1)
        par.connect("notify::value", lambda r, *_: setter("downloads", "max_parallel")(int(r.get_value())))
        rate = entry("Speed limit (e.g. 5M; empty = none)", dcfg.get("rate_limit", ""))
        rate.set_show_apply_button(True)
        rate.connect("apply", lambda r: setter("downloads", "rate_limit")(r.get_text().strip()))
        metered = switch("Pause on metered connections", dcfg.get("pause_on_metered", True))
        metered.connect("notify::active", lambda r, *_: setter("downloads", "pause_on_metered")(r.get_active()))
        free = entry("Keep at least this much disk free", dcfg.get("min_free_space", "5G"))
        free.set_show_apply_button(True)
        free.connect("apply", lambda r: setter("downloads", "min_free_space")(r.get_text().strip()))
        gap = spin("Pause between downloads from one site", dcfg.get("host_delay", 5), 0, 600, 5,
                   subtitle="Seconds. A gap makes long queues look less like a bot to YouTube")
        gap.connect("notify::value", lambda r, *_: setter("downloads", "host_delay")(int(r.get_value())))
        for row in (par, rate, gap, metered, free):
            q.add(row)
        dl.add(q)
        self.profiles_group = Adw.PreferencesGroup(title="Output profiles", description="Sets of yt-dlp options feeds can use.")
        self.profile_rows: list[Gtk.Widget] = []
        self._show_profiles()
        dl.add(self.profiles_group)
        self.add(dl)

        # --- yt-dlp
        yt = Adw.PreferencesPage(title="yt-dlp", icon_name="applications-system-symbolic")
        e = Adw.PreferencesGroup(title="Environment")
        self.env = env
        self.version_row = Adw.ActionRow(title="yt-dlp", subtitle_selectable=True)
        self.version_buttons = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self.version_row.add_suffix(self.version_buttons)
        self._show_version(env.get("ytdlp_version"), env.get("ytdlp_update") or {})
        e.add(self.version_row)
        ff = Adw.ActionRow(title="ffmpeg", subtitle=env.get("ffmpeg") or "not found: merging and audio extraction won't work")
        ff.add_css_class("property")
        e.add(ff)
        st = json.loads(env.get("selftest") or "{}") if isinstance(env.get("selftest"), str) else (env.get("selftest") or {})
        self.selftest_row = Adw.ActionRow(title="Self-test", subtitle=(
            ("✓ " if st.get("ok") else "✗ ") + st.get("message", "") + f" ({ago(st.get('at'))})") if st else "Not run yet")
        run = Gtk.Button(label="Run", valign=Gtk.Align.CENTER)
        run.connect("clicked", self._selftest)
        self.selftest_row.add_suffix(run)
        e.add(self.selftest_row)
        yt.add(e)
        o = Adw.PreferencesGroup(title="Options")
        ycfg = cfg.get("ytdlp", {})
        user_cfg = switch("Use my yt-dlp config file", ycfg.get("use_user_config", False),
                          subtitle="Off by default: its output and path options would move files out of the library")
        user_cfg.connect("notify::active", lambda r, *_: setter("ytdlp", "use_user_config")(r.get_active()))
        cookies = entry("Cookies from browser (e.g. firefox; empty = none)", ycfg.get("cookies_from_browser", ""))
        cookies.set_tooltip_text("Needed for age-restricted, members-only and private videos. Setting it retries "
                                 "everything in Needs sign-in.")
        cookies.set_show_apply_button(True)
        cookies.connect("apply", lambda r: setter("ytdlp", "cookies_from_browser")(r.get_text().strip()))
        binary = entry("yt-dlp command", ycfg.get("binary", "yt-dlp"))
        binary.set_show_apply_button(True)
        binary.connect("apply", lambda r: setter("ytdlp", "binary")(r.get_text().strip() or "yt-dlp"))
        for row in (user_cfg, cookies, binary):
            o.add(row)
        yt.add(o)
        self.add(yt)

        # --- Import / export
        ie = Adw.PreferencesPage(title="Import", icon_name="document-send-symbolic")
        ig = Adw.PreferencesGroup(title="Import")
        for kind, title, sub in (
            ("opml", "OPML file", "Subscriptions from another feed reader"),
            ("takeout", "YouTube Takeout", "subscriptions.csv from Google Takeout"),
            ("claws", "Claws Mail", "folderlist.xml; folders become tags"),
            ("archive", "yt-dlp download archive", "Mark videos you already downloaded so they aren't fetched again"),
        ):
            row = Adw.ActionRow(title=title, subtitle=sub, activatable=True)
            row.add_suffix(Gtk.Image(icon_name="document-open-symbolic"))
            row.connect("activated", lambda _r, k=kind: win.import_file(k, parent=self))
            ig.add(row)
        ie.add(ig)
        eg = Adw.PreferencesGroup(title="Export")
        ex = Adw.ActionRow(title="Export subscriptions as OPML", activatable=True)
        ex.add_suffix(Gtk.Image(icon_name="document-save-symbolic"))
        ex.connect("activated", lambda *_: win.export_opml(parent=self))
        eg.add(ex)
        ie.add(eg)
        self.add(ie)

    def _show_profiles(self) -> None:
        """List the profiles as they are now; called again when a profile dialog closes."""
        for row in self.profile_rows:
            self.profiles_group.remove(row)
        self.profile_rows = []
        for p in self.win.db.profiles():
            row = Adw.ActionRow(title=GLib.markup_escape_text(p["name"]), activatable=True,
                                subtitle=GLib.markup_escape_text("Audio only" if p["audio_only"] else (p["format"] or "best")))
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda _r, prof=p: self._edit_profile(prof))
            self.profile_rows.append(row)
        add = Adw.ButtonRow(title="Add Profile", start_icon_name="list-add-symbolic")
        add.connect("activated", lambda *_: self._edit_profile(None))
        self.profile_rows.append(add)
        for row in self.profile_rows:
            self.profiles_group.add(row)

    def _edit_profile(self, profile: dict[str, Any] | None) -> None:
        dialog = ProfileDialog(self.win, profile)
        dialog.connect("closed", lambda *_: self._show_profiles())
        dialog.present(self)

    def _choose_root(self, *_: Any) -> None:
        dialog = Gtk.FileDialog(title="Download folder")
        dialog.set_initial_folder(Gio.File.new_for_path(self.win.status.get("download_root", "")))

        def done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            path = folder.get_path()
            self.root_row.set_subtitle(path)
            self.win.proxy.call("SetConfig", "downloads", "root", json.dumps(path),
                                on_result=lambda _: self.win.refresh_status())

        dialog.select_folder(self.win, None, done)

    def _selftest(self, button: Gtk.Button) -> None:
        button.set_sensitive(False)
        self.selftest_row.set_subtitle("Running…")

        def done(r: dict[str, Any]) -> None:
            button.set_sensitive(True)
            self.selftest_row.set_subtitle(("✓ " if r["ok"] else "✗ ") + r["message"])

        def failed(msg: str) -> None:
            button.set_sensitive(True)
            self.selftest_row.set_subtitle("✗ " + msg)

        self.win.proxy.call("SelfTest", on_result=done, on_error=failed)

    # ------------------------------------------------------- yt-dlp version
    def _show_version(self, version: str | None, upd: dict[str, Any]) -> None:
        status = upd.get("status", "unknown")
        install = upd.get("install") or {}
        if not version:
            text = "not found"
        elif status == "outdated":
            text = f"⚠ {version} is out of date: {upd.get('stable')} is out. YouTube changes break older versions."
        elif status == "nightly":
            text = (f"{version}: newest stable. The nightly build ({upd.get('nightly')}) is newer; "
                    "switch to it if downloads break before the next stable release.")
        elif status == "current":
            text = f"✓ {version}: up to date"
        else:
            text = f"{version}: couldn't check for updates yet"
        if upd.get("checked_at"):
            text += f" (checked {ago(upd['checked_at'])})"
        channel = "stable" if status == "outdated" else "nightly" if status == "nightly" else None
        if channel and not install.get("self_update") and install.get(channel):
            text += f"\nTo update, run: {install[channel]}"
        self.version_row.set_subtitle(GLib.markup_escape_text(text))
        while (child := self.version_buttons.get_first_child()) is not None:
            self.version_buttons.remove(child)
        if channel and install.get("self_update"):
            up = Gtk.Button(label="Update" if channel == "stable" else "Use Nightly",
                            css_classes=["suggested-action"] if channel == "stable" else [])
            up.connect("clicked", lambda b: self._update_ytdlp(b, channel))
            self.version_buttons.append(up)
        elif channel and install.get(channel):
            copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy the update command",
                              css_classes=["flat"])
            copy.connect("clicked", lambda *_: (self.get_clipboard().set(install[channel]),
                                                self.add_toast(Adw.Toast(title="Command copied"))))
            self.version_buttons.append(copy)
        check = Gtk.Button(label="Check")
        check.connect("clicked", self._check_ytdlp)
        self.version_buttons.append(check)

    def _check_ytdlp(self, button: Gtk.Button) -> None:
        button.set_sensitive(False)

        def done(upd: dict[str, Any]) -> None:
            self.win.proxy.call("GetStatus", on_result=lambda s: self._show_version(
                s["environment"].get("ytdlp_version"), s["environment"].get("ytdlp_update") or upd))

        self.win.proxy.call("CheckYtDlp", on_result=done, on_error=lambda m: (button.set_sensitive(True),
                                                                              self.add_toast(Adw.Toast(title=m))))

    def _update_ytdlp(self, button: Gtk.Button, channel: str) -> None:
        button.set_sensitive(False)
        self.version_row.set_subtitle("Updating yt-dlp…")

        def done(_out: str) -> None:
            self.add_toast(Adw.Toast(title="yt-dlp updated"))
            self._check_ytdlp(button)

        def failed(msg: str) -> None:
            button.set_sensitive(True)
            self.version_row.set_subtitle(GLib.markup_escape_text(msg))

        self.win.proxy.call("UpdateYtDlp", channel, on_result=done, on_error=failed)


class ProfileDialog(Adw.Dialog):
    def __init__(self, win: MainWindow, profile: dict[str, Any] | None):
        super().__init__(title=profile["name"] if profile else "New Profile", content_width=520, content_height=640)
        self.win = win
        self.profile = profile or {}
        p = self.profile
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        save = Gtk.Button(label="Save", css_classes=["suggested-action"])
        save.connect("clicked", self._save)
        header.pack_end(save)
        view.add_top_bar(header)
        page = Adw.PreferencesPage()
        view.set_content(page)
        self.set_child(view)

        g = Adw.PreferencesGroup()
        self.name = entry("Name", p.get("name", ""))
        self.audio = switch("Audio only", p.get("audio_only", 0))
        self.format = entry("Format (yt-dlp -f)", p.get("format", "bv*[height<=?1080]+ba/b"))
        self.merge = entry("Container for merged video", p.get("merge_format", "mkv"))
        self.audio_fmt = entry("Audio format", p.get("audio_format", "opus"))
        self.template = entry("Filename template (empty = default)", p.get("output_template", ""))
        for r in (self.name, self.audio, self.format, self.merge, self.audio_fmt, self.template):
            g.add(r)
        page.add(g)
        e = Adw.PreferencesGroup(title="Extras",
                                 description="Default template: {feed}/%(upload_date>%Y-%m-%d)s - %(title).150B [%(id)s].%(ext)s")
        self.switches = {}
        for key, title in (("embed_metadata", "Embed metadata"), ("embed_thumbnail", "Embed thumbnail"),
                           ("embed_chapters", "Embed chapters"), ("embed_subs", "Embed subtitles"),
                           ("write_info_json", "Write .info.json"), ("write_thumbnail", "Write thumbnail file"),
                           ("write_description", "Write description file")):
            row = switch(title, p.get(key, 1 if key in ("embed_metadata", "embed_chapters") else 0))
            self.switches[key] = row
            e.add(row)
        self.subs = entry("Subtitle languages", p.get("sub_langs", "en.*"))
        self.sponsor = entry("SponsorBlock categories to mark (e.g. sponsor,selfpromo)", p.get("sponsorblock", ""))
        self.extra = entry("Extra yt-dlp arguments (JSON list)", p.get("extra_args_json", "[]"))
        for r in (self.subs, self.sponsor, self.extra):
            e.add(r)
        page.add(e)
        if p.get("id"):
            dg = Adw.PreferencesGroup()
            delete = Adw.ButtonRow(title="Delete Profile", css_classes=["destructive-action"])
            delete.connect("activated", self._delete)
            dg.add(delete)
            page.add(dg)

    def _save(self, *_: Any) -> None:
        name = self.name.get_text().strip()
        if not name:
            self.win.toast("A profile needs a name")
            return
        data: dict[str, Any] = {
            "name": name, "audio_only": int(self.audio.get_active()), "format": self.format.get_text().strip(),
            "merge_format": self.merge.get_text().strip(), "audio_format": self.audio_fmt.get_text().strip() or "opus",
            "output_template": self.template.get_text().strip(), "sub_langs": self.subs.get_text().strip() or "en.*",
            "sponsorblock": self.sponsor.get_text().strip(), "extra_args_json": self.extra.get_text().strip() or "[]",
        }
        data.update({k: int(r.get_active()) for k, r in self.switches.items()})
        if self.profile.get("id"):
            data["id"] = self.profile["id"]
        self.win.proxy.call("SaveProfile", json.dumps(data),
                            on_result=lambda _: (self.win.toast("Profile saved"), self.close()))

    def _delete(self, *_: Any) -> None:
        self.win.proxy.call("DeleteProfile", self.profile["id"],
                            on_result=lambda _: (self.win.toast("Profile deleted"), self.close()))
