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
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from middle_manager import cli
from middle_manager.command_center import routine_templates, routines
from middle_manager.paths import config_path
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
        "weekly: skipped; it was installed on 2026-12-07 and you removed it, so it stays removed."
    )
    assert not (routines.routines_dir() / "weekly").exists()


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
        "Pacific) is paused, so nothing runs until `mm routine resume nightly`."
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
        "session's heartbeat runs. `mm routine pause nightly` stops it."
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
    assert len(found) == 5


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
