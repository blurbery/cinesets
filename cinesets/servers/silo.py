# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Silo: a client for the parts of Silo's own API (/api/v2) CineSets uses.

Silo's Jellyfin-compatible port can show collections but not make them, so CineSets talks to Silo's main address.
Its collections are manual Silo library collections, each in one library: the one most of its titles are in (a Silo
collection can only hold titles from its libraries, and in any other library it would show up empty). Titles are
Silo content ids such as movie-tmdb-105, which carry one provider id; a TV show's others are looked up once and kept
in data/silo-ids.json, so lists match the same shows they match on Emby."""
import os
import re
import sys
import time
from collections import Counter
from functools import partial
from urllib.parse import quote, urljoin, urlparse

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

from .. import __version__
from ..store import load_json, save_json
from . import BUSY, IncompleteRead, ServerError, public_info, send, verify_setting, warn_plain_http
from .base import Server

PAGE = 200            # the most Silo sends in one page
ID_LOOKUP_PAUSE = 0.05
ID_RECHECK = 7 * 24 * 3600   # a show missing some of its ids is looked up again after a week, in case Silo has them now
SORTS = {"PremiereDate": {"field": "release_date", "order": "asc"}, "SortName": {"field": "title", "order": "asc"}}
CONTENT_ID = re.compile(r"^(movie|series)-(tmdb|imdb|tvdb)-(.+)$")


def content_ids(content_id):
    """The provider id a Silo content id is built from: movie-tmdb-105 -> {"tmdb": "105"}. Local ids have none."""
    m = CONTENT_ID.match(content_id or "")
    return {m.group(2): m.group(3)} if m else {}


def provider_id(value):
    """tmdb ids can come back as 1931-some-slug; keep the number."""
    m = re.match(r"^(tt)?\d+", str(value or "").strip())
    return m.group(0) if m else ""


def kept_ids(entry):
    """A show's ids as data/silo-ids.json keeps them: {"ids": {...}, "checked": when}, or only the ids (older files)."""
    if isinstance(entry, dict) and "checked" in entry:
        return entry.get("ids") or {}
    return entry if isinstance(entry, dict) else {}


def look_up(entry, now):
    """Whether a show's ids need looking up: never looked up, or missing some and not looked up for a week (older
    files have no date, so those are looked up again once)."""
    if entry is None:
        return True
    ids = kept_ids(entry)
    if all(ids.get(k) for k in ("tmdb", "imdb", "tvdb")):
        return False
    return now - (entry.get("checked") or 0) >= ID_RECHECK


PORTS = {"http": 80, "https": 443}


def _origin(url):
    """Scheme, host and port: two links go to the same place only if all three match. None for a link that isn't a
    plain http(s) address, or that Python's URL parser and the one requests connects with would read differently:
    urlparse takes https://evil.example\\@silo.example/ to be silo.example, but requests goes to evil.example, so
    trusting urlparse alone would send Silo's API key to another host. A link whose origin is None is never fetched."""
    if re.search(r"[\\\s\x00-\x1f\x7f]", url):
        return None
    u = urlparse(url)
    if u.scheme not in PORTS or not u.hostname or "@" in u.netloc:
        return None
    try:
        v = parse_url(url)
        port = u.port
    except (LocationParseError, ValueError):
        return None
    mine = (u.scheme, u.hostname, port or PORTS[u.scheme])
    theirs = ((v.scheme or "").lower(), (v.host or "").lower().strip("[]"), v.port or PORTS.get((v.scheme or "").lower()))
    return mine if mine == theirs else None


COMPAT_NOTE = "That is Silo's Jellyfin-compatible port. CineSets needs Silo's own address, the one its web app opens on."


def _own_api(url, verify=True):
    info = public_info(url, "/api/v2/system/info", verify)
    return bool(info and info.get("api_major") and "contract_digest" in info)


class SiloServer(Server):
    TYPE = "silo"
    ORDER_COLLECTIONS = True
    MEMBERSHIP_BATCH = 1
    KEY_PAGE = "Admin > API keys"
    SETUP_NOTE = ("CineSets needs a Silo API key that belongs to an administrator and has no scopes. Make one under "
                  "Admin > API keys (name it CineSets).")

    @staticmethod
    def trim(url):
        return url

    @staticmethod
    def detect(url, verify=True):
        """("silo", url, None) if Silo's own API answers at `url`. Given Silo's Jellyfin-compatible port (it says who it
        is on its sign-in page), Silo's own address on port 8080 with a note, or None for the address if Silo's
        isn't there, so setup asks for it."""
        if _own_api(url, verify):
            return "silo", url, None
        info = public_info(url, "/Branding/Configuration", verify)
        if info and "Silo" in str(info.get("LoginDisclaimer") or ""):
            guess = urlparse(url)._replace(netloc=f"{urlparse(url).hostname}:8080", path="").geturl()
            return "silo", (guess if _own_api(guess, verify) else None), COMPAT_NOTE
        return None

    def __init__(self, cfg):
        srv = cfg["server"]
        if not srv["api_key"]:
            raise SystemExit("No API key: set server.api_key in config.yml or CINESETS_API_KEY")
        self.cfg = cfg
        self.root = srv["url"]
        self.base = self.root + "/api/v2"
        warn_plain_http(self.root)
        self.verify = verify_setting(cfg)
        self.pause = float(cfg["write_pause"])
        self.session = requests.Session()
        self.session.headers.update({"accept": "application/json", "Authorization": f"Bearer {srv['api_key']}",
                                     "User-Agent": f"CineSets/{__version__} (+https://github.com/blurbery/cinesets)"})
        self.ids_file = os.path.join(cfg.path("data_dir"), "silo-ids.json")
        self._profile = None
        self._folders = None
        self._where = {}        # content id -> the libraries it is in, from the library index
        self._home = {}         # collection key -> the library it lives in
        self._attached = {}     # collection id -> its libraries, as Silo has them
        self._moving = {}       # collection id -> the libraries it had before prepare()
        self._titles = {}       # collection id -> its name
        self._batch = True      # whether this Silo looks titles up in batches (builds from 21 December 2026)
        self._here = set()      # titles looked up one at a time this run and found
        self._next = {}         # collection id -> the position the next added title gets

    # ------------------------------------------------------------ requests
    def request(self, method, path, timeout=120, retry=None, **kw):
        """One request, and how long the try that got its answer took. Reads are sent again after a dropped connection
        or a busy answer, and so are writes whose caller says retry=True: ones that do the same thing however often
        they arrive. Any request is sent again after a 429, which says Silo turned it away."""
        # never follow redirects: the API key travels in headers and must not reach another host
        again = method == "GET" if retry is None else retry
        r, took = send(partial(self.session.request, method), self.base + path, again, timeout=timeout,
                       allow_redirects=False, verify=self.verify, **kw)
        if 300 <= r.status_code < 400:
            raise ServerError(f"{method} {path.split('?')[0]} was redirected to {r.headers.get('Location', '?')}: "
                              f"set server.url to the address Silo answers on directly", r.status_code)
        if r.status_code not in (200, 201, 204):
            raise ServerError(f"{method} {path.split('?')[0]} -> {r.status_code} {self.problem(r)}", r.status_code)
        return r, took

    def call(self, method, path, timeout=120, retry=None, **kw):
        return self.request(method, path, timeout, retry, **kw)[0]

    @classmethod
    def problem(cls, r):
        """Silo's own words for a refused request, and what to do about it."""
        try:
            body = r.json()
        except ValueError:
            body = None
        silo = isinstance(body, dict)  # Silo answers with problem JSON; anything else is from something in front of it
        detail = (str(body.get("detail") or body.get("title") or "") if silo else r.text)[:200]
        # A refused field only says "see errors" in detail, and the reason is in errors[].detail: since November 2026
        # (Silo-Server/silo-server#3933) that includes a collection name another one in the library has, case aside
        reasons = [str(e.get("detail") or "") for e in (body.get("errors") or []) if isinstance(e, dict)] if silo else []
        if any(reasons):
            detail += " (" + "; ".join(x for x in reasons if x)[:200] + ")"
        if r.status_code == 401:
            detail += (f" (Silo did not accept the API key: make one under {cls.KEY_PAGE} that belongs to an "
                       "administrator and has no scopes, and put it in server.api_key)")
        elif r.status_code == 403:
            detail += (" (CineSets needs an API key that belongs to an administrator and has no scopes: make one under "
                       f"{cls.KEY_PAGE} in Silo and put it in server.api_key)")
        elif r.status_code == 409 and "section" in detail.lower():
            detail += " (take the collection out of that Home or library section in Silo first, then run CineSets again)"
        elif r.status_code == 404 and not silo:
            detail = ("(nothing answered there, so server.url is probably not Silo's own address: use the one its web "
                      "app opens on, not its Jellyfin-compatible port)")
        elif r.status_code == 413:
            detail = ("(a proxy in front of Silo turned the upload away as too big: raise its limit, nginx's "
                      "client_max_body_size, to 10m say)")
        elif r.status_code == 429:
            detail += (" (Silo is limiting how often CineSets can ask, and still was after waiting: try again later, "
                       "or raise write_pause in config.yml)")
        return detail.strip()

    def get(self, path, **kw):
        return self.call("GET", path, **kw).json()

    def timed(self, method, path, pause=None, retry=None, **kw):
        """A write, then a pause that spares Silo. Returns the response and how long the write took."""
        r, took = self.request(method, path, retry=retry, **kw)
        # Writes start no closer together than `pause` (write_pause, or a tenth of it between titles), and the pause
        # after one is at least as long as it took, so Silo rests as long as it works however slow it gets. The pause
        # used to be `pause` plus the write's time, after a write that had already taken that long, which counted the
        # write's time twice: on a fast server writes came about twice as far apart as they needed to be, and a first
        # run on a big library could take most of an hour.
        floor = self.pause if pause is None else pause
        time.sleep(max(floor - took, min(took, 10)))
        return r, took

    def pages(self, path, **kw):
        """Every item of a paged list, or IncompleteRead if Silo hands back a cursor it gave before, or says there is
        more without saying where."""
        out, cursor, used = [], None, set()
        while True:
            sep = "&" if "?" in path else "?"
            page = self.get(path + (f"{sep}cursor={quote(cursor, safe='')}" if cursor else ""), **kw)
            out += page.get("items") or []
            cursor = (page.get("page") or {}).get("next_cursor")
            if not (page.get("page") or {}).get("has_more"):
                return out
            if not cursor or cursor in used:
                raise IncompleteRead(f"Silo didn't send all of {path.split('?')[0]} (it "
                                     f"{'sent the same page twice' if cursor else 'gave no way to read on'})")
            used.add(cursor)

    def profile(self):
        """The profile header the catalogue needs: the household's main profile."""
        if self._profile is None:
            profiles = self.get("/profiles").get("items") or []
            main = next((p for p in profiles if p.get("is_primary")), profiles[0] if profiles else None)
            if not main:
                raise SystemExit("The API key's account has no profile in Silo; sign in to Silo once to create one.")
            if main.get("library_restrictions_enabled") or main.get("max_content_rating") or main.get("max_advisory_age"):
                print(f"Note: the Silo profile {main.get('name')!r} has library or rating limits, so titles it can't "
                      "see are left out of collections.", file=sys.stderr)
            self._profile = {"X-Profile-Id": str(main["id"])}
        return self._profile

    def admin_user(self):
        self.get("/admin/collections/capabilities")  # a clear refusal now if the key isn't an administrator's
        return None

    def identity(self):
        """Silo's server id (builds from 20 September 2026), kept across addresses, restarts and restores."""
        try:
            return self.get("/system/identity").get("server_id") or None
        except ServerError as e:
            if e.status != 404:
                raise
            return None

    # ------------------------------------------------------------ libraries and titles
    def libraries(self):
        return self.pages("/libraries")

    def media_libraries(self):
        """Movie then TV libraries for setup, the biggest of each type first. The first one of a type is where
        collections live unless they're clearly anime, international or the like (see narrow), so it should be the
        main library, whatever order the libraries were added to Silo in."""
        kinds = {"movies": "movie", "series": "show"}
        libs = [(lib, kinds[lib["type"]]) for lib in self.libraries() if lib.get("type") in kinds]
        size = {str(lib["id"]): self.get(f"/catalog?library_id={quote(str(lib['id']))}&type={'movie' if kind == 'movie' else 'series'}"
                                         f"&limit=1", headers=self.profile()).get("total") or 0 for lib, kind in libs}
        libs.sort(key=lambda x: (x[1] != "movie", -size[str(x[0]["id"])]))  # stable: equal sizes keep Silo's order
        return [(lib["name"], kind) for lib, kind in libs]

    def library_folders(self):
        self._folders = {lib["name"]: str(lib["id"]) for lib in self.libraries()}
        return self._folders

    def folders(self):
        """library_folders(), asked for once."""
        return self.library_folders() if self._folders is None else self._folders

    def library_items(self, folder, kind, name):
        typ = "movie" if kind == "movie" else "series"
        cards = self.pages(f"/catalog?library_id={quote(folder)}&type={typ}&sort=title&skip_total=true"
                           f"&image_size=small&limit={PAGE}", headers=self.profile())
        out, seen, carded = [], set(), set()
        for c in cards:
            cid = c.get("content_id")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            # Silo builds from 6 November 2026 (Silo-Server/silo-server#3618) put the title's provider ids on its card,
            # the same ones its item details give, so a show needs no lookup and a film known by its IMDb id learns
            # its TMDB one. Older builds leave them off, and their shows are looked up as before.
            card = {k: v for k in ("tmdb", "imdb", "tvdb") for v in [provider_id(c.get(f"{k}_id"))] if v}
            if card:
                carded.add(cid)
            out.append({"id": cid, "name": c.get("title"), "year": c.get("year"), "ids": {**card, **content_ids(cid)},
                        "backdrop": bool(c.get("backdrop_url") or c.get("backdrop_thumbhash")),
                        "poster": bool(c.get("poster_url") or c.get("poster_thumbhash")),
                        "genres": c.get("genres") or []})
        if kind == "show":
            self.add_show_ids([it for it in out if it["id"] not in carded], name)
        return out

    def use_index(self, index):
        """Which libraries each title is in comes with the index, so a refresh that fails part way changes neither."""
        self._where = {i: it.get("l") or () for i, it in index["items"].items()}
        self._home.clear()
        self._here.clear()

    def narrow(self, coll, ids):
        """A collection lives in one library, picked from where its titles are, so it works whatever the libraries are
        called: the library that holds at least two thirds of them (an anime or an international collection, say),
        or else the first library of its type in config.yml that has any (a title in several counts for the first
        listed). Only titles in that library go in it."""
        folders = self.folders()
        libs = [folders[x["name"]] for x in self.cfg["libraries"] if x["type"] == coll["kind"] and x["name"] in folders]
        where = self._where
        votes = Counter(next((lib for lib in libs if lib in where.get(i, ())), None) for i in ids)
        votes.pop(None, None)
        if not votes:
            return ids
        best = max(libs, key=lambda lib: (votes[lib], -libs.index(lib)))
        home = best if votes[best] * 3 >= sum(votes.values()) * 2 else next(lib for lib in libs if votes[lib])
        self._home[coll["key"]] = home
        return [i for i in ids if home in where.get(i, ())]

    def add_show_ids(self, items, name):
        """A show's content id carries one provider id (TVDB when it has one); lists also match by IMDb and TMDB, so
        look the others up and keep them, with when they were looked up. A show with all three is looked up once; one
        missing some (or that Silo had no record of) is looked up again after a week (see look_up)."""
        known = load_json(self.ids_file, {})
        now = time.time()
        todo = [it for it in items if it["ids"] and look_up(known.get(it["id"]), now)]
        if todo:
            print(f"  looking up the ids of {len(todo)} shows in {name} (later runs reuse them)")
        for n, it in enumerate(todo, start=1):
            try:
                d = self.get(f"/catalog/items/{quote(it['id'], safe='')}", headers=self.profile())
            except ServerError as e:
                if e.status != 404:
                    raise
                d = {}
            found = {k: v for k, v in (("tmdb", provider_id(d.get("tmdb_id"))), ("imdb", provider_id(d.get("imdb_id"))),
                                       ("tvdb", provider_id(d.get("tvdb_id")))) if v}
            known[it["id"]] = {"ids": {**kept_ids(known.get(it["id"])), **found}, "checked": int(now)}
            if n % 250 == 0:
                save_json(self.ids_file, known)
                print(f"    {n} of {len(todo)}")
            time.sleep(ID_LOOKUP_PAUSE)
        if todo:
            save_json(self.ids_file, known)
        for it in items:
            it["ids"] = {**kept_ids(known.get(it["id"])), **it["ids"]}

    def genres(self, ids):
        out = {}
        for i in ids:
            try:
                d = self.get(f"/catalog/items/{quote(i, safe='')}", headers=self.profile())
            except ServerError as e:
                if e.status == 404:
                    continue
                raise
            out[i] = {g.lower() for g in d.get("genres") or []}
        return out

    def alive(self, ids):
        ids = list(ids)
        if self._batch and ids:
            try:
                got = self.call("POST", "/catalog/items/batch", json={"ids": ids}, headers=self.profile(), retry=True)
                return set(ids) - set(got.json()["missing_ids"])
            except ServerError as e:
                if e.status not in (404, 405):
                    raise
                self._batch = False  # an older Silo: one at a time, and each title once a run
        for i in ids:
            if i in self._here:
                continue
            try:
                self.get(f"/catalog/items/{quote(i, safe='')}?image_size=small", headers=self.profile())
            except ServerError as e:
                if e.status != 404:
                    raise
                continue
            self._here.add(i)
            time.sleep(ID_LOOKUP_PAUSE)
        return self._here.intersection(ids)

    def backdrop_image(self, item_id, width=1920, quality=90):
        size = "medium" if width > 800 else "small"
        d = self.get(f"/catalog/items/{quote(item_id, safe='')}?image_size={size}", headers=self.profile())
        if not d.get("backdrop_url"):
            raise ServerError(f"{item_id} has no backdrop", 404)
        return self.artwork(d["backdrop_url"], f"backdrop for {item_id}")

    def poster_image(self, item_id, width=400, quality=90):
        """A title's poster from the signed link in its catalogue entry (`poster_url`), fetched like a backdrop. Silo
        has posters 300 (small), 500 (medium) and 780 (large) wide, and picks the quality itself."""
        size = "small" if width <= 300 else "medium" if width <= 500 else "large"
        d = self.get(f"/catalog/items/{quote(item_id, safe='')}?image_size={size}", headers=self.profile())
        if not d.get("poster_url"):
            raise ServerError(f"{item_id} has no poster", 404)
        return self.artwork(d["poster_url"], f"poster for {item_id}")

    def artwork(self, link, what):
        """The picture at a catalogue entry's artwork link. The API key goes only to Silo's own scheme, host and port;
        a link to its storage, or Silo sending CineSets on to it, is fetched without the key (see from_storage)."""
        url = urljoin(self.root + "/", link)
        if _origin(url) is None:
            raise ServerError(f"{what}: Silo gave a link CineSets won't follow ({urlparse(url).scheme}://...)", 0)
        r = None
        if _origin(url) == _origin(self.root):  # Silo's own address, the only place the API key goes
            r = send(self.session.get, url, True, timeout=60, allow_redirects=False, verify=self.verify)[0]
            if 300 <= r.status_code < 400 and r.headers.get("Location"):
                url, r = urljoin(url, r.headers["Location"]), None  # Silo sent CineSets on to its storage
        # storage on another host having trouble costs a picture. It says nothing about Silo, so it has no status
        elsewhere = _origin(url) != _origin(self.root)
        if r is None:
            try:
                r = self.from_storage(url)
            except requests.RequestException as e:
                if not elsewhere:
                    raise
                raise ServerError(f"{what}: Silo's artwork storage did not answer ({type(e).__name__})") from e
        if r.status_code != 200:
            raise ServerError(f"{what} -> {r.status_code}", None if elsewhere else r.status_code)
        return r.content

    def from_storage(self, url, hops=3):
        """Artwork from Silo's storage, with a signed link: no API key goes with it. A redirect is followed only to the
        same scheme, host and port, a few at most, so a link can't send CineSets anywhere else."""
        for _ in range(hops + 1):
            # server.verify (off, or a CA file) is for Silo itself; storage elsewhere is checked against the usual CAs
            verify = self.verify if _origin(url) == _origin(self.root) else True
            r = send(requests.get, url, True, timeout=60, allow_redirects=False, verify=verify)[0]
            if not (300 <= r.status_code < 400 and r.headers.get("Location")):
                break
            onward = urljoin(url, r.headers["Location"])
            if _origin(onward) is None or _origin(onward) != _origin(url):
                raise ServerError(f"artwork storage sent CineSets on to {urlparse(onward).netloc}, another host, so it "
                                  "stopped there", r.status_code)
            url = onward
        return r

    # ------------------------------------------------------------ collections
    def list_collections(self):
        found = self.pages("/admin/collections")
        self._attached = {str(c["id"]): [str(x) for x in c.get("library_ids") or []] for c in found}
        self._titles = {str(c["id"]): c.get("title") for c in found}
        self._here.clear()  # a run lists the collections once, before it changes any
        return dict(self._titles)

    def library_ids(self, kind):
        folders = self.folders()
        ids = [folders[lib["name"]] for lib in self.cfg["libraries"] if lib["type"] == kind and lib["name"] in folders]
        if not ids:
            raise RuntimeError(f"none of the {kind} libraries in config.yml are on the server")
        return ids

    def create_collection(self, name, coll, ids):
        home = self._home.get(coll["key"])
        libs = [home] if home else self.library_ids(coll["kind"])
        # Silo turns down a name another collection in the library has, case aside. It is made under a passing name, so
        # that would only come out when it gets its own, with the collection already there
        wanted = str(coll.get("name") or name).casefold()
        clash = next((t for c, t in self._titles.items()
                      if str(t or "").casefold() == wanted and set(self._attached.get(c, ())) & set(libs)), None)
        if clash:
            raise ServerError(f"a collection named {clash!r} already exists in that library, and Silo doesn't tell names "
                              "apart by their capitals", 409)
        body = {"title": name, "slug": f"cinesets-{coll['key']}", "library_ids": libs,
                "description": coll.get("overview", ""), "collection_type": "manual", "visibility": "visible"}
        # never sent twice: a try that failed may still have made it
        r, took = self.timed("POST", "/admin/collections", json=body, retry=False)
        cid = str(r.json()["id"])
        self._next[cid], self._attached[cid], self._titles[cid] = 0, libs, name
        return cid, took  # its titles go in one at a time, which can fail: the engine has the id first

    def wait_until_ready(self, cid, user_id):
        pass  # usable as soon as it is made

    def restore_placement(self, cid, libraries):
        """Restore a previously verified library assignment."""
        self.timed("PATCH", f"/admin/collections/{cid}", json={"library_ids": libraries}, headers={"If-Match": "*"},
                   retry=True)
        self._attached[cid] = list(libraries)

    def placement(self, cid, coll):
        """The current and proposed library IDs. Empty when collections span the server."""
        home = self._home.get(coll["key"])
        current = list(self._attached.get(cid, ()))
        if "kind" not in coll:  # deletion of a custom collection whose definition is no longer present
            return current, []
        return current, [home] if home else current or self.library_ids(coll["kind"])

    def prepare(self, cid, coll):
        """When a collection's library (see narrow) changed, add the new one beside those it is in, as it can only take
        titles from a library it is in. settle() takes the old ones away once it holds all its new titles, so a
        run that stops in between leaves it where it was as well, and the next run carries on."""
        home, now = self._home.get(coll["key"]), self._attached.get(cid)
        if not home or now == [home]:
            return
        if now is None:
            now = self.attached(cid)
        self._moving[cid] = now
        if home not in now:
            self.attach(cid, now + [home])

    def settle(self, cid, coll, done):
        before = self._moving.pop(cid, None)
        if before is None:
            return
        if done:
            self.attach(cid, [self._home[coll["key"]]])
        elif set(self.attached(cid)) != set(before):  # asked, as a write that failed may still have gone through
            self.attach(cid, before)

    def attached(self, cid):
        """The libraries a collection is in now, as Silo says."""
        return [str(x) for x in self.get(f"/admin/collections/{cid}").get("library_ids") or []]

    def attach(self, cid, libs):
        self.timed("PATCH", f"/admin/collections/{cid}", json={"library_ids": libs}, headers={"If-Match": "*"},
                   retry=True)
        self._attached[cid] = libs

    def members(self, cid, user_id):
        rows = self.pages(f"/admin/collections/{cid}/items?limit={PAGE}")
        self._next[cid] = max((r.get("position") or 0 for r in rows), default=-1) + 1
        return {r["media_item_id"] for r in rows}

    def add_items(self, cid, ids):
        """One write per title, with a short pause between them. Titles Silo no longer has are skipped. Adding a title
        twice changes nothing, so a failed write is tried again."""
        slowest, gone = 0.0, 0
        for i in ids:
            pos = self._next.get(cid, 0)
            try:
                took = self.timed("PUT", f"/admin/collections/{cid}/items/{quote(i, safe='')}", json={"position": pos},
                                  pause=self.pause / 10, retry=True)[1]
            except ServerError as e:
                if e.status != 404:
                    raise
                gone += 1
                continue
            self._next[cid] = pos + 1
            slowest = max(slowest, took)
        if gone:
            print(f"   {gone} titles were not in Silo any more and were left out")
        return slowest

    def remove_items(self, cid, ids):
        slowest = 0.0
        for i in ids:
            try:
                took = self.timed("DELETE", f"/admin/collections/{cid}/items/{quote(i, safe='')}",
                                  pause=self.pause / 10, retry=True)[1]
            except ServerError as e:
                if e.status != 404:  # not a member: already out, perhaps by a try whose answer was lost
                    raise
                continue
            slowest = max(slowest, took)
        return slowest

    def poster_tag(self, cid):
        try:
            return self.get(f"/admin/collections/{cid}").get("poster_thumbhash")
        except ServerError as e:
            if e.status in BUSY:
                raise
            return None

    def upload_poster(self, cid, raw, user_id):
        r, took = self.timed("PUT", f"/admin/collections/{cid}/poster",
                             files={"image": ("poster.jpg", raw, "image/jpeg")}, retry=True)
        try:
            body = r.json()
        except ValueError:
            body = {}
        return bool(body.get("poster_url") or body.get("poster_thumbhash") or self.poster_tag(cid)), took

    def set_details(self, cid, user_id, coll, name):
        """Name, description and the order titles show in (Silo has no sort name; arrange places collections)."""
        body = {"title": name, "description": coll.get("overview", ""),
                "sort_config": SORTS.get(coll.get("order", "PremiereDate"), {})}
        took = self.timed("PATCH", f"/admin/collections/{cid}", json=body, headers={"If-Match": "*"}, retry=True)[1]
        self._titles[cid] = name
        return took

    def delete_collection(self, cid):
        try:
            self.timed("DELETE", f"/admin/collections/{cid}", headers={"If-Match": "*"}, retry=True)
        except ServerError as e:
            if e.status != 404:  # gone already, by a try whose answer was lost on the way back
                raise
        self._titles.pop(cid, None)

    def arrange(self, owned):
        """Put these collections in Collections page order in each library, in the places they already hold among any
        others (which stay where they are). owned: collection key -> id, for the picked ones CineSets made."""
        # The engine supplies the order from the catalogue it checked before the first write.
        ours = {cid: n for n, cid in enumerate(owned.values())}
        moved = 0
        for lib in dict.fromkeys(self.folders()[x["name"]] for x in self.cfg["libraries"] if x["name"] in self.folders()):
            r = self.call("GET", f"/admin/collections/order?library_id={quote(lib)}")
            now = [str(i) for i in r.json().get("ordered_ids") or []]
            mine = sorted((i for i in now if i in ours), key=lambda i: ours[i])
            it = iter(mine)
            want = [next(it) if i in ours else i for i in now]
            if want != now:
                self.timed("PUT", "/admin/collections/order", json={"library_id": lib, "ordered_ids": want},
                           headers={"If-Match": r.headers.get("ETag") or "*"}, retry=True)
                moved += 1
        if moved:
            print(f"Put the collections in order in {moved} libraries.")


SERVER = SiloServer
