"""Notes that retire themselves once they have served their purpose (issue #153).

Everything the manager was told used to land in the same Markdown files and load
into every session for good. Measured on one long-running installation on
2026-12-03: ``handoff.md`` was 262 KB of single-use handoffs, and the open to-do
list held 385 items, most from work that had ended months before. Nothing told a
note for the work under way from a rule, and nothing retired a note once its work
was done.

A **note** serves one piece of work. It carries a retire condition, checked by
:func:`retire_due` on every heartbeat and every supervisor tick:

- ``date:YYYY-MM-DD``: the date has passed;
- ``task:<id>``: the task is over (closed, cancelled, or delivered with its merge
  on record or its pull request seen closed);
- ``run:<id>``: every task in the run is over;
- ``plan:<key>``: the plan was abandoned or superseded, or every part is done;
- ``pr:<url>``: a task delivered that pull request and its merge is on record, or
  the watch last saw it merged or closed (state only, no new forge calls);
- ``once``: it has been loaded into one session (a handoff);
- ``manual``: retired by hand.

Every note also has ``expires_at``, :data:`NOTE_MAX_AGE_DAYS` after it was made
or renewed, so a note whose condition never comes true still leaves. A note that
expires is named once on the watch line, so the manager can renew it on purpose.

Retired items are never deleted. They stop loading and stay searchable with
``mm memory archive``. To-dos linked to a task or run that is over are closed the
same way, with the reason recorded on the to-do.

A **learning** changes how the manager works from now on, and holds until it is
replaced (``--replaces``), retired, or promoted into the runtime itself. It comes
from one of two sources only: an explicit correction from the user (it quotes their
words) or a problem the manager solved or uncovered (it cites the evidence: a task,
pull request, commit or command). Its scope says where it loads: ``installation``
learnings at session start, ``repo:NAME`` learnings in the preamble of every worker
on that repository, and ``workflow:NAME`` learnings only on request (``mm learn list
--scope workflow:NAME``) for now. At each performance review the active learnings are
in the evidence, as candidates to promote into Middle Manager for every installation.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any

from middle_manager.state import store

#: How long a note stays active without being renewed, whatever its condition.
NOTE_MAX_AGE_DAYS = 14
#: The most notes the session-start context lists; the rest are counted.
SESSION_NOTE_LIMIT = 12
#: The most characters of one item the session-start context shows.
ITEM_CHARS = 240
#: The most installation learnings the session-start context lists.
SESSION_LEARNING_LIMIT = 20
#: The most repository learnings a worker's preamble lists.
WORKER_LEARNING_LIMIT = 12
#: The most learnings the performance review's evidence lists.
REVIEW_LEARNING_LIMIT = 20

KINDS = ("note", "learning")
STATUSES = ("active", "retired", "superseded", "promoted")
CONDITIONS = ("date", "task", "run", "plan", "pr", "once", "manual")
#: Where a learning may come from, and nowhere else.
SOURCES = ("correction", "problem")
#: Statuses that mean an item no longer loads; ``mm memory archive`` lists them.
ARCHIVED = ("retired", "superseded", "promoted")

EXPIRED = "expired"
_SCOPE_RE = re.compile(r"^(installation|(repo|workflow):[A-Za-z0-9][A-Za-z0-9._/-]*)$")


class MemoryItemError(Exception):
    """A memory command was refused; nothing changed."""


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _clip(text: str, limit: int = ITEM_CHARS) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


# --------------------------------------------------------------------------- #
# Conditions and scopes
# --------------------------------------------------------------------------- #


def normalize_scope(conn: sqlite3.Connection, scope: str | None) -> str:
    """``installation``, ``repo:<registered name>`` or ``workflow:<name>``."""
    value = (scope or "installation").strip()
    if not _SCOPE_RE.match(value):
        raise MemoryItemError(
            f"scope must be installation, repo:NAME or workflow:NAME, got {scope!r}"
        )
    if value.startswith("repo:") and store.get_repo(conn, value[5:]) is None:
        raise MemoryItemError(f"no registered repository {value[5:]!r} (see `mm repo list`)")
    return value


def _normalize_url(url: str) -> str:
    return url.strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")


def parse_condition(conn: sqlite3.Connection, cond: str, *, today: date | None = None) -> str:
    """Validate a retire condition and return it in its stored form."""
    value = (cond or "").strip()
    head, _, arg = value.partition(":")
    head = head.strip().lower()
    arg = arg.strip()
    if head not in CONDITIONS:
        raise MemoryItemError(
            "--until must be date:YYYY-MM-DD, task:ID, run:ID, plan:KEY, pr:URL, once or "
            f"manual, got {cond!r}"
        )
    if head in ("once", "manual"):
        if arg:
            raise MemoryItemError(f"--until {head} takes nothing after it")
        return head
    if not arg:
        raise MemoryItemError(f"--until {head}: needs a value after the colon")
    if head == "date":
        try:
            when = date.fromisoformat(arg)
        except ValueError as exc:
            raise MemoryItemError(f"--until date: wants YYYY-MM-DD, got {arg!r}") from exc
        if when < (today or _now().date()):
            raise MemoryItemError(f"--until date:{arg} is already in the past")
        return f"date:{when.isoformat()}"
    if head in ("task", "run"):
        try:
            ident = int(arg)
        except ValueError as exc:
            raise MemoryItemError(f"--until {head}: wants a numeric id, got {arg!r}") from exc
        found = store.get_task(conn, ident) if head == "task" else store.get_run(conn, ident)
        if found is None:
            raise MemoryItemError(f"{head} {ident} not found")
        return f"{head}:{ident}"
    if head == "plan":
        if conn.execute("SELECT 1 FROM plans WHERE key = ?", (arg,)).fetchone() is None:
            raise MemoryItemError(f"no plan {arg!r} (see `mm plan list`)")
        return f"plan:{arg}"
    if not re.match(r"^https?://", arg):
        raise MemoryItemError(f"--until pr: wants the pull request's URL, got {arg!r}")
    return f"pr:{_normalize_url(arg)}"


def _expiry(condition: str, start: datetime) -> datetime:
    """``NOTE_MAX_AGE_DAYS`` from ``start``, or sooner when a date condition ends first."""
    latest = start + timedelta(days=NOTE_MAX_AGE_DAYS)
    if condition.startswith("date:"):
        day_after = datetime.combine(
            date.fromisoformat(condition[5:]) + timedelta(days=1), datetime.min.time(), UTC
        )
        return min(latest, day_after)
    return latest


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #


def item_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    try:
        out["evidence"] = json.loads(row["evidence"]) if row["evidence"] else []
    except ValueError:
        out["evidence"] = [row["evidence"]]
    return out


def get(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM memory_items WHERE id = ?", (item_id,)).fetchone()


def _require(conn: sqlite3.Connection, item_id: int, kind: str) -> sqlite3.Row:
    row = get(conn, item_id)
    if row is None or row["kind"] != kind:
        raise MemoryItemError(f"no {kind} #{item_id}")
    return row


def _insert(conn: sqlite3.Connection, **fields: Any) -> int:
    now = _iso(_now())
    fields.setdefault("created_at", now)
    fields.setdefault("updated_at", now)
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    cur = conn.execute(f"INSERT INTO memory_items ({cols}) VALUES ({marks})", list(fields.values()))
    conn.commit()
    return int(cur.lastrowid)


def _close(
    conn: sqlite3.Connection,
    item_id: int,
    *,
    status: str,
    reason: str,
    now: datetime | None = None,
) -> None:
    stamp = _iso(now or _now())
    conn.execute(
        "UPDATE memory_items SET status = ?, retired_reason = ?, retired_at = ?, updated_at = ? "
        "WHERE id = ?",
        (status, reason, stamp, stamp, item_id),
    )
    conn.commit()


def list_items(
    conn: sqlite3.Connection,
    kind: str,
    *,
    include_all: bool = False,
    scope: str | None = None,
) -> list[dict[str, Any]]:
    clauses, params = ["kind = ?"], [kind]
    if not include_all:
        clauses.append("status = 'active'")
    if scope:
        clauses.append("scope = ?")
        params.append(scope)
    rows = conn.execute(
        f"SELECT * FROM memory_items WHERE {' AND '.join(clauses)} "
        "ORDER BY (status = 'active') DESC, created_at DESC, id DESC",
        params,
    ).fetchall()
    return [item_dict(r) for r in rows]


def archive(
    conn: sqlite3.Connection, *, search: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """Retired, superseded and promoted items, newest first. Never loaded anywhere."""
    marks = ",".join("?" for _ in ARCHIVED)
    sql = f"SELECT * FROM memory_items WHERE status IN ({marks})"
    params: list[Any] = list(ARCHIVED)
    if search:
        like = f"%{search}%"
        sql += (
            " AND (text LIKE ? OR body LIKE ? OR why LIKE ? OR quote LIKE ? OR evidence LIKE ? "
            "OR retired_reason LIKE ? OR scope LIKE ?)"
        )
        params += [like] * 7
    sql += " ORDER BY COALESCE(retired_at, updated_at) DESC, id DESC LIMIT ?"
    params.append(int(limit))
    return [item_dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# Notes
# --------------------------------------------------------------------------- #


def add_note(
    conn: sqlite3.Connection,
    text: str,
    *,
    until: str,
    scope: str | None = None,
    source: str = "manager",
    body: str | None = None,
    now: datetime | None = None,
) -> int:
    text = (text or "").strip()
    if not text:
        raise MemoryItemError("a note needs text")
    start = now or _now()
    condition = parse_condition(conn, until, today=start.date())
    return _insert(
        conn,
        kind="note",
        text=text,
        body=body,
        scope=normalize_scope(conn, scope),
        retire_when=condition,
        expires_at=_iso(_expiry(condition, start)),
        source=source,
        created_at=_iso(start),
        updated_at=_iso(start),
    )


def retire_note(conn: sqlite3.Connection, note_id: int, *, reason: str | None = None) -> None:
    row = _require(conn, note_id, "note")
    if row["status"] != "active":
        raise MemoryItemError(f"note #{note_id} is already {row['status']}")
    _close(conn, note_id, status="retired", reason=(reason or "").strip() or "retired by hand")


def renew_note(
    conn: sqlite3.Connection,
    note_id: int,
    *,
    until: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reset a note's expiry (and optionally its condition); a retired note comes back."""
    row = _require(conn, note_id, "note")
    if row["status"] in ("superseded", "promoted"):
        raise MemoryItemError(f"note #{note_id} is {row['status']}; add a new note instead")
    start = now or _now()
    condition = parse_condition(conn, until, today=start.date()) if until else row["retire_when"]
    # A note renewed into a condition that is already met would retire on the next
    # tick, so the renewal would report success and do nothing: refuse it instead.
    probe = {**dict(row), "retire_when": condition, "loaded_count": 0, "expires_at": None}
    already = due_reason(conn, probe, start)
    if already is not None:
        raise MemoryItemError(
            f"note #{note_id} would retire again at once ({already}); renew it with a new --until"
        )
    conn.execute(
        "UPDATE memory_items SET status = 'active', retire_when = ?, expires_at = ?, "
        "retired_at = NULL, retired_reason = NULL, announced_at = NULL, loaded_count = 0, "
        "updated_at = ? WHERE id = ?",
        (condition, _iso(_expiry(condition, start)), _iso(start), note_id),
    )
    conn.commit()
    return item_dict(get(conn, note_id))


# --------------------------------------------------------------------------- #
# Is the work it serves over?
# --------------------------------------------------------------------------- #


def task_over(conn: sqlite3.Connection, task_id: int) -> str | None:
    """Why a task is over, or ``None`` while it still has a future."""
    task = store.get_task(conn, task_id)
    if task is None:
        return f"task {task_id} no longer exists"
    status = task["status"]
    if status in ("closed", "cancelled"):
        return f"task {task_id} was {status}"
    if status == "delivered":
        if task["merged_at"] or task["merged_sha"]:
            return f"task {task_id} merged"
        from middle_manager import merge_card

        if merge_card.closed_unmerged(conn, task_id):
            return f"task {task_id}'s pull request was closed"
    return None


def run_over(conn: sqlite3.Connection, run_id: int) -> str | None:
    run = store.get_run(conn, run_id)
    if run is None:
        return f"run {run_id} no longer exists"
    tasks = store.list_tasks(conn, run_id)
    if not tasks:
        return f"run {run_id} ended" if run["status"] in ("closed", "delivered") else None
    if all(task_over(conn, int(t["id"])) for t in tasks):
        return f"run {run_id} ended"
    return None


def plan_over(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT id, status FROM plans WHERE key = ?", (key,)).fetchone()
    if row is None:
        return f"plan {key} no longer exists"
    if row["status"] in ("abandoned", "superseded"):
        return f"plan {key} was {row['status']}"
    if row["status"] != "approved":
        return None
    states = [
        r["state"]
        for r in conn.execute("SELECT state FROM plan_parts WHERE plan_id = ?", (row["id"],))
    ]
    if states and all(s == "done" for s in states):
        return f"plan {key} finished"
    return None


def pr_over(conn: sqlite3.Connection, url: str) -> str | None:
    """Did a task deliver this pull request, and has it merged or closed since?"""
    from middle_manager import merge_card

    wanted = _normalize_url(url)
    number = merge_card.pr_number(wanted)
    like = f"%{number}%" if number is not None else "%"
    rows = conn.execute(
        "SELECT task_id, payload FROM events WHERE kind = 'delivered' AND task_id IS NOT NULL "
        "AND payload LIKE ? ORDER BY id DESC",
        (like,),
    ).fetchall()
    for row in rows:
        try:
            delivered = _normalize_url(str(json.loads(row["payload"]).get("pr_url") or ""))
        except (TypeError, ValueError):
            continue
        if delivered != wanted:
            continue
        task_id = int(row["task_id"])
        task = store.get_task(conn, task_id)
        if task is not None and (task["merged_at"] or task["merged_sha"]):
            return f"pull request {wanted} merged"
        state = str(merge_card.observed(conn, task_id).get("state") or "").upper()
        if state in ("MERGED", "CLOSED"):
            return f"pull request {wanted} {state.lower()}"
    return None


def due_reason(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> str | None:
    """Why an active note should retire now, or ``None``."""
    condition = str(row["retire_when"] or "manual")
    head, _, arg = condition.partition(":")
    reason: str | None = None
    if head == "date":
        with_date = date.fromisoformat(arg)
        if now.date() > with_date:
            reason = f"its date {arg} passed"
    elif head == "task":
        reason = task_over(conn, int(arg))
    elif head == "run":
        reason = run_over(conn, int(arg))
    elif head == "plan":
        reason = plan_over(conn, arg)
    elif head == "pr":
        reason = pr_over(conn, arg)
    elif head == "once" and int(row["loaded_count"] or 0) >= 1:
        reason = "used once: it was loaded into a session"
    if reason:
        return reason
    expires = _parse(row["expires_at"])
    if expires is not None and now >= expires:
        return EXPIRED
    return None


def _retire_todos(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Close open to-dos whose linked task or run is over, saying why. Never deletes.

    A to-do waiting on someone (``blocked_on``) stays open: it is closed by that answer.
    """
    out: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT * FROM todos WHERE status = 'open' "
        "AND (task_id IS NOT NULL OR run_id IS NOT NULL) ORDER BY id"
    ).fetchall()
    for row in rows:
        if row["blocked_on"]:
            # Waiting on someone (the user, a review, access): that answer closes it, not
            # the merge. Triage exempts the same to-dos, and a user's one stays on the deck.
            continue
        reason = None
        if row["task_id"] is not None:
            reason = task_over(conn, int(row["task_id"]))
        elif row["run_id"] is not None:
            reason = run_over(conn, int(row["run_id"]))
        if reason is None:
            continue
        # Done when the work it served shipped; dropped when that work was abandoned.
        shipped = reason.endswith(" merged") or (
            reason.endswith(" ended") and _run_shipped(conn, row)
        )
        status = "done" if shipped else "dropped"
        store.update_todo(conn, int(row["id"]), status=status, closed_reason=reason)
        out.append(
            {
                "kind": "todo",
                "id": int(row["id"]),
                "text": row["text"],
                "status": status,
                "reason": reason,
            }
        )
    return out


def _run_shipped(conn: sqlite3.Connection, todo: sqlite3.Row) -> bool:
    if todo["run_id"] is None:
        return False
    return any(
        t["merged_at"] or t["merged_sha"] for t in store.list_tasks(conn, int(todo["run_id"]))
    )


def retire_due(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Retire every active note whose condition is met, and every to-do tied to ended work.

    Returns one dict per item closed, notes first: ``{kind, id, text, reason}`` (to-dos
    also carry the ``status`` they were given). Safe to call on every tick: an item is
    closed once, and nothing is ever deleted.
    """
    now = now or _now()
    retired: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT * FROM memory_items WHERE kind = 'note' AND status = 'active' ORDER BY id"
    ).fetchall():
        reason = due_reason(conn, row, now)
        if reason is None:
            continue
        _close(conn, int(row["id"]), status="retired", reason=reason, now=now)
        retired.append(
            {"kind": "note", "id": int(row["id"]), "text": row["text"], "reason": reason}
        )
    todos = _retire_todos(conn)
    if todos:
        from middle_manager import board

        board.write_board(conn)
    _record_retirements(conn, retired + todos)
    return retired + todos


#: The event a retirement leaves, so the heartbeat says it whichever process retired it.
RETIRED_EVENT = "memory_retired"


def _record_retirements(conn: sqlite3.Connection, closed: list[dict[str, Any]]) -> None:
    """Leave one event naming what closed with its work, for the heartbeat to say once.

    The supervisor retires on its own tick, and its return value goes nowhere: the
    line is stored on the event under ``said`` and printed by the watch, the same way
    plan news is. A note that merely expired is left out: the heartbeat names those
    one by one so the manager can renew them (``unannounced_expiries``).
    """
    with_work = [item for item in closed if item.get("reason") != EXPIRED]
    if not with_work:
        return
    notes = sum(1 for item in with_work if item["kind"] == "note")
    todos = sum(1 for item in with_work if item["kind"] == "todo")
    counts = [f"{notes} note(s)" if notes else "", f"{todos} todo(s)" if todos else ""]
    store.append_event(
        conn,
        kind=RETIRED_EVENT,
        payload={
            "said": "retired with their work: " + ", ".join(c for c in counts if c),
            "items": [
                {k: item[k] for k in ("kind", "id", "reason", "status") if k in item}
                for item in with_work
            ],
        },
    )


def retirement_news_since(
    conn: sqlite3.Connection, after_event_id: int, *, upto: int | None = None
) -> list[str]:
    """Every retirement line recorded after ``after_event_id`` (through ``upto``).

    Whichever process retired it. ``upto`` bounds the read to the events the caller
    already counted, so a retirement landing between the two reads is never skipped.
    """
    lines: list[str] = []
    for row in conn.execute(
        "SELECT payload FROM events WHERE id > ? AND id <= ? AND kind = ? ORDER BY id",
        (after_event_id, upto if upto is not None else 2**62, RETIRED_EVENT),
    ).fetchall():
        try:
            said = json.loads(row["payload"]).get("said")
        except (TypeError, ValueError, AttributeError):
            continue
        if said:
            lines.append(str(said))
    return lines


def unannounced_expiries(conn: sqlite3.Connection, *, mark: bool = True) -> list[dict[str, Any]]:
    """Notes retired as expired that the heartbeat has not named yet; marks them named."""
    rows = conn.execute(
        "SELECT * FROM memory_items WHERE kind = 'note' AND status = 'retired' "
        "AND retired_reason = ? AND announced_at IS NULL ORDER BY id",
        (EXPIRED,),
    ).fetchall()
    if rows and mark:
        stamp = _iso(_now())
        conn.executemany(
            "UPDATE memory_items SET announced_at = ? WHERE id = ?",
            [(stamp, r["id"]) for r in rows],
        )
        conn.commit()
    return [{"id": int(r["id"]), "text": r["text"]} for r in rows]


# --------------------------------------------------------------------------- #
# Handoffs: one snapshot, used once
# --------------------------------------------------------------------------- #


def record_handoff(
    conn: sqlite3.Connection,
    snapshot: str,
    *,
    summary: str,
    previous_file: str | None = None,
) -> int:
    """Store a handoff as a ``once`` note and move every earlier one to the archive.

    ``previous_file`` is what ``handoff.md`` held before this handoff replaces it. When
    no stored handoff carries that text (an installation from before handoffs were
    notes, or a hand-edited file), it is archived as a note of its own first, so
    replacing the file never loses a snapshot.
    """
    latest = conn.execute(
        "SELECT * FROM memory_items WHERE kind = 'note' AND source = 'handoff' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if (
        previous_file
        and previous_file.strip()
        and (latest is None or (latest["body"] or "") != previous_file)
    ):
        earlier = _insert(
            conn,
            kind="note",
            text="An earlier handoff snapshot, kept from handoff.md when a newer one replaced it.",
            body=previous_file,
            scope="installation",
            retire_when="once",
            source="handoff",
        )
        _close(conn, earlier, status="superseded", reason="replaced by a newer handoff")
    new_id = add_note(conn, summary, until="once", source="handoff", body=snapshot)
    for row in conn.execute(
        "SELECT id FROM memory_items WHERE kind = 'note' AND source = 'handoff' "
        "AND status = 'active' AND id != ?",
        (new_id,),
    ).fetchall():
        _close(conn, int(row["id"]), status="superseded", reason=f"replaced by handoff #{new_id}")
    previous = conn.execute(
        "SELECT id FROM memory_items WHERE kind = 'note' AND source = 'handoff' AND id < ? "
        "ORDER BY id DESC LIMIT 1",
        (new_id,),
    ).fetchone()
    if previous is not None:
        conn.execute(
            "UPDATE memory_items SET supersedes_id = ? WHERE id = ?", (previous["id"], new_id)
        )
        conn.commit()
    return new_id


# --------------------------------------------------------------------------- #
# Learnings
# --------------------------------------------------------------------------- #


def add_learning(
    conn: sqlite3.Connection,
    text: str,
    *,
    scope: str,
    source: str,
    why: str,
    quote: str | None = None,
    evidence: list[str] | tuple[str, ...] = (),
    replaces: int | None = None,
    created_at: datetime | None = None,
) -> int:
    """Record a learning. A correction quotes the user, or names where it was recorded when
    their words were not kept; a problem cites its evidence.

    ``replaces`` names an active learning this one changes: it is marked superseded
    (it stops loading) and the new one records the link. ``created_at`` dates a
    learning brought over from older memory to when it was first recorded, so the
    sweep's "newer one wins" and the date shown at session start stay true.
    """
    text, why = (text or "").strip(), (why or "").strip()
    quote = (quote or "").strip() or None
    cited = [e.strip() for e in evidence if e and e.strip()]
    if not text:
        raise MemoryItemError("a learning needs text")
    if source not in SOURCES:
        raise MemoryItemError(
            "--source must be correction (the user corrected you) or problem (you solved "
            f"or uncovered one), got {source!r}"
        )
    if not why:
        raise MemoryItemError("a learning needs --why: what happened that it follows from")
    if source == "correction" and not quote and not cited:
        raise MemoryItemError(
            "a correction quotes the user (--quote with their words) or, when their words "
            "were not kept, names where it was recorded (--evidence)"
        )
    if source == "problem" and not cited:
        raise MemoryItemError(
            "a problem cites its evidence: add --evidence with the task, pull request, "
            "commit or command that shows it"
        )
    scope = normalize_scope(conn, scope)
    old = None
    if replaces is not None:
        old = _require(conn, replaces, "learning")
        if old["status"] != "active":
            raise MemoryItemError(f"learning #{replaces} is already {old['status']}")
    new_id = _insert(
        conn,
        kind="learning",
        text=text,
        scope=scope,
        source=source,
        why=why,
        quote=quote,
        evidence=json.dumps(cited) if cited else None,
        supersedes_id=replaces,
        **({"created_at": _iso(created_at)} if created_at is not None else {}),
    )
    if old is not None:
        _close(conn, int(old["id"]), status="superseded", reason=f"replaced by learning #{new_id}")
    return new_id


def retire_learning(conn: sqlite3.Connection, learning_id: int, *, reason: str) -> None:
    row = _require(conn, learning_id, "learning")
    if row["status"] != "active":
        raise MemoryItemError(f"learning #{learning_id} is already {row['status']}")
    if not (reason or "").strip():
        raise MemoryItemError("retiring a learning needs --reason")
    _close(conn, learning_id, status="retired", reason=reason.strip())


def promote_learning(conn: sqlite3.Connection, learning_id: int, *, ref: str) -> None:
    """The runtime now carries this learning for everyone, so it stops loading here."""
    row = _require(conn, learning_id, "learning")
    if row["status"] != "active":
        raise MemoryItemError(f"learning #{learning_id} is already {row['status']}")
    ref = (ref or "").strip()
    if not re.match(r"^https?://", ref):
        raise MemoryItemError("--ref wants the URL of the issue or pull request that carries it")
    _close(conn, learning_id, status="promoted", reason=f"promoted: {ref}")
    conn.execute("UPDATE memory_items SET promoted_ref = ? WHERE id = ?", (ref, learning_id))
    conn.commit()


def _learning_line(item: dict[str, Any]) -> str:
    when = (item["created_at"] or "")[:10]
    if item["source"] == "correction" and item.get("quote"):
        tail = f' (correction {when}: "{item["quote"]}")'
    else:
        tail = f" ({item['source']} {when})"
    return f"- #{item['id']} {_clip(item['text'] + tail)}"


def _bounded(items: list[dict[str, Any]], limit: int, more: str) -> list[str]:
    lines = [_learning_line(item) for item in items[:limit]]
    if len(items) > limit:
        lines.append(f"- and {len(items) - limit} more ({more})")
    return lines


def worker_learnings(conn: sqlite3.Connection, repo: str) -> str:
    """The short "Learnings for this repository" list for a worker's preamble, or ``""``."""
    items = list_items(conn, "learning", scope=f"repo:{repo}")
    if not items:
        return ""
    return "\n".join(
        [
            "Learnings for this repository (your manager learned these the hard way; follow "
            "them unless the brief or the repo's own rules say otherwise):",
            *_bounded(items, WORKER_LEARNING_LIMIT, f"`mm learn list --scope repo:{repo}`"),
        ]
    )


def review_evidence(conn: sqlite3.Connection) -> dict[str, Any]:
    """The active learnings for the performance review, as promotion candidates."""
    items = list_items(conn, "learning")
    return {
        "active": len(items),
        "question": (
            "Which of these learnings would help every installation? Each is a candidate "
            "to file as an issue or pull request on Middle Manager; once one ships, mark it "
            "with `mm learn promote ID --ref URL` so it stops loading here."
        ),
        "items": [
            {
                "id": item["id"],
                "scope": item["scope"],
                "source": item["source"],
                "text": _clip(item["text"]),
            }
            for item in items[:REVIEW_LEARNING_LIMIT]
        ],
    }


# --------------------------------------------------------------------------- #
# Session start
# --------------------------------------------------------------------------- #


def _note_line(item: dict[str, Any]) -> str:
    tags = [f"until {item['retire_when']}"]
    if item["scope"] != "installation":
        tags.insert(0, item["scope"])
    return f"- #{item['id']} {_clip(item['text'])} ({', '.join(tags)})"


def session_parts(conn: sqlite3.Connection) -> list[Any]:
    """The session-start context's memory parts, for ``handoff.fit_to_budget``.

    Installation learnings (at most :data:`SESSION_LEARNING_LIMIT`) and active notes
    (at most :data:`SESSION_NOTE_LIMIT`), each item at most :data:`ITEM_CHARS`
    characters, with a count of the rest. Both are kept after live state and open runs;
    under pressure the learnings are trimmed before the notes, whose work is under way
    now. Each part is already bounded here, so the budget rarely has to cut it.
    """
    from middle_manager import handoff

    parts = []
    learnings = list_items(conn, "learning", scope="installation")
    if learnings:
        lines = [
            "Learnings: how to work for this installation, until replaced (`mm learn list`):",
            *_bounded(learnings, SESSION_LEARNING_LIMIT, "`mm learn list`"),
        ]
        parts.append(
            handoff.ContextPart(
                lines,
                handoff.PRIORITY_WARNINGS,
                "learnings",
                "mm learn list",
                header=1,
                block="memory",
            )
        )
    notes = _notes_lines(conn)
    if notes:
        parts.append(
            handoff.ContextPart(
                notes, handoff.PRIORITY_RUNS, "notes", "mm note list", header=1, block="memory"
            )
        )
    return parts


def session_context(conn: sqlite3.Connection) -> str:
    """The same memory as text: ``""`` when there is nothing to say."""
    return "\n\n".join("\n".join(part.lines) for part in session_parts(conn))


def _notes_lines(conn: sqlite3.Connection) -> list[str]:
    """Active notes, bounded. Marks the ``once`` notes it lists as loaded.

    ``once`` notes come first so a handoff is never the one cut, then the newest.
    """
    rows = conn.execute(
        "SELECT * FROM memory_items WHERE kind = 'note' AND status = 'active' "
        "ORDER BY (retire_when = 'once') DESC, created_at DESC, id DESC"
    ).fetchall()
    if not rows:
        return []
    shown = [item_dict(r) for r in rows[:SESSION_NOTE_LIMIT]]
    lines = [
        "Notes for work under way (each retires itself when its work ends; "
        "`mm note list`, `mm note retire ID`):",
        *(_note_line(item) for item in shown),
    ]
    if len(rows) > len(shown):
        lines.append(f"- and {len(rows) - len(shown)} more (`mm note list`)")
    once = [item["id"] for item in shown if item["retire_when"] == "once"]
    if once:
        conn.executemany(
            "UPDATE memory_items SET loaded_count = loaded_count + 1 WHERE id = ?",
            [(i,) for i in once],
        )
        conn.commit()
    return lines
