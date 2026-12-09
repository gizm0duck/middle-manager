"""What the browser asked the manager for, and when the manager last checked in.

Every action the user takes in the Command Center (answering a card, commenting
on a proposal or a map, running a routine, asking for a reply draft, sending a
reply, sending the manager a message) is recorded twice: as a row in
``app_requests``, which stays open until the manager handles it, and as an event of
the same kind, which is what wakes the manager. The event reaches it the way every
other event does: ``mm wait`` returns on it (it is in
``store.ACTIONABLE_KINDS``), ``mm watch`` counts it in its next line, the session
start hook lists what is still open, and the Stop hook hands the turn back once
while something the manager has not seen yet is waiting.

Each request carries the exact ``mm`` command that handles it. Most are handled
by the command that finishes the work (``mm inbox draft``, ``mm inbox sent``,
``mm doc resolve``, ``mm map resolve``, ``mm routine continue`` or ``finish``); a
card answer is handled with ``mm app ack ID --note`` once its next step is done; the
note (what the manager did) shows beside the answer in the Answered view. A message
(``app_message``) is handled with ``mm app reply ID --text``: the reply is kept as the
request's note and shows under the message in its thread.

"Manager last checked in" is the last time any manager-side command ran (see
``CHECKIN_COMMANDS``). The app shows it so a stopped session never looks like an
empty list.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from middle_manager.state import store

CARD_ANSWERED = "app_card_answered"
DOC_COMMENT = "app_doc_comment"
MAP_COMMENT = "app_map_comment"
ROUTINE_RUN = "app_routine_run"
DRAFT_REQUESTED = "inbox_draft_requested"
SEND_REQUESTED = "inbox_send_requested"
APP_MESSAGE = "app_message"
#: Every event kind the browser raises; each is actionable for ``mm wait``.
KINDS = (
    CARD_ANSWERED,
    DOC_COMMENT,
    MAP_COMMENT,
    ROUTINE_RUN,
    DRAFT_REQUESTED,
    SEND_REQUESTED,
    APP_MESSAGE,
)

#: Kinds that close when the manager replies (``mm doc resolve``, ``mm map resolve``,
#: ``mm app reply``). ``mm app ack`` refuses them: an ack would leave the comment or
#: the message "Waiting on the manager".
CLOSED_BY_REPLY = (DOC_COMMENT, MAP_COMMENT, APP_MESSAGE)

#: What the manager does about each kind, in the words ``mm app pending`` prints.
REACTIONS = {
    CARD_ANSWERED: "the user answered a card in the browser: do its next step, then ack it",
    DOC_COMMENT: "the user commented on a proposal or a document: read it, act, and reply "
    "with doc resolve",
    MAP_COMMENT: "the user commented on a piece of a map: read it, act, reply with map resolve",
    ROUTINE_RUN: "a routine run (from the app, the schedule or the command line) waits at its "
    "judgment step: do it, then routine continue or finish (`mm app ack` instead drops the run)",
    DRAFT_REQUESTED: "the user wants a reply drafted: write it and hand it back with inbox draft",
    SEND_REQUESTED: "the user approved a reply: send exactly this text, then confirm it is sent",
    APP_MESSAGE: "the user sent you a message from the Command Center: read it, act on it, "
    "and answer with app reply (the user reads your reply under their message)",
}

#: Top-level ``mm`` commands that only the manager session runs; each one counts
#: as the manager checking in. ``app`` counts only for ``mm app pending`` and ``mm app reply``.
CHECKIN_COMMANDS = (
    "status",
    "wait",
    "run",
    "watch",
    "inbox",
    "deck",
    "card",
    "doc",
    "map",
    "routine",
    "workstream",
)

MANAGER_SEEN = "manager_seen_at"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- meta


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    conn.execute(
        "INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, now_iso()),
    )
    conn.commit()


def touch_manager(conn: sqlite3.Connection | None = None) -> None:
    """Record that the manager session just ran a manager-side command."""
    from middle_manager.state import init_db

    conn = conn or init_db()
    set_meta(conn, MANAGER_SEEN, now_iso())


def is_checkin(argv: list[str]) -> bool:
    """Does this ``mm`` command line count as the manager checking in?"""
    if not argv:
        return False
    if argv[0] == "app":
        return len(argv) > 1 and argv[1] in ("pending", "reply")
    if argv[:2] == ["routine", "install"] and "--dry-run" in argv:
        return False  # a dry run writes nothing, not even the check-in
    if argv[:2] == ["routine", "install"] and "--update" in argv:
        return False  # ./bin/install runs it, not the manager
    return argv[0] in CHECKIN_COMMANDS


# --------------------------------------------------------------------------- freshness


@dataclass(frozen=True)
class Freshness:
    """How recently something checked in, judged against its expected interval."""

    at: datetime | None
    stale: bool
    ago: str

    @property
    def never(self) -> bool:
        return self.at is None


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        hours = seconds // 3600
        return f"{hours} h ago"
    days = seconds // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def freshness(
    value: str | None, interval_minutes: int, *, now: datetime | None = None
) -> Freshness:
    """Stale once two expected checks have been missed."""
    now = now or datetime.now(UTC)
    at = parse_time(value)
    if at is None:
        return Freshness(at=None, stale=True, ago="never")
    elapsed = (now - at).total_seconds()
    return Freshness(at=at, stale=elapsed > 2 * interval_minutes * 60, ago=ago(elapsed))


def manager_freshness(
    conn: sqlite3.Connection, interval_minutes: int, *, now: datetime | None = None
) -> Freshness:
    return freshness(get_meta(conn, MANAGER_SEEN), interval_minutes, now=now)


# --------------------------------------------------------------------------- requests


def raise_request(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subject: str,
    summary: str,
    ack: str,
    payload: dict[str, Any] | None = None,
    run_id: int | None = None,
    task_id: int | None = None,
    subject_has_id: bool = False,
) -> int:
    """Record what the browser asked for and raise the event that wakes the manager.

    ``{id}`` in ``ack`` becomes the request's id. So does ``{id}`` in ``subject``
    when ``subject_has_id`` is set; other subjects are stored as given.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown request kind {kind!r}")
    payload = dict(payload or {})
    created = now_iso()
    cur = conn.execute(
        "INSERT INTO app_requests (kind, subject, summary, ack, payload, run_id, task_id, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, subject, summary, ack, json.dumps(payload), run_id, task_id, created),
    )
    request_id = int(cur.lastrowid)
    if subject_has_id:
        subject = subject.replace("{id}", str(request_id))
    event_id = store.append_event(
        conn,
        kind=kind,
        payload={
            "request_id": request_id,
            "subject": subject,
            "summary": summary,
            "ack": ack.replace("{id}", str(request_id)),
            "source": "command_center",
            **payload,
        },
        run_id=run_id,
        task_id=task_id,
    )
    conn.execute(
        "UPDATE app_requests SET event_id = ?, subject = ?, ack = ? WHERE id = ?",
        (event_id, subject, ack.replace("{id}", str(request_id)), request_id),
    )
    conn.commit()
    return request_id


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM app_requests WHERE handled_at IS NULL ORDER BY id").fetchall()
    )


def unseen(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return [r for r in pending(conn) if r["seen_at"] is None]


def mark_seen(conn: sqlite3.Connection, ids: list[int]) -> None:
    if not ids:
        return
    marks = ",".join("?" for _ in ids)
    conn.execute(
        f"UPDATE app_requests SET seen_at = ? WHERE seen_at IS NULL AND id IN ({marks})",
        (now_iso(), *ids),
    )
    conn.commit()


def handle(conn: sqlite3.Connection, request_id: int, note: str | None = None) -> sqlite3.Row:
    """Mark one request handled, keeping ``note`` (what the manager did) for the user to read.

    Refuses an unknown or already-handled one. A request handled is also seen.
    """
    row = conn.execute("SELECT * FROM app_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        raise LookupError(f"no browser request {request_id} (see `mm app pending`)")
    if row["handled_at"] is not None:
        raise LookupError(f"browser request {request_id} was already handled")
    note = (note or "").strip() or None
    at = now_iso()
    conn.execute(
        "UPDATE app_requests SET handled_at = ?, handled_note = ?, "
        "seen_at = COALESCE(seen_at, ?) WHERE id = ?",
        (at, note, at, request_id),
    )
    conn.commit()
    return row


def reply(conn: sqlite3.Connection, request_id: int, text: str) -> sqlite3.Row:
    """Answer a message the user sent from the app; the reply shows under it.

    Refuses an empty reply, a request that is not a message (each other kind has its
    own command, named in its ``ack``), and one already answered.
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("write the reply in --text; the user reads it under their message")
    row = conn.execute("SELECT * FROM app_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        raise LookupError(f"no browser request {request_id} (see `mm app pending`)")
    if row["kind"] != APP_MESSAGE:
        raise LookupError(
            f"#{request_id} is not a message ({row['kind']}); run the command it names: "
            f"{row['ack']}"
        )
    return handle(conn, request_id, text)


def handle_matching(conn: sqlite3.Connection, kind: str, **match: Any) -> int:
    """Mark handled every open request of ``kind`` whose payload holds ``match``."""
    done = 0
    for row in pending(conn):
        if row["kind"] != kind:
            continue
        payload = json.loads(row["payload"] or "{}")
        if all(str(payload.get(k)) == str(v) for k, v in match.items()):
            conn.execute(
                "UPDATE app_requests SET handled_at = ? WHERE id = ?", (now_iso(), row["id"])
            )
            done += 1
    if done:
        conn.commit()
    return done


def describe(row: sqlite3.Row) -> str:
    """One request as the manager reads it in ``mm app pending``."""
    reaction = REACTIONS.get(row["kind"], "")
    return (
        f"#{row['id']} {row['kind']} ({row['created_at']}): {row['subject']}\n"
        + (f"    ({reaction})\n" if reaction else "")
        + f"    {row['summary']}\n"
        f"    then: {row['ack']}"
    )


def session_context(conn: sqlite3.Connection) -> str | None:
    """What a (re)starting session hears about the browser's open requests."""
    rows = pending(conn)
    if not rows:
        return None
    lines = [
        f"The user asked for {len(rows)} thing(s) in the Command Center that you have not "
        "handled yet. Run `mm app pending` and handle each one:"
    ]
    lines += [f"- {r['subject']} (then: {r['ack']})" for r in rows[:10]]
    return "\n".join(lines)


def stop_reason(conn: sqlite3.Connection) -> str | None:
    """Hand the turn back once while a browser request has not been seen yet."""
    rows = unseen(conn)
    if not rows:
        return None
    subjects = "; ".join(r["subject"] for r in rows[:5])
    return (
        f"The user did {len(rows)} thing(s) in the Command Center while you worked ({subjects}). "
        "Run `mm app pending` and handle each one before stopping; each line names the "
        "command that finishes it."
    )
