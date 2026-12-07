"""Routines Middle Manager ships: templates in the repository, installed into a home once.

A user's routine lives only in ``<MM_HOME>/routines/<name>/`` and is never
committed (see :mod:`routines`). A *template* is the other kind: a routine written
for everyone, kept in the repository at :data:`TEMPLATE_ROOT`/``<name>/`` with
nothing but :data:`TEMPLATE_FILES` (``routine.json``, ``SKILL.md``, an optional
``view.html`` and ``scripts/``). It never holds ``state/`` or ``runs/``: those are
what a run leaves in a user's copy, and ``mm hygiene check`` refuses them under
the template root, so a routine copied out of a home cannot pass as a template.

:func:`install` copies each template into the home **only when the home has no
routine of that name and never had this one**, and says one line per template:

- *installed*, with whether it runs on a schedule and when it first runs, or that
  its schedule was installed paused;
- *skipped*, when it was installed once and the user has since removed it: the
  ledger (:data:`LEDGER`, ``<MM_HOME>/routines/shipped.json``) records every
  template ever installed, so a removed one stays removed;
- *left alone*, when the home already has a routine of that name, whether it came
  from this template (edited or not) or is the user's own. Nothing is ever
  overwritten or merged, and a newer template is never applied by itself: the
  line says when the template has changed since it was installed.

What a copy came from is in its ``state/`` folder, :data:`MARKER`: the template's
name and the digest of its files when installed, so a later version can offer an
upgrade (never force one). The digest (:func:`digest`) is a SHA-256 over the
template's files, so no version number has to be kept by hand.

A template with a ``schedule`` runs unattended. On a new home (``mm setup``'s
first run) it is installed active and its line says when it first runs; on an
existing home (an update, ``mm routine install``) it is installed with its
schedule paused, so an update never switches a routine on without the user.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from middle_manager.command_center import routines

#: Where shipped templates live, relative to the repository root.
TEMPLATE_ROOT = "src/middle_manager/routine_templates"
#: The only files a template holds: these, and anything under ``scripts/``.
TEMPLATE_FILES = ("routine.json", "SKILL.md", "view.html")
TEMPLATE_DIRS = ("scripts",)
#: Never part of a template, though a checkout may have them next to one.
_IGNORED = {"__pycache__", ".DS_Store"}
#: In a copy's ``state/``: which template it came from.
MARKER = "mm-template.json"
#: In ``<MM_HOME>/routines/``: every template this home has installed.
LEDGER = "shipped.json"


def templates_root() -> Path:
    """The repository's template folder (it need not exist)."""
    return Path(__file__).resolve().parents[1] / "routine_templates"


def is_template_file(rel: str | Path) -> bool:
    """Is ``rel`` (a path inside one template's folder) a file a template may hold?"""
    parts = Path(rel).parts
    if not parts or any(p in _IGNORED or p.endswith(".pyc") for p in parts):
        return False
    if len(parts) == 1:
        return parts[0] in TEMPLATE_FILES
    return parts[0] in TEMPLATE_DIRS


def _files(folder: Path) -> list[tuple[str, Path]]:
    """Every file under ``folder`` as ``(relative posix path, path)``, sorted, ignoring caches."""
    out = []
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if not path.is_file() or any(p in _IGNORED or p.endswith(".pyc") for p in rel.parts):
            continue
        out.append((rel.as_posix(), path))
    return out


def digest(folder: Path) -> str:
    """A SHA-256 over the template files in ``folder`` (paths and bytes), as hex."""
    h = hashlib.sha256()
    for rel, path in _files(folder):
        if not is_template_file(rel):
            continue
        h.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def scan(folder: Path, terms: list | None = None) -> list[str]:
    """What in a template folder would leak an installation: every finding, rendered.

    A file a template may not hold, and in the files it may: a home path, an email,
    a link to a private host, and any of ``terms`` (an installation's private names,
    :func:`middle_manager.hygiene.private_terms`).
    """
    from middle_manager import hygiene

    problems = []
    lines: list[tuple[str, int, str]] = []
    for rel, path in _files(folder):
        if not is_template_file(rel):
            problems.append(f"{folder.name}/{rel}: not a template file")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        lines += [(f"{folder.name}/{rel}", i, line) for i, line in enumerate(text.splitlines(), 1)]
    found = hygiene.scan_lines(lines, terms or []) + hygiene.host_findings(lines)
    return problems + [f.render() for f in found]


@dataclass(frozen=True)
class Template:
    name: str
    folder: Path
    manifest: dict[str, Any] | None
    problem: str | None
    digest: str


def shipped(root: Path | None = None) -> list[Template]:
    """Every template folder under ``root``, loaded and checked like a routine."""
    root = root or templates_root()
    if not root.is_dir():
        return []
    out = []
    for folder in sorted(p for p in root.iterdir() if (p / "routine.json").is_file()):
        manifest, problem = None, None
        stray = [rel for rel, _ in _files(folder) if not is_template_file(rel)]
        try:
            if stray:
                raise routines.RoutineError(
                    f"it holds {', '.join(stray)}; a template holds only "
                    f"{', '.join(TEMPLATE_FILES)} and scripts/"
                )
            spec = json.loads((folder / "routine.json").read_text(encoding="utf-8"))
            manifest = routines.validate(spec, folder)
        except ValueError as exc:
            problem = f"routine.json is not valid JSON: {exc}"
        except routines.RoutineError as exc:
            problem = str(exc).replace("\n", " ")
        out.append(Template(folder.name, folder, manifest, problem, digest(folder)))
    return out


def _ledger_path() -> Path:
    return routines.routines_dir() / LEDGER


def ledger() -> dict[str, dict[str, Any]]:
    """Every template this home has installed: name to ``{digest, installed_at}``."""
    try:
        data = json.loads(_ledger_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    installed = data.get("installed") if isinstance(data, dict) else None
    return installed if isinstance(installed, dict) else {}


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def origin(folder: Path) -> dict[str, Any] | None:
    """The template a routine folder came from, from its marker, or None."""
    try:
        data = json.loads((folder / "state" / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("template") else None


@dataclass(frozen=True)
class Outcome:
    name: str
    #: installed, skipped, left_alone or not_installed
    action: str
    line: str


def _schedule_words(manifest: dict[str, Any], active: bool, now: datetime) -> str:
    schedule = manifest.get("schedule")
    name = manifest["name"]
    if not schedule:
        return f"It has no schedule: it runs only when started (`mm routine run {name}`)."
    words = routines.describe_schedule(schedule)
    if not active:
        return (
            f"Its schedule ({words}) is paused, so nothing runs until `mm routine resume {name}`."
        )
    tz = routines.schedule_zone(schedule)
    first = routines.next_open(schedule["between"], now)
    when = (
        "at the next heartbeat (its window is open now)"
        if first <= now
        else f"at {routines.moment_words(first, tz, now)}"
    )
    return (
        f"It runs on a schedule, {words[0].lower() + words[1:]}; the first run is {when}, "
        f"while a manager session's heartbeat runs. `mm routine pause {name}` stops it."
    )


def plan(
    root: Path | None = None, *, enable_schedules: bool = False, now: datetime | None = None
) -> list[tuple[Template, Outcome]]:
    """What :func:`install` would do for each template, without writing anything."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    home = routines.routines_dir()
    done = ledger()
    out = []
    for t in shipped(root):
        folder = home / t.name
        if folder.exists():
            came = origin(folder)
            if came is None or came.get("template") != t.name:
                why = "you already have a routine with this name, and it is never overwritten"
            else:
                edited = digest(folder) != came.get("digest")
                newer = t.digest != came.get("digest")
                why = "installed from the shipped template"
                if edited:
                    why += "; your edits are kept"
                if newer:
                    why += (
                        "; the shipped template has changed since, and the change is not "
                        "applied to your copy"
                    )
            out.append((t, Outcome(t.name, "left_alone", f"{t.name}: left alone; {why}.")))
            continue
        if t.name in done:
            when = str(done[t.name].get("installed_at", ""))[:10] or "earlier"
            line = (
                f"{t.name}: skipped; it was installed on {when} and you removed it, so it "
                "stays removed."
            )
            out.append((t, Outcome(t.name, "skipped", line)))
            continue
        if t.manifest is None:
            line = f"{t.name}: not installed; the shipped template does not load: {t.problem}"
            out.append((t, Outcome(t.name, "not_installed", line)))
            continue
        line = f"{t.name}: installed ({t.manifest['title']}). " + _schedule_words(
            t.manifest, enable_schedules, now
        )
        out.append((t, Outcome(t.name, "installed", line)))
    return out


def install(
    root: Path | None = None,
    *,
    enable_schedules: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> list[Outcome]:
    """Install every shipped template this home lacks and never had; one outcome each.

    ``enable_schedules`` is for a new home only: otherwise a scheduled template is
    installed paused. ``dry_run`` returns the same outcomes and writes nothing.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    results = []
    for t, outcome in plan(root, enable_schedules=enable_schedules, now=now):
        if dry_run or outcome.action != "installed":
            results.append(outcome)
            continue
        try:
            _copy(t, enable_schedules=enable_schedules, now=now)
        except (OSError, routines.RoutineError) as exc:
            outcome = Outcome(t.name, "not_installed", f"{t.name}: not installed; {exc}")
        results.append(outcome)
    return results


def _copy(t: Template, *, enable_schedules: bool, now: datetime) -> None:
    folder = routines.routines_dir() / t.name
    staging = folder.with_name(f".{t.name}.{secrets.token_hex(4)}.installing")
    try:
        for rel, path in _files(t.folder):
            if not is_template_file(rel):
                continue
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        for sub in ("scripts", "state", "runs"):
            (staging / sub).mkdir(parents=True, exist_ok=True)
        at = now.isoformat(timespec="seconds")
        _write_json(
            staging / "state" / MARKER,
            {"template": t.name, "digest": t.digest, "installed_at": at},
        )
        if t.manifest and t.manifest.get("schedule") and not enable_schedules:
            _write_json(
                staging / "state" / routines.SCHEDULE_STATE,
                {"paused": True, "changed_at": at, "changed_by": "install"},
            )
        if folder.exists():
            raise routines.RoutineError(f"a routine {t.name!r} appeared while installing")
        os.rename(staging, folder)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    done = ledger()
    done[t.name] = {"digest": t.digest, "installed_at": now.isoformat(timespec="seconds")}
    _write_json(_ledger_path(), {"installed": done})
