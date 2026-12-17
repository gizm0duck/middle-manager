"""Session handoff: a pickup prompt that resumes the manager from durable state.

The manager's working context is the one thing Middle Manager cannot make durable by
itself — compaction, a closed terminal, or a fresh session drop whatever only lived
in the conversation. The rule is simple: **record state first, then hand off.** The
todo ledger (``mm todo``) carries the manager's intent; ``.mm/state.db`` carries the
team's lifecycle; memory carries the learnings. ``mm handoff`` reads all three, checks
on the team (supervisor reachable? every in-flight worker alive and talking?), writes
the resulting **snapshot** — open work, ledger, known risks — to
``.mm/memory/handoff.md`` (a generated projection, like the board), and prints a short
**pickup prompt** the user pastes into the next session. The prompt does not carry the
snapshot; it points at the file, so the thing the user pastes stays a few lines long
no matter how much is in flight. The same collection feeds the SessionStart hook, so a
session that restarts after compaction gets the pickup context injected automatically.

Judgment — what to record before handing off, and how to speak to the user — lives in
the ``handoff`` skill. This module owns only the mechanics and is deliberately
independent of the supervisor daemon: a handoff must work even when nothing else is
running (that is one of the things it warns about).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from middle_manager import board, health, memory, progress
from middle_manager.state import init_db, store

IN_FLIGHT = ("requested", "in_progress")
NEEDS_ME = ("worker_done", "worker_stopped", "blocked", "needs_recovery", "failed")
DONE = ("delivered",)

# What a session start loads. The pickup context rides into every fresh session and
# every compaction, so it stays small: live state first, then a bounded slice of the
# to-do ledger and a count of the rest. On 2026-12-03 one long-running installation
# injected 240 KB, almost all of it 385 open to-dos from work that had ended.

#: The most to-dos blocked on the user that a session start lists.
SESSION_TODOS_ON_USER = 10
#: The most other open to-dos a session start lists, most recently added or updated first.
SESSION_TODOS_RECENT = 15
#: The longest a single to-do, task or run objective is shown at session start.
SESSION_ITEM_CHARS = 240
#: The longest a single warning is shown at session start.
SESSION_WARNING_CHARS = 500
#: The most tasks listed for one open run at session start.
SESSION_RUN_TASKS = 10
#: Assessment evidence longer than this is named by its command, not inlined.
SESSION_EVIDENCE_CHARS = 2_000
#: The whole session-start context (pickup, assessment, Command Center requests)
#: stays at or under this many characters.
SESSION_CONTEXT_BUDGET = 8_000

_STATUS_HINT = {
    "requested": "queued, not started",
    "in_progress": "worker running",
    "worker_done": "finished — review the diff, then deliver",
    "worker_stopped": "turn ended mid-gate — `mm resume` it; the reason is on the task",
    "blocked": "waiting on an answer",
    "needs_recovery": "runner dropped — `mm reconcile`, then `mm resume`",
    "failed": "failed — inspect events; rework or re-dispatch",
    "delivered": "delivered",
}


# --------------------------------------------------------------------------- #
# Collect
# --------------------------------------------------------------------------- #


def _open_questions(conn: sqlite3.Connection, run_id: int) -> dict[int, str]:
    """Latest human-facing question per blocked task in a run."""
    out: dict[int, str] = {}
    for ev in store.actionable_events(conn, run_id):
        if ev["kind"] not in ("question", "blocked") or ev["task_id"] is None:
            continue
        try:
            payload = json.loads(ev["payload"])
        except (TypeError, ValueError):
            payload = {}
        text = payload.get("question") or payload.get("summary")
        if text:
            out[int(ev["task_id"])] = str(text)
    return out


def _latest_review(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()


def _task_entry(
    conn: sqlite3.Connection, row: sqlite3.Row, repos: dict[int, str], questions: dict[int, str]
) -> dict[str, Any]:
    status = row["status"]
    entry: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"],
        "repo": repos.get(row["repo_id"]) if row["repo_id"] is not None else None,
        "provider": row["provider"],
        "status": status,
        "hint": _STATUS_HINT.get(status, status),
    }
    latest = progress.latest(row["id"], conn=conn)
    if latest is not None:
        entry["progress"] = {"phase": latest["phase"], "note": latest["note"], "at": latest["at"]}
    if status == "blocked" and row["id"] in questions:
        entry["question"] = questions[row["id"]]
    if status == "worker_done":
        review = _latest_review(conn, row["id"])
        if review is None:
            entry["review"] = "not reviewed"
        elif review["verdict"] == "approved":
            entry["review"] = f"approved at {review['head_sha'][:8]} — deliver if head unchanged"
        else:
            entry["review"] = f"{review['verdict']} at {review['head_sha'][:8]}"
    return entry


def supervisor_status() -> dict[str, Any]:
    """Is the background supervisor reachable? Quick, and never raises."""
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        resp = client._call({"cmd": "ping"}, timeout=3.0)
    except SupervisorUnavailable:
        return {"reachable": False, "socket": client.socket_path}
    except OSError:
        return {"reachable": False, "socket": client.socket_path, "hung": True}
    return {"reachable": True, "pid": resp.get("pid"), "socket": client.socket_path}


def collect(conn: sqlite3.Connection | None = None, *, recent_runs: int = 10) -> dict[str, Any]:
    """Gather everything a fresh session needs to resume, from durable state only."""
    conn = conn or init_db()
    repos = {r["id"]: r["name"] for r in store.list_repos(conn)}
    rows = conn.execute(
        "SELECT * FROM runs ORDER BY updated_at DESC, id DESC LIMIT ?", (recent_runs,)
    ).fetchall()

    open_runs: list[dict[str, Any]] = []
    for run in rows:
        tasks = store.list_tasks(conn, run["id"])
        questions = _open_questions(conn, run["id"])
        entries = [_task_entry(conn, t, repos, questions) for t in tasks]
        in_flight = [e for e in entries if e["status"] in IN_FLIGHT]
        needs_me = [e for e in entries if e["status"] in NEEDS_ME]
        if not (in_flight or needs_me):
            continue
        open_runs.append(
            {
                "id": run["id"],
                "objective": run["objective"],
                "in_flight": in_flight,
                "needs_me": needs_me,
                "delivered": sum(1 for e in entries if e["status"] in DONE),
                "task_count": len(entries),
            }
        )

    assessment = None
    from middle_manager import assessments

    cycle = assessments.latest_cycle(conn)
    if cycle is not None and cycle["status"] in assessments.OPEN_STATUSES:
        assessment = {"id": cycle["id"], "status": cycle["status"]}

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "open_runs": open_runs,
        "assessment": assessment,
        "merge_authority": _merge_authority(conn),
        "next": board.next_steps(conn),
        "waiting": board.waiting(conn),
        "ended_work_todos": board.ended_work_todo_ids(conn),
        "supervisor": supervisor_status(),
        "health": health.check(conn, quiet_after=health.quiet_threshold()),
    }


# --------------------------------------------------------------------------- #
# Warnings — what could go wrong for the team while the manager is away
# --------------------------------------------------------------------------- #


def warnings_for(data: dict[str, Any]) -> list[str]:
    out: list[str] = []
    in_flight = [e for r in data["open_runs"] for e in r["in_flight"]]
    by_verdict: dict[str, list[dict[str, Any]]] = {"alive": [], "quiet": [], "dead": []}
    for e in data["health"]:
        by_verdict.setdefault(e["verdict"], []).append(e)

    sup = data["supervisor"]
    if in_flight and not sup["reachable"]:
        ids = ", ".join(str(e["id"]) for e in in_flight)
        why = "hung" if sup.get("hung") else "not running"
        out.append(
            f"Supervisor is {why}: task(s) {ids} are NOT making progress and nothing will "
            "pick up their results. On resume, start it detached (`mm supervisor start`), "
            "then `mm reconcile`."
        )
    if by_verdict["dead"]:
        ids = ", ".join(str(e["task_id"]) for e in by_verdict["dead"])
        out.append(
            f"Worker process gone for task(s) {ids} with no result recorded. "
            "On resume: `mm reconcile` (marks needs_recovery), then `mm resume <id>`."
        )
    for e in by_verdict["quiet"]:
        out.append(
            f'Task {e["task_id"]} "{e["title"]}" has been silent for '
            f"{health.humanize(e['silent_seconds'])} — it may be stuck. On resume, check "
            "`mm task <id>` and steer/resume it, or `mm reconcile` if it's wedged."
        )
    if by_verdict["alive"] and sup["reachable"]:
        ids = ", ".join(str(e["task_id"]) for e in by_verdict["alive"])
        out.append(
            f"{len(by_verdict['alive'])} worker(s) still running (task {ids}). They keep "
            "going in the background; finished work and questions queue in state until "
            "you're back — a worker that asks a question will sit idle until it's "
            "answered. If this terminal or the machine goes down, they stop with it: "
            "on resume run `mm reconcile` and `mm health` before trusting any status."
        )
    for e in in_flight:
        if e["status"] == "in_progress" and not e.get("progress"):
            out.append(
                f'Task {e["id"]} "{e["title"]}" has not posted a plan — you have not seen '
                "its approach yet."
            )
    for run in data["open_runs"]:
        for e in run["needs_me"]:
            if e["status"] == "blocked":
                q = f'. Blocked: "{e["question"]}"' if e.get("question") else ""
                out.append(f'Task {e["id"]} "{e["title"]}" is idle waiting on you{q}.')
            elif e["status"] == "worker_done" and e.get("review") == "not reviewed":
                out.append(f'Task {e["id"]} "{e["title"]}" is finished and waiting on review.')
            elif e["status"] in ("needs_recovery", "failed"):
                out.append(f'Task {e["id"]} "{e["title"]}" is {e["status"]} — {e["hint"]}.')
    if data["open_runs"] and not (data["next"] or data["waiting"]):
        out.append(
            'No next step is recorded while runs are open — `mm todo add "..."` what '
            "happens next (and `--blocked-on user|review|task:<id>` for anything waiting), "
            "or it's lost."
        )
    return out


# --------------------------------------------------------------------------- #
# Render
# --------------------------------------------------------------------------- #


def _merge_authority(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Standing merge authority, when it is on: since when and in the user's words."""
    from middle_manager import decisions
    from middle_manager.config import merge_allowed

    if not merge_allowed():
        return None
    row = decisions.merge_authority(conn)
    if row is None or row["answer"] != "yes":
        return {"since": None, "quote": None}
    return {"since": (row["created_at"] or "")[:10] or None, "quote": row["rationale"]}


def merge_authority_line(entry: dict[str, Any]) -> str:
    if entry.get("since") and entry.get("quote"):
        return f'- Merge authority on since {entry["since"]}: "{entry["quote"]}"'
    return "- Merge authority is on, with no recorded grant in the user's words."


def _task_brief(e: dict[str, Any]) -> str:
    where = f" ({e['repo']})" if e.get("repo") else ""
    s = f'task {e["id"]} "{e["title"]}"{where} — {e["status"]}'
    if e.get("progress"):
        s += f" · phase {e['progress']['phase']}"
        if e["progress"].get("note"):
            s += f' ("{e["progress"]["note"]}")'
    if e.get("question"):
        s += f' · Blocked: "{e["question"]}"'
    if e.get("review") and e["review"] != "not reviewed":
        s += f" · review {e['review']}"
    return s


def _todo_brief(t: dict[str, Any]) -> str:
    s = f"#{t['id']} {t['text']}"
    if t.get("blocked_on"):
        s += f" (waiting on {t['blocked_on']})"
    return s


def _snapshot_lines(data: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if data["next"]:
        lines.append("- Next (todo ledger): " + "; ".join(_todo_brief(t) for t in data["next"]))
    if data["waiting"]:
        lines.append(
            "- Waiting (todo ledger): " + "; ".join(_todo_brief(t) for t in data["waiting"])
        )
    for run in data["open_runs"]:
        parts = [_task_brief(e) for e in (*run["needs_me"], *run["in_flight"])]
        lines.append(f'- Run {run["id"]} "{run["objective"]}": ' + "; ".join(parts))
    if not data["open_runs"]:
        lines.append("- Nothing in flight; nothing waiting on me.")
    if data["assessment"]:
        a = data["assessment"]
        lines.append(f"- Assessment cycle {a['id']} is {a['status']} — handle via `mm assessment`.")
    if data.get("merge_authority"):
        lines.append(merge_authority_line(data["merge_authority"]))
    return lines


def render_snapshot(data: dict[str, Any], warnings: list[str]) -> str:
    """The snapshot file (`.mm/memory/handoff.md`): everything the prompt used to carry."""
    lines = [
        "# Handoff snapshot",
        "",
        f"Generated by `mm handoff` at {data['generated_at']} from `.mm/state.db` and the "
        "todo ledger — do not hand-edit; rerun `mm handoff` to refresh. Live state wins: "
        "reconcile with `mm status`, `mm run <id>`, `mm task <id>`, `mm health` before acting.",
        "",
        "## Snapshot",
        *_snapshot_lines(data),
    ]
    if warnings:
        lines += ["", "## Known risks at handoff (verify each on resume)"]
        lines.extend(f"- {w}" for w in warnings)
    return "\n".join(lines) + "\n"


def snapshot_path() -> Path:
    return memory.handoff_path()


def _display_path(path: Path) -> str:
    """Show the snapshot path relative to the working directory when it lives inside it."""
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def _summary(data: dict[str, Any], warnings: list[str]) -> str:
    open_runs = len(data["open_runs"])
    ledger = len(data["next"]) + len(data["waiting"])
    if not (open_runs or ledger or warnings):
        return "nothing in flight; nothing waiting on me"
    return f"{open_runs} open run(s), {ledger} ledger item(s), {len(warnings)} known risk(s)"


def render_pickup_prompt(
    data: dict[str, Any], warnings: list[str], snapshot: Path | None = None
) -> str:
    """The prompt the user pastes to resume. Short; the snapshot lives in the file it names."""
    path = _display_path(snapshot or snapshot_path())
    summary = _summary(data, warnings)
    lines: list[str] = [
        "Pick up where we left off. You're Middle Manager at runtime (follow "
        "docs/manager-runtime.md; run preflight silently). Do all of this BEFORE you say "
        "anything to me:",
        "1. Reconnect to the team: `./bin/mm supervisor status` — if it's down, start it "
        "detached (`./bin/mm supervisor start`; never as a harness background task) — then "
        "`./bin/mm reconcile` and `./bin/mm health` to find dead or stuck workers; start "
        "the heartbeat with `./bin/mm watch --detach` and arm `./bin/mm watch --follow` in "
        "your harness so each tick wakes you (in Claude Code, with the Monitor tool; never a "
        "background Bash command, which reports only when it exits).",
        f"2. Read the handoff snapshot at `{path}` (as of {data['generated_at']}: "
        f"{summary}) — it holds the ledger, every open run and task, and the known risks "
        "at handoff to verify on resume.",
        "3. Load your ledger and memory: `./bin/mm todo list` and `./bin/mm board`; then "
        "`./bin/mm note list`, and for each repo in the snapshot `./bin/mm learn list "
        "--scope repo:<name>` and `repos/<name>/notes.md` (installation learnings already "
        "load at session start).",
        "4. Reconcile the snapshot against live state (`./bin/mm run <id>` per open run, "
        "`./bin/mm task <id>` for each worker's latest progress) — workers keep working "
        "between sessions, so live state wins. Don't re-ask anything already on file.",
    ]
    if data["assessment"]:
        a = data["assessment"]
        lines.append(f"Assessment cycle {a['id']} is {a['status']} — handle via `mm assessment`.")
    lines.append("")
    lines.append(
        "Then greet me with one dry line: where things stand, anything that went wrong "
        "while I was gone, and the single most actionable thing right now."
    )
    return "\n".join(lines)


@dataclass(eq=False)
class ContextPart:
    """A piece of the session-start context that can be trimmed a line at a time.

    ``lines`` starts with ``header`` lines that only introduce the items after them.
    Trimming drops items from the end, and the header goes with the last item. Lower
    ``priority`` numbers are kept longest. ``what`` and ``command`` name the part in
    the line that says what was left out. Parts in the same ``block`` sit together; a
    blank line separates blocks.
    """

    lines: list[str]
    priority: int
    what: str
    command: str
    header: int = 0
    block: str = "pickup"
    dropped: int = 0


# Trim order, last first: recent to-dos, to-dos waiting on the user, the count of the
# rest, warnings, open runs. Live state (a due assessment, what the user asked for in
# the Command Center, the pickup header) is kept longest.
PRIORITY_LIVE = 0
PRIORITY_RUNS = 1
PRIORITY_WARNINGS = 2
PRIORITY_TODO_COUNT = 3
PRIORITY_TODOS_ON_USER = 4
PRIORITY_TODOS_RECENT = 5


def _clip(text: str, limit: int) -> str:
    """Text as one line of at most ``limit`` characters; longer text ends in "..."."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: max(limit - 3, 0)].rstrip() + "..."


def _on_user(t: dict[str, Any]) -> bool:
    blocked = t.get("blocked_on") or ""
    return blocked == "user" or blocked.startswith("user:")


def _todo_item(t: dict[str, Any]) -> str:
    return "  - " + _clip(_todo_brief(t), SESSION_ITEM_CHARS)


def _todo_parts(data: dict[str, Any]) -> list[ContextPart]:
    """The bounded to-do section: waiting on the user, the most recent, a count of the rest."""
    ended = set(data.get("ended_work_todos") or ())
    everything = [*data["next"], *data["waiting"]]
    live = [t for t in everything if t["id"] not in ended]
    live.sort(key=lambda t: (t.get("updated_at") or t.get("created_at") or "", t["id"]))
    live.reverse()
    on_user = [t for t in live if _on_user(t)][:SESSION_TODOS_ON_USER]
    shown = {t["id"] for t in on_user}
    recent = [t for t in live if t["id"] not in shown][:SESSION_TODOS_RECENT]
    more = len(live) - len(on_user) - len(recent)
    ended_count = len(everything) - len(live)

    parts: list[ContextPart] = []
    if on_user:
        parts.append(
            ContextPart(
                ["- Waiting on the user (todo ledger):", *(_todo_item(t) for t in on_user)],
                PRIORITY_TODOS_ON_USER,
                "to-dos waiting on the user",
                "mm todo list",
                header=1,
            )
        )
    if recent:
        parts.append(
            ContextPart(
                ["- Next (todo ledger, most recent first):", *(_todo_item(t) for t in recent)],
                PRIORITY_TODOS_RECENT,
                "recent to-dos",
                "mm todo list",
                header=1,
            )
        )
    counts: list[str] = []
    if more:
        counts.append(f"and {more} more open to-dos (`mm todo list`)")
    if ended_count:
        counts.append(
            f"{ended_count} open to-dos tied to tasks or runs that have ended are not loaded"
            + ("" if more else " (`mm todo list`)")
        )
    if counts:
        parts.append(
            ContextPart(
                ["- " + "; ".join(counts) + "."],
                PRIORITY_TODO_COUNT,
                "to-do count",
                "mm todo list",
            )
        )
    return parts


def _run_line(run: dict[str, Any]) -> str:
    tasks = [*run["needs_me"], *run["in_flight"]]
    briefs = [_clip(_task_brief(e), SESSION_ITEM_CHARS) for e in tasks[:SESSION_RUN_TASKS]]
    hidden = len(tasks) - len(briefs)
    if hidden:
        briefs.append(f"and {hidden} more tasks (`mm run {run['id']}`)")
    objective = _clip(run["objective"], SESSION_ITEM_CHARS)
    return f'- Run {run["id"]} "{objective}": ' + "; ".join(briefs)


def session_parts(data: dict[str, Any]) -> list[ContextPart]:
    """The handoff's share of the session-start context, as trimmable parts.

    Empty when nothing is open: no run needs anything and the ledger is empty.
    """
    if not (data["open_runs"] or data["next"] or data["waiting"]):
        return []
    parts = [
        ContextPart(
            [
                "Middle Manager pickup context (from `mm` durable state; live state wins, so "
                "reconcile with `mm status`, `mm run <id>`, `mm health` before acting):"
            ],
            PRIORITY_LIVE,
            "pickup header",
            "mm handoff",
        )
    ]
    runs = [_run_line(run) for run in data["open_runs"]] or [
        "- Nothing in flight; nothing waiting on me."
    ]
    parts.append(ContextPart(runs, PRIORITY_RUNS, "open runs", "mm status"))
    if data["assessment"]:
        a = data["assessment"]
        parts.append(
            ContextPart(
                [f"- Assessment cycle {a['id']} is {a['status']}; handle it via `mm assessment`."],
                PRIORITY_LIVE,
                "assessment notice",
                "mm assessment status",
            )
        )
    if data.get("merge_authority"):
        parts.append(
            ContextPart(
                [merge_authority_line(data["merge_authority"])],
                PRIORITY_LIVE,
                "merge authority",
                "mm decision list",
            )
        )
    parts.extend(_todo_parts(data))
    warnings = warnings_for(data)
    if warnings:
        parts.append(
            ContextPart(
                ["Attention:", *(f"- {_clip(w, SESSION_WARNING_CHARS)}" for w in warnings)],
                PRIORITY_WARNINGS,
                "warnings",
                "mm handoff",
                header=1,
            )
        )
    return parts


def _render_parts(parts: list[ContextPart], omitted: str | None) -> str:
    blocks: list[list[str]] = []
    last: str | None = None
    for part in parts:
        if not part.lines:
            continue
        if part.block != last:
            blocks.append([])
            last = part.block
        blocks[-1].extend(part.lines)
    if omitted:
        blocks.append([omitted])
    return "\n\n".join("\n".join(b) for b in blocks)


def _omitted_line(parts: list[ContextPart], budget: int) -> str | None:
    gone = [p for p in parts if p.dropped]
    if not gone:
        return None
    named = "; ".join(
        f"{p.dropped} {'line' if p.dropped == 1 else 'lines'} of {p.what} (`{p.command}`)"
        for p in gone
    )
    return f"Left out to stay under the {budget:,}-character session-start budget: {named}."


def fit_to_budget(parts: list[ContextPart], budget: int = SESSION_CONTEXT_BUDGET) -> str | None:
    """Join the parts, dropping whole lines from the lowest-priority parts until it fits.

    A line is never cut in two. When anything is dropped, a last line says what was
    left out and which command shows it.
    """
    parts = [replace(p, lines=list(p.lines), dropped=0) for p in parts if p.lines]
    while True:
        text = _render_parts(parts, _omitted_line(parts, budget))
        if len(text) <= budget:
            return text or None
        trimmable = [p for p in parts if p.lines]
        if not trimmable:
            return _omitted_line(parts, budget)
        part = max(trimmable, key=lambda p: (p.priority, parts.index(p)))
        if len(part.lines) > part.header:
            part.lines.pop()
            part.dropped += 1
        if len(part.lines) <= part.header:
            part.lines = []


def render_session_context(
    data: dict[str, Any], budget: int = SESSION_CONTEXT_BUDGET
) -> str | None:
    """Compact pickup context for the SessionStart hook (fresh session or post-compaction).

    Bounded: see ``session_parts`` for what loads and ``fit_to_budget`` for the cap.
    """
    return fit_to_budget(session_parts(data), budget)


def write_snapshot(
    data: dict[str, Any], warnings: list[str], conn: sqlite3.Connection | None = None
) -> Path:
    """Write the latest snapshot to ``.mm/memory/handoff.md`` and return its path.

    The file holds this snapshot only: it replaces the one before, never appends to
    it (on 2026-12-03 one installation's file had grown to 262 KB of single-use
    handoffs). The snapshot is also stored as a ``once`` note, so the next session
    start loads it one time and then it retires; earlier snapshots, including what
    the file held before, go to the archive (``mm memory archive``).
    """
    from middle_manager import memory_items

    memory.ensure_memory_layout()
    path = snapshot_path()
    text = render_snapshot(data, warnings)
    previous = path.read_text() if path.exists() else None
    memory_items.record_handoff(
        conn or init_db(),
        text,
        summary=(
            f"Handoff written {data['generated_at']} ({_summary(data, warnings)}): read the "
            f"snapshot at {_display_path(path)}, then reconcile it with live state."
        ),
        previous_file=previous,
    )
    path.write_text(text)
    return path


def build_handoff(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Collect, warn, write the snapshot, render the prompt that names it.

    Returns ``{prompt, warnings, snapshot, data}``. The snapshot file is the only thing
    written; the ledger, state, and memory were recorded before this was called.
    """
    conn = conn or init_db()
    data = collect(conn)
    warnings = warnings_for(data)
    path = write_snapshot(data, warnings, conn)
    return {
        "prompt": render_pickup_prompt(data, warnings, path),
        "warnings": warnings,
        "snapshot": str(path),
        "data": data,
    }
