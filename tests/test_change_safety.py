# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Failures between a preview, a server write and its reply."""
import contextlib
import datetime
import os
from pathlib import Path
import runpy
import time
from unittest.mock import Mock

import pytest
import requests

from cinesets import activity, catalog, cli, doctor, lists, matches, review, tmdb
from cinesets.engine import Engine, WrongServer
from cinesets.servers import ServerError
from cinesets.store import load_json, save_json
from test_run_results import ITEMS, setup_run


def test_scoped_jobs_confirm_only_the_recorded_id(make_cfg, capsys):
    cfg, srv, engine = setup_run(make_cfg)
    one, two = catalog.load(cfg)
    assert engine.run("apply", [one], 2).ok
    personal = srv.add_collection(two["name"], ["personal"])
    before = load_json(engine.state_file, {})
    os.remove(engine.server_file)
    srv.calls.clear()
    assert engine.run("plan", [two], 2).stopped
    assert cli.run_job({"every_hours": 6, "only": two["key"]}, cfg, engine).stopped
    out = capsys.readouterr().out
    assert out.count("adopt --only m-one") == 2 and "adopt --all" not in out
    assert doctor.ownership(cfg, srv)[0] == doctor.ERROR
    for selection, broad in (([one], True), ([one, two], False), ([two], False)):
        with pytest.raises(WrongServer):
            engine.adopt(selection, broad=broad)
        assert not os.path.exists(engine.server_file)
    engine.adopt([one])
    assert load_json(engine.state_file, {}) == before and not srv.writes()
    assert doctor.ownership(cfg, srv)[0] == doctor.OK
    assert engine.run("apply", [two], 2).blocked == 1
    assert srv.collections[personal]["members"] == ["personal"]
    assert "id" not in load_json(engine.state_file, {})[two["key"]]


def test_check_detects_a_replaced_server_without_printing_its_address(make_cfg):
    cfg, srv, engine = setup_run(make_cfg)
    srv.server_id = "first"
    assert engine.run("apply", catalog.load(cfg), 2).ok
    srv.server_id = "replacement"
    srv.calls.clear()
    check = next(r for r in doctor.report(cfg, srv) if r["name"] == "Ownership")
    assert check["status"] == "error" and cfg["server"]["url"] not in check["detail"]
    assert not srv.writes()


def test_match_preferences_are_scoped_to_the_verified_server(make_cfg):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    coll["titles"] = coll["titles"][:2]
    key = coll["key"]
    save_json(str(Path(engine.data) / "matches.json"), {key: {"pins": ["m3"], "exclude": ["m2"]}})
    srv.server_id = "first"
    index = engine.get_index(strict=True)
    assert engine.resolve(coll, index)[0] == ["m1", "m2"]
    matches.change(engine.data, key, "pin", "m3", index, "movie")
    matches.change(engine.data, key, "exclude", "m1", index, "movie")
    cfg["server"]["url"] = "http://new.example"
    assert engine.resolve(coll, engine.get_index(strict=True))[0] == ["m3", "m2"]
    srv.server_id = "second"
    srv.add_library("Movies", [(i, name, year, "Movie", {}) for i, (name, year, _) in ITEMS.items()])
    srv.add_library("TV Shows", [])
    assert engine.resolve(coll, engine.get_index(strict=True))[0] == ["m1", "m2"]


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
@pytest.mark.parametrize("case", ["missing", "skipped_add", "skipped_remove", "normal"])
@pytest.mark.parametrize("mode", ["direct", "scheduled", "reviewed"])
def test_replacements_must_stick_even_above_the_minimum(make_cfg, monkeypatch, kind, case, mode):
    cfg, srv, engine = setup_run(make_cfg, kind=kind)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box = next(iter(srv.collections.values()))
    srv.add_item("old", "Old")
    box["members"] = ["m1", "m2", "old"]
    if mode == "reviewed":
        _, engine.approval = review.batch(engine, [coll])
    if case == "missing":
        draw = engine.poster_for

        def render(*args):
            srv.items.pop("m3")
            return draw(*args)
        monkeypatch.setattr(engine, "poster_for", render)
    elif case == "skipped_add":
        monkeypatch.setattr(srv, "add_items", lambda *a: 0)
    elif case == "skipped_remove":
        monkeypatch.setattr(srv, "remove_items", lambda *a: 0)
    if mode == "scheduled":
        result = cli.run_job({"only": coll["key"]}, cfg, engine)
    else:
        result = engine.run("apply", [coll], 2)
    if case == "normal":
        assert result.ok and sorted(box["members"]) == ["m1", "m2", "m3"]
    else:
        assert not result.ok and "old" in box["members"]
        assert not activity.history(engine.data)[0]["ok"]
        if mode != "reviewed":
            assert result.retry_keys == [coll["key"]]
        if case == "skipped_remove":
            token = activity.snapshots(engine.data)[0]["token"]
            assert len(review.restore(engine, coll, token, False)["remove"]) == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_refusal_keeps_fresh_franchise_and_protects_stale_one(make_cfg, monkeypatch, reverse):
    cfg, srv, engine = setup_run(make_cfg)
    cfg["tmdb"] = {"api_key": "fake"}
    colls = catalog.load(cfg)
    for n, coll in enumerate(colls, 10):
        coll["tmdb_collections"] = [n]
        coll["titles"] = [(t, y, i) for i, (t, y, _) in enumerate(ITEMS.values(), 1) if i <= 2]
    films = {i: (t, f"{y}-01-01") for i, (t, y, _) in enumerate(ITEMS.values(), 1)}
    engine.scheduled = True
    monkeypatch.setattr(tmdb.Client, "collection", lambda *a: films)
    assert engine.run("apply", colls, 2).ok
    save_json(str(Path(engine.data) / "tmdb/collection-10.json"),
              {"at": time.time() - 2 * tmdb.COLLECTION_TTL, "films": [[k, *v] for k, v in films.items()]})
    refused = Mock(side_effect=tmdb.Refused("refused"))
    monkeypatch.setattr(tmdb.Client, "collection", refused)
    result = engine.run("apply", colls[::-1] if reverse else colls, 2)
    assert refused.call_count == 1 and result.failed_keys == ["m-one"]
    assert all(sorted(box["members"]) == ["m1", "m2", "m3"] for box in srv.collections.values())
    assert result.rows["m-two"]["status"] == "unchanged"


@pytest.mark.parametrize("cached", [False, True])
def test_mixed_list_checks_agree_and_bad_rows_preserve_the_cache(tmp_path, monkeypatch, cached):
    good = {"mediatype": "movie", "id": 1}
    rows = [good, {"mediatype": "episode", "id": 2}]
    verdict = runpy.run_path(str(Path(__file__).parent / "e2e/check_lists.py"))["verdict"]
    args = ([("m-one", "universes", "movie")], datetime.date.today())
    assert verdict("u/l", rows, *args) is None
    with pytest.raises(ValueError):
        lists.usable_rows(rows[1:])
    assert verdict("u/l", rows[1:], *args)
    reply = Mock(status_code=200)
    reply.json.return_value = rows
    fetch = Mock(return_value=reply)
    monkeypatch.setattr(lists.requests, "get", fetch)
    path = str(tmp_path / "lists/u@l.json")
    if cached:
        save_json(path, {"at": time.time(), "rows": rows})
    assert lists.fetch_list("u/l", str(tmp_path), patient=False) == [good]
    assert fetch.call_count == int(not cached)
    save_json(path, {"at": 0, "rows": rows})
    reply.json.return_value = [{"mediatype": "movie", "id": 3}, {}]
    assert verdict("u/l", reply.json(), *args)
    assert lists.fetch_list("u/l", str(tmp_path), patient=False) == [good]


def test_loss_of_dashboard_reader_records_the_completed_write(make_cfg, monkeypatch):
    cfg, srv, engine = setup_run(make_cfg)
    reader, writer = os.pipe()
    create = srv.create_collection

    def disconnect(*args):
        cid, took = create(*args)
        assert not activity.history(engine.data)[0]["ok"]
        os.close(reader)
        return cid, took

    monkeypatch.setattr(srv, "create_collection", disconnect)
    with contextlib.suppress(BrokenPipeError), os.fdopen(writer, "w", buffering=1) as out:
        with contextlib.redirect_stdout(out):
            engine.run("apply", catalog.load(cfg), 2)
    entry, = activity.history(engine.data)
    assert entry["stopped"] and not entry["ok"] and entry["rows"]["m-one"]["status"] == "created"
    assert load_json(engine.state_file, {})["m-one"]["id"] in srv.collections


def test_a_run_never_evicts_its_own_recovery_points(make_cfg):
    cfg, srv, engine = setup_run(make_cfg)
    for n in range(100):
        activity.remember(engine, {"key": str(n), "name": "One"}, str(n), "One", ["a"], ["b"], [], [])
    assert len(activity.snapshots(engine.data)) == 100
    engine.run("apply", catalog.load(cfg), 2)
    for n in range(60):
        activity.remember(engine, {"key": str(n), "name": "One"}, str(n), "One", ["b"], ["c"], [], [])
    assert len(activity.snapshots(engine.data)) == 60


@pytest.mark.parametrize("method", ["add_items", "remove_items"])
@pytest.mark.parametrize("reapplied", [False, True])
def test_interrupted_restore_requires_checkpoint_or_original_state(make_cfg, monkeypatch, method, reapplied):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box = next(iter(srv.collections.values()))
    srv.add_item("old", "Old")
    box["members"] = ["m1", "old"]
    assert engine.run("apply", [coll], 2).ok
    token = activity.snapshots(engine.data)[0]["token"]
    preview = review.restore(engine, coll, token, False)
    real = getattr(srv, method)

    def lost_reply(*args):
        real(*args)
        raise ServerError("no reply", 503)

    with monkeypatch.context() as m:
        m.setattr(srv, method, lost_reply)
        with pytest.raises(ServerError):
            review.restore(engine, coll, token, True)
    assert not activity.history(engine.data)[0]["ok"]
    fresh = Engine(cfg, srv)
    if reapplied:
        assert cli.run_job({"only": coll["key"]}, cfg, fresh).ok
        assert sorted(box["members"]) == sorted(ITEMS)
    box["members"].append("manual")
    srv.calls.clear()
    with pytest.raises(ValueError, match="later edits"):
        review.restore(fresh, coll, token, True)
    assert not srv.writes()
    box["members"].remove("manual")
    if not reapplied:
        with pytest.raises(ValueError, match="after preview"):
            review.restore(fresh, coll, token, True, preview["revision"])
    retry = review.restore(fresh, coll, token, False)
    review.restore(fresh, coll, token, True, retry["revision"])
    assert sorted(box["members"]) == ["m1", "old"]
    assert activity.history(engine.data)[0]["ok"]


def test_recreate_resumes_after_lost_create_reply(make_cfg):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    engine.remove([coll["key"]], [coll])
    token = activity.snapshots(engine.data)[0]["token"]
    srv.timeout_on_create = True
    with pytest.raises(requests.Timeout):
        review.restore(engine, coll, token, True)
    srv.timeout_on_create = False
    assert len(srv.collections) == 1
    review.restore(Engine(cfg, srv), coll, token, True)
    box, = srv.collections.values()
    assert box["Name"] == coll["name"] and set(box["members"]) == set(ITEMS)


def test_restore_rechecks_membership_after_a_slow_index_refresh(make_cfg, monkeypatch):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box = next(iter(srv.collections.values()))
    srv.add_item("old", "Old")
    box["members"] = ["m1", "old"]
    assert engine.run("apply", [coll], 2).ok
    token = activity.snapshots(engine.data)[0]["token"]
    preview = review.restore(engine, coll, token, False)
    refresh = engine.get_index

    def edit(**kwargs):
        box["members"].append("manual")
        return refresh(**kwargs)

    srv.calls.clear()
    monkeypatch.setattr(engine, "get_index", edit)
    with pytest.raises(ValueError):
        review.restore(engine, coll, token, True, preview["revision"])
    assert not srv.writes() and "old" not in box["members"]


def test_legacy_ledger_without_a_surviving_id_gives_safe_next_steps(make_cfg):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    os.remove(engine.server_file)
    srv.collections.clear()
    srv.calls.clear()
    with pytest.raises(WrongServer, match="back up.*forget KEY"):
        engine.check_server(load_json(engine.state_file, {}))
    with pytest.raises(WrongServer, match="forget KEY"):
        engine.adopt([coll])
    engine.forget([coll["key"]])
    assert not srv.writes() and engine.run("apply", [coll], 2).created == 1


@pytest.mark.parametrize("changed", ["none", "title", "folder", "bound", "first_run"])
def test_address_rules_follow_only_verified_titles_once(make_cfg, changed):
    cfg, srv, engine = setup_run(make_cfg)
    key = catalog.load(cfg)[0]["key"]
    srv.add_library("Movies", [(i, n, y, "Movie", {}) for i, (n, y, _) in ITEMS.items()])
    srv.add_library("TV Shows", [])
    index = engine.get_index(strict=True)
    matches.change(engine.data, key, "exclude", "m1", index, "movie")
    matches.change(engine.data, key, "pin", "m3", index, "movie")
    if changed == "first_run":
        os.remove(engine.server_file)
    elif changed == "title":
        srv.items["m1"]["Name"] = "A different title"
    elif changed == "folder":
        srv.libraries["Movies"] = "new"
    elif changed == "bound":
        save_json(engine.server_file, dict(engine.server_now(), id="different"))
    srv.server_id = "stable"
    rules = matches.rules(engine.data, key, engine.get_index(strict=True))
    verified = changed in ("none", "first_run")
    assert rules["exclude"] == (["m1"] if verified else [])
    assert rules["pins"] == (["m3"] if verified else [])
    srv.server_id = "replacement"
    assert not matches.rules(engine.data, key, engine.get_index(strict=True))["pins"]


@pytest.mark.parametrize("legacy", [True, False])
def test_recovery_follows_id_across_addresses_but_never_across_servers(make_cfg, legacy):
    cfg, srv, engine = setup_run(make_cfg)
    srv.server_id = "stable"
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box, = srv.collections.values()
    box["members"] = ["m1", "m2"]
    assert engine.run("apply", [coll], 2).ok
    if legacy:
        rows = activity.snapshots(engine.data)
        rows[0].pop("server_type")
        save_json(str(Path(engine.data, "recovery.json")), rows)
    cfg["server"]["url"] = "http://new.example"
    token = activity.report(cfg, engine.server_now())["restore"][0]["token"]
    assert engine.run("apply", [coll], 2).ok
    assert activity.report(cfg)["restore"][0]["token"] == token
    assert not activity.report(cfg, dict(engine.server_now(), id="other"))["restore"]
    assert not activity.report(cfg, dict(engine.server_now(), type="other"))["restore"]
    review.restore(engine, coll, token, True)
    assert sorted(box["members"]) == ["m1", "m2"]


def test_interrupted_recreation_can_start_again_after_seasonal_deletion(make_cfg, monkeypatch):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    engine.remove([coll["key"]], [coll])
    token = activity.snapshots(engine.data)[0]["token"]
    with monkeypatch.context() as patch:
        patch.setattr(srv, "add_items", Mock(side_effect=ServerError("no reply", 503)))
        with pytest.raises(ServerError):
            review.restore(engine, coll, token, True)
        patch.setattr("cinesets.engine.in_season", lambda active: False)
        seasonal = dict(coll, active=["10-01", "11-01"])
        assert Engine(cfg, srv).run("apply", [seasonal], 2).deleted == 1
    review.restore(Engine(cfg, srv), coll, token, True)
    box, = srv.collections.values()
    assert sorted(box["members"]) == sorted(ITEMS)


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_large_restore_verifies_whole_requests_and_rejects_partial_batches(make_cfg, monkeypatch, kind):
    cfg, srv, engine = setup_run(make_cfg, kind=kind)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box, = srv.collections.values()
    old = [f"x{i}" for i in range(150)]
    for iid in old:
        srv.add_item(iid, iid)
    box["members"] = old.copy()
    assert engine.run("apply", [coll], 2).ok
    token = activity.snapshots(engine.data)[0]["token"]
    add = srv.add_items

    def lost(cid, batch):
        assert len(batch) == 40
        add(cid, batch)
        raise ServerError("no reply", 503)

    srv.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(srv, "add_items", lost)
        with pytest.raises(ServerError):
            review.restore(engine, coll, token, True)
    one = box["members"].pop()
    with pytest.raises(ValueError, match="later edits"):
        review.restore(engine, coll, token, True)
    box["members"].append(one)
    review.restore(Engine(cfg, srv), coll, token, True)
    assert set(box["members"]) == set(old)
    assert len(srv.writes()) == 5


def test_interrupted_apply_can_be_inspected_but_not_restored_blindly(make_cfg, monkeypatch):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box, = srv.collections.values()
    box["members"] = ["m1"]
    add = srv.add_items

    def partial(cid, ids):
        add(cid, ids[:1])
        raise ServerError("no reply", 503)

    monkeypatch.setattr(srv, "add_items", partial)
    assert not engine.run("apply", [coll], 2).ok
    token = activity.snapshots(engine.data)[0]["token"]
    srv.calls.clear()
    change = review.restore(engine, coll, token, False)
    assert change["blocked"] and "interrupted" in change["reason"] and len(change["remove"]) == 1
    with pytest.raises(ValueError, match="interrupted"):
        review.restore(engine, coll, token, True, change["revision"])
    assert not srv.writes()


@pytest.mark.parametrize("limit,cached", [(3, True), (2, True), (3, False)])
def test_stale_list_can_neither_remove_titles_nor_overfill_a_collection(make_cfg, monkeypatch, limit, cached):
    cfg, srv, engine = setup_run(make_cfg)
    coll = dict(catalog.load(cfg)[0], titles=[], lists=["x/dead", "x/live"], limit=limit, min=1)
    index = engine.get_index()
    index["movie"]["tmdb"] = {"1": "m1", "2": "m2", "3": "m3"}
    save_json(engine.index_file, index)

    def cache(slug, ids, at):
        save_json(str(Path(engine.data, "lists", f"x@{slug}.json")),
                  {"at": at, "rows": [{"mediatype": "movie", "id": i} for i in ids]})

    cache("live", [1, 2], time.time())
    cache("dead", [1], time.time())
    engine.scheduled = True
    assert engine.run("apply", [coll], 1).ok
    box, = srv.collections.values()
    if cached:
        cache("dead", [1], 1)
    else:
        Path(engine.data, "lists", "x@dead.json").unlink()
    cache("live", [3], time.time())
    monkeypatch.setattr(lists.requests, "get", lambda *a, **k: Mock(status_code=404))
    result = engine.run("apply", [coll], 1)
    assert result.retry_keys == [coll["key"]] and "x/dead" in result.rows[coll["key"]]["reason"]
    assert sorted(box["members"]) == sorted(ITEMS)[:limit]


def test_delayed_visibility_rechecks_membership_without_repeating_writes(make_cfg, monkeypatch):
    cfg, srv, engine = setup_run(make_cfg)
    coll = catalog.load(cfg)[0]
    assert engine.run("apply", [coll], 2).ok
    box, = srv.collections.values()
    box["members"] = ["m1", "m2", "old"]
    srv.add_item("old", "Old")
    members = srv.members
    observed = set()

    def delayed(cid, user):
        result = members(cid, user)
        if "m3" in result and "m3" not in observed:
            observed.add("m3")
            return result - {"m3"}
        return result

    monkeypatch.setattr(srv, "members", delayed)
    srv.calls.clear()
    assert engine.run("apply", [coll], 2).ok
    assert observed and sorted(box["members"]) == sorted(ITEMS)
    assert [verb for verb, path in srv.writes() if "/Items?Ids=" in path] == ["POST", "DELETE"]
