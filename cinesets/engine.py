# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Library index, list matching, posters and collection writes.

Safety rules: CineSets only ever changes collections it created (recorded in data/state.json), writes only
what changed, and backs off when the server is slow.
"""
import contextlib
import hashlib
import json
import os
import random
import re
import secrets
import time

import requests

from . import activity, fonts, lists, mosaic, posters
from .lists import fetch_list
from .servers import BUSY, IncompleteRead, ServerError, chunks
from .store import load_json, save_json
from .tmdb import live_titles, new_run as tmdb_new_run

SAFE_ID = re.compile(r"^[A-Za-z0-9-]+\Z")
RANDOM_FROM = 25  # random artwork comes from the top titles of a collection, so posters show ones people know

INDEX_MAX_AGE = 20 * 3600


class WrongServer(SystemExit):
    """The data folder's record of collections isn't known to be this server's, so nothing may be written."""


class ReviewChanged(RuntimeError):
    """The server could not reproduce the approved membership."""


class MembershipMismatch(ReviewChanged):
    """A requested change did not stick. A later run can retry after reading the server again."""


class StaleSource(RuntimeError):
    """The last good copy can fill in a preview but cannot authorize a removal."""


class Busy(RuntimeError):
    """Another CineSets run holds the lock (raised only when asked not to wait)."""


class Result:
    """Counts for scripts and safe per-collection outcomes for the dashboard and scheduler."""

    def __init__(self, cmd):
        self.cmd, self.stopped, self.listed = cmd, None, True
        self.created = self.updated = self.matched = self.below = self.failed = 0
        self.deleted = self.unchanged = self.blocked = self.unknown = 0
        self.failed_keys, self.retry_keys, self.rows = [], [], {}

    def note(self, key, status, reason="", retry=False):
        setattr(self, status, getattr(self, status) + 1)
        self.rows.setdefault(key, {}).update(status=status, reason=reason)
        if status == "blocked":
            self.failed += 1  # scripts and schedulers still see the total number of unsuccessful operations
        if status in ("failed", "blocked"):
            self.failed_keys.append(key)
            if retry:
                self.retry_keys.append(key)

    @property
    def ok(self):
        return not self.failed and not self.blocked and not self.stopped

    def summary(self):
        if self.cmd == "plan":
            done = [(self.created, "would create"), (self.updated, "would update"), (self.deleted, "would delete"),
                    (self.matched, "matched")]
        elif self.cmd == "posters":
            done = [(self.created, "posters made")]
        else:
            done = [(self.created, "created"), (self.updated, "updated"), (self.deleted, "deleted")]
        done += [(self.unchanged, "unchanged"), (self.unknown, "unverified"),
                 (self.below, "left as they are (below the minimum)"), (self.blocked, "blocked"), (self.failed - self.blocked, "failed")]
        parts = [f"{n} {what}" for n, what in done if n]
        if not self.listed:
            parts.append("Could not verify existing collections")
        return "Summary: " + (", ".join(parts) or "nothing to do")


def in_season(active, today=None):
    """Whether today is inside a seasonal collection's `active: [MM-DD, MM-DD]` window. Both days count, and a window
    can run past new year (["12-01", "01-06"]). A collection without one is always in season."""
    if not isinstance(active, (list, tuple)) or len(active) != 2:
        return True
    start, end = (str(d) for d in active)
    today = today or time.strftime("%m-%d")
    return start <= today <= end if start <= end else (today >= start or today <= end)


class Engine:
    def __init__(self, cfg, server, rng=None):
        self.cfg, self.srv = cfg, server
        self.style = cfg["posters"]
        self.rng = rng or random.Random()
        self.reshuffle = False  # pick new random artwork or mosaic tiles this run (posters.artwork: random, mosaic)
        self.data = cfg.path("data_dir")
        self.index_file = os.path.join(self.data, "index.json")
        self.state_file = os.path.join(self.data, "state.json")
        self.server_file = os.path.join(self.data, "server.json")  # the server that record belongs to
        self.backdrops = os.path.join(self.data, "backdrops")
        self.logos = os.path.join(self.data, "logos")
        self.fonts = os.path.join(self.data, "fonts")  # the Japanese, Chinese and Korean font, once it's needed
        fonts.use(self.fonts)
        self.font_tried = False
        self.posters = os.path.join(self.data, "posters")
        self._titles = None  # (index, {kind: titles_in table}) for the index a run or the dashboard is using
        self.halt = lambda: False  # the scheduler swaps this for one that says when it has been asked to stop
        self.approval = None
        self.run_id = secrets.token_hex(12)
        self.scheduled = False
        self.retrying = False
        self.stale_sources = set()
        self.fresh_titles = {}
        self.patient = True  # the dashboard sets this False: TMDB is asked once, briefly, instead of waited out

    # ------------------------------------------------------------ library index
    def index_source(self):
        """What a library index is made from: the server, and the libraries in config.yml in order (the first one with
        a title wins), with the server's ids for them, as a library made again under its old name has other titles."""
        folders = self.srv.library_folders()
        return {"server": self.server_now(),
                "libraries": [[lib["name"], lib["type"], folders.get(lib["name"])] for lib in self.cfg["libraries"]]}

    def index_fits(self, index, source):
        """Whether an index was made from this source, or with None, from what config.yml says."""
        made = index.get("source") if isinstance(index, dict) else None
        if not isinstance(made, dict):  # from a version that didn't note it
            return False
        if source is None:
            here = {k: self.cfg["server"][k] for k in ("type", "url")}
            return ({k: made["server"].get(k) for k in here} == here
                    and [x[:2] for x in made["libraries"]] == [[x["name"], x["type"]] for x in self.cfg["libraries"]])
        return self.same_server(made["server"], source["server"]) and made["libraries"] == source["libraries"]

    def build_index(self, source=None):
        """One item per title; libraries listed earlier in config.yml win when a title is in several. Saved only once
        every library has been read to its end."""
        if not self.cfg["libraries"]:
            raise SystemExit("No libraries in config.yml: list the movie and TV libraries CineSets should use")
        folders = self.srv.library_folders()
        missing = next((lib["name"] for lib in self.cfg["libraries"] if lib["name"] not in folders), None)
        if missing is not None:
            raise SystemExit(f"library {missing!r} not found on the server (found: {', '.join(sorted(folders))})")
        index = {"built": time.time(), "source": source or self.index_source(), "movie": {"imdb": {}, "tmdb": {}}, "show": {"tvdb": {}, "imdb": {}, "tmdb": {}}, "items": {}}
        for lib in self.cfg["libraries"]:
            name, kind = lib["name"], lib["type"]
            items = self.srv.library_items(folders[name], kind, name)
            for it in items:
                for key in index[kind]:
                    if it["ids"].get(key):
                        index[kind][key].setdefault(it["ids"][key], it["id"])
                where = (index["items"].get(it["id"]) or {}).get("l", [])  # the libraries it is in, first listed first
                index["items"][it["id"]] = {"n": it["name"], "y": it["year"], "b": it["backdrop"], "p": it["poster"],
                                            "k": kind, "l": where + [folders[name]]}
                if "genres" in it:  # a server that lists genres with the titles (Silo) needs no more requests for them
                    index["items"][it["id"]]["g"] = [g.lower() for g in it["genres"]]
            print(f"  indexed {name}: {len(items)}")
        save_json(self.index_file, index)
        return index

    def get_index(self, force=False, strict=False):
        """The library index, read again when it is old or was made from another server or other libraries. If the
        server doesn't send a library in full, the last complete index is kept and used, but never one that doesn't
        fit. A plan, or the dashboard opening, only checks it against config.yml, so a server that's down doesn't hold
        them up; `strict` (a run that writes) checks it against the server too."""
        index = load_json(self.index_file, None)
        old = not index or time.time() - index["built"] > INDEX_MAX_AGE
        if not (force or strict or old) and self.index_fits(index, None):
            self.srv.use_index(index)
            return index
        source = self.index_source()
        fits = self.index_fits(index, source)
        gaining_id = fits and source["server"]["id"] and not index["source"]["server"].get("id")
        previous = index if gaining_id else None
        if force or old or not fits or (gaining_id and all(lib[2] for lib in source["libraries"])):
            print("Refreshing library index...")
            try:
                index = self.build_index(source)
            except IncompleteRead as e:
                if force or not fits:
                    raise
                print(f"!! {e}. Using the last complete library index, from "
                      f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(index['built']))}")
        elif index["source"] != source:  # the same server at a new address or with a new ID
            index = dict(index, source=source)
            save_json(self.index_file, index)
        if gaining_id and index["source"] == source:
            from . import matches
            matches.upgrade_scope(self, previous, index)
        self.srv.use_index(index)
        return index

    # ------------------------------------------------------------ the server this data folder belongs to
    def server_now(self):
        """The server in config.yml: its type, its address and its own id (None if it has none to give)."""
        return {"type": self.cfg["server"]["type"], "url": self.cfg["server"]["url"], "id": self.srv.identity()}

    @staticmethod
    def same_server(a, b):
        """Whether two records are of one server: by its own id when both have one, so its address can change, or else
        by its address."""
        if a.get("type") != b.get("type"):
            return False
        return a["id"] == b["id"] if a.get("id") and b.get("id") else a.get("url") == b.get("url")

    @staticmethod
    def server_records(state):
        """The entries that only mean something on one server: collections CineSets made, or may have."""
        return {k: v for k, v in state.items() if v.get("id") or (v.get("pending") or {}).get("unique")}

    def verified_records(self, state, live):
        """Only records that can be confirmed by an explicit catalogue key, ID and known name."""
        from . import catalog
        return [c["key"] for c in catalog.load(self.cfg)
                if (st := state.get(c["key"])) and st.get("id") in live
                and self.owned_name_ok(st, live[st["id"]], c)]

    def check_server(self, state, bind=True):
        """Keep writes paused until the ownership ledger is bound to this server."""
        now, bound = self.server_now(), load_json(self.server_file, None)
        bound = bound if isinstance(bound, dict) else None
        mine = self.server_records(state)
        if mine and not bound:
            live = self.collections_by_id()
            here = self.verified_records(mine, live)
            advice = ("No recorded collection could be verified. Check the catalogue, server and ownership backup. "
                      "If the collections were deleted, back up the data folder and run cinesets forget KEY for "
                      "each confirmed obsolete record. Picked collections can be created again.")
            if here:
                key = here[0]
                cid = mine[key]["id"]
                advice = (f"If these records belong to {now['url']}, check {live[cid]!r} (ID {cid}) and say so once "
                          f"by running: cinesets adopt --only {key}. This confirms existing records only.")
            raise WrongServer(
                f"CineSets has {len(mine)} older collection records without a confirmed server. Writes are paused. "
                f"{advice} Give each server its own data folder (data_dir in config.yml).")
        if mine and not self.same_server(bound, now):
            raise WrongServer(
                f"CineSets' record of its {len(mine)} collections ({self.state_file}) belongs to another server "
                f"({bound.get('url')}), not the one at {now['url']}. Nothing was changed. Give each server its own data "
                "folder (data_dir in config.yml).")
        if bound and self.same_server(bound, now):
            now["id"] = now["id"] or bound.get("id")
        if bind and bound != now:
            if bound and bound.get("url") != now["url"] and self.same_server(bound, now):
                activity.snapshots(self.data, before_move=True)
            save_json(self.server_file, now)

    def confirm_server(self, state, live, colls, broad):
        """Confirmation never runs the name-based adoption loop, even for a single key."""
        mine = self.server_records(state)
        if mine and not load_json(self.server_file, None):
            here = self.verified_records(mine, live)
            if not here:
                raise WrongServer("No recorded ID and name match. The record may be another server's. "
                                  "Check the catalogue and server. Only for confirmed deleted collections, "
                                  "back up the data folder and run cinesets forget KEY for each obsolete entry.")
            if broad or len(colls) != 1 or colls[0]["key"] not in here:
                raise WrongServer("Confirm one verified collection with adopt --only. Run plan for the exact command.")
            save_json(self.server_file, self.server_now())
            print(f"Confirmed: {len(here)} of the {len(mine)} collections in CineSets' record are on this server. "
                  "No new collections were adopted.")
            return True
        self.check_server(state)
        return False

    # ------------------------------------------------------------ matching
    def resolve(self, coll, index, explain=None):
        """Use the same match pipeline for previews, diagnostics and writes."""
        from . import matches
        from .catalog import fixed_title, loose_title

        kind = coll["kind"]
        rules = matches.rules(self.data, coll["key"], index)
        candidates = []
        if coll.get("titles"):
            listed = live_titles(coll, self.cfg, self.data, patient=self.patient)
            wanted = [fixed_title(x) for x in listed]
            found, near = self.titles_in(index, kind), self.titles_in(index, kind, loose=True)
            picks, used = {}, set()
            known = set(index[kind]["tmdb"].values()) if rules["strict"] or explain is not None else set()
            conflicts = {}

            def fill(n, iid, method):
                if not iid or iid in used or n in picks:
                    return
                expected = wanted[n][2]
                if expected and iid in known and index[kind]["tmdb"].get(str(expected)) != iid:
                    conflicts[n] = iid
                    if rules["strict"]:
                        return
                    method += " (different provider ID)"
                picks[n] = (iid, method)
                used.add(iid)

            for n, (t, y, tmdb) in enumerate(wanted):
                fill(n, index[kind]["tmdb"].get(str(tmdb)) if tmdb else None, "Provider ID")
            for n, (t, y, tmdb) in enumerate(wanted):
                fill(n, found.get((str(t).lower(), y)), "Title and year")
            for n, (t, y, tmdb) in enumerate(wanted):
                years = near.get(loose_title(t), {}) if n not in picks and isinstance(y, int) else {}
                for year in (y, y - 1, y + 1) if years else ():
                    fill(n, years.get(year), "Approximate title and year")
            for n, (t, y, tmdb) in enumerate(wanted):
                iid, method = picks.get(n, (None, "Conflicting ID" if n in conflicts else "Missing"))
                candidates.append((iid, str(tmdb or (t, y)), f"{t} ({y})", method, conflicts.get(n)))
        else:
            multi = len(coll["lists"]) > 1
            by_source, missing = {}, set()
            for slug in coll["lists"]:
                try:
                    source = fetch_list(slug, self.data) if self.patient else fetch_list(slug, self.data, patient=False)
                    if not source and multi:
                        raise lists.ListUnavailable(f"mdblist {slug} returned no titles")
                except lists.ListUnavailable:
                    if not multi:
                        raise
                    missing.add(slug)
                    continue
                by_source[slug] = set()
                rows = [x for x in source if x.get("mediatype") == kind]
                if coll.get("ranked", True):
                    rows.sort(key=lambda x: x.get("rank") if x.get("rank") is not None else 10 ** 9)
                for row in rows:
                    iid = self.match_row(row, kind, index)
                    if multi and iid:
                        by_source[slug].add(iid)
                    ref = next((k + "=" + str(row[k]) for k in ("id", "imdb_id", "tvdbid") if row.get(k)), "")
                    label = row.get("title") or row.get("name") or ref
                    candidates.append((iid, ref, label, "Provider ID" if iid else "Missing", None))
            if multi:
                if not by_source:
                    raise RuntimeError("No lists could be read: " + ", ".join(sorted(missing)))
                if missing:
                    self.stale_sources.add(coll["key"])
                self.fresh_titles[coll["key"]] = {
                    iid for source in activity.sources(self.data, coll, self.cfg) if not source["stale"]
                    for iid in by_source.get(source["name"], ())}
        return matches.finish(self, coll, index, rules, candidates, explain)

    def titles_in(self, index, kind, loose=False):
        """(lower-case title, year) -> item id for every title of one kind, worked out once per index rather than once
        per franchise, so a big library is read through once. A title in the library more than once is the copy the
        index treats as canonical (it holds the title's IMDb or TMDB id), or else the first one.
        loose=True gives the table made in the same pass for the second try: catalog.loose_title -> {year: item id}."""
        from .catalog import loose_title
        if self._titles is None or self._titles[0] is not index:
            self._titles = (index, {})
        tables = self._titles[1]
        if kind not in tables:
            canon = set(index[kind]["imdb"].values()) | set(index[kind]["tmdb"].values())
            found, near = {}, {}
            for iid, it in index["items"].items():
                if it.get("k", kind) != kind:  # an index from before "k" counts every title as either kind
                    continue
                k = ((it.get("n") or "").lower(), it.get("y"))
                if k not in found or (iid in canon and found[k] not in canon):
                    found[k] = iid
                short = loose_title(k[0]) if isinstance(k[1], int) else ""
                if short:
                    years = near.setdefault(short, {})
                    if k[1] not in years or (iid in canon and years[k[1]] not in canon):
                        years[k[1]] = iid
            tables[kind + " loose"] = near
            tables[kind] = found  # only once both are whole: the dashboard answers several requests at a time
        return tables[kind + " loose" if loose else kind]

    @staticmethod
    def match_row(row, kind, index):
        """The library item a list row is, by TVDB (shows), IMDb or TMDB id, or None."""
        lookup = index[kind]
        eid = lookup["tvdb"].get(str(row["tvdbid"])) if kind == "show" and row.get("tvdbid") else None
        return eid or lookup["imdb"].get(str(row.get("imdb_id") or "")) or lookup["tmdb"].get(str(row.get("id") or ""))

    # ------------------------------------------------------------ posters
    def poster_for(self, coll, ids, index, state, used, check_only=False):
        """Build the poster once and keep it, so daily list churn does not re-upload artwork.

        With posters.artwork set to random, each install picks its own artwork from the top titles in the collection
        (ignoring backdrop_title, so no two servers look alike) and keeps it until --reshuffle. Streaming service
        posters, and collections pinned to one item with backdrop_item, are left as they are. Artwork chosen in the
        dashboard (state "artwork": "chosen") comes before all of that and stays until it is set back to automatic.
        With artwork set to mosaic, the artwork is a grid of the collection's own posters instead (see mosaic.py)."""
        if not check_only:
            os.makedirs(self.posters, exist_ok=True)
            os.makedirs(self.backdrops, exist_ok=True)
        out = os.path.join(self.posters, coll["key"] + ".jpg")
        st = state.setdefault(coll["key"], {})
        logo = coll.get("logo")
        style = posters.style_for(self.style, coll["key"], coll["group"])
        chosen = st.get("backdrop_item") if st.get("artwork") == "chosen" and not logo else None
        if chosen and not index["items"].get(chosen, {}).get("b"):
            print(f"   {coll['key']}: the artwork chosen in the dashboard is no longer in your library, using the default")
            st.pop("artwork", None)
            chosen = None
        random_art = style["artwork"] == "random" and not logo and not coll.get("backdrop_item") and not chosen
        # Japanese, Chinese or Korean text: its font, downloaded the first time a poster needs it and before the design
        # record below is made, so a poster drawn without it is drawn again once it's here. A run that can't download
        # it tries once and says so once
        if not check_only and not self.font_tried and fonts.wanted(coll["label"], coll["title"], coll.get("subtitle")):
            self.font_tried = True
            fonts.ensure(self.fonts, again=True)
        parts = [coll["label"], coll["title"], coll.get("subtitle"), coll["accent"], coll.get("backdrop_item"), coll.get("backdrop_title")]
        if logo:
            parts.append("logo:" + logo)
            # the logo file drawn, once there is one, so a poster made before `cinesets logos` (or before another
            # version was downloaded, or a fresh copy) is made again with it
            drawn = posters.logo_file(self.logos, logo, style)
            if drawn:
                parts.append(f"logo-file:{os.path.basename(drawn)}:{int(os.path.getmtime(drawn))}")
            fixes = posters.text_fixes(coll["label"], coll["title"], coll.get("subtitle") or "Popular", style, bool(drawn))
        else:
            fixes = posters.text_fixes(coll["label"], coll["title"], coll.get("subtitle"), style)
        if fixes:  # text that ran off the poster or had letters drawn as boxes, drawn again now it's fixed
            parts.append("text:" + ",".join(fixes))
        # only settings changed from the defaults go in, so posters made before these settings existed are kept
        changed = posters.style_changes(style, logo=bool(logo))
        if changed:
            parts.append("style:" + json.dumps(changed, sort_keys=True))
        if random_art:
            parts.append("artwork:random")
        if chosen:
            parts.append("artwork:chosen:" + chosen)
        grid = None
        if style["artwork"] == "mosaic" and not logo and not coll.get("backdrop_item") and not chosen:
            grid = mosaic.Grid(self, ids, index, st, style)  # its tiles, from the index: nothing is downloaded yet
            parts.append(grid.part())
        design = json.dumps(parts)
        # A plain poster can gain artwork after a library refresh even when its design hasn't changed.
        gained_art = (not st.get("backdrop_item") and not (grid and grid.tiles)
                      and any(index["items"].get(i, {}).get("b") for i in ids))
        cached = os.path.exists(out) and st.get("design") == design and not gained_art and not (random_art and self.reshuffle)
        if check_only:
            if not cached:
                return "New design"
            with open(out, "rb") as image:
                return "Uploaded" if hashlib.sha1(image.read()).hexdigest() == st.get("poster") else "Upload pending"
        if cached:
            used.add(st.get("backdrop_item"))
            return out
        if grid:  # a mosaic: the grid of posters is the artwork, drawn on like any other
            drawn = grid.draw(out, coll)
            design = json.dumps(parts[:-1] + [grid.part()])  # the tiles it has now, or why it has one artwork instead
            if drawn:
                st["design"], st["tiles"] = design, grid.tiles
                return out
        pick = chosen or coll.get("backdrop_item")
        if not pick and coll.get("backdrop_title") and not random_art:
            pick = next((i for i in ids if index["items"][i]["n"] == coll["backdrop_title"] and index["items"][i]["b"]), None)
            if not pick:
                print(f"   {coll['key']}: backdrop title {coll['backdrop_title']!r} not in this collection, using the default")
        if not pick:
            candidates = [i for i in ids if index["items"].get(i, {}).get("b")]
            if random_art:
                pick = self.random_pick(candidates, st, used)
            else:
                pick = next((i for i in candidates if i not in used), candidates[0] if candidates else None)
        bd = None
        if pick and SAFE_ID.match(str(pick)):
            used.add(pick)
            bd = self.backdrop(pick)

        def draw(art):
            if logo:
                posters.make_logo_poster(out, coll["label"], logo, self.logos, coll.get("subtitle") or "Popular", art,
                                         coll["title"], style)
            else:
                posters.make_poster(out, coll["label"], coll["title"], coll.get("subtitle"), coll["accent"], art, style)
        try:
            draw(bd)
        except Exception as e:
            if not bd:
                raise
            # a saved backdrop that can't be drawn (cut off, say): delete it so the next run downloads it again
            print(f"   {coll['key']}: the saved artwork could not be drawn ({e}); using a plain background, and it is "
                  "downloaded again next run")
            with contextlib.suppress(FileNotFoundError):
                os.remove(bd)
            bd = None
            draw(None)
        if bd or not pick:
            st["design"], st["backdrop_item"] = design, pick
            if random_art:
                st["artwork"] = "random"
            elif not chosen:
                st.pop("artwork", None)
        else:
            st.pop("design", None)  # the artwork could not be fetched: build the poster again next run
        return out

    @staticmethod
    def candidates(ids, index):
        """The titles random artwork is picked from: the top ones in the collection that have artwork."""
        return [i for i in ids if index["items"].get(i, {}).get("b")][:RANDOM_FROM]

    def random_pick(self, candidates, st, used):
        """A random title from the top of the collection. A random pick from an earlier run is kept while it is still
        anywhere in the collection (so list churn or a colour change keeps the picture) unless this is a reshuffle;
        a pick made before random was switched on is not."""
        kept = st.get("backdrop_item")
        if st.get("artwork") == "random" and not self.reshuffle and kept in candidates and kept not in used:
            return kept
        top = candidates[:RANDOM_FROM]
        pool = [i for i in top if i not in used and i != kept] or [i for i in top if i != kept] or top
        return self.rng.choice(pool) if pool else None

    def backdrop(self, item_id):
        """Download an item's backdrop once. A failed or broken download is never left on disk."""
        path = os.path.join(self.backdrops, item_id + ".jpg")
        if os.path.exists(path):
            return path
        tmp = path + ".part"
        try:
            content = self.srv.backdrop_image(item_id, 1920, 90)
            with open(tmp, "wb") as f:
                f.write(content)
            from PIL import Image
            with Image.open(tmp) as im:
                im.verify()
            with Image.open(tmp) as im:
                im.load()  # every pixel too: a download cut off part way passes verify() but can't be drawn
            os.replace(tmp, path)
            return path
        except Exception as e:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp)
            if self.struggling(e):  # not a missing picture: the server needs leaving alone
                raise
            print(f"   backdrop {item_id}: {e}; using a plain background")
            return None

    def contact_sheets(self, keys):
        from PIL import Image
        files = [os.path.join(self.posters, k + ".jpg") for k in keys if os.path.exists(os.path.join(self.posters, k + ".jpg"))]
        sheets, per_row, per_sheet, tw, th, gap = [], 8, 24, 300, 450, 16
        for n in range(0, len(files), per_sheet):
            chunk = files[n:n + per_sheet]
            rows = (len(chunk) + per_row - 1) // per_row
            sheet = Image.new("RGB", (per_row * (tw + gap) + gap, rows * (th + gap) + gap), (24, 24, 24))
            for i, f in enumerate(chunk):
                sheet.paste(Image.open(f).resize((tw, th), Image.LANCZOS), (gap + (i % per_row) * (tw + gap), gap + (i // per_row) * (th + gap)))
            path = os.path.join(self.data, "samples", f"review-{n // per_sheet + 1}.png")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            sheet.save(path)
            sheets.append(path)
        return sheets

    # ------------------------------------------------------------ writes
    def collections_by_id(self):
        """Every collection on the server, id -> name. Ownership is always checked by id: several collections can share
        a name."""
        return self.srv.list_collections()

    def existing_collections(self):
        """name -> id; a name several collections share keeps only one of them, so this is never used to decide what
        CineSets owns."""
        return {name: cid for cid, name in self.collections_by_id().items()}

    @staticmethod
    def owned_name_ok(st, live_name, coll=None):
        """A stored id is only trusted while the collection still carries a name CineSets gave it: the one it saved,
        the one it was made under, or for an entry still in the collections file, its name or create_name. With none to
        go on (a record from an old version, for a collection no longer in the file) it isn't trusted."""
        names = {st.get("name"), st.get("made_as")} | ({coll["name"], coll.get("create_name")} if coll else set())
        names.discard(None)
        return live_name in names

    @staticmethod
    def renamed(key, cid, live_name):
        return (f"collection {cid} is now called {live_name!r}, not a name CineSets gave it; not touching it (rename it "
                f"back, or run: cinesets forget {key})")

    @staticmethod
    def check_name_free(coll, live):
        """Before making a collection: stop if its name, or the name it is made under, is on the server already. A
        name several collections share is never made again, so CineSets can always tell its own apart."""
        for name in dict.fromkeys([coll["name"], coll.get("create_name", coll["name"])]):
            held = sum(1 for n in live.values() if n == name)
            if held > 1:
                raise RuntimeError(f"{held} collections on the server are called {name!r}, so CineSets can't tell them "
                                   "apart; not making another (rename or delete the extra ones)")
            if held and name == coll["name"]:
                raise RuntimeError(f"a collection named {name!r} already exists and was not created by CineSets "
                                   f"(if it is from an earlier install, run: cinesets adopt --only {coll['key']})")
            if held:
                raise RuntimeError(f"a collection named {name!r} already exists and was not created by CineSets; "
                                   "not creating another with that name (if it is from an earlier run, run: cinesets "
                                   f"adopt --only {coll['key']})")

    @staticmethod
    def passing_name(name):
        """The name a collection is made under, different every time, until it is on record and gets its own. It is what
        proves, after a create whose answer never came, that a collection is the one CineSets asked for: a name and
        titles anyone could have chosen don't."""
        return f"{name} - CineSets {secrets.token_hex(6)}"

    @staticmethod
    def claimable(key, st, state, live):
        """The collection an earlier run's create made after CineSets gave up waiting, as a list of one, or none: it has
        a passing name only that create used, and isn't another entry's. A record from a version that asked for the
        final name proves nothing, so nothing is claimed from it."""
        pending = st.get("pending") or {}
        if not pending.get("unique"):
            return []
        others = {v.get("id") for k, v in state.items() if k != key}
        names = [pending.get("name"), *pending.get("earlier", [])]
        return [c for name in names for c, n in live.items() if n == name and c not in others][:1]

    def claim(self, coll, st, state, live):
        """Take on the collection an earlier run asked for, if it turned up."""
        found, pending = self.claimable(coll["key"], st, state, live), st["pending"]
        if found:
            self.made(st, state, found[0], live[found[0]], live)
            print(f"   claimed {coll['name']!r}, created by an earlier run")
        elif not pending.get("unique"):
            if pending.get("name") in live.values():
                print(f"   {coll['key']}: an earlier run may have made {pending['name']!r}, but nothing proves it did, so "
                      f"CineSets isn't claiming it (if it is CineSets' own, run: cinesets adopt --only {coll['key']})")
            st.pop("pending")
            save_json(self.state_file, state)

    def made(self, st, state, cid, name, live):
        """Put a collection CineSets made on record, before anything else is done to it."""
        st["id"], st["name"], st["made_as"] = cid, name, name
        st.pop("pending", None)
        live[cid] = name
        save_json(self.state_file, state)

    def after_failed_create(self, coll, st, state, live, e, before):
        """A create that raised: forget it if the server clearly turned it down (`before` is what was pending already),
        take the collection on if the server made it anyway, and otherwise leave it pending so the next run can claim
        one that turns up late."""
        name = st["pending"]["name"]
        if isinstance(e, ServerError) and e.status and 400 <= e.status < 500 and e.status != 408:
            self.turned_down(st, state, before)
            return
        try:
            new = [c for c, n in self.collections_by_id().items() if n == name and c not in live]
        except (requests.RequestException, ServerError):
            return  # keep the pending record and let the caller report the original create error
        if len(new) == 1:
            self.made(st, state, new[0], name, live)
            print(f"   recovered {coll['name']!r} after a failed create; finishing it next run")

    def turned_down(self, st, state, before):
        """Nothing was made by this create, but an earlier one may still turn up."""
        st.pop("pending", None)
        if before:
            st["pending"] = before
        save_json(self.state_file, state)

    @staticmethod
    def shown_name(coll, st, live_name):
        """A collection's name for the recovery record: its own, not the passing one it was made under."""
        return coll["name"] if live_name == st.get("made_as") else live_name

    @staticmethod
    def minimum(coll, min_items):
        need = coll.get("min", min_items)
        if not coll.get("titles"):
            need = min(need, coll["limit"])  # a collection capped at 5 titles can never reach 8
        return need

    def create_owned(self, coll, ids, asked, state, live, user_id):
        """Record the unique temporary name before creating, then verify the ID before using it."""
        key = coll["key"]
        st = state.setdefault(key, {})
        before = st.get("pending")
        earlier = [before["name"], *before.get("earlier", [])] if before else []
        st["pending"] = {"name": asked, "unique": True, "at": int(time.time()), "earlier": earlier[:5]}
        save_json(self.state_file, state)
        try:
            cid, slowest = self.srv.create_collection(asked, coll, ids[:40])
        except (requests.RequestException, ServerError) as e:
            self.after_failed_create(coll, st, state, live, e, before)
            raise
        owner = next((k for k, v in state.items() if k != key and v.get("id") == cid), None)
        # never one that was there before, or holds titles CineSets didn't send. If this read fails, the passing
        # name still lets the next run claim it
        if owner or cid in live or not self.srv.members(cid, user_id) <= set(ids[:40]):
            self.turned_down(st, state, before)
            raise RuntimeError(f"the server returned collection {cid}, which CineSets does not own "
                               f"({'it belongs to ' + owner if owner else 'it already existed'}); not touching it")
        self.made(st, state, cid, asked, live)
        self.srv.wait_until_ready(cid, user_id)
        return cid, slowest

    def read_members(self, cid, user, expected):
        """Allow a short visibility delay after a write. Never retry a write or a failed read here."""
        actual = self.srv.members(cid, user)
        for delay in (0.15, 0.35):
            if actual == expected:
                break
            time.sleep(delay)
            actual = self.srv.members(cid, user)
        return actual

    def apply_collection(self, coll, ids, poster, state, live, user_id, min_items):
        """Make or update one collection. `live` is every collection on the server (id -> name), kept up to date as the
        run makes and renames them. `poster` is None when it couldn't be drawn: the titles are still updated."""
        name, key, st, slowest = coll["name"], coll["key"], state.setdefault(coll["key"], {}), 0.0
        create_as = coll.get("create_name", name)
        if self.approval:
            reviewed = self.approval["rows"][key]
            if ids != reviewed["ids"] or (reviewed["cid"] and live.get(reviewed["cid"]) != reviewed["name"]):
                raise ReviewChanged("The collection changed after review. Review it again.")
        if st.get("id") and st["id"] not in live:
            print(f"   {key}: the collection CineSets made was deleted on the server, so it is being made again "
                  "(unpick it to stop that)")
            st.pop("id")
        if st.get("id") and not self.owned_name_ok(st, live[st["id"]], coll):
            raise RuntimeError(self.renamed(key, st["id"], live[st["id"]]))
        if not st.get("id"):
            # A replacement can be claimed after a timeout. Only the old server object had these writes.
            for field in ("poster", "meta", "count", "updated", "made_as"):
                st.pop(field, None)
            if st.get("pending"):
                self.claim(coll, st, state, live)
        cid, created = st.get("id"), False
        if cid and live[cid] == st.get("made_as") != name and any(n == name for c, n in live.items() if c != cid):
            raise RuntimeError(f"another collection named {name!r} has been made since, so CineSets can't give its own "
                               f"({live[cid]!r}) that name; rename or delete one of them")
        need = max(1, self.minimum(coll, min_items))  # never empty a collection, even with --min 0
        if not cid:
            self.check_name_free(coll, live)
            ids = self.existing_ids(ids)
            if self.approval and ids != reviewed["ids"]:
                raise ReviewChanged("A reviewed title is unavailable. Refresh the library and review again.")
            if len(ids) < need:
                print(f"   {key}: only {len(ids)} of {need} matches still on the server, so it is not made")
                return None
            asked = self.passing_name(create_as)
            cid, slowest = self.create_owned(coll, ids, asked, state, live, user_id)
            created = True
        # read back what the collection holds, even a new one: Jellyfin 12 can drop the titles it was created with
        previous, placement = self.srv.placement(cid, coll)
        current = self.srv.members(cid, user_id)
        if not created:
            self.verify_members(key, cid, current, previous)
        wanted = set(ids)
        add = [i for i in ids if i not in current]
        deferred = None
        fresh = self.fresh_titles.get(key)
        stale_add = fresh is not None and not fresh.issuperset(add)
        if not created and key in self.stale_sources and (current - wanted or previous != placement or stale_add):
            # A healthy list can still fill spare slots. Never use stale evidence to evict a title or move
            # a collection, and never apply a different selection from the one the operator reviewed.
            stale = [r["name"] for r in activity.sources(self.data, coll, self.cfg) if r["stale"]]
            deferred = "Source stale or unavailable (" + ", ".join(stale) + "). Kept existing titles and library."
            if self.approval or previous != placement or fresh is None:
                raise StaleSource(deferred)
            room = max(0, coll.get("limit", self.cfg["defaults"]["limit"]) - len(current))
            add = [i for i in add if i in fresh][:room]
            if not add:
                raise StaleSource(deferred)
            wanted = current.union(add)
        if not created:
            add = self.existing_ids(add)
            available = len(current & wanted) + len(add)
            if available < need and not self.approval:
                st["count"] = len(current)
                save_json(self.state_file, state)
                print(f"   {key}: only {available} of {need} matches still on the server, keeping its titles")
                return None
            if not wanted <= current.union(add):
                raise MembershipMismatch("A replacement is unavailable. Kept the old titles. Refresh the library.")
        snapshot = None
        if not created:
            snapshot = activity.remember(self, coll, cid, self.shown_name(coll, st, live[cid]), current,
                                         wanted, previous, placement)
        before = current if not created else set()
        remove = current - wanted
        try:
            self.srv.prepare(cid, coll)
            if add:
                slowest = max(slowest, self.srv.add_items(cid, add))
            # A minimum is a creation threshold, never proof that the replacements actually arrived.
            expected = before | wanted
            if add or remove or previous != placement or self.approval:
                current = self.read_members(cid, user_id, expected)
            if current != expected:
                raise MembershipMismatch("Could not confirm the additions. No titles removed. Check the collection.")
        except Exception as e:
            if not isinstance(e, MembershipMismatch):
                activity.incomplete(self, snapshot)
            if self.stop_reason(e):
                raise
            try:
                self.srv.settle(cid, coll, False)
            except (requests.RequestException, ServerError) as again:
                activity.incomplete(self, snapshot)
                print(f"   {key}: could not put it back where it was: {again}")
                if self.stop_reason(again):
                    raise again from e
            else:
                if isinstance(e, MembershipMismatch) and before <= current <= before | wanted:
                    st["count"] = len(current)
                    save_json(self.state_file, state)
                    activity.partial(self, snapshot, current, previous, live[cid])
            raise
        try:
            self.srv.settle(cid, coll, True)
            added = len((current & wanted) - before)
            if remove:
                slowest = max(slowest, self.srv.remove_items(cid, remove))
            if remove or previous != placement or self.approval:
                final = self.read_members(cid, user_id, wanted)
                if final != wanted:
                    if wanted <= final <= before | wanted:
                        st["count"] = len(final)
                        save_json(self.state_file, state)
                        activity.partial(self, snapshot, final, placement, live[cid])
                    raise MembershipMismatch("The server kept different titles. Check the partial change and retry.")
        except (requests.RequestException, ServerError):
            activity.incomplete(self, snapshot)
            raise
        if deferred:
            st.update(count=len(wanted), updated=int(time.time()))
            save_json(self.state_file, state)
            raise StaleSource(f"{deferred} Added {added} from available lists. Other changes will be retried.")

        problem = None
        if poster:
            with open(poster, "rb") as f:
                raw = f.read()
            digest = hashlib.sha1(raw).hexdigest()
            if created or st.get("poster") != digest:
                try:
                    kept, took = self.srv.upload_poster(cid, raw, user_id)
                except Exception as e:  # the details below still go on, so a poster problem never holds them up
                    problem, kept, took = e, False, 0.0
                slowest = max(slowest, took)
                if kept:
                    st["poster"] = digest
                else:  # the server did not keep it, or the upload failed: try again next run
                    st.pop("poster", None)
                    if not problem:
                        print(f"   {key}: the server did not keep the poster; it will be uploaded again next run")
                if problem:
                    save_json(self.state_file, state)
                    if self.struggling(problem):  # not even the details: the server needs leaving alone
                        raise problem

        meta = json.dumps([name, coll["sort"], coll.get("overview", ""), coll.get("order", "PremiereDate")])
        # its name too: a server still finishing a new collection can put back the one it was made under
        if created or st.get("meta") != meta or live[cid] != name:
            slowest = max(slowest, self.srv.set_details(cid, user_id, coll, name))
            st["meta"] = meta
            live[cid] = name
        st["name"] = name
        st["count"], st["updated"] = len(current - remove), int(time.time())
        save_json(self.state_file, state)
        if problem:
            print(f"   {key}: its titles and details are up to date, but the poster upload failed; it is tried again "
                  "next run")
            raise problem
        return created, added, len(remove), slowest

    def existing_ids(self, ids):
        """Drop ids the server no longer has (the index can be up to a day old), keeping order."""
        alive = set()
        for batch in chunks(ids, 100):
            alive |= self.srv.alive(batch)
        return [i for i in ids if i in alive]

    @contextlib.contextmanager
    def lock(self, wait=True):
        """One run at a time per data folder (cron, Docker scheduler, manual runs and the dashboard). With wait=False,
        raise Busy instead of waiting for another run to finish."""
        os.makedirs(self.data, exist_ok=True)
        try:
            import fcntl
        except ImportError:  # Windows: no advisory locks; run without one
            yield
            return
        with open(os.path.join(self.data, "cinesets.lock"), "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not wait:
                    raise Busy("A CineSets run is in progress. Try again when it has finished.")
                print("Another CineSets run is in progress; waiting for it to finish...")
                fcntl.flock(f, fcntl.LOCK_EX)
            except OSError as e:  # for example a network filesystem without lock support
                print(f"Could not lock the data folder ({e}); continuing without a lock.")
            yield

    # ------------------------------------------------------------ one run
    def run(self, cmd, colls, min_items):
        """Run plan, posters or apply for these collections. Returns a Result, whose `ok` is False when something
        failed or the run stopped early."""
        with self.lock():
            path = os.environ.get("CINESETS_REVIEW")
            if cmd == "apply" and path:
                self.approval = load_json(path, None)
                if not self.approval:
                    raise SystemExit("Review expired. Review the selection again.")
            self.font_tried = False  # each run tries once to download a font a poster needs (see poster_for)
            try:
                return self._run(cmd, colls, min_items)
            finally:
                self.approval = None
                self._titles = None  # let this run's index go once the run is over (the scheduler sleeps for hours)

    # ------------------------------------------------------------ ownership tools
    def adopt(self, colls, broad=False):
        """Take ownership of existing collections with CineSets' names, for example after a reinstall. A name several
        collections share is never adopted: CineSets can't tell which one is its own."""
        with self.lock():
            state = load_json(self.state_file, {})
            live = self.collections_by_id()
            if self.confirm_server(state, live, colls, broad):
                return
            owned = {v.get("id") for v in state.values()}
            for coll in colls:
                st = state.setdefault(coll["key"], {})
                if st.get("id") in live:
                    print(f"{coll['key']}: already managed by CineSets")
                    continue
                found = None
                for name in dict.fromkeys(n for n in (coll["name"], coll.get("create_name")) if n):
                    held = [c for c, n in live.items() if n == name]
                    if len(held) > 1:
                        print(f"{coll['key']}: {len(held)} collections are called {name!r}, so CineSets can't tell "
                              "which one is its own; not adopting any of them (rename or delete the others, then adopt "
                              "again)")
                        found = False
                        break
                    if held:
                        found = (held[0], name)
                        break
                if found is False:
                    continue
                if not found:
                    print(f"{coll['key']}: no collection named {coll['name']!r} on the server")
                elif found[0] in owned:
                    print(f"{coll['key']}: {found[1]!r} already belongs to another entry")
                else:
                    st.clear()
                    st.update({"id": found[0], "name": found[1]})
                    owned.add(found[0])
                    print(f"{coll['key']}: adopted {found[1]!r}; the next apply updates its titles, poster and name")
            save_json(self.state_file, state)

    def remove(self, keys, catalogue):
        """Delete collections CineSets created, by key (from its own record, not the collections file).
        A collection is only deleted while it still carries a name CineSets gave it. Returns how many were deleted."""
        by_key = {c["key"]: c for c in catalogue}
        with self.lock():
            state = load_json(self.state_file, {})
            self.check_server(state)
            self.run_id = secrets.token_hex(12)
            n = self._delete(keys, by_key, state, self.collections_by_id())
            save_json(self.state_file, state)
            return n

    def _delete(self, keys, by_key, state, live, why=""):
        """remove() without the lock, for a run that already holds it (seasonal collections out of season)."""
        n = 0
        for key in keys:
            st = state.get(key) or {}
            cid = st.get("id")
            if not cid or cid not in live:
                state.pop(key, None)
                continue
            if not self.owned_name_ok(st, live[cid], by_key.get(key)):
                if st.get("name") or key in by_key:
                    print(f"{key}: collection {cid} is now called {live[cid]!r}; not deleting it")
                else:
                    print(f"{key}: CineSets' record doesn't say what it named collection {cid} (now {live[cid]!r}), "
                          f"and {key} isn't in the collections file any more, so it can't be sure the collection is "
                          f"still its own; not deleting it (delete it on the server yourself if it is, then run: "
                          f"cinesets forget {key})")
                continue
            coll = by_key.get(key) or {"key": key, "name": live[cid]}
            before, _ = self.srv.placement(cid, coll)
            members = self.srv.members(cid, self.srv.admin_user())
            self.verify_members(key, cid, members, before)
            activity.remember(self, coll, cid, self.shown_name(coll, st, live[cid]), members, None, before, [])
            self.srv.delete_collection(cid)
            print(f"deleted {live.pop(cid)!r}{why}")
            n += 1
            state.pop(key, None)
            save_json(self.state_file, state)
        return n

    def forget(self, keys):
        """Drop CineSets' record of these collections without touching the server: they stay as they are, and from
        then on CineSets treats them like anyone else's. Returns the keys it had a record of."""
        with self.lock():
            state = load_json(self.state_file, {})
            known = [k for k in keys if k in state]
            for key in keys:
                st = state.pop(key, None)
                if st is None:
                    print(f"{key}: CineSets has no record of it, so there is nothing to forget")
                elif st.get("id"):
                    called = f" ({st['name']!r})" if st.get("name") else ""
                    print(f"{key}: forgot collection {st['id']}{called}. It stays on your server as it is, and CineSets "
                          "won't change or delete it")
                else:
                    print(f"{key}: forgot it (CineSets hadn't made it on the server)")
            save_json(self.state_file, state)
            return known

    def owned_keys(self):
        return [k for k, v in load_json(self.state_file, {}).items() if v.get("id")]

    @staticmethod
    def stop_reason(e):
        """Why a run stops after this error, or None to carry on with the next collection: the server not answering,
        turning the key down, still asking CineSets to slow down after its retries, or failing itself."""
        if isinstance(e, requests.RequestException):
            return f"the server did not answer ({type(e).__name__})"
        status = e.status if isinstance(e, ServerError) else None
        if status in (401, 403):
            return f"the server turned down CineSets' API key (HTTP {status})"
        if status == 429:
            return "the server kept asking CineSets to slow down (HTTP 429)"
        if (status or 0) >= 500:
            return f"the server had a problem (HTTP {status})"
        return None

    @classmethod
    def struggling(cls, e):
        """stop_reason, but only when the server is out of reach or asking to be left alone, after the retries. Reading
        a picture can fail in ways that say nothing about the server (none there, or one it can't open: a 500)."""
        dropped = isinstance(e, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError))
        return cls.stop_reason(e) if dropped or (isinstance(e, ServerError) and e.status in BUSY) else None

    def verify_members(self, key, cid, current, placement):
        if self.approval:
            row = self.approval["rows"][key]
            if cid != row["cid"] or sorted(current) != row["members"] or placement != row["before"]:
                raise ReviewChanged("The collection changed after review. Review it again.")

    def _run(self, cmd, colls, min_items):
        result = Result(cmd)
        with activity.tracking(self, result) if cmd == "apply" else contextlib.nullcontext():
            try:
                self._steps(cmd, colls, min_items, result)
            except (requests.RequestException, ServerError) as e:  # outside a collection: listing them, say
                print(f"!! {e}")
                result.failed += 1
                result.stopped = self.stop_reason(e) or "the server answered with an error"
            except WrongServer as e:
                print(f"!! {e}")
                result.failed += 1
                result.stopped = "CineSets' record of its collections isn't known to be this server's"
        if result.stopped:
            print(f"Stopped early: {result.stopped}")
        print(result.summary())
        return result

    def _steps(self, cmd, colls, min_items, result):
        lists.new_run()
        tmdb_new_run()
        self.stale_sources.clear()
        self.fresh_titles.clear()
        state = load_json(self.state_file, {})
        try:
            self.check_server(state, bind=cmd == "apply")
        except (requests.RequestException, ServerError):
            if cmd == "apply":
                raise
        index = self.get_index(strict=cmd == "apply")
        used, todo = set(), []  # (collection, its titles), or (collection, None) for one out of season
        for coll in colls:
            if self.halt():
                result.stopped = "asked to stop"
                return
            key = coll["key"]
            result.rows[key] = {"name": coll["name"], "status": "unknown"}
            if not in_season(coll.get("active")):
                print(f"{coll['key']:<28} out of season (it runs from {coll['active'][0]} to {coll['active'][1]})")
                todo.append((coll, None))
                continue
            try:
                ids, wanted, matched = self.resolve(coll, index)
            except Exception as e:  # a dead list must not take the whole run down, but a struggling server does
                print(f"!! {coll['key']}: {e}")
                result.rows[key]["sources"] = activity.sources(self.data, coll, self.cfg)
                result.note(key, "failed", "Could not read source or library", retry=True)
                result.stopped = self.stop_reason(e)
                if result.stopped:
                    return
                continue
            result.rows[key].update(sources=activity.sources(self.data, coll, self.cfg), count=len(ids))
            if any(s["stale"] and (s["at"] or self.scheduled or self.approval or coll.get("tmdb_collections"))
                   for s in result.rows[key]["sources"]):
                self.stale_sources.add(key)
            top = ", ".join(index["items"][i]["n"] or "?" for i in ids[:4])  # a title can come without a name
            print(f"{coll['key']:<28} list {wanted:>4}  in library {matched:>4}  using {len(ids):>4}  | {top}")
            need = self.minimum(coll, min_items)
            # even with --min 0: an empty collection is never made, and one CineSets made is never emptied
            if len(ids) < need or not ids:
                why = f"below its minimum ({len(ids)} of {need} matches)" if len(ids) < need else "no matches"
                where = "left as it is on the server" if (state.get(coll["key"]) or {}).get("id") else "not made"
                print(f"   {coll['key']}: {why}, so it is {where}")
                result.note(key, "below", why)
                continue
            todo.append((coll, ids))
        if cmd == "plan":
            self._plan(todo, state, result)
            return

        if self.approval:
            from .review import verify
            if not verify(self, todo, state, index):
                result.stopped = "The saved settings, target or membership changed. Review the selection again."
                return
        drawn, undrawn = {}, set()
        for coll, ids in todo:
            if ids is None:
                continue
            try:
                drawn[coll["key"]] = self.poster_for(coll, ids, index, state, used)
            except Exception as e:  # one bad poster must not stop the rest, nor keep its collection's titles back
                result.stopped = self.struggling(e)
                if result.stopped:
                    print(f"!! {coll['key']}: poster failed: {e}")
                    result.note(coll["key"], "failed", "The server stopped answering", retry=True)
                    break
                print(f"!! {coll['key']}: poster failed: {e}" + ("" if cmd == "posters" else
                                                                 "; its titles are still updated"))
                (state.get(coll["key"]) or {}).pop("design", None)  # draw it again next run
                undrawn.add(coll["key"])
        save_json(self.state_file, state)
        if cmd == "posters":
            result.created, result.failed = len(drawn), result.failed + len(undrawn)
            for s in self.contact_sheets(list(drawn)):
                print("sheet:", s)
            return
        if result.stopped:
            return

        if self.approval and not activity.files_unchanged(self.approval):
            result.stopped = "Settings changed while preparing posters. Review the selection again."
            return
        # Freeze the full page order before writing. The catalogue can change during a long run.
        picked = {}
        if self.srv.ORDER_COLLECTIONS:
            from . import catalog
            choices = catalog.picked(self.cfg, catalog.load(self.cfg), quiet=True)
            picked = {c["key"]: c for c in sorted(choices, key=lambda c: c["sort"])}
        live = self.collections_by_id()
        user_id = self.srv.admin_user()
        for coll, ids in todo:
            if self.halt():
                result.stopped = "asked to stop"
                break
            key = coll["key"]
            if self.approval and not activity.files_unchanged(self.approval):
                result.stopped = "Settings changed during Apply. Review the remaining collections again."
                break
            try:
                if ids is None:
                    if (state.get(key) or {}).get("id") in live:
                        if self._delete([key], {key: coll}, state, live, ", as it is out of season"):
                            result.note(key, "deleted", "Out of season")
                        else:
                            result.note(key, "blocked", "Check ownership before deleting")
                    else:
                        result.note(key, "unchanged", "Out of season")
                    continue
                prior = dict(state.get(key) or {})
                before, after = self.srv.placement(prior.get("id"), coll)
                applied = self.apply_collection(coll, ids, drawn.get(key), state, live, user_id, min_items)
                if applied is None:
                    result.note(key, "below", "Too few titles still available")
                    continue
                created, added, removed, slowest = applied
            except Exception as e:
                gone = isinstance(e, requests.RequestException)
                print(f"!! {key}: {'the server did not answer (' + type(e).__name__ + ')' if gone else e}")
                transient = isinstance(e, (requests.RequestException, ServerError, StaleSource))
                reason = (str(e) if isinstance(e, (ReviewChanged, StaleSource)) else
                          "Server write failed" if transient else "Check ownership and available titles")
                retry = transient or (isinstance(e, MembershipMismatch) and not self.approval)
                if isinstance(e, (MembershipMismatch, StaleSource)) and "count" in state.get(key, {}):
                    result.rows[key]["count"] = state[key]["count"]
                result.note(key, "failed" if transient else "blocked", reason, retry=retry)
                result.stopped = self.stop_reason(e)
                if result.stopped:
                    break
                continue
            if key in undrawn:
                result.note(key, "failed", "Poster could not be drawn", retry=True)
            elif created:
                result.note(key, "created")
            elif added or removed or before != after or any(prior.get(k) != state[key].get(k) for k in ("meta", "poster")):
                result.note(key, "updated")
            else:
                result.note(key, "unchanged")
            print(f"{'created' if created else 'updated'} {coll['name']!r}: +{added} -{removed}, slowest write {slowest:.1f}s"
                  + (", without a new poster" if key in undrawn else ""))
            if slowest > self.cfg["slow_write_limit"]:
                result.stopped = f"the server is taking writes very slowly (one took {slowest:.0f} s)"
                break
        else:  # every collection was dealt with: put them in page order, if the server needs telling
            if not picked:
                return
            mine = {k: state[k]["id"] for k, c in picked.items()
                    if (cid := state.get(k, {}).get("id")) in live and self.owned_name_ok(state[k], live[cid], c)}
            if self.approval or self.retrying:
                scope = {coll["key"] for coll in colls}
                mine = {k: cid for k, cid in mine.items() if k in scope}
            try:
                self.srv.arrange(mine)
            except (requests.RequestException, ServerError) as e:
                print(f"!! could not put the collections in order: {e}")
                result.failed += 1

    def _plan(self, todo, state, result):
        """What apply would do, from one read-only listing of the server's collections."""
        try:
            live = self.collections_by_id()
        except (requests.RequestException, ServerError) as e:
            print(f"   (could not list the collections on the server, so this only shows what matched: {e})")
            result.listed = False
            result.matched = sum(1 for _, ids in todo if ids is not None)
            result.unknown = len(todo)
            return
        for coll, ids in todo:
            key = coll["key"]
            st = state.get(key) or {}
            cid = st.get("id") if st.get("id") in live else None
            if ids is None:
                if cid and self.owned_name_ok(st, live[cid], coll):
                    print(f"   {key}: apply would delete {live[cid]!r}, as it is out of season")
                    result.note(key, "deleted", "Out of season")
                elif cid:
                    result.note(key, "blocked", "Check ownership")
                else:
                    result.note(key, "unchanged", "Out of season")
                continue
            if st.get("id") and not cid:
                print(f"   {key}: the collection CineSets made was deleted on the server, so apply would make it again "
                      "(unpick it to stop that)")
            try:
                if cid and not self.owned_name_ok(st, live[cid], coll):
                    raise RuntimeError(self.renamed(key, cid, live[cid]))
                if cid or (st.get("pending") and len(self.claimable(key, st, state, live)) == 1):
                    print(f"   {key}: membership not compared in a fast plan")
                    result.note(key, "unknown", "Use Review changes to compare titles")
                else:
                    self.check_name_free(coll, live)
                    result.note(key, "created")
                live["planned:" + key] = coll["name"]
            except RuntimeError as e:
                print(f"!! {key}: {e}")
                result.note(key, "blocked", "Check ownership")
