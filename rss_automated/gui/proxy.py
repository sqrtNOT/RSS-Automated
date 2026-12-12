"""Asynchronous D-Bus client for the GUI: calls never block the main loop."""

from __future__ import annotations

import json
from typing import Any, Callable

from gi.repository import Gio, GLib

from .. import DBUS_IFACE, DBUS_NAME, DBUS_PATH
from ..dbus_api import SIGNATURES, SLOW_METHODS, ensure_daemon, remote_message

OnResult = Callable[[Any], None]
OnError = Callable[[str], None]


class DaemonProxy:
    def __init__(self, on_error: OnError):
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.default_error = on_error
        self._subs: list[int] = []

    def ensure_running(self) -> None:
        ensure_daemon(self.conn)

    def call(self, method: str, *args: Any, on_result: OnResult | None = None, on_error: OnError | None = None) -> None:
        in_sig, out_sig = SIGNATURES[method]
        params = GLib.Variant(in_sig, args) if in_sig != "()" else None
        timeout = 600_000 if method in SLOW_METHODS else 30_000

        def done(conn: Gio.DBusConnection, res: Gio.AsyncResult) -> None:
            try:
                value = conn.call_finish(res)
            except GLib.Error as e:
                (on_error or self.default_error)(remote_message(e))
                return
            if on_result is None:
                return
            if out_sig is None:
                on_result(None)
                return
            v = value.unpack()[0]
            if out_sig == "(s)":
                try:
                    v = json.loads(v)
                except json.JSONDecodeError:
                    pass
            on_result(v)

        self.conn.call(DBUS_NAME, DBUS_PATH, DBUS_IFACE, method, params,
                       GLib.VariantType(out_sig) if out_sig else None, Gio.DBusCallFlags.NONE, timeout, None, done)

    def subscribe(self, signal_name: str, handler: Callable[..., None]) -> None:
        def cb(_conn, _sender, _path, _iface, _name, params: GLib.Variant) -> None:
            handler(*(params.unpack() if params is not None else ()))

        self._subs.append(self.conn.signal_subscribe(
            DBUS_NAME, DBUS_IFACE, signal_name, DBUS_PATH, None, Gio.DBusSignalFlags.NONE, cb))

    def watch_name(self, on_appeared: Callable[[], None], on_vanished: Callable[[], None]) -> None:
        Gio.bus_watch_name_on_connection(self.conn, DBUS_NAME, Gio.BusNameWatcherFlags.NONE,
                                         lambda *_: on_appeared(), lambda *_: on_vanished())
