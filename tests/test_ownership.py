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
ASKED = NAME + " - CineSets 0123456789ab"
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
    """A create that may still go through, as this version records it: under a name nothing else has."""
    return {"name": ASKED, "unique": True, "at": int(time.time()) - 60, "earlier": [], **extra}


def old_pending(**extra):
    """As CineSets 2.0 and older recorded it, under the collection's own name."""
    return {"name": NAME, "not": [], "at": int(time.time()) - 60, "first": ["m1", "m2", "m3"], **extra}


def test_a_late_create_is_claimed_with_its_name(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    save_json(eng.state_file, {"m-bttf": {"pending": pending(at=int(time.time()) - 3 * 86400)}})
    late = srv.add_collection(ASKED, ["m1"])             # however late it is, and whatever the server kept of it
    assert eng.run("apply", catalog.load(cfg), 8).ok
    assert state(cfg)["m-bttf"]["id"] == late and state(cfg)["m-bttf"]["name"] == NAME
    assert "pending" not in state(cfg)["m-bttf"] and not creates(srv)
    assert srv.collections[late]["Name"] == NAME and srv.collections[late]["members"] == ["m1", "m2", "m3"]


def test_a_create_asks_for_a_new_name_every_time_and_gives_the_collection_its_own(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    asked = [eng.passing_name(NAME) for _ in range(50)]
    assert len(set(asked)) == 50 and all(a.startswith(NAME + " - CineSets ") for a in asked)
    eng.run("apply", catalog.load(cfg), 8)
    (coll,) = srv.collections.values()
    assert coll["Name"] == NAME and "CineSets%20" in creates(srv)[0][1]


@pytest.mark.parametrize("members", [[], ["m1"], ["m1", "m2", "m3"], ["m1", "u1"]])
@pytest.mark.parametrize("age", [60, 3 * 86400])
def test_a_name_and_titles_anyone_could_choose_never_prove_ownership(make_cfg, capsys, members, age):
    """An old record knows only the collection's own name. The user can have made one with it since, with any titles."""
    cfg, srv, eng = setup_run(make_cfg)
    colls = catalog.load(cfg)
    theirs = srv.add_collection(NAME, members)
    save_json(eng.state_file, {"m-bttf": {"pending": old_pending(at=int(time.time()) - age)}})
    assert not eng.run("apply", colls, 8).ok
    out = capsys.readouterr().out
    assert "nothing proves it did" in out and "cinesets adopt --only m-bttf" in out and "already exists" in out
    assert "id" not in state(cfg)["m-bttf"] and "pending" not in state(cfg)["m-bttf"]
    assert eng.remove(eng.owned_keys(), colls) == 0
    assert srv.collections[theirs]["members"] == members and not srv.collections[theirs]["meta"]
    eng.adopt(colls)                                         # the user says it is CineSets': now it is
    assert eng.run("apply", colls, 8).ok and state(cfg)["m-bttf"]["id"] == theirs


def test_a_collection_made_by_hand_after_a_timeout_stays_the_users(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    colls = catalog.load(cfg)
    real = srv.call

    def slow(method, path, **kw):
        if method == "POST" and path.startswith("/Collections?"):
            raise requests.Timeout("simulated")
        return real(method, path, **kw)
    srv.call = slow
    assert eng.run("apply", colls, 8).stopped and not srv.collections
    srv.call = real
    theirs = srv.add_collection(NAME, ["m1"])
    assert not eng.run("apply", colls, 8).ok
    late = srv.add_collection(state(cfg)["m-bttf"]["pending"]["name"], ["m1", "m2", "m3"])    # theirs is known apart
    assert not eng.run("apply", colls, 8).ok                 # its name is taken, so it keeps the passing one for now
    assert state(cfg)["m-bttf"]["id"] == late and srv.collections[late]["Name"] != NAME
    assert srv.collections[theirs] == {"Name": NAME, "members": ["m1"], "image": None, "meta": {}}
    srv.collections[theirs]["Name"] = "Mine"
    assert eng.run("apply", colls, 8).ok and srv.collections[late]["Name"] == NAME
    assert eng.remove(eng.owned_keys(), colls) == 1 and list(srv.collections) == [theirs]


def test_a_create_from_the_run_before_last_is_still_claimed(make_cfg):
    """Two creates in a row gave no answer, then one was turned down: the first turning up late is still CineSets'."""
    cfg, srv, eng = setup_run(make_cfg)
    colls, real = catalog.load(cfg), srv.call
    error = [requests.Timeout("simulated")]

    def refuse(method, path, **kw):
        if method == "POST" and path.startswith("/Collections?"):
            raise error[0]
        return real(method, path, **kw)
    srv.call = refuse
    eng.run("apply", colls, 8)
    first = state(cfg)["m-bttf"]["pending"]["name"]
    eng.run("apply", colls, 8)
    error[0] = ServerError("POST /Collections -> 400 bad request", 400)
    eng.run("apply", colls, 8)
    left = state(cfg)["m-bttf"]["pending"]
    assert left["earlier"] == [first] and left["name"] != first
    srv.call = real
    late = srv.add_collection(first, ["m1", "m2", "m3"])
    assert eng.run("apply", colls, 8).ok and state(cfg)["m-bttf"]["id"] == late and len(srv.collections) == 1


def test_a_server_that_puts_the_passing_name_back_is_corrected(make_cfg):
    cfg, srv, eng = setup_run(make_cfg)
    colls = catalog.load(cfg)
    eng.run("apply", colls, 8)
    (coll,) = srv.collections.values()
    coll["Name"] = state(cfg)["m-bttf"]["made_as"]
    assert eng.run("apply", colls, 8).ok and coll["Name"] == NAME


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


def test_an_old_pending_create_claims_nothing_when_the_name_is_shared(make_cfg, capsys):
    cfg, srv, eng = setup_run(make_cfg)
    save_json(eng.state_file, {"m-bttf": {"pending": old_pending()}})
    srv.add_collection(NAME, ["m1"])
    srv.add_collection(NAME, ["m2"])
    eng.run("apply", catalog.load(cfg), 8)
    assert "2 collections on the server are called" in capsys.readouterr().out and "id" not in state(cfg)["m-bttf"]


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


def test_a_create_that_timed_out_stays_pending_under_the_name_it_asked_for(make_cfg):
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
    assert left["name"].startswith(NAME + " - CineSets ") and left["unique"] and left["earlier"] == []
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
    srv.ORDER_COLLECTIONS = True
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
def test_reads_that_fail_after_a_create_do_not_lose_the_collection(make_cfg, monkeypatch, create_timeout):
    """The name it was made under is proof enough, so it is on record even while its titles can't be read."""
    cfg, srv, eng = setup_run(make_cfg)
    colls = catalog.load(cfg)
    srv.timeout_on_create = create_timeout

    def unavailable(*args):
        raise requests.Timeout()

    with monkeypatch.context() as patch:
        patch.setattr(eng.srv, "members", unavailable)
        for _ in range(2):  # the run that made it, and a later one
            assert eng.run("apply", colls, 8).stopped
            assert len(creates(srv)) == 1 and not next(iter(srv.collections.values()))["meta"]
        assert state(cfg)["m-bttf"]["id"] == next(iter(srv.collections))

    srv.timeout_on_create = False
    assert eng.run("apply", colls, 8).ok
    cid = state(cfg)["m-bttf"]["id"]
    assert len(creates(srv)) == 1 and srv.collections[cid]["image"] and srv.collections[cid]["Name"] == NAME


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


# ---------------------------------------------------------------- one data folder, one server
def server_file(cfg):
    return os.path.join(cfg.path("data_dir"), "server.json")


def made_on(make_cfg, server_id="server-a"):
    """CineSets has made its collection on this server."""
    cfg, srv, eng = setup_run(make_cfg)
    srv.server_id = server_id
    os.remove(server_file(cfg))                              # as on a new install
    assert eng.run("apply", catalog.load(cfg), 8).created == 1
    return cfg, srv, eng


def another(cfg, srv, url="http://192.0.2.20:8096", server_id="server-b"):
    """Another server, where the same id and name belong to somebody."""
    other = FakeServer("emby")
    other.server_id = server_id
    for iid, (name, _, _) in ITEMS.items():
        other.add_item(iid, name)
    assert other.add_collection(NAME, ["m1"]) in srv.collections
    cfg["server"]["url"] = url
    return other, Engine(cfg, other)


@pytest.mark.parametrize("ids", [("server-a", "server-b"), (None, None)])
def test_a_data_folder_stays_with_its_server(make_cfg, capsys, ids):
    cfg, srv, eng = made_on(make_cfg, ids[0])
    colls, before = catalog.load(cfg), state(cfg)
    other, moved = another(cfg, srv, server_id=ids[1])
    for change in (lambda: moved.remove(["m-bttf"], colls), lambda: moved.adopt(colls)):
        with pytest.raises(SystemExit, match="belongs to another server"):
            change()
    for cmd in ("plan", "apply", "posters"):
        result = moved.run(cmd, colls, 8)
        assert result.stopped and not result.ok
    assert "its own data folder" in capsys.readouterr().out
    assert other.writes() == [] and state(cfg) == before
    cfg["server"]["url"] = load_json(server_file(cfg), {})["url"]
    assert eng.run("apply", colls, 8).ok                     # and it still works for the server it belongs to


def test_a_different_server_at_the_same_address_is_noticed(make_cfg):
    cfg, srv, eng = made_on(make_cfg)
    other, moved = another(cfg, srv, url=cfg["server"]["url"])
    assert moved.run("apply", catalog.load(cfg), 8).stopped and other.writes() == []


def test_the_same_server_at_a_new_address_carries_on(make_cfg):
    cfg, srv, eng = made_on(make_cfg)
    cfg["server"]["url"] = "https://media.example.com"
    srv.calls.clear()
    assert eng.run("apply", catalog.load(cfg), 8).ok and srv.writes() == []
    assert load_json(server_file(cfg), None) == {"type": "emby", "url": "https://media.example.com", "id": "server-a"}


def test_a_folder_with_no_collections_on_record_can_change_server(make_cfg):
    cfg, srv, eng = made_on(make_cfg)
    eng.forget(["m-bttf"])
    other, moved = another(cfg, srv)
    other.collections.clear()
    other.add_library("Movies", [(i, n, y, "Movie", {}) for i, (n, y, _) in ITEMS.items()])
    other.add_library("TV Shows", [])
    assert moved.run("apply", catalog.load(cfg), 8).created == 1
    assert load_json(server_file(cfg), None)["id"] == "server-b"


def test_a_record_from_an_older_version_is_confirmed_once_not_guessed(make_cfg, capsys):
    cfg, srv, eng = made_on(make_cfg)
    colls = catalog.load(cfg)
    os.remove(server_file(cfg))                              # 2.0 didn't note the server
    before = state(cfg)
    srv.calls.clear()
    assert eng.run("apply", colls, 8).stopped
    assert "cinesets adopt --only m-bttf" in capsys.readouterr().out and not os.path.exists(server_file(cfg))
    with pytest.raises(SystemExit, match="say so once"):
        eng.remove(["m-bttf"], colls)
    assert srv.writes() == [] and state(cfg) == before
    eng.adopt(colls)
    assert "Confirmed: 1 of the 1 collections" in capsys.readouterr().out
    assert state(cfg) == before and eng.run("apply", colls, 8).ok and srv.writes() == []   # nothing is uploaded again


def test_an_older_record_is_not_confirmed_on_a_server_without_its_collections(make_cfg):
    cfg, srv, eng = made_on(make_cfg)
    os.remove(server_file(cfg))
    other, moved = another(cfg, srv)
    next(iter(other.collections.values()))["Name"] = "Somebody's list"
    with pytest.raises(SystemExit, match="another server's"):
        moved.adopt(catalog.load(cfg))
    assert not os.path.exists(server_file(cfg)) and "id" in state(cfg)["m-bttf"]


def test_a_server_that_cannot_say_which_it_is_gets_no_writes(make_cfg):
    cfg, srv, eng = made_on(make_cfg)
    real = srv.call

    def refuse(method, path, **kw):
        if path == "/System/Info/Public":
            raise ServerError("GET /System/Info/Public -> 503", 503)
        return real(method, path, **kw)
    srv.call = refuse
    srv.calls.clear()
    assert eng.run("apply", catalog.load(cfg), 8).stopped and srv.writes() == []
