# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Read-only collection comparisons and checks for applying exactly the reviewed selection."""
import copy
import json
import os
import time

import requests

from . import activity, matches
from .engine import Result, in_season
from .servers import ServerError, chunks
from .store import load_json, save_json

BATCH = 12


def evidence(engine, coll, state, ids, live, user, index):
    """Everything that could change what the operator is authorizing. Never send this record to the browser."""
    st = state.get(coll["key"], {})
    cid = st.get("id") if st.get("id") in live else None
    if st.get("pending") and not st["pending"].get("unique"):
        raise ValueError("An earlier create is unverified. Check ownership before continuing.")
    if not cid and ids is not None and st.get("pending") and st["pending"].get("unique"):
        recovery = engine.claimable(coll["key"], st, state, live)
        if recovery:
            cid = recovery[0]
    if cid and cid == st.get("id") and not engine.owned_name_ok(st, live[cid], coll):
        raise ValueError("Renamed on the server. Check ownership before continuing.")
    if not cid and ids is not None:
        try:
            engine.check_name_free(coll, live)
        except RuntimeError:
            raise ValueError("This name is already in use. Check ownership or choose another name.")
    before, after = engine.srv.placement(cid, coll)
    members = sorted(engine.srv.members(cid, user)) if cid else []
    if ids is not None:
        additions = set(ids).difference(members)
        if additions and set(engine.existing_ids(sorted(additions))) != additions:
            raise ValueError("A matched title is no longer available. Refresh the library index.")
    return {"cid": cid, "name": live.get(cid), "members": members, "ids": ids, "before": before, "after": after,
            "definition": activity.digest([coll, st, matches.rules(engine.data, coll["key"], index)])}


def verify(engine, todo, state, index):
    approval = engine.approval
    if (approval.get("settings") != activity.digest(engine.cfg)
            or set(approval["rows"]) != {c["key"] for c, ids in todo}
            or approval.get("built") != index["built"]):
        return False
    live = engine.collections_by_id()
    user = engine.srv.admin_user()
    try:
        return all(approval["rows"][c["key"]] == evidence(engine, c, state, ids, live, user, index)
                   for c, ids in todo)
    except ValueError:
        return False


def diff(index, have, want):
    before, after = set(have), set(want)
    return {"add": [matches.title(index, i) for i in want if i not in before],
            "remove": [matches.title(index, i) for i in have if i not in after]}


def compare(engine, coll, row, state, index, user, live, minimum):
    key = coll["key"]
    st = state.get(key, {})
    need = max(1, engine.minimum(coll, minimum))
    ids = None
    if in_season(coll.get("active")):
        ids, _, _ = engine.resolve(coll, index)
        row.update(count=len(ids), need=need, sources=activity.sources(engine.data, coll, engine.cfg))
        if len(ids) < need:
            row.update(status="below", reason=f"Only {len(ids)} of {need} required titles. Keeping existing titles.")
            return
    proof = evidence(engine, coll, state, ids, live, user, index)
    cid = proof["cid"]
    row.update(diff(index, proof["members"], ids or []))
    names = {str(folder): name for name, _, folder in index["source"]["libraries"]}
    row.update(before=[names.get(i, i) for i in proof["before"]], after=[names.get(i, i) for i in proof["after"]])
    if ids is None:
        row.update(status="deleted" if cid else "unchanged", name=proof["name"] or coll["name"],
                   reason=f"Out of season. Active {coll['active'][0]} through {coll['active'][1]}.")
        return proof
    row["poster"] = engine.poster_for(coll, ids, index, copy.deepcopy({key: st}), set(), check_only=True)
    meta = json.dumps([coll["name"], coll["sort"], coll.get("overview", ""), coll.get("order", "PremiereDate")])
    reasons = []
    if row["before"] != row["after"] and cid:
        reasons.append("Move to the selected library")
        row["move"] = True
    if row["add"] or row["remove"]:
        reasons.append("Membership changed")
    if st.get("meta") != meta or (cid and proof["name"] != coll["name"]):
        reasons.append("Name, description or order")
    if row["poster"] != "Uploaded":
        reasons.append(row["poster"])
    stale = [source["name"] for source in row["sources"] if source["stale"]]
    if stale and (row["remove"] or row.get("move")):
        row.update(status="blocked", reason=f"Source unavailable or stale ({', '.join(stale)}). Keeping existing titles.")
        return
    if cid:
        row.update(status="updated" if reasons else "unchanged", reason=". ".join(reasons) or "Already up to date")
    else:
        row.update(status="created", reason="New collection")
    return proof


def batch(engine, colls, minimum=None):
    if minimum is None:
        minimum = engine.cfg["defaults"]["min_items"]
    state = load_json(engine.state_file, {})
    engine.check_server(state, bind=False)
    index = engine.get_index(strict=True)
    approval = {"settings": activity.digest(engine.cfg), "built": index["built"], "rows": {}}
    result = Result("plan")
    try:
        live, user = engine.collections_by_id(), engine.srv.admin_user()
    except (requests.RequestException, ServerError, RuntimeError):
        live = None
        result.listed = False
    for coll in colls:
        key = coll["key"]
        row = {"key": key, "name": coll["name"], "section": coll["section"], "group": coll["group"]}
        if live is None:
            row.update(status="unknown", reason="Could not verify existing collections")
        else:
            try:
                proof = compare(engine, coll, row, state, index, user, live, minimum)
                if proof and row["status"] in ("created", "updated", "deleted"):
                    approval["rows"][key] = proof
                    if row["status"] == "created":
                        live["planned:" + key] = coll["name"]
            except ValueError as error:
                row.update(status="blocked", reason=str(error))
            except (requests.RequestException, ServerError, RuntimeError) as error:
                missing = [x["name"] for x in activity.sources(engine.data, coll, engine.cfg) if x["stale"]]
                reason = (", ".join(missing) + " unavailable" if missing else "Source or server unavailable")
                row.update(status="failed", reason=reason + ". Keeping existing titles.")
                if engine.stop_reason(error):
                    live = None
                    result.listed = False
        result.rows[key] = row
        result.note(key, row["status"], row["reason"])
    return result, approval


def signature(name, members, home):
    return activity.digest([name, sorted(members), sorted(home)])


class Restore:
    """Journal only the two possible outcomes of the current request, never a range of memberships."""

    def __init__(self, engine, coll, snap, state):
        self.engine, self.srv, self.coll = engine, engine.srv, coll
        self.snap, self.key, self.state = snap, snap["key"], state
        self.path = os.path.join(engine.data, "restore.json")
        self.pending = load_json(self.path, {})
        record = self.pending.get(self.key, {})
        resume = record if record.get("token") == snap["token"] else {}
        self.deleted = snap["new"] is None
        self.live, self.user = engine.collections_by_id(), self.srv.admin_user()
        st = state.get(self.key, {})
        self.cid = snap["cid"]
        self.claim = False
        self.blocked = None
        if self.deleted:
            if self.cid in self.live:
                raise ValueError("The deleted collection has been replaced. Nothing was changed.")
            self.coll = dict(coll, name=snap["name"])
            self.cid = st.get("id")
            if not self.cid and st.get("pending") and resume.get("asked") == st["pending"].get("name"):
                found = engine.claimable(self.key, st, state, self.live)
                if found:
                    self.cid, self.claim = found[0], True
            if not self.cid:
                if (st.get("pending") or snap["name"] in self.live.values() or resume.get("cid") in self.live
                        or (resume.get("asked") and resume["asked"] in self.live.values())):
                    raise ValueError("The deleted collection has been replaced or a create is still pending.")
                engine.check_name_free(self.coll, self.live)
                self.name, self.members, self.home = None, set(), []
                return
            if any(i != self.cid and n == snap["name"] for i, n in self.live.items()):
                raise ValueError("The restored name is already in use.")
        self.name = self.live.get(self.cid)
        if not self.name or (not self.claim and (st.get("id") != self.cid or
                                                 not engine.owned_name_ok(st, self.name, self.coll))):
            raise ValueError("The collection was renamed or replaced. Nothing was changed.")
        self.home = self.srv.placement(self.cid, coll)[0]
        self.members = self.srv.members(self.cid, self.user)
        if resume:
            if resume.get("asked"):
                # A create may have reached the server before its assigned ID was recorded.
                valid_id = self.name == resume["asked"] and (self.claim or st.get("made_as") == self.name)
            else:
                valid_id = self.cid == resume["cid"]
            if valid_id and self.signature() in resume["states"]:
                return
            # A later Apply can put the original collection back exactly as this snapshot left it.
            if self.deleted or self.signature() != signature(snap["next_name"], snap["new"], snap["after"]):
                raise ValueError("The collection changed during recovery. Keeping the later edits.")
            return
        moved = self.name != snap["next_name"] or sorted(self.home) != sorted(snap["after"])
        changed = sorted(self.members) != snap["new"]
        if snap.get("incomplete") and (moved or changed):
            self.blocked = ("Apply was interrupted or the collection changed later. Check the collection and "
                            "finish Apply before restoring.")
            return
        if self.deleted or moved:
            raise ValueError("The collection was moved, renamed or replaced. Nothing was changed.")
        if changed:
            raise ValueError("Membership differs from the expected result. Apply may have stopped early or there "
                             "may be later edits. Nothing was changed.")

    def signature(self):
        return signature(self.name, self.members, self.home)

    def checkpoint(self, states, asked=None):
        self.pending[self.key] = {"token": self.snap["token"], "cid": self.cid, "asked": asked, "states": states}
        save_json(self.path, self.pending)

    def create(self):
        asked = self.engine.passing_name(self.coll["name"])
        # One seed title bounds the outcomes even on servers that create empty collections.
        seed = self.snap["old"][:1]
        home = self.srv.placement(None, self.coll)[1]
        self.checkpoint([signature(asked, ids, home) for ids in ([], seed)], asked)
        st = self.state.setdefault(self.key, {})
        for field in ("poster", "meta", "count", "updated", "made_as"):
            st.pop(field, None)
        self.cid, _ = self.engine.create_owned(self.coll, seed, asked, self.state, self.live, self.user)
        self.name, self.home = asked, home
        self.members = self.srv.members(self.cid, self.user)
        if not self.members <= set(seed):
            raise ValueError("The new collection contains unexpected titles. Check it before continuing.")
        self.verify_live()

    def verify_live(self):
        live = self.engine.collections_by_id()
        home = self.srv.placement(self.cid, self.coll)[0]
        if live.get(self.cid) != self.name or sorted(home) != sorted(self.home):
            raise ValueError("The collection was moved, renamed or replaced. Preview the restore again.")

    def step(self, write, members=None, home=None, name=None):
        members = self.members if members is None else members
        home = self.home if home is None else home
        name = self.name if name is None else name
        after = signature(name, members, home)
        self.checkpoint([self.signature(), after])
        write()
        if name != self.name or home != self.home:
            self.name, self.home = name, home
            self.verify_live()
        if self.engine.read_members(self.cid, self.user, members) != members:
            raise ValueError("The server did not keep the restored titles. Preview the restore again.")
        self.members = members

    def apply(self):
        if self.cid is None:
            self.create()
        elif self.claim:
            self.engine.made(self.state[self.key], self.state, self.cid, self.name, self.live)
        old, home = set(self.snap["old"]), self.snap["before"]
        union = list(dict.fromkeys(self.home + home))
        if union != self.home:
            self.step(lambda: self.srv.restore_placement(self.cid, union), home=union)
        additions = sorted(old - self.members)
        # Keep individual checkpoints for small swaps. Larger changes use at most one server request
        # per checkpoint, so even a lost reply can only resume from an exact before or after state.
        size = 1 if len(old ^ self.members) <= 4 else self.srv.MEMBERSHIP_BATCH
        for batch in chunks(additions, size):
            self.step(lambda ids=batch: self.srv.add_items(self.cid, ids), members=self.members.union(batch))
        if additions:
            self.verify_live()
        if self.srv.members(self.cid, self.user) != self.members:
            raise ValueError("Membership changed. No titles were removed. Preview the restore again.")
        if home and sorted(home) != sorted(self.home):
            self.step(lambda: self.srv.restore_placement(self.cid, home), home=home)
        for batch in chunks(sorted(self.members - old), size):
            self.step(lambda ids=batch: self.srv.remove_items(self.cid, ids), members=self.members.difference(batch))
        if self.deleted and self.name != self.snap["name"]:
            name = self.snap["name"]
            self.step(lambda: self.srv.set_details(self.cid, self.user, self.coll, name), name=name)
        if not self.deleted:
            # Save one inverse change, even if this restore took several attempts.
            activity.remember(self.engine, dict(self.coll, name=self.name), self.cid, self.name,
                              self.snap["new"], old, self.snap["after"], home)
        self.state[self.key].update(name=self.name, count=len(old), updated=int(time.time()))
        save_json(self.engine.state_file, self.state)
        self.pending.pop(self.key, None)
        save_json(self.path, self.pending)


def restore(engine, coll, token, confirmed, revision=None):
    """Verify both sides of the saved change under the run lock, even after preview."""
    snap = next((s for s in activity.snapshots(engine.data) if s["token"] == token and s["key"] == coll["key"]), None)
    if not snap:
        raise ValueError("That recovery record is no longer available.")
    state = load_json(engine.state_file, {})
    engine.check_server(state, bind=False)
    if not activity.belongs(snap, engine.cfg, engine.server_now()):
        raise ValueError("This recovery record belongs to another server.")
    old = snap["old"]
    if not old or set(engine.existing_ids(old)) != set(old):
        raise ValueError("Some previous titles are unavailable. No titles were removed.")
    index = engine.get_index(strict=True)
    if snap["before"] and not set(snap["before"]) <= set(engine.srv.library_folders().values()):
        raise ValueError("The previous library is unavailable.")
    # A library refresh may take minutes. Read the live collection only after it finishes.
    op = Restore(engine, coll, snap, state)
    if revision is not None and revision != op.signature():
        raise ValueError("The collection changed after preview. Preview the restore again.")
    change = dict(diff(index, sorted(op.members), old), deleted=op.cid is None, revision=op.signature(),
                  name=snap["name"], placement=snap["before"])
    if op.blocked:
        if confirmed:
            raise ValueError(op.blocked)
        return dict(change, blocked=True, reason=op.blocked)
    if confirmed:
        engine.check_server(state)
        result = Result("restore")
        with activity.tracking(engine, result):
            try:
                op.apply()
            except Exception:
                result.note(op.key, "failed", "Restore interrupted. Preview this restore again before retrying.")
                raise
            result.note(op.key, "created" if op.deleted else "updated", "Restored membership")
    return change
