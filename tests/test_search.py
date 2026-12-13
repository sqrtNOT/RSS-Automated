"""Search covers all of an item's text, including its channels' names, and drives the sidebar filter."""

from rss_automated import db

from test_service import subscribe

CH_L = "UC" + "l" * 22
CH_S = "UC" + "s" * 22
CH_X = "UC" + "x" * 22


def setup(service):
    fl, _ = subscribe(service, CH_L, [("leafvid0001", "He finally admitted it")], policy="manual")
    service.db.execute("UPDATE feeds SET title = 'Leaflit & Asari' WHERE id = ?", (fl,))
    fs, _ = subscribe(service, CH_S, [("slimevid001", "Kinen's Song"), ("slimevid002", "Other song")], policy="manual")
    service.db.execute("UPDATE feeds SET title = 'Slimecore Radio' WHERE id = ?", (fs,))
    service.db.execute("UPDATE items SET description = 'Main channel: https://www.youtube.com/@LeaflitAsari' "
                       "WHERE canonical_key = 'youtube:slimevid001'")
    fx, _ = subscribe(service, CH_X, [("othervid001", "Unrelated")], policy="manual")
    service.db.execute("UPDATE feeds SET title = 'Someone Else' WHERE id = ?", (fx,))
    return fl, fs, fx


def titles(service, text, view="all", **scope):
    return sorted(r["title"] for r in db.list_items(service.db, view, search=text, **scope))


def test_search_matches_channel_name_and_text_inside_links(service):
    setup(service)
    # Her own channel by name, and another channel's video that links to her.
    assert titles(service, "leaflit") == ["He finally admitted it", "Kinen's Song"]


def test_search_is_case_insensitive_and_needs_every_word(service):
    setup(service)
    assert titles(service, "KINEN") == ["Kinen's Song"]
    assert titles(service, "slimecore song") == ["Kinen's Song", "Other song"]
    assert titles(service, "slimecore unrelated") == []


def test_search_treats_wildcards_literally(service):
    setup(service)
    assert titles(service, "%") == []
    assert titles(service, "_") == []


def test_search_matches_for_sidebar(service):
    fl, fs, fx = setup(service)
    m = db.search_matches(service.db, "leaflit")
    assert m["feeds"] == {fl: 1, fs: 1}
    assert m["named"] == {fl}
    assert fx not in m["feeds"]


def test_search_within_a_view_and_count_only(service):
    fl, fs, _ = setup(service)
    assert titles(service, "leaflit", "feed", feed_id=fs) == ["Kinen's Song"]
    assert db.list_items(service.db, "all", search="leaflit", count_only=True) == 2
    assert db.list_items(service.db, "review", search="leaflit", count_only=True) == 0

