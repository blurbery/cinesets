# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Local title choices and explanations of how source titles became collection members."""
import os

from .activity import digest
from .servers import chunks
from .store import load_json, save_json


def scope(index):
    identity = index.get("source", {}).get("server", {})
    if not identity.get("type") or not (identity.get("id") or identity.get("url")):
        return None
    field = "id" if identity.get("id") else "url"
    return digest([identity["type"], field, identity[field]])


def upgrade_scope(engine, previous, index):
    """Move address-bound rules once, after checking the server, folders and referenced titles."""
    bound = load_json(engine.server_file, {}) or {}
    identity = index["source"]["server"]
    if bound and not engine.same_server(bound, identity):
        return
    # Older indexes may omit folder IDs. In that case require the existing server record and
    # check each chosen ID live. Otherwise compare each title against a newly read library.
    legacy = not all(lib[2] for lib in index["source"]["libraries"])
    if legacy and not bound:
        return
    old, new = scope(previous), scope(index)
    path = os.path.join(engine.data, "matches.json")
    choices = load_json(path, {})
    changed = False
    for row in choices.values():
        if old not in row or new in row:
            continue
        refs = row[old]["pins"] + row[old]["exclude"]
        if any(i not in previous["items"] or i not in index["items"] or
               any(previous["items"][i].get(k) != index["items"][i].get(k) for k in ("k", "n", "y")) for i in refs):
            continue
        if legacy and engine.existing_ids(refs) != refs:
            continue
        row[new] = row.pop(old)
        changed = True
    if changed:
        save_json(path, choices)


def rules(data, key, index):
    choices = load_json(os.path.join(data, "matches.json"), {}).get(key, {})
    # Older unbound item IDs cannot safely identify a title. Never send server details to the client.
    saved = choices.get(scope(index), {})
    return {"strict": False, "pins": [], "exclude": [], **saved}


def change(data, key, action, item, index, kind):
    path = os.path.join(data, "matches.json")
    choices = load_json(path, {})
    server = scope(index)
    if not server:
        raise ValueError("Refresh the library index to verify the server first.")
    current = rules(data, key, index)
    if action == "strict" and isinstance(item, bool):
        current["strict"] = item
    elif action in ("pin", "exclude", "reset") and isinstance(item, str):
        if action != "reset" and (item not in index["items"] or index["items"][item].get("k", kind) != kind):
            raise ValueError("Choose a title from this library.")
        for field in ("pins", "exclude"):
            if item in current[field]:
                current[field].remove(item)
        if action != "reset":
            current["pins" if action == "pin" else "exclude"].append(item)
    else:
        raise ValueError("Unknown match preference.")
    choices.setdefault(key, {})[server] = current
    save_json(path, choices)


def title(index, iid):
    row = index["items"].get(iid, {})
    return (row.get("n") or str(iid)) + (f" ({row['y']})" if row.get("y") else "")


def finish(engine, coll, index, choices, candidates, explain):
    items = index["items"]
    pins = [i for i in choices["pins"] if i in items and items[i].get("k", coll["kind"]) == coll["kind"]]
    matched = dict.fromkeys(i for i, *_ in candidates if i)
    ordered = list(dict.fromkeys(pins + list(matched)))
    excluded = set(choices["exclude"])
    eligible = [i for i in ordered if i not in excluded]
    home = engine.srv.narrow(coll, eligible)
    limit = None if coll.get("titles") else coll.get("limit", engine.cfg["defaults"]["limit"])
    skip = {g.lower() for g in coll.get("exclude_genres", [])} if limit else set()
    checked = home[:limit * 4] if skip else home
    if skip:
        for batch in chunks(checked, 100):
            known = {i: set(items[i]["g"]) for i in batch if "g" in items.get(i, {})}
            genres = known if len(known) == len(batch) else engine.srv.genres(batch)
            excluded.update(i for i in batch if genres.get(i, set()) & skip)
    kept = [i for i in checked if i not in excluded]
    final = kept[:limit]
    if explain is not None:
        inside, included, inspected = set(home), set(final), set(checked)
        rows = []
        seen = set()
        for iid, ref, label, method, conflict in candidates:
            if iid and iid in seen:
                continue
            if iid:
                seen.add(iid)
            rows.append({"id": iid or conflict, "source": label, "method": method, "match": bool(iid)})
        for iid in choices["pins"] + choices["exclude"]:
            if iid not in seen:
                rows.append({"id": iid, "source": "", "method": "Override", "match": iid in items})
        for row in rows:
            iid = row["id"]
            row["title"] = title(index, iid) if iid else row["source"]
            row["reason"] = ("Excluded" if iid in excluded else "Pinned" if iid in included and iid in pins else
                             "Included" if iid in included else "Missing" if not row["match"] else
                             "Outside selected library" if iid not in inside else
                             "Beyond genre scan" if iid not in inspected else "Over limit")
        explain.update(source=len(candidates), unique=len({iid or ref for iid, ref, *_ in candidates}),
                       matched=len(matched), outside=len(eligible) - len(home), excluded=len(set(ordered) & excluded),
                       limit=limit, final=len(final), rows=rows, choices=choices)
    return final, len(candidates), len(kept)
