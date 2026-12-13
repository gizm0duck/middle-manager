"""Routines: work the user asks for again and again, made efficient, inspectable and repeatable.

A routine is a folder on this machine, ``<MM_HOME>/routines/<name>/``. ``.mm/`` is
gitignored and ``mm hygiene check`` refuses to commit a routine even when the
ignore is bypassed, so a user's routine never leaves the installation. Routines
Middle Manager ships are templates in the repository, copied into a home once
(see :mod:`routine_templates`). The folder holds:

- ``routine.json``, the manifest, validated like a map spec (every problem at
  once, unknown fields refused). See :func:`validate`.
- ``SKILL.md``: the judgment. The goal, what the scripts do, what only the model
  may decide, and what a good result looks like.
- ``scripts/``: the mechanical work. ``state/``: what a run leaves for the next
  one (watermarks, the last result), so nothing is read twice.
- ``runs/<run_id>/``: ``inputs.json``, each script step's output
  (``<step>.json``) and its stdout and stderr (``logs/``), each judgment step's
  output, ``output.json`` and ``summary.txt``.
- ``view.html`` (optional): a fully custom view; see ``routines_page``.

The manifest
------------
``name``, ``title``, ``goal``, ``inputs``, ``steps``, ``outputs``, ``view``,
``efficiency`` and, optionally, ``schedule``:

- an input: ``name``, ``type`` (one of :data:`INPUT_TYPES`), and optionally
  ``default``, ``choices`` (for ``choice``), ``label`` and ``help``. An input
  without a default is required.
- a ``script`` step: ``id``, ``run`` (an argument list, or a string split like a
  shell would but never run by one) and ``timeout`` in seconds. ``run[0]`` is an
  interpreter from :data:`INTERPRETERS` followed by a file in the routine folder,
  or a file in the routine folder itself.
- a ``judgment`` step: ``id``, ``prompt``, ``output`` (a file name in the run
  folder) and optionally ``input`` (a file an earlier step wrote; by default the
  previous step's output).
- ``outputs``: the top-level fields of ``output.json`` and their types
  (:data:`OUTPUT_TYPES`).
- ``view``: ``{"sections": [...]}``, how the app shows a run (see
  :func:`validate_view`).
- ``efficiency``: ``expected_seconds`` and ``model_tier``, the cheapest tier of
  :data:`MODEL_TIERS` that may do the judgment steps.
- ``schedule`` (optional): ``every`` (an interval like ``10m``, ``1h`` or ``1d``, at
  least a minute), ``between`` (a daily window ``{"start": "07:00", "end": "22:00",
  "tz": "America/Los_Angeles"}`` in an IANA timezone, never the process's own
  clock, and optionally ``"days": ["mon", "tue"]``, the weekdays it opens on) and
  ``inputs`` (the values a scheduled run uses). See :func:`due_status`. A shipped
  routine cannot know its user's timezone, so its window may say ``"tz":
  "local"``: this machine's zone (:func:`local_zone`), resolved when it loads.

Running
-------
:func:`start_run` records the run and writes its inputs; :func:`advance` runs the
script steps in order. Each is started with ``shell=False`` in the routine folder,
with a small fixed environment plus these variables, and is killed at its
timeout:

``MM_ROUTINE``, ``MM_ROUTINE_DIR``, ``MM_RUN_ID``, ``MM_RUN_DIR``, ``MM_STATE_DIR``,
``MM_INPUTS`` (the inputs file), ``MM_INPUT_<NAME>`` (each input's value),
``MM_PREV_OUTPUT`` (the previous step's output file, empty for the first step),
``MM_STEP_OUTPUT`` (where this step writes its JSON), ``MM_OUTPUT`` (the run's
``output.json``) and, for a weekly schedule, ``MM_PERIOD`` (the week the run
builds, :func:`week_start`). A shipped routine's steps (``"shipped": true``) also
get ``MM_HOME`` (the home the routine belongs to) and a ``PYTHONPATH`` naming the
Middle Manager that started the run, so ``python -m middle_manager`` in such a
step is that same Middle Manager, on that same home. A run's folder is private
to the user: folders 0700, files 0600, whatever the umask.

An input's value only ever reaches a script as an environment variable and in the
inputs file: never in its argument list, never through a shell.

At the first judgment step the run waits on the manager: ``mm routine run``
prints what to read and where to write, and a run started from the app raises
``app_routine_run``. ``mm routine continue`` runs the rest; ``mm routine finish``
closes a run whose last step is the judgment. Output is the run's ``output.json``
if a step wrote it, else the last step's output; ``summary.txt`` (or the
output's ``summary``) is the run's one-line summary.

Schedules
---------
A routine with a ``schedule`` runs when the manager session's heartbeat calls
``mm routine due --start``: there is no daemon, so schedules run only while a
session is open. A routine is due when it is not paused, the window (if any) is
open now, its interval has passed since the last run of any kind started, and no
run is in progress. A scheduled run is an ordinary run, recorded with
``started_by = "schedule"``. Whether it is paused lives in
``state/mm-schedule.json`` (:data:`SCHEDULE_STATE`), never in the manifest, so
pausing never edits the routine; when the heartbeat last asked lives in
``<MM_HOME>/routines/heartbeat.json``, so the app can say when nothing is asking.

Offering a routine
------------------
Noticing that the user keeps asking for the same thing is judgment, so it lives
in the ``routines`` skill. :func:`suggest` only puts the offer on the deck (one
card per fingerprint of its title, with Create it, Not now and Never for this),
and the answer hook scaffolds the routine or remembers "never" as a standing
decision, so the same thing is never offered again.
"""

from __future__ import annotations

import contextlib
import html
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from middle_manager import decisions, deck
from middle_manager.command_center import maps, wake
from middle_manager.paths import mm_home

INPUT_TYPES = ("string", "integer", "number", "boolean", "choice")
OUTPUT_TYPES = ("string", "number", "integer", "boolean", "list", "object", "any")
STEP_TYPES = ("script", "judgment")
MODEL_TIERS = ("small", "medium", "large")
SECTION_TYPES = ("stats", "table", "list", "timeline", "text", "map", "compare")
TONES = maps.TONES
STATUSES = ("running", "waiting", "succeeded", "failed")
#: Who starts a run: by hand from the command line or the app, or the schedule.
STARTERS = ("cli", "app", "schedule")

#: Interpreters a step may name first; ``python`` is the one running mm.
INTERPRETERS = {
    "python": sys.executable,
    "python3": sys.executable,
    "sh": "/bin/sh",
    "bash": "bash",
    "node": "node",
}
#: Where the running Middle Manager's package is: a step's ``PYTHONPATH``.
_MM_SOURCE = str(Path(__file__).resolve().parents[2])
#: The only variables a script inherits from the process that starts it.
PASSED_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ")

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
STEP_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
INPUT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,58}\.(json|md|txt)$")
RUN_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
KEY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SEGMENT = r"(?:[A-Za-z_][A-Za-z0-9_]{0,63}|\d{1,4})"
PATH = re.compile(rf"^[A-Za-z_][A-Za-z0-9_]{{0,63}}(?:\.{_SEGMENT}){{0,7}}$")
PLACEHOLDER = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")

DEFAULT_TIMEOUT = 300
MAX_TIMEOUT = 3600
MAX_STEPS = 20
MAX_INPUTS = 12
MAX_SECTIONS = 12
MAX_INPUT_TEXT = 500
MAX_VIEW_HTML = 200_000
#: How long "Not now" keeps an offer from being made again.
NOT_NOW_DAYS = 14
LIMITS = {"title": 80, "goal": 400, "label": 60, "help": 200, "prompt": 2000, "section_title": 80}

_TOP = {
    "name",
    "title",
    "goal",
    "inputs",
    "steps",
    "outputs",
    "view",
    "efficiency",
    "schedule",
    "shipped",
}
_FIELDS = {
    "input": {"name", "type", "default", "choices", "label", "help"},
    "script": {"id", "type", "run", "timeout"},
    "judgment": {"id", "type", "prompt", "input", "output"},
    "efficiency": {"expected_seconds", "model_tier"},
    "schedule": {"every", "between", "inputs"},
    "between": {"start", "end", "tz", "days"},
    "view": {"sections"},
    "stats": {"type", "title", "items"},
    "stat": {"label", "path", "tone", "unit"},
    "table": {"type", "title", "path", "columns", "empty"},
    "column": {"key", "label", "tones", "link"},
    "list": {"type", "title", "path", "item", "tones", "empty"},
    "list_item": {"title", "meta", "body", "link", "tone"},
    "timeline": {"type", "title", "path", "item", "empty"},
    "timeline_item": {"when", "title", "body"},
    "text": {"type", "title", "path"},
    "map": {"type", "title", "path"},
    "compare": {"type", "title", "path", "key", "label", "fields"},
}


class RoutineError(Exception):
    """A routine, a run or a request that cannot proceed, with every problem found."""

    def __init__(self, problems: list[str] | str) -> None:
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))

    def __str__(self) -> str:
        if len(self.problems) == 1:
            return self.problems[0]
        return "the routine has problems:\n" + "\n".join(f"- {p}" for p in self.problems)


class RoutineBusy(RoutineError):
    """A run of this routine is already running."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def routines_dir() -> Path:
    return mm_home() / "routines"


# --------------------------------------------------------------------------- validation


class _Checker:
    def __init__(self) -> None:
        self.problems: list[str] = []

    def fail(self, text: str) -> None:
        self.problems.append(text)

    def obj(self, value: Any, kind: str, where: str) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            self.fail(f"{where} must be an object")
            return None
        extra = sorted(set(value) - _FIELDS[kind])
        if extra:
            allowed = ", ".join(sorted(_FIELDS[kind]))
            self.fail(f"{where} has unknown field(s) {', '.join(extra)} (allowed: {allowed})")
        return value

    def text(self, value: Any, where: str, limit: str, *, required: bool = True) -> str:
        if value is None or (isinstance(value, str) and not value.strip()):
            if required:
                self.fail(f"{where} is required")
            return ""
        if not isinstance(value, str):
            self.fail(f"{where} must be a string")
            return ""
        value = value.strip()
        if len(value) > LIMITS[limit]:
            self.fail(f"{where} is {len(value)} characters; the limit is {LIMITS[limit]}")
        return value

    def items(self, value: Any, where: str, *, required: bool = False) -> list[Any]:
        if value is None:
            if required:
                self.fail(f"{where} is required")
            return []
        if not isinstance(value, list):
            self.fail(f"{where} must be a list")
            return []
        if required and not value:
            self.fail(f"{where} needs at least one entry")
        return value

    def match(self, value: Any, where: str, pattern: re.Pattern[str], what: str) -> str:
        if not isinstance(value, str) or not pattern.match(value):
            self.fail(f"{where} {value!r} must be {what}")
            return ""
        return value

    def path(self, value: Any, where: str, roots: set[str] | None) -> str:
        if not isinstance(value, str) or not PATH.match(value):
            self.fail(
                f"{where} {value!r} must be a path into the output like counts.outdated or "
                "items.0.name (letters, digits and _, joined by dots)"
            )
            return ""
        root = value.split(".", 1)[0]
        if roots is not None and root not in roots:
            known = ", ".join(sorted(roots)) or "none"
            self.fail(
                f"{where} {value!r} starts at {root!r}, which is not an output (outputs: {known})"
            )
        return value

    def key(self, value: Any, where: str, *, required: bool = True) -> str | None:
        if value is None and not required:
            return None
        return self.match(value, where, KEY_NAME, "a field name (letters, digits and _)")

    def tones(self, value: Any, where: str) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            self.fail(f"{where} must map values to tones")
            return {}
        out = {}
        for k, tone in value.items():
            if tone not in TONES:
                self.fail(f"{where}[{k!r}] {tone!r} must be one of {', '.join(TONES)}")
            out[str(k)] = tone
        return out


def _argv(c: _Checker, value: Any, where: str, folder: Path | None) -> list[str]:
    if isinstance(value, str):
        try:
            value = shlex.split(value)
        except ValueError as exc:
            c.fail(f"{where} cannot be split into arguments: {exc}")
            return []
    if not isinstance(value, list) or not value or not all(isinstance(a, str) for a in value):
        c.fail(f'{where} must be a list of arguments like ["python3", "scripts/collect.py"]')
        return []
    script_at = 1 if value[0] in INTERPRETERS else 0
    if script_at >= len(value):
        c.fail(f"{where} names {value[0]!r} but no script for it to run")
        return value
    script = value[script_at]
    parts = Path(script).parts
    if script.startswith(("/", "~")) or ".." in parts or not parts or "\\" in script:
        c.fail(
            f"{where} runs {script!r}; a step runs a file inside the routine folder "
            "(like scripts/collect.py), or one of the interpreters "
            f"{', '.join(sorted(INTERPRETERS))} followed by one"
        )
    elif folder is not None and not (folder / script).is_file():
        c.fail(f"{where} runs {script!r}, which is not a file in {folder}")
    return value


def _inputs(c: _Checker, value: Any) -> list[dict[str, Any]]:
    out = []
    raw = c.items(value, "inputs")
    if len(raw) > MAX_INPUTS:
        c.fail(f"a routine takes at most {MAX_INPUTS} inputs")
    for n, item in enumerate(raw):
        i = c.obj(item, "input", f"inputs[{n}]")
        if i is None:
            continue
        name = c.match(i.get("name"), f"inputs[{n}].name", INPUT_NAME, "a lowercase name")
        where = f"input {name or n!r}"
        kind = i.get("type")
        if kind not in INPUT_TYPES:
            c.fail(f"{where}.type {kind!r} must be one of {', '.join(INPUT_TYPES)}")
        choices = None
        if kind == "choice":
            choices = c.items(i.get("choices"), f"{where}.choices", required=True)
            if not all(isinstance(x, str) and x and len(x) <= 60 for x in choices):
                c.fail(f"{where}.choices must be short strings")
        elif i.get("choices") is not None:
            c.fail(f"{where}.choices only goes with type choice")
        entry = {
            "name": name,
            "type": kind,
            "label": c.text(i.get("label"), f"{where}.label", "label", required=False) or name,
            "help": c.text(i.get("help"), f"{where}.help", "help", required=False),
            "choices": choices,
            "default": None,
        }
        if i.get("default") is not None and kind in INPUT_TYPES:
            try:
                entry["default"] = coerce_value(entry, i["default"])
            except RoutineError as exc:
                c.fail(f"{where}.default: {exc}")
        out.append(entry)
    names = [x["name"] for x in out if x["name"]]
    if len(set(names)) != len(names):
        c.fail("inputs have a name more than once")
    return out


def _steps(c: _Checker, value: Any, folder: Path | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    raw = c.items(value, "steps", required=True)
    if len(raw) > MAX_STEPS:
        c.fail(f"a routine has at most {MAX_STEPS} steps")
    written = {"inputs.json"}
    for n, item in enumerate(raw):
        kind = item.get("type") if isinstance(item, dict) else None
        if kind not in STEP_TYPES:
            c.fail(f"steps[{n}].type {kind!r} must be one of {', '.join(STEP_TYPES)}")
            continue
        s = c.obj(item, kind, f"steps[{n}]")
        if s is None:
            continue
        sid = c.match(s.get("id"), f"steps[{n}].id", STEP_ID, "a short lowercase id")
        where = f"step {sid or n!r}"
        previous = out[-1]["writes"] if out else None
        if kind == "script":
            timeout = s.get("timeout", DEFAULT_TIMEOUT)
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, int | float)
                or not (0 < timeout <= MAX_TIMEOUT)
            ):
                c.fail(f"{where}.timeout must be a number of seconds from 1 to {MAX_TIMEOUT}")
                timeout = DEFAULT_TIMEOUT
            entry = {
                "id": sid,
                "type": "script",
                "run": _argv(c, s.get("run"), f"{where}.run", folder),
                "timeout": timeout,
                "writes": f"{sid}.json",
            }
        else:
            output = c.match(
                s.get("output"), f"{where}.output", FILE_NAME, "a file name like triage.json"
            )
            given = s.get("input")
            if given is None:
                source = previous or "inputs.json"
            else:
                source = c.match(
                    given, f"{where}.input", FILE_NAME, "a file name like collect.json"
                )
                if source and source not in written:
                    c.fail(
                        f"{where}.input {source!r} is not written by an earlier step "
                        f"(earlier files: {', '.join(sorted(written))})"
                    )
            entry = {
                "id": sid,
                "type": "judgment",
                "prompt": c.text(s.get("prompt"), f"{where}.prompt", "prompt"),
                "input": source,
                "output": output,
                "writes": output,
            }
        if entry["writes"] in written and entry["writes"]:
            c.fail(f"{where} writes {entry['writes']!r}, which an earlier step already writes")
        written.add(entry["writes"])
        out.append(entry)
    ids = [s["id"] for s in out if s["id"]]
    if len(set(ids)) != len(ids):
        c.fail("steps have an id more than once")
    return out


def _outputs(c: _Checker, value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        c.fail(
            'outputs is required: the fields of output.json and their types, like {"items": "list"}'
        )
        return {}
    out = {}
    for k, kind in value.items():
        if not KEY_NAME.match(str(k)):
            c.fail(f"outputs field {k!r} must be a field name (letters, digits and _)")
        if kind not in OUTPUT_TYPES:
            c.fail(f"outputs.{k} {kind!r} must be one of {', '.join(OUTPUT_TYPES)}")
        out[str(k)] = kind
    return out


def _efficiency(c: _Checker, value: Any) -> dict[str, Any]:
    e = c.obj(value, "efficiency", "efficiency") if value is not None else None
    if e is None:
        if value is None:
            c.fail("efficiency is required: the expected runtime and the cheapest model tier")
        return {"expected_seconds": None, "model_tier": "small"}
    seconds = e.get("expected_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds <= 0:
        c.fail("efficiency.expected_seconds must be a positive number of seconds")
        seconds = None
    tier = e.get("model_tier")
    if tier not in MODEL_TIERS:
        c.fail(f"efficiency.model_tier {tier!r} must be one of {', '.join(MODEL_TIERS)}")
    return {"expected_seconds": seconds, "model_tier": tier}


def _section(c: _Checker, item: Any, n: int, roots: set[str] | None) -> dict[str, Any] | None:
    kind = item.get("type") if isinstance(item, dict) else None
    if kind not in SECTION_TYPES:
        c.fail(f"view.sections[{n}].type {kind!r} must be one of {', '.join(SECTION_TYPES)}")
        return None
    s = c.obj(item, kind, f"view.sections[{n}]")
    if s is None:
        return None
    where = f"view.sections[{n}] ({kind})"
    out: dict[str, Any] = {
        "type": kind,
        "title": c.text(s.get("title"), f"{where}.title", "section_title", required=False),
    }
    if kind == "stats":
        stats = []
        for m, raw in enumerate(c.items(s.get("items"), f"{where}.items", required=True)):
            st = c.obj(raw, "stat", f"{where}.items[{m}]")
            if st is None:
                continue
            tone = st.get("tone")
            if tone is not None and tone not in TONES:
                c.fail(f"{where}.items[{m}].tone {tone!r} must be one of {', '.join(TONES)}")
            unit = st.get("unit")
            if unit is not None and (not isinstance(unit, str) or len(unit) > 12):
                c.fail(f"{where}.items[{m}].unit must be a short string like s or %")
            stats.append(
                {
                    "label": c.text(st.get("label"), f"{where}.items[{m}].label", "label"),
                    "path": c.path(st.get("path"), f"{where}.items[{m}].path", roots),
                    "tone": tone,
                    "unit": unit or "",
                }
            )
        out["items"] = stats
        return out
    out["path"] = c.path(s.get("path"), f"{where}.path", roots)
    if kind == "table":
        cols = []
        for m, raw in enumerate(c.items(s.get("columns"), f"{where}.columns", required=True)):
            col = c.obj(raw, "column", f"{where}.columns[{m}]")
            if col is None:
                continue
            key = c.key(col.get("key"), f"{where}.columns[{m}].key")
            cols.append(
                {
                    "key": key,
                    "label": c.text(
                        col.get("label"), f"{where}.columns[{m}].label", "label", required=False
                    )
                    or key,
                    "tones": c.tones(col.get("tones"), f"{where}.columns[{m}].tones"),
                    "link": c.key(col.get("link"), f"{where}.columns[{m}].link", required=False),
                }
            )
        out["columns"] = cols
        out["empty"] = c.text(s.get("empty"), f"{where}.empty", "label", required=False)
    elif kind in ("list", "timeline"):
        item_kind = "list_item" if kind == "list" else "timeline_item"
        it = c.obj(s.get("item"), item_kind, f"{where}.item")
        fields = {}
        if it is not None:
            for name in _FIELDS[item_kind]:
                fields[name] = c.key(it.get(name), f"{where}.item.{name}", required=name == "title")
        out["item"] = fields
        out["empty"] = c.text(s.get("empty"), f"{where}.empty", "label", required=False)
        if kind == "list":
            out["tones"] = c.tones(s.get("tones"), f"{where}.tones")
    elif kind == "compare":
        out["key"] = c.key(s.get("key"), f"{where}.key")
        out["label"] = c.key(s.get("label"), f"{where}.label", required=False)
        fields = c.items(s.get("fields"), f"{where}.fields", required=True)
        out["fields"] = [c.key(f, f"{where}.fields[{m}]") for m, f in enumerate(fields)]
    return out


EVERY = re.compile(r"^\s*(\d{1,6})\s*([smhd])\s*$")
CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
#: The shortest and longest interval a schedule may have.
MIN_EVERY = 60
MAX_EVERY = 30 * 86400


def parse_every(value: Any) -> int:
    """An interval like ``10m``, ``1h`` or ``1d`` in seconds; raise :class:`RoutineError`."""
    m = EVERY.match(value) if isinstance(value, str) else None
    if m is None:
        raise RoutineError(
            f"schedule.every {value!r} must be an interval like 10m, 1h or 1d "
            "(minutes, hours or days)"
        )
    seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    if seconds < MIN_EVERY:
        raise RoutineError(f"schedule.every {value!r} is shorter than the minimum of 1m")
    if seconds > MAX_EVERY:
        raise RoutineError(f"schedule.every {value!r} is longer than the maximum of 30d")
    return seconds


def _zone(name: Any) -> ZoneInfo | None:
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _between(c: _Checker, value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    b = c.obj(value, "between", "schedule.between")
    if b is None:
        return None
    out = {}
    for end in ("start", "end"):
        raw = b.get(end)
        if raw is None:
            c.fail(f'schedule.between.{end} is required, a 24-hour time like "07:00"')
        else:
            out[end] = c.match(raw, f"schedule.between.{end}", CLOCK, 'a 24-hour time like "07:00"')
    tz = b.get("tz")
    local = tz == LOCAL_ZONE
    if local:
        tz = local_zone()
    if tz is None:
        c.fail(
            'schedule.between.tz is required, an IANA timezone like "America/Los_Angeles": '
            "the window is the user's clock, not the machine's"
        )
    elif _zone(tz) is None:
        c.fail(f'schedule.between.tz {tz!r} is not an IANA timezone like "Europe/Berlin"')
    out["tz"] = tz if isinstance(tz, str) else ""
    if local:
        out["local"] = True
    if "days" in b:
        out["days"] = _days(c, b["days"])
    if out.get("start") and out.get("start") == out.get("end"):
        c.fail("schedule.between.start and end are the same time; the window would be empty")
    return out


#: The weekdays a window may open on, Monday first (``date.weekday()`` order).
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
#: ``between.tz`` for "this machine's zone": a shipped routine cannot know its user's.
LOCAL_ZONE = "local"


def _days(c: _Checker, value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(d, str) and d in WEEKDAYS for d in value)
    ):
        c.fail(
            f"schedule.between.days must be a list of weekdays from {', '.join(WEEKDAYS)}, "
            'like ["mon", "tue"]'
        )
        return []
    if len(set(value)) != len(value):
        c.fail("schedule.between.days names a day more than once")
    return [d for d in WEEKDAYS if d in value]


def local_zone() -> str:
    """This machine's IANA timezone: ``TZ`` when it names one, else ``/etc/localtime``, else UTC.

    Only a window that says ``"tz": "local"`` uses it (a shipped routine, written
    for everyone); the user's own routines name their zone.
    """
    given = os.environ.get("TZ", "").lstrip(":")
    if given and _zone(given) is not None:
        return given
    with contextlib.suppress(OSError):
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            name = target.split("zoneinfo/", 1)[1]
            if _zone(name) is not None:
                return name
    return "UTC"


def _schedule(c: _Checker, value: Any, inputs: list[dict[str, Any]]) -> dict[str, Any] | None:
    if value is None:
        return None
    s = c.obj(value, "schedule", "schedule")
    if s is None:
        return None
    seconds = 0
    if s.get("every") is None:
        c.fail("schedule.every is required, an interval like 10m, 1h or 1d")
    else:
        try:
            seconds = parse_every(s["every"])
        except RoutineError as exc:
            c.problems.extend(exc.problems)
    between = _between(c, s.get("between"))
    given = s.get("inputs")
    values: dict[str, Any] = {}
    if given is not None and not isinstance(given, dict):
        c.fail("schedule.inputs must map input names to the values a scheduled run uses")
        given = {}
    try:
        full = coerce_inputs({"inputs": inputs}, given or {})
        values = {k: full[k] for k in (given or {}) if k in full}
    except RoutineError as exc:
        c.problems.extend(f"schedule.inputs: {p}" for p in exc.problems)
    every = s.get("every")
    return {
        "every": "".join(every.split()) if isinstance(every, str) else "",
        "seconds": seconds,
        "between": between,
        "inputs": values,
    }


def validate_view(view: Any, outputs: dict[str, str] | None = None) -> dict[str, Any]:
    """Check a view spec and return it normalized; raise :class:`RoutineError` with every problem.

    A section binds to a path in the run's output (its first part must be one of
    ``outputs`` when they are given). Section types are :data:`SECTION_TYPES`; at
    most one ``map`` per view.
    """
    c = _Checker()
    sections = _view(c, view, set(outputs) if outputs is not None else None)
    if c.problems:
        raise RoutineError(c.problems)
    return sections


def _view(c: _Checker, view: Any, roots: set[str] | None) -> dict[str, Any]:
    v = c.obj(view, "view", "view")
    if v is None:
        return {"sections": []}
    sections = []
    raw = c.items(v.get("sections"), "view.sections", required=True)
    if len(raw) > MAX_SECTIONS:
        c.fail(f"a view has at most {MAX_SECTIONS} sections")
    for n, item in enumerate(raw):
        s = _section(c, item, n, roots)
        if s is not None:
            sections.append(s)
    if sum(1 for s in sections if s["type"] == "map") > 1:
        c.fail("a view shows at most one map section")
    return {"sections": sections}


def validate(spec: Any, folder: Path | None = None) -> dict[str, Any]:
    """Check a routine manifest and return it normalized; raise :class:`RoutineError`.

    With ``folder``, also check what is on disk: the folder is named after the
    routine, every script exists, ``SKILL.md`` is there, and a ``view.html`` binds
    only to real outputs.
    """
    c = _Checker()
    if not isinstance(spec, dict):
        raise RoutineError("a routine manifest is a JSON object")
    extra = sorted(set(spec) - _TOP)
    if extra:
        c.fail(
            f"unknown top-level field(s) {', '.join(extra)} (allowed: {', '.join(sorted(_TOP))})"
        )
    name = c.match(spec.get("name"), "name", NAME, "lowercase letters, digits and - (at most 48)")
    outputs = _outputs(c, spec.get("outputs"))
    out = {
        "name": name,
        "title": c.text(spec.get("title"), "title", "title"),
        "goal": c.text(spec.get("goal"), "goal", "goal"),
        "inputs": _inputs(c, spec.get("inputs")),
        "steps": _steps(c, spec.get("steps"), folder),
        "outputs": outputs,
        "view": _view(c, spec.get("view"), set(outputs)),
        "efficiency": _efficiency(c, spec.get("efficiency")),
    }
    out["schedule"] = _schedule(c, spec.get("schedule"), out["inputs"])
    shipped = spec.get("shipped", False)
    if not isinstance(shipped, bool):
        c.fail('shipped is true or false; only a routine Middle Manager ships says "shipped": true')
    out["shipped"] = shipped is True
    if folder is not None:
        if name and folder.name != name:
            c.fail(f"the folder is {folder.name!r} but the routine is named {name!r}")
        if not (folder / "SKILL.md").is_file():
            c.fail(f"{folder}/SKILL.md is missing: it holds the judgment the scripts can't")
        custom = folder / "view.html"
        if custom.is_file():
            text = custom.read_text(encoding="utf-8", errors="replace")
            if len(text) > MAX_VIEW_HTML:
                c.fail(f"view.html is {len(text)} characters; the limit is {MAX_VIEW_HTML}")
            for m in PLACEHOLDER.finditer(text):
                c.path(m.group(1), "view.html placeholder", set(outputs))
    if c.problems:
        raise RoutineError(c.problems)
    return out


def to_spec(manifest: dict[str, Any]) -> dict[str, Any]:
    """A normalized manifest as it is written to ``routine.json`` again."""
    steps = []
    for s in manifest["steps"]:
        if s["type"] == "script":
            steps.append(
                {"id": s["id"], "type": "script", "run": s["run"], "timeout": s["timeout"]}
            )
        else:
            steps.append(
                {
                    "id": s["id"],
                    "type": "judgment",
                    "prompt": s["prompt"],
                    "input": s["input"],
                    "output": s["output"],
                }
            )
    inputs = []
    for i in manifest["inputs"]:
        entry = {"name": i["name"], "type": i["type"], "label": i["label"]}
        for k in ("help", "choices"):
            if i.get(k) not in (None, ""):
                entry[k] = i[k]
        if i.get("default") is not None:
            # An empty default is still a default: dropping it would make the input
            # required when the routine is read back.
            entry["default"] = i["default"]
        inputs.append(entry)
    out = {
        "name": manifest["name"],
        "title": manifest["title"],
        "goal": manifest["goal"],
        "inputs": inputs,
        "steps": steps,
        "outputs": manifest["outputs"],
        "view": _strip_view(manifest["view"]),
        "efficiency": manifest["efficiency"],
    }
    schedule = manifest.get("schedule")
    if schedule:
        out["schedule"] = {"every": schedule["every"]}
        if schedule["between"]:
            between = dict(schedule["between"])
            if between.pop("local", False):
                between["tz"] = LOCAL_ZONE
            if not between.get("days"):
                between.pop("days", None)
            out["schedule"]["between"] = between
        if schedule["inputs"]:
            out["schedule"]["inputs"] = dict(schedule["inputs"])
    if manifest.get("shipped"):
        out["shipped"] = True
    return out


def _strip_view(view: dict[str, Any]) -> dict[str, Any]:
    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if v not in (None, "", {}, [])}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    return {"sections": [clean(s) for s in view["sections"]]}


# --------------------------------------------------------------------------- inputs


def coerce_value(spec: dict[str, Any], raw: Any) -> Any:
    """One input value, checked against its declared type."""
    kind = spec["type"]
    if kind == "boolean":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("true", "yes", "1", "on"):
            return True
        if text in ("false", "no", "0", "off", ""):
            return False
        raise RoutineError(f"{spec['name']} is true or false, not {raw!r}")
    if kind == "integer":
        try:
            if isinstance(raw, bool):
                raise ValueError
            return int(str(raw).strip())
        except ValueError:
            raise RoutineError(f"{spec['name']} is a whole number, not {raw!r}") from None
    if kind == "number":
        try:
            if isinstance(raw, bool):
                raise ValueError
            value = float(str(raw).strip())
        except ValueError:
            raise RoutineError(f"{spec['name']} is a number, not {raw!r}") from None
        if value != value or value in (float("inf"), float("-inf")):
            raise RoutineError(f"{spec['name']} is a finite number")
        return value
    text = raw if isinstance(raw, str) else str(raw)
    if len(text) > MAX_INPUT_TEXT:
        raise RoutineError(f"{spec['name']} is at most {MAX_INPUT_TEXT} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise RoutineError(f"{spec['name']} cannot hold control characters or line breaks")
    if kind == "choice" and text not in (spec.get("choices") or []):
        raise RoutineError(
            f"{spec['name']} must be one of {', '.join(spec.get('choices') or [])}, not {text!r}"
        )
    return text


def coerce_inputs(manifest: dict[str, Any], given: dict[str, Any]) -> dict[str, Any]:
    """Every input's value: what was given, else its default. Refuses unknown names."""
    problems = []
    specs = {i["name"]: i for i in manifest["inputs"]}
    for name in sorted(set(given) - set(specs)):
        problems.append(
            f"{name!r} is not an input of this routine (inputs: {', '.join(specs) or 'none'})"
        )
    out: dict[str, Any] = {}
    for name, spec in specs.items():
        if name in given and given[name] is not None:
            try:
                out[name] = coerce_value(spec, given[name])
            except RoutineError as exc:
                problems.append(str(exc))
        elif spec["default"] is not None:
            out[name] = spec["default"]
        elif spec["type"] == "boolean":
            out[name] = False
        else:
            problems.append(f"{name} is required")
    if problems:
        raise RoutineError(problems)
    return out


def parse_assignments(pairs: list[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        if "=" not in pair:
            raise RoutineError(f"--input takes name=value, got {pair!r}")
        k, v = pair.split("=", 1)
        out[k.strip()] = v
    return out


# --------------------------------------------------------------------------- the folder


@dataclass(frozen=True)
class Routine:
    name: str
    folder: Path
    manifest: dict[str, Any]

    @property
    def title(self) -> str:
        return self.manifest["title"]

    @property
    def has_judgment(self) -> bool:
        return any(s["type"] == "judgment" for s in self.manifest["steps"])

    @property
    def skill(self) -> Path:
        return self.folder / "SKILL.md"

    @property
    def state_dir(self) -> Path:
        return self.folder / "state"

    def run_dir(self, run_id: str) -> Path:
        return self.folder / "runs" / run_id


def load(name: str) -> Routine:
    if not isinstance(name, str) or not NAME.match(name):
        raise RoutineError(f"no routine {name!r} (see `mm routine list`)")
    folder = routines_dir() / name
    path = folder / "routine.json"
    if not path.is_file():
        raise RoutineError(f"no routine {name!r} (see `mm routine list`)")
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RoutineError(f"{path} is not valid JSON: {exc}") from exc
    return Routine(name=name, folder=folder, manifest=validate(spec, folder))


def list_routines() -> list[tuple[str, Routine | None, str | None]]:
    """Every routine folder: its name, the routine (or None) and why it could not load."""
    out = []
    root = routines_dir()
    if not root.is_dir():
        return out
    for folder in sorted(
        p for p in root.iterdir() if not p.name.startswith(".") and (p / "routine.json").is_file()
    ):
        # A dot folder is never a routine (no name starts with one): it is an install
        # being staged, or left by one that was cut short.
        try:
            out.append((folder.name, load(folder.name), None))
        except RoutineError as exc:
            out.append((folder.name, None, str(exc)))
    return out


_SKILL_TEMPLATE = """---
name: {name}
description: >-
  {goal}
---

# {title}

{goal}

## What the scripts do

{scripts}

Scripts do everything that is not judgment: fetching, filtering, diffing and
formatting. They keep what they have already read in `state/`, so the next run
starts where this one stopped.

## What only the model decides

{judgment}

Give each judgment step only its input file. Use the cheapest model tier that can
do it: **{tier}**.

## What a good result looks like

- `output.json` has every field in `outputs`, and nothing the view does not use.
- The summary says, in one sentence, what the user should do next.
- The run took about {seconds} seconds or less. If the trend on the Routines page
  is climbing, make the routine cheaper before running it again.
"""

_SAMPLE_SCRIPT = '''"""Collect what this routine looks at. Replace the body with the real work.

Reads its inputs from $MM_INPUTS, keeps what it has seen in $MM_STATE_DIR so the
next run starts where this one stopped, and writes its JSON to $MM_STEP_OUTPUT.
"""

import json
import os
from pathlib import Path

state = Path(os.environ["MM_STATE_DIR"]) / "seen.json"
seen = json.loads(state.read_text()) if state.exists() else {"runs": 0}
seen["runs"] += 1

items = [{"name": "example", "status": "ok"}]
result = {
    "summary": f"{len(items)} item(s) checked (run {seen['runs']})",
    "count": len(items),
    "items": items,
}
Path(os.environ["MM_STEP_OUTPUT"]).write_text(json.dumps(result, indent=2))
state.write_text(json.dumps(seen))
'''

_STUB_SCRIPT = '''"""Step {step} of the routine {name}. Replace the body with the real work."""

import json
import os
from pathlib import Path

Path(os.environ["MM_STEP_OUTPUT"]).write_text(json.dumps({{}}))
'''


def default_manifest(name: str, title: str, goal: str) -> dict[str, Any]:
    return {
        "name": name,
        "title": title,
        "goal": goal,
        "inputs": [],
        "steps": [
            {
                "id": "collect",
                "type": "script",
                "run": ["python3", "scripts/collect.py"],
                "timeout": 60,
            }
        ],
        "outputs": {"summary": "string", "count": "integer", "items": "list"},
        "view": {
            "sections": [
                {"type": "stats", "items": [{"label": "Items", "path": "count"}]},
                {
                    "type": "table",
                    "title": "Items",
                    "path": "items",
                    "columns": [
                        {"key": "name", "label": "Name"},
                        {"key": "status", "label": "Status", "tones": {"ok": "good"}},
                    ],
                },
                {
                    "type": "compare",
                    "title": "Since the last run",
                    "path": "items",
                    "key": "name",
                    "fields": ["status"],
                },
            ]
        },
        "efficiency": {"expected_seconds": 10, "model_tier": "small"},
    }


def scaffold(name: str, title: str, goal: str, spec: dict[str, Any] | None = None) -> Routine:
    """Create a routine folder: its manifest, a ``SKILL.md`` template and its scripts.

    Without ``spec`` it gets a sample script and a default view; with one (a
    draft), a stub for each script it names that does not exist yet.
    """
    if not isinstance(name, str) or not NAME.match(name):
        raise RoutineError(f"name {name!r} must be lowercase letters, digits and - (at most 48)")
    folder = routines_dir() / name
    if folder.exists():
        raise RoutineError(f"a routine {name!r} already exists at {folder}")
    drafted = spec is not None
    spec = dict(spec) if drafted else default_manifest(name, title, goal)
    spec.pop("shipped", None)  # a routine made here is the user's own, never a shipped one
    spec.update(name=name, title=title or spec.get("title"), goal=goal or spec.get("goal"))
    manifest = validate(spec)  # refuse a bad draft before anything is written
    folder.mkdir(parents=True)
    try:
        for sub in ("scripts", "state", "runs"):
            (folder / sub).mkdir()
        for step in manifest["steps"]:
            if step["type"] != "script":
                continue
            script = step["run"][1 if step["run"][0] in INTERPRETERS else 0]
            path = folder / script
            if path.exists():
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            body = _STUB_SCRIPT.format(step=step["id"], name=name) if drafted else _SAMPLE_SCRIPT
            path.write_text(body, encoding="utf-8")
        scripts = (
            "\n".join(
                f"- `{s['id']}`: runs `{' '.join(s['run'])}` (timeout {s['timeout']} s) and writes "
                f"`{s['writes']}`."
                for s in manifest["steps"]
                if s["type"] == "script"
            )
            or "- (none yet)"
        )
        judgment = (
            "\n".join(
                f"- `{s['id']}`: reads `{s['input']}`, writes `{s['output']}`. {s['prompt']}"
                for s in manifest["steps"]
                if s["type"] == "judgment"
            )
            or "- Nothing: this routine is all scripts."
        )
        (folder / "SKILL.md").write_text(
            _SKILL_TEMPLATE.format(
                name=name,
                title=manifest["title"],
                goal=manifest["goal"],
                scripts=scripts,
                judgment=judgment,
                tier=manifest["efficiency"]["model_tier"],
                seconds=manifest["efficiency"]["expected_seconds"],
            ),
            encoding="utf-8",
        )
        (folder / "routine.json").write_text(
            json.dumps(to_spec(manifest), indent=2) + "\n", encoding="utf-8"
        )
        return load(name)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


# --------------------------------------------------------------------------- runs


def _new_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def get_run(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM routine_runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise RoutineError(f"no routine run {run_id!r} (see `mm routine runs NAME`)")
    return row


def run_count(conn: sqlite3.Connection, name: str) -> int:
    sql = "SELECT COUNT(*) FROM routine_runs WHERE routine = ?"
    return int(conn.execute(sql, (name,)).fetchone()[0])


def runs_of(
    conn: sqlite3.Connection, name: str, limit: int | None = None, offset: int = 0
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM routine_runs WHERE routine = ? ORDER BY started_at DESC, id DESC"
    if limit:
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
    return list(conn.execute(sql, (name,)).fetchall())


def steps_of(row: sqlite3.Row) -> list[dict[str, Any]]:
    return json.loads(row["steps"] or "[]")


def output_of(row: sqlite3.Row) -> Any:
    """The run's output, or None when it has none (yet) or it cannot be read."""
    path = row["output_path"]
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def previous_output(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[sqlite3.Row | None, Any]:
    """The last succeeded run before this one, and its output."""
    prior = conn.execute(
        "SELECT * FROM routine_runs WHERE routine = ? AND status = 'succeeded' AND "
        "output_path IS NOT NULL AND (started_at < ? OR (started_at = ? AND id < ?)) "
        "ORDER BY started_at DESC, id DESC LIMIT 1",
        (row["routine"], row["started_at"], row["started_at"], row["id"]),
    ).fetchone()
    return prior, (output_of(prior) if prior is not None else None)


def latest_with_output(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM routine_runs WHERE routine = ? AND status = 'succeeded' AND "
        "output_path IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1",
        (name,),
    ).fetchone()


def _abandon_stale(conn: sqlite3.Connection, routine: Routine) -> None:
    """A run left "running" longer than all its timeouts was abandoned by a dead process."""
    budget = sum(s["timeout"] for s in routine.manifest["steps"] if s["type"] == "script") + 60
    cutoff = (datetime.now(UTC) - timedelta(seconds=budget)).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE routine_runs SET status = 'failed', finished_at = ?, "
        "error = 'abandoned: the process running it went away' "
        "WHERE routine = ? AND status = 'running' AND updated_at < ?",
        (now_iso(), routine.name, cutoff),
    )
    conn.commit()
    _abandon_missed(conn, routine)


#: A scheduled run waits on the manager's judgment at most this long, or its interval if longer.
WAITING_PATIENCE = timedelta(hours=1)


def _abandon_missed(conn: sqlite3.Connection, routine: Routine) -> None:
    """A scheduled routine never stays blocked by a judgment step nobody came back to.

    A waiting run holds its schedule back (see :func:`due_status`). Once it has
    waited longer than the interval (and at least :data:`WAITING_PATIENCE`), the
    turn that owed the judgment is gone: the run is closed as missed, its request
    is settled, and the schedule moves on to a fresh run. A run the user started
    from the app is never closed this way: its request is listed at every session
    start, and only the manager closes it (the judgment, or ``mm app ack``).
    """
    schedule = routine.manifest.get("schedule")
    if not schedule:
        return
    patience = max(timedelta(seconds=schedule["seconds"]), WAITING_PATIENCE)
    cutoff = (datetime.now(UTC) - patience).isoformat(timespec="seconds")
    for row in conn.execute(
        "SELECT * FROM routine_runs WHERE routine = ? AND status = 'waiting' AND updated_at < ? "
        "AND started_by != 'app'",
        (routine.name, cutoff),
    ).fetchall():
        _close_unjudged(
            conn,
            row,
            "missed: nobody did its judgment step before its next scheduled run, "
            "so the schedule moved on",
        )


def _close_unjudged(conn: sqlite3.Connection, row: sqlite3.Row, error: str) -> sqlite3.Row:
    """Close a waiting run as failed: its judgment step and every later one are skipped."""
    steps = steps_of(row)
    for step in steps[int(row["current_step"]) :]:
        step["status"] = "skipped"
    return _fail(conn, row, steps, error)


def set_aside(conn: sqlite3.Connection, run_id: str, note: str | None = None) -> sqlite3.Row | None:
    """The manager drops a run waiting on its judgment (``mm app ack`` on its request).

    Returns the closed run, or None when the run is no longer waiting.
    """
    row = get_run(conn, run_id)
    if row["status"] != "waiting":
        return None
    why = "set aside by the manager without its judgment step"
    note = (note or "").strip()
    return _close_unjudged(conn, row, f"{why}: {note}" if note else why)


def running_run(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM routine_runs WHERE routine = ? AND status = 'running' LIMIT 1", (name,)
    ).fetchone()


class SlotTaken(RoutineBusy):
    """Another heartbeat already started this scheduled run (its slot is claimed)."""


def start_run(
    conn: sqlite3.Connection,
    routine: Routine,
    given: dict[str, Any] | None = None,
    *,
    started_by: str = "cli",
    slot: str | None = None,
) -> sqlite3.Row:
    """Record a new run and write its inputs. Refuses while another run is running.

    A scheduled start passes the ``slot`` it is due for (:func:`due_status`). The
    run's row claims it in the same write that records the run, under a unique
    index, so two heartbeats that both found it due start it once: the second
    gets :class:`SlotTaken` and starts nothing.
    """
    if started_by not in STARTERS:
        raise RoutineError(f"started_by must be one of {STARTERS}")
    inputs = coerce_inputs(routine.manifest, given or {})
    _abandon_stale(conn, routine)
    busy = running_run(conn, routine.name)
    if busy is not None:
        raise RoutineBusy(
            f"{routine.name} is already running (run {busy['run_id']}); one run at a time"
        )
    run_id = _new_run_id()
    folder = routine.run_dir(run_id)
    steps = [
        {
            "id": s["id"],
            "type": s["type"],
            "status": "pending",
            "started_at": None,
            "seconds": None,
            "exit_code": None,
        }
        for s in routine.manifest["steps"]
    ]
    now = now_iso()
    try:
        conn.execute(
            "INSERT INTO routine_runs (routine, run_id, started_by, started_at, updated_at, "
            "status, steps, current_step, inputs, run_dir, period, slot) "
            "VALUES (?, ?, ?, ?, ?, 'running', ?, 0, ?, ?, ?, ?)",
            (
                routine.name,
                run_id,
                started_by,
                now,
                now,
                json.dumps(steps),
                json.dumps(inputs),
                str(folder),
                period_of(routine.manifest.get("schedule"), wake.parse_time(now)),
                slot,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if slot is None:
            raise
        raise SlotTaken(f"{routine.name}: another heartbeat already started it ({slot})") from exc
    try:
        (folder / "logs").mkdir(parents=True)
        routine.state_dir.mkdir(exist_ok=True)
        _write_private(folder / "inputs.json", json.dumps(inputs, indent=2))
        _make_private(folder)
    except OSError as exc:
        row = get_run(conn, run_id)
        _fail(conn, row, steps, f"its run folder could not be made: {exc}")
        raise RoutineError(f"{routine.name}: its run folder could not be made: {exc}") from exc
    return get_run(conn, run_id)


def _write_private(path: Path, text: str) -> None:
    """Write a run file only its owner can read, whatever the umask."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def _make_private(run_dir: Path) -> None:
    """A run folder holds what its steps collected: folders 0700, files 0600."""
    with contextlib.suppress(OSError):
        os.chmod(run_dir, 0o700)
    for root, dirs, files in os.walk(run_dir):
        for name in dirs:
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(root, name), 0o700)
        for name in files:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o600)


def _env(routine: Routine, row: sqlite3.Row, step: dict[str, Any], previous: str) -> dict[str, str]:
    run_dir = Path(row["run_dir"])
    env = {k: os.environ[k] for k in PASSED_ENV if k in os.environ}
    env.update(
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUNBUFFERED="1",
        MM_ROUTINE=routine.name,
        MM_ROUTINE_DIR=str(routine.folder),
        MM_RUN_ID=row["run_id"],
        MM_RUN_DIR=str(run_dir),
        MM_STATE_DIR=str(routine.state_dir),
        MM_INPUTS=str(run_dir / "inputs.json"),
        MM_PREV_OUTPUT=previous,
        MM_STEP_OUTPUT=str(run_dir / step["writes"]),
        MM_OUTPUT=str(run_dir / "output.json"),
    )
    if row["period"]:
        env["MM_PERIOD"] = row["period"]
    if routine.manifest.get("shipped"):
        # Only a routine Middle Manager ships runs `python -m middle_manager` from a
        # step; a user's own routine keeps the small environment it always had.
        env.update(MM_HOME=str(mm_home()), PYTHONPATH=_MM_SOURCE)
    for name, value in json.loads(row["inputs"] or "{}").items():
        text = ("true" if value else "false") if isinstance(value, bool) else str(value)
        env[f"MM_INPUT_{name.upper()}"] = text
    return env


def _argv_for(step: dict[str, Any]) -> list[str]:
    run = list(step["run"])
    if run[0] in INTERPRETERS:
        run[0] = INTERPRETERS[run[0]]
    return run


#: How long a script step killed at its timeout is waited for once SIGKILL is sent.
KILLED_WAIT_SECONDS = 10


def _run_script(
    routine: Routine, row: sqlite3.Row, step: dict[str, Any], previous: str
) -> dict[str, Any]:
    """Run one script step: no shell, its own process group, killed at its timeout."""
    logs = Path(row["run_dir"]) / "logs"
    started = time.monotonic()
    result: dict[str, Any] = {"started_at": now_iso(), "exit_code": None, "status": "failed"}
    with (
        open(logs / f"{step['id']}.stdout.txt", "wb", opener=_private_opener) as out,
        open(logs / f"{step['id']}.stderr.txt", "wb", opener=_private_opener) as err,
    ):
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv from the manifest on disk, no shell
                _argv_for(step),
                cwd=routine.folder,
                env=_env(routine, row, step, previous),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                shell=False,
                start_new_session=True,
                umask=0o077,
            )
        except OSError as exc:
            err.write(f"could not start {step['run'][0]!r}: {exc}\n".encode())
            result.update(seconds=round(time.monotonic() - started, 3), error=str(exc))
            return result
        try:
            code = proc.wait(timeout=step["timeout"])
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=KILLED_WAIT_SECONDS)
            err.write(f"\n[mm] killed after its {step['timeout']} s timeout\n".encode())
            result.update(
                status="timed_out",
                seconds=round(time.monotonic() - started, 3),
                error=f"step {step['id']} timed out after {step['timeout']} s",
            )
            return result
    result.update(exit_code=code, seconds=round(time.monotonic() - started, 3))
    if code == 0:
        result["status"] = "ok"
    else:
        result["error"] = f"step {step['id']} exited {code}"
    return result


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _update(conn: sqlite3.Connection, run_id: str, **fields: Any) -> None:
    fields["updated_at"] = now_iso()
    if "steps" in fields and not isinstance(fields["steps"], str):
        fields["steps"] = json.dumps(fields["steps"])
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE routine_runs SET {sets} WHERE run_id = ?", (*fields.values(), run_id))
    conn.commit()


def _duration(row: sqlite3.Row) -> float:
    start = wake.parse_time(row["started_at"]) or datetime.now(UTC)
    return round(max(0.0, (datetime.now(UTC) - start).total_seconds()), 3)


def _fail(conn: sqlite3.Connection, row: sqlite3.Row, steps: list, error: str) -> sqlite3.Row:
    _make_private(Path(row["run_dir"]))
    _update(
        conn,
        row["run_id"],
        status="failed",
        steps=steps,
        error=error,
        finished_at=now_iso(),
        duration_s=_duration(row),
        summary=f"Failed: {error}",
    )
    _settle_wake(conn, row["run_id"])
    return get_run(conn, row["run_id"])


def check_output(manifest: dict[str, Any], data: Any) -> list[str]:
    """Problems with an output against the manifest's ``outputs``."""
    if not isinstance(data, dict):
        return ["the output must be a JSON object"]
    kinds = {
        "string": str,
        "number": (int, float),
        "integer": int,
        "boolean": bool,
        "list": list,
        "object": dict,
    }
    problems = []
    for key, kind in manifest["outputs"].items():
        if key not in data:
            problems.append(f"the output has no {key!r}, which outputs declares")
            continue
        want = kinds.get(kind)
        value = data[key]
        if want is None:
            continue
        bad = not isinstance(value, want) or (
            kind in ("number", "integer") and isinstance(value, bool)
        )
        if bad:
            problems.append(f"output {key!r} should be {kind}, got {type(value).__name__}")
    return problems


def _summary_for(row: sqlite3.Row, data: dict[str, Any], given: str | None) -> str:
    if given and given.strip():
        return " ".join(given.split())[:400]
    path = Path(row["run_dir"]) / "summary.txt"
    with contextlib.suppress(OSError):
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return " ".join(text.split())[:400]
    if isinstance(data.get("summary"), str) and data["summary"].strip():
        return " ".join(data["summary"].split())[:400]
    return f"{len(steps_of(row))} step(s) ran"


def _complete(
    conn: sqlite3.Connection,
    routine: Routine,
    row: sqlite3.Row,
    steps: list,
    *,
    summary: str | None = None,
) -> sqlite3.Row:
    run_dir = Path(row["run_dir"])
    final = run_dir / "output.json"
    if not final.exists():
        last = routine.manifest["steps"][-1]["writes"]
        if (run_dir / last).exists():
            shutil.copyfile(run_dir / last, final)
    try:
        data = json.loads(final.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _fail(conn, row, steps, "no step wrote an output (MM_STEP_OUTPUT or MM_OUTPUT)")
    except ValueError as exc:
        return _fail(conn, row, steps, f"output.json is not valid JSON: {exc}")
    problems = check_output(routine.manifest, data)
    if problems:
        return _fail(conn, row, steps, "; ".join(problems))
    text = _summary_for(row, data, summary)
    _write_private(run_dir / "summary.txt", text + "\n")
    _make_private(run_dir)
    _update(
        conn,
        row["run_id"],
        status="succeeded",
        steps=steps,
        finished_at=now_iso(),
        duration_s=_duration(row),
        summary=text,
        output_path=str(final),
        error=None,
    )
    _settle_wake(conn, row["run_id"])
    return get_run(conn, row["run_id"])


def advance(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    """Run the script steps from where the run is; stop at a judgment step or the end."""
    row = get_run(conn, run_id)
    if row["status"] != "running":
        raise RoutineError(f"run {run_id} is {row['status']}, not running")
    routine = load(row["routine"])
    steps = steps_of(row)
    manifest_steps = routine.manifest["steps"]
    i = int(row["current_step"])
    run_dir = Path(row["run_dir"])
    while i < len(manifest_steps):
        step = manifest_steps[i]
        previous = str(run_dir / manifest_steps[i - 1]["writes"]) if i else ""
        if step["type"] == "judgment":
            steps[i].update(status="waiting", started_at=now_iso())
            _update(conn, run_id, status="waiting", steps=steps, current_step=i)
            row = get_run(conn, run_id)
            # Every waiting run is recorded where the manager looks (`mm app pending`,
            # session start, the heartbeat), not only in one command's output: a turn
            # that is compacted or interrupted must not lose the judgment it owes.
            _raise_wake(conn, routine, row, step)
            return row
        steps[i].update(status="running", started_at=now_iso())
        _update(conn, run_id, steps=steps, current_step=i)
        result = _run_script(routine, row, step, previous)
        steps[i].update(
            status=result["status"],
            started_at=result["started_at"],
            seconds=result["seconds"],
            exit_code=result["exit_code"],
        )
        if result["status"] != "ok":
            for later in steps[i + 1 :]:
                later["status"] = "skipped"
            return _fail(conn, row, steps, result.get("error") or "the step failed")
        _make_private(run_dir)
        period = _period_named(run_dir / step["writes"])
        i += 1
        if period:
            _update(conn, run_id, steps=steps, current_step=i, period=period)
        else:
            _update(conn, run_id, steps=steps, current_step=i)
    return _complete(conn, routine, get_run(conn, run_id), steps)


def _period_named(path: Path) -> str | None:
    """The period a script says its run built (``"period": "YYYY-MM-DD"`` in its output).

    A weekly routine run by hand for another week records that week, so the
    schedule never builds it again; see :func:`due_status`.
    """
    data = _read_json(path)
    value = data.get("period")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def judgment_brief(routine: Routine, row: sqlite3.Row) -> dict[str, Any]:
    """What the manager must do for the judgment step a run waits on."""
    step = routine.manifest["steps"][int(row["current_step"])]
    run_dir = Path(row["run_dir"])
    last = int(row["current_step"]) == len(routine.manifest["steps"]) - 1
    output = run_dir / step["output"]
    then = (
        f'mm routine finish {row["run_id"]} --output {output} --summary "<one sentence>" '
        "--tokens N --cost USD --model M"
        if last
        else f"mm routine continue {row['run_id']} --tokens N --cost USD --model M"
    )
    return {
        "run_id": row["run_id"],
        "routine": routine.name,
        "step": step["id"],
        "skill": str(routine.skill),
        "input": str(run_dir / step["input"]),
        "output": str(output),
        "prompt": step["prompt"],
        "model_tier": routine.manifest["efficiency"]["model_tier"],
        "then": then,
    }


def describe_wait(brief: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"run {brief['run_id']} waits on you at the judgment step {brief['step']!r}:",
            f"  1. read the routine's skill: {brief['skill']}",
            f"  2. read the input: {brief['input']}",
            f"  3. {brief['prompt']}",
            f"  4. write the result to: {brief['output']}",
            f"  5. then: {brief['then']}",
            f"  use the cheapest model that can do it (tier: {brief['model_tier']}), and record "
            "its tokens and cost",
        ]
    )


def _raise_wake(
    conn: sqlite3.Connection, routine: Routine, row: sqlite3.Row, step: dict[str, Any]
) -> None:
    brief = judgment_brief(routine, row)
    request_id = wake.raise_request(
        conn,
        kind=wake.ROUTINE_RUN,
        subject=f"The routine “{routine.title}” waits on you at step {step['id']}",
        summary=(
            f"Read {brief['skill']} and {brief['input']}; {step['prompt']} "
            f"Write {brief['output']} (model tier: {brief['model_tier']})."
        ),
        ack=brief["then"],
        payload={"routine": routine.name, "run": row["run_id"], "step": step["id"]},
    )
    _update(conn, row["run_id"], request_id=request_id)


def _settle_wake(conn: sqlite3.Connection, run_id: str) -> None:
    wake.handle_matching(conn, wake.ROUTINE_RUN, run=run_id)


def _add_usage(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    tokens: int | None,
    cost: float | None,
    model: str | None,
) -> None:
    fields: dict[str, Any] = {}
    if tokens is not None:
        if tokens < 0:
            raise RoutineError("--tokens is a count, not negative")
        fields["tokens"] = int(row["tokens"] or 0) + int(tokens)
    if cost is not None:
        if cost < 0:
            raise RoutineError("--cost is in US dollars, not negative")
        fields["cost"] = round(float(row["cost"] or 0) + float(cost), 6)
    if model:
        fields["model"] = model.strip()[:80]
    if fields:
        _update(conn, row["run_id"], **fields)


def _waiting_step(conn: sqlite3.Connection, run_id: str) -> tuple[Routine, sqlite3.Row, dict]:
    row = get_run(conn, run_id)
    if row["status"] != "waiting":
        raise RoutineError(f"run {run_id} is {row['status']}; only a waiting run goes on")
    routine = load(row["routine"])
    return routine, row, routine.manifest["steps"][int(row["current_step"])]


def _close_judgment(steps: list, i: int) -> None:
    start = wake.parse_time(steps[i].get("started_at"))
    seconds = (datetime.now(UTC) - start).total_seconds() if start else None
    steps[i].update(status="ok", seconds=round(seconds, 3) if seconds is not None else None)


def continue_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    tokens: int | None = None,
    cost: float | None = None,
    model: str | None = None,
) -> sqlite3.Row:
    """The manager wrote the judgment step's output: record it and run the rest.

    Refuses while another run of the routine is running its scripts: the rest of
    this run would share its state folder. A running run always ends, so this
    never sticks.
    """
    routine, row, step = _waiting_step(conn, run_id)
    _abandon_stale(conn, routine)
    busy = running_run(conn, routine.name)
    if busy is not None and busy["run_id"] != run_id:
        raise RoutineBusy(
            f"run {busy['run_id']} is still running its scripts; continue when it finishes"
        )
    output = Path(row["run_dir"]) / step["output"]
    if not output.is_file():
        raise RoutineError(f"write the judgment step's output first: {output}")
    if output.suffix == ".json":
        try:
            json.loads(output.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RoutineError(f"{output} is not valid JSON: {exc}") from exc
    _make_private(Path(row["run_dir"]))
    _add_usage(conn, row, tokens, cost, model)
    steps = steps_of(row)
    i = int(row["current_step"])
    _close_judgment(steps, i)
    _update(conn, run_id, status="running", steps=steps, current_step=i + 1)
    _settle_wake(conn, run_id)
    return advance(conn, run_id)


def finish_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    output: Path,
    summary: str,
    tokens: int | None = None,
    cost: float | None = None,
    model: str | None = None,
) -> sqlite3.Row:
    """Close a run whose last step is the judgment it waits on."""
    routine, row, step = _waiting_step(conn, run_id)
    i = int(row["current_step"])
    if i != len(routine.manifest["steps"]) - 1:
        raise RoutineError(
            f"steps remain after {step['id']}; write {Path(row['run_dir']) / step['output']} and "
            f"run `mm routine continue {run_id}`"
        )
    if not summary or not summary.strip():
        raise RoutineError("--summary is the one sentence the user reads in the history")
    try:
        data = json.loads(Path(output).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RoutineError(f"cannot read {output}: {exc}") from exc
    except ValueError as exc:
        raise RoutineError(f"{output} is not valid JSON: {exc}") from exc
    problems = check_output(routine.manifest, data)
    if problems:
        raise RoutineError(problems)
    run_dir = Path(row["run_dir"])
    target = run_dir / step["output"]
    if Path(output).resolve() != target.resolve():
        shutil.copyfile(output, target)
    shutil.copyfile(target, run_dir / "output.json")
    _add_usage(conn, row, tokens, cost, model)
    steps = steps_of(row)
    _close_judgment(steps, i)
    return _complete(conn, routine, get_run(conn, run_id), steps, summary=summary)


# --------------------------------------------------------------------------- the app's runner

_ACTIVE: set[str] = set()
_ACTIVE_LOCK = threading.Lock()
_THREADS: list[threading.Thread] = []


def run_in_background(conn: sqlite3.Connection, routine: Routine, given: dict[str, Any]) -> str:
    """Start a run for the browser: record it now, run its scripts in a thread.

    At most one run per routine at a time, in this process and in the database.
    """
    with _ACTIVE_LOCK:
        if routine.name in _ACTIVE:
            raise RoutineBusy(f"{routine.name} is already running; one run at a time")
        _ACTIVE.add(routine.name)
    try:
        row = start_run(conn, routine, given, started_by="app")
    except Exception:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(routine.name)
        raise
    run_id = row["run_id"]

    def work() -> None:
        from middle_manager.state import db

        own = db.connect()
        try:
            advance(own, run_id)
        except Exception as exc:  # noqa: BLE001 - a run that breaks is recorded, never raised
            with contextlib.suppress(Exception):
                _fail(own, get_run(own, run_id), steps_of(get_run(own, run_id)), str(exc))
        finally:
            own.close()
            with _ACTIVE_LOCK:
                _ACTIVE.discard(routine.name)

    from middle_manager.supervisor.threads import guarded_thread

    thread = guarded_thread(f"routine-{routine.name}", work)
    _THREADS[:] = [t for t in _THREADS if t.is_alive()] + [thread]
    thread.start()
    return run_id


def wait_for_background(timeout: float = 30) -> None:
    """Join the browser's running routines (tests and a clean shutdown)."""
    for thread in list(_THREADS):
        thread.join(timeout)


# --------------------------------------------------------------------------- schedules

#: Where a routine's paused or active state lives, inside its ``state/`` folder.
SCHEDULE_STATE = "mm-schedule.json"
#: Where the last ``mm routine due`` call is recorded, in the routines folder.
HEARTBEAT_FILE = "heartbeat.json"
#: A heartbeat older than this (or twice the interval, if longer, up to the cap) is "not recent".
HEARTBEAT_GRACE = timedelta(minutes=15)
HEARTBEAT_GRACE_CAP = timedelta(hours=2)
#: A run counts as due this much early, so a heartbeat a few seconds early doesn't skip a beat.
MAX_SLACK_SECONDS = 120


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def schedule_state(routine: Routine) -> dict[str, Any]:
    """``{"paused": bool, "changed_at": iso | None, "lost": bool}`` from the state folder.

    A user's own routine is active unless its state file says ``"paused": true``.
    A shipped one (``"shipped": true`` in its manifest) is the other way round: it
    is active only when its state file says ``"paused": false`` in so many words,
    which only a new home's install or ``mm routine resume`` writes. Nothing
    readable on disk means paused (``lost``): the first look writes that down, so
    it is said once (:func:`lost_state_words`), and every later look is an
    ordinary pause.
    """
    data = _read_json(routine.state_dir / SCHEDULE_STATE)
    paused = data.get("paused")
    if not routine.manifest.get("shipped"):
        return {"paused": paused is True, "changed_at": data.get("changed_at"), "lost": False}
    if isinstance(paused, bool):
        return {"paused": paused, "changed_at": data.get("changed_at"), "lost": False}
    at = now_iso()
    with contextlib.suppress(OSError):
        routine.state_dir.mkdir(exist_ok=True)
        _write_json(
            routine.state_dir / SCHEDULE_STATE,
            {"paused": True, "changed_at": at, "changed_by": LOST, "said": False},
        )
    return {"paused": True, "changed_at": None, "lost": True}


#: ``changed_by`` of a shipped routine's state written because its state was lost.
LOST = "lost"


def lost_state_words(name: str) -> str:
    """What is said, once, when a shipped routine's schedule state was lost."""
    return (
        f"{name}: its schedule state was lost (state/{SCHEDULE_STATE} missing or unreadable), "
        f"so it is paused; `mm routine resume {name}` switches it back on"
    )


def unsaid_losses() -> list[str]:
    """Say each shipped routine whose schedule state was lost, once (``mm routine due``)."""
    out = []
    for routine in scheduled():
        if not routine.manifest.get("shipped"):
            continue
        state = schedule_state(routine)  # a lost state is written down here
        path = routine.state_dir / SCHEDULE_STATE
        data = _read_json(path)
        if state["lost"] or (data.get("changed_by") == LOST and data.get("said") is False):
            out.append(lost_state_words(routine.name))
            if data.get("changed_by") == LOST:
                with contextlib.suppress(OSError):
                    _write_json(path, {**data, "said": True})
    return out


def set_paused(routine: Routine, paused: bool, *, by: str = "cli") -> bool:
    """Pause or resume a routine's schedule. Returns whether anything changed.

    Only the state file changes; ``routine.json`` is never touched.
    """
    if not routine.manifest.get("schedule"):
        raise RoutineError(
            f"{routine.name} has no schedule to pause or resume; add one to its routine.json"
        )
    if schedule_state(routine)["paused"] == paused:
        return False
    routine.state_dir.mkdir(exist_ok=True)
    _write_json(
        routine.state_dir / SCHEDULE_STATE,
        {"paused": paused, "changed_at": now_iso(), "changed_by": by},
    )
    return True


def _heartbeat_path() -> Path:
    return routines_dir() / HEARTBEAT_FILE


def record_heartbeat(now: datetime | None = None) -> None:
    """Note that a session's heartbeat just asked what is due."""
    at = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    _write_json(_heartbeat_path(), {"last_due_at": at})


def last_heartbeat() -> datetime | None:
    return wake.parse_time(_read_json(_heartbeat_path()).get("last_due_at"))


def heartbeat_grace(seconds: int) -> timedelta:
    """How long without a heartbeat before a schedule of this interval says nothing is asking."""
    return min(max(HEARTBEAT_GRACE, timedelta(seconds=2 * seconds)), HEARTBEAT_GRACE_CAP)


def heartbeat_recent(seconds: int, now: datetime | None = None) -> bool:
    last = last_heartbeat()
    now = now or datetime.now(UTC)
    return last is not None and now - last <= heartbeat_grace(seconds)


def _clock(text: str) -> dtime:
    hours, minutes = text.split(":")
    return dtime(int(hours), int(minutes))


def _opens_on(between: dict[str, str], day: date) -> bool:
    """Does the window open on ``day`` (in its own timezone)? Every day without ``days``."""
    days = between.get("days")
    return not days or WEEKDAYS[day.weekday()] in days


def in_window(between: dict[str, Any] | None, at: datetime) -> bool:
    """Is ``at`` inside the daily window, on the window's own clock? Start counts, end doesn't.

    A window whose end is before its start runs overnight (22:00 to 06:00), and
    belongs to the day it opened on: with ``days``, only those days' windows count.
    """
    if not between:
        return True
    moment = at.astimezone(ZoneInfo(between["tz"]))
    local = moment.time().replace(tzinfo=None)
    start, end = _clock(between["start"]), _clock(between["end"])
    if start < end:
        return start <= local < end and _opens_on(between, moment.date())
    if local >= start:
        return _opens_on(between, moment.date())
    return local < end and _opens_on(between, moment.date() - timedelta(days=1))


def next_open(between: dict[str, Any] | None, at: datetime) -> datetime:
    """The earliest moment at or after ``at`` inside the window, in UTC."""
    if not between or in_window(between, at):
        return at
    tz = ZoneInfo(between["tz"])
    local = at.astimezone(tz)
    start = _clock(between["start"])
    candidate = None
    for ahead in range(9):
        day: date = local.date() + timedelta(days=ahead)
        if not _opens_on(between, day):
            continue
        candidate = datetime.combine(day, start, tzinfo=tz)
        if candidate > local:
            break
    assert candidate is not None  # a window opens on at least one day of every week
    opens = candidate.astimezone(UTC)
    # A start inside the hour the clocks skip does not exist; the window opens when the
    # clocks jump past it, which is up to that much earlier than the naive reading.
    earliest = max(at.astimezone(UTC), opens - timedelta(hours=3))
    while opens - timedelta(minutes=1) >= earliest and in_window(
        between, opens - timedelta(minutes=1)
    ):
        opens -= timedelta(minutes=1)
    return opens


def window_opened(between: dict[str, Any], at: datetime, *, weekly: bool = False) -> datetime:
    """When the window last opened at or before ``at``, in UTC.

    With ``days`` and ``weekly`` (a schedule of whole weeks), the opening that
    counts is the first of its days in the week: a brief due Monday that runs on
    Tuesday belongs to Monday, so the next one is still due on a Monday.
    """
    tz = ZoneInfo(between["tz"])
    local = at.astimezone(tz)
    start = _clock(between["start"])
    days = between.get("days")
    first = days[0] if days and weekly else None
    for back in range(8):
        day = local.date() - timedelta(days=back)
        if first is not None and WEEKDAYS[day.weekday()] != first:
            continue
        if first is None and not _opens_on(between, day):
            continue
        opened = datetime.combine(day, start, tzinfo=tz)
        if opened <= local:
            return opened.astimezone(UTC)
    # Nothing opened in the week before (a by-hand run before the first opening).
    return (local - timedelta(days=7)).astimezone(UTC)


WEEK_SECONDS = 7 * 86400


def week_start(days: list[str], day: date) -> date:
    """The first day of the week ``day`` belongs to, for a window open on ``days``.

    The week starts on the first of ``days``. A day after the last of them (the
    weekend, for Monday to Friday) belongs to the week ahead: a weekly brief built
    on a Saturday is next week's. This is the one definition of "the week a run
    built": the schedule uses it (:func:`period_of`), and a step reads it as
    ``MM_PERIOD``.
    """
    first = WEEKDAYS.index(days[0])
    offset = (day.weekday() - first) % 7
    last = max((WEEKDAYS.index(d) - first) % 7 for d in days)
    start = day - timedelta(days=offset)
    return start + timedelta(days=7) if offset > last else start


def is_weekly(schedule: dict[str, Any] | None) -> bool:
    """A schedule of whole weeks on some weekdays: it runs once per week, not per interval."""
    return bool(
        schedule
        and schedule.get("between")
        and schedule["between"].get("days")
        and schedule["seconds"] % WEEK_SECONDS == 0
    )


def period_of(schedule: dict[str, Any] | None, at: datetime | None) -> str | None:
    """The week a run started at ``at`` builds (its first day), for a weekly schedule; else None."""
    if not is_weekly(schedule) or at is None:
        return None
    between = schedule["between"]
    local = at.astimezone(ZoneInfo(between["tz"])).date()
    return week_start(between["days"], local).isoformat()


def _weekly_due(
    conn: sqlite3.Connection, routine: Routine, schedule: dict[str, Any], now: datetime
) -> tuple[bool, datetime, str]:
    """Is a weekly schedule's week unbuilt? With when it is next due and the slot it claims.

    Due for a week only when no run has built it (any run, by hand or scheduled,
    whatever its outcome, counted by the week it recorded) and no run started
    after now (the clock went back).
    """
    weeks = schedule["seconds"] // WEEK_SECONDS
    current = date.fromisoformat(period_of(schedule, now) or now.date().isoformat())
    oldest = current - timedelta(days=7 * (weeks - 1))
    built: list[date] = []
    ahead: list[datetime] = []
    for row in conn.execute(
        "SELECT period, started_at FROM routine_runs WHERE routine = ?", (routine.name,)
    ).fetchall():
        started = wake.parse_time(row["started_at"])
        if started is not None and started > now:
            ahead.append(started)
        given = row["period"] or period_of(schedule, started)
        try:
            week = date.fromisoformat(given) if given else None
        except ValueError:
            week = None
        if week is not None and oldest <= week <= current:
            built.append(week)
    tz = ZoneInfo(schedule["between"]["tz"])
    if ahead:
        start = date.fromisoformat(period_of(schedule, max(ahead)) or current.isoformat())
        nxt = start + timedelta(days=7 * weeks)
    elif built:
        nxt = max(built) + timedelta(days=7 * weeks)
    else:
        return True, now, f"week:{current.isoformat()}"
    target = datetime.combine(nxt, dtime(0, 0), tzinfo=tz).astimezone(UTC)
    return False, max(target, now), f"week:{current.isoformat()}"


def _slack(seconds: int) -> timedelta:
    return timedelta(seconds=min(seconds / 10, MAX_SLACK_SECONDS))


def due_status(
    conn: sqlite3.Connection, routine: Routine, now: datetime | None = None
) -> dict[str, Any]:
    """Where a routine's schedule stands: whether it is due now, and when it is next.

    Due means: it has a schedule, is not paused, no run is running or waiting on
    the manager, its window (if any) is open now, and its interval has passed
    since the last run started, scheduled or by hand (a tenth of the interval
    early, at most :data:`MAX_SLACK_SECONDS`, so a heartbeat on the same interval
    doesn't skip every other beat). A daily or longer schedule with a window counts
    from when the window opened for the last run. A schedule of whole weeks on some
    weekdays (:func:`is_weekly`) is due for a week only when no run has built that
    week (:func:`_weekly_due`). ``slot`` names what a start claims (the week, or the
    run it comes after), so two heartbeats start it once. ``next_at`` is when it will next
    be due (None while paused or a run is in progress). A run left waiting past its
    next scheduled run is closed as missed before this is asked (see
    :func:`_abandon_missed`).
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    schedule = routine.manifest.get("schedule")
    last = runs_of(conn, routine.name, 1)
    last_row = last[0] if last else None
    out: dict[str, Any] = {
        "name": routine.name,
        "title": routine.title,
        "scheduled": bool(schedule),
        "schedule": describe_schedule(schedule) if schedule else None,
        "paused": False,
        "paused_since": None,
        "due": False,
        "reason": "no schedule; it runs only when started",
        "next_at": None,
        "in_progress": None,
        "last_run": None,
    }
    if last_row is not None:
        out["last_run"] = {
            "run_id": last_row["run_id"],
            "started_at": last_row["started_at"],
            "status": last_row["status"],
            "started_by": last_row["started_by"],
        }
    if not schedule:
        return out
    state = schedule_state(routine)
    paused = state["paused"]
    out["paused"] = paused
    out["paused_since"] = state["changed_at"] if paused else None
    busy = conn.execute(
        "SELECT run_id, status FROM routine_runs WHERE routine = ? AND status IN "
        "('running', 'waiting') ORDER BY started_at DESC LIMIT 1",
        (routine.name,),
    ).fetchone()
    if busy is not None:
        out["in_progress"] = {"run_id": busy["run_id"], "status": busy["status"]}
    every = timedelta(seconds=schedule["seconds"])
    started = wake.parse_time(last_row["started_at"]) if last_row is not None else None
    if is_weekly(schedule):
        ready, target, slot = _weekly_due(conn, routine, schedule, now)
    else:
        if started is not None and schedule["between"] and every >= timedelta(days=1):
            # A daily (or longer) windowed routine counts from the window its last run
            # belonged to, so a late or by-hand run never pushes the next one out of
            # tomorrow's window and skips a day.
            started = window_opened(schedule["between"], started)
        ready = started is None or now >= started + every - _slack(schedule["seconds"])
        target = now if ready or started is None else started + every
        slot = f"after:{last_row['run_id'] if last_row is not None else 'none'}"
    target = next_open(schedule["between"], target)
    out["slot"] = slot
    open_now = in_window(schedule["between"], now)
    if paused:
        out["reason"] = "paused"
    elif busy is not None:
        doing = "waiting on the manager" if busy["status"] == "waiting" else "running"
        out["reason"] = f"a run is {doing} ({busy['run_id']})"
    elif ready and open_now:
        out.update(due=True, reason="due now", next_at=now.isoformat(timespec="seconds"))
    elif ready:
        out.update(reason="outside its window", next_at=target.isoformat(timespec="seconds"))
    else:
        out.update(reason="not yet", next_at=target.isoformat(timespec="seconds"))
    return out


def scheduled() -> list[Routine]:
    """Every routine that loads and has a schedule."""
    return [r for _, r, _ in list_routines() if r is not None and r.manifest.get("schedule")]


def due_now(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    """The status of every scheduled routine that is due now."""
    out = []
    for routine in scheduled():
        _abandon_stale(conn, routine)
        status = due_status(conn, routine, now)
        if status["due"]:
            out.append(status)
    return out


def start_due(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    """Start each due routine exactly like ``mm routine run``, marked as scheduled.

    Returns, per routine, its due status plus ``row`` (the run after its scripts:
    finished, failed, or waiting at a judgment step) or ``error`` (it could not
    start).
    """
    results = []
    for status in due_now(conn, now):
        item = dict(status)
        try:
            routine = load(status["name"])
            given = routine.manifest["schedule"]["inputs"]
            row = start_run(conn, routine, given, started_by="schedule", slot=status.get("slot"))
            item["row"] = advance(conn, row["run_id"])
        except SlotTaken:
            continue  # another heartbeat started this one; it is not started twice
        except RoutineError as exc:
            item["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - one broken routine never stops the others
            item["error"] = f"the run broke: {exc}"
        results.append(item)
    return results


# --------------------------------------------------------------------------- plain words

_ZONE_WORDS = {
    "America/Los_Angeles": "Pacific",
    "America/Vancouver": "Pacific",
    "America/Denver": "Mountain",
    "America/Edmonton": "Mountain",
    "America/Phoenix": "Arizona",
    "America/Chicago": "Central",
    "America/New_York": "Eastern",
    "America/Toronto": "Eastern",
    "Pacific/Honolulu": "Hawaii",
    "America/Anchorage": "Alaska",
    "UTC": "UTC",
    "Etc/UTC": "UTC",
    "GMT": "UTC",
}


def zone_words(tz: str) -> str:
    """``America/Los_Angeles`` as "Pacific", ``Europe/Berlin`` as "Berlin time"."""
    if tz in _ZONE_WORDS:
        return _ZONE_WORDS[tz]
    return tz.rsplit("/", 1)[-1].replace("_", " ") + " time"


def every_words(seconds: int) -> str:
    """600 as "every 10 minutes", 3600 as "every hour", 86400 as "every day"."""
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds % size == 0:
            n = seconds // size
            return f"every {unit}" if n == 1 else f"every {n} {unit}s"
    return f"every {seconds} seconds"


def time_words(hour: int, minute: int) -> str:
    """A clock time as "7am", "10:30pm", "noon" or "midnight"."""
    if (hour, minute) == (0, 0):
        return "midnight"
    if (hour, minute) == (12, 0):
        return "noon"
    suffix = "am" if hour < 12 else "pm"
    h = hour % 12 or 12
    return f"{h}{suffix}" if minute == 0 else f"{h}:{minute:02d}{suffix}"


def clock_words(text: str) -> str:
    """``07:00`` as "7am", ``22:30`` as "10:30pm"."""
    at = _clock(text)
    return time_words(at.hour, at.minute)


def describe_schedule(schedule: dict[str, Any]) -> str:
    """A schedule in plain words: "Every 10 minutes, 7am to 10pm Pacific".

    Never the manifest's own syntax (``10m``): that stays machine-friendly on disk.
    """
    words = every_words(schedule["seconds"])
    b = schedule.get("between")
    if b:
        if b.get("days"):
            words += f", {days_words(b['days'])}"
        zone = zone_words(b["tz"]) + (" (this machine's time)" if b.get("local") else "")
        words += f", {clock_words(b['start'])} to {clock_words(b['end'])} {zone}"
    return words[0].upper() + words[1:]


def days_words(days: list[str]) -> str:
    """``["mon", ..., "fri"]`` as "Monday to Friday"; ``["mon", "thu"]``, "Monday and Thursday"."""
    at = [WEEKDAYS.index(d) for d in days]
    names = [_DAY_NAMES[i] for i in at]
    if len(at) >= 3 and at == list(range(at[0], at[0] + len(at))):
        return f"{names[0]} to {names[-1]}"
    if len(names) == 1:
        return f"{names[0]}s only"
    return ", ".join(names[:-1]) + f" and {names[-1]}"


def schedule_zone(schedule: dict[str, Any] | None) -> str | None:
    """The timezone a schedule's times are shown in (its window's), or None for UTC."""
    if schedule and schedule.get("between"):
        return schedule["between"]["tz"]
    return None


def relative_words(at: datetime, now: datetime | None = None) -> str:
    """ "in 14 minutes", "45 hours ago", "in 3 days", "in under a minute", "just now".

    Hours up to two days, so 45 hours is never "1 day".
    """
    now = now or datetime.now(UTC)
    seconds = int((at - now).total_seconds())
    future, span = seconds > 0, abs(seconds)
    if span < 60:
        return "in under a minute" if future else "just now"
    for unit, size, least in (("day", 86400, 2 * 86400), ("hour", 3600, 3600), ("minute", 60, 60)):
        if span >= least:
            n = span // size
            text = f"{n} {unit}{'s' if n != 1 else ''}"
            return f"in {text}" if future else f"{text} ago"
    return "just now"  # pragma: no cover - the loop always returns


def moment_words(at: datetime, tz: str | None, now: datetime | None = None) -> str:
    """A moment on the schedule's clock with a hint: "11:27am Pacific, in 14 minutes"."""
    return f"{at_words(at, tz, now)}, {relative_words(at, now)}"


def schedule_words(status: dict[str, Any], tz: str | None, now: datetime | None = None) -> str:
    """Where a schedule stands, in one plain sentence fragment, from :func:`due_status`.

    "Paused since 10:05am Pacific", "Due now", "Next at 11:27am Pacific, in 14
    minutes", "Next after the run in progress".
    """
    now = now or datetime.now(UTC)
    if status["paused"]:
        since = wake.parse_time(status.get("paused_since"))
        return f"Paused since {at_words(since, tz, now)}" if since else "Paused"
    if status["in_progress"] is not None:
        return "Next after the run in progress"
    if status["due"]:
        return "Due now"
    at = wake.parse_time(status["next_at"])
    if at is None:
        return "Next run unknown"
    tail = " (when its window opens)" if status["reason"] == "outside its window" else ""
    return f"Next at {moment_words(at, tz, now)}{tail}"


def last_run_words(status: dict[str, Any], tz: str | None, now: datetime | None = None) -> str:
    """ "Last run at 10:05am Pacific, 12 minutes ago (scheduled)", or "Never run yet"."""
    last = status.get("last_run")
    at = wake.parse_time(last["started_at"]) if last else None
    if at is None:
        return "Never run yet"
    return f"Last run at {moment_words(at, tz, now)} ({started_words(last['started_by'])})"


def at_words(at: datetime, tz: str | None, now: datetime | None = None) -> str:
    """A moment on the schedule's own clock: "3:10pm Pacific", "tomorrow 7am Pacific"."""
    now = now or datetime.now(UTC)
    zone = ZoneInfo(tz) if tz else UTC
    local, today = at.astimezone(zone), now.astimezone(zone).date()
    clock = time_words(local.hour, local.minute)
    if local.date() == today:
        day = ""
    elif local.date() == today + timedelta(days=1):
        day = "tomorrow "
    else:
        day = f"{local.strftime('%a %b')} {local.day} "
    return f"{day}{clock} {zone_words(tz) if tz else 'UTC'}"


def started_words(started_by: str | None) -> str:
    """How a run started, for the history: "scheduled", or "manual" and from where."""
    return {
        "schedule": "scheduled",
        "app": "manual, from the app",
        "cli": "manual, from the command line",
    }.get(started_by or "", started_by or "manual")


# --------------------------------------------------------------------------- the badge


VIEWED = "routines_viewed_at"


def attention_count(conn: sqlite3.Connection) -> int:
    """Runs waiting on the manager, plus runs that failed since the user last looked."""
    viewed = wake.get_meta(conn, VIEWED) or ""
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM routine_runs WHERE status = 'waiting' OR "
            "(status = 'failed' AND COALESCE(finished_at, '') > ?)",
            (viewed,),
        ).fetchone()[0]
    )


def mark_viewed(conn: sqlite3.Connection) -> None:
    wake.set_meta(conn, VIEWED, now_iso())


# --------------------------------------------------------------------------- suggestions

SUGGEST_PREFIX = "routine-suggest:"


def _never_context(fingerprint: str) -> str:
    return f"routine-never:{fingerprint}"


def said_never(conn: sqlite3.Connection, fingerprint: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM decisions WHERE context = ? AND invalidated_at IS NULL "
            "AND superseded_by IS NULL LIMIT 1",
            (_never_context(fingerprint),),
        ).fetchone()
        is not None
    )


def _suggestion(conn: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM routine_suggestions WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()


def _card_body(title: str, why: str, manifest: dict[str, Any]) -> str:
    e = html.escape
    steps = "".join(
        f"<li><strong>{e(s['id'])}</strong>: "
        + (
            f"a script, <code>{e(' '.join(s['run']))}</code>"
            if s["type"] == "script"
            else f"the manager decides: {e(s['prompt'])}"
        )
        + "</li>"
        for s in manifest["steps"]
    )
    sections = ", ".join(
        e(s.get("title") or s["type"]) + f" ({e(s['type'])})" for s in manifest["view"]["sections"]
    )
    eff = manifest["efficiency"]
    return (
        f"<p>You keep asking for this: {e(why)}</p>"
        f"<p>As a routine, <strong>{e(title)}</strong> runs from the Routines page or one "
        "command, keeps every run's output, and gets cheaper as it learns what it already "
        "read.</p>"
        f"<p>The draft: {e(manifest['goal'])}</p><ol>{steps}</ol>"
        f"<p>Its page would show: {sections}.</p>"
        f'<p class="ads-muted">Expected to take about {e(str(eff["expected_seconds"]))} s, '
        f"judgment on the {e(str(eff['model_tier']))} model tier. It stays on this machine and "
        "is never committed.</p>"
    )


def suggest(conn: sqlite3.Connection, *, title: str, why: str, draft: Any) -> tuple[str, str]:
    """Offer the user a routine on the deck. Returns the card key and what happened.

    The same title again revises the open offer instead of adding a second one.
    Refused when the user said "Never for this", when it is already a routine, or
    within :data:`NOT_NOW_DAYS` of a "Not now".
    """
    title = " ".join((title or "").split())
    why = " ".join((why or "").split())
    if not title or len(title) > LIMITS["title"]:
        raise RoutineError(f"--title is required, at most {LIMITS['title']} characters")
    if not why or len(why) > 600:
        raise RoutineError("--why says what the user keeps asking for (at most 600 characters)")
    if not isinstance(draft, dict):
        raise RoutineError("the draft is a routine manifest (a JSON object)")
    draft = dict(draft)
    draft.setdefault("title", title)
    manifest = validate(draft)
    fp = decisions.fingerprint(title)
    if said_never(conn, fp):
        raise RoutineError(f"the user said never to a routine for “{title}”; don't offer it again")
    if (routines_dir() / manifest["name"]).exists():
        raise RoutineError(f"there is already a routine named {manifest['name']!r}")
    prior = _suggestion(conn, fp)
    if prior is not None and prior["status"] == "created":
        raise RoutineError(f"“{title}” is already the routine {prior['routine']!r}")
    if prior is not None and prior["status"] == "later":
        when = wake.parse_time(prior["answered_at"])
        if when and datetime.now(UTC) - when < timedelta(days=NOT_NOW_DAYS):
            again = (when + timedelta(days=NOT_NOW_DAYS)).date().isoformat()
            raise RoutineError(
                f"the user said not now on {when.date().isoformat()}; don't offer it again "
                f"before {again}"
            )
    offers = int(prior["offers"]) if prior is not None else 0
    if prior is not None and prior["status"] == "open":
        key, verb = prior["card_key"], "updated the open offer"
    else:
        key = SUGGEST_PREFIX + fp + (f"-{offers + 1}" if offers else "")
        offers += 1
        verb = "offered"
    deck.add_card(
        conn,
        key=key,
        title=f"Make “{title}” a routine?",
        body=_card_body(title, why, manifest),
        options=[
            deck.Option("create", "Create it", "Scaffold the routine from this draft"),
            deck.Option("later", "Not now", f"Ask again in {NOT_NOW_DAYS} days at the earliest"),
            deck.Option("never", "Never for this", "Don't offer a routine for this again"),
        ],
        recommend="create",
        asked=why,
    )
    now = now_iso()
    spec = json.dumps(to_spec(manifest))
    if prior is None:
        conn.execute(
            "INSERT INTO routine_suggestions (fingerprint, title, why, draft, card_key, status, "
            "offers, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?)",
            (fp, title, why, spec, key, offers, now, now),
        )
    else:
        conn.execute(
            "UPDATE routine_suggestions SET title = ?, why = ?, draft = ?, card_key = ?, "
            "status = 'open', offers = ?, answered_at = NULL, updated_at = ? WHERE id = ?",
            (title, why, spec, key, offers, now, prior["id"]),
        )
    conn.commit()
    return key, verb


def _answer_hook(conn: sqlite3.Connection, card: deck.Card, outcome: deck.Outcome) -> list[str]:
    if not card.key.startswith(SUGGEST_PREFIX) or outcome.action == "put_aside":
        return []
    row = conn.execute(
        "SELECT * FROM routine_suggestions WHERE card_key = ?", (card.key,)
    ).fetchone()
    if row is None:
        return []
    now = now_iso()
    try:
        if outcome.answer == "create":
            draft = json.loads(row["draft"])
            routine = scaffold(draft["name"], draft["title"], draft["goal"], draft)
            conn.execute(
                "UPDATE routine_suggestions SET status = 'created', routine = ?, answered_at = ?, "
                "updated_at = ? WHERE id = ?",
                (routine.name, now, now, row["id"]),
            )
            conn.commit()
            return [
                f"The routine is scaffolded at {routine.folder}: write its scripts and SKILL.md "
                f"so they do the real work, then `mm routine run {routine.name}`."
            ]
        if outcome.answer == "never":
            decisions.record_decision(
                conn,
                question=f"Offer a routine for “{row['title']}”?",
                answer="never",
                scope="global",
                rationale=outcome.note,
                context=_never_context(row["fingerprint"]),
            )
            status = "never"
        elif outcome.answer == "later":
            status = "later"
        else:
            status = "declined"
        conn.execute(
            "UPDATE routine_suggestions SET status = ?, answered_at = ?, updated_at = ? "
            "WHERE id = ?",
            (status, now, now, row["id"]),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - a hook must not raise
        return [f"Scaffolding the routine failed ({exc}); create it with `mm routine new`."]
    return {
        "never": ["It is remembered: never offer a routine for this again."],
        "later": [f"Don't offer it again for {NOT_NOW_DAYS} days."],
    }.get(status, [])


deck.register_answer_hook(_answer_hook)
