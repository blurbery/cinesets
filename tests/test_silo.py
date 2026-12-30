# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Silo, against an in-memory Silo that answers the /api/v2 requests CineSets makes: the real SiloServer client runs
on top of it, from the library index to the collections, their posters and their order on the page."""
import builtins
import getpass
import io
import json
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from PIL import Image

from cinesets import activity, catalog, cli, config, review
from cinesets.engine import Engine
from cinesets.servers import IncompleteRead, ServerError, silo
from cinesets.store import load_json

KEY = "sa_test"
YML = """collections:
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
  - key: s-drama
    group: genres
    type: show
    title: Drama
    min: 2
    lists: [someone/drama]
    exclude_genres: [Talk]
"""
MOVIES = [("movie-tmdb-105", "Back to the Future", 1985), ("movie-tmdb-165", "Back to the Future Part II", 1989),
          ("movie-tmdb-196", "Back to the Future Part III", 1990), ("movie-imdb-tt0133093", "The Matrix", 1999)]
ANIME = [("movie-tmdb-129", "Spirited Away", 2001), ("movie-tmdb-128", "Princess Mononoke", 1997),
         ("movie-tmdb-4935", "Howl's Moving Castle", 2004)]
SHOWS = [  # content id, title, year, genres, the other ids Silo knows
    ("series-tvdb-305288", "Stranger Things", 2016, ["Drama"], {"imdb_id": "tt4574334", "tmdb_id": "66732"}),
    ("series-tvdb-289574", "The Late Show", 2015, ["Talk"], {"imdb_id": "tt3697842", "tmdb_id": "63770"}),
    ("series-tvdb-121361", "Game of Thrones", 2011, ["Drama"], {"imdb_id": "tt0944947", "tmdb_id": "1399-game-of-thrones"}),
    ("series-tmdb-95396", "Severance", 2022, ["Drama"], {"imdb_id": "tt11280740"}),
]
LIST = [  # what the list gives: matched by TVDB, by IMDb only, by TMDB only, and a talk show to leave out
    {"mediatype": "show", "rank": 1, "tvdbid": 305288},
    {"mediatype": "show", "rank": 2, "imdb_id": "tt0944947"},
    {"mediatype": "show", "rank": 3, "id": 95396},
    {"mediatype": "show", "rank": 4, "tvdbid": 289574},
]


def jpeg(colour=(30, 60, 90)):
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), colour).save(buf, "JPEG")
    return buf.getvalue()


class Resp:
    def __init__(self, status=200, data=None, headers=None, content=b""):
        self.status_code, self._data, self.headers, self.content = status, data, headers or {}, content
        self.text = json.dumps(data) if data is not None else ""

    def json(self):
        if self._data is None:
            raise ValueError("no body")
        return self._data


def problem(status, detail):
    return Resp(status, {"type": "about:blank", "title": "Error", "status": status, "detail": detail},
                {"Content-Type": "application/problem+json"})


class FakeSilo:
    """Libraries, titles and library collections in memory, behind the same paths and rules as Silo's /api/v2."""

    def __init__(self):
        self.libraries = [{"id": "1", "name": "Movies", "type": "movies"}, {"id": "2", "name": "TV Shows", "type": "series"},
                          {"id": "3", "name": "Concerts", "type": "mixed"}, {"id": "4", "name": "Movies Anime", "type": "movies"}]
        self.items = {}
        for cid, title, year in MOVIES:
            self.items[cid] = {"title": title, "year": year, "lib": "1", "genres": ["Adventure"], "ids": {}}
        for cid, title, year in ANIME:
            self.items[cid] = {"title": title, "year": year, "lib": "4", "genres": ["Animation"], "ids": {}}
        for cid, title, year, genres, ids in SHOWS:
            self.items[cid] = {"title": title, "year": year, "lib": "2", "genres": genres, "ids": ids}
        self.collections = {}
        self.order = {"1": [], "2": [], "3": [], "4": []}
        self.revision = 1
        self.calls = []
        self.next_id = 500
        self.rate_limit = 0
        self.not_admin = False
        self.no_poster = {"movie-imdb-tt0133093"}   # a title Silo has no poster for
        self.card_ids = False                       # builds from 6 November 2026 put provider ids on catalog cards
        self.batches = True                         # builds from 21 December 2026 look titles up in batches
        self.server_id = None                       # builds from 20 September 2026 have an id of their own

    def add_collection(self, title, lib, kind="manual"):
        cid = str(self.next_id)
        self.next_id += 1
        self.collections[cid] = {"id": cid, "title": title, "slug": title.lower(), "library_ids": [lib],
                                 "collection_type": kind, "description": "", "sort_config": {}, "items": {},
                                 "poster": None}
        self.order[lib].append(cid)
        return cid

    def writes(self):
        return [c for c in self.calls if c[0] != "GET" and c[1] != "/catalog/items/batch"]  # that one only reads

    @staticmethod
    def page(rows, q, size=2):
        start = int(q.get("cursor", 0))
        more = start + size < len(rows)
        return {"items": rows[start:start + size], "total": len(rows),
                "page": {"has_more": more, **({"next_cursor": str(start + size)} if more else {})}}

    def request(self, method, url, timeout=None, allow_redirects=True, headers=None, json=None, files=None, **kw):
        u = urlparse(url)
        path = u.path[len("/api/v2"):]
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.calls.append((method, path + (f"?{u.query}" if u.query else "")))
        headers = {**self.headers, **(headers or {})}
        if headers.get("Authorization") != f"Bearer {KEY}":
            return problem(401, "Authentication required")
        if self.rate_limit:
            self.rate_limit -= 1
            return Resp(429, {"detail": "slow down"}, {"Retry-After": "0"})
        parts = path.strip("/").split("/")
        if path == "/profiles":
            return Resp(data={"items": [{"id": "77", "name": "Main", "is_primary": True}]})
        if path == "/libraries":
            return Resp(data={"items": self.libraries})
        if path == "/catalog":
            assert headers.get("X-Profile-Id") == "77", "the catalogue needs the profile header"
            typ = "movie" if q["type"] == "movie" else "series"
            rows = [{"content_id": cid, "type": typ, "title": it["title"], "year": it["year"], "genres": it["genres"],
                     "backdrop_thumbhash": "x", **({"poster_thumbhash": "p"} if cid not in self.no_poster else {}),
                     **(it["ids"] if self.card_ids else {})}
                    for cid, it in self.items.items() if it["lib"] == q["library_id"] and cid.startswith(typ)]
            return Resp(data=self.page(rows, q))
        if path == "/system/identity" and self.server_id:
            return Resp(data={"server_id": self.server_id})
        if path == "/catalog/items/batch" and method == "POST":
            if not self.batches:
                return problem(405, "method not allowed")
            assert headers.get("X-Profile-Id") == "77" and 0 < len(json["ids"]) <= 100 == max(100, len(set(json["ids"])))
            return Resp(data={"items": [{"content_id": i} for i in json["ids"] if i in self.items],
                              "missing_ids": [i for i in json["ids"] if i not in self.items]})
        if parts[:2] == ["catalog", "items"]:
            it = self.items.get(parts[2])
            if not it:
                return problem(404, "not found")
            cid = parts[2]
            poster = {} if cid in self.no_poster else {"poster_url": f"https://storage.example.com/art/{cid}-poster.jpg?"
                                                                     f"size={q.get('image_size')}&signature=abc"}
            return Resp(data={"content_id": cid, "title": it["title"], "genres": it["genres"],
                              "backdrop_url": f"https://storage.example.com/art/{cid}.jpg?signature=abc", **poster,
                              **{f"{k}_id": v for k, v in silo.content_ids(cid).items()}, **it["ids"]})
        if parts[0] != "admin" or parts[1] != "collections":
            return problem(404, f"no route {method} {path}")
        if self.not_admin:
            return problem(403, "Administrator access required")
        rest = parts[2:]
        if rest == ["capabilities"]:
            return Resp(data={"types": ["manual"]})
        if rest == [] and method == "GET":
            return Resp(data={"items": [self.view(c) for c in self.collections.values()], "groups": []})
        if rest == [] and method == "POST":
            assert json["collection_type"] == "manual" and "items" not in json
            assert all(lib in self.order for lib in json["library_ids"])
            if any(c["slug"] == json.get("slug") for c in self.collections.values()):
                return problem(409, "slug already used")
            cid = self.add_collection(json["title"], json["library_ids"][0])
            c = self.collections[cid]
            c.update(slug=json.get("slug"), library_ids=json["library_ids"], description=json.get("description", ""))
            for lib in json["library_ids"][1:]:
                self.order[lib].append(cid)
            return Resp(201, self.view(c))
        if rest == ["order"] and method == "GET":
            return Resp(data={"library_id": q["library_id"], "group_id": None, "ordered_ids": list(self.order[q["library_id"]]),
                              "has_more": False}, headers={"ETag": f'"order-{self.revision}"'})
        if rest == ["order"] and method == "PUT":
            if headers.get("If-Match") not in ("*", f'"order-{self.revision}"'):
                return problem(412, "stale")
            if sorted(json["ordered_ids"]) != sorted(self.order[json["library_id"]]):
                return problem(422, "ordered_ids must list every collection in the library")
            self.order[json["library_id"]] = list(json["ordered_ids"])
            self.revision += 1
            return Resp(data={"ordered_ids": json["ordered_ids"]})
        c = self.collections.get(rest[0])
        if not c:
            return problem(404, "collection not found")
        if len(rest) == 1:
            if method == "GET":
                return Resp(data=self.view(c, poster_url=False))
            if not headers.get("If-Match"):
                return problem(428, "If-Match required")
            if method == "PATCH":
                c.update({k: v for k, v in json.items() if k in ("title", "description", "sort_config")})
                if "library_ids" in json:
                    for lib, ids in self.order.items():
                        if lib in json["library_ids"] and c["id"] not in ids:
                            ids.append(c["id"])
                        elif lib not in json["library_ids"] and c["id"] in ids:
                            ids.remove(c["id"])
                    c["library_ids"] = list(json["library_ids"])
                return Resp(data=self.view(c))
            if method == "DELETE":
                del self.collections[rest[0]]
                for ids in self.order.values():
                    if rest[0] in ids:
                        ids.remove(rest[0])
                return Resp(204)
        if rest[1:] == ["poster"] and method == "PUT":
            c["poster"] = files["image"][1]
            return Resp(data=self.view(c))
        if rest[1:] == ["items"]:
            rows = [{"collection_id": c["id"], "media_item_id": i, "position": p} for i, p in c["items"].items()]
            return Resp(data=self.page(rows, q))
        if len(rest) == 3 and rest[1] == "items":
            item = rest[2]
            if c["collection_type"] != "manual":
                return problem(409, "not a manual collection")
            if method == "PUT":
                if item not in self.items or self.items[item]["lib"] not in c["library_ids"]:
                    return problem(404, "item not in the collection's libraries")
                assert isinstance(json["position"], int)
                c["items"].setdefault(item, json["position"])
                return Resp(204)
            if method == "DELETE":
                if item not in c["items"]:
                    return problem(404, "not a member")
                del c["items"][item]
                return Resp(204)
        return problem(404, f"no route {method} {path}")

    def view(self, c, poster_url=True):
        thumb = "th-" + str(hash(c["poster"]))[-6:] if c["poster"] else ""
        return {"id": c["id"], "title": c["title"], "slug": c["slug"], "library_ids": c["library_ids"],
                "collection_type": c["collection_type"], "description": c["description"], "sort_config": c["sort_config"],
                "poster_thumbhash": thumb, "poster_url": "https://storage.example.com/p.jpg" if thumb and poster_url else "",
                "item_count": len(c["items"])}

    def get(self, url, **kw):
        return self.request("GET", url, **kw)


@pytest.fixture
def silo_run(make_cfg, monkeypatch):
    """A config for Silo, the fake Silo behind the real client, and lists from memory."""
    monkeypatch.setattr(silo.time, "sleep", lambda s: None)
    rows = [dict(r) for r in LIST]
    monkeypatch.setattr("cinesets.engine.fetch_list", lambda slug, data: rows)
    fake = FakeSilo()
    downloads = []

    def storage_get(url, **kw):
        downloads.append((url, kw.get("headers")))
        return Resp(content=jpeg())
    monkeypatch.setattr(silo.requests, "get", storage_get)

    def make(yml=YML, extra=""):
        cfg = make_cfg("silo", yml, extra)
        cfg["server"]["api_key"] = KEY
        srv = silo.SiloServer(cfg)
        fake.headers = dict(srv.session.headers)
        srv.session = fake
        return cfg, srv, Engine(cfg, srv)
    make.fake, make.rows, make.downloads = fake, rows, downloads
    return make


def by_slug(fake, slug):
    return next(c for c in fake.collections.values() if c["slug"] == slug)


def test_apply_makes_manual_collections_in_the_libraries_of_their_type(silo_run):
    cfg, srv, eng = silo_run()
    eng.run("apply", catalog.load(cfg), 2)
    fake = silo_run.fake
    bttf, drama = by_slug(fake, "cinesets-m-bttf"), by_slug(fake, "cinesets-s-drama")
    assert bttf["title"] == "Movies - Back to the Future" and bttf["library_ids"] == ["1"]
    assert set(bttf["items"]) == {"movie-tmdb-105", "movie-tmdb-165", "movie-tmdb-196"}
    assert bttf["sort_config"] == {"field": "release_date", "order": "asc"} and "Updated automatically" in bttf["description"]
    # matched by TVDB, by IMDb and by TMDB (both looked up from Silo), with the talk show left out
    assert drama["library_ids"] == ["2"] and drama["sort_config"] == {"field": "title", "order": "asc"}
    assert set(drama["items"]) == {"series-tvdb-305288", "series-tvdb-121361", "series-tmdb-95396"}
    assert sorted(drama["items"].values()) == [0, 1, 2]
    assert bttf["poster"] and drama["poster"] and Image.open(io.BytesIO(drama["poster"])).size[0] > 64
    # the genres came with the titles, so leaving the talk show out took no requests beyond the one id lookup per show
    assert len([c for c in fake.calls if c[0] == "GET" and c[1].startswith("/catalog/items/") and "?" not in c[1]]) == len(SHOWS)
    st = load_json(eng.state_file, {})
    assert st["m-bttf"]["id"] == bttf["id"] and st["s-drama"]["poster"]


def test_a_second_run_changes_nothing(silo_run):
    cfg, srv, eng = silo_run()
    eng.run("apply", catalog.load(cfg), 2)
    silo_run.fake.calls.clear()
    eng.run("apply", catalog.load(cfg), 2)
    assert silo_run.fake.writes() == []


def test_list_changes_add_and_remove_titles(silo_run):
    cfg, srv, eng = silo_run()
    eng.run("apply", catalog.load(cfg), 2)
    silo_run.rows.pop(1)                                   # Game of Thrones left the list
    silo_run.rows.append({"mediatype": "show", "rank": 9, "imdb_id": "tt0944947"})  # and came back lower down
    silo_run.rows.pop(0)                                   # Stranger Things left it
    eng.run("apply", catalog.load(cfg), 2)
    drama = by_slug(silo_run.fake, "cinesets-s-drama")
    assert set(drama["items"]) == {"series-tmdb-95396", "series-tvdb-121361"}


def test_show_ids_are_looked_up_once(silo_run):
    cfg, srv, eng = silo_run()
    eng.build_index()
    lookups = [c for c in silo_run.fake.calls if c[1].startswith("/catalog/items/")]
    assert len(lookups) == len(SHOWS)
    silo_run.fake.calls.clear()
    index = eng.build_index()
    assert not [c for c in silo_run.fake.calls if c[1].startswith("/catalog/items/")]
    assert index["show"]["imdb"]["tt0944947"] == "series-tvdb-121361"
    assert index["show"]["tmdb"]["1399"] == "series-tvdb-121361"         # 1399-game-of-thrones, kept as the number
    assert index["movie"]["imdb"]["tt0133093"] == "movie-imdb-tt0133093"  # a film Silo knows by its IMDb id
    assert "Concerts" not in json.dumps(silo_run.fake.calls)


def test_newer_silo_gives_the_ids_on_its_cards(silo_run):
    """Silo builds from 6 November 2026 put provider ids on catalog cards: no show is looked up, and a film Silo knows
    by its IMDb id also matches by its TMDB one."""
    fake = silo_run.fake
    fake.card_ids = True
    fake.items["movie-imdb-tt0133093"]["ids"] = {"tmdb_id": "603", "imdb_id": "tt0133093"}
    cfg, srv, eng = silo_run()
    index = eng.build_index()
    assert not [c for c in fake.calls if c[1].startswith("/catalog/items/")]
    assert index["show"]["imdb"]["tt0944947"] == "series-tvdb-121361"
    assert index["show"]["tmdb"]["1399"] == "series-tvdb-121361"         # 1399-game-of-thrones, kept as the number
    assert index["show"]["tvdb"]["305288"] == "series-tvdb-305288"
    assert index["movie"]["tmdb"]["603"] == "movie-imdb-tt0133093"        # never known before cards had ids


def test_silo_says_why_it_refused(silo_run):
    """A refused field's reason is only in errors[].detail, and a collection a section uses can't be deleted."""
    cfg, srv, eng = silo_run()
    clash = Resp(422, {"title": "Unprocessable Entity", "detail": "The request did not pass validation; see errors.",
                       "errors": [{"detail": "A collection named movies - marvel already exists in this library",
                                   "location": "body.title"}]})
    assert "already exists in this library" in srv.problem(clash)
    in_use = Resp(409, {"title": "Conflict", "detail": "The collection is used by a section"})
    assert "take the collection out of that Home or library section" in srv.problem(in_use)
    assert srv.problem(Resp(409, {"title": "Conflict", "detail": "Not a manual collection"})) == "Not a manual collection"


@pytest.mark.parametrize("batches", [True, False])
def test_titles_silo_no_longer_has_are_left_out_before_anything_is_made(silo_run, batches):
    silo_run.fake.batches = batches
    cfg, srv, eng = silo_run()
    eng.get_index()
    del silo_run.fake.items["series-tmdb-95396"]           # gone since the index was built
    eng.run("apply", catalog.load(cfg), 2)
    drama = by_slug(silo_run.fake, "cinesets-s-drama")
    assert set(drama["items"]) == {"series-tvdb-305288", "series-tvdb-121361"}
    assert not [c for c in silo_run.fake.writes() if "series-tmdb-95396" in c[1]]


def test_busy_answers_are_retried(silo_run):
    cfg, srv, eng = silo_run()
    silo_run.fake.rate_limit = 3
    eng.run("apply", catalog.load(cfg), 2)
    assert len(silo_run.fake.collections) == 2


def test_collections_follow_the_page_order_and_others_keep_their_place(silo_run):
    fake = silo_run.fake
    theirs = fake.add_collection("Netflix Movies", "1")
    yml = YML + """  - key: m-action
    group: genres
    type: movie
    title: Action
    min: 1
    titles:
      - ["The Matrix", 1999]
"""
    cfg, srv, eng = silo_run(yml)
    colls = catalog.load(cfg)
    eng.run("apply", [c for c in colls if c["key"] == "m-bttf"], 1)   # made first, so Silo puts it first
    eng.run("apply", colls, 1)
    bttf, action = by_slug(fake, "cinesets-m-bttf")["id"], by_slug(fake, "cinesets-m-action")["id"]
    # genres come before franchises on the page; the collection CineSets didn't make stays at the top
    assert fake.order["1"] == [theirs, action, bttf]
    fake.calls.clear()
    eng.run("apply", colls, 1)
    assert fake.writes() == []


def test_remove_deletes_only_its_own(silo_run):
    fake = silo_run.fake
    theirs = fake.add_collection("Movies - Something", "1")
    cfg, srv, eng = silo_run()
    colls = catalog.load(cfg)
    eng.run("apply", colls, 2)
    assert eng.remove(eng.owned_keys(), colls) == 2
    assert list(fake.collections) == [theirs]       # the fake also refuses a delete without If-Match


def test_a_collection_with_their_name_is_not_touched(silo_run, capsys):
    fake = silo_run.fake
    theirs = fake.add_collection("Movies - Back to the Future", "1")
    cfg, srv, eng = silo_run()
    eng.run("apply", catalog.load(cfg), 2)
    assert "already exists and was not created by CineSets" in capsys.readouterr().out
    assert fake.collections[theirs]["items"] == {} and not fake.collections[theirs]["poster"]


def test_artwork_comes_from_the_signed_link_without_the_api_key(silo_run):
    cfg, srv, eng = silo_run()
    raw = srv.backdrop_image("movie-tmdb-105")
    assert Image.open(io.BytesIO(raw)).size == (64, 36)
    (url, headers), = silo_run.downloads
    assert url.startswith("https://storage.example.com/") and not (headers or {}).get("Authorization")


def test_artwork_links_that_could_reach_another_host_never_get_the_key(silo_run):
    """urlparse reads https://evil\\@silo/ as Silo, but requests connects to evil: such links aren't fetched at all."""
    cfg, srv, eng = silo_run()
    here = urlparse(srv.root).netloc
    for link in (f"http://evil.example\\@{here}/art.jpg", f"http://user@{here}/art.jpg", "ftp://evil.example/art.jpg",
                 f"http://{here}/art .jpg"):
        with pytest.raises(ServerError, match="won't follow"):
            srv.artwork(link, "poster")
    assert not silo_run.downloads and not [c for c in silo_run.fake.calls if "art" in c[1]]


def test_storage_elsewhere_is_checked_against_the_usual_certificates(silo_run, monkeypatch):
    cfg, srv, eng = silo_run()
    srv.verify = False                                   # server.verify: false is for Silo itself
    seen = []
    monkeypatch.setattr(silo.requests, "get", lambda url, **kw: seen.append(kw.get("verify")) or Resp(content=jpeg()))
    srv.artwork("https://storage.example.com/art/1.jpg?signature=abc", "poster")
    srv.from_storage(srv.root + "/art/1.jpg")
    assert seen == [True, False]


def test_a_key_that_is_not_an_administrators_says_so(silo_run):
    cfg, srv, eng = silo_run()
    silo_run.fake.not_admin = True
    with pytest.raises(ServerError, match="belongs to an administrator"):
        srv.admin_user()


def test_a_wrong_key_says_so(silo_run):
    cfg, srv, eng = silo_run()
    srv.session.headers = {"Authorization": "Bearer wrong"}
    with pytest.raises(ServerError, match="did not accept the API key"):
        srv.library_folders()


# ---------------------------------------------------------------- setup on a Silo-only server
def test_silo_finds_its_own_address_from_its_jellyfin_port(monkeypatch, capsys):
    pages = {"http://192.0.2.10:8096/Branding/Configuration": {"LoginDisclaimer": "Silo provides Jellyfin-compatible app support."},
             "http://192.0.2.10:8096/System/Info/Public": {"ProductName": "Jellyfin Server"},
             "http://192.0.2.10:8080/api/v2/system/info": {"api_major": 2, "contract_digest": "d"}}

    def get(url, **kw):
        assert "Authorization" not in (kw.get("headers") or {})   # no key goes out while finding the server
        return Resp(200, pages[url]) if url in pages else Resp(404, {})
    monkeypatch.setattr(silo.requests, "get", get)
    assert silo.SiloServer.detect("http://192.0.2.10:8096") == ("silo", "http://192.0.2.10:8080", silo.COMPAT_NOTE)
    assert cli.find_server("http://192.0.2.10:8096") == ("http://192.0.2.10:8080", "silo")
    assert "Jellyfin-compatible port" in capsys.readouterr().out
    del pages["http://192.0.2.10:8080/api/v2/system/info"]          # Silo isn't on 8080: setup has to ask
    assert silo.SiloServer.detect("http://192.0.2.10:8096") == ("silo", None, silo.COMPAT_NOTE)


def test_setup_asks_for_silos_address_when_it_is_not_on_8080(monkeypatch):
    answers = {"https://media.example.com:8096": ("silo", None, silo.COMPAT_NOTE),
               "https://silo.example.com": ("silo", "https://silo.example.com", None)}
    monkeypatch.setattr(cli, "detect_server", lambda url: answers.get(url))
    monkeypatch.setattr(builtins, "input", lambda prompt="": "silo.example.com/")
    with pytest.raises(SystemExit, match="did not answer"):
        cli.find_server("https://media.example.com:8096")   # http://silo.example.com is not where Silo is
    monkeypatch.setattr(builtins, "input", lambda prompt="": "https://silo.example.com/")
    assert cli.find_server("https://media.example.com:8096") == ("https://silo.example.com", "silo")


def test_setup_takes_a_pasted_silo_page_address(monkeypatch):
    monkeypatch.setattr(cli, "detect_server", lambda url: ("silo", url, None) if url == "http://192.0.2.10:8080" else None)
    assert cli.find_server("http://192.0.2.10:8080/collections/server") == ("http://192.0.2.10:8080", "silo")


def test_setup_writes_a_silo_config_with_the_biggest_library_of_each_type_first(tmp_path, monkeypatch, silo_run):
    fake = silo_run.fake
    fake.libraries.insert(0, fake.libraries.pop(3))      # Movies Anime was added to Silo first; Movies has more films
    monkeypatch.setattr(cli, "detect_server", lambda url: ("silo", url, None))
    answers = iter(["192.0.2.10:8080"])
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers))
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": KEY)
    real_init = silo.SiloServer.__init__

    def init(self, cfg):
        real_init(self, cfg)
        fake.headers = dict(self.session.headers)
        self.session = fake
    monkeypatch.setattr(silo.SiloServer, "__init__", init)
    out = tmp_path / "config.yml"
    cli.setup(str(out))
    cfg = config.load(str(out))
    assert cfg["server"] == {"type": "silo", "url": "http://192.0.2.10:8080", "api_key": KEY, "verify": True}
    assert cfg["libraries"] == [{"name": "Movies", "type": "movie"}, {"name": "Movies Anime", "type": "movie"},
                                {"name": "TV Shows", "type": "show"}]                # the mixed library is left out


# ---------------------------------------------------------------- one library per collection
THREE_LIBRARIES = "libraries: [{name: Movies, type: movie}, {name: Movies Anime, type: movie}, {name: TV Shows, type: show}]\n"
MIXED = YML + """  - key: m-picks
    group: charts
    type: movie
    title: Picks
    min: 2
    limit: 3
    lists: [someone/picks]
  - key: m-ghibli
    group: universes
    type: movie
    title: Studio Ghibli
    min: 2
    titles:
      - ["Spirited Away", 2001]
      - ["Princess Mononoke", 1997]
      - ["Howl's Moving Castle", 2004]
"""
PICKS = [{"mediatype": "movie", "rank": 1, "id": 105}, {"mediatype": "movie", "rank": 2, "id": 129},
         {"mediatype": "movie", "rank": 3, "imdb_id": "tt0133093"}, {"mediatype": "movie", "rank": 4, "id": 165}]


def lists_by_slug(monkeypatch, rows):
    monkeypatch.setattr("cinesets.engine.fetch_list", lambda slug, data: PICKS if slug == "someone/picks" else rows)


def test_each_collection_lives_in_the_library_most_of_its_titles_are_in(silo_run, monkeypatch):
    lists_by_slug(monkeypatch, silo_run.rows)
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    eng.run("apply", catalog.load(cfg), 2)
    fake = silo_run.fake
    picks, ghibli = by_slug(fake, "cinesets-m-picks"), by_slug(fake, "cinesets-m-ghibli")
    # mostly Movies, so it lives there; Spirited Away (Movies Anime) is left out and the next title fills its place
    assert picks["library_ids"] == ["1"] and set(picks["items"]) == {"movie-tmdb-105", "movie-imdb-tt0133093", "movie-tmdb-165"}
    assert ghibli["library_ids"] == ["4"] and len(ghibli["items"]) == 3
    assert ghibli["id"] in fake.order["4"] and ghibli["id"] not in fake.order["1"]
    assert all(c["library_ids"] in (["1"], ["2"], ["4"]) for c in fake.collections.values())


def test_a_collection_in_several_libraries_moves_to_its_own(silo_run, monkeypatch):
    lists_by_slug(monkeypatch, silo_run.rows)
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    eng.run("apply", catalog.load(cfg), 2)
    fake = silo_run.fake
    picks = by_slug(fake, "cinesets-m-picks")
    picks["library_ids"] = ["1", "4"]               # as an earlier version left it: in every movie library
    fake.order["4"].append(picks["id"])
    picks["items"]["movie-tmdb-129"] = 9           # with a title from Movies Anime
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    eng.run("apply", catalog.load(cfg), 2)
    assert picks["library_ids"] == ["1"] and "movie-tmdb-129" not in picks["items"]
    assert picks["id"] not in fake.order["4"]
    fake.calls.clear()
    eng.run("apply", catalog.load(cfg), 2)
    assert fake.writes() == []


def test_which_library_a_title_is_in_comes_with_the_index(silo_run, monkeypatch):
    lists_by_slug(monkeypatch, silo_run.rows)
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    assert eng.get_index()["items"]["movie-tmdb-129"]["l"] == ["4"]
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)      # another process, which reads the index from disk
    silo_run.fake.calls.clear()
    eng.run("apply", catalog.load(cfg), 2)
    assert by_slug(silo_run.fake, "cinesets-m-ghibli")["library_ids"] == ["4"]
    assert not [c for c in silo_run.fake.calls if c[1].startswith("/catalog?")]


def test_a_refresh_that_fails_part_way_moves_and_removes_nothing(silo_run, monkeypatch):
    """Which library each title is in used to be saved as each library was read, ahead of an index that never came."""
    lists_by_slug(monkeypatch, silo_run.rows)
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    colls = catalog.load(cfg)
    assert eng.run("apply", colls, 2).ok
    held = {c["slug"]: (c["library_ids"], dict(c["items"])) for c in silo_run.fake.collections.values()}
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    real = srv.get

    def part(path, **kw):
        page = real(path, **kw)
        if path.startswith("/catalog?library_id=4"):       # Movies is read again, then Movies Anime goes round in circles
            page = {"items": page["items"][:1], "page": {"has_more": True, "next_cursor": "0"}}
        return page
    srv.get = part
    monkeypatch.setattr("cinesets.engine.INDEX_MAX_AGE", -1)
    silo_run.fake.calls.clear()
    assert eng.run("apply", colls, 2).ok and silo_run.fake.writes() == []
    assert {c["slug"]: (c["library_ids"], dict(c["items"])) for c in silo_run.fake.collections.values()} == held


def test_a_collection_moves_out_of_the_first_library_only_when_it_is_clearly_themed(silo_run, monkeypatch):
    two_thirds = [{"mediatype": "movie", "rank": 1, "id": 129}, {"mediatype": "movie", "rank": 2, "id": 128},
                  {"mediatype": "movie", "rank": 3, "id": 105}]
    half = [{"mediatype": "movie", "rank": 1, "id": 129}, {"mediatype": "movie", "rank": 2, "id": 105}]
    yml = YML + "".join(f"""  - key: m-{key}
    group: charts
    type: movie
    title: {key}
    min: 1
    lists: [someone/{key}]
""" for key in ("themed", "mixed"))
    monkeypatch.setattr("cinesets.engine.fetch_list", lambda slug, data: {"someone/themed": two_thirds, "someone/mixed": half}.get(slug, silo_run.rows))
    cfg, srv, eng = silo_run(yml, THREE_LIBRARIES)
    eng.run("apply", catalog.load(cfg), 1)
    themed, mixed = by_slug(silo_run.fake, "cinesets-m-themed"), by_slug(silo_run.fake, "cinesets-m-mixed")
    assert themed["library_ids"] == ["4"] and set(themed["items"]) == {"movie-tmdb-129", "movie-tmdb-128"}
    assert mixed["library_ids"] == ["1"] and set(mixed["items"]) == {"movie-tmdb-105"}   # half and half: the first library


@pytest.mark.parametrize("cursor, why", [("same", "same page twice"), (None, "no way to read on")])
def test_a_list_silo_does_not_send_to_its_end_is_not_used(silo_run, cursor, why):
    cfg, srv, eng = silo_run()
    pages = []

    def get(path, **kw):
        pages.append(path)
        return {"items": [{"id": len(pages)}], "page": {"has_more": True, "next_cursor": cursor}}
    srv.get = get
    with pytest.raises(IncompleteRead, match=why):
        srv.pages("/admin/collections")
    assert len(pages) == (2 if cursor else 1)              # it stopped instead of going round forever


def test_missing_replacement_in_silo_keeps_old_member(silo_run):
    cfg, srv, eng = silo_run()
    colls = catalog.load(cfg)
    eng.run("apply", colls, 2)
    drama = by_slug(silo_run.fake, "cinesets-s-drama")
    # One show disappears from Silo after indexing, and another leaves the upstream list.
    del silo_run.fake.items["series-tmdb-95396"], drama["items"]["series-tmdb-95396"]
    silo_run.rows.pop(0)
    silo_run.fake.calls.clear()
    assert eng.run("apply", colls, 2).below == 1 and silo_run.fake.writes() == []
    assert set(drama["items"]) == {"series-tvdb-305288", "series-tvdb-121361"}
    assert load_json(eng.state_file, {})["s-drama"]["count"] == 2


def going(srv, *items):
    """These titles are deleted from Silo just after CineSets has checked they are there."""
    alive, fake = srv.alive, srv.session

    def then_gone(ids):
        found = alive(ids)
        for i in items:
            fake.items.pop(i, None)
        return found
    srv.alive = then_gone


def test_a_title_that_goes_while_it_is_added_keeps_the_old_members(silo_run, capsys):
    cfg, srv, eng = silo_run()
    colls = catalog.load(cfg)
    eng.run("apply", colls, 2)
    drama = by_slug(silo_run.fake, "cinesets-s-drama")
    del drama["items"]["series-tmdb-95396"]
    silo_run.rows.pop(0)
    going(srv, "series-tmdb-95396")
    assert eng.run("apply", colls, 2).blocked == 1 and "1 titles were not in Silo any more" in capsys.readouterr().out
    assert set(drama["items"]) == {"series-tvdb-305288", "series-tvdb-121361"}


# ---------------------------------------------------------------- writes that stop part way
def failing(fake, when, answer):
    """Silo gives `answer` (an exception is raised, after the request went through) for requests `when` picks.
    Returns a function that ends it."""
    real = fake.request

    def request(method, url, **kw):
        if not when(method, urlparse(url).path[len("/api/v2"):], kw.get("json")):
            return real(method, url, **kw)
        if isinstance(answer, Exception):
            real(method, url, **kw)
            raise answer
        return answer
    fake.request = request
    return lambda: setattr(fake, "request", real)


def creates(fake):
    return [c for c in fake.calls if c[:2] == ("POST", "/admin/collections")]


def test_a_collection_is_on_record_before_its_titles_go_in(silo_run):
    cfg, srv, eng = silo_run()
    fake, colls = silo_run.fake, catalog.load(cfg)[:1]
    mend = failing(fake, lambda m, p, j: m == "PUT" and "/items/" in p, problem(429, "slow down"))
    assert eng.run("apply", colls, 2).stopped
    (made,) = fake.collections.values()
    assert load_json(eng.state_file, {})["m-bttf"]["id"] == made["id"] and not made["items"]
    mend()
    assert eng.run("apply", colls, 2).ok
    assert len(creates(fake)) == 1 and list(fake.collections) == [made["id"]]
    assert len(made["items"]) == 3 and made["title"] == "Movies - Back to the Future" and made["poster"]


def test_a_create_whose_answer_was_lost_is_finished_not_repeated(silo_run):
    cfg, srv, eng = silo_run()
    fake, colls = silo_run.fake, catalog.load(cfg)[:1]
    mend = failing(fake, lambda m, p, j: m == "POST" and p == "/admin/collections", requests.Timeout("simulated"))
    assert eng.run("apply", colls, 2).stopped
    mend()
    assert eng.run("apply", colls, 2).ok
    assert len(fake.collections) == 1 and len(by_slug(fake, "cinesets-m-bttf")["items"]) == 3


def test_a_create_silo_turns_down_leaves_nothing_pending(silo_run):
    cfg, srv, eng = silo_run()
    fake, colls = silo_run.fake, catalog.load(cfg)[:1]
    mend = failing(fake, lambda m, p, j: m == "POST" and p == "/admin/collections", problem(422, "no"))
    assert not eng.run("apply", colls, 2).ok and "pending" not in load_json(eng.state_file, {})["m-bttf"]
    mend()
    assert eng.run("apply", colls, 2).created == 1


def test_a_name_that_differs_only_by_its_capitals_is_found_before_anything_is_made(silo_run, capsys):
    """Silo would only turn it down when the new collection gets its own name, with the collection already there."""
    cfg, srv, eng = silo_run()
    fake = silo_run.fake
    theirs = fake.add_collection("movies - back to the FUTURE", "1")
    assert not eng.run("apply", catalog.load(cfg)[:1], 2).ok
    assert "already exists in that library" in capsys.readouterr().out and list(fake.collections) == [theirs]
    assert "pending" not in load_json(eng.state_file, {})["m-bttf"]
    fake.collections[theirs]["library_ids"] = ["4"]        # another library is no trouble
    assert eng.run("apply", catalog.load(cfg)[:1], 2).created == 1


@pytest.mark.parametrize("batches", [True, False])
def test_a_collection_whose_titles_have_all_gone_is_not_made(silo_run, batches):
    silo_run.fake.batches = batches
    cfg, srv, eng = silo_run()
    eng.get_index()
    for item, _, _ in MOVIES[1:3]:
        del silo_run.fake.items[item]
    assert eng.run("apply", catalog.load(cfg)[:1], 2).below == 1          # one of the two it needs
    assert not silo_run.fake.collections and not creates(silo_run.fake)


def test_an_older_silo_is_asked_about_each_title_once_a_run(silo_run):
    silo_run.fake.batches = False
    cfg, srv, eng = silo_run()
    fake, asked = silo_run.fake, ["movie-tmdb-105", "movie-tmdb-165", "gone"]
    srv.list_collections()
    fake.calls.clear()
    assert srv.alive(asked) == srv.alive(asked) == {"movie-tmdb-105", "movie-tmdb-165"}
    assert len([c for c in fake.calls if c[0] == "POST"]) == 1 and len([c for c in fake.calls if "105" in c[1]]) == 1
    del fake.items["movie-tmdb-105"]
    srv.list_collections()                                  # the next run looks again
    assert srv.alive(asked) == {"movie-tmdb-165"}


TO_ANIME = [{"mediatype": "movie", "id": i} for i in (129, 128, 4935)]


@pytest.fixture
def moving(silo_run, monkeypatch):
    """m-picks lives in Movies with three titles, and its list now has three from Movies Anime."""
    lists_by_slug(monkeypatch, silo_run.rows)
    cfg, srv, eng = silo_run(MIXED, THREE_LIBRARIES)
    picks = [c for c in catalog.load(cfg) if c["key"] == "m-picks"]
    assert eng.run("apply", picks, 2).ok
    box = by_slug(silo_run.fake, "cinesets-m-picks")
    monkeypatch.setattr("cinesets.engine.fetch_list", lambda slug, data: TO_ANIME)
    return silo_run.fake, srv, box, dict(box["items"]), lambda: eng.run("apply", picks, 2)


@pytest.mark.parametrize("mode", ["reviewed", "scheduled", "direct"])
def test_move_keeps_old_library_if_one_replacement_is_missing(moving, monkeypatch, mode):
    fake, srv, box, old, run = moving
    engine = Engine(srv.cfg, srv)
    coll = next(c for c in catalog.load(srv.cfg) if c["key"] == "m-picks")
    monkeypatch.setattr(activity, "sources", lambda *a: [{"name": "Test list", "stale": False}])
    if mode == "reviewed":
        result, engine.approval = review.batch(engine, [coll], 2)
        assert result.updated == 1 and result.rows["m-picks"]["move"]
    engine.scheduled = mode == "scheduled"
    add = srv.add_items
    monkeypatch.setattr(srv, "add_items", lambda cid, ids: add(cid, ids[:-1]))
    assert engine.run("apply", [coll], 2).blocked == 1
    assert box["library_ids"] == ["1"] and set(old) <= set(box["items"])
    snap = activity.snapshots(engine.data)[0]
    assert len(review.restore(engine, coll, snap["token"], False)["remove"]) == 2


@pytest.mark.parametrize("stage", ["attach", "add", "detach", "remove"])
@pytest.mark.parametrize("reapplied", [True, False])
def test_restore_can_resume_an_interrupted_library_move(moving, monkeypatch, stage, reapplied):
    fake, srv, box, old, run = moving
    assert run().ok
    engine = Engine(srv.cfg, srv)
    coll = next(c for c in catalog.load(srv.cfg) if c["key"] == "m-picks")
    token = activity.snapshots(engine.data)[0]["token"]
    method = {"add": "add_items", "remove": "remove_items"}.get(stage, "restore_placement")
    real = getattr(srv, method)

    def interrupt(cid, values):
        result = real(cid, values)
        if stage != "detach" or values == ["1"]:
            raise ServerError("lost reply", 503)
        return result

    with monkeypatch.context() as m:
        m.setattr(srv, method, interrupt)
        with pytest.raises(ServerError):
            review.restore(engine, coll, token, True)
    before = list(box["library_ids"])
    box["library_ids"].append("other")
    fake.calls.clear()
    with pytest.raises(ValueError, match="later edits"):
        review.restore(engine, coll, token, True)
    assert not fake.writes()
    box["library_ids"] = before
    if reapplied:
        assert run().ok
    restarted = Engine(srv.cfg, srv)
    preview = review.restore(restarted, coll, token, False)
    review.restore(restarted, coll, token, True, preview["revision"])
    assert box["library_ids"] == ["1"] and set(box["items"]) == set(old)


def test_order_is_frozen_before_the_first_write(silo_run, monkeypatch):
    cfg, srv, engine = silo_run()
    colls = catalog.load(cfg)
    upload = srv.upload_poster

    def change_file(*args):
        with open(cfg.path("collections_file"), "w") as f:
            f.write("collections: [broken")
        return upload(*args)

    monkeypatch.setattr(srv, "upload_poster", change_file)
    result = engine.run("apply", colls, 2)
    assert result.ok and result.created and activity.history(engine.data)[0]["ok"]


def test_a_move_keeps_the_old_library_until_the_new_titles_are_in(moving):
    fake, srv, box, old, run = moving
    seen, real = [], srv.add_items
    srv.add_items = lambda cid, ids: seen.append(list(box["library_ids"])) or real(cid, ids)
    assert run().ok and seen == [["1", "4"]]
    assert box["library_ids"] == ["4"] and set(box["items"]) == {"movie-tmdb-129", "movie-tmdb-128", "movie-tmdb-4935"}
    fake.calls.clear()
    assert run().ok and fake.writes() == []


def test_a_move_without_enough_titles_there_changes_nothing(moving):
    fake, srv, box, old, run = moving
    del fake.items["movie-tmdb-129"], fake.items["movie-tmdb-128"]
    fake.calls.clear()
    assert run().below == 1 and fake.writes() == [] and box["library_ids"] == ["1"] and box["items"] == old


def test_a_move_whose_titles_go_part_way_is_put_back(moving):
    fake, srv, box, old, run = moving
    going(srv, "movie-tmdb-129", "movie-tmdb-128")
    assert run().blocked == 1
    assert box["library_ids"] == ["1"] and box["id"] in fake.order["1"] and box["id"] not in fake.order["4"]
    assert set(old) <= set(box["items"])                    # none of its titles were taken out


@pytest.mark.parametrize("stage", ["widen", "titles", "narrow"])
def test_an_interrupted_move_is_finished_by_the_next_run(moving, stage):
    """Whatever stops it, the collection is still in its old library too, and nothing more is written."""
    fake, srv, box, old, run = moving
    when = {"widen": lambda m, p, j: m == "PATCH" and (j or {}).get("library_ids") == ["1", "4"],
            "titles": lambda m, p, j: m == "PUT" and "/items/" in p,
            "narrow": lambda m, p, j: m == "PATCH" and (j or {}).get("library_ids") == ["4"]}[stage]
    # the first change goes through and only its answer is lost; the others are turned away
    mend = failing(fake, when, requests.Timeout("simulated") if stage == "widen" else problem(429, "slow down"))
    assert run().stopped
    assert "1" in box["library_ids"] and set(old) <= set(box["items"])
    mend()
    assert run().ok
    assert box["library_ids"] == ["4"] and set(box["items"]) == {"movie-tmdb-129", "movie-tmdb-128", "movie-tmdb-4935"}


def test_silos_own_id_ties_the_data_folder_to_it(silo_run):
    silo_run.fake.server_id = "3f2a9d5e"
    cfg, srv, eng = silo_run()
    assert eng.run("apply", catalog.load(cfg), 2).created == 2
    assert load_json(eng.server_file, None) == {"type": "silo", "url": "http://127.0.0.1:8096", "id": "3f2a9d5e"}
    silo_run.fake.server_id = "another"
    silo_run.fake.calls.clear()
    assert eng.run("apply", catalog.load(cfg), 2).stopped and silo_run.fake.writes() == []


# ---------------------------------------------------------------- the page order, and collections left out of it
ORDERED = "collections:\n" + "".join(f"""  - key: m-{key}
    group: universes
    type: movie
    title: {key.title()}
    min: 2
    titles: [["Back to the Future", 1985], ["Back to the Future Part II", 1989]]
""" for key in ("one", "two", "three"))


def test_unpicked_and_personal_collections_keep_their_places(silo_run):
    fake = silo_run.fake
    cfg, srv, eng = silo_run(ORDERED)
    colls = catalog.load(cfg)
    assert eng.run("apply", colls, 2).created == 3
    one, two, three = (by_slug(fake, f"cinesets-m-{k}")["id"] for k in ("one", "two", "three"))
    theirs = fake.add_collection("Somebody's list", "1")
    ranked = [by_slug(fake, f"cinesets-{c['key']}")["id"] for c in sorted(colls, key=lambda c: c["sort"])]
    first, last = [i for i in ranked if i != two]
    fake.order["1"] = [two, last, theirs, first]
    cfg["collections"]["exclude"] = ["m-two"]
    picked = catalog.picked(cfg, colls)
    assert eng.run("apply", [c for c in picked if c["key"] == "m-one"], 2).ok    # a job for one still orders its peers
    assert fake.order["1"] == [two, first, theirs, last]


# ---------------------------------------------------------------- artwork, and whose trouble it is
def test_storage_trouble_costs_a_picture_not_the_run(silo_run, monkeypatch, capsys):
    cfg, srv, eng = silo_run()
    for answer in (Resp(503), Resp(429), Resp(403), requests.ConnectionError("simulated")):
        def get(url, **kw):
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr(silo.requests, "get", get)
        with pytest.raises(ServerError) as e:
            srv.backdrop_image("movie-tmdb-105")
        assert e.value.status is None
    result = eng.run("apply", catalog.load(cfg), 2)
    assert result.ok and result.created == 2 and "using a plain background" in capsys.readouterr().out


def test_silo_asking_for_a_rest_while_artwork_is_read_stops_the_run(silo_run):
    cfg, srv, eng = silo_run()
    eng.get_index()
    failing(silo_run.fake, lambda m, p, j: m == "GET" and p.startswith("/catalog/items/"), problem(429, "slow down"))
    result = eng.run("apply", catalog.load(cfg), 2)
    assert "slow down" in result.stopped and silo_run.fake.writes() == []


def test_review_matches_and_live_titles_in_the_same_library(silo_run, monkeypatch):
    from cinesets import review
    lists_by_slug(monkeypatch, silo_run.rows)
    cfg, server, eng = silo_run(MIXED, THREE_LIBRARIES)
    coll = next(c for c in catalog.load(cfg) if c["key"] == "m-picks")
    detail = {}
    ids, _, _ = eng.resolve(coll, eng.get_index(), detail)
    assert detail["outside"] == 1 and detail["final"] == len(ids) == 3
    plan, proof = review.batch(eng, [coll], 2)
    assert len(plan.rows["m-picks"]["add"]) == 3
    assert not [path for method, path in silo_run.fake.calls if method != "GET" and path != "/catalog/items/batch"]
    eng.approval = proof
    assert eng.run("apply", [coll], 2).ok
    assert set(by_slug(silo_run.fake, "cinesets-m-picks")["items"]) == set(ids)
