"""Application entry point: `rss-automated [--view review]`."""

from __future__ import annotations

import sys
from pathlib import Path

import os

import gi


def _disable_a11y_if_unavailable() -> None:
    """Without at-spi2-core there is no accessibility bus and GTK warns on every start.
    Nothing can use accessibility then anyway, so turn GTK's hookup off quietly."""
    if "GTK_A11Y" in os.environ:
        return
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for method in ("NameHasOwner", "ListActivatableNames"):
            args = GLib.Variant("(s)", ("org.a11y.Bus",)) if method == "NameHasOwner" else None
            res = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", method,
                                args, None, Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
            if res is True or (isinstance(res, list) and "org.a11y.Bus" in res):
                return
        os.environ["GTK_A11Y"] = "none"
    except Exception:  # noqa: BLE001 - never block startup over this
        pass


_disable_a11y_if_unavailable()
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from .. import APP_ID  # noqa: E402

VIEWS = ("review", "downloads", "downloaded", "failed", "all")


class App(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.add_main_option("view", 0, GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
                             "Open a view: " + ", ".join(VIEWS), "VIEW")
        self.add_main_option("add", 0, GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
                             "Open the Add Feed dialog with this URL", "URL")
        self.window = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_path(str(Path(__file__).with_name("style.css")))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        icons = Path(__file__).resolve().parents[2] / "data" / "icons"
        if icons.is_dir():
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(icons))
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        for action, accels in (("app.quit", ["<Control>q"]), ("win.add-feed", ["<Control>n"]),
                               ("win.refresh-all", ["F5", "<Control>r"]), ("win.search", ["<Control>f"]),
                               ("win.preferences", ["<Control>comma"]), ("win.shortcuts", ["<Control>question"]),
                               ("win.zoom-in", ["<Control>plus", "<Control>equal", "<Control>KP_Add"]),
                               ("win.zoom-out", ["<Control>minus", "<Control>KP_Subtract"]),
                               ("win.zoom-reset", ["<Control>0", "<Control>KP_0"])):
            self.set_accels_for_action(action, accels)

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        opts = command_line.get_options_dict().end().unpack()
        self.activate()
        if self.window:
            view = opts.get("view")
            if view in VIEWS:
                self.window.select_view((view, None))
            if opts.get("add"):
                from .dialogs import AddFeedDialog
                AddFeedDialog(self.window, opts["add"]).present(self.window)
        return 0

    def do_activate(self) -> None:
        if self.window is None:
            from .window import MainWindow
            try:
                self.window = MainWindow(self)
            except Exception as e:  # noqa: BLE001 - show a readable error, keep the traceback on stderr
                import traceback
                traceback.print_exc()
                dialog = Adw.AlertDialog(heading="RSS-automated couldn't start", body=str(e))
                dialog.add_response("ok", "Quit")
                win = Adw.ApplicationWindow(application=self)
                dialog.connect("response", lambda *_: self.quit())
                win.present()
                dialog.present(win)
                return
        self.window.present()


def main() -> int:
    return App().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
