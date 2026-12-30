# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Small, local run records. Keep recovery data separate from the ownership ledger."""
import contextlib
import hashlib
import json
import os
import secrets
import time

from . import lists, tmdb
from .store import load_json, save_json

RUNS = 30
SNAPSHOTS = 60


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def revisions(path, cfg):
    """Watch for settings changed while a reviewed run is busy fetching sources or drawing posters."""
    from .config import file_version
    return {p: file_version(p) if os.path.isfile(p) else None
            for p in (path, cfg.path("collections_file"), cfg.path("custom_collections"))}


def files_unchanged(approval):
    from .config import file_version
    return all((file_version(p) if os.path.isfile(p) else None) == version
               for p, version in approval.get("files", {}).items())


def target(cfg):
    return digest([cfg["server"]["type"], cfg["server"]["url"]])


def sources(data, coll, cfg):
    """Use cache timestamps, never provider URLs, headers or raw responses."""
    paths = [(slug, "lists", slug.replace("/", "@"), lists.LIST_TTL) for slug in coll.get("lists") or []]
    if tmdb.key_of(cfg):
        for field, name, ttl in (("tmdb_collections", "collection", tmdb.COLLECTION_TTL),
                                 ("tmdb_add", "movie", tmdb.MOVIE_TTL)):
            for i in coll.get(field) or []:
                paths.append((f"TMDB {name} {i}", "tmdb", f"{name}-{i}", ttl))
    out = []
    for label, directory, name, ttl in paths:
        cached = load_json(os.path.join(data, directory, name + ".json"), None)
        at = cached.get("at") if isinstance(cached, dict) else None
        at = at if isinstance(at, (float, int)) else None
        stale = not at or bool(cached.get("failing")) or time.time() - at >= ttl
        if directory == "tmdb" and not tmdb.valid_copy(cached):
            stale = True
        out.append({"name": label, "at": at, "stale": stale})
    return out or [{"name": "Catalogue", "at": None, "stale": False}]


def latest(data):
    return load_json(os.path.join(data, "latest.json"), {})


def history(data):
    return load_json(os.path.join(data, "history.json"), [])


@contextlib.contextmanager
def tracking(engine, result):
    """Write a provisional record before the first mutation. A hard stop leaves it visible."""
    engine.run_id = secrets.token_hex(12)
    record(engine, result, engine.run_id, unfinished=True)
    try:
        yield
    except BaseException:
        result.stopped = "Interrupted. Check the server before retrying."
        raise
    finally:
        record(engine, result, engine.run_id)


def record(engine, result, run_id=None, unfinished=False):
    data = engine.data
    rows = result.rows
    entry = {"at": int(time.time()), "command": result.cmd, "ok": result.ok, "summary": result.summary(),
             "stopped": bool(result.stopped), "failed": result.failed_keys, "rows": rows}
    if run_id:
        entry["id"] = run_id
    if unfinished:
        entry.update(ok=False, summary="In progress or interrupted. Check the server before retrying.")
    elif result.stopped:
        entry["summary"] += ". " + result.stopped
    if not unfinished and result.cmd in ("apply", "restore"):
        last = latest(data)
        last.update(rows)
        save_json(os.path.join(data, "latest.json"), last)
    prior = [r for r in history(data) if not run_id or r.get("id") != run_id]
    save_json(os.path.join(data, "history.json"), [entry] + prior[:RUNS - 1])


def snapshots(data, before_move=False):
    """Infer the type of an older snapshot only from a matching address and stable server ID."""
    path = os.path.join(data, "recovery.json")
    rows = load_json(path, [])
    legacy = [row for row in rows if row.get("server_id") and "server_type" not in row]
    if legacy:
        bound = load_json(os.path.join(data, "server.json"), {}) or {}
        if bound.get("type") and bound.get("url") and bound.get("id"):
            prior = target({"server": bound})
            verified = [r for r in legacy if r["target"] == prior and r["server_id"] == bound["id"]]
            for row in verified:
                row["server_type"] = bound["type"]
            if verified and before_move:
                # Persist the evidence before server.json loses the previous address.
                save_json(path, rows)
    return rows


def remember(engine, coll, cid, name, old, new, before, after):
    """Call with the run lock held, before the first write. Incomplete changes fail the restore check."""
    if not old or (new is not None and set(old) == set(new) and before == after):
        return
    identity = load_json(engine.server_file, {}) or {}
    copy = {"run": engine.run_id, "server_id": identity.get("id"), "token": secrets.token_hex(12),
            "at": int(time.time()), "target": target(engine.cfg), "server_type": engine.cfg["server"]["type"],
            "key": coll["key"], "cid": cid, "name": name, "before": before, "after": after,
            "old": sorted(old), "new": sorted(new) if new is not None else None, "next_name": coll["name"]}
    rows = [copy] + snapshots(engine.data)
    # Retain at least 60 snapshots, rounding up to the end of the run at the boundary.
    keep = SNAPSHOTS
    if len(rows) > keep and rows[keep - 1].get("run"):
        while keep < len(rows) and rows[keep].get("run") == rows[keep - 1]["run"]:
            keep += 1
    save_json(os.path.join(engine.data, "recovery.json"), rows[:keep])
    return copy


def incomplete(engine, snapshot):
    """A lost reply makes the intended result uncertain until it can be read back."""
    if snapshot:
        rows = snapshots(engine.data)
        if rows and rows[0]["token"] == snapshot["token"]:
            rows[0]["incomplete"] = True
            save_json(os.path.join(engine.data, "recovery.json"), rows)


def partial(engine, snapshot, members, placement, name):
    """Record a verified subset of the intended writes, never unrelated edits."""
    if not snapshot:
        return
    rows = snapshots(engine.data)
    if rows and rows[0]["token"] == snapshot["token"]:
        if sorted(members) == snapshot["old"] and placement == snapshot["before"]:
            rows.pop(0)
        else:
            rows[0].update(new=sorted(members), after=placement, next_name=name)
        save_json(os.path.join(engine.data, "recovery.json"), rows)


def belongs(snapshot, cfg, identity):
    """A stable ID is authoritative only within its server type. Unverified types require the old address."""
    here = snapshot["target"] == target(cfg)
    kind = cfg["server"]["type"]
    if snapshot.get("server_type", kind) != kind:
        return False
    if not snapshot.get("server_id"):
        return here
    return (identity.get("type") == kind and identity.get("url") == cfg["server"]["url"]
            and identity.get("id") == snapshot["server_id"] and (here or snapshot.get("server_type") == kind))


def report(cfg, identity=None):
    data = cfg.path("data_dir")
    if identity is None:
        identity = load_json(os.path.join(data, "server.json"), {}) or {}
    runs = history(data)
    records = [{k: row[k] for k in ("token", "at", "key", "name")} | {"deleted": row["new"] is None}
               for row in snapshots(data) if belongs(row, cfg, identity)]
    upcoming = []
    from .cli import DEFAULT_SCHEDULE, job_name, RETRY_AFTER
    schedule = load_json(os.path.join(data, "schedule.json"), {})
    for job in cfg.get("schedule", DEFAULT_SCHEDULE) or []:
        last = schedule.get(job_name(job))
        if last and "at" in last and job.get("every_hours"):
            every = float(job["every_hours"]) * 3600
            partial = last.get("status") == "partial"
            upcoming.append(last["at"] + (every if last.get("ok") or partial else min(RETRY_AFTER, every)))
            if partial and last.get("retry"):
                wait = RETRY_AFTER * 2 ** min(int(last.get("tries") or 0), 10)
                upcoming.append(last["tried"] + min(wait, every))
    return {"runs": runs, "restore": records, "next": min(upcoming, default=None),
            "success": next((r["at"] for r in runs if r["ok"] and r["command"] == "apply"), None)}
