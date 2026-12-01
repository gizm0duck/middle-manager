"""A worker's final report: five sections and a seven-point risk picture.

When a change waits on the user's merge, the user should not have to read a diff
to decide. The worker who made the change knows its story, so it files that story
in a fixed shape, the manager checks it during review, and delivery refuses
without it. The deck's merge card (``merge_card.py``) and the pull request body
(``pr_body.py``) are both drawn from it.

The shape
---------
A Markdown file with exactly five ``##`` headings: Intent, What changed, Verified,
Risk, Not done. The Risk section rates seven axes, one line each::

    - Blast radius: medium — touches the shared search store

Each rating is low, medium or high with a reason of at most 100 characters (the
dash may be an em dash, an en dash, a hyphen or a colon). The seven axes, from low
to high:

- blast radius: narrow, few areas, shared code
- behavior: nothing visible, opt-in, changes a default
- undo: a revert, needs a step, data rewritten or sent outside
- evidence: shown end to end, tests only, not shown
- sensitivity: none, saved data, sign-ins, keys or payments
- novelty: well-trodden, new beside existing, new subsystem
- dependencies: none, updates a package, adds a package

There is deliberately no overall score: seven honest ratings say more than one
number, and a number invites averaging away the one high that matters.

Other lines under Risk (the calls the worker made) are kept as notes. Under
Verified, ``![Before: caption](path)`` and ``![After: caption](path)`` name
before/after pictures; each must be a PNG, JPEG, GIF or WebP inside the task's
worktree, at most 2 MB. They are copied under ``<MM_HOME>/reports/`` when the
report is filed, so the deck can inline them (as data URIs) after the worktree is
gone.

The report is untrusted text: everything rendered from it is escaped.

Binding
-------
``mm report <task> --file <path>`` parses the file, refuses it with every problem
listed when it is malformed, and stores it bound to the worktree's head commit at
that moment, with the change's added and removed line counts. Filing again at a
new head adds a new report; delivery looks only for one bound to the approved
head. ``mm review approve --risk "<axis>=<level>: <why>"`` records the manager's
change to a rating without touching the worker's.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from middle_manager.paths import mm_home
from middle_manager.state import init_db, store

HEADINGS = ("Intent", "What changed", "Verified", "Risk", "Not done")
LEVELS = ("low", "medium", "high")
REASON_CAP = 100
CAPTION_CAP = 120
FIGURE_CAP_BYTES = 2 * 1024 * 1024
MAX_FIGURES = 4
ADJUSTED_BY = "manager"


@dataclass(frozen=True)
class Axis:
    key: str
    label: str
    #: The short label on the radar.
    short: str
    #: What low, medium and high mean on this axis.
    scale: tuple[str, str, str]


AXES = (
    Axis("blast_radius", "Blast radius", "Blast radius", ("narrow", "few areas", "shared code")),
    Axis("behavior", "Behavior", "Behavior", ("nothing visible", "opt-in", "changes a default")),
    Axis("undo", "Undo", "Undo", ("a revert", "needs a step", "data rewritten or sent outside")),
    Axis("evidence", "Evidence", "Evidence", ("shown end to end", "tests only", "not shown")),
    Axis(
        "sensitivity",
        "Sensitivity",
        "Sensitivity",
        ("none", "saved data", "sign-ins, keys, payments"),
    ),
    Axis("novelty", "Novelty", "Novelty", ("well-trodden", "new beside existing", "new subsystem")),
    Axis(
        "dependencies",
        "Dependencies",
        "Deps",
        ("none", "updates a package", "adds a package"),
    ),
)
AXIS_BY_KEY = {a.key: a for a in AXES}
_ALIASES = {"behaviour": "behavior", "deps": "dependencies", "dependency": "dependencies"}

_IMAGE_TYPES = {
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    ".webp": ("image/webp", (b"RIFF",)),
}

_HEADING = re.compile(r"^##(?!#)\s*(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_RATING = re.compile(
    r"^\s*[-*+]\s+\**(?P<axis>[A-Za-z][A-Za-z _-]{0,40}?)\**\s*:\s*\**(?P<level>[A-Za-z]+)\**"
    r"(?P<rest>.*)$"
)
_SEPARATOR = re.compile(r"^\s*(?:—|–|-{1,2}|:)\s*")
_FIGURE = re.compile(
    r"!\[\s*(?P<kind>before|after)\s*(?::\s*(?P<caption>[^\]]*))?\]\((?P<path>[^)\s]+)\)", re.I
)


class ReportError(Exception):
    """A report that cannot be filed or used; ``problems`` lists every fix needed."""

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or []


@dataclass
class Rating:
    axis: str
    level: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "reason": self.reason}


@dataclass
class Figure:
    kind: str
    caption: str
    path: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "caption": self.caption, "path": self.path}


@dataclass
class Report:
    sections: dict[str, str]
    ratings: dict[str, Rating]
    figures: list[Figure] = field(default_factory=list)
    #: Lines under Risk that are not ratings: the worker's calls and caveats.
    risk_notes: str = ""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[_\-*]", " ", text).lower().split())


def axis_key(name: str) -> str | None:
    """The axis a written name means (``"Blast radius"``, ``blast_radius``), or None."""
    want = _norm(name)
    want = _ALIASES.get(want, want)
    for axis in AXES:
        if want in (_norm(axis.label), _norm(axis.key)):
            return axis.key
    return None


TEMPLATE = "\n".join(
    [
        "## Intent",
        "Why this change exists, in a sentence or two.",
        "## What changed",
        "What a user or a maintainer will notice.",
        "## Verified",
        "The commands you ran and what they showed.",
        "![Before: the old screen](.mm-evidence/before.png)  (optional)",
        "![After: the new screen](.mm-evidence/after.png)  (optional)",
        "## Risk",
        *(
            f"- {a.label}: low|medium|high — {a.scale[0]} / {a.scale[1]} / {a.scale[2]}"
            for a in AXES
        ),
        "## Not done",
        "What is left, or 'Nothing.'",
    ]
)


def _split(text: str) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """(problems, body lines per heading as written, headings in order)."""
    problems: list[str] = []
    sections: dict[str, list[str]] = {}
    order: list[str] = []
    current: str | None = None
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if _FENCE.match(line):
            fenced = not fenced
        match = None if fenced else _HEADING.match(line)
        if match is not None:
            written = match.group(1)
            name = next((h for h in HEADINGS if _norm(h) == _norm(written)), None)
            if name is None:
                problems.append(
                    f"line {number}: '## {written}' is not one of the five headings "
                    f"({', '.join(HEADINGS)}); make it a '###' sub-heading or move its text "
                    "under one of them"
                )
                current = None
                continue
            if name in sections:
                problems.append(f"line {number}: '## {name}' appears twice; merge the two")
                current = None
                continue
            sections[name] = []
            order.append(name)
            current = name
            continue
        if current is None:
            if line.strip() and not line.lstrip().startswith("# ") and not order:
                problems.append(
                    f"line {number}: text before the first heading; put it under '## Intent'"
                )
            continue
        sections[current].append(line)
    return problems, sections, order


def parse(text: str) -> Report:
    """Parse a final report, or raise :class:`ReportError` listing every problem."""
    problems, raw, _order = _split(text)
    for heading in HEADINGS:
        if heading not in raw:
            problems.append(f"missing the '## {heading}' heading")
        elif not "\n".join(raw[heading]).strip():
            hint = " (write 'Nothing.' if nothing is left)" if heading == "Not done" else ""
            problems.append(f"'## {heading}' is empty{hint}")

    ratings: dict[str, Rating] = {}
    notes: list[str] = []
    for line in raw.get("Risk", []):
        match = _RATING.match(line)
        if match is None:
            notes.append(line)
            continue
        axis_written, level_written = match.group("axis").strip(), match.group("level")
        key = axis_key(axis_written)
        level = level_written.lower()
        if key is None:
            if level in LEVELS:
                problems.append(
                    f"Risk: '{axis_written}' is not an axis; the seven are "
                    + ", ".join(a.label for a in AXES)
                )
            else:
                notes.append(line)
            continue
        label = AXIS_BY_KEY[key].label
        if level not in LEVELS:
            problems.append(f"Risk: {label} is rated '{level_written}'; use low, medium or high")
            continue
        rest = match.group("rest")
        sep = _SEPARATOR.match(rest)
        reason = rest[sep.end() :].strip() if sep else rest.strip()
        if not reason:
            problems.append(
                f"Risk: {label} has no reason; write '- {label}: {level} — <why, at most "
                f"{REASON_CAP} characters>'"
            )
            continue
        if len(reason) > REASON_CAP:
            problems.append(
                f"Risk: {label}'s reason is {len(reason)} characters; shorten it to "
                f"{REASON_CAP} or fewer"
            )
            continue
        if key in ratings:
            problems.append(f"Risk: {label} is rated twice; keep one")
            continue
        ratings[key] = Rating(key, level, reason)
    if "Risk" in raw:
        for axis in AXES:
            if axis.key not in ratings and not any(
                axis.label in p and p.startswith("Risk:") for p in problems
            ):
                problems.append(
                    f"Risk: no rating for {axis.label}; add '- {axis.label}: low|medium|high — "
                    f"<why>' ({' / '.join(axis.scale)})"
                )

    figures: list[Figure] = []
    for match in _FIGURE.finditer("\n".join(raw.get("Verified", []))):
        caption = (match.group("caption") or "").strip()
        if len(caption) > CAPTION_CAP:
            problems.append(
                f"Verified: the caption of {match.group('path')} is {len(caption)} characters; "
                f"shorten it to {CAPTION_CAP}"
            )
        figures.append(Figure(match.group("kind").lower(), caption, match.group("path")))
    if len(figures) > MAX_FIGURES:
        problems.append(f"Verified: {len(figures)} pictures; keep at most {MAX_FIGURES}")

    if problems:
        raise ReportError(
            "the final report needs fixing:\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\n\nThe shape it must have:\n"
            + TEMPLATE,
            problems,
        )
    sections = {h: "\n".join(raw[h]).strip() for h in HEADINGS}
    return Report(sections, ratings, figures, "\n".join(notes).strip())


# --------------------------------------------------------------------------- #
# Filing
# --------------------------------------------------------------------------- #


def _git(worktree: str, *args: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", worktree, *args], capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _numstat(worktree: str, base: str | None, head: str) -> tuple[int | None, int | None]:
    if not base:
        return None, None
    out = _git(worktree, "diff", "--numstat", f"{base}..{head}")
    if out is None:
        return None, None
    added = removed = 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            removed += int(parts[1])
    return added, removed


def _copy_figures(figures: list[Figure], worktree: Path, task_id: int, head: str) -> list[dict]:
    """Check each picture and copy it under MM_HOME; raise listing every bad one."""
    problems: list[str] = []
    checked: list[tuple[Figure, Path, str]] = []
    root = worktree.resolve()
    for fig in figures:
        source = Path(fig.path)
        source = (source if source.is_absolute() else root / source).resolve()
        if not source.is_relative_to(root):
            problems.append(
                f"Verified: {fig.path} is outside the task's worktree; save pictures in the "
                "worktree's evidence directory"
            )
            continue
        kind = _IMAGE_TYPES.get(source.suffix.lower())
        if kind is None:
            problems.append(f"Verified: {fig.path} is not a PNG, JPEG, GIF or WebP picture")
            continue
        if not source.is_file():
            problems.append(f"Verified: {fig.path} does not exist")
            continue
        if source.stat().st_size > FIGURE_CAP_BYTES:
            problems.append(f"Verified: {fig.path} is over 2 MB; resize or crop it")
            continue
        with source.open("rb") as fh:
            head_bytes = fh.read(16)
        if not any(head_bytes.startswith(magic) for magic in kind[1]):
            problems.append(f"Verified: {fig.path} is not really a {source.suffix} picture")
            continue
        checked.append((fig, source, kind[0]))
    if problems:
        raise ReportError(
            "the final report's pictures need fixing:\n" + "\n".join(f"- {p}" for p in problems),
            problems,
        )
    stored = []
    target_dir = mm_home() / "reports" / f"task-{task_id}"
    for n, (fig, source, mime) in enumerate(checked, 1):
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{head[:12]}-{n}{source.suffix.lower()}"
        shutil.copyfile(source, target)
        stored.append(
            {
                "kind": fig.kind,
                "caption": fig.caption,
                "file": str(target.relative_to(mm_home())),
                "mime": mime,
            }
        )
    return stored


def file_report(task_id: int, text: str, *, conn: sqlite3.Connection | None = None) -> dict:
    """Parse ``text`` and store it bound to the task worktree's current head."""
    report = parse(text)
    conn = conn or init_db()
    task = store.get_task(conn, task_id)
    if task is None:
        raise ReportError(f"task {task_id} not found")
    worktree = task["worktree_path"]
    if not worktree or not Path(worktree).is_dir():
        raise ReportError(f"task {task_id} has no worktree to bind the report to")
    head = _git(worktree, "rev-parse", "HEAD")
    if not head:
        raise ReportError(f"cannot read the head commit of task {task_id}'s worktree")
    figures = _copy_figures(report.figures, Path(worktree), task_id, head)
    added, removed = _numstat(worktree, task["base_sha"], head)
    sections = dict(report.sections)
    if report.risk_notes:
        sections["Risk notes"] = report.risk_notes
    cur = conn.execute(
        "INSERT INTO final_reports (task_id, head_sha, body, sections, ratings, figures, "
        "added, removed, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id,
            head,
            text,
            json.dumps(sections),
            json.dumps({k: r.to_dict() for k, r in report.ratings.items()}),
            json.dumps(figures),
            added,
            removed,
            _now(),
        ),
    )
    conn.commit()
    report_id = int(cur.lastrowid)
    store.append_event(
        conn,
        kind="final_report",
        payload={
            "task_id": task_id,
            "report_id": report_id,
            "head_sha": head,
            "ratings": {k: r.level for k, r in report.ratings.items()},
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    return {"report_id": report_id, "head_sha": head, "figures": len(figures)}


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


def latest(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM final_reports WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()


def for_head(conn: sqlite3.Connection, task_id: int, head: str) -> sqlite3.Row | None:
    """The newest report bound to exactly ``head``, or None."""
    if not head:
        return None
    return conn.execute(
        "SELECT * FROM final_reports WHERE task_id = ? AND head_sha = ? ORDER BY id DESC LIMIT 1",
        (task_id, head),
    ).fetchone()


def sections(row: sqlite3.Row) -> dict[str, str]:
    return json.loads(row["sections"] or "{}")


def figures(row: sqlite3.Row) -> list[dict[str, Any]]:
    return json.loads(row["figures"] or "[]")


def effective_ratings(conn: sqlite3.Connection, row: sqlite3.Row) -> list[dict[str, Any]]:
    """The seven ratings in axis order, with the manager's latest adjustment applied."""
    worker = json.loads(row["ratings"] or "{}")
    adjusted: dict[str, sqlite3.Row] = {}
    for adj in conn.execute(
        "SELECT * FROM risk_adjustments WHERE report_id = ? ORDER BY id", (row["id"],)
    ).fetchall():
        adjusted[adj["axis"]] = adj
    out = []
    for axis in AXES:
        mine = worker.get(axis.key) or {"level": "", "reason": ""}
        entry = {
            "axis": axis.key,
            "label": axis.label,
            "short": axis.short,
            "level": mine["level"],
            "reason": mine["reason"],
            "adjusted": False,
            "worker_level": mine["level"],
            "worker_reason": mine["reason"],
        }
        adj = adjusted.get(axis.key)
        if adj is not None:
            entry.update(
                level=adj["level"],
                reason=adj["reason"],
                adjusted=True,
                adjusted_by=adj["adjusted_by"],
            )
        out.append(entry)
    return out


# --------------------------------------------------------------------------- #
# The manager's adjustments
# --------------------------------------------------------------------------- #


def parse_override(spec: str) -> tuple[str, str, str]:
    """``"<axis>=<level>: <why>"`` as (axis key, level, why)."""
    axis_part, eq, rest = spec.partition("=")
    level_part, colon, why = rest.partition(":")
    key = axis_key(axis_part.strip()) if eq else None
    level = level_part.strip().lower()
    why = why.strip()
    if key is None or not colon or level not in LEVELS or not why:
        axes = ", ".join(a.key for a in AXES)
        raise ReportError(
            f"--risk wants '<axis>=<low|medium|high>: <why>' with an axis from {axes}; got {spec!r}"
        )
    if len(why) > REASON_CAP:
        raise ReportError(
            f"--risk {key}: the reason is {len(why)} characters; shorten it to {REASON_CAP}"
        )
    return key, level, why


def require_report_at(conn: sqlite3.Connection, task_id: int, head: str) -> sqlite3.Row:
    """The report bound to ``head``, or a refusal naming the command that files one."""
    row = for_head(conn, task_id, head)
    if row is not None:
        return row
    newest = latest(conn, task_id)
    command = f"`mm report {task_id} --file <markdown>`"
    if newest is None:
        reason = f"task {task_id} has no final report"
    else:
        reason = (
            f"task {task_id}'s final report is bound to {newest['head_sha'][:8]}, not to {head[:8]}"
        )
    raise ReportError(
        f"{reason}; file one at this commit with {command} (headings: {', '.join(HEADINGS)}; "
        "seven risk ratings under Risk)"
    )


def record_overrides(
    conn: sqlite3.Connection,
    task_id: int,
    head: str,
    specs: list[str],
    *,
    review_id: int | None,
) -> list[dict[str, str]]:
    """Record the manager's changes to the ratings of the report bound to ``head``."""
    parsed = [parse_override(s) for s in specs]
    row = require_report_at(conn, task_id, head)
    worker = json.loads(row["ratings"] or "{}")
    now = _now()
    out = []
    for key, level, why in parsed:
        was = (worker.get(key) or {}).get("level", "")
        conn.execute(
            "INSERT INTO risk_adjustments (task_id, report_id, review_id, axis, worker_level, "
            "level, reason, adjusted_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, row["id"], review_id, key, was, level, why, ADJUSTED_BY, now),
        )
        out.append({"axis": key, "from": was, "to": level, "reason": why})
    conn.commit()
    return out


def require_for_delivery(task_id: int, head: str) -> None:
    """Refuse delivery unless a final report is bound to the approved head."""
    require_report_at(init_db(), task_id, head)


def show_block(conn: sqlite3.Connection, task_id: int, head: str) -> str:
    """The ratings as plain lines for ``mm review show`` / ``mm report``."""
    row = for_head(conn, task_id, head)
    if row is None:
        newest = latest(conn, task_id)
        where = f" (the newest is bound to {newest['head_sha'][:8]})" if newest else ""
        return (
            f"final report: none bound to {head[:8]}{where}; delivery will refuse until "
            f"`mm report {task_id} --file <markdown>` is filed at this head"
        )
    lines = [f"final report #{row['id']} at {row['head_sha'][:8]}, risk as rated:"]
    for r in effective_ratings(conn, row):
        tail = (
            f" (adjusted by the {r['adjusted_by']}; worker said {r['worker_level']})"
            if r["adjusted"]
            else ""
        )
        lines.append(f"  {r['label']}: {r['level']} — {r['reason']}{tail}")
    return "\n".join(lines)


__all__ = [
    "AXES",
    "HEADINGS",
    "LEVELS",
    "ReportError",
    "file_report",
    "for_head",
    "parse",
    "record_overrides",
    "require_for_delivery",
]
