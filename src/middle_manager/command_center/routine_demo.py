"""Two made-up routines for ``mm app demo``, with past runs, and no real service anywhere.

- **Weekly dependency freshness** is all scripts: one reads a bundled sample of
  a package registry (a different week each run, kept in its state), the next
  compares it with a bundled lockfile. Its view has stats, a table and a compare
  section, and its last runs are getting slower, so the trend shows red.
- **Morning PR triage** has one judgment step: a script picks the pull requests
  not seen before from a bundled sample, and the manager sorts them. Its view is
  a list and a timeline, and its newest run (started from the app) waits on the
  manager.

The scripts really run; only the timings and the dates are invented afterwards.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from middle_manager.command_center import routines

_DEPS_COLLECT = '''"""Read this week's sample registry; remember which week comes next."""

import json
import os
from pathlib import Path

here = Path(os.environ["MM_ROUTINE_DIR"])
state = Path(os.environ["MM_STATE_DIR"]) / "week.json"
week = json.loads(state.read_text())["next"] if state.exists() else 0
weeks = json.loads((here / "sample" / "registry.json").read_text())["weeks"]
locked = json.loads((here / "sample" / "lockfile.json").read_text())
out = {"week": week + 1, "latest": weeks[week % len(weeks)], "locked": locked}
Path(os.environ["MM_STEP_OUTPUT"]).write_text(json.dumps(out))
state.write_text(json.dumps({"next": week + 1}))
'''

_DEPS_REPORT = '''"""Mark each package current, a minor bump behind, or a major one."""

import json
import os
from pathlib import Path

data = json.loads(Path(os.environ["MM_PREV_OUTPUT"]).read_text())
major_only = os.environ.get("MM_INPUT_MAJOR_ONLY") == "true"
packages = []
for name, have in sorted(data["locked"].items()):
    latest = data["latest"].get(name, have)
    if latest == have:
        status = "current"
    elif latest.split(".")[0] != have.split(".")[0]:
        status = "major"
    else:
        status = "minor"
    packages.append(
        {
            "name": name,
            "locked": have,
            "latest": latest,
            "status": status,
            "url": f"https://example.test/packages/{name}",
        }
    )
counts = {s: sum(1 for p in packages if p["status"] == s) for s in ("current", "minor", "major")}
counts["total"] = len(packages)
shown = [p for p in packages if p["status"] == "major"] if major_only else packages
summary = (
    f"Week {data['week']}: {counts['major']} major and {counts['minor']} minor update(s) "
    f"out of {counts['total']} packages"
)
out = {"summary": summary, "counts": counts, "packages": shown}
Path(os.environ["MM_OUTPUT"]).write_text(json.dumps(out, indent=2))
'''

_DEPS_SKILL = """---
name: dependency-freshness
description: >-
  Every week, show which of the app's dependencies are behind, and by how much.
---

# Weekly dependency freshness

The user asks every Monday which packages are out of date. This routine answers
it without a model: it is all scripts.

## What the scripts do

- `collect` reads the registry's latest versions (here a bundled sample, one
  week per run; `state/week.json` remembers which week is next) and the lockfile.
- `report` marks each package current, a minor bump behind, or a major one, and
  writes the counts and the table.

## What only the model decides

Nothing. If the user starts asking "which of these is risky to bump", that is a
judgment step to add, with only the major bumps as its input.

## What a good result looks like

The stats say at a glance whether anything needs attention this week; the
compare section says what changed since last week. It should take under a
minute; it is getting slower, so the registry read should be cached in `state/`.
"""

_TRIAGE_COLLECT = '''"""Today's open pull requests that no earlier run has seen, newest first."""

import json
import os
from pathlib import Path

here = Path(os.environ["MM_ROUTINE_DIR"])
state = Path(os.environ["MM_STATE_DIR"]) / "seen.json"
seen = json.loads(state.read_text()) if state.exists() else {"day": 0, "ids": []}
days = json.loads((here / "sample" / "prs.json").read_text())["days"]
limit = int(os.environ.get("MM_INPUT_LIMIT") or 10)
today = days[seen["day"] % len(days)]
fresh = [p for p in today if p["id"] not in seen["ids"]][:limit]
Path(os.environ["MM_STEP_OUTPUT"]).write_text(json.dumps({"prs": fresh}, indent=2))
seen["ids"] += [p["id"] for p in fresh]
seen["day"] += 1
state.write_text(json.dumps(seen))
'''

_TRIAGE_SKILL = """---
name: morning-pr-triage
description: >-
  Every morning, sort the pull requests waiting on the user's review into now,
  today and later, with one line each on why.
---

# Morning PR triage

## What the scripts do

`collect` reads the open pull requests (here a bundled sample) and keeps only the
ones no earlier run has seen (`state/seen.json`), so the judgment step never reads
one twice.

## What only the model decides

`triage` reads `collect.json` and writes `triage.json`: for each pull request a
`priority` of `now`, `today` or `later` and one line saying why, plus a short
timeline of the morning. The small model tier is enough: it reads titles, sizes
and labels, not diffs.

## What a good result looks like

The `now` items are the ones blocking someone else; the summary names how many.
"""


def _write(folder: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _manifest_deps() -> dict:
    return {
        "name": "dependency-freshness",
        "title": "Weekly dependency freshness",
        "goal": "Which of the web app's dependencies are behind this week, and by how much.",
        "inputs": [
            {
                "name": "major_only",
                "type": "boolean",
                "label": "Major updates only",
                "default": False,
                "help": "Show only the packages a major version behind.",
            }
        ],
        "steps": [
            {
                "id": "collect",
                "type": "script",
                "run": ["python3", "scripts/collect.py"],
                "timeout": 60,
            },
            {
                "id": "report",
                "type": "script",
                "run": ["python3", "scripts/report.py"],
                "timeout": 30,
            },
        ],
        "outputs": {"summary": "string", "counts": "object", "packages": "list"},
        "view": {
            "sections": [
                {
                    "type": "stats",
                    "items": [
                        {"label": "Packages", "path": "counts.total"},
                        {"label": "Up to date", "path": "counts.current", "tone": "good"},
                        {"label": "Minor behind", "path": "counts.minor", "tone": "warn"},
                        {"label": "Major behind", "path": "counts.major", "tone": "risk"},
                    ],
                },
                {
                    "type": "table",
                    "title": "Every package",
                    "path": "packages",
                    "columns": [
                        {"key": "name", "label": "Package", "link": "url"},
                        {"key": "locked", "label": "Locked"},
                        {"key": "latest", "label": "Latest"},
                        {
                            "key": "status",
                            "label": "Status",
                            "tones": {"current": "good", "minor": "warn", "major": "risk"},
                        },
                    ],
                },
                {
                    "type": "compare",
                    "title": "Since last week",
                    "path": "packages",
                    "key": "name",
                    "fields": ["latest", "status"],
                },
            ]
        },
        "efficiency": {"expected_seconds": 40, "model_tier": "small"},
    }


def _manifest_triage() -> dict:
    return {
        "name": "morning-pr-triage",
        "title": "Morning PR triage",
        "goal": "Which pull requests to review first this morning, and why.",
        "inputs": [
            {
                "name": "limit",
                "type": "integer",
                "label": "At most",
                "default": 10,
                "help": "How many new pull requests to triage.",
            }
        ],
        "steps": [
            {
                "id": "collect",
                "type": "script",
                "run": ["python3", "scripts/collect.py"],
                "timeout": 60,
            },
            {
                "id": "triage",
                "type": "judgment",
                "prompt": "Give each pull request a priority (now, today or later) and one "
                "line on why; add a short timeline of the morning.",
                "input": "collect.json",
                "output": "triage.json",
            },
        ],
        "outputs": {"summary": "string", "queue": "list", "events": "list"},
        "view": {
            "sections": [
                {
                    "type": "list",
                    "title": "Review queue",
                    "path": "queue",
                    "item": {
                        "title": "title",
                        "meta": "meta",
                        "body": "why",
                        "link": "url",
                        "tone": "priority",
                    },
                    "tones": {"now": "risk", "today": "warn", "later": "todo"},
                    "empty": "Nothing new to review.",
                },
                {
                    "type": "timeline",
                    "title": "This morning",
                    "path": "events",
                    "item": {"when": "at", "title": "title", "body": "body"},
                },
            ]
        },
        "efficiency": {"expected_seconds": 90, "model_tier": "small"},
        "schedule": {
            "every": "1d",
            "between": {"start": "07:00", "end": "10:00", "tz": "America/Los_Angeles"},
        },
    }


_PKGS = {
    "http-client": "4.2.0",
    "date-utils": "2.9.1",
    "yaml-parser": "6.0.3",
    "test-runner": "8.1.0",
    "image-resize": "1.4.2",
    "auth-tokens": "3.3.0",
}
_WEEKS = [
    {**_PKGS, "date-utils": "2.10.0"},
    {**_PKGS, "date-utils": "2.10.0", "test-runner": "9.0.0"},
    {**_PKGS, "date-utils": "2.10.1", "test-runner": "9.0.1", "http-client": "4.3.0"},
    {
        **_PKGS,
        "date-utils": "2.10.1",
        "test-runner": "9.1.0",
        "http-client": "5.0.0",
        "image-resize": "1.4.3",
    },
]

_EX = "https://example.test/acme/web-app/pull"
_PRS = [
    [
        {
            "id": 71,
            "title": "Fix the share link expiry",
            "author": "Ana Lima",
            "size": "+40 −12",
            "labels": ["bug"],
            "url": f"{_EX}/71",
        },
        {
            "id": 72,
            "title": "Bump the test runner to 9",
            "author": "a bot",
            "size": "+3 −3",
            "labels": ["dependencies"],
            "url": f"{_EX}/72",
        },
    ],
    [
        {
            "id": 73,
            "title": "Search results paging",
            "author": "Ben Ortiz",
            "size": "+210 −35",
            "labels": ["feature"],
            "url": f"{_EX}/73",
        },
        {
            "id": 74,
            "title": "Copy edits on the share dialog",
            "author": "Ana Lima",
            "size": "+8 −8",
            "labels": [],
            "url": f"{_EX}/74",
        },
    ],
    [
        {
            "id": 75,
            "title": "Access check for shared searches",
            "author": "Ben Ortiz",
            "size": "+320 −40",
            "labels": ["blocks-launch"],
            "url": f"{_EX}/75",
        },
        {
            "id": 76,
            "title": "Flaky date test",
            "author": "Ana Lima",
            "size": "+5 −2",
            "labels": ["tests"],
            "url": f"{_EX}/76",
        },
        {
            "id": 77,
            "title": "Weekly email template",
            "author": "Ben Ortiz",
            "size": "+150 −0",
            "labels": ["feature"],
            "url": f"{_EX}/77",
        },
    ],
]
_PRIORITY = {71: "now", 72: "later", 73: "today", 74: "later", 75: "now", 76: "today", 77: "later"}
_WHY = {
    71: "Users hit expired links today; small and already reviewed once.",
    72: "A tool bump with green checks; it can wait for the weekly batch.",
    73: "Large but self-contained; give it a proper read this afternoon.",
    74: "Copy only. Approve when convenient.",
}


def _triage(collect: dict) -> dict:
    queue = [
        {
            "title": f"#{p['id']} {p['title']}",
            "meta": f"{p['author']} · {p['size']}"
            + (f" · {', '.join(p['labels'])}" if p["labels"] else ""),
            "why": _WHY.get(p["id"], "Worth a look today."),
            "priority": _PRIORITY[p["id"]],
            "url": p["url"],
        }
        for p in collect["prs"]
    ]
    now = sum(1 for q in queue if q["priority"] == "now")
    return {
        "summary": f"{len(queue)} new pull request(s); {now} to review now",
        "queue": queue,
        "events": [
            {"at": "07:00", "title": "Collected", "body": f"{len(queue)} new since yesterday."},
            {"at": "07:01", "title": "Sorted", "body": f"{now} now, the rest later today."},
        ],
    }


def _backdate(conn: sqlite3.Connection, run_id: str, start: datetime, seconds: float) -> None:
    row = routines.get_run(conn, run_id)
    steps = routines.steps_of(row)
    share = seconds / max(1, len(steps))
    at = start
    for s in steps:
        if s["status"] in ("ok", "failed", "timed_out"):
            s["started_at"] = at.isoformat(timespec="seconds")
            s["seconds"] = round(share, 1)
            at += timedelta(seconds=share)
        elif s["status"] == "waiting":
            s["started_at"] = at.isoformat(timespec="seconds")
    finished = (start + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    done = row["status"] in ("succeeded", "failed")
    conn.execute(
        "UPDATE routine_runs SET started_at = ?, finished_at = ?, duration_s = ?, steps = ?, "
        "updated_at = ? WHERE run_id = ?",
        (
            start.isoformat(timespec="seconds"),
            finished if done else None,
            seconds if done else None,
            json.dumps(steps),
            start.isoformat(timespec="seconds"),
            run_id,
        ),
    )
    conn.commit()


def seed(conn: sqlite3.Connection) -> dict[str, str]:
    """Write the two routines and run them a few times; returns the waiting run's id."""
    root = routines.routines_dir()
    deps = root / "dependency-freshness"
    _write(
        deps,
        {
            "routine.json": json.dumps(_manifest_deps(), indent=2),
            "SKILL.md": _DEPS_SKILL,
            "scripts/collect.py": _DEPS_COLLECT,
            "scripts/report.py": _DEPS_REPORT,
            "sample/registry.json": json.dumps({"weeks": _WEEKS}, indent=2),
            "sample/lockfile.json": json.dumps(_PKGS, indent=2),
        },
    )
    (deps / "state").mkdir(exist_ok=True)
    triage = root / "morning-pr-triage"
    _write(
        triage,
        {
            "routine.json": json.dumps(_manifest_triage(), indent=2),
            "SKILL.md": _TRIAGE_SKILL,
            "scripts/collect.py": _TRIAGE_COLLECT,
            "sample/prs.json": json.dumps({"days": _PRS}, indent=2),
        },
    )
    (triage / "state").mkdir(exist_ok=True)

    today = datetime.now(UTC).replace(hour=7, minute=0, second=0, microsecond=0)
    if today > datetime.now(UTC):
        today -= timedelta(days=1)

    routine = routines.load("dependency-freshness")
    for weeks_ago, seconds in ((3, 31.0), (2, 33.5), (1, 44.0), (0, 52.5)):
        row = routines.start_run(conn, routine, {}, started_by="cli" if weeks_ago else "app")
        row = routines.advance(conn, row["run_id"])
        _backdate(conn, row["run_id"], today - timedelta(days=7 * weeks_ago, hours=1), seconds)

    routine = routines.load("morning-pr-triage")
    for days_ago, seconds, tokens, cost in ((2, 78.0, 4100, 0.0049), (1, 84.0, 5200, 0.0061)):
        row = routines.start_run(conn, routine, {}, started_by="schedule")
        row = routines.advance(conn, row["run_id"])
        run_dir = Path(row["run_dir"])
        result = _triage(json.loads((run_dir / "collect.json").read_text()))
        (run_dir / "triage.json").write_text(json.dumps(result, indent=2))
        routines.finish_run(
            conn,
            row["run_id"],
            output=run_dir / "triage.json",
            summary=result["summary"],
            tokens=tokens,
            cost=cost,
            model="claude-haiku-4-5",
        )
        _backdate(conn, row["run_id"], today - timedelta(days=days_ago), seconds)
    row = routines.start_run(conn, routine, {}, started_by="app")
    row = routines.advance(conn, row["run_id"])
    _backdate(conn, row["run_id"], today, 3.0)
    return {"waiting": row["run_id"]}
