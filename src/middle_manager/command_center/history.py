"""History: mm's own record of runs, tasks and decisions, read back for the user.

Read-only. Nothing here comes from a chat transcript: a task's timeline is its
events (dispatch, progress notes, plan and code reviews, the final report,
delivery, the merge) merged in time order with every decision tied to it, and the
decisions view is the ``decisions`` table joined to the deck cards that recorded
them. Worker notes and reports are untrusted and escaped.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from middle_manager import final_report, merge_card
from middle_manager.command_center import wake
from middle_manager.command_center.web import esc, time_tag

#: The only ``worker_*`` events that are about the work. Every other one is the
#: provider's raw stream (tool calls, assistant text, system chatter): most of what is
#: recorded, up to megabytes for one task, and never shown.
WORKER_KINDS = (
    "worker_progress",
    "worker_done",
    "worker_stopped",
    "worker_quiet",
    "worker_reflection",
    "worker_error",
)

#: Plain words for what an event is. A kind not listed is shown by its own name.
LABELS = {
    "dispatched": "Dispatched to a worker",
    "worker_progress": "Progress note",
    "plan_reviewed": "Plan reviewed",
    "plan_review_forced": "Plan review skipped",
    "reviewed": "Code review",
    "review_requested": "Code review: changes requested",
    "final_report": "Final report",
    "delivered": "Delivered",
    "worker_done": "Worker finished",
    "worker_stopped": "Worker stopped before finishing",
    "worker_quiet": "Worker went quiet",
    "worker_reflection": "Worker reflection",
    "worker_error": "Worker error",
    "plan_missing": "No plan posted",
    "question": "Worker is blocked",
    "answer": "Question answered",
    "auto_answered": "Question answered from an earlier decision",
    "blocked": "Blocked",
    "steer": "Steered",
    "steer_applied": "Steer delivered",
    "resumed": "Resumed",
    "error": "Error",
    "warning": "Warning",
    "task_closed": "Closed",
    "status_set": "Status changed by hand",
    "pushed_by_manager": "Branch pushed for the worker",
    "autocommit": "Uncommitted work saved",
    "stack_linked": "Linked into a stack",
    "base_refreshed": "Base refreshed",
    "preflight_refused": "Dispatch refused by preflight",
    "preflight_accepted": "Preflight advisory accepted",
    "environment_assigned": "Environment assigned",
    "worktree_provisioned": "Worktree provisioned",
    "worktree_rebuilt": "Worktree rebuilt",
    "lease_released": "Worktree released",
    "plan_part_started": "Started as part of a plan",
    "app_card_answered": "Answered in the Command Center",
}

#: Which family each kind of entry belongs to, for the color of its label. Each family
#: has one color (``--mm-kind-<family>`` in the app's stylesheet), so a kind looks the
#: same wherever it is listed, and its words still say what it is without the color.
#: The color marks the label only: entries stay in time order. ``decision`` and
#: ``merged`` are the entries the timeline adds beside the events.
FAMILIES = {
    # The worker's own words.
    "worker": ("worker_progress", "worker_reflection", "final_report", "worker_done"),
    # The manager and its reviews: handing work out, reviewing it, answering, steering.
    "manager": (
        "dispatched",
        "plan_reviewed",
        "plan_review_forced",
        "reviewed",
        "review_requested",
        "answer",
        "auto_answered",
        "steer",
        "steer_applied",
        "resumed",
        "status_set",
        "pushed_by_manager",
        "task_closed",
        "app_card_answered",
        "decision",
    ),
    # Bookkeeping mm does on its own.
    "system": (
        "autocommit",
        "stack_linked",
        "base_refreshed",
        "preflight_accepted",
        "environment_assigned",
        "worktree_provisioned",
        "worktree_rebuilt",
        "lease_released",
        "plan_part_started",
    ),
    # The work landed.
    "landed": ("delivered", "merged"),
    # Something waits on a look: a block, a missing plan, a quiet worker, a warning.
    "attention": (
        "question",
        "blocked",
        "plan_missing",
        "worker_quiet",
        "warning",
        "preflight_refused",
    ),
    # Something went wrong.
    "trouble": ("error", "worker_error", "worker_stopped"),
}

_FAMILY_OF = {kind: name for name, kinds in FAMILIES.items() for kind in kinds}


def family(kind: str) -> str:
    """The color family of a kind of entry; a kind not listed is bookkeeping."""
    return _FAMILY_OF.get(kind, "system")


def label_html(text: str, kind_family: str) -> str:
    """An entry's label as a colored tag; its words carry the meaning on their own."""
    return f'<span class="cc-kind cc-kind--{esc(kind_family)}">{esc(text)}</span>'


#: Events folded into a richer entry or not worth a line of their own.
SKIP = ("app_card_answered", "runner_superseded", "compose_down", "compose_project_ignored")

TASK_STATUSES = (
    "requested",
    "in_progress",
    "worker_done",
    "worker_stopped",
    "blocked",
    "needs_recovery",
    "failed",
    "delivered",
    "closed",
)


@dataclass
class Entry:
    at: str
    label: str
    body: str  # HTML, already escaped
    family: str = "system"
    order: int = 0


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _p(text: Any) -> str:
    return f"<p>{esc(str(text))}</p>" if text not in (None, "") else ""


def runs(
    conn: sqlite3.Connection,
    *,
    repo: str | None = None,
    status: str | None = None,
    query: str | None = None,
) -> list:
    """Runs newest first, each with its tasks, filtered by repo, status and title words."""
    repos = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM repos").fetchall()}
    words = (query or "").lower().split()
    out = []
    for run in conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchall():
        tasks = []
        for t in conn.execute(
            "SELECT * FROM tasks WHERE run_id = ? ORDER BY id DESC", (run["id"],)
        ).fetchall():
            name = repos.get(t["repo_id"])
            if repo and name != repo:
                continue
            if status and t["status"] != status:
                continue
            if not all(w in str(t["title"]).lower() for w in words):
                continue
            tasks.append({"row": t, "repo": name})
        if (repo or status or words) and not tasks:
            continue
        out.append({"run": run, "tasks": tasks})
    return out


def _report_entry(conn: sqlite3.Connection, payload: dict[str, Any]) -> str:
    report_id = payload.get("report_id")
    row = (
        conn.execute("SELECT * FROM final_reports WHERE id = ?", (report_id,)).fetchone()
        if report_id is not None
        else None
    )
    if row is None:
        return ""
    sections = final_report.sections(row)
    ratings = final_report.effective_ratings(conn, row)
    parts = [
        '<div class="merge-card"><figure class="merge-radar">',
        merge_card.radar_svg(ratings),
        '<figcaption class="ads-subtlest ads-small">Risk as rated; further out is riskier.'
        "</figcaption></figure>",
        '<div class="merge-story">',
    ]
    for heading in final_report.HEADINGS:
        if heading == "Risk":
            continue
        text = sections.get(heading, "")
        if text:
            parts.append(f'<p class="ads-eyebrow">{esc(heading)}</p>{merge_card.text_html(text)}')
    parts.append("</div></div>")
    return "".join(parts)


def event_body(conn: sqlite3.Connection, kind: str, p: dict[str, Any]) -> str:
    if kind == "worker_progress":
        phase = p.get("phase")
        head = f'<span class="ads-lozenge">{esc(str(phase))}</span>' if phase else ""
        return head + merge_card.text_html(str(p.get("note") or ""))
    if kind == "dispatched":
        bits = [f"Worker: {p.get('provider') or 'unknown'}"]
        if p.get("stacked_on"):
            bits.append(f"stacked on {p['stacked_on']}")
        return _p(", ".join(bits))
    if kind in ("reviewed", "review_requested"):
        verdict = str(p.get("verdict") or "").replace("_", " ")
        sha = str(p.get("head_sha") or "")[:8]
        return _p(f"{verdict.capitalize()} at commit {sha}") + _p(p.get("note"))
    if kind == "plan_reviewed":
        verdict = str(p.get("verdict") or "").replace("_", " ")
        return _p(f"{verdict.capitalize()}; {p.get('checked', 0)} claim(s) checked")
    if kind == "final_report":
        return _report_entry(conn, p)
    if kind == "delivered":
        if p.get("merged_outside_mm"):
            return _p(p.get("note") or "Recorded as merged outside mm")
        url = p.get("pr_url")
        link = (
            f'<p>Pull request: <a href="{esc(str(url))}" rel="noreferrer">{esc(str(url))}</a></p>'
            if isinstance(url, str) and url.startswith(("https://", "http://"))
            else ""
        )
        return link + _p(f"Branch {p.get('branch') or '?'} at {str(p.get('head_sha') or '')[:8]}")
    text = p.get("summary") or p.get("note") or p.get("message") or p.get("reason")
    if kind == "question":
        text = f"Blocked: {p.get('question') or text}"
    if kind in ("answer", "auto_answered"):
        text = p.get("answer") or text
    return _p(text)


def latest_tasks(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """The tasks that changed most recently, newest first."""
    return conn.execute(
        "SELECT id, title, status, updated_at FROM tasks ORDER BY updated_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def pull_request_url(conn: sqlite3.Connection, task_id: int) -> str | None:
    """The task's pull request, when its delivery recorded one at an https address."""
    rows = conn.execute(
        "SELECT * FROM events WHERE task_id = ? AND kind = 'delivered' ORDER BY id DESC",
        (task_id,),
    ).fetchall()
    for row in rows:
        url = str(_payload(row).get("pr_url") or "")
        if url.startswith("https://"):
            return url
    return None


def task_events(conn: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
    """One task's events in order, without the provider's stream or hook bookkeeping.

    The stream is left out in SQL, so its payloads are never read from disk.
    """
    marks = ",".join("?" for _ in WORKER_KINDS)
    return conn.execute(
        "SELECT * FROM events WHERE task_id = ? AND kind NOT GLOB 'hook_*' "
        f"AND (kind NOT GLOB 'worker_*' OR kind IN ({marks})) ORDER BY id",
        (task_id, *WORKER_KINDS),
    ).fetchall()


def timeline(conn: sqlite3.Connection, task_id: int) -> list[Entry]:
    """Everything that happened to one task, oldest first."""
    entries: list[Entry] = []
    for row in task_events(conn, task_id):
        kind = str(row["kind"])
        if kind in SKIP:
            continue
        p = _payload(row)
        entries.append(
            Entry(
                at=row["created_at"],
                label=(
                    "Saving uncommitted work was refused"
                    if kind == "autocommit" and p.get("refused")
                    else LABELS.get(kind, kind.replace("_", " ").capitalize())
                ),
                body=event_body(conn, kind, p),
                family=family(kind),
                order=int(row["id"]),
            )
        )
    for d in decision_rows(conn, task_id=task_id):
        entries.append(
            Entry(
                at=d["created_at"],
                label="Answered card" if d["card_key"] else "Decision",
                body=decision_html(d),
                family=family("decision"),
            )
        )
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is not None and task["merged_at"]:
        entries.append(
            Entry(
                at=task["merged_at"],
                label="Merged",
                body=_p(f"Landed at commit {str(task['merged_sha'] or '')[:8]}"),
                family=family("merged"),
            )
        )
    entries.sort(key=lambda e: (wake.parse_time(e.at) or datetime.min.replace(tzinfo=UTC), e.order))
    return entries


def decision_rows(
    conn: sqlite3.Connection, *, task_id: int | None = None, query: str | None = None
) -> list[dict[str, Any]]:
    """Every decision (newest first) with the card that recorded it, if one did."""
    sql = (
        "SELECT d.*, c.key AS card_key, c.kind AS card_kind, c.note AS card_note, "
        "c.repo AS card_repo FROM decisions d LEFT JOIN cards c ON c.decision_id = d.id"
    )
    args: list[Any] = []
    if task_id is not None:
        sql += " WHERE d.task_id = ? OR c.task_id = ?"
        args += [task_id, task_id]
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY d.id DESC", args).fetchall()]
    if query:
        needle = query.lower()
        rows = [
            r
            for r in rows
            if any(
                needle in str(r.get(k) or "").lower()
                for k in ("question", "answer", "rationale", "card_note", "context", "card_key")
            )
        ]
    return rows


def decision_html(d: dict[str, Any]) -> str:
    note = d.get("rationale") or d.get("card_note")
    parts = [
        f"<p><strong>{esc(str(d['question']))}</strong></p>",
        f"<p>Answer: {esc(str(d['answer']))}</p>",
    ]
    if note:
        parts.append(f'<p class="ads-muted">Note: {esc(str(note))}</p>')
    return "".join(parts)


def scope_text(d: dict[str, Any]) -> str:
    if d.get("scope") == "global":
        return "Standing, everywhere"
    if d.get("scope") == "task" and d.get("task_id"):
        return f"Task {d['task_id']}"
    if d.get("run_id"):
        return f"Run {d['run_id']}"
    return "General"


def decision_row_html(d: dict[str, Any], now: datetime) -> str:
    state = ""
    if d.get("invalidated_at"):
        state = ' <span class="ads-lozenge ads-lozenge--removed">no longer valid</span>'
    elif d.get("superseded_by"):
        state = ' <span class="ads-lozenge ads-lozenge--moved">superseded</span>'
    note = d.get("rationale") or d.get("card_note") or ""
    task_link = (
        f'<a href="/history/task/{int(d["task_id"])}">{esc(scope_text(d))}</a>'
        if d.get("task_id")
        else esc(scope_text(d))
    )
    return (
        "<tr>"
        f"<td>{esc(str(d['question']))}{state}</td>"
        f"<td>{esc(str(d['answer']))}</td>"
        f"<td>{esc(str(note))}</td>"
        f"<td>{time_tag(d['created_at'], now)}</td>"
        f"<td>{task_link}</td>"
        "</tr>"
    )
