# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Command line:

  cinesets index                          refresh the library index
  cinesets plan    [--only KEYS] [--group GROUPS]   dry run: what each collection would contain
  cinesets posters [--only KEYS] [--group GROUPS] [--reshuffle]   build posters and contact sheets, no server writes
  cinesets apply   [--only KEYS] [--group GROUPS] [--reshuffle]   create or update collections
  cinesets logos   [--force]              download streaming service logos from Wikimedia Commons
  cinesets fonts   [--force]              download the Japanese, Chinese and Korean font now, not when first needed
  cinesets list                           show every section and collection, and which are picked
  cinesets pick                           choose sections or single collections to make (writes config.yml)
  cinesets web     [--host H] [--port P] [--demo]   the dashboard: pick, style and preview in a web page
  cinesets web     --link | --new-key | --set-password   its sign-in link, a new access key, or a password
  cinesets schedule                       run forever on the schedule in config.yml (for Docker)
  cinesets setup                          ask for server details and write config.yml
  cinesets check                          check the settings, server, libraries and schedule; changes nothing
  cinesets adopt   --only KEYS | --all    take over existing collections with CineSets' names (after a reinstall)
  cinesets remove  --only KEYS | --group GROUPS | --unpicked | --all   delete collections CineSets created (one of
                                          these at a time; asks first, --yes to skip)
  cinesets forget  KEY[,KEY]              stop managing collections, leaving them on the server as they are

plan, posters and apply end with a `Summary:` line, and exit with 1 when something failed or the run stopped early.
check exits with 1 when it finds an error. An empty --only or --group is refused rather than read as "everything".
"""
import argparse
import getpass
import json
import os
import re
import signal
import sys
import time
import traceback
from urllib.parse import urlparse

import requests
import yaml

from . import __version__, activity, catalog, config, doctor, fonts, logos, servers, tmdb
from .config import DEFAULT_SCHEDULE, names_in  # noqa: F401
from .engine import Engine
from .servers import ServerError
from .store import load_json, save_json


def select(colls, only=None, group=None, unpicked=(), none_ok=False):
    """Pick collections by key and/or group. Unknown names are reported and skipped (for example the
    Halloween entries after the season); it is an error only if nothing at all matches, unless none_ok (the
    scheduler, for which a job with nothing to do is simply done). `unpicked` are the collections left out under
    `collections` in config.yml, so asking for one says so."""
    picked, skipped = colls, False
    left_out = {c["key"] for c in unpicked}
    for name, value in (("only", only), ("group", group)):
        if value is not None and not names_in(value):  # an unset variable in a script, say: never every collection
            raise SystemExit(f"{name} is empty, so it doesn't say which collections. Leave it out to use every picked "
                             "collection.")
    if only:
        want = set(names_in(only))
        unknown = want - {c["key"] for c in colls}
        if unknown & left_out:
            skipped = True
            print(f"Note: not picked in config.yml (collections), skipped: {', '.join(sorted(unknown & left_out))}")
        if unknown - left_out:
            print(f"Note: not in the collections file, skipped: {', '.join(sorted(unknown - left_out))}")
        picked = [c for c in picked if c["key"] in want]
    if group:
        groups = set(names_in(group))
        unknown = groups - {c["group"] for c in colls}
        if unknown & {c["group"] for c in unpicked}:
            skipped = True
            print(f"Note: nothing picked in config.yml (collections) from group(s) "
                  f"{', '.join(sorted(unknown & {c['group'] for c in unpicked}))}, skipped")
            unknown -= {c["group"] for c in unpicked}
        if unknown:
            print(f"Note: no collections in group(s) {', '.join(sorted(unknown))}, skipped")
        picked = [c for c in picked if c["group"] in groups]
    if (only or group) and not picked and not none_ok:
        raise SystemExit("Nothing to do: none of those are picked in config.yml (collections). See: cinesets list"
                         if skipped else "No collections match. See: cinesets list")
    return picked


def reload(path, cfg, engine):
    """config.yml read again before each scheduled job, so changes (from the dashboard, for example) apply without a
    restart. If it no longer loads, say so and carry on with the settings from before."""
    try:
        fresh = config.load(path)
    except (SystemExit, Exception) as e:  # whatever is wrong with it (bad YAML, say), the job goes on as before
        print(f"!! config.yml has a problem, so this job uses the settings from before: {e}")
        return cfg, engine
    return fresh, Engine(fresh, servers.connect(fresh))


RETRY_AFTER = 3600  # a job that didn't finish is tried again after about an hour, not at its next turn


class Stopped(BaseException):
    """SIGTERM (docker stop, systemctl stop) while the scheduler waits between jobs."""


def job_name(job):
    """A job's name in data/schedule.json: the job itself, so editing the schedule never mixes up the jobs' times."""
    return json.dumps(job, sort_keys=True)


def job_due(job, last, now):
    """Whether a whole job runs now, from its record in data/schedule.json: {"at": when it last ran, "ok": whether
    everything went well}, and after a problem "status" as well: "stopped" (it didn't get to the end, so all of it is
    tried again after an hour) or "partial" (it did, but some collections failed: see job_retry). A job that never ran
    is due straight away."""
    if not isinstance(last, dict) or not isinstance(last.get("at"), (int, float)):
        return True
    every = float(job["every_hours"]) * 3600
    whole = last.get("ok", True) or last.get("status") == "partial"
    return now - last["at"] >= (every if whole else min(RETRY_AFTER, every))


def job_retry(job, last, now):
    """The keys of the collections to try again now, after a run in which only those failed, with something that may
    pass by itself. The wait doubles each time, from an hour, until the job's own next turn."""
    if not isinstance(last, dict) or last.get("status") != "partial" or not last.get("retry"):
        return []
    wait = min(RETRY_AFTER * 2 ** min(int(last.get("tries") or 0), 10), float(job["every_hours"]) * 3600)
    return list(last["retry"]) if now - last.get("tried", 0) >= wait else []


def job_record(started, result, before=None, keys=()):
    """What data/schedule.json keeps about a job that got to its end. `before` is the record of the run whose failed
    collections (`keys`) this run tried again: the job keeps its place in the schedule, and what it left alone."""
    kept = [k for k in (before or {}).get("failed", []) if k not in keys]
    failed = list(dict.fromkeys(kept + list(result.failed_keys)))
    at = before["at"] if before else started
    if result.ok and not failed:
        return {"at": at, "ok": True}
    return {"at": at, "ok": False, "status": "partial", "failed": failed, "retry": list(result.retry_keys),
            "tried": time.time(), "tries": int(before.get("tries") or 0) + 1 if before else 0}


def run_job(job, cfg, engine, keys=None):
    """Run one scheduled job, or only its collections in `keys`. Returns the engine's Result, or None when none of its
    collections are picked in config.yml."""
    colls = catalog.load(cfg)  # re-read each time, so edits apply without a restart
    chosen = catalog.picked(cfg, colls)
    unpicked = [c for c in colls if c not in chosen]
    picked = chosen if job.get("all") else select(chosen, job.get("only"), job.get("group"), unpicked, none_ok=True)
    if keys is not None:
        picked = [c for c in picked if c["key"] in keys]
    engine.scheduled = True
    engine.retrying = keys is not None
    return engine.run("apply", picked, cfg["defaults"]["min_items"]) if picked else None


def note_problems(n, job, record):
    """Say what happens next about the collections a job couldn't deal with."""
    waiting = [k for k in record["retry"] if k in record["failed"]]
    stuck = [k for k in record["failed"] if k not in waiting]
    if waiting:
        hours = min(2 ** min(record["tries"], 10), float(job["every_hours"]))
        print(f"   job {n}: {', '.join(waiting)} failed, so just "
              f"{'that one is' if len(waiting) == 1 else 'those are'} tried again in about "
              f"{'an hour' if hours <= 1 else f'{hours:g} hours'}")
    if stuck:
        print(f"   job {n}: needs attention, as trying again won't help: {', '.join(stuck)} (see the !! lines above). "
              "Once it's fixed, run apply or wait for the job's next turn")
    if not record["failed"]:
        print(f"   job {n} got to the end with a problem (see the !! lines above)")


def schedule(cfg, engine, path=None):
    """Run the jobs in config.yml's `schedule` for ever. When each job last ran is kept in data/schedule.json, so a
    restart carries on where it left off, and SIGTERM stops the scheduler between jobs (or between collections, if a
    job is running)."""
    jobs = config.schedule_jobs(cfg)  # the jobs themselves change only with a restart
    times = os.path.join(cfg.path("data_dir"), "schedule.json")
    last = load_json(times, {})
    last = last if isinstance(last, dict) else {}
    flags = {"busy": False, "stop": False}

    def on_term(signum, frame):
        flags["stop"] = True
        if not flags["busy"]:  # waiting between jobs: stop now. In a job, the run stops after the collection it is on
            raise Stopped()
    before = None
    try:
        try:
            before = signal.signal(signal.SIGTERM, on_term)
        except ValueError:  # not the main thread, so nothing to stop it but the process ending
            pass
        print(f"CineSets {__version__} scheduler: {len(jobs)} jobs")
        doctor.note_scheduler(cfg)  # so `check` can tell when the dashboard's container has other settings
        while True:
            for i, job in enumerate(jobs, start=1):
                old = last.get(job_name(job))
                keys = None
                if not job_due(job, old, time.time()):
                    keys = job_retry(job, old, time.time())
                    if not keys:
                        continue
                again = f", trying again: {', '.join(keys)}" if keys else ""
                print(f"--- {time.strftime('%Y-%m-%d %H:%M')} job {i}{again}")
                # timed from the start, so a job that takes a while doesn't come round later each time
                flags["busy"], record, started = True, None, time.time()
                try:
                    cfg, engine = reload(path, cfg, engine)
                    engine.halt = lambda: flags["stop"]
                    result = run_job(job, cfg, engine, keys)
                    if result is None and keys:  # unpicked since they failed, so there's nothing left to try
                        left = [k for k in old["failed"] if k not in keys]
                        record = {**old, "failed": left, "retry": []} if left else {"at": old["at"], "ok": True}
                    elif result is None:  # everything it names is unpicked: done, not failed (it was retried for ever)
                        print(f"   job {i}: none of its collections are picked in config.yml, so there's nothing to do")
                        record = {"at": started, "ok": True}
                    elif not result.stopped:
                        record = job_record(started, result, old if keys else None, keys or ())
                        if not record["ok"]:
                            note_problems(i, job, record)
                except SystemExit as e:  # for example a renamed library: report it and try again
                    print(f"!! job {i} stopped: {e}")
                except (ServerError, requests.RequestException, yaml.YAMLError) as e:
                    print(f"!! job {i} stopped: {e}")
                except Exception:
                    traceback.print_exc()
                finally:
                    flags["busy"] = False
                if record is None and keys:  # the whole job did get to its end, so only these are still to do
                    record = {**old, "tried": time.time(), "tries": int(old.get("tries") or 0) + 1}
                    if not flags["stop"]:
                        note_problems(i, job, record)
                elif record is None:
                    if float(job["every_hours"]) * 3600 > RETRY_AFTER and not flags["stop"]:
                        print(f"   job {i} didn't finish, so it is tried again in about an hour")
                    # the hour before trying again counts from when it ended, or a long run would retry at once
                    record = {"at": time.time(), "ok": False, "status": "stopped"}
                last[job_name(job)] = record
                save_json(times, last)
                if flags["stop"]:
                    raise Stopped()
            sys.stdout.flush()
            time.sleep(300)
    except Stopped:
        print("Scheduler stopped.")
    finally:
        if before is not None:
            signal.signal(signal.SIGTERM, before)


def show_list(cfg, colls, chosen):
    keys = {c["key"] for c in chosen}
    for group, members in catalog.sections(cfg, colls):
        n = sum(c["key"] in keys for c in members)
        print(f"{members[0]['section']} (section: {group}), {n} of {len(members)} picked")
        for c in members:
            print(f"  [{'x' if c['key'] in keys else ' '}] {c['key']:<24} {c['name']}")


def note_unpicked(engine, chosen):
    """Collections CineSets made that are no longer picked stay on the server untouched; say so once per run."""
    keys = {c["key"] for c in chosen}
    left = [k for k in engine.owned_keys() if k not in keys]
    if left:
        print(f"Note: these collections CineSets made are not picked any more, so they are no longer updated. They stay "
              f"on your server until you delete them with `remove --unpicked`: {', '.join(left)}")


def _number_list(text, most):
    """'3,1,5-7' -> [3, 1, 5, 6, 7], in the order typed. None if anything is not a number from 1 to `most`."""
    out = []
    for part in re.split(r"[,\s]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            return None
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if not 1 <= lo <= hi <= most:
            return None
        out += range(lo, hi + 1)
    return list(dict.fromkeys(out))


def _numbers(text, most):
    """'1,3,5-8' -> {1, 3, 5, 6, 7, 8}. None if anything is not a number from 1 to `most`."""
    out = _number_list(text, most)
    return None if out is None else set(out)


def _ask(prompt, allowed, default):
    while True:
        answer = input(prompt).strip().lower() or default
        if answer[:1] in allowed:
            return answer[:1]
        print(f"  Please answer {', '.join(sorted(allowed))}.")


def pick_block(cfg, colls, keys, whole=None):
    """The `collections` block for config.yml that picks exactly `keys`. A section is listed under `sections`, which
    also picks what CineSets adds to it later, only when someone asked for that: `whole` names those sections, and
    without it they are the ones config.yml lists now that still have something picked. Everything else is listed by
    key. Names that aren't in the collections file stay as they are."""
    now, by_group = cfg["collections"], catalog.sections(cfg, colls)
    groups, known = {g for g, _ in by_group}, {c["key"] for c in colls}
    if whole is None:
        listed = groups if now["sections"] == "all" else set(now["sections"])
        whole = {g for g, members in by_group if g in listed and any(c["key"] in keys for c in members)}
    include = [c["key"] for g, members in by_group for c in members if g not in whole and c["key"] in keys]
    exclude = [c["key"] for g, members in by_group for c in members if g in whole and c["key"] not in keys]
    if now["sections"] == "all" and groups <= set(whole):
        sections = "all"
    else:
        sections = [g for g, _ in by_group if g in whole]
        sections += [g for g in now["sections"] if g not in groups] if now["sections"] != "all" else []
    return config.collections_block({"sections": sections,
                                     "include": include + [k for k in now["include"] if k not in known],
                                     "exclude": exclude + [k for k in now["exclude"] if k not in known]})


def write_pick(path, block):
    """Put the `collections` block into config.yml in place of the old one (see config.write_block)."""
    config.write_block(path, "collections", block)


def pick(path):
    """Ask section by section which collections to make, then write the choice to config.yml."""
    if not sys.stdin.isatty():
        raise SystemExit("pick asks questions, so run it in a terminal (on Docker: docker compose run --rm cinesets pick). "
                         "Or edit `collections` in config.yml by hand.")
    path = config.config_path(path)
    cfg = config.load(path)
    colls = catalog.load(cfg)
    now = {c["key"] for c in catalog.picked(cfg, colls, quiet=True)}
    listed = cfg["collections"]["sections"]
    keys, whole = set(), set()
    print("Pick the collections CineSets makes, a section at a time. Press Enter to keep a section as it is now.")
    print("All of a section includes the collections CineSets adds to it later. Choosing picks only the ones you name.")
    for group, members in catalog.sections(cfg, colls):
        on = [c for c in members if c["key"] in now]
        shown = [c["name"].split(" - ", 1)[-1] for c in members]
        preview = ", ".join(shown[:10]) + (f" and {len(shown) - 10} more" if len(shown) > 10 else "")
        print(f"\n{members[0]['section']} ({len(members)}, {len(on)} picked now): {preview}")
        answer = _ask("  Use all of them, none, or choose? [a/n/c, Enter = keep] ", {"a", "n", "c", "k"}, "k")
        chosen = None
        if answer == "a":
            keys.update(c["key"] for c in members)
            whole.add(group)
        elif answer == "c":
            for i, c in enumerate(members, start=1):
                print(f"  {i:>3}. [{'x' if c['key'] in now else ' '}] {c['name']}")
            while True:
                text = input("  Numbers to use, for example 1,3,5-8 (Enter keeps the ones marked x): ")
                chosen = _numbers(text, len(members))
                if chosen is not None:
                    break
                print(f"  Use numbers from 1 to {len(members)}, separated by commas, with a dash for a range.")
            keys.update(members[i - 1]["key"] for i in chosen)
        if answer == "k" or answer == "c" and not chosen:  # as it is, still listed as a whole section if it was
            keys.update(c["key"] for c in on)
            if listed == "all" or group in listed:
                whole.add(group)
    write_pick(path, pick_block(cfg, colls, keys, whole))
    print(f"\nPicked {len(keys)} of {len(colls)} collections. Wrote them to `collections` in {path}.")
    print("Nothing on your server has changed yet: `plan` shows what would be made and `apply` makes it.")
    if now - keys:
        print("Any collections you unpicked that CineSets already made stay on your server: `remove --unpicked` "
              "deletes them.")


SETUP = {"verify": True}  # server.verify, as setup's questions leave it when the server's certificate isn't trusted


def detect_server(url):
    """(server type, address, note) for the server at `url`, from its public information (no API key needed), or None
    if no server module recognises it."""
    return servers.detect(url, SETUP["verify"])


def detect_or_ask(url):
    """detect_server, and when the server's https certificate isn't trusted, ask what to do (at a terminal) and try
    again with the answer."""
    try:
        return detect_server(url)
    except servers.UntrustedCertificate as e:
        if not sys.stdin.isatty() or SETUP["verify"] is not True:
            raise
        SETUP["verify"] = ask_verify(e.url)
        return detect_server(url)


def ask_verify(url):
    """server.verify for a server whose certificate isn't trusted: a CA certificate file, or False to skip the check."""
    where = "{0.scheme}://{0.netloc}".format(urlparse(url))
    print(f"\nThe certificate at {where} isn't trusted (it may be self-signed, expired or made for another name).\n"
          "  1  Use the CA certificate file that signed it (the safe choice)\n"
          "  2  Don't check the certificate (only wise on your own network)\n"
          "  3  Stop")
    choice = input("Choose 1, 2 or 3 [1]: ").strip() or "1"
    if choice == "1":
        path = os.path.abspath(os.path.expanduser(input("Path of the CA certificate file: ").strip()))
        if not os.path.isfile(path):
            raise SystemExit(f"There's no file at {path}. Run setup again with the right path.")
        return path
    if choice == "2":
        print("CineSets won't check the certificate, so it can't tell your server from something pretending to be it.")
        return False
    raise SystemExit("Stopped. See docs/setup.md (A self-signed certificate) for the choices.")


def find_server(url):
    """(address, server type or None) for the address typed at setup. A browser address with a page on the end works
    too, and a server module can point setup to the server's own address (Silo does, from its Jellyfin-compatible
    port) or ask for it."""
    found = detect_or_ask(url)
    origin = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if not found and origin != url:
        found = detect_or_ask(origin)
    if not found:
        return url, None
    kind, where, note = found
    if note:
        print(note)
    if not where:
        name = servers.names()[kind]
        typed = clean_address(input(f"{name}'s address, as you open it in a browser: "))
        again = detect_or_ask(typed)
        if not again or again[0] != kind or not again[1]:
            raise SystemExit(f"{name} did not answer at {typed}. Check the address its web app opens on.")
        where = again[1]
    return where, kind


def clean_address(url):
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return servers.trim(url.rstrip("/"))


def ask_tmdb(path):
    """The optional TMDB key, checked with TMDB before it goes into config.yml. Enter skips it."""
    print("\nOptional: with a TMDB API key, franchise collections pick up a new film once it's out, without waiting "
          "for a CineSets update. Get one free at themoviedb.org, Settings, API (the API key or the read access token).")
    for _ in range(3):
        key = getpass.getpass("TMDB API key (typing is hidden; press Enter to skip): ").strip()
        if not key:
            print("Skipped. The franchises use the lists that come with CineSets; add a key any time on the dashboard's "
                  "Lists tab or in config.yml.")
            return
        try:
            tmdb.Client(key, patient=False).check()
        except tmdb.Refused:
            print("TMDB turned that key down. Copy it again, or press Enter to skip.")
            continue
        except tmdb.Problem as e:
            print(f"Couldn't check the key with TMDB ({e}). It's saved anyway; CineSets tries it on each run.")
        config.write_block(path, "tmdb", config.tmdb_block(key))
        print(f"Saved the TMDB key to {path}. {tmdb.CREDIT}")
        return
    print("Skipped the TMDB key for now. Add one any time on the dashboard's Lists tab or in config.yml.")


# setup's small first selection: explained by their names, in most libraries, and all in the default schedule's reach
STARTER = ("m-trending", "s-trending", "m-new", "s-new", "m-oscars", "m-action", "m-comedy", "s-comedy", "s-drama",
           "m-kids", "s-kids")


def choose_libraries(libs):
    """Which of the libraries found to use, and in which order: the first that has a title wins."""
    if len(libs) < 2:
        return libs
    print("When a title is in more than one library, CineSets uses the copy in the first one, so put your main movie "
          "and TV libraries first.")
    while True:
        text = input("Libraries to use, in order, for example 2,1 (Enter uses them all as listed): ")
        order = _number_list(text, len(libs)) if text.strip() else range(1, len(libs) + 1)
        if order:
            break
        print(f"  Use numbers from 1 to {len(libs)}, separated by commas.")
    chosen = [libs[i - 1] for i in order]
    print("Using, in this order: " + ", ".join(f"{name} ({kind})" for name, kind in chosen))
    return chosen


def choose_collections(cfg):
    """How setup starts off: ("starter", its `collections` block), ("choose", one with nothing picked yet) or
    ("all", None)."""
    kinds = {lib["type"] for lib in cfg["libraries"]}
    colls = catalog.load(cfg)
    usable = {c["key"]: c for c in colls if c["kind"] in kinds}
    starter = [k for k in STARTER if k in usable]
    print("\nWhich collections should CineSets make? You can change this any time with `pick` or on the dashboard.")
    print(f"  1  A small selection to start with: {', '.join(usable[k]['name'] for k in starter)}")
    print("  2  Choose sections and single collections yourself")
    print(f"  3  Every collection ({len(colls)}), and the ones CineSets adds later. The ones with too few titles in your "
          "library are skipped")
    answer = _ask("Choose 1, 2 or 3 [1]: ", {"1", "2", "3"}, "1") if starter else _ask("Choose 2 or 3 [2]: ", {"2", "3"}, "2")
    if answer == "3":
        return "all", None
    include = starter if answer == "1" else []
    return ("starter" if answer == "1" else "choose",
            config.collections_block({"sections": [], "include": include, "exclude": []}))


def show_example(path):
    """A dry run of one picked collection, made of the person's own titles, before anything is written to the server."""
    print("\nCineSets can show one collection from your own library now. It only reads, and can take a few minutes on a "
          "big library.")
    if _ask("Show an example? [Y/n] ", {"y", "n"}, "y") == "n":
        return
    try:
        cfg = config.load(path)
        kinds = {lib["type"] for lib in cfg["libraries"]}
        picked = [c for c in catalog.picked(cfg, catalog.load(cfg), quiet=True)
                  if c["kind"] in kinds and catalog.in_season(c)]
        engine = Engine(cfg, servers.connect(cfg))
        for coll in sorted(picked, key=lambda c: c["sort"])[:3]:  # the first of these with enough titles will do
            print(f"\n{coll['name']}:")
            result = engine.run("plan", [coll], cfg["defaults"]["min_items"])
            if result.stopped or not (result.below or result.failed):
                break
    except (SystemExit, ServerError, requests.RequestException, OSError, ValueError, yaml.YAMLError) as e:
        print(f"Couldn't show an example ({e}). Your settings are saved; run `check` to see what's wrong.")


def setup(path):
    """Interactive first-run setup: find the server and what it is, test the key, choose the libraries and collections,
    write config.yml and show an example. Without a terminal it only asks for the address and the key, and uses every
    library and collection."""
    path = config.config_path(path)
    if os.path.exists(path) and input(f"{path} exists. Overwrite it? [y/N] ").strip().lower() != "y":
        return
    SETUP["verify"] = True
    url = clean_address(input("Server address, as you open it in a browser [http://127.0.0.1:8096]: ").strip()
                        or "http://127.0.0.1:8096")
    url, kind = find_server(url)
    names = servers.names()
    if kind:
        print(f"Found {names[kind]} at {url}.")
    else:
        choices, default = list(names.values()), next(iter(names))
        kind = input(f"Couldn't tell what server that is. {', '.join(choices[:-1])} or {choices[-1]}? "
                     f"[{default}]: ").strip().lower() or default
        config.check_type(kind)
    module = servers.server_class(kind)
    where = module.KEY_PAGE
    if module.SETUP_NOTE:
        print(module.SETUP_NOTE)
    key = getpass.getpass(f"API key ({where} on your server; typing is hidden): ").strip()
    verify = SETUP["verify"]
    cfg = config.Config(config._merge(config.DEFAULTS, {"server": {"type": kind, "url": url, "api_key": key,
                                                                    "verify": verify}}))
    cfg["base_dir"] = os.path.dirname(os.path.abspath(path))
    try:
        libs = servers.connect(cfg).media_libraries()
    except requests.RequestException as e:
        raise SystemExit(f"Could not reach the server at {url}: {type(e).__name__}. Check the address.")
    except RuntimeError as e:
        status = getattr(e, "status", None)
        if status in (401, 403):
            raise SystemExit(f"The server rejected the API key. Check it under {where}.")
        raise SystemExit(f"The server at {url} answered unexpectedly ({e}). Check the address and the API key.")
    if not libs:
        raise SystemExit("Connected, but found no Movies or TV Shows libraries. Add them to config.yml by hand "
                         "(see config.example.yml).")
    print("Connected. Movie and TV libraries found:")
    for i, (name, t) in enumerate(libs, start=1):
        print(f"  {i:>2}  {name} ({t})")
    start = block = None
    if sys.stdin.isatty():
        libs = choose_libraries(libs)
        cfg["libraries"] = [{"name": name, "type": t} for name, t in libs]
        start, block = choose_collections(cfg)
    with open(os.path.join(config.ROOT, "config.example.yml"), encoding="utf-8") as f:
        text = f.read()
    text = re.sub(r"(?m)^(  type: )\S+", lambda m: m.group(1) + kind, text, count=1)  # the example's server type
    text = text.replace("url: http://127.0.0.1:8096", f"url: {config.yaml_text(url)}", 1)
    text = text.replace('api_key: ""', f"api_key: {config.yaml_text(key)}", 1)
    if verify is not True:  # what setup's questions about the certificate decided
        text = re.sub(r"(?m)^(  verify: )true", lambda m: m.group(1) + config.yaml_text(verify), text, count=1)
    lib_lines = "\n".join(f"  - {{name: {config.yaml_text(n)}, type: {t}}}" for n, t in libs)
    text = text.replace("  - {name: Movies, type: movie}\n  - {name: TV Shows, type: show}", lib_lines, 1)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # also when overwriting an older, more open file
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Wrote {path}.")
    if not sys.stdin.isatty():
        print("Check it: remove any library you don't want CineSets to use, and put your main one first.")
        return
    if block:
        write_pick(path, block)
    ask_tmdb(path)
    if start == "choose":
        pick(path)
    show_example(path)
    print("\nNothing on your server has changed. `check` looks over the settings, `plan` is a dry run of every picked "
          "collection, and `apply` makes them. Do a dry run before you turn on the schedule.")


def check(path):
    """Print the setup check. True when it found an error."""
    path = config.config_path(path)
    if not os.path.exists(path):
        raise SystemExit("There's no config.yml yet. Run `cinesets setup` to make one.")
    cfg = config.load(path)
    server, problem = None, None
    try:
        server = servers.connect(cfg)
    except SystemExit as e:  # server.verify, say
        problem = str(e)
    where = urlparse(cfg["server"]["url"])
    print(f"Checking {where.scheme}://{where.netloc.rpartition('@')[2]}. This changes nothing.\n")
    rows = doctor.report(cfg, server)
    if problem:
        rows.insert(2, {"name": "Connection", "status": "error", "detail": problem})
    marks = {"ok": "ok", "warning": "!", "error": "!!"}
    for row in rows:
        print(f"{marks[row['status']]:<3} {row['name']}: {row['detail']}")
    bad, odd = (sum(r["status"] == status for r in rows) for status in ("error", "warning"))
    print(f"\nCheck: {bad} to fix, {odd} to look at" if bad or odd else "\nCheck: everything looks right")
    return bad > 0


def main():
    supported = list(servers.names().values())
    ap = argparse.ArgumentParser(prog="cinesets", description=f"Automatic, beautiful collections for "
                                 f"{', '.join(supported[:-1])} and {supported[-1]}. By blurbery.")
    ap.add_argument("cmd", choices=["index", "plan", "posters", "apply", "logos", "fonts", "list", "pick", "web", "schedule", "setup",
                                    "check", "adopt", "remove", "forget", "version"])
    ap.add_argument("keys", nargs="?", help="forget: comma-separated collection keys")
    ap.add_argument("--details", action="store_true", help="plan: compare live titles, placement and artwork")
    ap.add_argument("--retry-failed", action="store_true", help="apply: retry only failures from the last Apply")
    ap.add_argument("--only", help="comma-separated collection keys")
    ap.add_argument("--group", help="comma-separated groups")
    ap.add_argument("--min", type=int, help="skip collections with fewer matches than this")
    ap.add_argument("--config", help="path to config.yml")
    ap.add_argument("--force", action="store_true", help="logos, fonts: download again even if present")
    ap.add_argument("--all", action="store_true", help="adopt/remove: every collection in the catalogue")
    ap.add_argument("--unpicked", action="store_true", help="remove: the ones CineSets made that config.yml no longer picks")
    ap.add_argument("--reshuffle", action="store_true",
                    help="posters/apply: new random artwork or mosaic tiles (posters: artwork: random or mosaic)")
    ap.add_argument("--yes", action="store_true", help="remove: do not ask for confirmation")
    ap.add_argument("--host", help="web: address to listen on (default from config.yml, else 127.0.0.1; 0.0.0.0 for "
                                   "other computers too)")
    ap.add_argument("--port", type=int, help="web: port (default from config.yml, else 8095)")
    ap.add_argument("--no-sign-in", action="store_true", help="web: no sign-in (only for a browser on this machine)")
    ap.add_argument("--public", action="store_true", help="web: reachable from the internet: sign-ins only over HTTPS")
    ap.add_argument("--demo", action="store_true", help="web: try the dashboard with made-up artwork, no server")
    ap.add_argument("--link", action="store_true", help="web: show the sign-in link and stop")
    ap.add_argument("--new-key", action="store_true", help="web: make a new access key, signing everyone out")
    ap.add_argument("--set-password", action="store_true", help="web: set a password to sign in with")
    args = ap.parse_args()
    if args.details and args.cmd != "plan":
        ap.error("--details is only for plan")
    if args.retry_failed and args.cmd != "apply":
        ap.error("--retry-failed is only for apply")
    if args.all and (args.only or args.group or args.unpicked):  # --all would quietly take every collection instead
        ap.error("--all can't go with --only, --group or --unpicked: use one or the other")
    for name in ("only", "group"):  # an unset variable in a script, say: never read as every collection
        if getattr(args, name) is not None and not names_in(getattr(args, name)):
            ap.error(f"--{name} is empty. Name at least one, or leave --{name} out to use every picked collection")
    if args.unpicked and args.cmd != "remove":
        ap.error("--unpicked is only for remove")
    if args.cmd == "remove" and sum([args.only is not None, args.group is not None, args.unpicked]) > 1:
        ap.error("remove takes one of --only, --group and --unpicked at a time, so it's clear what is deleted")
    if args.keys is not None and args.cmd != "forget":
        ap.error(f"{args.cmd} doesn't take {args.keys!r} on its own: use --only KEYS or --group GROUPS")
    try:
        failed = command(args)
    except ServerError as e:  # outside a run, which reports its own: the library index or the collections, say
        raise SystemExit(str(e))
    except requests.RequestException as e:
        raise SystemExit(f"The server did not answer ({type(e).__name__}): {e}")
    except yaml.YAMLError as e:
        raise SystemExit(f"A collections file isn't valid YAML, so it can't be read. Fix the line it points to:\n{e}")
    if failed:
        raise SystemExit(1)


def command(args):
    """Run one command. True when a plan, posters or apply run had something fail or stopped early."""
    if args.cmd == "version":
        print(f"CineSets by blurbery (https://github.com/blurbery/cinesets)\n"
              f"Version {__version__}. Copyright (C) 2026 blurbery.\n"
              "This program comes with ABSOLUTELY NO WARRANTY. It is free software, and you are welcome to redistribute\n"
              "it under the GNU Affero General Public License v3.0 or later with the additional terms in NOTICE.")
        return
    if args.cmd == "setup":
        setup(args.config)
        return
    if args.cmd == "pick":
        pick(args.config)
        return
    if args.cmd == "web":
        from . import web
        what = "link" if args.link else "new-key" if args.new_key else "set-password" if args.set_password else None
        if what:
            web.manage(args.config, what, args.host, args.port)
        else:
            web.serve(args.config, args.host, args.port, args.demo, False if args.no_sign_in else None,
                      True if args.public else None)
        return
    if args.cmd == "check":
        return check(args.config)
    cfg = config.load(args.config)
    if args.cmd == "logos":
        try:
            logos.download(os.path.join(cfg.path("data_dir"), "logos"), force=args.force)
        except (requests.RequestException, KeyError, ValueError) as e:
            raise SystemExit(f"Could not download logos ({e}). Posters will show service names until you run this again.")
        return
    if args.cmd == "fonts":
        try:
            fonts.download(os.path.join(cfg.path("data_dir"), "fonts"), force=args.force)
        except (fonts.FontError, OSError) as e:
            raise SystemExit(f"Could not download {fonts.NAME} ({e}). Japanese, Chinese and Korean letters are drawn "
                             "as boxes until you run this again, or a run downloads it when a poster needs it.")
        return
    colls = catalog.load(cfg)
    chosen = catalog.picked(cfg, colls)
    unpicked = [c for c in colls if c not in chosen]
    if args.cmd == "list":
        show_list(cfg, colls, chosen)
        return
    if args.cmd == "forget":
        forget(cfg, args.keys or args.only, chosen)
        return
    engine = Engine(cfg, servers.connect(cfg))
    if args.cmd == "adopt":
        if not (args.only or args.group or args.all):
            raise SystemExit("adopt needs --only KEYS, --group GROUPS or --all")
        engine.adopt(colls if args.all else select(colls, args.only, args.group), broad=bool(args.all or args.group))
        return
    if args.cmd == "remove":
        remove(args, engine, colls, chosen)
        return
    if args.cmd == "index":
        engine.get_index(force=True)
    elif args.cmd == "schedule":
        schedule(cfg, engine, args.config)
    else:
        if args.reshuffle and not shuffles(cfg["posters"]):
            print("Note: --reshuffle only changes posters when config.yml has posters: artwork: random or mosaic (for "
                  "every poster, a section or one collection)")
        engine.reshuffle = args.reshuffle
        picked = select(chosen, args.only, args.group, unpicked)
        if not (args.only or args.group):
            note_unpicked(engine, chosen)  # first, so the run's Summary line is the last one
        if args.retry_failed:
            engine.retrying = True
            last = next((r for r in activity.history(engine.data) if r["command"] == "apply"), None)
            picked = [c for c in picked if last and c["key"] in last["failed"]]
            if not picked:
                raise SystemExit("The last Apply has no failed collections in this selection.")
        minimum = args.min if args.min is not None else cfg["defaults"]["min_items"]
        if args.details:
            from . import review
            with engine.lock():
                result, _ = review.batch(engine, picked, minimum)
            for row in result.rows.values():
                print(f"{row['key']}: {row['name']} · {row['status']} · {row['reason']}")
                for field in ("add", "remove"):
                    if row.get(field):
                        print(f"   {field}: " + ", ".join(row[field]))
            print(result.summary())
            return not result.ok or not result.listed
        result = engine.run(args.cmd, picked, minimum)
        return not result.ok


def shuffles(style):
    """Whether --reshuffle can change any poster: random artwork or a mosaic, for every poster, a section or one
    collection."""
    layers = [style] + [own for layer in ("sections", "overrides") for own in (style.get(layer) or {}).values()]
    return any(own.get("artwork") in ("random", "mosaic") for own in layers)


def remove(args, engine, colls, chosen):
    """Delete collections CineSets made, after showing which ones and asking (unless --yes)."""
    if not (args.only or args.group or args.all or args.unpicked):
        raise SystemExit("remove needs --only KEYS, --group GROUPS, --unpicked or --all")
    owned = engine.owned_keys()
    if args.all:
        keys = owned
    else:
        if args.only:  # by its record, so a collection that has left the collections file can still be removed
            keys = names_in(args.only)
        elif args.group:
            groups = set(names_in(args.group))
            keys = [c["key"] for c in colls if c["group"] in groups]
        else:
            keys = [k for k in owned if k not in {c["key"] for c in chosen}]
        keys = [k for k in dict.fromkeys(keys) if k in owned]
    if not keys:
        print("CineSets owns none of those collections; nothing to delete.")
        return
    if not args.yes:
        state, by_key = load_json(engine.state_file, {}), {c["key"]: c for c in colls}
        print("These collections CineSets made would be deleted from your server:")
        for key in keys:
            name = (state.get(key) or {}).get("name") or (by_key.get(key) or {}).get("name") or "(no name recorded)"
            print(f"  {key:<28} {name}")
        if input(f"Delete these {len(keys)} collections? Type yes: ").strip() != "yes":
            print("Nothing deleted.")
            return
    print(f"Deleted {engine.remove(keys, colls)} collections.")


def forget(cfg, keys, chosen):
    """Drop CineSets' record of collections, leaving them on the server as they are. Nothing on the server changes,
    so it needs no API key; `adopt` takes them back."""
    keys = [k.strip() for k in (keys or "").split(",") if k.strip()]
    if not keys:
        raise SystemExit("forget needs the keys of the collections to forget, for example: cinesets forget m-bttf,s-drama")
    known = Engine(cfg, None).forget(keys)
    still = [k for k in known if k in {c["key"] for c in chosen}]
    if still:
        print(f"Note: still picked in config.yml: {', '.join(still)}. While a collection with its name is on your "
              "server, apply leaves it alone and says so, and once there isn't one apply makes it again. Unpick it to "
              "stop that, or run `adopt` to have CineSets manage it again.")


if __name__ == "__main__":
    main()
