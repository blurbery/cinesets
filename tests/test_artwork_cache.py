# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Artwork when a cached poster or dashboard selection is no longer current."""
import os

import pytest

from cinesets import web
from conftest import FakeServer, seed_index

YML = """collections:
  - {key: m-a, group: genres, type: movie, title: A, lists: [x/one], limit: 3, backdrop_title: First}
"""


@pytest.fixture
def dashboard(make_cfg, monkeypatch):
    cfg = make_cfg(collections_yml=YML)
    seed_index(cfg, {"m1": ("First", 2000, "movie"), "m2": ("Second", 2001, "movie"), "m3": ("Third", 2002, "movie")})
    srv = FakeServer("emby")
    app = web.Dashboard(os.path.join(cfg["base_dir"], "config.yml"), server=srv)
    try:
        app.index["movie"]["imdb"].update({f"tt{i}": f"m{i}" for i in range(1, 4)})
        rows = [{"mediatype": "movie", "imdb_id": f"tt{i}"} for i in range(1, 4)]
        monkeypatch.setattr("cinesets.engine.fetch_list", lambda slug, data, patient=True: rows)
        yield app
    finally:
        app.close()


def test_plain_poster_gets_artwork_when_the_library_does(dashboard):
    app = dashboard
    coll = app.coll("m-a")
    state = {}
    for available in (False, True):
        app.index["items"]["m1"]["b"] = available
        app.engine.poster_for(coll, ["m1"], app.index, state, set())
        assert state["m-a"]["backdrop_item"] == ("m1" if available else None)


def test_automatic_before_apply_discards_the_unrendered_choice(dashboard):
    app = dashboard
    coll = app.coll("m-a")
    with app.changing_state() as state:
        app.engine.poster_for(coll, ["m1", "m2"], app.index, state, set())
    assert app.read_state()["m-a"]["backdrop_item"] == "m1"
    app.choose({"key": "m-a", "action": "choose", "item": "m2"})
    app.choose({"key": "m-a", "action": "auto"})
    state = app.read_state()
    assert app.pick_for(coll, state, app.cfg["posters"]) == "m1"
    app.engine.poster_for(coll, ["m1", "m2"], app.index, state, set())
    assert state["m-a"]["backdrop_item"] == "m1"


def test_saved_limit_changes_candidates_in_the_same_session(dashboard):
    app = dashboard
    assert len(app.candidates(app.coll("m-a"))) == 3
    app.save({"posters": {}, "limits": {"most": 1}})
    assert [c["id"] for c in app.candidates(app.coll("m-a"))] == ["m1"]
