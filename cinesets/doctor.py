# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""The setup check behind `cinesets check` and the dashboard: what is configured, what looks wrong and which setting
fixes it. It only reads, and nothing it returns holds an API key, the server's address or a path on this machine, so a
report can be shared. Library names, collection keys and public list names are in it."""
import os
import time
from urllib.parse import urlparse

import requests
import yaml

from . import __version__, catalog, config, servers, tmdb
from .engine import INDEX_MAX_AGE, Engine
from .store import load_json, save_json

OK, WARNING, ERROR = "ok", "warning", "error"
SCHEDULER = "scheduler.json"  # in data/: the version and environment the scheduler last started with
KINDS = {"movie": "movies", "show": "TV"}


def environment():
    """What two containers of one install should agree on, and nothing secret: whether a key is set, never the key."""
    return {"version": __version__, "zone": list(time.tzname), "offset": time.timezone,
            "api_key_env": bool(os.environ.get("CINESETS_API_KEY")),
            "tmdb_env": bool(os.environ.get("CINESETS_TMDB_API_KEY", "").strip())}


def note_scheduler(cfg):
    """Keep the scheduler's environment for the check to compare with, as the dashboard can run in a container of its
    own. The schedule goes on without it."""
    try:
        save_json(os.path.join(cfg.path("data_dir"), SCHEDULER), {"at": time.time(), **environment()})
    except OSError as e:
        print(f"Note: couldn't save the scheduler's details for `cinesets check` ({e.strerror})")


def report(cfg, server=None):
    """[{"name", "status": "ok", "warning" or "error", "detail"}] for the settings in `cfg`. With `server` (from
    servers.connect) its libraries are read too; without it nothing goes over the network."""
    rows = []
    checks = [("Version", version), ("Server", target)]
    if server is not None:
        checks.append(("Connection", lambda cfg: connection(cfg, server)))
    checks.append(("Ownership", lambda cfg: ownership(cfg, server)))
    checks += [("Libraries", libraries), ("Collections", collections), ("Schedule", schedule),
               ("Scheduled runs", runs), ("Time zone", zone), ("Scheduler and dashboard", services),
               ("Library index", index), ("Lists", sources), ("TMDB", franchises), ("Data folder", data)]
    for name, check in checks:
        try:
            found = check(cfg)
        except Exception as e:  # one check that breaks must not take the others with it; its text could hold a path
            found = (WARNING, f"This couldn't be checked ({type(e).__name__})")
        if found:
            rows.append({"name": name, "status": found[0], "detail": found[1]})
    return rows


def _names(items, most=8):
    items = [str(x) for x in items]
    return ", ".join(items[:most]) + (f" and {len(items) - most} more" if len(items) > most else "")


def _count(n, what):
    return f"{n} {what}{'' if n == 1 else 's'}"


def _ago(at):
    hours = max(0, time.time() - at) / 3600
    return "less than an hour ago" if hours < 1 else f"{hours:.0f} h ago" if hours < 48 else f"{hours / 24:.0f} days ago"


def _is_time(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def version(cfg):
    return OK, f"CineSets {__version__}"


def target(cfg):
    settings = cfg["server"]
    name = servers.names()[settings["type"]]
    if not settings["api_key"]:
        return ERROR, f"{name}, without an API key. Set server.api_key in config.yml, or CINESETS_API_KEY"
    here = [v for v in ("CINESETS_SERVER", "CINESETS_URL", "CINESETS_API_KEY") if os.environ.get(v)]
    detail = name + (f". From the environment, not config.yml: {', '.join(here)}" if here else "")
    if urlparse(settings["url"]).hostname in ("127.0.0.1", "localhost", "::1") and os.path.exists("/.dockerenv"):
        return WARNING, (f"{detail}. server.url is this container itself. Unless it shares your server's network, use "
                         "the server's LAN address")
    return OK, detail


def connection(cfg, server):
    try:
        found = server.library_folders()
        server.admin_user()
    except requests.RequestException as e:
        return ERROR, f"The server didn't answer ({type(e).__name__}). Check server.url and that the server is running"
    except servers.ServerError as e:
        if e.status in (401, 403):
            return ERROR, (f"The server turned the API key down (HTTP {e.status}). Check server.api_key, and that an "
                           "administrator made it")
        if e.status:
            return ERROR, f"The server answered with an error (HTTP {e.status}). Check server.type and server.url"
        return ERROR, "The server couldn't be read. Check server.type, server.url, server.api_key and server.verify"
    missing = [lib.get("name") for lib in cfg["libraries"] if lib.get("name") not in found]
    if missing:
        return ERROR, (f"Connected, but the server has no library called {_names(missing)}. It has {_names(sorted(found), 20)}. "
                       "Names under libraries must match exactly")
    return OK, "Connected, and the server has every library you selected"


def ownership(cfg, server):
    folder = cfg.path("data_dir")
    try:
        mine = Engine.server_records(load_json(os.path.join(folder, "state.json"), {}))
        if not mine:
            return None
        bound = load_json(os.path.join(folder, "server.json"), None)
    except (SystemExit, AttributeError, TypeError):
        return ERROR, "Cannot read the ownership records. Check the data folder and its backup"
    if not isinstance(bound, dict) or not bound:
        return ERROR, ("Writes paused. Run plan to check the recorded IDs and confirm this server. "
                       "Use a separate data folder for each server")
    now = {k: cfg["server"][k] for k in ("type", "url")}
    if server is None:
        return WARNING, "Connect to verify the recorded server before applying changes"
    now["id"] = server.identity()
    if not Engine.same_server(bound, now):
        return ERROR, "Ownership records belong to another server. Check the address or use a separate data folder"
    return OK, "The ownership records match the connected server"


def libraries(cfg):
    listed = cfg["libraries"]
    if not listed:
        return ERROR, "None selected. List the ones to use under libraries, or run setup"
    if not all(lib.get("name") for lib in listed):
        return ERROR, "Every entry under libraries needs a name"
    detail = "; ".join(f"{KINDS[kind]}: {' then '.join(str(lib['name']) for lib in listed if lib['type'] == kind)}"
                       for kind in KINDS if any(lib["type"] == kind for lib in listed))
    seen = [(lib["name"], lib["type"]) for lib in listed]
    twice = sorted({str(name) for name, kind in seen if seen.count((name, kind)) > 1})
    if twice:
        return WARNING, f"{detail}. Listed more than once: {_names(twice)}"
    return OK, detail + (". The first one that has a title wins" if len(listed) > 1 else "")


def _catalogue(cfg):
    """(every collection, the picked ones). SystemExit and YAML errors can name the file's path: see collections."""
    colls = catalog.load(cfg)
    return colls, catalog.picked(cfg, colls, quiet=True)


def _readable(cfg):
    try:
        return _catalogue(cfg)
    except (SystemExit, Exception):  # collections() says so
        return None


def collections(cfg):
    try:
        colls, picked = _catalogue(cfg)
    except (SystemExit, OSError, yaml.YAMLError, AttributeError, KeyError, TypeError, ValueError) as e:
        line = getattr(getattr(e, "problem_mark", None), "line", None)
        where = f", near line {line + 1}" if line is not None else ""
        return ERROR, (f"The collections file or your custom collections can't be read{where}. Run `list` where CineSets "
                       "is installed to see what to fix")
    keys, groups, pick = {c["key"] for c in colls}, {c["group"] for c in colls}, cfg["collections"]
    unknown = [] if pick["sections"] == "all" else [g for g in pick["sections"] if g not in groups]
    unknown += [k for k in pick["include"] + pick["exclude"] + list(cfg["limits"]["collections"]) if k not in keys]
    unknown += [g for g in cfg["limits"]["sections"] if g not in groups]
    detail = f"{len(picked)} of {len(colls)} picked"
    if pick["sections"] == "all":
        detail += ", and new ones as CineSets adds them"
    if not picked:
        return WARNING, f"{detail}, so a run has nothing to do. Choose some with `pick` or on the dashboard"
    if unknown:
        return WARNING, (f"{detail}. Not in the collections file, so ignored: {_names(dict.fromkeys(unknown))}. Check "
                         "collections and limits in config.yml")
    kinds = {lib["type"] for lib in cfg["libraries"]}
    without = [c for c in picked if c["kind"] not in kinds]
    if cfg["libraries"] and without:
        return OK, f"{detail}. {len(without)} of them need a library type you haven't selected, so they are skipped"
    return OK, detail


def _scope(job):
    return "every picked collection" if job.get("all") else " and ".join(
        f"{what} {', '.join(config.names_in(job[field]))}" for field, what in (("group", "sections"), ("only", "collections"))
        if job.get(field))


def schedule(cfg):
    try:
        jobs = config.schedule_jobs(cfg)
    except SystemExit as e:
        return ERROR, str(e)
    detail = "; ".join(f"every {float(job['every_hours']):g} h: {_scope(job)}" for job in jobs)
    detail += ("" if "schedule" in cfg else " (the default jobs)") + ". For `cinesets schedule` (Docker); cron has its own"
    known = _readable(cfg) if "schedule" in cfg else None  # the default jobs may name what your own file leaves out
    if known:
        keys, groups = {c["key"] for c in known[0]}, {c["group"] for c in known[0]}
        unknown = [n for job in jobs for field, names in (("only", keys), ("group", groups))
                   for n in config.names_in(job.get(field) or "") if n not in names]
        if unknown:
            return WARNING, f"{detail}. Not in the collections file: {_names(dict.fromkeys(unknown))}"
    return OK, detail


def runs(cfg):
    """How the scheduler's jobs last went, or None if it has never run one."""
    from .cli import job_name  # here, not at the top: cli imports this module
    last = load_json(os.path.join(cfg.path("data_dir"), "schedule.json"), {})
    try:
        jobs = config.schedule_jobs(cfg)
    except SystemExit:
        return None
    records = [last.get(job_name(job)) for job in jobs] if isinstance(last, dict) else []
    records = [r for r in records if isinstance(r, dict) and _is_time(r.get("at"))]
    if not records:
        return None
    when = f"Last job {_ago(max(r['at'] for r in records))}"
    failed = [str(k) for r in records for k in r.get("failed") or []]
    retry = {str(k) for r in records for k in r.get("retry") or []}
    waiting = [k for k in dict.fromkeys(failed) if k in retry]
    stuck = [k for k in dict.fromkeys(failed) if k not in retry]
    parts = []
    if stuck:
        parts.append(f"Need attention: {_names(stuck)} (the log says why)")
    if waiting:
        parts.append(f"Being tried again: {_names(waiting)}")
    if any(not r.get("ok", True) and not r.get("failed") for r in records):
        parts.append("A job stopped early or had a problem (the log says why)")
    return (WARNING, ". ".join([when] + parts)) if parts else (OK, f"{when}, without problems")


def zone(cfg):
    name = time.tzname[time.localtime().tm_isdst > 0]
    detail = f"{name}, now {time.strftime('%Y-%m-%d %H:%M')}. Seasonal collections start and end by this date"
    if not os.environ.get("TZ") and os.path.exists("/.dockerenv"):
        return WARNING, f"{detail}. Set TZ on every CineSets service in docker-compose.yml to use your own time zone"
    return OK, detail


def services(cfg):
    """Whether the scheduler, when it last started, had the version, time zone and keys this process has."""
    then, now = load_json(os.path.join(cfg.path("data_dir"), SCHEDULER), None), environment()
    if not isinstance(then, dict) or not _is_time(then.get("at")):
        return None
    differ = []
    if then.get("version") != now["version"]:
        differ.append(f"the scheduler last ran CineSets {str(then.get('version'))[:20]} and this is {now['version']}: "
                      "use the same image tag for both and restart them")
    if (then.get("zone"), then.get("offset")) != (now["zone"], now["offset"]):
        zones = then.get("zone") if isinstance(then.get("zone"), list) else ["unknown"]
        differ.append(f"the scheduler's time zone was {str(zones[0])[:20]} and this one's is {now['zone'][0]}: set the "
                      "same TZ for both")
    for field, name in (("api_key_env", "CINESETS_API_KEY"), ("tmdb_env", "CINESETS_TMDB_API_KEY")):
        if bool(then.get(field)) != now[field]:
            differ.append(f"{name} is set only for {'this one' if now[field] else 'the scheduler'}: give both the same "
                          "env_file or environment")
    started = f"The scheduler last started {_ago(then['at'])}"
    return (WARNING, f"{started}. " + "; ".join(differ)) if differ else (
        OK, f"{started}, with the same version, time zone and environment as this")


def index(cfg):
    saved = load_json(os.path.join(cfg.path("data_dir"), "index.json"), None)
    if not isinstance(saved, dict) or not _is_time(saved.get("built")):
        return WARNING, "Your libraries haven't been read yet. The first `plan` or `apply` does it, or run `index`"
    detail = f"{_count(len(saved.get('items') or {}), 'title')}, read {_ago(saved['built'])}"
    if time.time() - saved["built"] > INDEX_MAX_AGE:
        detail += ". The next run reads your libraries again"
    return OK, detail


def sources(cfg):
    """When the picked collections' lists were last read, from the copies kept in data/."""
    known = _readable(cfg)
    if not known:
        return None
    slugs = list(dict.fromkeys(slug for c in known[1] for slug in c["lists"]))
    if not slugs:
        return None
    folder, read, failing = os.path.join(cfg.path("data_dir"), "lists"), [], []
    for slug in slugs:
        saved = load_json(os.path.join(folder, slug.replace("/", "@") + ".json"), None)
        if isinstance(saved, dict) and _is_time(saved.get("at")):
            read.append(saved["at"])
            if _is_time(saved.get("failing")):
                failing.append(slug)
    detail = f"{len(read)} of {_count(len(slugs), 'MDBList list')} read so far"
    if read:
        detail += f", the newest copy {_ago(max(read))} and the oldest {_ago(min(read))}"
    if failing:
        return WARNING, f"{detail}. Using a saved copy because the list couldn't be read: {_names(failing)}"
    return OK, detail


def franchises(cfg):
    if not tmdb.key_of(cfg):
        return OK, "No key (optional), so franchises use the lists that come with CineSets"
    detail = "Key set " + ("in the environment" if cfg["tmdb"].get("from_env") else "in config.yml")
    folder, read = os.path.join(cfg.path("data_dir"), "tmdb"), []
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        saved = load_json(os.path.join(folder, name), None) if name.endswith(".json") else None
        if isinstance(saved, dict) and _is_time(saved.get("at")):
            read.append(saved["at"])
    return OK, detail + (f". Last read {_ago(max(read))}" if read else ". Not read yet")


def data(cfg):
    folder = cfg.path("data_dir")
    if not os.path.isdir(folder):
        return OK, "Not made yet. The first run makes it"
    if not os.access(folder, os.W_OK | os.X_OK):
        return ERROR, "This user can't write to the data folder, so runs can't save which collections are CineSets' own"
    return OK, "Can be written to. Keep it: it records which collections are CineSets' own"
