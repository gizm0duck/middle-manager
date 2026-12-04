"""Tasks: the work the manager is tracking now, and each task's conversation with its worker.

Read-only, from mm's own record. A task is *active* until it is over: every status
but ``closed`` and ``cancelled``, except a delivered task whose pull request is no
longer open on record (merged, closed, or never opened), which has nothing left to
track.

A task's conversation is its brief (archived at dispatch under
``<MM_HOME>/briefs/<repo>/task-<id>.md``) followed by its events in order, each
said by someone:

=======  ===================================================================
Speaker  Events
=======  ===================================================================
Manager  the brief, steers, a resume that carries a message (an answer to a
         question, review feedback), plan and code reviews, an answer from an
         earlier decision
Worker   progress notes (the plan note among them), questions, the done
         report, the final report, reflections
System   dispatch, a resume with nothing new to say, a steer reaching the
         worker, delivery, the merge, and the stops, errors and status changes
         that explain a gap
You      a card the user answered for this task (a decision without a card is
         the manager's)
=======  ===================================================================

The provider's raw stream (``worker_assistant``, ``worker_tool_progress``,
``worker_system``, ``worker_user``, ``worker_item.*`` and the like) and hook and
worktree bookkeeping are never shown. Worker text is untrusted and escaped.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from middle_manager import final_report, merge_card, turn_end
from middle_manager.command_center import history, wake
from middle_manager.command_center.web import esc

MANAGER, WORKER, SYSTEM, YOU = "Manager", "Worker", "System", "You"

#: Text longer than this folds behind "Show all", with its first lines in view.
FOLD_CHARS = 600

#: Lifecycle events shown as a line from the system. Anything else is bookkeeping.
_SYSTEM_KINDS = (
    "dispatched",
    "resumed",
    "steer_applied",
    "delivered",
    "worker_stopped",
    "worker_quiet",
    "plan_missing",
    "plan_review_forced",
    "blocked",
    "error",
    "warning",
    "task_closed",
    "status_set",
    "pushed_by_manager",
    "stack_linked",
    "base_refreshed",
    "plan_part_started",
    "continuation_deferred",
)

#: A status in the words a person uses, and the filter it falls under.
STATUS_WORDS = {
    "requested": "waiting for a worker",
    "in_progress": "in flight",
    "worker_done": "waiting on the manager's review",
    "worker_stopped": "stopped, waiting on the manager",
    "blocked": "blocked",
    "needs_recovery": "needs recovery",
    "failed": "failed",
    "delivered": "delivered, pull request open",
}

#: The filters on the Tasks page: (key, label, statuses).
GROUPS = (
    ("moving", "In flight", ("requested", "in_progress")),
    ("manager", "Waiting on the manager", ("worker_done", "worker_stopped")),
    ("stuck", "Blocked or failed", ("blocked", "needs_recovery", "failed")),
    ("delivered", "Pull request open", ("delivered",)),
)

_PHASE_LABELS = {
    "plan": "Plan",
    "implement": "Progress: implementing",
    "test": "Progress: testing",
    "review": "Ready for review",
    "blocked": "Blocked",
    "done": "Done",
}


@dataclass
class ActiveTask:
    id: int
    title: str
    repo: str | None
    status: str
    words: str
    provider: str | None
    model: str | None
    branch: str | None
    pr_url: str | None
    last_activity: str
    note: str
    phase: str | None


@dataclass
class Item:
    """One thing said in a task's conversation."""

    at: str
    speaker: str
    label: str
    body: str  # HTML, already escaped
    #: How much there is to read: past FOLD_CHARS the body folds away.
    size: int = 0
    #: Fold it however short it is (the brief, the final report).
    fold: bool = False
    order: float = 0
    summary: str = field(default="")


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def status_words(status: str) -> str:
    return STATUS_WORDS.get(status, status.replace("_", " "))


def group_of(status: str) -> str | None:
    for key, _label, statuses in GROUPS:
        if status in statuses:
            return key
    return None


def _one_line(text: str, limit: int = 160) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _safe_url(url: str | None) -> str | None:
    return url if isinstance(url, str) and url.startswith(("https://", "http://")) else None


def active(conn: sqlite3.Connection) -> list[ActiveTask]:
    """Every task the manager is still tracking, newest activity first."""
    rows = conn.execute(
        "SELECT t.*, r.name AS repo_name FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id "
        "WHERE t.status NOT IN ('closed', 'cancelled') "
        "AND NOT (t.status = 'delivered' AND COALESCE(t.merged_sha, '') != '')"
    ).fetchall()
    out: list[ActiveTask] = []
    for row in rows:
        pr = turn_end.open_pull_request(conn, row) if row["status"] == "delivered" else None
        if row["status"] == "delivered" and pr is None:
            continue
        latest = conn.execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = 'worker_progress' "
            "ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        progress = _payload(latest) if latest is not None else {}
        event = conn.execute(
            "SELECT created_at FROM events WHERE id = "
            "(SELECT MAX(id) FROM events WHERE task_id = ?)",
            (row["id"],),
        ).fetchone()
        last_event = str(event["created_at"]) if event is not None else ""
        last = max(str(row["updated_at"] or ""), last_event, key=_sort_key)
        out.append(
            ActiveTask(
                id=int(row["id"]),
                title=str(row["title"]),
                repo=row["repo_name"],
                status=str(row["status"]),
                words=status_words(str(row["status"])),
                provider=row["provider"],
                model=row["model"],
                branch=row["branch"],
                pr_url=_safe_url(pr) or _safe_url(history.pull_request_url(conn, int(row["id"]))),
                last_activity=last,
                note=_one_line(progress.get("note") or ""),
                phase=progress.get("phase"),
            )
        )
    out.sort(key=lambda t: (_sort_key(t.last_activity), t.id), reverse=True)
    return out


def _sort_key(value: str | None) -> datetime:
    return wake.parse_time(value) or datetime.min.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- conversation


def _pre(text: str) -> str:
    return f'<pre class="tk-pre">{esc(text)}</pre>'


def _brief_item(conn: sqlite3.Connection, task: sqlite3.Row, at: str, order: float) -> Item | None:
    from middle_manager import pr_body

    text = pr_body.archived_brief(conn, task)
    if not text.strip():
        return None
    return Item(
        at=at,
        speaker=MANAGER,
        label="Brief",
        body=_pre(text),
        size=len(text),
        fold=True,
        order=order,
        summary=_one_line(_first_words(text), 120),
    )


def _first_words(text: str) -> str:
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line
    return ""


def _report_html(conn: sqlite3.Connection, report_id: Any) -> tuple[str, int]:
    row = (
        conn.execute("SELECT * FROM final_reports WHERE id = ?", (report_id,)).fetchone()
        if report_id is not None
        else None
    )
    if row is None:
        return "", 0
    sections = final_report.sections(row)
    parts = []
    for heading in final_report.HEADINGS:
        text = sections.get(heading, "")
        if text:
            parts.append(f'<p class="ads-eyebrow">{esc(heading)}</p>{merge_card.text_html(text)}')
    return "".join(parts) or merge_card.text_html(row["body"]), len(row["body"] or "")


def _review_findings(conn: sqlite3.Connection, task_id: int, head: str) -> str:
    row = conn.execute(
        "SELECT findings FROM reviews WHERE task_id = ? AND head_sha = ? ORDER BY id DESC LIMIT 1",
        (task_id, head),
    ).fetchone()
    return str(row["findings"] or "") if row is not None else ""


def _text(value: Any) -> str:
    return merge_card.text_html(str(value)) if value not in (None, "") else ""


def _event_item(
    conn: sqlite3.Connection, task_id: int, row: sqlite3.Row, steers: list[str], said: list[Item]
) -> Item | None:
    """One event as something said, or None when it is noise or folded into another."""
    kind = str(row["kind"])
    p = _payload(row)
    at, order = str(row["created_at"]), float(row["id"])

    def item(speaker: str, label: str, body: str, size: int = 0, **kw: Any) -> Item:
        return Item(at=at, speaker=speaker, label=label, body=body, size=size, order=order, **kw)

    if kind == "worker_progress":
        phase = str(p.get("phase") or "")
        note = str(p.get("note") or "")
        label = _PHASE_LABELS.get(phase, f"Progress: {phase}" if phase else "Progress")
        return item(WORKER, label, merge_card.text_html(note), len(note))
    if kind == "worker_done":
        text = str(p.get("summary") or "")
        return item(WORKER, "Finished", _text(text) or "<p>Finished its turn.</p>", len(text))
    if kind == "worker_reflection":
        parts, size = [], 0
        for key, heading in (("self", "On its own work"), ("manager", "On the manager")):
            text = str(p.get(key) or "")
            if text:
                parts.append(f'<p class="ads-eyebrow">{heading}</p>{merge_card.text_html(text)}')
                size += len(text)
        return item(WORKER, "Reflection", "".join(parts), size)
    if kind == "question":
        # A blocked note may be a statement as well as a question, so it is shown
        # as "Blocked". A real worker's note is already in the conversation as its
        # `blocked` progress note; the question event repeats it word for word.
        text = str(p.get("question") or "")
        last = next((i for i in reversed(said) if i.speaker == WORKER), None)
        if last is not None and last.label == "Blocked" and last.body == merge_card.text_html(text):
            return None
        return item(WORKER, "Blocked", merge_card.text_html(text), len(text))
    if kind == "final_report":
        body, size = _report_html(conn, p.get("report_id"))
        if not body:
            return None
        return item(WORKER, "Final report", body, size, fold=True)
    if kind == "steer":
        message = str(p.get("message") or "")
        if p.get("after") == "interrupt" and steers and steers[-1] == message:
            return None  # the same steer, queued again once the interrupt landed
        steers.append(message)
        how = "interrupting the worker" if p.get("mode") == "interrupt_resume" else ""
        label = f"Steer, {how}" if how else "Steer"
        return item(MANAGER, label, _text(message), len(message))
    if kind == "resumed":
        message = str(p.get("message") or "")
        if not message.strip() or p.get("steer_events") or (steers and steers[-1] == message):
            return item(SYSTEM, "Resumed", "<p>The worker picked the task up again.</p>")
        asked = next((i for i in reversed(said) if i.speaker != SYSTEM), None)
        label = "Answer" if asked is not None and asked.label == "Blocked" else "Message"
        return item(MANAGER, label, _text(message), len(message))
    if kind == "auto_answered":
        text = str(p.get("answer") or "")
        return item(MANAGER, "Answer, from an earlier decision", _text(text), len(text))
    if kind in ("reviewed", "review_requested"):
        verdict = str(p.get("verdict") or ("changes_requested" if "requested" in kind else ""))
        head = str(p.get("head_sha") or "")
        words = "changes requested" if verdict == "changes_requested" else verdict.replace("_", " ")
        note = str(p.get("note") or "")
        findings = _review_findings(conn, task_id, head) if head else ""
        body = f"<p>{esc(words.capitalize())} at commit {esc(head[:8])}.</p>" + _text(note)
        if findings and findings != note:
            body += _text(findings)
        return item(MANAGER, f"Code review: {words}", body, len(note) + len(findings))
    if kind == "plan_reviewed":
        verdict = str(p.get("verdict") or "").replace("_", " ")
        review = conn.execute(
            "SELECT * FROM plan_reviews WHERE id = ?", (p.get("plan_review_id"),)
        ).fetchone()
        message = str(review["message"] or "") if review is not None else ""
        findings = str(review["findings"] or "") if review is not None else ""
        body = f"<p>{esc(verdict.capitalize())}; {int(p.get('checked') or 0)} claim(s) checked.</p>"
        body += _text(message) + _text(findings)
        return item(MANAGER, f"Plan review: {verdict}", body, len(message) + len(findings))
    if kind == "dispatched":
        task = conn.execute("SELECT provider, model FROM tasks WHERE id = ?", (task_id,)).fetchone()
        who = " ".join(str(v) for v in (p.get("provider"), task["model"] if task else None) if v)
        bits = f"Handed to a worker ({who})" if who else "Handed to a worker"
        if p.get("stacked_on"):
            bits += f", stacked on {p['stacked_on']}"
        return item(SYSTEM, "Dispatched", f"<p>{esc(bits)}.</p>")
    if kind == "steer_applied":
        return item(SYSTEM, "Steer delivered", "<p>The worker received the steer.</p>")
    if kind in _SYSTEM_KINDS:
        label = history.LABELS.get(kind, kind.replace("_", " ").capitalize())
        return item(SYSTEM, label, history.event_body(conn, kind, p))
    return None


def conversation(conn: sqlite3.Connection, task_id: int) -> list[Item]:
    """The brief, then everything said about one task, oldest first."""
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        return []
    said: list[Item] = []
    steers: list[str] = []
    brief_at: tuple[str, float] | None = None
    for row in history.task_events(conn, task_id):
        kind = str(row["kind"])
        if kind == "dispatched" and brief_at is None:
            brief_at = (str(row["created_at"]), float(row["id"]) + 0.5)
        entry = _event_item(conn, task_id, row, steers, said)
        if entry is not None:
            said.append(entry)
    at, order = brief_at or (str(task["created_at"]), -1.0)
    brief = _brief_item(conn, task, at, order)
    if brief is not None:
        said.append(brief)
    for d in history.decision_rows(conn, task_id=task_id):
        said.append(
            Item(
                at=d["created_at"],
                speaker=YOU if d["card_key"] else MANAGER,
                label="Answered a card" if d["card_key"] else "Decision",
                body=history.decision_html(d),
                order=float("inf"),
            )
        )
    if task["merged_at"]:
        said.append(
            Item(
                at=task["merged_at"],
                speaker=SYSTEM,
                label="Merged",
                body=f"<p>Landed at commit {esc(str(task['merged_sha'] or '')[:8])}.</p>",
                order=float("inf"),
            )
        )
    said.sort(key=lambda i: (_sort_key(i.at), i.order))
    return said
