# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""Commands and settings that must never do more than they were asked: empty and mixed filters, an empty schedule, what
the scheduler tries again, saving into a hand-edited config.yml, and the install templates' version."""
import os
import re

import pytest
import requests
import yaml

from cinesets import __version__, catalog, cli, config
from cinesets.engine import Engine
from cinesets.store import load_json, save_json
from conftest import FakeServer
from test_run_results import setup_run
from test_scheduler import WEEKLY, job_record, scheduler

ROOT = config.ROOT


@pytest.fixture(autouse=True)
def no_artwork(monkeypatch):
    monkeypatch.setattr(Engine, "poster_for", lambda *a, **kw: None)


def invoke(monkeypatch, srv, cfg, *argv):
    monkeypatch.setattr(cli.servers, "connect", lambda cfg: srv)
    monkeypatch.setattr("sys.argv", ["cinesets", *argv, "--config", os.path.join(cfg["base_dir"], "config.yml")])
    try:
        cli.main()
    except SystemExit as e:
        return e.code
    return 0


# ---------------------------------------------------------------- filters
@pytest.mark.parametrize("argv", [
    ("apply", "--only", ""), ("apply", "--group", ""), ("apply", "--only", " , "), ("plan", "--group", ","),
    ("apply", ""), ("apply", "--unpicked"), ("adopt", "--only", ""), ("remove", "--only", "", "--yes"),
])
def test_an_empty_filter_stops_before_the_server_is_asked_anything(make_cfg, monkeypatch, capsys, argv):
    cfg, srv, eng = setup_run(make_cfg)
    assert invoke(monkeypatch, srv, cfg, *argv) == 2 and srv.calls == []
    assert "error:" in capsys.readouterr().err


def test_select_refuses_an_empty_filter_too(make_cfg):
    colls = catalog.load(setup_run(make_cfg)[0])
    for scope in ({"only": ""}, {"group": " "}):
        with pytest.raises(SystemExit, match="is empty"):
            cli.select(colls, **scope)
    assert cli.select(colls) == colls


@pytest.mark.parametrize("argv", [
    ("--only", "m-one", "--group", "universes"), ("--unpicked", "--group", "universes"), ("--unpicked", "--only", "m-one"),
    ("--unpicked", "--only", "m-one", "--group", "universes"), ("--all", "--group", "universes"),
])
def test_remove_takes_one_filter_at_a_time(make_cfg, monkeypatch, argv):
    cfg, srv, eng = setup_run(make_cfg)
    eng.run("apply", catalog.load(cfg), 2)
    srv.calls.clear()
    assert invoke(monkeypatch, srv, cfg, "remove", "--yes", *argv) == 2
    assert srv.calls == [] and len(srv.collections) == 2


def test_remove_still_finds_a_collection_that_left_the_collections_file(make_cfg, monkeypatch):
    cfg, srv, eng = setup_run(make_cfg)
    eng.run("apply", catalog.load(cfg), 2)
    with open(cfg.path("collections_file")) as f:
        doc = yaml.safe_load(f)
    doc["collections"] = [c for c in doc["collections"] if c["key"] != "m-one"]
    with open(cfg.path("collections_file"), "w") as f:
        yaml.safe_dump(doc, f)
    assert invoke(monkeypatch, srv, cfg, "remove", "--yes", "--only", "m-one") == 0
    assert [c["Name"] for c in srv.collections.values()] == ["Movies - Two"]


# ---------------------------------------------------------------- the schedule
@pytest.mark.parametrize("text", ["schedule: []\n", "schedule:\n"])
def test_an_empty_schedule_stops_instead_of_running_the_default_jobs(make_cfg, text):
    cfg, srv = make_cfg(extra=text), FakeServer()
    with pytest.raises(SystemExit, match="there are no jobs"):
        cli.schedule(cfg, Engine(cfg, srv))
    assert srv.calls == []


@pytest.mark.parametrize("jobs", [{"every_hours": 6, "all": True}, "daily", [{"every_hours": "soon", "all": True}],
                                  [{"every_hours": float("nan"), "all": True}], ["daily"]])
def test_a_schedule_that_makes_no_sense_gets_a_message(jobs):
    with pytest.raises(SystemExit, match="schedule: "):
        config.schedule_jobs({"schedule": jobs})


def test_leaving_the_schedule_out_still_means_the_default_jobs(make_cfg):
    assert config.schedule_jobs(make_cfg()) == cli.DEFAULT_SCHEDULE


class Ran:
    """What the engine says about a run, as far as the scheduler goes by it."""

    def __init__(self, failed=(), retry=(), stopped=None):
        self.failed_keys, self.retry_keys, self.stopped = list(failed), list(retry), stopped
        self.ok = not failed and not stopped


def plan_runs(monkeypatch, *results):
    """Each engine run returns (or raises) the next of `results`. Returns the keys each run was given."""
    todo, seen = iter(results), []

    def run(self, cmd, colls, min_items):
        seen.append([c["key"] for c in colls])
        result = next(todo)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(Engine, "run", run)
    return seen


def test_only_what_may_pass_is_tried_again(make_cfg, monkeypatch, capsys):
    cfg, srv, run = scheduler(make_cfg, monkeypatch)
    clock = [1_000_000.0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    seen = plan_runs(monkeypatch, Ran(["m-one", "m-two"], ["m-two"]), Ran(["m-two"], ["m-two"]), Ran(), Ran())
    run()
    out = capsys.readouterr().out
    assert "m-two failed, so just that one is tried again in about an hour" in out
    assert "needs attention, as trying again won't help: m-one" in out
    record = job_record(cfg)
    assert (record["ok"], record["status"], record["failed"], record["retry"]) == (False, "partial", ["m-one", "m-two"], ["m-two"])
    clock[0] += 3500
    run()                                                   # not within the hour
    clock[0] += 200
    run()
    assert seen == [["m-one", "m-two"], ["m-two"]] and "in about 2 hours" in capsys.readouterr().out
    clock[0] += 3700
    run()                                                   # the wait has doubled
    assert len(seen) == 2
    clock[0] += 3700
    run()
    record = job_record(cfg)
    assert seen[2] == ["m-two"] and record["failed"] == ["m-one"] and record["retry"] == [] and record["ok"] is False
    clock[0] += 100 * 3600
    run()                                                   # the conflict alone never brings the job round early
    assert len(seen) == 3 and record["at"] == 1_000_000.0
    clock[0] = 1_000_000.0 + 168 * 3600
    run()                                                   # the whole job, at its own turn
    assert seen[3] == ["m-one", "m-two"] and job_record(cfg) == {"at": clock[0], "ok": True}


@pytest.mark.parametrize("problem", [Ran(["m-two"], ["m-two"], stopped="the server did not answer"),
                                     requests.ConnectionError("down")])
def test_a_retry_that_stops_early_doesnt_grow_into_the_whole_job(make_cfg, monkeypatch, problem):
    cfg, srv, run = scheduler(make_cfg, monkeypatch)
    clock = [1_000_000.0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    seen = plan_runs(monkeypatch, Ran(["m-two"], ["m-two"]), problem, Ran())
    run()
    clock[0] += 3700
    run()
    assert job_record(cfg)["retry"] == ["m-two"] and job_record(cfg)["tries"] == 1
    clock[0] += 7300
    run()
    assert seen == [["m-one", "m-two"], ["m-two"], ["m-two"]]
    assert job_record(cfg) == {"at": 1_000_000.0, "ok": True}


def test_a_failed_collection_that_is_unpicked_is_not_tried_again(make_cfg, monkeypatch):
    cfg, srv, run = scheduler(make_cfg, monkeypatch)
    save_json(os.path.join(cfg.path("data_dir"), "schedule.json"), {cli.job_name(WEEKLY): {
        "at": cli.time.time() - 7200, "ok": False, "status": "partial", "failed": ["m-two"], "retry": ["m-two"],
        "tried": cli.time.time() - 7200, "tries": 0}})
    with open(os.path.join(cfg["base_dir"], "config.yml"), "a") as f:
        f.write("collections: {exclude: [m-two]}\n")
    seen = plan_runs(monkeypatch)
    run()
    assert seen == [] and job_record(cfg)["ok"] is True


def test_a_name_conflict_is_not_retried_every_hour(make_cfg, monkeypatch, capsys):
    """The same with the real engine: somebody else's collection has the name."""
    cfg, srv, run = scheduler(make_cfg, monkeypatch)
    srv.add_collection("Movies - One")
    run()
    record = job_record(cfg)
    assert record["ok"] is False and record["failed"] == ["m-one"] and record["retry"] == []
    assert "needs attention" in capsys.readouterr().out
    assert not cli.job_due(WEEKLY, record, cli.time.time() + 7200) and not cli.job_retry(WEEKLY, record, cli.time.time() + 7200)


# ---------------------------------------------------------------- saving into config.yml
def saved(tmp_path, text, key="collections", block="collections:\n  sections: []\n  include:\n    - m-two\n  exclude: []\n"):
    path = tmp_path / "config.yml"
    path.write_bytes(text.encode("utf-8"))
    config.write_block(str(path), key, block)
    return path.read_bytes().decode("utf-8")


HAND = """# mine
server: {api_key: k}   # the key
collections:   # what I like
  sections: []
# Picks I made by hand
  include: [m-one]  # just this

# after
labels:
  movie: Films
"""


def test_comments_inside_a_block_dont_end_it(tmp_path):
    once = saved(tmp_path, HAND)
    assert yaml.safe_load(once) == {"server": {"api_key": "k"}, "labels": {"movie": "Films"},
                                    "collections": {"sections": [], "include": ["m-two"], "exclude": []}}
    assert once.count("collections:") == 1 and once.count("# Picks I made by hand\n") == 1
    assert once.startswith("# mine\nserver: {api_key: k}   # the key\n") and once.endswith("\n\n# after\nlabels:\n  movie: Films\n")
    assert saved(tmp_path, once) == once                    # saving again changes nothing


@pytest.mark.parametrize("old", [
    "collections: all\n", "collections:\n", '"collections": {sections: all}\n', "collections: {sections: all,\n  include: [a]}\n",
    "collections:\n  include:\n  - a\n  - b\n", "collections:\n- a\n- b\n", "collections: all", "collections: |\n  all\n\n\n",
    "collections: all\ncollections:\n  sections: [kids]\n", "", "collections: all\r\n",
])
def test_every_way_of_writing_a_block_is_replaced(tmp_path, old):
    after = "" if not old.endswith("\n") else "web: {port: 9000}\n"
    text = saved(tmp_path, "labels: {movie: Films}\n" + old + after)
    want = {"labels": {"movie": "Films"}, "collections": {"sections": [], "include": ["m-two"], "exclude": []}}
    assert yaml.safe_load(text) == ({**want, "web": {"port": 9000}} if after else want)


@pytest.mark.parametrize("text", [
    "{server: {api_key: k}, collections: all}\n",                             # everything on one line
    "collections: &mine {sections: [kids]}\nlimits: *mine\n",                  # something else uses the old block
    "  labels: {movie: Films}\n  collections: all\n",                          # the whole file is indented
    "labels: [unclosed\n",
])
def test_a_file_that_cant_be_changed_safely_is_left_alone(tmp_path, text):
    with pytest.raises(config.NotSaved) as e:
        saved(tmp_path, text)
    assert (tmp_path / "config.yml").read_text() == text and os.listdir(tmp_path) == ["config.yml"]
    assert "config.yml" in str(e.value) and str(tmp_path) not in str(e.value)


@pytest.mark.parametrize("name", ["🎬 Movies", "Películas", "映画", 'a "b" \\ c: #d', "tab\there", "nel\x85 ls\u2028 del\x7f", ""])
def test_names_read_back_exactly_as_they_were(name):
    assert yaml.safe_load(f"- {{name: {config.yaml_text(name)}}}") == [{"name": name}]


def test_an_emoji_an_older_setup_split_is_put_back_together(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text('libraries:\n  - {name: "\\ud83c\\udfac Movies", type: movie}\n')     # as 2.0's setup wrote it
    assert config.load(str(path))["libraries"] == [{"name": "🎬 Movies", "type": "movie"}]


# ---------------------------------------------------------------- templates
def test_new_installs_get_this_major_version():
    """After a major release, update these files: the image's tag for the old major never gets the new one."""
    major = __version__.split(".")[0]
    for name in ("docker-compose.example.yml", "deploy/unraid/cinesets.xml"):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            assert set(re.findall(r"ghcr\.io/blurbery/cinesets:([\w.]+)", f.read())) == {major}, name
    with open(os.path.join(ROOT, "docs", "setup.md"), encoding="utf-8") as f:
        commands = [line for line in f if "docker run --rm" in line]
    assert commands and all(f"cinesets:{major} " in line for line in commands)


def test_the_dashboard_service_mirrors_the_schedulers_environment():
    with open(os.path.join(ROOT, "docker-compose.example.yml"), encoding="utf-8") as f:
        text = f.read()
    start = text.index("  # cinesets-web:")
    web = re.sub(r"(?m)^  # ", "  ", text[start:])
    both = yaml.safe_load(re.sub(r"(?m)^( *)# (TZ|env_file):", r"\1\2:", text[:start] + web))["services"]
    for field in ("image", "volumes", "environment", "env_file"):
        assert both["cinesets"][field] == both["cinesets-web"][field], field
    assert "TZ" in both["cinesets"]["environment"]


def test_scheduler_times_are_kept_beside_its_details(make_cfg, monkeypatch):
    cfg, srv, run = scheduler(make_cfg, monkeypatch)
    run()
    folder = cfg.path("data_dir")
    assert set(load_json(os.path.join(folder, "schedule.json"), {})) == {cli.job_name(WEEKLY)}
    assert load_json(os.path.join(folder, "scheduler.json"), {})["version"] == __version__
