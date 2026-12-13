"""Routines Middle Manager ships: templates in the repository, installed into a home once.

A user's routine lives only in ``<MM_HOME>/routines/<name>/`` and is never
committed (see :mod:`routines`). A *template* is the other kind: a routine written
for everyone, kept in the repository at :data:`TEMPLATE_ROOT`/``<name>/`` with
nothing but :data:`TEMPLATE_FILES` (``routine.json``, ``SKILL.md``, an optional
``view.html`` and ``scripts/``). It never holds ``state/`` or ``runs/``, at its top
or under ``scripts/``, nor a database: those are what a run leaves in a user's
copy, and ``mm hygiene check`` refuses them under the template root, so a routine
copied out of a home cannot pass as a template.

:func:`install` copies a template into the home **only when the home has no
routine of that name and was never offered this one**, and says one line per
template:

- *installed*, with whether it runs on a schedule and when it first runs, or that
  its schedule was installed paused;
- *skipped*, when it was offered before: installed and since removed by the user,
  left out because the user had their own routine of that name (which they may
  since have deleted), or an install that never finished. A routine of that name
  that ran here before is skipped too, so a shipped copy never inherits someone
  else's run history. Each such line names ``mm routine install <name>``, which
  adds it on purpose;
- *left alone*, when the home already has a routine of that name, whether it came
  from this template (edited or not) or is the user's own. Nothing is ever
  overwritten or merged, and a newer template is never applied by itself: the
  line says when the template has changed since it was installed;
- *not installed*, when the template does not load or the install failed, with
  why.

The record of what was offered is the ledger, :data:`LEDGER` in
``<MM_HOME>/routines/``. It is read strictly: a ledger that exists but cannot be
read or is malformed installs nothing and changes nothing, and every line names
it. Every write is copied into the state database too (``app_meta``,
:data:`MIRROR_KEY`), so a ledger file that is deleted, or replaced by an older
one, never brings a removed routine back: what the database remembers is read
under the file, and the next install writes the file whole again. It is replaced
whole (a temporary file and a rename), under an exclusive lock on the routines
folder that the whole install holds. An install records its
intent first, then puts the folder in place, then completes the record; a failure
at any step takes the folder back out, so no routine is live that the record does
not hold. A process killed between the folder and the record leaves an intent and
a folder, which the next install completes.

What a copy came from is in its ``state/`` folder, :data:`MARKER`: the template's
name and the digest of its files when installed, so a later version can offer an
upgrade (never force one). The digest (:func:`digest`) is a SHA-256 over the
template's files, so no version number has to be kept by hand.

A template with a ``schedule`` runs unattended. In a new home (``mm setup`` in a
home that held no configuration, no database and no routines folder) it is
installed active and its line says when it first runs; in every other case,
``mm routine install`` included, it is installed with its schedule paused, so an
update never switches a routine on without the user. Every template says
``"shipped": true`` in its ``routine.json``, and a shipped copy runs only on a
recorded "on": its ``state/`` must say ``"paused": false`` in so many words, which
only a new home's install and ``mm routine resume`` write. With nothing readable
there it is paused, and ``mm routine due`` says so once
(:func:`routines.schedule_state`).

:func:`remove` (``mm routine remove NAME``) takes any routine out of the home: its
folder is moved aside to ``<MM_HOME>/removed-routines/``, its run history stays,
and a shipped one stays removed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from middle_manager.command_center import routines
from middle_manager.paths import db_path

#: Where shipped templates live, relative to the repository root.
TEMPLATE_ROOT = "src/middle_manager/routine_templates"
#: The only files a template holds: these, and what ``scripts/`` may hold.
TEMPLATE_FILES = ("routine.json", "SKILL.md", "view.html")
TEMPLATE_DIRS = ("scripts",)
#: Folders a run leaves in a user's copy; never in a template, not even under scripts/.
_RUN_FOLDERS = {"state", "runs"}
#: Files that hold data, not code: never in a template.
_DATA_SUFFIXES = (".db", ".sqlite", ".sqlite3")
#: Never part of a template, though a checkout may have them next to one.
_IGNORED = {"__pycache__", ".DS_Store"}
#: In a copy's ``state/``: which template it came from.
MARKER = "mm-template.json"
#: In ``<MM_HOME>/routines/``: every template this home was offered.
LEDGER = "shipped.json"
#: A ledger entry's ``state``.
INSTALLING, INSTALLED, OFFERED = "installing", "installed", "offered"
#: Where the ledger is copied in the state database's ``app_meta``.
MIRROR_KEY = "routines.shipped"
#: Where ``mm routine remove`` puts a routine's folder, in the home.
REMOVED = "removed-routines"
#: The folder an install stages a copy in, beside the routines.
_STAGING = re.compile(r"^\.[a-z0-9][a-z0-9-]{0,47}\.[0-9a-f]{8}\.(installing|removing)$")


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
    if parts[0] not in TEMPLATE_DIRS or any(p in _RUN_FOLDERS for p in parts[1:]):
        return False
    return not parts[-1].lower().endswith(_DATA_SUFFIXES)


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


def _load_template(folder: Path) -> Template:
    manifest, problem, sha = None, None, ""
    try:
        if not (folder / "routine.json").is_file():
            raise routines.RoutineError("it has no routine.json")
        stray = [rel for rel, _ in _files(folder) if not is_template_file(rel)]
        if stray:
            raise routines.RoutineError(
                f"it holds {', '.join(stray)}; a template holds only "
                f"{', '.join(TEMPLATE_FILES)} and scripts/ (no state/, runs/ or database)"
            )
        spec = json.loads((folder / "routine.json").read_text(encoding="utf-8"))
        checked = routines.validate(spec, folder)
        if not checked.get("shipped"):
            raise routines.RoutineError(
                'its routine.json does not say "shipped": true, which every template says '
                "so that its copy runs only on a recorded resume"
            )
        manifest = checked
        sha = digest(folder)
    except ValueError as exc:
        problem = f"routine.json is not valid JSON: {exc}"
    except routines.RoutineError as exc:
        problem = str(exc).replace("\n", " ")
    except OSError as exc:
        problem = str(exc)
    return Template(folder.name, folder, manifest, problem, sha)


def shipped(root: Path | None = None) -> list[Template]:
    """Every template folder under ``root``, loaded and checked like a routine.

    A folder without a ``routine.json`` is listed too, with that as its problem, so
    it gets a line rather than nothing.
    """
    root = root or templates_root()
    if not root.is_dir():
        return []
    folders = sorted(
        p
        for p in root.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name not in _IGNORED
    )
    return [_load_template(folder) for folder in folders]


# --------------------------------------------------------------------------- the ledger


class LedgerUnreadable(routines.RoutineError):
    """The ledger exists but cannot be read or is malformed; nothing may change."""


def _ledger_path() -> Path:
    return routines.routines_dir() / LEDGER


def ledger() -> dict[str, Any]:
    """Every template this home was offered: name to its entry.

    An entry is ``{"state", "digest", "at"}`` with ``state`` one of
    :data:`INSTALLING`, :data:`INSTALLED` and :data:`OFFERED`; an entry that is
    not an object still records that
    the template was offered. The file's entries are laid over the copy in the
    database, so a missing ledger is what the database remembers (nothing, in a
    home that never had one); one that exists but cannot be read, or is not
    ``{"installed": {...}}``, raises :class:`LedgerUnreadable`.
    """
    return {**(_mirror_read() or {}), **_file_ledger()}


def _file_ledger() -> dict[str, Any]:
    path = _ledger_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerUnreadable(f"{path} cannot be read ({_plain(exc)})") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise LedgerUnreadable(f"{path} is not valid JSON ({exc})") from exc
    entries = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        raise LedgerUnreadable(f'{path} is not {{"installed": {{...}}}}')
    return entries


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _write_ledger(entries: dict[str, Any]) -> None:
    """Replace the ledger whole, then its copy in the database; either failing raises OSError."""
    _write_json(_ledger_path(), {"installed": entries})
    _mirror_write(entries)


def _mirror_read() -> dict[str, Any] | None:
    """The ledger's copy in the database, read-only; None when there is none or it can't be read."""
    path = db_path()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (MIRROR_KEY,)).fetchone()
        finally:
            conn.close()
        data = json.loads(row[0]) if row and row[0] else None
    except (sqlite3.Error, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _mirror_write(entries: dict[str, Any]) -> None:
    from middle_manager.state import init_db

    try:
        conn = init_db()
        try:
            conn.execute(
                "INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (MIRROR_KEY, json.dumps(entries), routines.now_iso()),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise OSError(f"the copy of {LEDGER} in {db_path()} could not be written ({exc})") from exc


def _state(entry: Any) -> str:
    """An entry's state; one that is not an object counts as installed."""
    if isinstance(entry, dict) and entry.get("state") in (INSTALLING, INSTALLED, OFFERED):
        return entry["state"]
    return INSTALLED


#: How long an install waits for another to let go of the routines folder.
LOCK_SECONDS = 60


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """Hold an exclusive lock on the routines folder, so installs never interleave.

    Raises ``TimeoutError`` (an ``OSError``) when another install holds it for
    over :data:`LOCK_SECONDS`.
    """
    from middle_manager import time_budget

    folder = routines.routines_dir()
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY)
    try:
        if not time_budget.flock_within(fd, LOCK_SECONDS):
            raise TimeoutError(
                f"another install or removal held the routines folder for over {LOCK_SECONDS} s"
            )
        yield
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- planning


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
    #: installed, skipped, left_alone, not_installed, cleaned (a leftover removed), or
    #: blocked (the home itself is in the way: nothing was installed or changed)
    action: str
    line: str
    #: The ledger entry this outcome records, if any (not part of what it says).
    record: dict[str, Any] | None = field(default=None, compare=False, repr=False)


def _plain(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        where = f": {exc.filename}" if exc.filename else ""
        return f"{exc.strerror}{where}"
    return str(exc).replace("\n", " ") or type(exc).__name__


def _schedule_words(manifest: dict[str, Any], active: bool, now: datetime) -> str:
    """What an installed line says: when it runs (or that it is paused), and how to stop it."""
    schedule = manifest.get("schedule")
    name = manifest["name"]
    remove = f"`mm routine remove {name}` takes it out."
    if not schedule:
        return f"It has no schedule: it runs only when started (`mm routine run {name}`). {remove}"
    words = routines.describe_schedule(schedule)
    if not active:
        return (
            f"Its schedule ({words}) is paused, so nothing runs until "
            f"`mm routine resume {name}`. {remove}"
        )
    tz = routines.schedule_zone(schedule)
    first = routines.next_open(schedule["between"], now)
    if first > now:
        when = f"at {routines.moment_words(first, tz, now)}"
    elif schedule["between"]:
        when = "at the next heartbeat (its window is open now)"
    else:
        when = "at the next heartbeat"
    return (
        f"It runs on a schedule, {words[0].lower() + words[1:]}; the first run is {when}, "
        f"while a manager session's heartbeat runs. What it does: {manifest['goal']} "
        f"`mm routine pause {name}` stops it; {remove}"
    )


def _ran_before(name: str) -> bool:
    """Has a routine of this name run in this home? Read-only; never creates the database."""
    path = db_path()
    if not path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT 1 FROM routine_runs WHERE routine = ? LIMIT 1", (name,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return row is not None


def _was_removed(name: str) -> bool:
    """Did ``mm routine remove`` move a routine of this name aside in this home?"""
    pattern = re.compile(rf"^{re.escape(name)}-\d{{8}}T\d{{6}}Z(-[0-9a-f]{{4}})?$")
    try:
        return any(p.is_dir() and pattern.match(p.name) for p in removed_dir().iterdir())
    except OSError:
        return False


def _add(name: str) -> str:
    return f"`mm routine install {name}` adds it"


def _decide(
    t: Template, entry: Any, *, explicit: bool, enable_schedules: bool, now: datetime
) -> Outcome:
    at = now.isoformat(timespec="seconds")
    folder = routines.routines_dir() / t.name
    if folder.exists() or folder.is_symlink():
        came = origin(folder)
        if came is None or came.get("template") != t.name:
            why = "you already have a routine with this name, and it is never overwritten"
            record = None if entry is not None else {"state": OFFERED, "digest": t.digest, "at": at}
            return Outcome(t.name, "left_alone", f"{t.name}: left alone; {why}.", record)
        why = "installed from the shipped template"
        try:
            if digest(folder) != came.get("digest"):
                why += "; your edits are kept"
        except OSError as exc:
            why += f"; your copy could not be read to compare ({_plain(exc)})"
        if t.digest and t.digest != came.get("digest"):
            why += (
                "; the shipped template has changed since, and the change is not applied "
                "to your copy"
            )
        record = None
        if entry is None or _state(entry) != INSTALLED:
            # An install cut short after its folder went in place: complete its record.
            record = {
                "state": INSTALLED,
                "digest": came.get("digest", ""),
                "at": came.get("installed_at", at),
            }
        return Outcome(t.name, "left_alone", f"{t.name}: left alone; {why}.", record)
    if t.manifest is None:
        line = f"{t.name}: not installed; the shipped template does not load: {t.problem}"
        return Outcome(t.name, "not_installed", line)
    if entry is not None and not explicit:
        state = _state(entry)
        if state == OFFERED:
            why = (
                "you had your own routine by this name when it was offered, so it is not "
                f"added by itself; {_add(t.name)}"
            )
        elif state == INSTALLING:
            why = f"an earlier install of it did not finish; {_add(t.name)}"
        else:
            when = (
                (entry.get("at") or entry.get("installed_at")) if isinstance(entry, dict) else None
            )
            when = str(when)[:10] if when else "an earlier date"
            line = (
                f"{t.name}: skipped; it was installed on {when} and you removed it, so it "
                f"stays removed ({_add(t.name)} back)."
            )
            return Outcome(t.name, "skipped", line)
        return Outcome(t.name, "skipped", f"{t.name}: skipped; not installed: {why}.")
    if entry is None and not explicit and _was_removed(t.name):
        # The record is gone from the file and the database, but `mm routine remove`
        # left the folder aside: the user removed it, so it stays removed.
        line = (
            f"{t.name}: skipped; you removed it (it is in {removed_dir()}), so it stays "
            f"removed ({_add(t.name)} back)."
        )
        record = {"state": INSTALLED, "digest": "", "at": at}
        return Outcome(t.name, "skipped", line, record)
    if not explicit and _ran_before(t.name):
        why = (
            f"a routine named {t.name} ran here before and its history is kept, so the "
            f"shipped one is not added by itself; {_add(t.name)}"
        )
        return Outcome(t.name, "skipped", f"{t.name}: skipped; not installed: {why}.")
    line = f"{t.name}: installed ({t.manifest['title']}). " + _schedule_words(
        t.manifest, enable_schedules, now
    )
    return Outcome(t.name, "installed", line)


def plan(
    root: Path | None = None,
    *,
    enable_schedules: bool = False,
    now: datetime | None = None,
    names: list[str] | None = None,
) -> list[tuple[Template, Outcome]]:
    """What :func:`install` would do for each template, without writing anything.

    ``names`` installs only those templates, on purpose: one offered before (removed,
    left out for the user's own routine, or cut short) is installed again if its
    folder is absent. Nothing is ever overwritten.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    templates = shipped(root)
    unknown: set[str] = set()
    if names:
        known = {t.name: t for t in templates}
        unknown = {n for n in names if n not in known}
        templates = [
            known.get(n) or Template(n, Path(n), None, None, "") for n in dict.fromkeys(names)
        ]
    try:
        done = ledger()
    except LedgerUnreadable as exc:
        why = (
            f"{exc}. It records which shipped routines this home has had, so nothing was "
            "installed or changed; repair it, then run `mm routine install`"
        )
        return [
            (t, Outcome(t.name, "blocked", f"{t.name}: not installed; {why}.")) for t in templates
        ]
    out = []
    for t in templates:
        if t.name in unknown:
            line = f"{t.name}: not installed; Middle Manager ships no routine of that name."
            out.append((t, Outcome(t.name, "not_installed", line)))
            continue
        try:
            outcome = _decide(
                t,
                done.get(t.name),
                explicit=bool(names),
                enable_schedules=enable_schedules,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - one template never stops the others
            outcome = Outcome(t.name, "not_installed", f"{t.name}: not installed; {_plain(exc)}")
        out.append((t, outcome))
    return out


# --------------------------------------------------------------------------- installing


def _leftovers() -> list[Path]:
    folder = routines.routines_dir()
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if _STAGING.match(p.name) and p.is_dir())


def install(
    root: Path | None = None,
    *,
    enable_schedules: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    names: list[str] | None = None,
) -> list[Outcome]:
    """Install every shipped template this home lacks and was never offered; one outcome each.

    ``enable_schedules`` is for a new home only: otherwise a scheduled template is
    installed paused. ``dry_run`` returns the same outcomes and writes nothing. A
    leftover from an install that was cut short is removed first, with a line.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if dry_run:
        return [o for _, o in plan(root, enable_schedules=enable_schedules, now=now, names=names)]
    if not names and not shipped(root):
        return []  # nothing ships: the home is not touched
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_locked())
        except OSError as exc:
            why = f"the routines folder cannot be used ({_plain(exc)})"
            targets = names or [t.name for t in shipped(root)]
            return [Outcome(n, "blocked", f"{n}: not installed; {why}.") for n in targets]
        try:
            ledger()
            readable = True
        except LedgerUnreadable:
            readable = False  # plan() says so on every line; nothing may change
        results: list[Outcome] = []
        if readable:
            results += _clean_leftovers()
            kept = _mirror_read()
            if kept and not _ledger_path().exists():
                # The file was deleted; the database still knows what was offered.
                with contextlib.suppress(OSError):
                    _write_ledger(ledger())
        for t, outcome in plan(root, enable_schedules=enable_schedules, now=now, names=names):
            try:
                if outcome.action == "installed":
                    _copy(t, enable_schedules=enable_schedules, now=now)
                elif outcome.record is not None:
                    done = ledger()
                    done[t.name] = outcome.record
                    _write_ledger(done)
            except (OSError, routines.RoutineError) as exc:
                text = str(exc) if isinstance(exc, OSError) else _plain(exc)
                outcome = Outcome(t.name, "not_installed", f"{t.name}: not installed; {text}")
            results.append(outcome)
        return results


def _clean_leftovers() -> list[Outcome]:
    """Remove what an install cut short left beside the routines; one line each."""
    out = []
    for path in _leftovers():
        name = path.name.split(".")[1]
        try:
            shutil.rmtree(path)
            line = f"{name}: removed {path.name}, left by an install that was cut short."
        except OSError as exc:
            line = f"{name}: could not remove {path.name}, left by an install ({_plain(exc)})."
        out.append(Outcome(name, "cleaned", line))
    return out


def _copy(t: Template, *, enable_schedules: bool, now: datetime) -> None:
    """Record the intent, put the folder in place, complete the record.

    A failure at any step takes the folder back out and restores the entry, so no
    routine is live that the ledger does not hold.
    """
    folder = routines.routines_dir() / t.name
    staging = folder.with_name(f".{t.name}.{secrets.token_hex(4)}.installing")
    at = now.isoformat(timespec="seconds")
    done = ledger()
    previous = done.get(t.name)

    def restore() -> None:
        entries = dict(done)
        if previous is None:
            entries.pop(t.name, None)
        else:
            entries[t.name] = previous
        with contextlib.suppress(OSError):
            _write_ledger(entries)

    scheduled = bool(t.manifest and t.manifest.get("schedule"))
    done[t.name] = {"state": INSTALLING, "digest": t.digest, "at": at}
    _write_ledger(done)  # 1. the intent; a failure here leaves nothing on disk
    placed = False
    try:
        for rel, path in _files(t.folder):
            if not is_template_file(rel):
                continue
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        for sub in ("scripts", "state", "runs"):
            (staging / sub).mkdir(parents=True, exist_ok=True)
        _write_json(
            staging / "state" / MARKER,
            {"template": t.name, "digest": t.digest, "installed_at": at},
        )
        if scheduled:
            # A shipped routine runs only on a recorded "on": a new home's install
            # writes it, every other install writes the pause (routines.schedule_state).
            _write_json(
                staging / "state" / routines.SCHEDULE_STATE,
                {"paused": not enable_schedules, "changed_at": at, "changed_by": "install"},
            )
        if folder.exists() or folder.is_symlink():
            raise routines.RoutineError(f"a routine {t.name!r} appeared while installing")
        os.rename(staging, folder)  # 2. the folder
        placed = True
        done[t.name] = {"state": INSTALLED, "digest": t.digest, "at": at}
        _write_ledger(done)  # 3. the record, complete
    except BaseException:
        if placed:
            # Take it back out: a routine the ledger does not hold must not be live.
            aside = folder.with_name(f".{t.name}.{secrets.token_hex(4)}.removing")
            with contextlib.suppress(OSError):
                os.rename(folder, aside)
                shutil.rmtree(aside, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)
        restore()
        raise


# --------------------------------------------------------------------------- removing


def removed_dir() -> Path:
    """Where ``mm routine remove`` moves a routine's folder: beside the routines, in the home."""
    return routines.routines_dir().parent / REMOVED


def _says_shipped(folder: Path) -> bool:
    """Does the copy's own ``routine.json`` say it is a shipped routine (state/ may be gone)?"""
    try:
        spec = json.loads((folder / "routine.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(spec, dict) and spec.get("shipped") is True


def remove(conn: sqlite3.Connection, name: str, *, now: datetime | None = None) -> list[str]:
    """Take a routine out of this home; the lines that say what happened.

    Its folder is moved to :func:`removed_dir` (``<name>-<UTC time>``), so nothing
    is deleted (deleting it is the user's); its run history stays in the database;
    once the folder has moved, a run waiting on the manager is closed as set aside.
    A shipped routine's ledger entry stays, so no install brings it back
    (``mm routine install NAME`` does, on purpose). Everything is checked and done
    under the routines lock: refused while a run of it is running its scripts (a
    run left "running" by a process that went away is closed first).
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if not isinstance(name, str) or not routines.NAME.match(name):
        raise routines.RoutineError(f"no routine {name!r} (see `mm routine list`)")
    folder = routines.routines_dir() / name
    if folder.is_symlink():
        raise routines.RoutineError(
            f"{name} is a link to {os.readlink(folder)}, not a routine folder of this home; "
            "remove the link yourself if you mean to (its target is left alone)"
        )
    if not folder.is_dir():
        raise routines.RoutineError(f"no routine {name!r} (see `mm routine list`)")
    lines: list[str] = []
    with _locked():
        if not folder.is_dir() or folder.is_symlink():
            raise routines.RoutineError(f"no routine {name!r} (see `mm routine list`)")
        with contextlib.suppress(routines.RoutineError):
            routines._abandon_stale(conn, routines.load(name))
        busy = routines.running_run(conn, name)
        if busy is not None:
            raise routines.RoutineBusy(
                f"{name} is running its scripts (run {busy['run_id']}); remove it when that ends"
            )
        came = origin(folder)
        if came is None and _says_shipped(folder) and name in {t.name for t in shipped()}:
            came = {"template": name}
        entries = ledger()
        dest = removed_dir() / f"{name}-{now.strftime('%Y%m%dT%H%M%SZ')}"
        if dest.exists():
            dest = dest.with_name(f"{dest.name}-{secrets.token_hex(2)}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(folder, dest)
        if came and came.get("template") == name:
            entry = entries.get(name)
            if not isinstance(entry, dict) or _state(entry) != INSTALLED:
                entries[name] = {
                    "state": INSTALLED,
                    "digest": came.get("digest", ""),
                    "at": came.get("installed_at", now.isoformat(timespec="seconds")),
                }
                _write_ledger(entries)
            lines.append(
                f"{name} was shipped with Middle Manager; it stays removed through updates "
                f"(`mm routine install {name}` adds it back)"
            )
        waiting = conn.execute(
            "SELECT run_id FROM routine_runs WHERE routine = ? AND status = 'waiting'", (name,)
        ).fetchall()
        for row in waiting:
            routines.set_aside(conn, row["run_id"], "the routine was removed")
            lines.append(f"run {row['run_id']} was waiting on you; it is closed as set aside")
    runs = routines.run_count(conn, name)
    kept = f"; its {runs} run(s) stay in the history" if runs else ""
    return [
        f"{name} removed: its folder was moved to {dest}{kept}. Nothing was deleted; "
        "delete that folder yourself when you no longer want it",
        *lines,
    ]
