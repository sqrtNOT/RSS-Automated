"""D-Bus interface shared by the daemon, CLI and GUI (spec section 9).

Structured arguments travel as JSON strings to keep the interface small and stable.
"""

from __future__ import annotations

import json
from typing import Any

from . import DBUS_IFACE, DBUS_NAME, DBUS_PATH

ERROR_NAME = "io.github.rss_automated.Error"

INTROSPECTION_XML = f"""
<node>
  <interface name="{DBUS_IFACE}">
    <method name="PreviewFeed"><arg type="s" name="url" direction="in"/><arg type="s" name="result" direction="out"/></method>
    <method name="AddFeed">
      <arg type="s" name="url" direction="in"/><arg type="s" name="options" direction="in"/>
      <arg type="x" name="feed_id" direction="out"/>
    </method>
    <method name="UpdateFeed"><arg type="x" name="feed_id" direction="in"/><arg type="s" name="options" direction="in"/></method>
    <method name="RemoveFeed"><arg type="x" name="feed_id" direction="in"/></method>
    <method name="Refresh"><arg type="ax" name="feed_ids" direction="in"/></method>
    <method name="Backfill"><arg type="x" name="feed_id" direction="in"/><arg type="s" name="result" direction="out"/></method>
    <method name="SetItemState">
      <arg type="ax" name="item_ids" direction="in"/><arg type="s" name="action" direction="in"/>
      <arg type="s" name="args" direction="in"/>
    </method>
    <method name="MarkAllRead">
      <arg type="s" name="view" direction="in"/><arg type="s" name="scope" direction="in"/>
      <arg type="x" name="count" direction="out"/>
    </method>
    <method name="QueueControl"><arg type="s" name="action" direction="in"/><arg type="x" name="item_id" direction="in"/></method>
    <method name="Import">
      <arg type="s" name="kind" direction="in"/><arg type="s" name="path" direction="in"/>
      <arg type="s" name="options" direction="in"/><arg type="s" name="result" direction="out"/>
    </method>
    <method name="Export"><arg type="s" name="kind" direction="in"/><arg type="s" name="path" direction="in"/>
      <arg type="x" name="count" direction="out"/></method>
    <method name="GetStatus"><arg type="s" name="status" direction="out"/></method>
    <method name="SaveProfile"><arg type="s" name="profile" direction="in"/><arg type="x" name="id" direction="out"/></method>
    <method name="DeleteProfile"><arg type="x" name="id" direction="in"/></method>
    <method name="SetConfig">
      <arg type="s" name="section" direction="in"/><arg type="s" name="key" direction="in"/>
      <arg type="s" name="value" direction="in"/>
    </method>
    <method name="MoveInQueue"><arg type="x" name="item_id" direction="in"/><arg type="x" name="before_id" direction="in"/></method>
    <method name="RetryAllFailed"><arg type="x" name="count" direction="out"/></method>
    <method name="DismissAllFailed"><arg type="x" name="count" direction="out"/></method>
    <method name="CheckYtDlp"><arg type="s" name="result" direction="out"/></method>
    <method name="UpdateYtDlp"><arg type="s" name="channel" direction="in"/><arg type="s" name="output" direction="out"/></method>
    <method name="SelfTest"><arg type="s" name="result" direction="out"/></method>
    <method name="Quit"/>
    <signal name="ItemsChanged"><arg type="ax" name="item_ids"/></signal>
    <signal name="FeedsChanged"><arg type="ax" name="feed_ids"/></signal>
    <signal name="ProfilesChanged"/>
    <signal name="DownloadProgress">
      <arg type="x" name="item_id"/><arg type="d" name="percent"/><arg type="s" name="speed"/><arg type="s" name="eta"/>
    </signal>
    <signal name="DownloadFinished"><arg type="x" name="item_id"/><arg type="b" name="ok"/><arg type="s" name="error"/></signal>
    <signal name="RefreshStarted"/>
    <signal name="RefreshFinished"><arg type="s" name="stats"/></signal>
    <signal name="StatusChanged"><arg type="s" name="status"/></signal>
  </interface>
</node>
"""

# Method name -> (input signature, output signature)
SIGNATURES = {
    "PreviewFeed": ("(s)", "(s)"),
    "AddFeed": ("(ss)", "(x)"),
    "UpdateFeed": ("(xs)", None),
    "RemoveFeed": ("(x)", None),
    "Refresh": ("(ax)", None),
    "Backfill": ("(x)", "(s)"),
    "SetItemState": ("(axss)", None),
    "MarkAllRead": ("(ss)", "(x)"),
    "QueueControl": ("(sx)", None),
    "Import": ("(sss)", "(s)"),
    "Export": ("(ss)", "(x)"),
    "GetStatus": ("()", "(s)"),
    "SaveProfile": ("(s)", "(x)"),
    "DeleteProfile": ("(x)", None),
    "SetConfig": ("(sss)", None),
    "SelfTest": ("()", "(s)"),
    "CheckYtDlp": ("()", "(s)"),
    "UpdateYtDlp": ("(s)", "(s)"),
    "MoveInQueue": ("(xx)", None),
    "RetryAllFailed": ("()", "(x)"),
    "DismissAllFailed": ("()", "(x)"),
    "Quit": ("()", None),
}

# Methods that may take a while (network, yt-dlp); clients should use a long timeout.
SLOW_METHODS = {"PreviewFeed", "AddFeed", "Backfill", "Import", "SelfTest", "CheckYtDlp", "UpdateYtDlp"}


class DaemonError(RuntimeError):
    pass


class Client:
    """Synchronous client used by the CLI. The GUI uses the same calls asynchronously."""

    def __init__(self, autostart: bool = True):
        from gi.repository import Gio

        self.Gio = Gio
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if autostart:
            ensure_daemon(self.conn)

    def call(self, method: str, *args: Any) -> Any:
        from gi.repository import GLib

        in_sig, out_sig = SIGNATURES[method]
        timeout = 600_000 if method in SLOW_METHODS else 30_000
        try:
            res = self.conn.call_sync(
                DBUS_NAME, DBUS_PATH, DBUS_IFACE, method, GLib.Variant(in_sig, args) if args or in_sig != "()" else None,
                GLib.VariantType(out_sig) if out_sig else None, self.Gio.DBusCallFlags.NONE, timeout, None)
        except GLib.Error as e:
            raise DaemonError(remote_message(e)) from None
        if out_sig is None:
            return None
        value = res.unpack()[0]
        if out_sig == "(s)":
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value


def remote_message(err: Exception) -> str:
    """Strip GDBus's 'GDBus.Error:name: ' prefix from a remote error."""
    from gi.repository import Gio

    msg = getattr(err, "message", str(err))
    try:
        Gio.DBusError.strip_remote_error(err)
        msg = err.message
    except Exception:  # noqa: BLE001
        pass
    return msg.split(": ", 1)[-1] if msg.startswith("GDBus.Error:") else msg


def name_has_owner(conn: Any) -> bool:
    from gi.repository import GLib

    res = conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                         GLib.Variant("(s)", (DBUS_NAME,)), GLib.VariantType("(b)"), 0, 5000, None)
    return bool(res.unpack()[0])


def ensure_daemon(conn: Any, wait_s: float = 15.0) -> None:
    """Start the daemon if nothing owns the bus name: D-Bus activation first
    (works once the service file is installed), else spawn it directly. A running
    service that is older than this code (the database schema is behind) is restarted."""
    import time

    if name_has_owner(conn):
        if not schema_behind():
            return
        # The service is an older build than this client (it was upgraded but never
        # restarted), so the database hasn't been migrated. Restart it on the new code.
        _stop_daemon(conn, wait_s)
    _start_daemon(conn, wait_s)
    deadline = time.time() + MIGRATE_WAIT_S
    while schema_behind():
        if time.time() > deadline:
            raise DaemonError("the background service didn't update the database; "
                              "see `journalctl --user -u rss-automated`")
        time.sleep(0.2)


MIGRATE_WAIT_S = 120.0


def schema_behind() -> bool:
    """True when the database exists and is on an older schema than this code."""
    import sqlite3

    from . import paths
    from .db import SCHEMA_VERSION

    path = paths.db_file()
    if not path.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _stop_daemon(conn: Any, wait_s: float) -> None:
    import time

    from gi.repository import GLib

    try:
        conn.call_sync(DBUS_NAME, DBUS_PATH, DBUS_IFACE, "Quit", None, None, 0, 5000, None)
    except GLib.Error:
        pass
    deadline = time.time() + wait_s
    while name_has_owner(conn):
        if time.time() > deadline:
            raise DaemonError("the background service is an older version and didn't stop; "
                              "run `systemctl --user restart rss-automated`")
        time.sleep(0.2)


def _start_daemon(conn: Any, wait_s: float) -> None:
    import subprocess
    import sys
    import time

    from gi.repository import GLib

    try:
        conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "StartServiceByName",
                       GLib.Variant("(su)", (DBUS_NAME, 0)), GLib.VariantType("(u)"), 0, int(wait_s * 1000), None)
        return
    except GLib.Error:
        pass
    subprocess.Popen([sys.executable, "-m", "rss_automated.daemon"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if name_has_owner(conn):
            return
        time.sleep(0.2)
    raise DaemonError("the background service did not start; see `journalctl --user -u rss-automated`")
