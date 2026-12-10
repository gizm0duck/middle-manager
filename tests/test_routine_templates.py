"""Routines Middle Manager ships: templates in the repository, installed into a home once.

A shipped template is copied into ``<MM_HOME>/routines/<name>/`` only when the home
has no routine of that name and never had this one. A copy the user edited, or
their own routine of the same name, is never touched; one they removed stays
removed; a scheduled one is switched on only in a new home, and every install says
in one line whether and when it runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from middle_manager import cli
from middle_manager.command_center import routine_templates, routines
from middle_manager.paths import config_path, db_path, mm_home
from middle_manager.setup import wizard
from middle_manager.state import init_db
from test_setup import _fake_report

#: Monday 2026-12-07, 15:00 UTC (7am Pacific): outside a 9am-to-5pm Pacific window.
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)

_SCRIPT = (
    "import json, os, pathlib\n"
    "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text("
    "json.dumps({'summary': 'ok', 'items': []}))\n"
)


def _spec(name: str, *, schedule: dict | None = None) -> dict:
    spec = {
        "name": name,
        "shipped": True,
        "title": f"The {name} routine",
        "goal": "Say what changed this week.",
        "inputs": [],
        "steps": [
            {"id": "collect", "type": "script", "run": ["python3", "scripts/collect.py"]},
        ],
        "outputs": {"summary": "string", "items": "list"},
        "view": {"sections": [{"type": "table", "path": "items", "columns": [{"key": "name"}]}]},
        "efficiency": {"expected_seconds": 5, "model_tier": "small"},
    }
    if schedule:
        spec["schedule"] = schedule
    return spec


WEEKLY = {"every": "7d", "between": {"start": "09:00", "end": "17:00", "tz": "America/Los_Angeles"}}


def _template(root: Path, name: str, *, schedule: dict | None = None) -> Path:
    folder = root / name
    (folder / "scripts").mkdir(parents=True)
    (folder / "routine.json").write_text(json.dumps(_spec(name, schedule=schedule), indent=2))
    (folder / "SKILL.md").write_text(f"# {name}\n\nWhat only the model decides.\n")
    (folder / "scripts" / "collect.py").write_text(_SCRIPT)
    return folder


@pytest.fixture
def root(tmp_path, mm_home, monkeypatch):
    """A template root of its own, standing in for the repository's."""
    path = tmp_path / "templates"
    path.mkdir()
    monkeypatch.setattr(routine_templates, "templates_root", lambda: path)
    return path


def _snapshot(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def test_a_template_is_installed_when_the_home_lacks_it(root) -> None:
    _template(root, "weekly")

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "installed"
    assert outcome.line.startswith("weekly: installed (The weekly routine).")
    assert "no schedule" in outcome.line
    routine = routines.load("weekly")
    assert (routine.folder / "scripts" / "collect.py").read_text() == _SCRIPT
    assert (routine.folder / "state").is_dir() and (routine.folder / "runs").is_dir()
    came = routine_templates.origin(routine.folder)
    assert came == {
        "template": "weekly",
        "digest": routine_templates.digest(root / "weekly"),
        "installed_at": NOW.isoformat(timespec="seconds"),
    }
    assert "weekly" in routine_templates.ledger()


@pytest.mark.integration
def test_an_installed_copy_runs(root) -> None:
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    conn = init_db()
    routine = routines.load("weekly")
    row = routines.advance(conn, routines.start_run(conn, routine, {})["run_id"])
    assert row["status"] == "succeeded", row["error"]


def test_a_routine_already_there_is_never_overwritten(root) -> None:
    _template(root, "weekly")
    _template(root, "mine")
    routine_templates.install(now=NOW)
    # The user edits the installed copy and has a routine of their own by a template's name.
    copy = routines.routines_dir() / "weekly"
    (copy / "SKILL.md").write_text("# weekly\n\nMy own judgment now.\n")
    (copy / "state" / "seen.json").write_text('{"runs": 3}')
    shutil.rmtree(routines.routines_dir() / "mine")
    own = routines.routines_dir() / "mine"
    shutil.copytree(root / "mine", own)
    (own / "SKILL.md").write_text("# mine\n\nWritten by hand.\n")
    # And the repository ships a newer version of the template.
    (root / "weekly" / "SKILL.md").write_text("# weekly\n\nThe improved judgment.\n")
    before = {name: _snapshot(routines.routines_dir() / name) for name in ("weekly", "mine")}

    outcomes = {o.name: o for o in routine_templates.install(now=NOW)}

    after = {name: _snapshot(routines.routines_dir() / name) for name in ("weekly", "mine")}
    assert after == before, "byte-identical after"
    assert outcomes["weekly"].action == "left_alone"
    assert outcomes["weekly"].line == (
        "weekly: left alone; installed from the shipped template; your edits are kept; the "
        "shipped template has changed since, and the change is not applied to your copy."
    )
    assert outcomes["mine"].action == "left_alone"
    assert "you already have a routine with this name" in outcomes["mine"].line


def test_a_removed_routine_stays_removed(root) -> None:
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    shutil.rmtree(routines.routines_dir() / "weekly")

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "skipped"
    assert outcome.line == (
        "weekly: skipped; it was installed on 2026-12-07 and you removed it, so it stays "
        "removed (`mm routine install weekly` adds it back)."
    )
    assert not (routines.routines_dir() / "weekly").exists()

    # Asked for by name, it comes back.
    [again] = routine_templates.install(now=NOW, names=["weekly"])
    assert again.action == "installed"
    assert routines.load("weekly").title == "The weekly routine"


def test_a_dry_run_says_the_same_lines_and_writes_nothing(root) -> None:
    _template(root, "weekly")
    _template(root, "nightly", schedule=WEEKLY)

    dry = routine_templates.install(dry_run=True, now=NOW)

    assert not routines.routines_dir().exists()
    assert routine_templates.install(now=NOW) == dry


def test_an_update_installs_a_scheduled_routine_paused(root) -> None:
    _template(root, "nightly", schedule=WEEKLY)

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.line == (
        "nightly: installed (The nightly routine). Its schedule (Every 7 days, 9am to 5pm "
        "Pacific) is paused, so nothing runs until `mm routine resume nightly`. "
        "`mm routine remove nightly` takes it out."
    )
    routine = routines.load("nightly")
    assert routines.schedule_state(routine)["paused"] is True
    assert routines.due_status(init_db(), routine, NOW)["reason"] == "paused"


def test_a_new_home_says_when_a_scheduled_routine_first_runs(root) -> None:
    _template(root, "nightly", schedule=WEEKLY)

    [outcome] = routine_templates.install(enable_schedules=True, now=NOW)

    assert outcome.line == (
        "nightly: installed (The nightly routine). It runs on a schedule, every 7 days, 9am "
        "to 5pm Pacific; the first run is at 9am Pacific, in 2 hours, while a manager "
        "session's heartbeat runs. What it does: Say what changed this week. "
        "`mm routine pause nightly` stops it; `mm routine remove nightly` takes it out."
    )
    routine = routines.load("nightly")
    assert routines.schedule_state(routine)["paused"] is False


def test_a_broken_template_is_named_and_the_rest_still_install(root) -> None:
    _template(root, "weekly")
    bad = _template(root, "broken")
    (bad / "scripts" / "collect.py").unlink()

    outcomes = {o.name: o for o in routine_templates.install(now=NOW)}

    assert outcomes["weekly"].action == "installed"
    assert outcomes["broken"].action == "not_installed"
    assert "scripts/collect.py" in outcomes["broken"].line
    assert not (routines.routines_dir() / "broken").exists()


def test_setup_installs_once_and_says_so(root, mm_home, monkeypatch, capsys) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    monkeypatch.setattr(cli, "_setup_context_handoff", lambda **_: None)
    _template(root, "nightly", schedule=WEEKLY)
    assert not config_path().exists()

    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
    first = capsys.readouterr().out

    assert "routine nightly: installed (The nightly routine). It runs on a schedule" in first
    assert routines.schedule_state(routines.load("nightly"))["paused"] is False

    # An update of that home ships a second scheduled template: it arrives paused.
    _template(root, "weekly", schedule=WEEKLY)
    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
    second = capsys.readouterr().out
    assert "routine nightly: left alone; installed from the shipped template." in second
    assert "routine weekly: installed (The weekly routine). Its schedule" in second
    assert routines.schedule_state(routines.load("weekly"))["paused"] is True


def test_routine_install_and_list_say_what_came_from_a_template(root, capsys) -> None:
    _template(root, "weekly")
    init_db()

    assert cli.main(["routine", "install", "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith("dry run: routine weekly: installed")
    assert not (routines.routines_dir() / "weekly").exists()

    assert cli.main(["routine", "install"]) == 0
    assert capsys.readouterr().out.startswith("routine weekly: installed")
    routines.scaffold("handmade", "Handmade", "Mine alone.")

    assert cli.main(["routine", "list"]) == 0
    out = capsys.readouterr().out
    short = routine_templates.digest(root / "weekly")[:12]
    assert f"  shipped with Middle Manager (template weekly, version {short}" in out
    assert out.count("shipped with Middle Manager") == 1

    assert cli.main(["routine", "list", "--json"]) == 0
    listed = {r["name"]: r["shipped"] for r in json.loads(capsys.readouterr().out)}
    assert listed["handmade"] is None
    assert listed["weekly"]["template"] == "weekly"


# --------------------------------------------------------------------------- nothing private


def test_shipped_templates_carry_nothing_private() -> None:
    """Every template in the repository passes the scan a commit gets, and more."""
    for template in routine_templates.shipped():
        assert routine_templates.scan(template.folder) == [], template.name
        assert template.problem is None, template.problem


def test_the_scan_finds_home_paths_emails_hosts_and_a_users_state(tmp_path) -> None:
    folder = _template(tmp_path, "leaky")
    assert routine_templates.scan(folder) == []
    # Built from parts, so this file itself never carries a home path or an address.
    home, email = "/Users/" + "pat/", "pat.example" + "@corp-internal.com"
    (folder / "SKILL.md").write_text(
        f"Read {home}notes/brief.md first.\n"
        f"Ask {email} if unsure.\n"
        "Post to https://wiki.corp-internal.com/team and https://github.com/acme/x.\n"
        "Docs: https://docs.example.com/x and http://127.0.0.1:7717/routines/leaky\n"
        "Never mention Acmecorp.\n"
    )
    (folder / "state").mkdir()
    (folder / "state" / "seen.json").write_text("{}")

    found = routine_templates.scan(folder, terms=[_term("Acmecorp")])

    assert "leaky/state/seen.json: not a template file" in found
    joined = "\n".join(found)
    assert home in joined
    assert email in joined
    assert "wiki.corp-internal.com" in joined
    assert "Acmecorp" in joined
    assert "github.com" not in joined and "docs.example.com" not in joined
    assert "127.0.0.1" not in joined
    # The email is found twice: as an address, and as a private host after user@.
    assert len(found) == 6


def _term(text: str):
    from middle_manager.hygiene import Term

    return Term(text, "listed in hygiene/private-terms.txt")


def test_a_template_holding_a_users_state_does_not_load(root) -> None:
    folder = _template(root, "weekly")
    (folder / "runs" / "20261207-150000-abcd").mkdir(parents=True)
    (folder / "runs" / "20261207-150000-abcd" / "output.json").write_text("{}")

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "not_installed"
    assert "runs/20261207-150000-abcd/output.json" in outcome.line


# --------------------------------------------------------------------------- the user's own


def test_a_users_own_routine_of_that_name_is_never_overwritten_nor_replaced(root, capsys) -> None:
    """A routine the user made, never installed from the template, is left alone and
    recorded as offered; deleting it later does not let the template arrive by itself."""
    routines.scaffold("weekly", "My weekly", "Mine alone.")
    (routines.routines_dir() / "weekly" / "state" / "seen.json").write_text('{"runs": 9}')
    _template(root, "weekly", schedule=WEEKLY)
    before = _snapshot(routines.routines_dir() / "weekly")

    [first] = routine_templates.install(now=NOW)

    assert _snapshot(routines.routines_dir() / "weekly") == before
    assert first.line == (
        "weekly: left alone; you already have a routine with this name, and it is never "
        "overwritten."
    )
    assert routine_templates.ledger()["weekly"]["state"] == "offered"

    shutil.rmtree(routines.routines_dir() / "weekly")
    [second] = routine_templates.install(now=NOW)

    assert second.action == "skipped"
    assert second.line == (
        "weekly: skipped; not installed: you had your own routine by this name when it was "
        "offered, so it is not added by itself; `mm routine install weekly` adds it."
    )
    assert not (routines.routines_dir() / "weekly").exists()
    assert cli.main(["routine", "install", "weekly"]) == 0
    assert capsys.readouterr().out.startswith("routine weekly: installed (The weekly routine).")


@pytest.mark.integration
def test_a_name_that_ran_here_before_is_not_given_to_a_shipped_routine(root) -> None:
    conn = init_db()
    routines.scaffold("weekly", "My weekly", "Mine.")
    row = routines.advance(conn, routines.start_run(conn, routines.load("weekly"), {})["run_id"])
    assert row["status"] == "succeeded", row["error"]
    shutil.rmtree(routines.routines_dir() / "weekly")
    _template(root, "weekly")

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "skipped"
    assert "a routine named weekly ran here before and its history is kept" in outcome.line
    assert not (routines.routines_dir() / "weekly").exists()


# --------------------------------------------------------------------------- schedules


def _setup(capsys, *extra: str) -> str:
    capsys.readouterr()
    assert cli.main(["setup", "--non-interactive", "--skip-tools", *extra]) == 0
    return capsys.readouterr().out


@pytest.fixture
def setup_ready(root, monkeypatch):
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    monkeypatch.setattr(cli, "_setup_context_handoff", lambda **_: None)
    return root


PAUSED = "nothing runs until `mm routine resume hourly`"
HOURLY = {"every": "1h"}


def test_routine_install_never_switches_a_schedule_on(setup_ready, capsys) -> None:
    """Even in a home that holds nothing at all."""
    _template(setup_ready, "hourly", schedule=HOURLY)
    assert not mm_home().exists()

    assert cli.main(["routine", "install"]) == 0

    assert PAUSED in capsys.readouterr().out
    assert routines.schedule_state(routines.load("hourly"))["paused"] is True


def test_setup_reset_is_not_a_new_home(setup_ready, capsys) -> None:
    _setup(capsys)
    _template(setup_ready, "hourly", schedule=HOURLY)

    assert PAUSED in _setup(capsys, "--reset")
    assert routines.schedule_state(routines.load("hourly"))["paused"] is True


@pytest.mark.parametrize("held", ["database", "routines folder"])
def test_a_home_without_a_config_but_in_use_is_not_new(setup_ready, capsys, held) -> None:
    if held == "database":
        init_db()
    else:
        routines.routines_dir().mkdir(parents=True)
    assert not config_path().exists()
    _template(setup_ready, "hourly", schedule=HOURLY)

    assert PAUSED in _setup(capsys)
    assert routines.schedule_state(routines.load("hourly"))["paused"] is True


def test_a_window_that_opens_in_the_skipped_hour_opens_when_the_clocks_jump() -> None:
    """The night the clocks go forward, 2:30am does not exist: the window opens at 3am."""
    between = {"start": "02:30", "end": "04:00", "tz": "America/Los_Angeles"}
    at = datetime(2027, 3, 14, 9, 0, tzinfo=UTC)  # 1am Pacific standard time

    assert routines.next_open(between, at) == datetime(2027, 3, 14, 10, 0, tzinfo=UTC)
    # An ordinary day is unchanged.
    at = datetime(2027, 3, 15, 8, 0, tzinfo=UTC)
    assert routines.next_open(between, at) == datetime(2027, 3, 15, 9, 30, tzinfo=UTC)


# --------------------------------------------------------------------------- the record


@pytest.mark.parametrize("damage", ["corrupt", "not an object", "unreadable"])
def test_a_ledger_that_cannot_be_read_changes_nothing(root, capsys, damage) -> None:
    _template(root, "weekly")
    _template(root, "nightly")
    routine_templates.install(now=NOW)
    shutil.rmtree(routines.routines_dir() / "weekly")
    ledger = routines.routines_dir() / "shipped.json"
    if damage == "corrupt":
        ledger.write_text(ledger.read_text()[:-20])
    elif damage == "not an object":
        ledger.write_text("[]\n")
    kept = ledger.read_bytes()
    before = _snapshot(routines.routines_dir())
    if damage == "unreadable":
        ledger.chmod(0o000)
    try:
        outcomes = {o.name: o for o in routine_templates.install(now=NOW)}
        code = cli.main(["routine", "install"])
    finally:
        ledger.chmod(0o644)

    assert ledger.read_bytes() == kept
    assert _snapshot(routines.routines_dir()) == before
    assert {o.action for o in outcomes.values()} == {"blocked"}
    assert str(ledger) in outcomes["weekly"].line
    assert "nothing was installed or changed; repair it" in outcomes["weekly"].line
    assert code == 1
    assert capsys.readouterr().out.count("not installed;") == 2


def test_an_entry_that_is_not_an_object_still_counts_as_installed(root) -> None:
    _template(root, "weekly")
    routines.routines_dir().mkdir(parents=True)
    (routines.routines_dir() / "shipped.json").write_text('{"installed": {"weekly": "2026-12-01"}}')

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.line.startswith("weekly: skipped; it was installed on an earlier date")


def _fail_ledger_write(monkeypatch, which: int):
    """Make the ``which``-th ledger write (1: the intent, 2: the completed record) fail."""
    real = routine_templates._write_json
    seen = []

    def write(path, data):
        if path.name == routine_templates.LEDGER:
            seen.append(path)
            if len(seen) == which:
                raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(routine_templates, "_write_json", write)


@pytest.mark.parametrize("which", [1, 2])
def test_an_install_the_ledger_cannot_record_leaves_no_live_routine(
    root, monkeypatch, which
) -> None:
    _template(root, "hourly", schedule=HOURLY)
    _fail_ledger_write(monkeypatch, which)

    [outcome] = routine_templates.install(enable_schedules=True, now=NOW)

    assert outcome.action == "not_installed"
    assert outcome.line == "hourly: not installed; [Errno 28] No space left on device"
    assert sorted(p.name for p in routines.routines_dir().iterdir()) == (
        [] if which == 1 else ["shipped.json"]
    )
    assert "hourly" not in routine_templates.ledger()
    assert routines.start_due(init_db(), NOW) == []


def test_an_install_killed_after_its_folder_went_in_place_is_completed(root) -> None:
    """What a kill between the folder and the completed record leaves: an intent and a
    folder. The next install completes the record, so a later removal sticks."""
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    ledger = routines.routines_dir() / "shipped.json"
    data = json.loads(ledger.read_text())
    data["installed"]["weekly"]["state"] = "installing"
    ledger.write_text(json.dumps(data))

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "left_alone"
    assert routine_templates.ledger()["weekly"]["state"] == "installed"
    shutil.rmtree(routines.routines_dir() / "weekly")
    [after] = routine_templates.install(now=NOW)
    assert after.action == "skipped"


def test_an_intent_with_no_folder_is_not_installed_by_itself(root) -> None:
    _template(root, "weekly")
    routines.routines_dir().mkdir(parents=True)
    entry = {"state": "installing", "digest": "", "at": NOW.isoformat()}
    (routines.routines_dir() / "shipped.json").write_text(
        json.dumps({"installed": {"weekly": entry}})
    )

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.line == (
        "weekly: skipped; not installed: an earlier install of it did not finish; "
        "`mm routine install weekly` adds it."
    )


def test_a_leftover_from_a_cut_short_install_is_removed_and_said(root) -> None:
    _template(root, "weekly")
    leftover = routines.routines_dir() / ".weekly.0a1b2c3d.installing"
    shutil.copytree(root / "weekly", leftover)
    assert [name for name, _, _ in routines.list_routines()] == []

    outcomes = routine_templates.install(now=NOW)

    assert outcomes[0].line == (
        "weekly: removed .weekly.0a1b2c3d.installing, left by an install that was cut short."
    )
    assert outcomes[1].action == "installed"
    assert not leftover.exists()
    assert [name for name, _, _ in routines.list_routines()] == ["weekly"]


def test_a_template_folder_without_a_manifest_gets_a_line(root) -> None:
    (root / "weekly" / "scripts").mkdir(parents=True)

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.line == (
        "weekly: not installed; the shipped template does not load: it has no routine.json"
    )


def test_a_dry_run_in_an_empty_home_creates_nothing(root, capsys) -> None:
    _template(root, "weekly")
    assert not mm_home().exists()

    assert cli.main(["routine", "install", "--dry-run"]) == 0

    assert capsys.readouterr().out.startswith("dry run: routine weekly: installed")
    assert not mm_home().exists()
    assert not db_path().exists()


# --------------------------------------------------------------------------- setup carries on


@pytest.mark.parametrize("trouble", ["routines folder", "user's file", "ledger entry"])
def test_nothing_in_the_routine_step_ends_setup(setup_ready, capsys, trouble) -> None:
    _setup(capsys)
    _template(setup_ready, "weekly")
    folder = routines.routines_dir()
    locked = None
    if trouble == "routines folder":
        folder.mkdir(parents=True, exist_ok=True)
        locked, expect = folder, "routine weekly: not installed; the routines folder cannot be used"
    elif trouble == "user's file":
        routine_templates.install(now=NOW)
        locked, expect = folder / "weekly" / "scripts" / "collect.py", "your copy could not be read"
    else:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "shipped.json").write_text('{"installed": {"weekly": 7}}')
        expect = "routine weekly: skipped; it was installed on an earlier date"
    if locked is not None:
        locked.chmod(0o000)
    try:
        out = _setup(capsys)
    finally:
        if locked is not None:
            locked.chmod(0o755)

    assert expect in out
    assert "Traceback" not in out
    assert len([line for line in out.splitlines() if line.startswith("routine")]) == 1


def test_a_failure_the_install_does_not_expect_is_still_one_line(
    setup_ready, capsys, monkeypatch
) -> None:
    _setup(capsys)

    def boom(**_):
        raise RuntimeError("something unforeseen")

    monkeypatch.setattr(routine_templates, "install", boom)

    out = _setup(capsys)

    assert "routines: the shipped routines were not installed: something unforeseen" in out


# ------------------------------------------------------------------- before a template ships


def test_emptying_a_paused_copys_state_never_switches_it_on(root) -> None:
    _template(root, "nightly", schedule=WEEKLY)
    routine_templates.install(now=NOW)
    routine = routines.load("nightly")
    assert routines.schedule_state(routine)["paused"] is True

    shutil.rmtree(routine.folder / "state")
    (routine.folder / "state").mkdir()

    assert routines.schedule_state(routine)["paused"] is True
    assert routines.due_status(init_db(), routine, NOW)["reason"] == "paused"


@pytest.mark.parametrize(
    "lose",
    [
        "state emptied",
        "older record and state emptied",
        "record and database gone and state emptied",
        "pause made while the record could not be read, then state emptied",
    ],
)
def test_a_shipped_copy_runs_only_on_a_recorded_on(root, lose, capsys) -> None:
    """One rule: a shipped copy is active only when its state says "paused": false in so
    many words. Nothing readable means paused, said once by `mm routine due`."""
    _template(root, "nightly", schedule=WEEKLY)
    routine_templates.install(enable_schedules=True, now=NOW)
    routine = routines.load("nightly")
    assert routines.schedule_state(routine)["paused"] is False, "a new home's recorded on"
    ledger = routines.routines_dir() / routine_templates.LEDGER
    if lose.startswith("older record"):
        entry = json.loads(ledger.read_text())["installed"]["nightly"]
        older = {k: entry[k] for k in ("state", "digest", "at")}
        ledger.write_text(json.dumps({"installed": {"nightly": older}}))
    if lose.startswith("record and database"):
        ledger.unlink()
        for path in (db_path(), Path(f"{db_path()}-wal"), Path(f"{db_path()}-shm")):
            path.unlink(missing_ok=True)
    if lose.startswith("pause made"):
        good = ledger.read_text()
        ledger.write_text("{not json")
        assert routines.set_paused(routine, True) is True
        ledger.write_text(good)
    shutil.rmtree(routine.folder / "state")

    assert routines.due_status(init_db(), routine, NOW)["reason"] == "paused"
    capsys.readouterr()
    assert cli.main(["routine", "due"]) == 0
    first = capsys.readouterr().out
    assert "nightly: its schedule state was lost" in first
    assert "`mm routine resume nightly` switches it back on" in first
    assert cli.main(["routine", "due"]) == 0
    assert "state was lost" not in capsys.readouterr().out, "said once"
    assert routines.schedule_state(routine)["paused"] is True


def test_a_users_own_routine_keeps_no_file_means_on(root) -> None:
    """Only a manifest that says "shipped": true is read the other way round; a routine
    made in the home never says it, even when copied from a template's manifest."""
    spec = _spec("mine", schedule=WEEKLY)
    mine = routines.scaffold("mine", "Mine", "My own.", spec)
    assert "shipped" not in json.loads((mine.folder / "routine.json").read_text())
    shutil.rmtree(mine.folder / "state")
    assert routines.schedule_state(routines.load("mine"))["paused"] is False


def test_a_template_must_say_it_is_shipped(root) -> None:
    folder = _template(root, "nightly", schedule=WEEKLY)
    spec = json.loads((folder / "routine.json").read_text())
    del spec["shipped"]
    (folder / "routine.json").write_text(json.dumps(spec))

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "not_installed" and '"shipped": true' in outcome.line
    assert not (routines.routines_dir() / "nightly").exists()


def test_a_deleted_record_never_brings_a_removed_routine_back(root) -> None:
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    shutil.rmtree(routines.routines_dir() / "weekly")
    ledger = routines.routines_dir() / routine_templates.LEDGER
    ledger.unlink()

    [outcome] = routine_templates.install(now=NOW)

    assert outcome.action == "skipped"
    assert "you removed it, so it stays removed" in outcome.line
    assert not (routines.routines_dir() / "weekly").exists()
    assert "weekly" in json.loads(ledger.read_text())["installed"], "the file is written again"
    # The whole routines folder gone (copy, record and all): still not back.
    shutil.rmtree(routines.routines_dir())
    assert routine_templates.install(now=NOW)[0].action == "skipped"


@pytest.mark.integration
def test_mm_routine_remove_takes_a_routine_out_and_a_shipped_one_stays_out(root, capsys) -> None:
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    conn = init_db()
    routine = routines.load("weekly")
    done = routines.advance(conn, routines.start_run(conn, routine, {})["run_id"])
    assert done["status"] == "succeeded"
    capsys.readouterr()

    assert cli.main(["routine", "remove", "weekly"]) == 0

    out = capsys.readouterr().out
    assert (
        "weekly removed: its folder was moved to" in out
        and "Nothing was deleted" in out
        and "1 run(s) stay in the history" in out
    )
    assert "stays removed through updates" in out
    assert not (routines.routines_dir() / "weekly").exists()
    [moved] = list(routine_templates.removed_dir().iterdir())
    assert (moved / "routine.json").is_file(), "moved aside, not deleted"
    assert routines.run_count(conn, "weekly") == 1
    assert routine_templates.install(now=NOW)[0].action == "skipped"
    assert cli.main(["routine", "remove", "weekly"]) == 1
    assert "no routine 'weekly'" in capsys.readouterr().err


def test_mm_routine_remove_waits_for_a_running_run_and_closes_a_waiting_one(root, capsys) -> None:
    routines.scaffold("mine", "Mine", "My own.")
    conn = init_db()
    running = routines.start_run(conn, routines.load("mine"), {})
    assert cli.main(["routine", "remove", "mine"]) == 1
    assert "running its scripts" in capsys.readouterr().err
    assert (routines.routines_dir() / "mine").is_dir()
    conn.execute(
        "UPDATE routine_runs SET status = 'waiting' WHERE run_id = ?", (running["run_id"],)
    )
    conn.commit()

    assert cli.main(["routine", "remove", "mine"]) == 0

    assert "closed as set aside" in capsys.readouterr().out
    assert routines.get_run(conn, running["run_id"])["status"] == "failed"
    assert not (routines.routines_dir() / "mine").exists()


def test_installs_at_the_same_time_lose_no_record(root) -> None:
    import threading

    names = [f"t{n}" for n in range(6)]
    for name in names:
        _template(root, name)
    start = threading.Barrier(len(names))
    errors: list[BaseException] = []

    def one(name: str) -> None:
        try:
            start.wait()
            routine_templates.install(now=NOW, names=[name])
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=one, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert not errors
    assert sorted(routine_templates.ledger()) == names
    on_disk = json.loads((routines.routines_dir() / routine_templates.LEDGER).read_text())
    assert sorted(on_disk["installed"]) == names


def test_removing_a_shipped_routine_that_never_ran_is_remembered(root) -> None:
    """Without a run, only the record keeps it out: the "ran here before" rule cannot."""
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    conn = init_db()
    assert routines.run_count(conn, "weekly") == 0
    shutil.rmtree(routines.load("weekly").folder / "state")  # the marker is gone too
    routine_templates._write_ledger({})  # and the record, in the file and the database

    routine_templates.remove(conn, "weekly", now=NOW)

    assert routine_templates.ledger()["weekly"]["state"] == routine_templates.INSTALLED
    assert routine_templates.install(now=NOW)[0].action == "skipped"
    # Record gone from the file and the database: the folder moved aside still says so.
    (routines.routines_dir() / routine_templates.LEDGER).unlink()
    for path in (db_path(), Path(f"{db_path()}-wal"), Path(f"{db_path()}-shm")):
        path.unlink(missing_ok=True)
    [outcome] = routine_templates.install(now=NOW)
    assert outcome.action == "skipped" and "you removed it" in outcome.line
    assert not (routines.routines_dir() / "weekly").exists()


@pytest.mark.parametrize("name", ["..", "../x", "a/b", "/etc", "", ".", "Weekly", "a b", "x\n"])
def test_mm_routine_remove_refuses_a_name_that_is_no_routine(root, name) -> None:
    _template(root, "weekly")
    routine_templates.install(now=NOW)
    with pytest.raises(routines.RoutineError, match="no routine"):
        routine_templates.remove(init_db(), name, now=NOW)
    assert (routines.routines_dir() / "weekly").is_dir()
    assert not routine_templates.removed_dir().exists()


def test_mm_routine_remove_calls_a_link_a_link_and_leaves_its_target(root, tmp_path) -> None:
    real = routines.scaffold("mine", "Mine", "My own.").folder
    elsewhere = tmp_path / "elsewhere"
    real.rename(elsewhere)
    (routines.routines_dir() / "mine").symlink_to(elsewhere)
    with pytest.raises(routines.RoutineError, match="mine is a link to"):
        routine_templates.remove(init_db(), "mine", now=NOW)
    assert (elsewhere / "routine.json").is_file()
    assert (routines.routines_dir() / "mine").is_symlink()


@pytest.mark.integration
def test_a_remove_that_cannot_move_the_folder_leaves_the_waiting_run_alone(root, capsys) -> None:
    conn = init_db()
    spec = _spec("judged")
    spec["steps"].append(
        {"id": "judge", "type": "judgment", "input": "collect.json", "output": "j.json",
         "prompt": "Judge it."}
    )  # fmt: skip
    mine = routines.scaffold("judged", "Judged", "Mine.", spec)
    (mine.folder / "scripts" / "collect.py").write_text(_SCRIPT)
    row = routines.advance(conn, routines.start_run(conn, routines.load("judged"))["run_id"])
    assert row["status"] == "waiting", row["error"]
    routine_templates.removed_dir().write_text("in the way")

    assert cli.main(["routine", "remove", "judged"]) == 1

    assert (routines.routines_dir() / "judged").is_dir()
    assert routines.get_run(conn, row["run_id"])["status"] == "waiting"


# ------------------------------------------------------------------------- an update

_REPO = Path(__file__).resolve().parents[1]

#: Stands in for uv: no sync and no network; `uv run --project ROOT python ...` runs
#: the suite's own Python, so ./bin/install runs end to end in a scratch checkout.
_FAKE_UV = '#!/bin/sh\nif [ "$1" = sync ]; then exit 0; fi\nshift 4\nexec "{python}" "$@"\n'


@pytest.fixture
def checkout(tmp_path, mm_home):
    """A scratch copy of this checkout's bin/ and src/, its templates the test's own."""
    root = tmp_path / "checkout"
    (root / "bin").mkdir(parents=True)
    for name in ("install", "mm"):
        shutil.copy2(_REPO / "bin" / name, root / "bin" / name)
    shutil.copytree(
        _REPO / "src" / "middle_manager",
        root / "src" / "middle_manager",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    templates = root / "src" / "middle_manager" / "routine_templates"
    shutil.rmtree(templates)
    templates.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(_FAKE_UV.format(python=sys.executable))
    uv.chmod(0o755)
    return root, templates, tools


def _update(checkout) -> subprocess.CompletedProcess:
    """Run the scratch checkout's ./bin/install, as an update does."""
    root, _, tools = checkout
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        [str(root / "bin" / "install")],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _routine_lines(done: subprocess.CompletedProcess) -> list[str]:
    out = (done.stdout + done.stderr).splitlines()
    return [line for line in out if "routine" in line]


@pytest.mark.integration
def test_an_update_installs_a_shipped_routine_paused(checkout) -> None:
    """The home is in use and has no routines folder: the routine arrives, paused."""
    _, templates, _ = checkout
    _template(templates, "weekly", schedule=WEEKLY)
    init_db().close()
    assert not routines.routines_dir().exists()

    done = _update(checkout)

    assert done.returncode == 0, done.stderr
    assert _routine_lines(done) == [
        "[install] routine weekly: installed (The weekly routine). Its schedule (Every 7 days, "
        "9am to 5pm Pacific) is paused, so nothing runs until "
        "`mm routine resume weekly`. `mm routine remove weekly` takes it out."
    ]
    assert routines.schedule_state(routines.load("weekly"))["paused"] is True
    assert "weekly" in routine_templates.ledger()

    # A second update leaves it alone.
    again = _update(checkout)
    assert again.returncode == 0, again.stderr
    assert _routine_lines(again) == [
        "[install] routine weekly: left alone; installed from the shipped template."
    ]


def test_an_update_never_brings_back_a_removed_routine(checkout) -> None:
    _, templates, _ = checkout
    _template(templates, "weekly")
    init_db().close()
    assert _update(checkout).returncode == 0
    conn = init_db()
    routine_templates.remove(conn, "weekly", now=NOW)
    conn.close()

    done = _update(checkout)

    assert done.returncode == 0, done.stderr
    [line] = _routine_lines(done)
    assert line.startswith("[install] routine weekly: skipped; it was installed on ")
    assert "you removed it, so it stays removed" in line
    assert not (routines.routines_dir() / "weekly").exists()


@pytest.mark.parametrize("trouble", ["a broken template", "an unreadable ledger", "mm fails"])
def test_nothing_in_the_routine_step_fails_the_install(checkout, trouble) -> None:
    root, templates, _ = checkout
    _template(templates, "weekly")
    init_db().close()
    if trouble == "a broken template":
        (_template(templates, "broken") / "scripts" / "collect.py").unlink()
        expect = "[install] routine broken: not installed; the shipped template does not load"
    elif trouble == "an unreadable ledger":
        routines.routines_dir().mkdir(parents=True)
        (routines.routines_dir() / routine_templates.LEDGER).write_text("{not json")
        expect = "[install] routine weekly: not installed; "
    else:
        (root / "src" / "middle_manager" / "__main__.py").write_text(
            "raise RuntimeError('something unforeseen')\n"
        )
        expect = "[install] WARNING: routines: the shipped routines were not checked: "

    done = _update(checkout)

    assert done.returncode == 0, done.stderr
    assert "[install] environment ready" in done.stdout
    assert "Traceback" not in done.stdout + done.stderr
    lines = _routine_lines(done)
    assert any(line.startswith(expect) for line in lines), lines
    if trouble == "a broken template":
        assert len(lines) == 2  # one line each, and the good one still installs
        assert (routines.routines_dir() / "weekly").is_dir()
    else:
        assert len(lines) == 1


def test_an_update_leaves_a_new_home_to_setup(checkout) -> None:
    """Nothing is written, so `mm setup` still sees a new home and switches schedules on."""
    _, templates, _ = checkout
    _template(templates, "weekly", schedule=WEEKLY)

    done = _update(checkout)

    assert done.returncode == 0, done.stderr
    assert _routine_lines(done) == [
        "[install] routines: a new home; `mm setup` installs the shipped routines"
    ]
    assert not mm_home().exists()


def test_the_update_step_is_not_the_manager_checking_in() -> None:
    from middle_manager.command_center import wake

    assert not wake.is_checkin(["routine", "install", "--update"])
    assert wake.is_checkin(["routine", "install"])


def test_doctor_says_how_many_shipped_routines_the_home_was_offered(root, monkeypatch) -> None:
    from middle_manager.setup import doctor

    monkeypatch.setattr(doctor, "discover", lambda: _fake_report(["claude"]))
    _template(root, "weekly")
    _template(root, "nightly")
    init_db().close()
    routine_templates.install(now=NOW, names=["weekly"])

    text = doctor.render_text(doctor.collect())

    assert (
        "Shipped routines: this home was offered 1 of 2; never offered: nightly "
        "(`mm routine install nightly` adds it)"
    ) in text

    routine_templates.install(now=NOW)
    assert "Shipped routines: this home was offered 2 of 2\n" in doctor.render_text(
        doctor.collect()
    )
