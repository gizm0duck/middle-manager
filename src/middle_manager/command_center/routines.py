"""Routines: work the user asks for again and again, made efficient, inspectable and repeatable.

A routine is a folder on this machine, ``<MM_HOME>/routines/<name>/``. ``.mm/`` is
gitignored and ``mm hygiene check`` refuses to commit a routine even when the
ignore is bypassed, so a routine never leaves the installation. The folder holds:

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
``name``, ``title``, ``goal``, ``inputs``, ``steps``, ``outputs``, ``view`` and
``efficiency``:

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

Running
-------
:func:`start_run` records the run and writes its inputs; :func:`advance` runs the
script steps in order. Each is started with ``shell=False`` in the routine folder,
with a small fixed environment plus these variables, and is killed at its
timeout:

``MM_ROUTINE``, ``MM_ROUTINE_DIR``, ``MM_RUN_ID``, ``MM_RUN_DIR``, ``MM_STATE_DIR``,
``MM_INPUTS`` (the inputs file), ``MM_INPUT_<NAME>`` (each input's value),
``MM_PREV_OUTPUT`` (the previous step's output file, empty for the first step),
``MM_STEP_OUTPUT`` (where this step writes its JSON) and ``MM_OUTPUT`` (the run's
``output.json``).

An input's value only ever reaches a script as an environment variable and in the
inputs file: never in its argument list, never through a shell.

At the first judgment step the run waits on the manager: ``mm routine run``
prints what to read and where to write, and a run started from the app raises
``app_routine_run``. ``mm routine continue`` runs the rest; ``mm routine finish``
closes a run whose last step is the judgment. Output is the run's ``output.json``
if a step wrote it, else the last step's output; ``summary.txt`` (or the
output's ``summary``) is the run's one-line summary.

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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
STARTERS = ("cli", "app")

#: Interpreters a step may name first; ``python`` is the one running mm.
INTERPRETERS = {
    "python": sys.executable,
    "python3": sys.executable,
    "sh": "/bin/sh",
    "bash": "bash",
    "node": "node",
}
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

_TOP = {"name", "title", "goal", "inputs", "steps", "outputs", "view", "efficiency"}
_FIELDS = {
    "input": {"name", "type", "default", "choices", "label", "help"},
    "script": {"id", "type", "run", "timeout"},
    "judgment": {"id", "type", "prompt", "input", "output"},
    "efficiency": {"expected_seconds", "model_tier"},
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
        for k in ("help", "choices", "default"):
            if i.get(k) not in (None, ""):
                entry[k] = i[k]
        inputs.append(entry)
    return {
        "name": manifest["name"],
        "title": manifest["title"],
        "goal": manifest["goal"],
        "inputs": inputs,
        "steps": steps,
        "outputs": manifest["outputs"],
        "view": _strip_view(manifest["view"]),
        "efficiency": manifest["efficiency"],
    }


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
    for folder in sorted(p for p in root.iterdir() if (p / "routine.json").is_file()):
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


def runs_of(conn: sqlite3.Connection, name: str, limit: int | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM routine_runs WHERE routine = ? ORDER BY started_at DESC, id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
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


def running_run(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM routine_runs WHERE routine = ? AND status = 'running' LIMIT 1", (name,)
    ).fetchone()


def start_run(
    conn: sqlite3.Connection,
    routine: Routine,
    given: dict[str, Any] | None = None,
    *,
    started_by: str = "cli",
) -> sqlite3.Row:
    """Record a new run and write its inputs. Refuses while another run is running."""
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
    (folder / "logs").mkdir(parents=True)
    routine.state_dir.mkdir(exist_ok=True)
    (folder / "inputs.json").write_text(json.dumps(inputs, indent=2), encoding="utf-8")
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
    conn.execute(
        "INSERT INTO routine_runs (routine, run_id, started_by, started_at, updated_at, status, "
        "steps, current_step, inputs, run_dir) VALUES (?, ?, ?, ?, ?, 'running', ?, 0, ?, ?)",
        (
            routine.name,
            run_id,
            started_by,
            now,
            now,
            json.dumps(steps),
            json.dumps(inputs),
            str(folder),
        ),
    )
    conn.commit()
    return get_run(conn, run_id)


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
    for name, value in json.loads(row["inputs"] or "{}").items():
        text = ("true" if value else "false") if isinstance(value, bool) else str(value)
        env[f"MM_INPUT_{name.upper()}"] = text
    return env


def _argv_for(step: dict[str, Any]) -> list[str]:
    run = list(step["run"])
    if run[0] in INTERPRETERS:
        run[0] = INTERPRETERS[run[0]]
    return run


def _run_script(
    routine: Routine, row: sqlite3.Row, step: dict[str, Any], previous: str
) -> dict[str, Any]:
    """Run one script step: no shell, its own process group, killed at its timeout."""
    logs = Path(row["run_dir"]) / "logs"
    started = time.monotonic()
    result: dict[str, Any] = {"started_at": now_iso(), "exit_code": None, "status": "failed"}
    with (
        open(logs / f"{step['id']}.stdout.txt", "wb") as out,
        open(logs / f"{step['id']}.stderr.txt", "wb") as err,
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
            proc.wait()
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
    (run_dir / "summary.txt").write_text(text + "\n", encoding="utf-8")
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
            if row["started_by"] == "app":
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
        i += 1
        _update(conn, run_id, steps=steps, current_step=i)
    return _complete(conn, routine, get_run(conn, run_id), steps)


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
    """The manager wrote the judgment step's output: record it and run the rest."""
    routine, row, step = _waiting_step(conn, run_id)
    output = Path(row["run_dir"]) / step["output"]
    if not output.is_file():
        raise RoutineError(f"write the judgment step's output first: {output}")
    if output.suffix == ".json":
        try:
            json.loads(output.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RoutineError(f"{output} is not valid JSON: {exc}") from exc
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

    thread = threading.Thread(target=work, name=f"routine-{routine.name}", daemon=True)
    _THREADS[:] = [t for t in _THREADS if t.is_alive()] + [thread]
    thread.start()
    return run_id


def wait_for_background(timeout: float = 30) -> None:
    """Join the browser's running routines (tests and a clean shutdown)."""
    for thread in list(_THREADS):
        thread.join(timeout)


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
