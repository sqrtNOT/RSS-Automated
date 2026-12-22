"""Zoom: make the whole window bigger or smaller.

GTK has no single zoom switch, so a zoom level scales three things together: text (the font DPI
GTK uses for this app), icons (their CSS size) and thumbnails (their width)."""

from __future__ import annotations

from typing import Callable

from gi.repository import Gdk, Gtk

LEVELS = (0.5, 0.67, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
DEFAULT = 1.0
NORMAL_ICON_PX = 16
LARGE_ICON_PX = 32


def clamp(level: float) -> float:
    """The nearest level we offer (a hand-edited config may hold anything)."""
    try:
        level = float(level)
    except (TypeError, ValueError):
        return DEFAULT
    return min(LEVELS, key=lambda lv: abs(lv - level))


def step(level: float, direction: int) -> float:
    """The next level up (direction 1) or down (-1), stopping at the ends."""
    i = LEVELS.index(clamp(level)) + direction
    return LEVELS[max(0, min(len(LEVELS) - 1, i))]


def label(level: float) -> str:
    return f"{round(level * 100)}%"


class Zoom:
    """Applies a level to the display. `factor` is read by widgets that size themselves."""

    factor: float = DEFAULT  # class-wide: SizedPicture reads it

    def __init__(self, on_change: Callable[[float], None] | None = None):
        self.on_change = on_change
        display = Gdk.Display.get_default()
        self.settings = Gtk.Settings.get_for_display(display)
        dpi = self.settings.props.gtk_xft_dpi
        self.base_dpi = dpi if dpi and dpi > 0 else 96 * 1024  # GTK's unit: 1024 × dots per inch
        self.css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(display, self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.level = DEFAULT

    def set(self, level: float) -> None:
        level = clamp(level)
        changed = level != self.level
        self.level = Zoom.factor = level
        self.settings.props.gtk_xft_dpi = round(self.base_dpi * level)
        self.css.load_from_string(
            f"window {{ -gtk-icon-size: {round(NORMAL_ICON_PX * level)}px; }}\n"
            f".large-icons {{ -gtk-icon-size: {round(LARGE_ICON_PX * level)}px; }}\n")
        if changed and self.on_change:
            self.on_change(level)
