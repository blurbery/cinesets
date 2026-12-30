# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Guided setup (which libraries, which collections, an example) and the setup check, which must be safe to share."""
import builtins
import getpass
import json
import os
import time

import pytest
import requests

from cinesets import catalog, cli, config, doctor
from cinesets.servers import ServerError
from cinesets.store import save_json
from conftest import FakeServer, seed_index
from test_catalog_config import PICK_YML, keys_of, serve_libraries
from test_setup_certificate import Terminal

LIBRARIES = [{"Name": "Kids Films", "CollectionType": "movies"}, {"Name": "🎬 Films", "CollectionType": "movies"},
             {"Name": "TV", "CollectionType": "tvshows"}]


@pytest.fixture(autouse=True)
def no_environment(monkeypatch):
    for name in ("CINESETS_SERVER", "CINESETS_URL", "CINESETS_API_KEY", "CINESETS_CONFIG", "CINESETS_TMDB_API_KEY"):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------- setup
@pytest.fixture
def run_setup(tmp_path, monkeypatch):
    """Setup at a terminal, with these answers after the address. Returns the settings it wrote."""
    monkeypatch.setattr(cli, "detect_server", lambda url: (next(iter(config.SERVERS)), url, None))
    monkeypatch.setattr(cli, "ask_tmdb", lambda path: None)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "secret-key")
    monkeypatch.setattr(cli.sys, "stdin", Terminal())

    def run(*answers, libraries=LIBRARIES):
        serve_libraries(monkeypatch, lambda self, path: libraries)
        replies = iter(["192.0.2.10:8096", *answers])
        monkeypatch.setattr(builtins, "input", lambda prompt="": next(replies))
        cli.setup(str(tmp_path / "config.yml"))
        assert next(replies, None) is None, "setup asked fewer questions than expected"
        return config.load(str(tmp_path / "config.yml"))
    return run


def picked(cfg):
    return set(keys_of(catalog.picked(cfg, catalog.load(cfg))))


def test_setup_asks_which_libraries_to_use_and_in_what_order(run_setup, capsys):
    cfg = run_setup("4", "2,3", "3", "n")                       # 4 isn't there, so it asks again
    assert cfg["libraries"] == [{"name": "🎬 Films", "type": "movie"}, {"name": "TV", "type": "show"}]
    assert "Use numbers from 1 to 3" in capsys.readouterr().out


def test_enter_uses_every_library_and_the_starter_selection(run_setup):
    cfg = run_setup("", "", "n")
    assert [lib["name"] for lib in cfg["libraries"]] == ["Kids Films", "🎬 Films", "TV"]
    assert cfg["collections"]["sections"] == [] and cfg["collections"]["include"] == list(cli.STARTER)   # nothing later by itself
    assert picked(cfg) == set(cli.STARTER)


def test_the_starter_selection_fits_the_libraries(run_setup):
    cfg = run_setup("", "n", libraries=[LIBRARIES[2]])          # one library: nothing to choose there
    assert picked(cfg) == {k for k in cli.STARTER if k.startswith("s-")}


def test_every_collection_stays_open_to_new_ones(run_setup):
    assert run_setup("", "3", "n")["collections"] == {"sections": "all", "include": [], "exclude": []}


def test_choosing_starts_from_nothing(run_setup):
    colls = catalog.load(config.load(os.path.join(config.ROOT, "config.example.yml")))
    groups = [g for g, _ in catalog.sections({"order": config.DEFAULTS["order"]}, colls)]
    cfg = run_setup("", "2", *["a" if g == "kids" else "" for g in groups], "n")
    assert cfg["collections"] == {"sections": ["kids"], "include": [], "exclude": []}


def test_setup_shows_an_example_and_writes_nothing_to_the_server(run_setup, monkeypatch, capsys):
    srv = FakeServer()
    srv.add_library("Kids Films", [])
    srv.add_library("🎬 Films", [(f"m{n}", f"Film {n}", 2000 + n, "Movie", {"Tmdb": str(n)}) for n in range(1, 13)])
    srv.add_library("TV", [])
    real, made = cli.servers.connect, []

    def connect(cfg):                                          # the first is setup listing the libraries
        made.append(cfg)
        return real(cfg) if len(made) == 1 else srv
    monkeypatch.setattr(cli.servers, "connect", connect)
    monkeypatch.setattr("cinesets.engine.fetch_list", lambda slug, data, *a, **kw: [
        {"mediatype": "movie", "rank": n, "id": n, "title": f"Film {n}", "release_year": 2000 + n} for n in range(1, 13)])
    run_setup("2,3", "", "y")
    out = capsys.readouterr().out
    assert "Film 1, Film 2" in out and "1 would create" in out and srv.writes() == []


def test_an_example_that_fails_doesnt_undo_setup(run_setup, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Engine", lambda *a: (_ for _ in ()).throw(ServerError("no", 500)))
    assert run_setup("", "", "")["server"]["api_key"] == "secret-key"
    assert "Your settings are saved" in capsys.readouterr().out


# ---------------------------------------------------------------- picking
def write_pick(make_cfg, monkeypatch, extra, *answers):
    cfg = make_cfg(collections_yml=PICK_YML, extra=extra)
    path, replies = os.path.join(cfg["base_dir"], "config.yml"), iter(answers)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(replies))
    cli.pick(path)
    return config.load(path)["collections"]


def test_choosing_most_of_a_section_doesnt_sign_up_for_the_rest(make_cfg, monkeypatch):
    """charts, genres, universes and my-picks, in that order."""
    got = write_pick(make_cfg, monkeypatch, "collections: {sections: [], include: [m-new]}\n", "c", "1-3", "c", "1", "", "")
    assert got["sections"] == [] and set(got["include"]) == {"m-trending", "s-trending", "m-new", "m-action"}


def test_unrelated_answers_keep_the_sections_someone_signed_up_for(make_cfg, monkeypatch):
    mine = "collections: {sections: [genres, gone], include: [m-old], exclude: [m-comedy, m-older]}\n"
    got = write_pick(make_cfg, monkeypatch, mine, "", "", "a", "c", "")
    assert got == {"sections": ["genres", "universes", "gone"], "include": ["m-old"], "exclude": ["m-comedy", "m-older"]}
    assert write_pick(make_cfg, monkeypatch, "", "", "", "", "")["sections"] == "all"
    assert write_pick(make_cfg, monkeypatch, "", "", "n", "", "")["sections"] == ["charts", "universes", "my-picks"]


# ---------------------------------------------------------------- the check
def rows(cfg, server=None):
    found = doctor.report(cfg, server)
    assert json.loads(json.dumps(found)) == found
    assert all(set(r) == {"name", "status", "detail"} and r["status"] in ("ok", "warning", "error") for r in found)
    text = json.dumps(found)
    for private in ("test-key", "tmdb-secret", cfg["base_dir"], "127.0.0.1", config.ROOT):
        assert private not in text
    return {r["name"]: (r["status"], r["detail"]) for r in found}


def a_server():
    srv = FakeServer()
    srv.add_library("Movies", [])
    srv.add_library("TV Shows", [])
    return srv


def test_a_healthy_install(make_cfg):
    cfg = make_cfg(collections_yml=PICK_YML, extra="tmdb: {api_key: tmdb-secret}\n")
    seed_index(cfg, {"m1": ("One", 2001, "movie")})
    srv = a_server()
    got = rows(cfg, srv)
    assert {status for status, _ in got.values()} == {"ok"} and srv.writes() == []
    assert "1 title," in got["Library index"][1] and "7 of 7 picked" in got["Collections"][1]
    assert "Movies" in got["Libraries"][1] and "every 168 h: every picked collection" in got["Schedule"][1]


def test_without_a_server_nothing_goes_over_the_network(make_cfg, monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("a request"))
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("a request"))
    got = rows(make_cfg())
    assert "Connection" not in got and got["Library index"][0] == "warning"


def test_settings_that_need_fixing(make_cfg):
    cfg = make_cfg(collections_yml=PICK_YML, extra="collections: {sections: [genres, gone], include: [m-nope]}\nschedule: []\n")
    cfg["server"]["api_key"] = ""
    cfg["libraries"] = []
    got = rows(cfg)
    assert got["Server"][0] == got["Libraries"][0] == got["Schedule"][0] == "error"
    assert got["Collections"][0] == "warning" and "gone, m-nope" in got["Collections"][1]


def test_a_library_the_server_doesnt_have(make_cfg):
    srv = FakeServer()
    srv.add_library("Films", [])
    status, detail = rows(make_cfg(), srv)["Connection"]
    assert status == "error" and "Movies, TV Shows" in detail and "It has Films" in detail


@pytest.mark.parametrize("problem, words", [
    (requests.ConnectionError("http://127.0.0.1:8096 test-key"), "didn't answer (ConnectionError)"),
    (ServerError("GET http://127.0.0.1:8096 -> 401", 401), "API key down (HTTP 401)"),
    (ServerError("http://127.0.0.1 -> 500", 500), "HTTP 500"), (ServerError("certificate at 127.0.0.1"), "server.verify"),
    (KeyError("/private/path"), "couldn't be checked (KeyError)"),
])
def test_a_server_problem_is_reported_without_its_text(make_cfg, problem, words):
    srv = a_server()
    srv.library_folders = lambda: (_ for _ in ()).throw(problem)
    status, detail = rows(make_cfg(), srv)["Connection"]
    assert status != "ok" and words in detail and "/private/path" not in detail


def test_a_broken_collections_file_is_reported_without_its_path(make_cfg):
    cfg = make_cfg(collections_yml=PICK_YML)
    with open(cfg.path("custom_collections"), "w") as f:
        f.write("collections:\n  - {key: m-x, title: [oops\n")
    status, detail = rows(cfg)["Collections"]
    assert status == "error" and "near line" in detail


def test_what_the_scheduler_couldnt_do(make_cfg):
    cfg = make_cfg(collections_yml=PICK_YML, extra="schedule: [{every_hours: 24, all: true}, {every_hours: 6, only: m-typo}]\n")
    assert rows(cfg)["Schedule"][0] == "warning" and "m-typo" in rows(cfg)["Schedule"][1]
    assert "Scheduled runs" not in rows(cfg)
    save_json(os.path.join(cfg.path("data_dir"), "schedule.json"), {cli.job_name(cfg["schedule"][0]): {
        "at": time.time() - 7200, "ok": False, "status": "partial", "failed": ["m-new", "m-bttf"], "retry": ["m-bttf"]}})
    status, detail = rows(cfg)["Scheduled runs"]
    assert status == "warning" and "Need attention: m-new (" in detail and "Being tried again: m-bttf" in detail


def test_a_dashboard_with_another_environment_than_the_scheduler(make_cfg, monkeypatch):
    cfg = make_cfg()
    doctor.note_scheduler(cfg)
    assert rows(cfg)["Scheduler and dashboard"][0] == "ok"
    monkeypatch.setenv("CINESETS_TMDB_API_KEY", "tmdb-secret")
    monkeypatch.setattr(doctor, "__version__", "9.0.0")
    monkeypatch.setattr(doctor.time, "tzname", ("XST", "XDT"))
    status, detail = rows(cfg)["Scheduler and dashboard"]
    assert status == "warning"
    assert "9.0.0" in detail and "XST" in detail and "CINESETS_TMDB_API_KEY is set only for this one" in detail
    with open(os.path.join(cfg.path("data_dir"), "scheduler.json")) as f:
        assert "tmdb-secret" not in f.read()


def test_lists_that_are_failing(make_cfg):
    cfg = make_cfg(collections_yml=PICK_YML.replace("title: New}", "title: New, lists: [someone/new, someone/old]}"))
    save_json(os.path.join(cfg.path("data_dir"), "lists", "someone@new.json"),
              {"at": time.time() - 3 * 86400, "rows": [], "failing": time.time()})
    status, detail = rows(cfg)["Lists"]
    assert status == "warning" and "1 of 2 MDBList lists read so far" in detail and "someone/new" in detail


def check(monkeypatch, cfg, srv):
    monkeypatch.setattr(cli.servers, "connect", lambda cfg: srv)
    monkeypatch.setattr("sys.argv", ["cinesets", "check", "--config", os.path.join(cfg["base_dir"], "config.yml")])
    try:
        cli.main()
    except SystemExit as e:
        return e.code
    return 0


def test_the_check_command(make_cfg, monkeypatch, capsys):
    cfg, srv = make_cfg(collections_yml=PICK_YML), a_server()
    before = sorted(os.listdir(cfg["base_dir"]))
    assert check(monkeypatch, cfg, srv) == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8096" in out and "test-key" not in out and "Check: 0 to fix, 1 to look at" in out
    assert srv.writes() == [] and sorted(os.listdir(cfg["base_dir"])) == before
    srv.libraries.clear()
    assert check(monkeypatch, cfg, srv) == 1


def test_the_check_never_shows_a_sign_in_from_the_address(make_cfg, monkeypatch, capsys):
    cfg = make_cfg(collections_yml=PICK_YML)
    monkeypatch.setenv("CINESETS_URL", "https://me:hunter2@media.example.com")
    check(monkeypatch, cfg, a_server())
    out = capsys.readouterr().out
    assert "Checking https://media.example.com." in out and "hunter2" not in out


def test_the_check_needs_a_config(tmp_path, monkeypatch):
    assert "cinesets setup" in check(monkeypatch, {"base_dir": str(tmp_path)}, None)
