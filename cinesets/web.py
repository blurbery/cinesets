# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""The dashboard: a local web page to pick collections, style the posters, move their text and choose artwork.

  cinesets web [--host 127.0.0.1] [--port 8095] [--demo]
  cinesets web --link | --new-key | --set-password

Who can use it: whoever signs in with the access key (made on first run and kept in data/web.json, readable by its
owner only) or the password set with --set-password. Signing in sets a session cookie: HttpOnly, SameSite=Strict,
scoped to the API, signed with a secret from the same file, and marked Secure behind an HTTPS proxy. Every API request
must also carry an X-CineSets header, which other web sites can't add, and wrong passwords are rate limited (the access
key never is). --new-key and --set-password sign everyone out. The API key for the media server never reaches the
browser: artwork is fetched here and passed on. It listens on this machine only unless --host says otherwise; for other
computers, put it behind Tailscale or a reverse proxy with HTTPS (see the README). Every URL in the page is relative, so
a proxy can serve it under a path.

Settings are saved to config.yml (the old one is kept as config.yml.bak, and a save made over changes from elsewhere
is refused); artwork choices go in data/state.json with the rest of CineSets' record, and the posters change on the
next apply. --demo needs no server, no sign-in and saves nothing.
"""
import base64
import collections
import contextlib
import copy
import datetime
import getpass
import hashlib
import hmac
import http.server
import io
import json
import os
import random
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zlib
from urllib.parse import parse_qs, urlparse

import yaml
from PIL import Image

from . import __version__, activity, catalog, config, fonts, mosaic, posters, scenes, tmdb
from .engine import SAFE_ID, Busy, Engine, WrongServer
from .lists import fetch_list, slug_of
from .servers import ServerError, connect
from .store import load_json, save_json

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8"), "/icon.png": ("icon.png", "image/png"),
         "/tmdb.svg": ("tmdb.svg", "image/svg+xml")}  # TMDB's logo, for the credit their API terms ask for
MAX_BODY = 1 << 20
PREVIEW = (600, 900)
TILE = (300, 450)  # the small posters in the section strip and Preview all
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
LOCAL = ("127.0.0.1", "localhost", "::1")
COOKIE = "cinesets"
SESSION_DAYS = 30
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{16,43}\Z")
PASSWORD_MIN = 12
PBKDF2_ROUNDS = 600_000
CONNECTIONS_MOST = 64  # open connections at once (a browser uses about six); more are closed straight away
BUSY_LIMIT = 16  # requests handled at once; more get "busy" rather than piling up threads


# ---------------------------------------------------------------- the access key, password and sessions
def access_file(cfg):
    return os.path.join(cfg.path("data_dir"), "web.json")


def _new_access():
    return {"key": secrets.token_urlsafe(24), "secret": secrets.token_hex(32), "password": None}


def read_access(path):
    """The access key, cookie secret and password hash, made on first use. The new file is written in full beside it
    and then linked into place, which fails if it's already there, so two processes starting together end up with
    the same key and neither reads it half written."""
    if not os.path.exists(path):
        folder = os.path.dirname(path)
        os.makedirs(folder, exist_ok=True)
        fd, part = tempfile.mkstemp(dir=folder, prefix=".web-", suffix=".json")  # only you can read it
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(_new_access(), f)
            try:
                os.link(part, path)
            except FileExistsError:
                pass  # another process made it first: use theirs
            except OSError:  # a filesystem without hard links: an exclusive create, readable by you from the start
                with contextlib.suppress(FileExistsError):
                    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                        json.dump(_new_access(), f)
        finally:
            os.remove(part)
    access = load_json(path, None)
    if not isinstance(access, dict) or not access.get("key") or not access.get("secret"):
        raise SystemExit(f"{path} is damaged. Delete it and start the dashboard again to make a new access key.")
    return access


def new_key(path):
    """A new access key and cookie secret, which signs everyone out. A password set before is kept."""
    access = read_access(path)
    save_json(path, {**_new_access(), "password": access.get("password")})


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    return {"salt": salt, "hash": digest, "rounds": PBKDF2_ROUNDS}


def set_password(path, password):
    """Set the dashboard password, or remove it with an empty one (the access key always works). Either way the cookie
    secret changes too, which signs everyone out, so nobody stays in on the old password."""
    if password and len(password) < PASSWORD_MIN:
        raise SystemExit(f"Use at least {PASSWORD_MIN} characters.")
    access = read_access(path)
    hashed = hash_password(password) if password else None
    save_json(path, {**access, "secret": secrets.token_hex(32), "password": hashed})


def check_password(stored, password):
    if not stored:
        return False
    given = password.encode("utf-8", "surrogatepass")  # JSON can carry half a character: a wrong password, not a crash
    digest = hashlib.pbkdf2_hmac("sha256", given, bytes.fromhex(stored["salt"]), int(stored["rounds"])).hex()
    return hmac.compare_digest(digest, stored["hash"])


class Gate:
    """Signs people in and checks their session cookie. Re-reads web.json when it changes, so --new-key and
    --set-password work without a restart, and both sign everyone out. The access key is 192 random bits, so it always
    works. Anything else counts as a password try, and those are rate limited per address and overall (behind a proxy
    every request comes from the proxy's address, so the overall limit is the one that counts)."""

    TRIES, TRIES_ALL, WINDOW = 5, 20, 600  # wrong tries from one address, and from everyone, per 10 minutes
    COOKIE_MOST = 128  # a session cookie is about 100 characters, so anything much longer isn't one

    def __init__(self, path):
        self.path, self.stamp, self.access = path, None, None
        self.fails, self.lock = {}, threading.Lock()
        self.current()

    def current(self):
        try:  # web.json is replaced whole, so a new inode or size spots a change even where file times are coarse
            st = os.stat(self.path)
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        if stamp != self.stamp or self.access is None:
            self.access = read_access(self.path)
            self.stamp = stamp  # taken before reading, so a change made meanwhile is read next time
        return self.access

    def _sign(self, expiry, sid):
        return hmac.new(self.current()["secret"].encode(), f"{expiry}.{sid}".encode(), hashlib.sha256).hexdigest()

    def cookie(self):
        """expiry.session-id.signature. Each sign-in gets its own random id, so signing out can end that session
        alone (see logout), even for a copy of the cookie taken before."""
        expiry, sid = int(time.time()) + SESSION_DAYS * 86400, secrets.token_urlsafe(16)
        return f"{expiry}.{sid}.{self._sign(expiry, sid)}"

    def _session(self, value):
        """(expiry, session id) of a cookie this dashboard signed that hasn't run out, else None."""
        if len(value or "") > self.COOKIE_MOST:  # int() on thousands of digits is slow, and refused on newer Pythons
            return None
        expiry, _, rest = (value or "").partition(".")
        sid, _, signature = rest.partition(".")
        if not (expiry.isascii() and expiry.isdigit()) or int(expiry) < time.time() or not SESSION_ID.match(sid):
            return None
        if not hmac.compare_digest(signature.encode(), self._sign(int(expiry), sid).encode()):
            return None
        return int(expiry), sid

    def valid(self, value):
        found = self._session(value)
        return bool(found) and found[1] not in (self.current().get("signed_out") or {})

    def logout(self, value):
        """Ends this cookie's session for good: its id is kept in web.json until it would have run out anyway, so a
        copy of the cookie stops working too, here and in every other process reading web.json."""
        found = self._session(value)
        if not found:
            return
        with self.lock:
            access, now = read_access(self.path), time.time()
            ended = access.get("signed_out") if isinstance(access.get("signed_out"), dict) else {}
            ended = {k: v for k, v in ended.items() if isinstance(v, (int, float)) and v > now}
            ended[found[1]] = found[0]
            save_json(self.path, {**access, "signed_out": ended})

    def login(self, given, address):
        access = self.current()
        given = str(given or "")
        if hmac.compare_digest(given.encode("utf-8", "surrogatepass"), access["key"].encode()):
            return True  # nobody can guess the key, so it isn't limited: a flood of wrong tries can't lock you out
        now = time.time()
        with self.lock:
            for who in list(self.fails):  # forget tries older than the window, and addresses with none left
                self.fails[who] = [t for t in self.fails[who] if now - t < self.WINDOW]
                if not self.fails[who]:
                    del self.fails[who]
            mine, everyone = self.fails.get(address, []), self.fails.get("*", [])
            if len(mine) >= self.TRIES or len(everyone) >= self.TRIES_ALL:
                free = max(mine[-self.TRIES] if len(mine) >= self.TRIES else 0,
                           everyone[-self.TRIES_ALL] if len(everyone) >= self.TRIES_ALL else 0) + self.WINDOW
                minutes = max(1, int((free - now + 59) // 60))
                raise Problem(f"Too many wrong tries. Wait about {minutes} minute{'s' if minutes > 1 else ''} before "
                              "trying a password again, or sign in with the link that has the access key.", 429)
            for who in (address, "*"):  # counted before checking, so tries sent together can't all slip past the limit
                self.fails.setdefault(who, []).append(now)
        if check_password(access.get("password"), given):
            with self.lock:
                for who in (address, "*"):  # the right password doesn't count against anyone
                    with contextlib.suppress(KeyError, ValueError):
                        self.fails[who].remove(now)
            return True
        time.sleep(0.4)
        raise Problem("That isn't the access key or password.", 401)


class Problem(Exception):
    """A request the dashboard turns down, with a message for the page."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _hex(colour):
    return "#%02x%02x%02x" % tuple(colour)


def file_stamp(path):
    """What a file replaced as a whole is told apart by, or None when it isn't there: a new inode or size shows a change
    even where file times are coarse."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def same_name(a, b):
    """Whether two collection names look the same on a server: case and spacing don't count."""
    return " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def season(coll, today=None):
    """A seasonal collection's dates as {"from", "to", "now"} (ISO days, both ends included): the window today is in, or
    else the next one. None for a collection that runs all year."""
    if not coll.get("active"):
        return None
    today = today or datetime.date.today()
    (m1, d1), (m2, d2) = ((int(x) for x in day.split("-")) for day in coll["active"])

    def day(year, month, d, last):
        try:
            return datetime.date(year, month, d)
        except ValueError:  # 29 February in another year: a window starts the day after, or ends the day before
            return datetime.date(year, 2, 28) if last else datetime.date(year, 3, 1)
    for year in range(today.year - 1, today.year + 9):
        start, end = day(year, m1, d1, False), day(year + ((m1, d1) > (m2, d2)), m2, d2, True)
        if start <= end and end >= today:
            return {"from": start.isoformat(), "to": end.isoformat(), "now": start <= today}
    return None


class Dashboard:
    """What the page talks to: config.yml, the catalogue, the poster code and (unless demo) the media server."""

    def __init__(self, cfg_path=None, demo=False, server=None):
        self.demo = demo
        self.lock = threading.Lock()          # one change to the files at a time
        self.render_lock = threading.Lock()   # drawing posters is heavy: one at a time
        self.fetch_lock = threading.Lock()    # one artwork download at a time
        self.loaded = (None, None)            # (file times, catalogue) so previews don't re-read the files each time
        self.ids, self.provisional, self.scene_files = {}, {}, {}
        self.provisional_tiles = {}           # collection key -> mosaic tiles held for this session, as with random picks
        self.rng = random.Random()
        self.removed, self.removed_lists = {}, {}  # what Remove took out this session, so Undo can put it back in place
        self.index_problem = None
        self.index_lock = threading.Lock()    # one look at a replaced library index at a time
        self.index_stamp, self.restart, self.address = None, None, None
        self.run_state = {"running": False, "command": None, "lines": collections.deque(maxlen=500), "exit": None,
                          "id": None, "total": 0, "problems": 0, "summary": None, "stopped": None}
        self.pending_review = None
        self.run_lock = threading.Lock()      # the run's lines and its count change together
        self.work = tempfile.mkdtemp(prefix="cinesets-web-")
        if demo:
            self.cfg_path = None
            self.cfg = config.Config(config._merge(config.DEFAULTS, {}))
            self.cfg["base_dir"] = config.ROOT
            self.cfg["posters"] = posters.check_style({"artwork": "random"})
            self.cfg["collections"] = config.check_pick(None)
            self.cfg["custom_collections"] = os.path.join(self.work, "custom-collections.yml")  # gone when it stops
            self.state, self.engine, self.index = {}, None, None
            self.kind = "demo"
        else:
            # in full, once: runs are started from CineSets' own folder, where a relative path could be another file
            self.cfg_path = os.path.abspath(config.config_path(cfg_path))
            self.cfg = config.load(self.cfg_path)
            self.connects = server is None
            self.connection = self.connection_of(self.cfg)
            self.address = urlparse(self.cfg["server"]["url"]).netloc.rpartition("@")[2]
            self.engine = Engine(self.cfg, server or connect(self.cfg))
            self.engine.patient = False  # previews ask TMDB once, briefly; runs (their own process) wait it out
            self.index_stamp = file_stamp(self.engine.index_file)  # before reading, so a change made meanwhile is seen
            self.index = None
            self.kind = self.cfg["server"]["type"]
            try:
                self.read_index()
            except Problem as error:
                # A bad library setting must not prevent access to Lists and setup checks.
                self.index_problem = str(error)

    def close(self):
        shutil.rmtree(self.work, ignore_errors=True)

    # ------------------------------------------------------------ reading
    def settings_now(self):
        """The saved settings, read again when config.yml or the collections file has changed (including outside
        the dashboard)."""
        if self.demo:
            return self.cfg
        stamp = lambda p: os.stat(p).st_mtime_ns if os.path.exists(p) else None
        times = (stamp(self.cfg_path), stamp(self.cfg.path("collections_file")), stamp(self.cfg.path("custom_collections")))
        if times != self.loaded[0]:
            before = self.cfg["libraries"]
            self.cfg = config.load(self.cfg_path)
            self.engine.cfg, self.engine.style = self.cfg, self.cfg["posters"]
            self.restart = None if self.connection_of(self.cfg) == self.connection else (
                "The media server or data folder in config.yml has changed since the dashboard started. Restart the "
                "dashboard to use the new one.")
            if self.cfg["libraries"] != before and not self.restart:
                self.index_problem = None
                self.reconnect(self.index)
                self.ids.clear()
            catalogue = {c["key"]: c for c in catalog.load(self.cfg)}
            # A changed limit or list affects both the candidates and any previews picked from them.
            for key, before in (self.loaded[1] or {}).items():
                if before != catalogue.get(key):
                    self.ids.pop(key, None)
                    self.provisional.pop(key, None)
                    self.provisional_tiles.pop(key, None)
            self.loaded = (times, catalogue)
        return self.cfg

    @staticmethod
    def connection_of(cfg):
        """The settings the dashboard connects with once, when it starts."""
        return dict(cfg["server"]), cfg.path("data_dir")

    def check_connection(self):
        """Refuse work that reads the server or picks its titles once config.yml points at another one: a run would use
        that one, while this dashboard still has the old one's library."""
        self.settings_now()
        if self.restart:
            raise Problem(self.restart, 409)

    def reconnect(self, index):
        """A new client for the same server, without what the old one remembered about the library (making one asks the
        server nothing), and with this index. A server handed to the dashboard, as the tests do, is kept."""
        srv = connect(self.cfg) if self.connects and not self.restart else self.engine.srv
        if index is not None:
            srv.use_index(index)
        self.engine.srv = srv

    def read_index(self):
        try:
            with self.engine.lock(wait=False):
                self.use_index(self.engine.get_index())
        except Busy:
            cached = load_json(self.engine.index_file, None)
            if self.engine.index_fits(cached, None):
                self.use_index(cached)
                return
            raise Problem("A run is in progress. Refresh the library when it finishes.", 409)
        except SystemExit:
            raise Problem("A configured library is missing. Check the library names in config.yml, then refresh.", 409)
        except (RuntimeError, OSError):
            raise Problem("Could not read the media server. Check the connection and library access, then refresh.", 409)

    def require_index(self):
        self.check_connection()
        if not self.demo and not self.engine.index_fits(self.index, None):
            raise Problem(self.index_problem or "Libraries changed. Refresh the library in Lists before continuing.", 409)

    def refresh_index(self):
        """Read the library index again when a run, which is its own process, has replaced it, and forget everything
        worked out from the old one. A damaged or missing file leaves the last good one in use."""
        if self.demo:
            return
        stamp = file_stamp(self.engine.index_file)
        self.settings_now()
        if self.restart:
            return
        if not self.engine.index_fits(self.index, None):
            with self.index_lock:
                if not self.engine.index_fits(self.index, None):
                    if self.index_problem and stamp == self.index_stamp:
                        raise Problem(self.index_problem, 409)
                    self.read_index()
            return
        if stamp is None or stamp == self.index_stamp:
            return
        with self.index_lock:
            if stamp == self.index_stamp:
                return
            index = load_json(self.engine.index_file, None)
            if (isinstance(index, dict) and all(isinstance(index.get(k), dict) for k in ("movie", "show", "items"))
                    and self.engine.index_fits(index, None)):
                self.use_index(index)
            self.index_stamp = stamp

    def use_index(self, index):
        self.reconnect(index)
        self.index = index
        self.index_problem = None
        self.index_stamp = file_stamp(self.engine.index_file)
        self.ids, self.provisional, self.provisional_tiles = {}, {}, {}

    def library(self):
        """The library index in use, for the page: when it was read from the server, and how many titles it has."""
        if self.demo:
            return None
        return {"built": self.index.get("built"), "titles": len(self.index["items"])}

    def refresh_library(self, body=None):
        """Read the libraries from the server again now, rather than when the next run finds the index too old. The
        index in use stays until the new one is complete."""
        if self.demo:
            raise Problem("Demo mode has no library to read")
        self.check_connection()
        try:
            with self.index_lock, self.engine.lock(wait=False):
                self.use_index(self.engine.get_index(force=True))
        except Busy as e:
            raise Problem(str(e), 409)
        except (RuntimeError, OSError, SystemExit) as e:
            if not self.engine.index_fits(self.index, None):
                message = ("Check the library names in config.yml, then refresh." if isinstance(e, SystemExit)
                           else "Check the media server connection and library access, then refresh.")
                raise Problem(message, 502)
            raise Problem("Could not read the library, so the last copy is still in use.", 502)
        return {"library": self.library(), "message": f"Library read again: {len(self.index['items'])} titles."}

    def catalogue(self):
        if self.demo:
            stamp = os.stat(self.cfg["custom_collections"]).st_mtime_ns if os.path.exists(self.cfg["custom_collections"]) else 0
            if self.loaded[1] is None or self.loaded[0] != stamp:
                self.loaded = (stamp, {c["key"]: c for c in catalog.load(self.cfg)})
            return self.loaded[1]
        self.settings_now()
        return self.loaded[1]

    def coll(self, key):
        found = self.catalogue().get(str(key or ""))
        if not found:
            raise Problem(f"There is no collection called {key!r}", 404)
        return found

    def read_state(self):
        return self.state if self.demo else load_json(self.engine.state_file, {})

    def info(self):
        return {"version": __version__, "demo": self.demo, "server": self.kind, "address": self.address,
                "config": os.path.basename(self.cfg_path) if self.cfg_path else None, "can_apply": not self.demo,
                "choices": {k: list(v) for k, v in posters.CHOICES.items()},
                "accents": {k: {"start": _hex(v[0]), "end": _hex(v[1])} for k, v in posters.ACCENTS.items()},
                "fonts": {k: v[0] for k, v in posters.FONTS.items()},
                "text_colours": list(posters.TEXT_COLOURS) + ["accent"], "gold": _hex(posters.LABEL_COLOUR),
                "defaults": posters.STYLE, "limits": {k: list(v) for k, v in posters.SIZES.items()},
                "custom_file": os.path.basename(self.cfg.path("custom_collections")),
                "logo_versions": self.logo_versions(),
                "limit_range": [1, config.LIMIT_MOST], "default_limit": self.cfg["defaults"]["limit"],
                "min_items": self.settings_now()["defaults"]["min_items"]}

    def logo_versions(self):
        """Each streaming service's logos: [{"key", "label", "downloaded"}], standard first."""
        from . import logos
        folder = self.logos_dir()
        have = lambda key, v: os.path.exists(os.path.join(folder, logos.file_name(key, v)))
        return {key: [{"key": "standard", "label": "Standard", "downloaded": have(key, "standard")}] +
                [{"key": v, "label": label, "downloaded": have(key, v)} for v, (label, _) in logos.VARIANTS.get(key, {}).items()]
                for key in logos.FILES}

    def settings(self):
        cfg = self.settings_now()
        version = config.file_version(self.cfg_path) if not self.demo else "demo"
        return {"posters": cfg["posters"], "collections": cfg["collections"], "limits": cfg["limits"], "version": version,
                "tmdb": self.tmdb_status(cfg), "restart": self.restart}

    @staticmethod
    def tmdb_status(cfg):
        """Whether a TMDB key is set and where, never the key itself."""
        t = cfg.get("tmdb") or {}
        return {"set": bool(t.get("api_key")), "from_env": bool(t.get("from_env")), "credit": tmdb.CREDIT}

    def collections(self):
        try:
            self.refresh_index()
            library = self.library() if not self.restart else {"problem": self.restart, "restart": True}
        except Problem as error:
            library = {"problem": str(error)}
        cfg, state = self.settings_now(), self.read_state()
        latest = {} if self.demo else activity.latest(self.engine.data)
        out = []
        for group, members in catalog.sections(cfg, list(self.catalogue().values())):
            out.append({"key": group, "name": members[0]["section"], "collections": [{
                "key": c["key"], "name": c["name"], "title": c["title"], "subtitle": c.get("subtitle"), "label": c["label"],
                "kind": c["kind"], "accent": c["accent"], "streaming": bool(c.get("logo")), "service": c.get("logo"),
                "artwork": self.artwork_of(c, state), "lists": c.get("lists") or [], "added_lists": c.get("added_lists") or [],
                "fixed_titles": len(c["titles"]) if c.get("titles") else None, "custom": bool(c.get("custom")),
                "limit": c.get("limit"), "built_in_limit": c.get("built_in_limit"),
                "text": {"label": c["label"], "title": c["title"], "subtitle": c.get("subtitle")},
                "edited_text": c.get("edited_text") or ([] if not c.get("custom") else list(catalog.TEXT)),
                "movable_lists": self.movable(c), "season": season(c), "latest": latest.get(c["key"]),
                "on_server": bool((state.get(c["key"]) or {}).get("id"))}
                for c in members]})
        return {"sections": out, "library": library}

    @staticmethod
    def movable(coll):
        """Ordering a source leaves its original definition intact."""
        return list(coll.get("lists") or [])

    @staticmethod
    def artwork_of(coll, state):
        st = state.get(coll["key"]) or {}
        chosen = st.get("artwork") == "chosen" and not coll.get("logo")
        out = {"mode": "chosen" if chosen else "auto", "item": st.get("backdrop_item") if chosen else None}
        if st.get("tiles_chosen") and not coll.get("logo"):
            out["tiles"] = "chosen"  # mosaic tiles picked here with Shuffle, kept until set back to automatic
        return out

    # ------------------------------------------------------------ artwork
    def sources(self, coll):
        """The saved copies a collection's titles come from, as they are now: its lists or TMDB collections, and the
        titles chosen for it. A run, or a check in the dashboard, replaces them."""
        data = self.engine.data
        files = [os.path.join(data, "matches.json")]
        files += [os.path.join(data, "lists", slug.replace("/", "@") + ".json") for slug in coll.get("lists") or []]
        for field, kind in (("tmdb_collections", "collection"), ("tmdb_add", "movie")):
            files += [os.path.join(data, "tmdb", f"{kind}-{n}.json") for n in coll.get(field) or []]
        return [file_stamp(f) for f in files]

    def matched(self, coll):
        """The collection's titles in this library, in order: worked out once, and again when the library index or
        what it's made from has changed."""
        if self.demo:
            return [f"scene-{name}" for name in scenes.SCENES]
        self.check_connection()
        self.refresh_index()
        key, index = coll["key"], self.index
        seen = self.ids.get(key)
        if seen and seen[0] is index and seen[1] == self.sources(coll):
            return seen[2]
        try:
            ids = self.engine.resolve(coll, index)[0]
        except (RuntimeError, ServerError, OSError) as e:
            raise Problem(f"Could not work out what is in {coll['name']}: {e}", 502)
        if seen and seen[2] != ids:  # the pictures held for previews came from the old titles
            self.provisional.pop(key, None)
            self.provisional_tiles.pop(key, None)
        self.ids[key] = (index, self.sources(coll), ids)  # the files as they are after any were fetched
        return ids

    def candidates(self, coll):
        if self.demo:
            ids = self.matched(coll)
            return [{"id": i, "name": i.split("-", 1)[1].capitalize(), "year": None} for i in ids]
        ids, index = self.matched(coll), self.index
        return [{"id": i, "name": index["items"][i]["n"], "year": index["items"][i]["y"]}
                for i in self.engine.candidates(ids, index)]

    def artwork(self, q):
        coll = self.coll(q.get("key"))
        if coll.get("logo"):
            return {"streaming": True, "mode": "auto", "item": None, "candidates": []}
        self.check_connection()
        return {"streaming": False, **self.artwork_of(coll, self.read_state()), "candidates": self.candidates(coll)}

    def known_item(self, item):
        item = str(item or "")
        if not SAFE_ID.match(item):
            raise Problem("That is not an item id")
        self.check_connection()
        self.refresh_index()
        if self.demo:
            if item.split("-", 1)[-1] not in scenes.SCENES:
                raise Problem("That is not one of the demo pictures", 404)
        elif not self.index["items"].get(item, {}).get("b"):
            raise Problem("That title is not in your library, or has no artwork", 404)
        return item

    def pick_for(self, coll, state, style):
        """The artwork a preview shows: the dashboard's choice, then whatever the poster on the server uses now, then
        what the next run would pick with these settings (a random pick is held for this session so previews don't
        flicker)."""
        st = state.get(coll["key"]) or {}
        if st.get("artwork") == "chosen" and not coll.get("logo"):
            return st.get("backdrop_item")
        self.refresh_index()
        if self.demo:
            names = list(scenes.SCENES)
            return f"scene-{names[zlib.crc32(coll['key'].encode()) % len(names)]}"
        if st.get("backdrop_item") and self.index["items"].get(st["backdrop_item"], {}).get("b"):
            return st["backdrop_item"]
        if coll.get("backdrop_item"):
            return coll["backdrop_item"]
        random_art = style["artwork"] == "random" and not coll.get("logo")
        ids, index = self.matched(coll), self.index  # first: it drops a held pick when the titles have changed
        held = self.provisional.get(coll["key"])
        if not held or held[0] is not random_art:
            top, items = self.engine.candidates(ids, index), index["items"]
            pick = next((i for i in ids if i in items and items[i]["n"] == coll.get("backdrop_title") and items[i]["b"]), None)
            if random_art:
                pick = self.rng.choice(top) if top else None
            held = self.provisional[coll["key"]] = (random_art, pick or (top[0] if top else None))
        return held[1]

    # ------------------------------------------------------------ mosaic posters
    @staticmethod
    def is_mosaic(coll, style, state):
        """Whether a poster is a mosaic, as a run would draw it: artwork mosaic, but not a streaming poster, and not
        when one artwork is pinned (backdrop_item) or chosen here, which come first."""
        st = state.get(coll["key"]) or {}
        return (style["artwork"] == "mosaic" and not coll.get("logo") and not coll.get("backdrop_item")
                and st.get("artwork") != "chosen")

    def has_poster(self, item):
        return self.demo or mosaic.has_poster(self.index, item)

    def tile(self, item):
        """A tile's poster file for a preview: a made-up film in demo mode, or the one runs keep in data/tiles,
        downloaded now (one at a time) if it isn't there yet."""
        if self.demo:
            name = item.split("-", 1)[1]
            path = os.path.join(self.work, f"tile-{name}.jpg")
            with self.fetch_lock:
                if not os.path.exists(path):
                    mosaic.demo_poster(name).save(path, quality=90)
            return path
        with self.fetch_lock:
            return mosaic.tile_file(self.engine.srv, os.path.join(self.engine.data, "tiles"), item)

    def tile_name(self, item):
        if self.demo:
            return mosaic.DEMO_FILMS.get(item.split("-", 1)[1], item)
        return self.index["items"].get(item, {}).get("n") or item

    def mosaic_art(self, coll, style, state):
        """A preview's mosaic: (the grid as a picture, its tiles, None), from the tiles kept in state.json or else a
        pick held for this session so previews don't flicker; or (None, None, why it has one artwork instead)."""
        key, n = coll["key"], mosaic.size(style)
        st = state.get(key) or {}
        kept = st.get("tiles") or self.provisional_tiles.get(key)
        tiles, spares = mosaic.pick(self.matched(coll), self.has_poster, kept, n * n, self.rng)
        if not tiles:
            return None, None, f"Too few of its titles have posters for a {style['mosaic']} mosaic, so it has one artwork"
        if not st.get("tiles"):
            self.provisional_tiles[key] = tiles
        got = mosaic.fetch(tiles, spares, self.tile)
        if not got:
            return None, None, "Not enough of its posters could be fetched for a mosaic, so the preview shows one artwork"
        ids = [i for i, _ in got]
        name = hashlib.sha1(json.dumps([n, ids]).encode()).hexdigest()[:16]
        path = os.path.join(self.work, f"grid-{name}.jpg")
        if not os.path.exists(path):
            part = f"{path}.{threading.get_ident()}.part"
            mosaic.compose([p for _, p in got], n, part)
            os.replace(part, path)
        return path, ids, None

    def backdrop(self, item):
        """Artwork for a preview: what CineSets already downloaded, or a smaller copy kept only while the dashboard
        runs, so looking through candidates doesn't fill data/ with full-size artwork."""
        if not item:
            return None
        if self.demo:
            name = item.split("-", 1)[1]
            with self.fetch_lock:
                if name not in self.scene_files:
                    path = os.path.join(self.work, f"{name}.jpg")
                    scenes.make(name, 1600, 900).save(path, quality=90)
                    self.scene_files[name] = path
            return self.scene_files[name]
        kept = os.path.join(self.engine.backdrops, item + ".jpg")
        if os.path.exists(kept):
            return kept
        path = os.path.join(self.work, item + ".jpg")
        with self.fetch_lock:
            if not os.path.exists(path):
                try:
                    raw = self.engine.srv.backdrop_image(item, 1280, 85)
                    with Image.open(io.BytesIO(raw)) as im:
                        im.verify()
                except Exception as e:
                    print(f"   preview artwork {item}: {type(e).__name__}; using a plain background")
                    return None
                with open(path, "wb") as f:
                    f.write(raw)
        return path

    def thumb(self, q):
        item = self.known_item(q.get("id"))
        if self.demo:
            buf = io.BytesIO()
            scenes.make(item.split("-", 1)[1], 480, 270).save(buf, "JPEG", quality=80)
            return buf.getvalue()
        folder = os.path.join(self.engine.data, "thumbs")
        path = os.path.join(folder, item + ".jpg")
        if not os.path.exists(path):
            os.makedirs(folder, exist_ok=True)
            try:
                raw = self.engine.srv.backdrop_image(item, 480, 80)
                with Image.open(io.BytesIO(raw)) as im:
                    im.verify()
            except Exception as e:
                raise Problem(f"Could not fetch that picture from the server ({type(e).__name__})", 502)
            with open(path + ".part", "wb") as f:
                f.write(raw)
            os.replace(path + ".part", path)
        with open(path, "rb") as f:
            return f.read()

    def choose(self, body):
        """Shuffle, choose or go back to automatic artwork, kept in state.json straight away. On a mosaic poster (by
        the page's settings, saved or not) Shuffle picks new tiles instead, kept like a choice: --reshuffle leaves
        them alone until Automatic."""
        coll = self.coll(body.get("key"))
        if coll.get("logo"):
            raise Problem("Streaming posters keep their own artwork")
        action = body.get("action")
        if action not in ("shuffle", "choose", "auto"):
            raise Problem("action must be shuffle, choose or auto")
        settings = self.checked(body["posters"]) if isinstance(body.get("posters"), dict) else self.settings_now()["posters"]
        style = posters.style_for(settings, coll["key"], coll["group"])
        if action == "shuffle" and style["artwork"] == "mosaic" and not coll.get("backdrop_item"):
            return self.shuffle_tiles(coll, style)
        item = self.known_item(body.get("item")) if action == "choose" else None
        if action == "shuffle":
            now = self.pick_for(coll, self.read_state(), style)
            pool = [c["id"] for c in self.candidates(coll)]
            pool = [i for i in pool if i != now] or pool
            if not pool:
                raise Problem("This collection has no titles with artwork to choose from")
            item = self.rng.choice(pool)
        with self.lock, self.changing_state() as state:
            st = state.setdefault(coll["key"], {})
            if action == "auto":
                if st.get("artwork") == "chosen":
                    st.pop("artwork")
                    # Choosing an item replaces the cached pick even before a run draws it.
                    st.pop("backdrop_item", None)
                    st.pop("design", None)
                if st.pop("tiles_chosen", None):
                    st.pop("tiles", None)
                self.provisional.pop(coll["key"], None)
                self.provisional_tiles.pop(coll["key"], None)
            else:
                st["backdrop_item"], st["artwork"] = item, "chosen"
        return self.artwork_of(coll, state)

    def shuffle_tiles(self, coll, style):
        """New tiles for a mosaic poster, away from the ones it has now where there are others, kept in state.json.
        A single artwork chosen here gives way to the mosaic."""
        key = coll["key"]
        now = (self.read_state().get(key) or {}).get("tiles") or self.provisional_tiles.get(key)
        tiles = mosaic.pick(self.matched(coll), self.has_poster, now, mosaic.size(style) ** 2, self.rng, fresh=True)[0]
        if not tiles:
            raise Problem(f"Too few of this collection's titles have posters for a {style['mosaic']} mosaic")
        with self.lock, self.changing_state() as state:
            st = state.setdefault(key, {})
            if st.get("artwork") == "chosen":
                st.pop("artwork")
            st["tiles"], st["tiles_chosen"] = tiles, True
        self.provisional_tiles.pop(key, None)
        return self.artwork_of(coll, state)

    @contextlib.contextmanager
    def changing_state(self):
        if self.demo:
            yield self.state
            return
        self.require_index()
        try:
            with self.engine.lock(wait=False):
                state = load_json(self.engine.state_file, {})
                yield state
                save_json(self.engine.state_file, state)
        except Busy as e:
            raise Problem(str(e), 409)

    # ------------------------------------------------------------ previews and saving
    @staticmethod
    def checked(settings):
        """Settings from the page, checked like config.yml (a bad value comes back as a message, not a crash)."""
        try:
            return posters.check_style(settings if isinstance(settings, dict) else {})
        except SystemExit as e:
            raise Problem(str(e).replace("config.yml posters", "Poster settings"))

    @staticmethod
    def checked_text(text):
        """Label, title and subtitle from the page: the title up to 60 characters on at most two lines."""
        out = {}
        for field, most in (("label", 30), ("title", 60), ("subtitle", 40)):
            if field in text:
                value = str(text[field] if text[field] is not None else "").strip()
                if (field != "subtitle" and not value) or len(value.replace("\n", "")) > most or value.count("\n") > (
                        1 if field == "title" else 0):
                    raise Problem(f"The {field} needs to be {'1 to ' if field != 'subtitle' else 'up to '}{most} "
                                  f"characters{' on one or two lines' if field == 'title' else ''}")
                out[field] = value
        return out

    def set_text(self, body):
        """Change one collection's label, title or subtitle (saved straight away), or put back the usual words. A
        change that would give it the same name as another collection is turned down, since the two would look the
        same on the server."""
        coll = self.coll(body.get("key"))
        text = {} if body.get("reset") else self.checked_text(body)
        if not text and not body.get("reset"):
            raise Problem("Give a label, title or subtitle")
        with self.lock:
            custom = catalog.read_custom(self.cfg)
            own = next((c for c in custom["collections"] if c.get("key") == coll["key"]), None)
            if coll.get("custom") and own and "group" in own:
                if body.get("reset"):
                    raise Problem("Your own collections have no usual words to go back to")
                for field, value in text.items():
                    if value or field != "subtitle":
                        own[field] = value
                    else:
                        own.pop(field, None)
            else:
                own = own or {"key": coll["key"]}
                for field in catalog.TEXT:
                    if body.get("reset"):
                        own.pop(field, None)
                    elif field in text:
                        own[field] = text[field]
                if own not in custom["collections"]:
                    custom["collections"].append(own)
                if set(own) == {"key"}:
                    custom["collections"].remove(own)
            self.write_custom(custom, coll["key"], coll["name"])
        fresh = self.coll(coll["key"])
        return {"key": coll["key"], "name": fresh["name"], "text": {f: fresh.get(f) for f in catalog.TEXT},
                "message": "Saved. If the collection is on your server already, it is renamed on the next apply."
                if fresh["name"] != coll["name"] else "Saved."}

    def preview(self, body):
        """The poster with the page's unsaved settings: 600x900 as JSON with its text layout, or with size "small" just
        a 300x450 JPEG, for the strip and Preview all."""
        small = body.get("size", "full") == "small"
        if body.get("size", "full") not in ("full", "small"):
            raise Problem("size must be full or small")
        self.require_index()
        coll = self.coll(body.get("key"))
        if isinstance(body.get("text"), dict):  # words being typed, not saved yet
            draft = self.checked_text(body["text"])
            coll = {**coll, **{k: (v or None) if k == "subtitle" else v for k, v in draft.items()}}
        style = posters.style_for(self.checked(body.get("posters")), coll["key"], coll["group"])
        # Japanese, Chinese or Korean text whose font isn't here yet: the editor's preview starts its download in the
        # background and says so, and meanwhile the poster is drawn as it was without it, rather than keeping the page
        # waiting. The small posters leave the download to it, and the page draws them all again once it's here
        font = None
        if not small and not self.demo and fonts.wanted(coll["label"], coll["title"], coll.get("subtitle")):
            font = fonts.start(self.engine.fonts)
        state = self.read_state()
        grid = tiles = note = item = None
        if not body.get("artwork") and self.is_mosaic(coll, style, state):
            grid, tiles, note = self.mosaic_art(coll, style, state)
        if not grid:
            item = self.known_item(body["artwork"]) if body.get("artwork") else self.pick_for(coll, state, style)
        art = grid or self.backdrop(item)
        with self.render_lock:
            if coll.get("logo"):
                img, layout = posters.logo_poster_image(coll["label"], coll["logo"], self.logos_dir(),
                                                        coll.get("subtitle") or "Popular", art, coll["title"], style)
            else:
                img, layout = posters.poster_image(coll["label"], coll["title"], coll.get("subtitle"), coll["accent"], art, style)
            buf = io.BytesIO()
            img.resize(TILE if small else PREVIEW, Image.LANCZOS).save(buf, "JPEG", quality=86)
        if small:
            return "image/jpeg", buf.getvalue()
        name = None
        if item and not self.demo:
            name = self.index["items"].get(item, {}).get("n")
        elif item:
            name = item.split("-", 1)[1].capitalize()
        artwork = {"item": item, "name": name}
        if tiles:
            artwork["tiles"] = [self.tile_name(i) for i in tiles]
        if note:
            artwork["note"] = note
        out = {"image": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode(), "width": PREVIEW[0],
               "height": PREVIEW[1], "layout": layout, "draggable": not coll.get("logo"),
               "streaming": bool(coll.get("logo")), "artwork": artwork}
        if font in ("downloading", "failed"):
            out["font"] = font
        return out

    def font(self):
        """The Japanese, Chinese and Korean font, which the page asks after while it downloads: {"font": "ready",
        "downloading", "failed" or "missing", "message": why it failed, or None}."""
        if self.demo:
            return {"font": "missing", "message": None}
        now, why = fonts.state(self.engine.fonts)
        return {"font": now, "message": why}

    def logos_dir(self):
        return os.path.join(self.work, "no-logos") if self.demo else self.engine.logos

    def save(self, body):
        style = self.checked(body.get("posters"))
        try:
            pick = config.check_pick(body.get("collections"))
            limits = config.check_limits(body.get("limits", self.settings_now()["limits"]))
        except SystemExit as e:
            raise Problem(str(e).replace("config.yml ", ""))
        if self.demo:
            self.cfg["posters"], self.cfg["collections"], self.cfg["limits"] = style, pick, limits
            self.loaded = (None, None)
            return {"saved": False, "message": "Demo mode: nothing is saved"}
        with self.lock:
            try:
                version = config.write_blocks(self.cfg_path, {"posters": config.posters_block(style),
                                                              "collections": config.collections_block(pick),
                                                              "limits": config.limits_block(limits)},
                                              version=body.get("version"), backup=True)
            except config.NotSaved as e:
                raise Problem(str(e), 400)
            except config.Changed as e:
                raise Problem(str(e), 409)
            self.settings_now()
        return {"saved": True, "version": version,
                "message": f"Saved to {os.path.basename(self.cfg_path)}. The posters change on the next apply."}

    # ------------------------------------------------------------ TMDB key
    def set_tmdb(self, body):
        """Save the TMDB key (checked with TMDB first) or, with an empty one, take it out of config.yml."""
        key = body.get("key")
        if not isinstance(key, str) or len(key) > 1000 or any(ch.isspace() for ch in key.strip()):
            raise Problem("Paste the TMDB API key or read access token on its own")
        key = key.strip()
        cfg = self.settings_now()
        if (cfg.get("tmdb") or {}).get("from_env"):
            raise Problem("The TMDB key comes from CINESETS_TMDB_API_KEY in the environment, so change it there")
        if self.demo:
            return {"saved": False, "message": "Demo mode: nothing is saved", "tmdb": self.tmdb_status(cfg)}
        if key:
            try:
                tmdb.Client(key, patient=False).check()
            except tmdb.Refused:
                raise Problem("TMDB turned that key down. Copy it again from themoviedb.org, Settings, API")
            except tmdb.Problem as e:
                raise Problem(f"Couldn't check the key with TMDB ({e}). Try again in a moment", 502)
        with self.lock:
            try:
                version = config.write_blocks(self.cfg_path, {"tmdb": config.tmdb_block(key)},
                                              version=body.get("version"), backup=True)
            except config.NotSaved as e:
                raise Problem(str(e), 400)
            except config.Changed as e:
                raise Problem(str(e), 409)
            self.ids.clear()  # franchises may hold other films now
            tmdb.new_run()    # and TMDB is asked again with this key, even during a pause after a refusal
            cfg = self.settings_now()
        return {"saved": True, "version": version, "tmdb": self.tmdb_status(cfg),
                "message": "TMDB key saved. Franchises pick up new films from the next apply." if key else
                           "TMDB key removed. Franchises use the lists that come with CineSets."}

    # ------------------------------------------------------------ mdblist lists and your own collections
    def check_list(self, body):
        """What a list holds, before it becomes a collection: its size, films or shows, and how much is in the library."""
        slug = slug_of(body.get("list"))
        if not slug:
            raise Problem("That isn't an MDBList list. Paste its address, like https://mdblist.com/lists/user/list-name")
        if not self.demo:
            self.check_connection()
            self.refresh_index()
        try:
            rows = fetch_list(slug, self.work if self.demo else self.engine.data, patient=False)
        except RuntimeError as e:
            raise Problem(f"Couldn't read that list from MDBList ({str(e).split(': ', 1)[-1]}). Check it's public, "
                          "or try again in a minute.", 502)
        movies = [r for r in rows if r.get("mediatype") == "movie"]
        shows = [r for r in rows if r.get("mediatype") == "show"]
        kind = "show" if len(shows) > len(movies) else "movie"
        found = None
        if not self.demo:
            index = self.index
            found = {k: sum(1 for r in group if Engine.match_row(r, k, index)) for k, group in (("movie", movies), ("show", shows))}
        return {"list": slug, "url": f"https://mdblist.com/lists/{slug}", "titles": len(rows), "movies": len(movies),
                "shows": len(shows), "type": kind, "in_library": found,
                "sample": [str(r.get("title")) for r in (shows if kind == "show" else movies)[:6]]}

    @staticmethod
    def _slugs(values):
        slugs = [slug_of(v) for v in (values if isinstance(values, list) else [values])]
        if not slugs or None in slugs or len(slugs) > 10:
            raise Problem("Give one to ten MDBList lists, like https://mdblist.com/lists/user/list-name")
        return list(dict.fromkeys(slugs))

    def check_name(self, colls, key, was=None):
        """Turn down a new or changed name (`was` is the one before) that another collection has, or that one you
        removed still has on the server: a run couldn't tell the two apart, and would make only one of them."""
        name = next(c["name"] for c in colls if c["key"] == key)
        if was is not None and same_name(name, was):
            return
        twin = next((c for c in colls if c["key"] != key and same_name(c["name"], name)), None)
        if twin:
            raise Problem(f"Another collection is already called {twin['name']!r} ({twin['key']}). Change the "
                          "words so the two names differ.")
        known = {c["key"] for c in colls}
        left = next((k for k, st in self.read_state().items() if k not in known and isinstance(st, dict)
                     and st.get("id") and same_name(st.get("name") or "", name)), None)
        if left:
            raise Problem(f"A collection you removed here may still be on your server as {name!r}. Delete it first "
                          f"(./run.sh remove --only {left}), or use another name.")

    def write_custom(self, custom, key=None, was=None):
        """Save custom-collections.yml, but only if the catalogue still loads with it and, for a collection that is new
        or has new words (`key`, called `was` before), its name is free (see check_name)."""
        path = self.cfg.path("custom_collections")
        old = open(path).read() if os.path.exists(path) else None
        text = ("# Collections added in the CineSets dashboard, and lists added to the built-in ones. CineSets reads\n"
                "# this as well as collections.yml, and updates to CineSets never change it. The fields are the same\n"
                "# as in collections.yml; an entry with only key and add_lists adds lists to an existing collection.\n"
                + yaml.safe_dump({"sections": custom["sections"], "collections": custom["collections"]}, sort_keys=False,
                                 allow_unicode=True, width=110))
        config._replace(path, text)
        try:
            colls = catalog.load(self.cfg)
            if key:
                self.check_name(colls, key, was)
        except (SystemExit, Problem) as e:
            if old is None:
                os.remove(path)
            else:
                config._replace(path, old)
            raise Problem(str(e))

    @contextlib.contextmanager
    def reserved_keys(self):
        """The keys a new collection can't have besides the catalogue's: every one CineSets has a record or a setting
        for, since a collection you removed stays on the server under its key and a new one with that key would take it
        over. Held under the run lock, as a run may be making one of them right now."""
        keys = set(self.removed)
        for part in (self.cfg["posters"].get("overrides"), self.cfg["limits"].get("collections"),
                     self.cfg["collections"]["include"], self.cfg["collections"]["exclude"]):
            keys.update(part or ())
        if self.demo:
            yield keys | set(self.state)
            return
        try:
            with self.engine.lock(wait=False):
                yield keys | set(self.read_state()) | set(load_json(os.path.join(self.engine.data, "matches.json"), {}))
        except Busy as e:
            raise Problem(str(e), 409)

    def put_back(self, key):
        """Undo Remove: the collection as it was, with its key, so it is still the one on the server."""
        with self.lock:
            gone = self.removed.get(key)
            if not gone or key in self.catalogue():
                raise Problem("That collection can't be put back any more", 409)
            custom = catalog.read_custom(self.cfg)
            custom["collections"].insert(gone["at"], gone["entry"])
            for group, name in gone["sections"].items():
                custom["sections"].setdefault(group, name)
            self.write_custom(custom, key)
            del self.removed[key]
            self.ids.pop(key, None)
        return {"key": key, "restored": True}

    def ordered(self, key, mine, slugs):
        """`mine` with more lists added: at the end, but a list just taken out goes back between the ones it was between,
        since the lists' order decides which titles fit. When those have been reordered since, it goes at the end."""
        out = list(mine)
        for slug in slugs:
            before = self.removed_lists.pop((key, slug), [])
            kept = [x for x in before if x in out]
            at = len(out)
            if slug in before and kept and kept == [x for x in out if x in kept]:
                later = [x for x in before[before.index(slug) + 1:] if x in out]
                at = out.index(later[0]) if later else out.index(kept[-1]) + 1
            out.insert(at, slug)
        return out

    def reorder(self, key, order, expected):
        """Put a collection's lists in another order, saved straight away. The first ones count most: when there is room
        for fewer titles than the lists have, theirs go in. `expected` is the order the page had, and a change made
        elsewhere since is not overwritten."""
        with self.lock:
            coll = self.coll(key)
            mine = self.movable(coll)
            if not isinstance(order, list) or any(not isinstance(x, str) for x in order) or sorted(order) != sorted(mine) or (
                    expected is not None and expected != mine):
                raise Problem("This collection's lists have changed since the page read them. Reload the page and try "
                              "again.", 409)
            custom = catalog.read_custom(self.cfg)
            if len(order) < 2:
                raise Problem("Choose a collection with two or more lists.")
            own = next((c for c in custom["collections"] if c.get("key") == coll["key"]), None)
            if own is None:
                own = {"key": coll["key"]}
                custom["collections"].append(own)
            own["lists" if coll.get("custom") else "list_order"] = list(order)
            self.write_custom(custom)
            self.ids.pop(coll["key"], None)
            return {"key": coll["key"], "lists": self.coll(coll["key"])["lists"], "message": "Order saved."}

    def add(self, body):
        """A new collection from mdblist lists, more lists for an existing collection, its lists in another order
        ({"key", "order", "expected"}), or one just removed put back ({"restore": key})."""
        if body.get("restore"):
            return self.put_back(str(body["restore"]))
        if body.get("key") and "order" in body:
            return self.reorder(body["key"], body["order"], body.get("expected"))
        with self.lock:
            colls = self.catalogue()
            custom = catalog.read_custom(self.cfg)
            if body.get("key"):
                coll = colls.get(str(body["key"]))
                if not coll:
                    raise Problem(f"There is no collection called {body['key']!r}", 404)
                if coll.get("titles"):
                    raise Problem("That collection is a fixed list of titles, so lists can't be added to it")
                slugs = [s for s in self._slugs(body.get("lists")) if s not in coll["lists"]]
                if not slugs:
                    raise Problem("That collection already uses those lists")
                own = next((c for c in custom["collections"] if c.get("key") == coll["key"]), None)
                if own is None:
                    own = {"key": coll["key"]}
                    custom["collections"].append(own)
                field = "lists" if coll.get("custom") else "add_lists"
                own[field] = self.ordered(coll["key"], own.get(field) or [], slugs)
                self.write_custom(custom)
                self.ids.pop(coll["key"], None)
                return {"key": coll["key"], "lists": self.coll(coll["key"])["lists"]}
            new = body.get("collection") if isinstance(body.get("collection"), dict) else {}
            title = str(new.get("title") or "").strip()
            subtitle = str(new.get("subtitle") or "").strip() or None
            if not 1 <= len(title) <= 60 or title.count("\n") > 1 or (subtitle and len(subtitle) > 40):
                raise Problem("Give the collection a title of up to 60 characters (two lines at most) and a subtitle of "
                              "up to 40")
            if new.get("type") not in ("movie", "show"):
                raise Problem("type must be movie or show")
            try:
                accent = new.get("accent") or "blue"
                posters.check_accent(accent, "accent")
            except SystemExit as e:
                raise Problem(str(e))
            limit = new.get("limit", 150)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
                raise Problem("limit must be a whole number from 1 to 500")
            words = lambda text: "-".join(re.findall(r"[a-z0-9]+", text.lower()))[:40].strip("-")
            group = str(new.get("section") or "")
            if group not in {c["group"] for c in colls.values()}:
                name = str(new.get("section_name") or "").strip()
                if not 1 <= len(name) <= 40 or not words(name):
                    raise Problem("Pick a section, or name a new one (up to 40 characters)")
                group = words(name)
                custom["sections"][group] = name
            stem = ("m-" if new["type"] == "movie" else "s-") + (words(f"{title} {subtitle or ''}") or "list")
            entry = {"key": stem, "group": group, "type": new["type"], "title": title}
            if subtitle:
                entry["subtitle"] = subtitle
            entry.update({"accent": accent, "lists": self._slugs(new.get("lists")), "limit": limit})
            with self.reserved_keys() as reserved:
                n = 2
                while entry["key"] in colls or entry["key"] in reserved:
                    entry["key"], n = f"{stem}-{n}", n + 1
                custom["collections"].append(entry)
                self.write_custom(custom, entry["key"])
            return {"key": entry["key"], "collection": entry}

    def remove_custom(self, body):
        """Take out a collection you added, or a list you added; the built-in ones stay as they are."""
        key, slug = str(body.get("key") or ""), body.get("list")
        with self.lock:
            custom = catalog.read_custom(self.cfg)
            own = next((c for c in custom["collections"] if c.get("key") == key), None)
            if not own:
                raise Problem("Only collections and lists you added can be removed here", 400)
            if slug is None:
                if not self.catalogue().get(key, {}).get("custom"):
                    raise Problem("Only collections you added can be removed here", 400)
                at = custom["collections"].index(own)
                gone = {"entry": own, "at": at, "sections": {k: v for k, v in custom["sections"].items() if k == own["group"]}}
                del custom["collections"][at]
                note = ("Removed. If CineSets already made it on your server, it stays there until you delete it "
                        "(./run.sh remove --unpicked).")
            else:
                field = "add_lists" if "add_lists" in own else "lists"
                if slug not in (own.get(field) or []):
                    raise Problem("That list was not added by you, so it stays", 400)
                was = own[field]
                own[field] = [x for x in was if x != slug]
                if field == "lists" and not own[field]:
                    raise Problem("A collection needs at least one list; remove the collection instead")
                if field == "add_lists" and not own[field]:
                    del own[field]
                    if set(own) == {"key"}:
                        custom["collections"].remove(own)
                note = "Removed the list."
            self.write_custom(custom)
            self.ids.pop(key, None)
            if slug is None:
                self.removed[key] = gone
            else:
                self.removed_lists[(key, slug)] = was
        return {"removed": True, "message": note}

    # ------------------------------------------------------------ dry run and apply
    @contextlib.contextmanager
    def review_engine(self):
        if self.demo:
            raise Problem("Connect a media library first.")
        with self.lock:
            self.require_index()
            engine = Engine(self.cfg, connect(self.cfg) if self.connects else self.engine.srv)
            engine.patient = False
            with self.locked_engine(engine):
                yield engine

    @contextlib.contextmanager
    def locked_engine(self, engine):
        try:
            with engine.lock(wait=False):
                yield engine
        except WrongServer:
            if not load_json(engine.server_file, None):
                raise Problem("This older ownership record needs confirmation. Check the server address and IDs, "
                              "then run ./run.sh plan for adopt --only or recovery steps.", 409)
            raise Problem("These collections belong to another server. Check the address or use a separate data "
                          "folder before continuing.", 409)
        except (Busy, ValueError) as error:
            raise Problem(str(error), 409)
        except (RuntimeError, OSError, SystemExit):
            raise Problem("Could not verify the library or server. Check setup and try again.", 409)

    def review_changes(self, body):
        from . import review
        with self.review_engine() as engine:
            picked = catalog.picked(self.cfg, list(self.catalogue().values()), quiet=True)
            selected = {c["key"]: c for c in picked}
            keys = body.get("keys", list(selected))
            if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in selected for k in keys):
                raise Problem("Pick and save the collections you want to review first.")
            token = body.get("review")
            if token is None:
                token = secrets.token_hex(16)
                self.pending_review = {"token": token, "rows": {}, "keys": list(dict.fromkeys(keys))}
            pending = self.pending_review
            if not pending or token != pending["token"] or keys != pending["keys"]:
                raise Problem("The selection changed. Start a new review.", 409)
            batch = keys[:review.BATCH]
            result, proof = review.batch(engine, [selected[k] for k in batch])
            if "settings" in pending and any(proof[k] != pending[k] for k in ("settings", "built")):
                raise Problem("The settings or index changed. Start a new review.", 409)
            pending.update(settings=proof["settings"], built=proof["built"], keys=keys[len(batch):])
            pending["rows"].update(proof["rows"])
            if not result.listed:
                pending["rows"].clear()
            return {"review": token, "rows": list(result.rows.values()), "verified": result.listed,
                    "remaining": pending["keys"] if result.listed else [], "summary": result.summary(),
                    "server": self.address, "libraries": [x["name"] for x in self.cfg["libraries"]],
                    "version": config.file_version(self.cfg_path), "built": proof["built"]}

    def match_details(self, body):
        from . import matches
        with self.review_engine() as engine:
            coll = self.coll(body.get("key"))
            key = coll["key"]
            index = engine.get_index(strict=True)
            if "search" in body:
                query = str(body["search"]).strip().casefold()
                found = []
                for iid, item in index["items"].items():
                    if query and item.get("k") == coll["kind"] and query in (item.get("n") or "").casefold():
                        found.append({"id": iid, "title": matches.title(index, iid)})
                        if len(found) >= 25:
                            break
                return {"results": found}
            if "action" in body:
                matches.change(engine.data, key, body["action"], body.get("item"), index, coll["kind"])
                self.ids.pop(key, None)
                self.pending_review = None
            detail = {}
            ids, _, _ = engine.resolve(coll, index, explain=detail)
            return dict(detail, need=max(1, engine.minimum(coll, self.cfg["defaults"]["min_items"])),
                        sources=activity.sources(engine.data, coll, self.cfg),
                        members=[matches.title(index, i) for i in ids])

    def run_history(self):
        if self.demo:
            raise Problem("Connect a media library first.")
        self.check_connection()
        try:
            verify = any(s.get("server_id") for s in activity.snapshots(self.engine.data))
            identity = self.engine.server_now() if verify else {}
        except (RuntimeError, OSError):
            identity = {}  # History remains readable offline. Restore needs a verified server.
        return activity.report(self.cfg, identity)

    def restore(self, body):
        from . import review
        if self.demo:
            raise Problem("Connect a media library first.")
        # Keep the run lock for every server operation, without blocking unrelated settings edits.
        with self.lock:
            self.require_index()
            coll = copy.deepcopy(self.coll(body.get("key")))
            cfg = copy.deepcopy(self.cfg)
            engine = Engine(cfg, connect(cfg) if self.connects else self.engine.srv)
            engine.patient = False
            self.pending_review = None
        with self.locked_engine(engine):
            return review.restore(engine, coll, body.get("token"), body.get("confirm") is True, body.get("revision"))

    def setup_report(self):
        from . import doctor
        if self.demo:
            raise Problem("Connect a media library first.")
        self.check_connection()
        return {"checks": doctor.report(self.cfg, self.engine.srv)}

    def run_command(self, command):
        return [sys.executable, "-m", "cinesets", command, "--config", self.cfg_path]

    def start_run(self, body):
        command = body.get("command")
        if command not in ("plan", "apply"):
            raise Problem("command must be plan or apply")
        if self.demo:
            raise Problem("Demo mode can't change a server")
        with self.lock:
            if self.run_state["running"]:
                raise Problem("A run is already going", 409)
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            self.require_index()
            argv = self.run_command(command)
            if "review" in body or "keys" in body:
                pending, keys = self.pending_review, body.get("keys")
                if (command != "apply" or not pending or body.get("review") != pending["token"]
                        or not isinstance(keys, list) or not keys
                        or not all(isinstance(k, str) and k in pending["rows"] for k in keys)
                        or activity.digest(self.cfg) != pending["settings"]):
                    raise Problem("Review the saved selection again before applying.", 409)
                proof = dict(pending, rows={k: pending["rows"][k] for k in keys})
                proof["files"] = activity.revisions(self.cfg_path, self.cfg)
                path = os.path.join(self.work, "approved.json")
                save_json(path, proof)
                env["CINESETS_REVIEW"] = path
                argv += ["--only", ",".join(proof["rows"])]
                self.pending_review = None
            proc = subprocess.Popen(argv, cwd=config.ROOT, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)
            with self.run_lock:
                self.run_state.update(running=True, command=command, exit=None, id=secrets.token_hex(6), total=0,
                                      problems=0, summary=None, stopped=None)
                self.run_state["lines"].clear()
        threading.Thread(target=self._follow, args=(proc,), daemon=True).start()
        return {"started": True}

    def _follow(self, proc):
        """Keep the run's last 500 lines, count them all, and note what the run says about how it went: lines
        starting with !! are problems, and it ends with a Summary line (and Stopped early: why, if it did)."""
        for line in proc.stdout:
            line = line.rstrip("\n")
            text = line.strip()
            with self.run_lock:
                st = self.run_state
                st["lines"].append(line)
                st["total"] += 1
                if text.startswith("!! "):
                    st["problems"] += 1
                elif text.startswith("Summary:"):
                    st["summary"] = text[len("Summary:"):].strip()
                elif text.startswith("Stopped early:"):
                    st["stopped"] = text[len("Stopped early:"):].strip()
        code = proc.wait()
        with self.run_lock:
            self.run_state.update(running=False, exit=code)

    def run_status(self, q=None):
        """The run and its output. With ?since=N (the lines the page has already), only the lines after those, with
        the run's id, how many lines it has written, how many were problems and its summary, so the log keeps
        growing past the 500 lines kept here and the page can tell a new run, or a restarted dashboard, from its own.
        Lines that were no longer kept are counted in `skipped`."""
        with self.run_lock:
            st = self.run_state
            out = {"running": st["running"], "command": st["command"], "lines": list(st["lines"]), "exit": st["exit"]}
            more = {"run": st["id"], "total": st["total"], "problems": st["problems"], "summary": st["summary"],
                    "stopped": st["stopped"]}
        if (q or {}).get("since") is None:
            return out
        try:
            since = max(0, int(q["since"]))
        except ValueError:
            raise Problem("since must be a whole number")
        first = more["total"] - len(out["lines"])  # the number of the oldest line still kept
        start = min(max(since, first), more["total"])
        return {**out, **more, "lines": out["lines"][start - first:], "skipped": start - min(since, start)}


ROUTES = {
    ("POST", "/api/library"): lambda app, q, body: app.refresh_library(body),
    ("POST", "/api/review"): lambda app, q, body: app.review_changes(body),
    ("POST", "/api/matches"): lambda app, q, body: app.match_details(body),
    ("GET", "/api/history"): lambda app, q, body: app.run_history(),
    ("GET", "/api/check"): lambda app, q, body: app.setup_report(),
    ("POST", "/api/restore"): lambda app, q, body: app.restore(body),
    ("GET", "/api/info"): lambda app, q, body: app.info(),
    ("GET", "/api/settings"): lambda app, q, body: app.settings(),
    ("GET", "/api/collections"): lambda app, q, body: app.collections(),
    ("GET", "/api/artwork"): lambda app, q, body: app.artwork(q),
    ("GET", "/api/thumb"): lambda app, q, body: ("image/jpeg", app.thumb(q)),
    ("GET", "/api/run"): lambda app, q, body: app.run_status(q),
    ("GET", "/api/font"): lambda app, q, body: app.font(),
    ("POST", "/api/preview"): lambda app, q, body: app.preview(body),
    ("POST", "/api/artwork"): lambda app, q, body: app.choose(body),
    ("POST", "/api/save"): lambda app, q, body: app.save(body),
    ("POST", "/api/run"): lambda app, q, body: app.start_run(body),
    ("POST", "/api/lists/check"): lambda app, q, body: app.check_list(body),
    ("POST", "/api/lists/add"): lambda app, q, body: app.add(body),
    ("POST", "/api/lists/remove"): lambda app, q, body: app.remove_custom(body),
    ("POST", "/api/text"): lambda app, q, body: app.set_text(body),
    ("POST", "/api/tmdb"): lambda app, q, body: app.set_tmdb(body),
}


OPEN = {("GET", "/api/session"), ("POST", "/api/login"), ("POST", "/api/logout")}
# a request carrying any of these was passed on by a proxy, Cloudflare or Tailscale, not sent straight from here
PROXIED = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Via",
           "Tailscale-User-Login", "CF-Connecting-IP", "True-Client-IP")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CineSets"
    sys_version = ""
    timeout = 30  # a connection that sends nothing for this long is dropped
    body_seconds = 30  # and a request body has this long to arrive in full, however slowly it trickles in
    drain_seconds = 5  # a body turned down unread is dropped for up to this long, so the browser still gets the answer
    login_most = 4096  # sign-in and sign-out bodies hold a key or a password, nothing more
    header_seconds = 15  # the request line and headers have this long to arrive in full

    def handle_one_request(self):
        # timeout counts the wait for each piece, so a client sending a byte every few seconds could hold a connection
        # (and a thread) for days before signing in; the request line and headers must all be in within
        # header_seconds, or the connection is closed
        self.too_slow = threading.Timer(self.header_seconds, self.hang_up)
        self.too_slow.daemon = True
        self.too_slow.start()
        try:
            super().handle_one_request()
        finally:
            self.too_slow.cancel()

    def parse_request(self):
        try:
            return super().parse_request()  # reads the headers
        finally:
            self.too_slow.cancel()

    def hang_up(self):
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def log_message(self, fmt, *args):  # quiet: the terminal shows only the link and problems
        pass

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    @contextlib.contextmanager
    def slot(self):
        """One of the BUSY_LIMIT places for work. Taken only once a request has its body and, where it needs one, its
        session, so slow uploads and people who haven't signed in can't hold them all."""
        if not self.server.slots.acquire(blocking=False):
            raise Problem("The dashboard is busy. Try again.", 503)
        try:
            yield
        finally:
            self.server.slots.release()

    def from_here(self):
        """A browser on this same machine, not something passed on by a proxy, and not a lookalike name."""
        return host_name(self.headers.get("Host")) in LOCAL and not any(self.headers.get(h) for h in PROXIED)

    def known_name(self):
        """The Host header is this machine's own name, an IP address (no other site can point its name at one) or a
        name in web: hosts."""
        name = host_name(self.headers.get("Host")).lower().rstrip(".")
        return name in LOCAL or name in self.server.hosts or is_address(name)

    def https(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def route(self, method):
        url = urlparse(self.path)
        self.cookie_out, self.body_read = None, False
        try:
            if self.server.local_only and not self.from_here():
                raise Problem("Sign-in is turned off, so this dashboard only answers a browser on the machine it runs on "
                              "(or an SSH tunnel to it).", 403)
            if self.server.hosts and not self.known_name():
                raise Problem("This dashboard doesn't answer to that name. If it's yours, add it to web: hosts in "
                              "config.yml.", 403)
            if method == "GET" and url.path in FILES:
                name, kind = FILES[url.path]
                with self.slot(), open(os.path.join(STATIC, name), "rb") as f:
                    data = f.read()
                return self.send(200, kind, data)
            if (method, url.path) not in ROUTES and (method, url.path) not in OPEN:
                raise Problem("Not found", 404)
            if self.headers.get("X-CineSets") != "1":  # other web sites can't add this header to a request
                raise Problem("Requests must come from the CineSets dashboard page", 403)
            if (method, url.path) in OPEN:
                body = self.read_json(self.login_most) if method == "POST" else {}
                with self.slot():
                    result = self.session(url.path, body)
                return self.send_json(result)
            if not self.signed_in():  # before reading the body, so nobody signed out can make it wait for one
                raise Problem("Sign in first", 401)
            body = self.read_json() if method == "POST" else {}
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            writing = url.path == "/api/restore" and body.get("confirm") is True
            with self.slot(), self.server.restore_slot(writing):
                result = ROUTES[(method, url.path)](self.server.app, q, body)
            if isinstance(result, tuple):
                return self.send(200, result[0], result[1])
            self.send_json(result)
        except Problem as e:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.send(e.status, "application/json", json.dumps({"error": str(e)}).encode())
                self.discard()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self.send(500, "application/json", json.dumps({"error": "Something went wrong: see the terminal"}).encode())

    def cookie_in(self):
        value = None
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, v = part.strip().partition("=")
            if name == COOKIE:
                value = v
        return value

    def signed_in(self):
        if self.server.gate is None:  # demo mode
            return True
        return self.server.gate.valid(self.cookie_in())

    def session(self, path, body):
        gate = self.server.gate
        if path == "/api/login" and gate:
            if self.server.public and not self.https():
                raise Problem("This dashboard only takes sign-ins over HTTPS. Open it at its https:// address.", 403)
            gate.login(body.get("key"), self.client_address[0])
            self.cookie_out = (gate.cookie(), SESSION_DAYS * 86400)
            return {"signed_in": True}
        if path == "/api/logout" and gate:
            gate.logout(self.cookie_in())
            self.cookie_out = ("", 0)
            return {"signed_in": False}
        return {"signed_in": self.signed_in(), "demo": self.server.app.demo, "sign_in": gate is not None,
                "password": bool(gate and gate.current().get("password"))}

    def read_json(self, most=MAX_BODY):
        self.body_read = True  # now or never: a body too big or too slow isn't waited for afterwards
        size = self.body_size()
        if size > most:
            raise Problem("That request is too big", 413)
        try:
            body = json.loads(b"".join(self.receive(size, self.body_seconds)) or b"{}")
        except ValueError:
            raise Problem("That request is not JSON")
        if not isinstance(body, dict):
            raise Problem("That request is not a JSON object")
        return body

    def body_size(self):
        """Content-Length, as a plain whole number. A negative one is refused too: reading -1 bytes would wait for the
        connection to close."""
        size = (self.headers.get("Content-Length") or "0").strip()
        if not (size.isascii() and size.isdigit()) or len(size) > 12:
            raise Problem("Bad request")
        return int(size)

    def receive(self, size, seconds):
        """The body's next `size` bytes, a piece at a time, all within `seconds`. The connection's own timeout only
        counts the wait for each piece, so a byte every few seconds would otherwise keep going as long as it liked."""
        deadline = time.monotonic() + seconds
        try:
            while size > 0:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise Problem("That request took too long to arrive", 408)
                self.connection.settimeout(wait)
                piece = self.rfile.read1(min(size, 1 << 16))
                if not piece:
                    raise Problem("That request ended early")
                size -= len(piece)
                yield piece
        except socket.timeout:
            raise Problem("That request took too long to arrive", 408)
        finally:
            self.connection.settimeout(self.timeout)

    def discard(self):
        """After turning down a request without reading its body, read the body and drop it, for a few seconds at most,
        so the browser gets the answer rather than a connection reset halfway through sending."""
        self.close_connection = True
        if self.command != "POST" or self.body_read:
            return
        self.body_read = True
        with contextlib.suppress(Problem, OSError):
            size = self.body_size()
            if size <= MAX_BODY:
                for _ in self.receive(size, self.drain_seconds):
                    pass

    def send_json(self, result):
        self.send(200, "application/json", json.dumps(result).encode())

    def send(self, status, kind, data):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if self.server.public and self.https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        if getattr(self, "cookie_out", None):
            value, age = self.cookie_out
            # no Path: the browser scopes the cookie to the API folder, under whatever path a proxy serves the page
            secure = "; Secure" if self.https() else ""
            self.send_header("Set-Cookie", f"{COOKIE}={value}; Max-Age={age}; HttpOnly; SameSite=Strict{secure}")
        self.end_headers()
        self.wfile.write(data)


def host_name(value):
    """The name in a Host header, without its port or the brackets around an IPv6 address."""
    value = value or ""
    return value[1:].split("]")[0] if value.startswith("[") else value.rsplit(":", 1)[0]


def is_address(name):
    """An IP address rather than a name."""
    for family in (socket.AF_INET, socket.AF_INET6):
        with contextlib.suppress(OSError, ValueError):
            socket.inet_pton(family, name)
            return True
    return False


def check_hosts(raw):
    """`hosts` in config.yml's `web` (optional): more names the dashboard answers to, like [cinesets.example.com].
    Set, it turns away every other name except this machine's own and IP addresses, so a site that points its own
    name at this machine (DNS rebinding) gets nowhere. Not set, any name is answered."""
    names = [raw] if isinstance(raw, str) else raw
    if names is None:
        return []
    if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
        raise SystemExit(f"config.yml web: hosts must be a list of names like [cinesets.example.com], not {raw!r}")
    names = [n.strip().lower() for n in names]
    return [(n.rsplit(":", 1)[0] if n.count(":") == 1 else n).rstrip(".") for n in names]  # no port needed


class DashboardServer(http.server.ThreadingHTTPServer):
    """One thread per connection, as many as CONNECTIONS_MOST at once: a connection beyond that is closed straight
    away, so a flood of connections can't use up the process's open files and lock everyone out."""
    daemon_threads = True

    def __init__(self, *args, **kw):
        self.open_connections = set()
        self.closing = False
        self.restoring = 0
        self.drained = threading.Condition()
        super().__init__(*args, **kw)

    @contextlib.contextmanager
    def restore_slot(self, writing):
        if not writing:
            yield
            return
        with self.drained:
            if self.closing:
                raise Problem("The dashboard is stopping. Preview the restore again after restarting.", 503)
            self.restoring += 1
        try:
            yield
        finally:
            with self.drained:
                self.restoring -= 1
                self.drained.notify_all()

    def verify_request(self, request, client_address):
        with self.drained:
            if len(self.open_connections) >= CONNECTIONS_MOST:
                return False
            self.open_connections.add(request)
            return True

    def shutdown_request(self, request):
        # socketserver calls this after a refusal, a failed thread start or a finished request.
        try:
            super().shutdown_request(request)
        finally:
            with self.drained:
                self.open_connections.discard(request)
                if not self.open_connections:
                    self.drained.notify_all()

    def server_close(self):
        super().server_close()
        # Wake idle readers and let workers finish starting their header timers before Python exits.
        # A slow server call must not hold up shutdown indefinitely.
        with self.drained:
            self.closing = True
            for request in self.open_connections:
                with contextlib.suppress(OSError):
                    request.shutdown(socket.SHUT_RD)
            # Leave time for a confirmed Restore to finish, without extending the wait for idle clients.
            self.drained.wait_for(lambda: not self.restoring, timeout=8)
            self.drained.wait_for(lambda: not self.open_connections, timeout=1)


def make_server(app, host="127.0.0.1", port=8095, sign_in=True, public=False, hosts=None):
    """sign_in=False is allowed only on this machine's own address, and then only a browser on this machine is
    answered, or an SSH tunnel to it (which looks the same, and needs a login to the machine); nothing passed on by a
    proxy or Tailscale. public=True accepts sign-ins only over HTTPS. hosts (with sign-in on) lists the only names,
    besides this machine's own and IP addresses, that it answers to."""
    if not sign_in and not app.demo and host not in LOCAL:
        raise SystemExit("Sign-in can only be turned off when the dashboard listens on this machine only "
                         "(host 127.0.0.1). For other computers, keep sign-in on.")
    if public and not sign_in:
        raise SystemExit("A public dashboard needs sign-in: set web: sign_in: true.")
    httpd = DashboardServer((host, port), Handler)
    httpd.app, httpd.slots, httpd.public = app, threading.BoundedSemaphore(BUSY_LIMIT), public
    httpd.gate = Gate(access_file(app.cfg)) if sign_in and not app.demo else None
    httpd.local_only = not sign_in and not app.demo
    httpd.hosts = set(hosts or ()) if httpd.gate else set()
    return httpd


def link(cfg, host="127.0.0.1", port=8095):
    """The sign-in link. The key is in the part after #, which browsers never send to a server or proxy."""
    return f"http://{_address(host)}:{port}/#key={read_access(access_file(cfg))['key']}"


def _address(host):
    """The address to show in the link."""
    if host not in ("0.0.0.0", ""):
        return host
    if os.path.exists("/.dockerenv"):
        return "localhost"
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # picks the outgoing interface; nothing is sent
        return s.getsockname()[0]
    return "localhost"


def serve(cfg_path=None, host=None, port=None, demo=False, sign_in=None, public=None):
    """Run the dashboard. Anything not given comes from `web` in config.yml."""
    web = config.DEFAULTS["web"] if demo else config.load(cfg_path)["web"]
    host, port = host or web["host"], port or web["port"]
    sign_in = web["sign_in"] if sign_in is None else sign_in
    public = web["public"] if public is None else public
    hosts = check_hosts(web.get("hosts"))
    print("Demo mode: made-up artwork, no server, no sign-in, nothing saved." if demo else
          "Reading your settings and library...")
    stopping = False

    def stop(signum, frame):
        # A signal can arrive midway through handing the socket to a worker. Interrupting that handoff
        # makes socketserver close the socket while the worker is still using it.
        nonlocal stopping
        stopping = True

    app = Dashboard(cfg_path, demo)
    with contextlib.ExitStack() as cleanup:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, stop)
            if previous is not None:
                cleanup.callback(signal.signal, sig, previous)
        cleanup.callback(app.close)
        try:
            httpd = make_server(app, host, port, sign_in, public, hosts)
        except OSError as e:
            raise SystemExit(f"Could not start the dashboard on {host}:{port} ({e.strerror or e}). Try another --port.")
        cleanup.callback(httpd.server_close)
        _announce(app, host, port, sign_in, public)
        httpd.timeout = 0.2  # check for a stop even when no one is connecting
        while not stopping:
            httpd.handle_request()
    print("\nDashboard stopped.")


def _announce(app, host, port, sign_in, public):
    demo = app.demo
    address = f"http://{_address(host)}:{port}/"
    if demo or not sign_in:
        print(f"\nCineSets dashboard{' (demo)' if demo else ''}: {address}\n")
        if not sign_in and not demo:
            print("Sign-in is off: it answers only this machine (an SSH tunnel from your own computer counts), never a "
                  "proxy or Tailscale.")
    elif sys.stdout.isatty():
        print(f"\nCineSets dashboard: {link(app.cfg, host, port)}\n")
        print("That link signs you in. Keep it private: anyone with it can change your CineSets settings.")
    else:  # a service or container log, which people paste into bug reports: no key in it
        print(f"\nCineSets dashboard: {address}\nTo get the sign-in link, run: cinesets web --link "
              "(on Docker: docker compose run --rm cinesets web --link)\n")
    if public:
        print("Public mode: sign-ins are taken only over HTTPS, through your reverse proxy.")
        if host not in LOCAL:  # fine for Docker's service, which listens on 0.0.0.0 but is published on 127.0.0.1
            print(f"Warning: it listens on {host}, not just this machine. Public mode believes the X-Forwarded-Proto "
                  "header from whoever connects, and anyone who reaches this port directly can send it, so make sure "
                  "only your proxy can (on Docker, publish the port on 127.0.0.1 only).")
    elif host not in LOCAL:
        print("It is open to other computers. Use it over Tailscale or a reverse proxy with HTTPS, not straight from "
              "the internet (see docs/dashboard.md).")
    print("Press Ctrl+C to stop it.")
    sys.stdout.flush()


def manage(cfg_path, what, host=None, port=None):
    """cinesets web --link | --new-key | --set-password"""
    cfg = config.load(cfg_path)
    host, port = host or cfg["web"]["host"], port or cfg["web"]["port"]
    path = access_file(cfg)
    if what == "new-key":
        new_key(path)
        print("Made a new access key; everyone is signed out. The new sign-in link:")
    elif what == "set-password":
        if not sys.stdin.isatty():
            raise SystemExit("Setting a password asks for it, so run this in a terminal.")
        first = getpass.getpass(f"New dashboard password (at least {PASSWORD_MIN} characters; leave it empty to remove "
                                "the password; typing is hidden): ")
        if getpass.getpass("Once more: ") != first:
            raise SystemExit("Those didn't match; nothing changed.")
        set_password(path, first)
        print("Password set, and everyone is signed out. Sign in with it, or with the link below." if first else
              "Password removed, and everyone is signed out. Sign in with the link below.")
    print(link(cfg, host, port))
    if host in LOCAL:
        print("If you reach the dashboard another way (Tailscale, a proxy, another computer), use that address with "
              "the same #key=... on the end.")
