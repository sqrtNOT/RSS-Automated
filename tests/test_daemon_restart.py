"""A client newer than the running service restarts it so the database gets migrated."""

import sqlite3

import pytest

from rss_automated import dbus_api, paths
from rss_automated.db import SCHEMA_VERSION, Database


def make_db(version):
    path = paths.db_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    Database(path).close()
    c = sqlite3.connect(path)
    c.execute(f"PRAGMA user_version = {version}")
    c.close()
    return path


class FakeBus:
    """Stands in for the session bus and the service: a new service migrates on start."""

    def __init__(self, running):
        self.running = running
        self.calls = []

    def has_owner(self, _conn):
        return self.running

    def stop(self, _conn, _wait):
        self.calls.append("quit")
        self.running = False

    def start(self, _conn, _wait):
        self.calls.append("start")
        self.running = True
        make_db(SCHEMA_VERSION)


@pytest.fixture
def bus(monkeypatch):
    def install(running):
        fake = FakeBus(running)
        monkeypatch.setattr(dbus_api, "name_has_owner", fake.has_owner)
        monkeypatch.setattr(dbus_api, "_stop_daemon", fake.stop)
        monkeypatch.setattr(dbus_api, "_start_daemon", fake.start)
        return fake
    return install


def test_schema_behind():
    assert not dbus_api.schema_behind()  # no database yet
    make_db(1)
    assert dbus_api.schema_behind()
    make_db(SCHEMA_VERSION)
    assert not dbus_api.schema_behind()


def test_current_service_is_left_alone(bus):
    make_db(SCHEMA_VERSION)
    fake = bus(running=True)
    dbus_api.ensure_daemon(None)
    assert fake.calls == []


def test_outdated_service_is_restarted_and_migrates(bus):
    make_db(1)
    fake = bus(running=True)
    dbus_api.ensure_daemon(None)
    assert fake.calls == ["quit", "start"]
    assert not dbus_api.schema_behind()


def test_service_that_never_migrates_reports_an_error(bus, monkeypatch):
    make_db(1)
    fake = bus(running=True)
    fake.start = lambda _c, _w: fake.calls.append("start")
    monkeypatch.setattr(dbus_api, "_start_daemon", fake.start)
    monkeypatch.setattr(dbus_api, "MIGRATE_WAIT_S", 0.3)
    with pytest.raises(dbus_api.DaemonError, match="didn't update the database"):
        dbus_api.ensure_daemon(None)
