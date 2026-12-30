# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""The dashboard's collections and lists: keys, names, the order of lists, Undo, a library that changes underneath it,
and the notes the page filters by. All against in-memory servers and lists."""
import datetime
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

from cinesets import activity, config, web
from cinesets.engine import Engine
from cinesets.servers import ServerError
from cinesets.store import load_json, save_json
from conftest import FakeServer

YML = ("collections:\n"
       "  - {key: m-a, group: charts, type: movie, title: Alpha, lists: [u/one], limit: 1}\n"
       "  - {key: m-spooky, group: seasonal, type: movie, title: Spooky, lists: [u/two], active: ['10-01', '11-01']}\n")
FILMS = {"u/one": 1, "u/two": 2, "u/three": 3}


@pytest.fixture
def app(make_cfg, tmp_path, monkeypatch):
    rows = lambda slug, *a, **kw: [{"id": FILMS[slug], "mediatype": "movie", "title": slug}]
    monkeypatch.setattr("cinesets.engine.fetch_list", rows)
    monkeypatch.setattr(web, "fetch_list", rows)
    monkeypatch.setattr(Engine, "poster_for", lambda *args: None)
    make_cfg(collections_yml=YML, extra="defaults: {min_items: 1}\n")
    server = FakeServer()
    server.add_library("Movies", [(f"i{n}", f"Film {n}", 2000 + n, "Movie", {"Tmdb": str(n)}) for n in (1, 2, 3)])
    server.add_library("TV Shows", [])
    for item in server.items.values():
        item["BackdropImageTags"] = ["tag"]
    with closing(web.Dashboard(str(tmp_path / "config.yml"), server=server)) as dashboard:
        yield dashboard


def make(app, title, *lists, limit=1):
    return app.add({"collection": {"title": title, "section": "charts", "type": "movie", "lists": list(lists),
                                   "limit": limit}})["key"]


def on_page(app, key):
    return next(c for s in app.collections()["sections"] for c in s["collections"] if c["key"] == key)


def refused(status, words, call, *args):
    with pytest.raises(web.Problem, match=words) as e:
        call(*args)
    assert e.value.status == status


# ---------------------------------------------------------------- keys and names
def test_a_key_with_a_record_or_a_setting_is_never_given_to_a_new_collection(app):
    save_json(app.engine.state_file, {"m-list": {"id": "7", "name": "Movies - Gone"}, "m-list-2": {"artwork": "chosen"}})
    with open(app.cfg_path, "a") as f:
        f.write("limits: {collections: {m-list-3: 5}}\n")
    assert make(app, "日本映画", "u/one") == "m-list-4"
    app.remove_custom({"key": "m-list-4"})
    assert make(app, "韓国映画", "u/one") == "m-list-5"                       # nor one removed a moment ago


def test_a_new_collection_waits_for_a_run_to_finish(app):
    with app.engine.lock():
        refused(409, "in progress", make, app, "New", "u/one")
        app.add({"key": "m-a", "lists": ["u/two"]})                        # lists don't need a key
    assert make(app, "New", "u/one") == "m-new"


def test_names_already_in_use_are_refused_and_nothing_is_written(app):
    refused(400, r"'Movies - Alpha' \(m-a\)", make, app, "ALPHA ", "u/one")
    assert not os.path.exists(app.cfg.path("custom_collections"))
    key = make(app, "Mine", "u/one")
    app.engine.run("apply", [app.coll(key)], 1)
    app.remove_custom({"key": key})
    refused(400, "remove --only m-mine", make, app, "Mine", "u/two")        # still on the server under that name
    refused(400, "remove --only m-mine", app.set_text, {"key": "m-a", "title": "Mine"})
    assert app.coll("m-a")["name"] == "Movies - Alpha"


def test_a_removed_collection_comes_back_as_the_same_one(app):
    make(app, "First", "u/one")
    key = make(app, "Mine", "u/two")
    make(app, "Last", "u/three")
    app.engine.run("apply", [app.coll(key)], 1)
    before, custom = dict(app.coll(key)), app.cfg.path("custom_collections")
    text = open(custom).read()
    app.remove_custom({"key": key})
    assert app.add({"restore": key}) == {"key": key, "restored": True}
    assert open(custom).read() == text and dict(app.coll(key)) == before
    result = app.engine.run("apply", [app.coll(key)], 1)
    assert result.ok and not result.created
    refused(409, "can't be put back", app.add, {"restore": key})


# ---------------------------------------------------------------- the order of lists
def test_a_list_put_back_goes_where_it_was_unless_the_order_changed(app):
    key = make(app, "Mine", "u/one", "u/two", "u/three")
    lists = lambda: app.coll(key)["lists"]
    app.remove_custom({"key": key, "list": "u/one"})
    app.remove_custom({"key": key, "list": "u/two"})
    assert app.add({"key": key, "lists": ["u/one"]})["lists"] == ["u/one", "u/three"]   # in any order of undoing
    app.add({"key": key, "lists": ["u/two"]})
    assert lists() == ["u/one", "u/two", "u/three"]
    app.remove_custom({"key": key, "list": "u/one"})
    app.add({"key": key, "order": ["u/three", "u/two"]})
    app.add({"key": key, "lists": ["u/one"]})
    assert lists() == ["u/three", "u/two", "u/one"]


def test_moving_a_list_changes_which_titles_fit(app):
    key = make(app, "Mine", "u/one", "u/two")
    assert app.matched(app.coll(key)) == ["i1"]
    out = app.add({"key": key, "order": ["u/two", "u/one"], "expected": ["u/one", "u/two"]})
    assert out["lists"] == ["u/two", "u/one"] and app.matched(app.coll(key)) == ["i2"]
    for order, expected in ((["u/one", "u/two"], ["u/one", "u/two"]), (["u/one"], None), (["u/one", "u/one"], None),
                            ("u/one", None), ([1, 2], None)):               # changed elsewhere, or not these lists
        refused(409, "Reload", app.add, {"key": key, "order": order, "expected": expected})
    assert app.coll(key)["lists"] == ["u/two", "u/one"]


def test_priority_overrides_can_move_a_builtin_source_but_cannot_remove_it(app):
    app.add({"key": "m-a", "lists": ["u/two", "u/three"]})
    assert on_page(app, "m-a")["movable_lists"] == ["u/one", "u/two", "u/three"]
    app.add({"key": "m-a", "order": ["u/three", "u/one", "u/two"]})
    assert app.coll("m-a")["lists"] == ["u/three", "u/one", "u/two"]
    refused(409, "Reload", app.add, {"key": "m-a", "order": ["u/three", "u/two"]})
    refused(400, "not added", app.remove_custom, {"key": "m-a", "list": "u/one"})
    app.remove_custom({"key": "m-a", "list": "u/three"})
    assert app.coll("m-a")["lists"] == ["u/one", "u/two"]
    assert app.add({"key": "m-a", "lists": ["u/three"]})["lists"] == ["u/three", "u/one", "u/two"]


# ---------------------------------------------------------------- a library read again, and other changes underneath
def test_a_library_read_by_a_run_reaches_the_open_dashboard(app):
    srv, coll = app.engine.srv, app.coll("m-a")
    assert app.artwork({"key": "m-a"})["candidates"][0]["id"] == "i1"
    app.provisional["m-a"], app.provisional_tiles["m-a"] = (False, "i1"), ["i1"]
    del srv.items["i1"]
    srv.items["i9"] = {**srv.items["i2"], "Id": "i9", "Name": "New copy", "ProviderIds": {"Tmdb": "1"}}
    Engine(app.cfg, srv).get_index(force=True)                             # as a run does, in its own process
    assert app.check_list({"list": "u/one"})["in_library"]["movie"] == 1
    assert app.artwork({"key": "m-a"})["candidates"] == [{"id": "i9", "name": "New copy", "year": 2002}]
    assert not app.provisional and not app.provisional_tiles
    assert app.pick_for(coll, {}, app.cfg["posters"]) == "i9"
    refused(404, "not in your library", app.known_item, "i1")


def test_a_damaged_index_leaves_the_last_good_one(app):
    before = app.index
    for text in ("{", "[]", "{}"):
        with open(app.engine.index_file, "w") as f:
            f.write(text)
        assert app.matched(app.coll("m-a")) == ["i1"] and app.index is before


def test_titles_are_matched_again_when_a_saved_list_changes(app, monkeypatch):
    coll, asked = app.coll("m-a"), []
    monkeypatch.setattr("cinesets.engine.fetch_list", lambda *a, **kw: asked.append(a) or [{"id": 1 + (len(asked) > 1), "mediatype": "movie"}])
    assert app.matched(coll) == app.matched(coll) == ["i1"] and len(asked) == 1
    save_json(os.path.join(app.engine.data, "lists", "u@one.json"), {"at": time.time(), "rows": []})
    assert app.matched(coll) == ["i2"] and len(asked) == 2


def test_refreshing_the_library_by_hand(app):
    app.index["built"] = 5
    app.engine.srv.items["i4"] = {**app.engine.srv.items["i1"], "Id": "i4"}
    out = app.refresh_library()
    assert out["library"] == app.collections()["library"] and out["library"]["titles"] == 4
    assert time.time() - out["library"]["built"] < 60
    good = app.index
    app.engine.srv.libraries.clear()
    refused(502, "last copy", app.refresh_library)
    assert app.index is good and len(load_json(app.engine.index_file, None)["items"]) == 4
    with app.engine.lock():
        refused(409, "in progress", app.refresh_library)


@pytest.mark.parametrize("cause, words", [("busy", "in progress"), ("unknown", "missing"), ("down", "connection")])
def test_library_failure_keeps_lists_and_blocks_use_of_the_old_index(app, monkeypatch, cause, words):
    path = Path(app.cfg_path)
    original = path.read_text()
    app.collections()
    changed = original.replace(", {name: TV Shows, type: show}", "")
    path.write_text(changed.replace("Movies", "Unknown") if cause == "unknown" else changed)
    srv = app.engine.srv
    folders = srv.library_folders

    def down():
        raise ServerError("unreachable", 503)

    if cause == "down":
        monkeypatch.setattr(srv, "library_folders", down)
    with app.engine.lock() if cause == "busy" else nullcontext():
        response = app.collections()
        assert response["sections"] and words in response["library"]["problem"]
        for call, body in [(app.preview, {"key": "m-a"}), (app.match_details, {"key": "m-a"}),
                           (app.review_changes, {}), (app.restore, {"key": "m-a"}),
                           (app.start_run, {"command": "apply"}), (app.choose, {"key": "m-a", "action": "auto"})]:
            refused(409, "library", call, body)
        assert not srv.writes()
    if cause == "down":
        monkeypatch.setattr(srv, "library_folders", folders)
    path.write_text(changed)
    assert app.refresh_library()["library"]["titles"] == 3
    assert "problem" not in app.collections()["library"]
    assert app.matched(app.coll("m-a")) == ["i1"]


def test_dashboard_can_start_without_a_usable_library(app):
    path = Path(app.cfg_path)
    original = path.read_text()
    path.write_text(original.replace("Movies", "Unknown"))
    with closing(web.Dashboard(app.cfg_path, server=app.engine.srv)) as cold:
        assert "missing" in cold.collections()["library"]["problem"]
        path.write_text(original)
        assert cold.collections()["library"]["titles"] == 3


def test_restore_keeps_the_run_lock_but_releases_unrelated_edits(app, monkeypatch):
    coll = app.coll("m-a")
    srv = app.engine.srv
    app.engine.run("apply", [coll], 1)
    box, = srv.collections.values()
    box["members"] = ["i2", "i3"]
    app.engine.run("apply", [coll], 1)
    snap = app.run_history()["restore"][0]
    preview = app.restore(snap)
    entered, release = threading.Event(), threading.Event()
    add = srv.add_items

    def hold(cid, batch):
        entered.set()
        assert release.wait(5)
        return add(cid, batch)

    monkeypatch.setattr(srv, "add_items", hold)
    with ThreadPoolExecutor(max_workers=2) as pool:
        restoring = pool.submit(app.restore, dict(snap, confirm=True, revision=preview["revision"]))
        try:
            assert entered.wait(2)
            saving = pool.submit(app.set_text, {"key": "m-spooky", "subtitle": "Saved"})
            saving.result(timeout=2)
            assert not restoring.done() and app.coll("m-spooky")["subtitle"] == "Saved"
            refused(409, "in progress", app.refresh_library)
        finally:
            release.set()
        restoring.result(timeout=2)
    assert sorted(box["members"]) == ["i2", "i3"]


# ---------------------------------------------------------------- the settings file and the server
def test_runs_get_the_config_file_the_dashboard_opened(app, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with closing(web.Dashboard("config.yml", server=app.engine.srv)) as other:
        monkeypatch.chdir(config.ROOT)
        assert other.run_command("plan")[-2:] == ["--config", os.path.join(os.path.realpath(tmp_path), "config.yml")] or (
            os.path.samefile(other.run_command("plan")[-1], tmp_path / "config.yml"))
        assert os.path.isabs(other.run_command("plan")[-1]) and other.info()["address"] == "127.0.0.1:8096"


def test_another_server_in_config_needs_a_restart(app):
    assert app.settings()["restart"] is None
    text = open(app.cfg_path).read()
    with open(app.cfg_path, "w") as f:
        f.write(text.replace("127.0.0.1:8096", "192.0.2.10:8096"))
    assert "Restart" in app.settings()["restart"]
    for call, body in ((app.artwork, {"key": "m-a"}), (app.check_list, {"list": "u/one"}), (app.refresh_library, {}),
                       (app.choose, {"key": "m-a", "action": "choose", "item": "i1"})):
        refused(409, "Restart", call, body)
    with open(app.cfg_path, "w") as f:
        f.write(text)
    assert app.settings()["restart"] is None and app.artwork({"key": "m-a"})["candidates"]


# ---------------------------------------------------------------- what the page filters by
def test_collections_say_how_they_are(app, monkeypatch):
    save_json(app.engine.state_file, {"m-a": {"id": "7", "name": "Movies - Alpha"}, "m-spooky": {"artwork": "chosen"}})
    monkeypatch.setattr(activity, "latest", lambda data: {"m-a": {"status": "below", "reason": "3 of 8"}})
    alpha, spooky = on_page(app, "m-a"), on_page(app, "m-spooky")
    assert alpha["on_server"] and not spooky["on_server"]
    assert alpha["latest"] == {"status": "below", "reason": "3 of 8"} and spooky["latest"] is None
    assert alpha["season"] is None and spooky["season"]["from"].endswith("-10-01")


@pytest.mark.parametrize("window, today, expected", [
    (("10-01", "11-01"), "2026-12-30", ("2027-10-01", "2027-11-01", False)),
    (("10-01", "11-01"), "2026-10-01", ("2026-10-01", "2026-11-01", True)),
    (("10-01", "11-01"), "2026-11-01", ("2026-10-01", "2026-11-01", True)),
    (("11-20", "01-06"), "2026-12-30", ("2026-11-20", "2027-01-06", True)),
    (("11-20", "01-06"), "2027-01-06", ("2026-11-20", "2027-01-06", True)),
    (("11-20", "01-06"), "2027-01-07", ("2027-11-20", "2028-01-06", False)),
    (("02-10", "02-29"), "2027-02-01", ("2027-02-10", "2027-02-28", False)),
    (("02-29", "03-05"), "2027-03-02", ("2027-03-01", "2027-03-05", True)),
    (("02-29", "02-29"), "2026-12-30", ("2028-02-29", "2028-02-29", False)),
])
def test_season_dates(window, today, expected):
    today = datetime.date.fromisoformat(today)
    out = web.season({"active": list(window)}, today)
    assert (out["from"], out["to"], out["now"]) == expected
    assert out["now"] == web.catalog.in_season({"active": list(window)}, today)
