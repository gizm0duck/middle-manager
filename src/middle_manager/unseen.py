"""A needs-me item nobody has acted on: said louder on the tick, and once at turn end.

On 2026-12-17 a worker posted a plan and waited for review. The heartbeat named it
on every tick for twenty minutes, but the manager had armed its listener as a
background shell command, which wakes the session only when the command exits, so
every tick went into a log nobody read, and the user had to ask for status.

So the heartbeat no longer relies on being heard. An item on its needs-me list (a
task whose status waits on the manager, or a plan awaiting review) is **unseen**
once it has stood for :data:`UNSEEN_INTERVALS` heartbeat intervals (10 min at the
default) with no manager action on its task since it started waiting. The tick
marks it (``t12 ... (unseen 12 min)``), so a person reading the log sees the miss
too, and the manager's own Stop hook names it once (:func:`stop_reason`).

A manager action is an event on the task that only the manager's own commands
write (:data:`MANAGER_ACTIONS`): a plan review, a code review, a resume or an
answer (both write ``resumed``), a steer, a close, a hand-set status, a delivery.
Reading commands (``mm status``, ``mm task show``) write nothing, so a look is not
an action; neither is anything a worker or the heartbeat writes.

The needs-me list cannot tell a task waiting on the manager from one the manager
has already put to the user (a blocked question it is asking them about), so the
Stop hook names each item once per wait and never again, whoever it waits on.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from middle_manager.paths import run_dir

#: How many heartbeat intervals an item stands with no manager action before it is unseen.
UNSEEN_INTERVALS = 2

#: The heartbeat's interval when no running heartbeat has recorded its own.
DEFAULT_INTERVAL_SECONDS = 300.0

#: Events only the manager's own commands write on a task: each is an action on it.
#: ``mm answer`` and ``mm resume`` both write ``resumed``; ``mm review`` writes
#: ``reviewed`` or ``review_requested``; ``mm review plan`` writes ``plan_reviewed``
#: (``plan_review_forced`` when a resume or steer went past an unreviewed plan).
MANAGER_ACTIONS = (
    "plan_reviewed",
    "plan_review_forced",
    "reviewed",
    "review_requested",
    "resumed",
    "steer",
    "steer_override",
    "task_closed",
    "status_set",
    "delivered",
)

#: The command that lists every task waiting on the manager, whatever its age.
NEEDS_ME_COMMAND = "mm status --needs-me"


def _when(value: object) -> datetime | None:
    if not value:
        return None
    try:
        then = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return then if then.tzinfo is not None else then.replace(tzinfo=UTC)


def wait_start(row: dict[str, Any]) -> datetime | None:
    """When the task last started waiting on the manager: its newest wait (status or plan).

    An action taken before the newest wait began does not answer it.
    """
    starts = [t for t in (_when(row.get("since")), _when(row.get("plan_since"))) if t]
    return max(starts) if starts else None


def last_action(conn: sqlite3.Connection, task_id: int) -> datetime | None:
    """When the manager last acted on the task (:data:`MANAGER_ACTIONS`), or None."""
    marks = ",".join("?" for _ in MANAGER_ACTIONS)
    rows = conn.execute(
        f"SELECT created_at FROM events WHERE task_id = ? AND kind IN ({marks})",
        (task_id, *MANAGER_ACTIONS),
    ).fetchall()
    times = [t for t in (_when(r["created_at"]) for r in rows) if t]
    return max(times) if times else None


def heartbeat_interval() -> float:
    """The running heartbeat's interval, as its tick record says, or the default."""
    from middle_manager import watch

    record = watch.read_tick_record()
    return float(record["interval"]) if record else DEFAULT_INTERVAL_SECONDS


def mark(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    now: datetime,
    interval: float | None = None,
) -> list[dict[str, Any]]:
    """Mark each needs-me row nobody has acted on: ``unseen_seconds`` and ``waiting_since``.

    ``rows`` are :func:`watch.needs_me_rows`; ``interval`` is the heartbeat's (the
    running one's when not given). Returns the rows it marked.
    """
    window = UNSEEN_INTERVALS * (interval or heartbeat_interval())
    marked = []
    for row in rows:
        start = wait_start(row)
        if start is None:
            continue
        stood = (now - start).total_seconds()
        if stood < window:
            continue
        acted = last_action(conn, int(row["id"]))
        if acted is not None and acted >= start:
            continue
        row["unseen_seconds"] = stood
        row["waiting_since"] = start.isoformat()
        marked.append(row)
    return marked


def words(seconds: float) -> str:
    """``unseen 12 min``, ``unseen 1 h 5 min``: how long an item has stood unseen."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"unseen {minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"unseen {hours} h {minutes} min" if minutes else f"unseen {hours} h"


def command(row: dict[str, Any]) -> str:
    """What answers the item: its plan review, its blocked question, or a look at the task."""
    task_id = row["id"]
    if row.get("plan_since") is not None:
        return f"`mm review plan {task_id}`"
    if row.get("status") == "blocked":
        return f'`mm answer {task_id} --answer "..."`'
    return f"`mm task show {task_id}`"


def said_path() -> Path:
    """Which unseen items the Stop hook has named, kept beside the heartbeat's said-marks."""
    return run_dir() / "stop-unseen.said"


def _read_said() -> dict[str, str]:
    """Task id to the wait it was named for. A missing or unreadable record is empty."""
    with contextlib.suppress(OSError, ValueError):
        record = json.loads(said_path().read_text(encoding="utf-8"))
        if isinstance(record, dict):
            return {str(k): str(v) for k, v in record.items()}
    return {}


def _write_said(said: dict[str, str]) -> bool:
    """Keep the record; False when it could not be written (then nothing is said)."""
    path = said_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(said), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return False
    return True


def stop_reason(conn: sqlite3.Connection, now: datetime | None = None) -> str | None:
    """The Stop hook's reason when an item went unseen and the hook has not named it yet.

    Only items the heartbeat names (a wait under a day old) are considered; each is
    named once for the wait it is in, so an item waiting on the user does not hold
    every turn. The record of what was named is written before the reason is
    returned: when it cannot be written, nothing is said, so the hook never nags.
    Any failure to read state raises, and the hook's caller fails open.
    """
    from middle_manager import plan_review, watch

    now = now or datetime.now(UTC)
    rows = watch.needs_me_rows(watch.needs_me_statuses(conn), plan_review.all_awaiting(conn), now)
    unseen = mark(conn, [r for r in rows if r.get("recent", True)], now)
    said = _read_said()
    new = [r for r in unseen if said.get(str(r["id"])) != r["waiting_since"]]
    if not new:
        return None
    if not _write_said({str(r["id"]): r["waiting_since"] for r in unseen}):
        return None
    lines = [
        f'- t{r["id"]} {r["status"]} "{r["title"]}" ({words(r["unseen_seconds"])}): {command(r)}'
        for r in new
    ]
    count = f"{len(new)} items have" if len(new) > 1 else "1 item has"
    return "\n".join(
        [
            f"{count} waited on you with no action since the heartbeat put it on its "
            "needs-me list. Its ticks named each one; if they never reached you, your "
            "listener is not waking you (in Claude Code, arm `mm watch --follow` with "
            "the Monitor tool, not a background Bash command).",
            *lines,
            f"Act on each now, or tell the user what it waits on (`{NEEDS_ME_COMMAND}` "
            "lists everything waiting). Each item is said here once. Then reply to the "
            "user as you were going to.",
        ]
    )
