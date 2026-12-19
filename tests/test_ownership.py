# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""What CineSets owns: collections that share a name, creates that finish late or fail, old records without a
name, forget, and what remove shows before it asks."""
import os
import time

import pytest
import requests

from cinesets import catalog, cli
from cinesets.engine import Engine
from cinesets.servers import ServerError
from cinesets.store import load_json, save_json
from conftest import FakeServer, Resp, seed_index

FRANCHISE = """collections:
  - key: m-bttf
    group: universes
    type: movie
    title: "Back to\\nthe Future"
    accent: blue
    min: 2
    titles:
      - ["Back to the Future", 1985]
      - ["Back to the Future Part II", 1989]
      - ["Back to the Future Part III", 1990]
"""
NAME = "Movies - Back to the Future"
ITEMS = {"m1": ("Back to the Future", 1985, "movie"), "m2": ("Back to the Future Part II", 1989, "movie"),
         "m3": ("Back to the Future Part III", 1990, "movie")}


def setup_run(make_cfg, yml=FRANCHISE):
    cfg = make_cfg("emby", yml)
    seed_index(cfg, ITEMS)
    srv = FakeServer("emby")
    for iid, (name, _, _) in ITEMS.items():
        srv.add_item(iid, name)
    return cfg, srv, Engine(cfg, srv)


def state(cfg):
    return load_json(os.path.join(cfg.path("data_dir"), "state.json"), {})


def creates(srv):
    return [c for c in srv.calls if c[0] == "POST" and c[1].startswith("/Collections?")]


def test_its_own_collection_stays_its_own_when_another_takes_the_same_name(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    eng.run("apply", catalog.load(cfg), 8)
    ours = state(cfg)["m-bttf"]["id"]
    theirs = srv.add_collection(NAME, ["m1"])        # made later, so a name -> id listing would keep theirs
    del srv.collections[ours]["members"][2]          # something for the next run to fix
    capsys.readouterr()
    eng.run("apply", catalog.load(cfg), 8)
    out = capsys.readouterr().out
    assert state(cfg)["m-bttf"]["id"] == ours and "deleted on the server" not in out and "!!" not in out
    assert srv.collections[ours]["members"] == ["m1", "m2", "m3"]
    assert srv.collections[theirs]["members"] == ["m1"] and not srv.collections[theirs]["meta"]
    assert len(srv.collections) == 2


def test_a_name_several_collections_share_is_never_made_again(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    a, b = srv.add_collection(NAME, ["m1"]), srv.add_collection(NAME, ["m2"])
    result = eng.run("apply", catalog.load(cfg), 8)
    out = capsys.readouterr().out
    assert "2 collections on the server are called 'Movies - Back to the Future'" in out
    assert not creates(srv) and set(srv.collections) == {a, b} and "id" not in state(cfg).get("m-bttf", {})
    assert result.failed == 1 and not result.ok


def test_adopt_refuses_a_name_several_collections_share(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    srv.add_collection(NAME, ["m1"])
    srv.add_collection(NAME, ["m2"])
    eng.adopt(catalog.load(cfg))
    assert "2 collections are called" in capsys.readouterr().out
    assert "id" not in state(cfg)["m-bttf"]


def test_adopt_records_the_name_it_found(make_cfg):
    yml = FRANCHISE.replace("    min: 2\n", '    min: 2\n    create_name: "Movies - Back to the Future (new)"\n')
    cfg, srv, eng = setup_run(make_cfg, yml)
    cid = srv.add_collection("Movies - Back to the Future (new)", ["m1"])
    eng.adopt(catalog.load(cfg))
    assert state(cfg)["m-bttf"] == {"id": cid, "name": "Movies - Back to the Future (new)"}


def pending(**extra):
    return {"name": NAME, "not": [], "at": int(time.time()) - 60, "first": ["m1", "m2", "m3"], **extra}


def test_a_late_create_is_claimed_with_its_name(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    save_json(eng.state_file, {"m-bttf": {"pending": pending()}})
    late = srv.add_collection(NAME, ["m1", "m2", "m3"])
    eng.run("apply", catalog.load(cfg), 8)
    assert state(cfg)["m-bttf"]["id"] == late and state(cfg)["m-bttf"]["name"] == NAME
    assert "pending" not in state(cfg)["m-bttf"]


def test_an_old_pending_create_never_claims_a_collection_made_since(make_cfg, capsys):
    """A create that failed days ago left a record; the user then made their own collection with that name. It used to
    be claimed, emptied of their titles, and deleted when its season ended."""
    cfg, srv, eng = setup_run(make_cfg)
    for record in (pending(at=int(time.time()) - 3 * 86400),               # too old
                   {"name": NAME, "not": None},                             # from before CineSets kept the time
                   pending(first=["m1"])):                                  # theirs holds a title CineSets didn't send
        theirs = srv.add_collection(NAME, ["m1", "u1"])
        save_json(eng.state_file, {"m-bttf": {"pending": record}})
        eng.run("apply", catalog.load(cfg), 8)
        assert "id" not in state(cfg)["m-bttf"] and "pending" not in state(cfg)["m-bttf"], record
        assert srv.collections[theirs]["members"] == ["m1", "u1"] and not srv.collections[theirs]["meta"]
        assert "already exists" in capsys.readouterr().out
        del srv.collections[theirs]


def test_a_create_that_hands_back_someone_elses_collection_is_refused(make_cfg, capsys):
    """Emby answers a create with the collection already called that, which may be one made after this run listed
    them: it holds titles CineSets didn't send, so it is left alone."""
    cfg, srv, eng = setup_run(make_cfg)
    real = srv.call
    made = {}

    def emby_like(method, path, **kw):
        if method == "POST" and path.startswith("/Collections?"):
            made["id"] = srv.add_collection(NAME, ["u1"])                     # theirs, made while the run was going
            return Resp(data={"Id": made["id"]})
        return real(method, path, **kw)
    srv.call = emby_like
    eng.run("apply", catalog.load(cfg), 8)
    assert srv.collections[made["id"]]["members"] == ["u1"] and "id" not in state(cfg)["m-bttf"]
    assert "does not own" in capsys.readouterr().out


def test_a_pending_create_never_claims_a_collection_that_was_there_before(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    theirs = srv.add_collection(NAME, ["m1"])
    save_json(eng.state_file, {"m-bttf": {"pending": pending(**{"not": [theirs]})}})
    eng.run("apply", catalog.load(cfg), 8)
    assert "id" not in state(cfg)["m-bttf"] and "pending" not in state(cfg)["m-bttf"]
    assert not srv.collections[theirs]["meta"] and "already exists" in capsys.readouterr().out


def test_a_pending_create_claims_nothing_when_the_name_is_shared(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    save_json(eng.state_file, {"m-bttf": {"pending": pending()}})
    srv.add_collection(NAME, ["m1"])
    srv.add_collection(NAME, ["m2"])
    eng.run("apply", catalog.load(cfg), 8)
    assert "claiming none of them" in capsys.readouterr().out and "id" not in state(cfg)["m-bttf"]


def test_a_create_the_server_turned_down_is_not_left_pending(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    real = srv.call

    def refuse(method, path, **kw):
        if method == "POST" and path.startswith("/Collections?"):
            raise ServerError("POST /Collections -> 400 bad request", 400)
        return real(method, path, **kw)
    srv.call = refuse
    eng.run("apply", catalog.load(cfg), 8)
    assert "pending" not in state(cfg)["m-bttf"]
    srv.call = real
    mine = srv.add_collection(NAME, ["m1"])           # someone makes one with that name later: it isn't claimed
    eng.run("apply", catalog.load(cfg), 8)
    assert "id" not in state(cfg)["m-bttf"] and not srv.collections[mine]["meta"]


def test_a_create_that_timed_out_stays_pending_with_the_names_already_there(make_cfg):
    import requests
    cfg, srv, eng = setup_run(make_cfg)
    real = srv.call

    def slow(method, path, **kw):
        if method == "POST" and path.startswith("/Collections?"):
            raise requests.Timeout("simulated")
        return real(method, path, **kw)
    srv.call = slow
    eng.run("apply", catalog.load(cfg), 8)
    left = state(cfg)["m-bttf"]["pending"]
    assert left["name"] == NAME and left["not"] == [] and left["first"] == ["m1", "m2", "m3"]
    assert abs(left["at"] - time.time()) < 60


def test_an_old_record_without_a_name_is_not_deleted_once_it_leaves_the_file(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    cid = srv.add_collection("Somebody's favourites", ["m1"])   # the id now holds something else
    save_json(eng.state_file, {"m-old": {"id": cid}})           # an old record: no name, and not in the file
    assert eng.remove(["m-old"], catalog.load(cfg)) == 0 and cid in srv.collections
    out = capsys.readouterr().out
    assert "doesn't say what it named" in out and "cinesets forget m-old" in out


def test_an_old_record_without_a_name_still_works_while_it_is_in_the_file(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    cid = srv.add_collection(NAME, ["m1"])
    save_json(eng.state_file, {"m-bttf": {"id": cid}})
    eng.run("apply", catalog.load(cfg), 8)
    assert srv.collections[cid]["members"] == ["m1", "m2", "m3"] and state(cfg)["m-bttf"]["name"] == NAME
    save_json(eng.state_file, {"m-bttf": {"id": cid}})
    assert eng.remove(["m-bttf"], catalog.load(cfg)) == 1 and not srv.collections


def test_a_renamed_collection_points_to_forget_and_is_left_out_of_the_page_order(make_cfg, capsys):
    two = FRANCHISE + FRANCHISE.replace("collections:\n", "").replace("m-bttf", "m-bttf2").replace("Back to\\nthe", "Back to\\nThe")
    cfg, srv, eng = setup_run(make_cfg, two)
    eng.run("apply", catalog.load(cfg), 8)
    st = state(cfg)
    srv.collections[st["m-bttf"]["id"]]["Name"] = "My own favourites"
    arranged = []
    srv.arrange = lambda owned: arranged.append(dict(owned))
    capsys.readouterr()
    eng.run("apply", catalog.load(cfg), 8)
    assert "run: cinesets forget m-bttf" in capsys.readouterr().out
    assert arranged == [{"m-bttf2": st["m-bttf2"]["id"]}]


def test_a_collection_deleted_on_the_server_says_it_is_made_again(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    eng.run("apply", catalog.load(cfg), 8)
    srv.collections.clear()
    capsys.readouterr()
    eng.run("plan", catalog.load(cfg), 8)
    assert "apply would make it again (unpick it to stop that)" in capsys.readouterr().out
    eng.run("apply", catalog.load(cfg), 8)
    assert "so it is being made again (unpick it to stop that)" in capsys.readouterr().out and len(srv.collections) == 1


def cli_run(monkeypatch, cfg, srv, *argv):
    monkeypatch.setattr(cli.servers, "connect", lambda cfg: srv)
    monkeypatch.setattr("sys.argv", ["cinesets", *argv, "--config", os.path.join(cfg["base_dir"], "config.yml")])
    cli.main()


def test_forget_drops_the_record_and_leaves_the_server_alone(make_cfg, monkeypatch, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    eng.run("apply", catalog.load(cfg), 8)
    cid = state(cfg)["m-bttf"]["id"]
    srv.calls.clear()
    capsys.readouterr()
    cli_run(monkeypatch, cfg, srv, "forget", "m-bttf, m-nothing")
    out = capsys.readouterr().out
    assert "m-bttf" not in state(cfg) and cid in srv.collections and srv.calls == []
    assert "m-nothing: CineSets has no record of it" in out and "still picked in config.yml: m-bttf" in out
    assert eng.remove(["m-bttf"], catalog.load(cfg)) == 0 and cid in srv.collections


def test_forget_needs_keys_and_other_commands_take_none(make_cfg, monkeypatch):
    cfg, srv, eng = setup_run(make_cfg)
    with pytest.raises(SystemExit, match="forget needs the keys"):
        cli_run(monkeypatch, cfg, srv, "forget")
    with pytest.raises(SystemExit):
        cli_run(monkeypatch, cfg, srv, "apply", "m-bttf")


def test_remove_lists_the_names_before_asking(make_cfg, monkeypatch, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    eng.run("apply", catalog.load(cfg), 8)
    monkeypatch.setattr("builtins.input", lambda prompt: print(prompt) or "no")
    capsys.readouterr()
    cli_run(monkeypatch, cfg, srv, "remove", "--group", " universes , kids")
    out = capsys.readouterr().out
    assert out.index(NAME) < out.index("Type yes") and "Nothing deleted." in out and len(srv.collections) == 1


@pytest.mark.parametrize("create_timeout", [False, True])
def test_membership_timeout_leaves_ownership_pending_until_verified(make_cfg, monkeypatch, create_timeout):
    cfg, srv, eng = setup_run(make_cfg)
    colls = catalog.load(cfg)
    srv.timeout_on_create = create_timeout

    def unavailable(*args):
        raise requests.Timeout()

    with monkeypatch.context() as patch:
        patch.setattr(eng.srv, "members", unavailable)
        for _ in range(2):  # initial verification and a later attempt to claim it
            assert eng.run("apply", colls, 8).stopped
            record = state(cfg)["m-bttf"]
            assert "id" not in record and record["pending"]["name"] == NAME
            assert len(creates(srv)) == 1
            assert not next(iter(srv.collections.values()))["meta"]

    srv.timeout_on_create = False
    assert eng.run("apply", colls, 8).ok
    cid = state(cfg)["m-bttf"]["id"]
    assert len(creates(srv)) == 1 and srv.collections[cid]["image"] and srv.collections[cid]["meta"]


def test_recovered_replacement_gets_its_own_details_and_poster(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    colls = catalog.load(cfg)
    assert eng.run("apply", colls, 8).ok
    old = state(cfg)["m-bttf"]
    del srv.collections[old["id"]]
    srv.timeout_on_create = True
    assert eng.run("apply", colls, 8).stopped
    replacement = state(cfg)["m-bttf"]
    assert replacement["id"] != old["id"] and replacement["design"] == old["design"]
    assert not {"meta", "poster", "count", "updated"}.intersection(replacement)
    srv.timeout_on_create = False
    assert eng.run("apply", colls, 8).ok
    new = srv.collections[replacement["id"]]
    assert new["image"] and new["meta"]
    srv.calls.clear()
    assert eng.run("apply", colls, 8).ok and not srv.writes()
