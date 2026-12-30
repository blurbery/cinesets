# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Exercise the review API, application preflight and recovery against the real engine and fake servers."""
import os
import time

import pytest

from cinesets import activity, catalog, lists, matches, review, tmdb, web
from cinesets.engine import Engine, Result
from cinesets.store import load_json, save_json
from test_run_results import setup_run, days_from_today, seasonal
from test_web import site  # noqa: F401


def test_review_and_second_identical_apply(site):
    call, cfg, server, app, _ = site
    status, preview = call("/api/review", {})
    assert status == 200 and preview["verified"]
    assert all(r["status"] == "created" for r in preview["rows"])
    assert server.writes() == []
    key = preview["rows"][0]["key"]
    assert call("/api/run", {"command": "apply", "keys": [], "review": preview["review"]})[0] == 409
    assert call("/api/run", {"command": "apply", "keys": [key], "review": "expired"})[0] == 409
    colls = catalog.load(cfg)
    app.engine.approval = app.pending_review
    assert app.engine.run("apply", colls, 2).created == len(colls)
    app.engine.approval = None
    server.calls.clear()
    assert all(r["status"] == "unchanged" for r in call("/api/review", {})[1]["rows"])
    assert app.engine.run("apply", colls, 2).unchanged == len(colls)
    assert server.writes() == []
    assert call("/api/history")[1]["success"]
    assert call("/api/check")[1]["checks"]


@pytest.mark.parametrize("change", ["members", "target", "state", "limits", "catalogue"])
def test_review_rechecked_before_first_write(make_cfg, change):
    cfg, server, engine = setup_run(make_cfg)
    colls = catalog.load(cfg)
    engine.run("apply", colls, 2)
    first = next(iter(server.collections.values()))
    first["members"] = ["m1"]
    _, proof = review.batch(engine, colls)
    assert list(proof["rows"]) == ["m-one"]
    if change == "members":
        first["members"].append("m2")
    elif change == "target":
        cfg["server"]["url"] = "http://example.invalid"
    elif change == "state":
        state = load_json(engine.state_file, {})
        state["m-one"]["artwork"] = "chosen"
        save_json(engine.state_file, state)
    elif change == "limits":
        cfg["limits"]["most"] = 1
    else:
        colls[0]["name"] = "Other"
    server.calls.clear()
    engine.approval = proof
    assert not engine.run("apply", colls[:1], 2).ok
    assert not server.writes()


def test_review_is_bounded_and_refuses_unpicked(site, monkeypatch):
    call, cfg, server, app, _ = site
    monkeypatch.setattr(review, "BATCH", 1)
    data = call("/api/review", {})[1]
    assert len(data["rows"]) == 1 and data["remaining"]
    tail = call("/api/review", {"keys": data["remaining"], "review": data["review"]})[1]
    assert not tail["remaining"] and len(app.pending_review["rows"]) == 2
    assert call("/api/review", {"keys": ["missing"]})[0] == 400
    assert not server.writes()


def test_matches_and_strict_overrides(site):
    call, cfg, server, app, _ = site
    key = "m-bttf"
    details = call("/api/matches", {"key": key})[1]
    assert details["final"] == 3 and details["source"] == 3
    excluded = call("/api/matches", {"key": key, "action": "exclude", "item": "m1"})[1]
    assert excluded["final"] == 2 and excluded["excluded"] == 1
    assert len(call("/api/review", {"keys": [key]})[1]["rows"][0]["add"]) == 2
    assert call("/api/matches", {"key": key, "search": "Future"})[1]["results"]
    assert call("/api/matches", {"key": key, "action": "pin", "item": "m1"})[1]["final"] == 3
    assert not server.writes()


def test_conflicting_provider_id_is_optional(make_cfg):
    cfg, server, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    coll["titles"] = [("Back to the Future", 1985, 999)]
    index = engine.get_index()
    index["movie"]["tmdb"]["105"] = "m1"
    detail = {}
    assert engine.resolve(coll, index, detail)[0] == ["m1"]
    assert "different" in detail["rows"][0]["method"]
    matches.change(engine.data, coll["key"], "strict", True, index, "movie")
    assert not engine.resolve(coll, index, detail)[0]
    matches.change(engine.data, coll["key"], "pin", "m1", index, "movie")
    assert engine.resolve(coll, index)[0] == ["m1"]


def test_recovery_persists_and_does_not_clobber_later_edits(site):
    call, cfg, server, app, _ = site
    coll = app.coll("m-bttf")
    app.engine.run("apply", [coll], 2)
    call("/api/matches", {"key": coll["key"], "action": "exclude", "item": "m1"})
    app.engine.run("apply", [coll], 2)
    other = web.Dashboard(app.cfg_path, server=server)
    try:
        saved = other.run_history()["restore"][0]
        assert "Future" in other.restore(saved)["add"][0]
        members = next(iter(server.collections.values()))["members"]
        members.append("manual")
        server.calls.clear()
        with pytest.raises(web.Problem, match="later edits"):
            other.restore({**saved, "confirm": True})
        assert not server.writes()
        members.remove("manual")
        other.restore({**saved, "confirm": True})
        assert "m1" in next(iter(server.collections.values()))["members"]
    finally:
        other.close()


def test_deletion_only_preview_and_recovery(make_cfg):
    cfg, server, engine = setup_run(make_cfg, seasonal([days_from_today(-2), days_from_today(2)]))
    coll = catalog.load(cfg)[0]
    engine.run("apply", [coll], 2)
    original = next(iter(server.collections))
    coll["active"] = [days_from_today(-9), days_from_today(-3)]
    server.calls.clear()
    result, proof = review.batch(engine, [coll])
    assert result.deleted == 1 and not server.writes()
    engine.approval = proof
    assert engine.run("apply", [coll], 2).deleted == 1
    engine.approval = None
    snap = activity.snapshots(engine.data)[0]
    assert review.restore(engine, coll, snap["token"], False)["deleted"]
    review.restore(engine, coll, snap["token"], True)
    assert len(server.collections) == 1 and original not in server.collections


def test_incomplete_sources_never_replace_good_replies(tmp_path, monkeypatch):
    path = str(tmp_path / "lists" / "x@y.json")
    good = [{"mediatype": "movie", "id": 1}]
    save_json(path, {"rows": good, "at": 0})
    monkeypatch.setattr(lists.requests, "get", lambda *a, **k: type("Reply", (), {
        "json": staticmethod(lambda: good + [{}]), "status_code": 200}))
    assert lists.fetch_list("x/y", str(tmp_path)) == good
    assert load_json(path, None)["rows"] == good
    client = tmdb.Client("fake")
    for body in ({}, {"parts": []}, {"parts": [{"id": 1, "title": "A"}, {}]}):
        monkeypatch.setattr(client, "get", lambda path: body)
        with pytest.raises(tmdb.Problem):
            client.collection(1)


def test_history_bounded_and_no_raw_logs(make_cfg, monkeypatch):
    cfg, server, engine = setup_run(make_cfg)
    monkeypatch.setattr(activity, "RUNS", 2)
    for _ in range(3):
        engine.run("apply", catalog.load(cfg), 2)
    assert len(activity.history(engine.data)) == 2
    assert "test-key" not in str(activity.report(cfg))
    assert activity.latest(engine.data)["m-one"]["status"] == "unchanged"


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_capped_lists_and_detailed_plan_agree_with_apply(make_cfg, monkeypatch, kind):
    cfg, server, engine = setup_run(make_cfg, kind=kind)
    index = engine.get_index()
    index["movie"]["tmdb"] = {"1": "m1", "2": "m2", "3": "m3"}
    save_json(engine.index_file, index)
    coll = dict(catalog.load(cfg)[0], titles=[], lists=["x/one", "x/two"], limit=2)
    for slug, ids in (("one", [1, 2]), ("two", [2, 3])):
        save_json(os.path.join(engine.data, "lists", "x@" + slug + ".json"),
                  {"at": time.time(), "rows": [{"mediatype": "movie", "id": i} for i in ids]})
    detail = {}
    assert engine.resolve(coll, index, detail) == (["m1", "m2"], 4, 3)
    assert (detail["unique"], detail["matched"], detail["final"]) == (3, 3, 2)
    preview, approval = review.batch(engine, [coll])
    assert preview.created == 1 and len(preview.rows[coll["key"]]["add"]) == 2
    engine.approval = approval
    assert engine.run("apply", [coll], 2).created == 1
    assert set(next(iter(server.collections.values()))["members"]) == {"m1", "m2"}


def test_scheduled_removal_waits_for_source_to_recover(make_cfg, monkeypatch):
    cfg, server, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).created == 1
    engine.scheduled = True
    changed = dict(coll, lists=["x/gone"], titles=[], limit=3)
    monkeypatch.setattr(engine, "resolve", lambda *a: (["m1", "m2"], 2, 2))
    server.calls.clear()
    result = engine.run("apply", [changed], 2)
    assert result.retry_keys == ["m-one"] and server.writes() == []
    assert "stale" in activity.latest(engine.data)["m-one"]["reason"]


def test_refresh_library_route(site):
    call, cfg, server, app, _ = site
    server.add_library("Movies", [("f1", "New Title", 2000, "Movie", {"Tmdb": "1"})])
    server.add_library("TV Shows", [])
    status, body = call("/api/library", {})
    assert status == 200 and body["library"]["titles"] == 1 and not server.writes()


def test_cli_details_and_retry_scope(make_cfg, monkeypatch, capsys):
    from cinesets import cli
    cfg, server, engine = setup_run(make_cfg)
    monkeypatch.setattr(cli.servers, "connect", lambda c: server)
    def command(*args):
        monkeypatch.setattr("sys.argv", ["cinesets", *args, "--config", os.path.join(cfg["base_dir"], "config.yml")])
        cli.main()
    command("plan", "--details")
    assert "2 would create" in capsys.readouterr().out and not server.writes()
    failed = Result("apply")
    failed.note("m-two", "failed", "Try again", retry=True)
    activity.record(engine, failed)
    command("apply", "--retry-failed")
    assert [s["Name"] for s in server.collections.values()] == ["Movies - Two"]
    command("plan", "--details")
    assert "1 would create, 1 unchanged" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="no failed collections"):
        command("apply", "--retry-failed")


def test_only_server_approved_keys_reach_the_child(site, monkeypatch):
    call, cfg, server, app, _ = site
    approved = call("/api/review", {})[1]
    requests = []
    class Child:
        stdout = ()
        def wait(self):
            return 0
    def start(argv, env, **kwargs):
        requests.append((argv, load_json(env["CINESETS_REVIEW"], None)))
        return Child()
    monkeypatch.setattr(web.subprocess, "Popen", start)
    request = {"command": "apply", "keys": ["m-bttf"], "review": approved["review"]}
    assert call("/api/run", request)[0] == 200
    argv, proof = requests[0]
    assert argv[-2:] == ["--only", "m-bttf"] and list(proof["rows"]) == ["m-bttf"]
    child = Engine(cfg, server)
    child.approval = proof
    assert child.run("apply", [app.coll("m-bttf")], 2).ok and len(server.collections) == 1
    assert call("/api/run", request)[0] == 409


def test_cannot_restore_to_another_server_at_the_same_address(make_cfg):
    cfg, server, engine = setup_run(make_cfg)
    server.server_id = "original"
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    coll["active"] = [days_from_today(-5), days_from_today(-1)]
    assert engine.run("apply", [coll], 2).deleted == 1
    server.server_id = "replacement"
    server.calls.clear()
    token = activity.snapshots(engine.data)[0]["token"]
    with pytest.raises(ValueError, match="another server"):
        review.restore(engine, coll, token, True)
    assert not server.writes()


def test_interactive_matching_does_not_wait_through_rate_limits(make_cfg, monkeypatch):
    cfg, server, engine = setup_run(make_cfg)
    engine.patient = False
    calls = []
    class Busy:
        status_code = 429
        headers = {"Retry-After": "120"}
    def fetch(*args, **kwargs):
        calls.append(args)
        return Busy()
    monkeypatch.setattr(lists.requests, "get", fetch)
    monkeypatch.setattr(lists.time, "sleep", lambda delay: pytest.fail("interactive request slept"))
    with pytest.raises(RuntimeError, match="429"):
        engine.resolve({"key": "m-first", "kind": "movie", "lists": ["u/one", "u/two"]}, engine.get_index())
    assert len(calls) == 1


def test_unavailable_listing_disables_entire_review(make_cfg, monkeypatch):
    from cinesets.servers import ServerError
    cfg, server, engine = setup_run(make_cfg)
    def unavailable():
        raise ServerError("unavailable", 503)
    monkeypatch.setattr(engine, "collections_by_id", unavailable)
    result, proof = review.batch(engine, catalog.load(cfg))
    assert not result.listed and result.unknown == 2 and not proof["rows"]
    assert not server.writes()


def test_existing_install_gets_actionable_upgrade_instructions(site):
    call, cfg, server, app, _ = site
    app.engine.run("apply", [app.coll("m-bttf")], 2)
    save_json(app.engine.server_file, None)
    server.calls.clear()
    code, response = call("/api/review", {})
    assert code == 409 and "adopt --only" in response["error"]
    assert not server.writes()


def test_change_during_poster_render_stops_the_reviewed_run(make_cfg, monkeypatch, tmp_path):
    cfg, server, engine = setup_run(make_cfg)
    colls = catalog.load(cfg)
    _, engine.approval = review.batch(engine, colls)
    engine.approval["files"] = activity.revisions(str(tmp_path / "config.yml"), cfg)
    def draw(*args):
        (tmp_path / "config.yml").write_text("collections: {sections: []}")
        return None
    monkeypatch.setattr(engine, "poster_for", draw)
    assert not engine.run("apply", colls, 2).ok
    assert not server.writes()
