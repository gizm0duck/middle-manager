"""Thin data-access helpers over the SQLite schema.

Kept deliberately small: milestone M1 needs repos, runs, tasks, and the event
stream. Later milestones extend this module rather than reaching into SQL from
across the codebase.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime


def _now() -> str:
    return datetime.now(UTC).isoformat()


def now() -> str:
    """The timestamp format every row in the database uses."""
    return _now()


# --------------------------------------------------------------------------- #
# Repositories
# --------------------------------------------------------------------------- #


def add_repo(
    conn: sqlite3.Connection,
    *,
    name: str,
    origin: str,
    local_path: str,
    default_branch: str | None,
    base_sha: str | None,
    forge_url: str | None = None,
    sparse_paths: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO repos
            (name, origin, local_path, default_branch, base_sha, forge_url, sparse_paths,
             created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (name, origin, local_path, default_branch, base_sha, forge_url, sparse_paths, _now()),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_repo(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM repos WHERE name = ?", (name,)).fetchone()


def list_repos(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM repos ORDER BY name").fetchall())


def update_repo_base_sha(conn: sqlite3.Connection, name: str, base_sha: str) -> None:
    conn.execute("UPDATE repos SET base_sha = ? WHERE name = ?", (base_sha, name))
    conn.commit()


def record_fetch(conn: sqlite3.Connection, name: str, *, behind: int | None) -> None:
    """Record a fetch of a repo's base clone and how far behind its default branch was left."""
    update_repo_fields(conn, name, behind_count=behind, fetched_at=_now())


def update_repo_fields(conn: sqlite3.Connection, name: str, **fields: object) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE repos SET {cols} WHERE name = ?", [*fields.values(), name])
    conn.commit()


# --------------------------------------------------------------------------- #
# Runs and tasks
# --------------------------------------------------------------------------- #


def create_run(conn: sqlite3.Connection, objective: str) -> int:
    now = _now()
    cur = conn.execute(
        "INSERT INTO runs (objective, status, created_at, updated_at) VALUES (?,?,?,?)",
        (objective, "requested", now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_run(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


#: Task statuses that mean a worker is on it, or about to be.
RUNNING_STATUSES = ("requested", "in_progress")
_RUNNING = RUNNING_STATUSES
#: Task statuses that wait for the manager or the user to act.
_WAITING = ("blocked", "worker_done", "worker_stopped", "needs_recovery")

#: A run's status, worked out from its tasks. The first case that fits wins.
RUN_STATUS_SQL = f"""
CASE
  WHEN EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = runs.id AND t.status IN {_RUNNING})
    THEN 'running'
  WHEN EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = runs.id AND t.status IN {_WAITING})
    THEN 'waiting'
  WHEN EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = runs.id AND t.status = 'failed')
    THEN 'failed'
  WHEN EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = runs.id AND t.status = 'delivered')
    THEN 'delivered'
  ELSE 'closed'
END
"""


def sync_run_status(conn: sqlite3.Connection, run_id: int) -> None:
    """Make a run's status follow its tasks. A run with no tasks keeps the one it has."""
    conn.execute(
        f"UPDATE runs SET status = {RUN_STATUS_SQL} "
        "WHERE id = ? AND EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = runs.id)",
        (run_id,),
    )


def set_run_status(conn: sqlite3.Connection, run_id: int, status: str) -> None:
    conn.execute(
        "UPDATE runs SET status = ?, updated_at = ? WHERE id = ?",
        (status, _now(), run_id),
    )
    conn.commit()


def add_task(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    title: str,
    repo_id: int | None = None,
    role: str = "implementer",
    provider: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    ends_at: str = "done",
) -> int:
    now = _now()
    cur = conn.execute(
        """
        INSERT INTO tasks
            (run_id, repo_id, role, title, status, provider, model, reasoning, ends_at,
             created_at, updated_at)
        VALUES (?, ?, ?, ?, 'requested', ?, ?, ?, ?, ?, ?)
        """,
        (run_id, repo_id, role, title, provider, model, reasoning, ends_at, now, now),
    )
    sync_run_status(conn, run_id)
    conn.commit()
    return int(cur.lastrowid)


def get_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def list_tasks(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
    )


#: Statuses the manager ended a task with, which only a reopen by hand leaves:
#: nothing the runtime writes on its own moves a task out of them; only
#: `mm task set-status` (``reopen=True``) does.
REOPENED_ONLY_BY_HAND = ("closed", "cancelled")
#: The statuses a task ends in; an ended task may still be recorded as one of these.
_FINAL_STATUSES = ("delivered", *REOPENED_ONLY_BY_HAND)


def set_task_status(
    conn: sqlite3.Connection, task_id: int, status: str, *, reopen: bool = False
) -> bool:
    """Write a task's status; False when the task was ended and stays ended.

    A worker launch, a turn ending, a crash or a reconcile racing `mm task close`
    used to write a working status over `closed` and bring the task back. In one
    statement, so no read-then-write window is left: a working status is never
    written over an ended task unless ``reopen`` says the manager means it.
    """
    if reopen or status in _FINAL_STATUSES:
        cur = conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), task_id),
        )
    else:
        marks = ",".join("?" for _ in REOPENED_ONLY_BY_HAND)
        cur = conn.execute(
            f"UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status NOT IN ({marks})",
            (status, _now(), task_id, *REOPENED_ONLY_BY_HAND),
        )
    row = conn.execute("SELECT run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is not None:
        sync_run_status(conn, int(row["run_id"]))
    conn.commit()
    return cur.rowcount > 0


def set_task_status_unless_over(conn: sqlite3.Connection, task_id: int, status: str) -> bool:
    """Write a working status unless the task was delivered, closed or cancelled.

    One statement, so a delivery or close landing between a read and this write
    is never overwritten.
    """
    marks = ",".join("?" for _ in _FINAL_STATUSES)
    cur = conn.execute(
        f"UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status NOT IN ({marks})",
        (status, _now(), task_id, *_FINAL_STATUSES),
    )
    row = conn.execute("SELECT run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is not None:
        sync_run_status(conn, int(row["run_id"]))
    conn.commit()
    return cur.rowcount > 0


def set_status_unless_live(conn: sqlite3.Connection, task_id: int, status: str) -> bool:
    """Write a "no worker" status unless a runner of the task is live, or the task is over.

    One statement: a runner registered, or a close written, between a read and
    this write is never written over. A retired runner (superseded) holds no
    turn of the task, so it does not count.
    """
    marks = ",".join("?" for _ in _FINAL_STATUSES)
    cur = conn.execute(
        f"UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status NOT IN ({marks}) "
        "AND NOT EXISTS (SELECT 1 FROM runners WHERE task_id = ? "
        "AND status IN ('starting','running') AND superseded_at IS NULL)",
        (status, _now(), task_id, *_FINAL_STATUSES, task_id),
    )
    row = conn.execute("SELECT run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is not None:
        sync_run_status(conn, int(row["run_id"]))
    conn.commit()
    return cur.rowcount > 0


def update_task_fields(conn: sqlite3.Connection, task_id: int, **fields: object) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    values = [*fields.values(), _now(), task_id]
    conn.execute(f"UPDATE tasks SET {cols}, updated_at = ? WHERE id = ?", values)
    conn.commit()


def set_task_env(
    conn: sqlite3.Connection, task_id: int, key: str, value: str, *, source: str = "manual"
) -> None:
    """Attach a small fact to a task, replacing any earlier value for the same key."""
    now = _now()
    conn.execute(
        """
        INSERT INTO task_env (task_id, key, value, source, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id, key) DO UPDATE SET
            value = excluded.value, source = excluded.source, updated_at = excluded.updated_at
        """,
        (task_id, key, value, source, now, now),
    )
    conn.commit()


def get_task_env(conn: sqlite3.Connection, task_id: int, key: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM task_env WHERE task_id = ? AND key = ?", (task_id, key)
    ).fetchone()
    return row["value"] if row else None


def task_env(conn: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM task_env WHERE task_id = ? ORDER BY key", (task_id,)).fetchall()
    )


def add_dependency(conn: sqlite3.Connection, task_id: int, depends_on: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO task_deps (task_id, depends_on) VALUES (?, ?)",
        (task_id, depends_on),
    )
    conn.commit()


def dependencies_of(conn: sqlite3.Connection, task_id: int) -> list[int]:
    rows = conn.execute("SELECT depends_on FROM task_deps WHERE task_id = ?", (task_id,)).fetchall()
    return [int(r[0]) for r in rows]


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class NewEvent:
    """An event written in the same transaction as the status it goes with."""

    kind: str
    payload: dict
    run_id: int | None = None
    task_id: int | None = None


def append_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    payload: dict,
    run_id: int | None = None,
    task_id: int | None = None,
) -> int:
    event_id = _insert_event(conn, NewEvent(kind, payload, run_id, task_id))
    conn.commit()
    return event_id


def _insert_event(conn: sqlite3.Connection, event: NewEvent) -> int:
    """`append_event`'s insert, inside the caller's transaction (no commit)."""
    # The next seq is read inside the INSERT itself. A write statement holds the
    # database's write lock from its first step, so no other connection can take
    # the same number between the read and the write. Reading it in a separate
    # SELECT first let two writers (runner threads, the CLI) share a seq, and a
    # `mm wait --after-seq` cursor then skipped the second event for good.
    cur = conn.execute(
        """
        INSERT INTO events (run_id, task_id, seq, kind, payload, created_at)
        SELECT ?, ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ?
        FROM events WHERE run_id IS ?
        """,
        (
            event.run_id,
            event.task_id,
            event.kind,
            json.dumps(event.payload),
            _now(),
            event.run_id,
        ),
    )
    return int(cur.lastrowid)


def events_after(conn: sqlite3.Connection, run_id: int | None, after_seq: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM events WHERE run_id IS ? AND seq > ? ORDER BY seq",
            (run_id, after_seq),
        ).fetchall()
    )


# Event kinds that require manager or human attention (used by `mm wait`). A
# completed worker is actionable because the manager must review it next.
ACTIONABLE_KINDS = (
    "worker_done",
    "worker_stopped",
    "question",
    "blocked",
    "review_requested",
    "run_done",
    "error",
    "worker_quiet",
    "plan_missing",
    "continuation_deferred",
    # A pull request merged at a head nobody reviewed; the merge was not recorded.
    "merged_unchecked_head",
    # A task's worktree was removed under it (said once by the heartbeat).
    "worktree_missing",
    # The user acted in the Command Center (see command_center/wake.py).
    "app_card_answered",
    "app_doc_comment",
    "app_map_comment",
    "app_routine_run",
    "inbox_draft_requested",
    "inbox_send_requested",
    "app_message",
)


def actionable_events(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    marks = ",".join("?" for _ in ACTIONABLE_KINDS)
    return list(
        conn.execute(
            f"SELECT * FROM events WHERE run_id = ? AND kind IN ({marks}) ORDER BY seq",
            (run_id, *ACTIONABLE_KINDS),
        ).fetchall()
    )


# --------------------------------------------------------------------------- #
# Leases
# --------------------------------------------------------------------------- #


def add_lease(
    conn: sqlite3.Connection,
    *,
    lease_id: str,
    repo_id: int | None,
    task_id: int | None,
    branch: str,
    worktree_path: str,
    base_sha: str | None,
    backend: str,
) -> None:
    conn.execute(
        """
        INSERT INTO leases
            (id, repo_id, task_id, branch, worktree_path, base_sha, backend,
             status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
        """,
        (lease_id, repo_id, task_id, branch, worktree_path, base_sha, backend, _now()),
    )
    conn.commit()


def release_lease(conn: sqlite3.Connection, lease_id: str) -> None:
    conn.execute(
        "UPDATE leases SET status = 'released', released_at = ? WHERE id = ?",
        (_now(), lease_id),
    )
    conn.commit()


def active_leases(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM leases WHERE status = 'active' ORDER BY created_at"))


# --------------------------------------------------------------------------- #
# Runners
# --------------------------------------------------------------------------- #


def register_runner(
    conn: sqlite3.Connection,
    *,
    runner_id: str,
    task_id: int,
    provider: str,
    pid: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO runners (id, task_id, pid, provider, status, started_at, heartbeat_at)
        VALUES (?, ?, ?, ?, 'starting', ?, ?)
        """,
        (runner_id, task_id, pid, provider, _now(), _now()),
    )
    conn.commit()


def update_runner(conn: sqlite3.Connection, runner_id: str, **fields: object) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    values = [*fields.values(), runner_id]
    conn.execute(f"UPDATE runners SET {cols} WHERE id = ?", values)
    conn.commit()


def get_runner(conn: sqlite3.Connection, runner_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM runners WHERE id = ?", (runner_id,)).fetchone()


def live_runners(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM runners WHERE status IN ('starting','running') ORDER BY started_at"
        )
    )


def task_runners(conn: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM runners WHERE task_id = ? ORDER BY started_at, id", (task_id,)
        ).fetchall()
    )


def live_runners_for_task(conn: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM runners WHERE task_id = ? AND status IN ('starting','running') "
            "ORDER BY started_at",
            (task_id,),
        ).fetchall()
    )


def supersede_runners(
    conn: sqlite3.Connection,
    task_id: int,
    *,
    reason: str,
    except_runner_id: str | None = None,
    ending: str | None = None,
    keep_finishing: tuple[str, ...] = (),
) -> list[dict]:
    """Retire a task's live runners so their late exit cannot rewrite task status.

    A resumed task has a *new* session; the superseded session's exit code (often
    ``1`` from the interrupt that ended it) arrives afterwards and used to overwrite
    ``in_progress`` with ``failed`` while the resumed worker was still running.
    Superseded runners are recorded by session id and ignored at finalization.

    ``ending`` is the status the task is going to when a stop retires its runner
    (a close: ``closed``); the turn's ending then says the task is over. A
    takeover (a resume, a steer's interrupt) leaves it None. ``keep_finishing``
    names the runners this supervisor is recording: such a row, once `finishing`
    (its worker exited, its turn being recorded), is left, as there is nothing
    left in it to interrupt. Checked in the same statement, so a row that turns
    `finishing` meanwhile is kept too. A `finishing` row no runner here records
    (its owner is gone, its worker may still run) is retired like any other.
    """
    retired: list[dict] = []
    for row in live_runners_for_task(conn, task_id):
        if except_runner_id is not None and row["id"] == except_runner_id:
            continue
        sql = "UPDATE runners SET superseded_at = ?, supersede_reason = ?, supersede_ending = ? "
        sql += "WHERE id = ?"
        params: tuple = (_now(), reason, ending, row["id"])
        if row["id"] in keep_finishing:
            sql += " AND phase IS NOT ?"
            params += (FINISHING,)
        if conn.execute(sql, params).rowcount == 0:
            continue
        retired.append({"runner": row["id"], "session_id": row["session_id"], "pid": row["pid"]})
    conn.commit()
    return retired


#: The supersede reasons that mean a newer session took the task over. Any other
#: reason (a close's stop, a launch that found its task over) means the task is over.
TAKEOVER_REASONS = ("resume", "steer-interrupt")


#: The phase a runner row is in from the end of its worker's output until the
#: turn is recorded: committing, pushing, judging it. The process may be gone.
FINISHING = "finishing"
#: How long a `finishing` row stays believable with no refresh of `phase_at`.
#: Its runner thread refreshes it every minute while it works, so a row older
#: than this lost its thread (the supervisor died) and is recoverable.
FINISHING_STALE_SECONDS = 600


def finishing_since(row, *, now: datetime | None = None) -> datetime | None:
    """When a live row's turn began being recorded, or None if it is not.

    ``finishing`` belongs to the supervisor recording the turn, and only while
    that supervisor is the one running now: a row whose owner process is gone
    (a supervisor killed or restarted mid-recording) is an orphan at once, not
    finishing. A row nobody refreshed for ``FINISHING_STALE_SECONDS`` lost its
    recording thread although its supervisor lives (a thread stuck or dead).
    """
    if row is None or row["status"] not in ("starting", "running"):
        return None
    if row["phase"] != FINISHING or not row["phase_at"]:
        return None
    now = now or datetime.now(UTC)
    refreshed = datetime.fromisoformat(row["phase_at"])
    if (now - refreshed).total_seconds() > FINISHING_STALE_SECONDS:
        return None
    from middle_manager.supervisor import procs

    if not procs.still_running(row["phase_owner_pid"], row["phase_owner_started"]):
        return None
    return refreshed


def mark_finishing(
    conn: sqlite3.Connection,
    runner_id: str,
    *,
    owner_pid: int | None = None,
    owner_started: str | None = None,
) -> None:
    """Say the runner's worker output ended and its turn is being recorded.

    ``owner_pid`` and ``owner_started`` name the supervisor process recording
    it; a row that names none has no owner anyone can find, so it is an orphan.
    """
    conn.execute(
        "UPDATE runners SET phase = ?, phase_at = ?, phase_owner_pid = ?, "
        "phase_owner_started = ? WHERE id = ?",
        (FINISHING, _now(), owner_pid, owner_started, runner_id),
    )
    conn.commit()


def refresh_finishing(conn: sqlite3.Connection, runner_id: str) -> None:
    conn.execute(
        "UPDATE runners SET phase_at = ? WHERE id = ? AND phase = ?",
        (_now(), runner_id, FINISHING),
    )
    conn.commit()


def end_turn(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    runner_id: str | None,
    status: str,
    exit_code: int,
    over: tuple[str, ...] = ("in_progress",),
    row_status: str = "exited",
    sole: bool = False,
    events: Sequence[NewEvent] = (),
) -> bool:
    """Record a turn's ending status and close its runner row, in one transaction.

    A compare-and-set, and the only way a status is written once a worker has
    started: its normal end, a crash of its runner, a reconcile of its vanished
    process. The status is written only over one of ``over`` (the `in_progress`
    the launch set), only while this runner is still the task's session (not
    retired by a close, a resume or a steer) and only once (its result is not
    yet recorded). ``sole`` also asks that no other runner of the task is live.
    A task closed, cancelled, delivered or resumed meanwhile is left as it is,
    and False says so. The row is closed (``row_status``) in the same write, so
    no reader sees a finished task with a running row, or the reverse.

    ``events`` are the ending's own events (`worker_stopped`, `worker_done`,
    `question`, `error`): written in the same transaction, so a reader that sees
    the status finds what it acts on beside it (a bare resume's reasons, the
    question an answer answers). A lost compare-and-set writes none of them, and
    a failure part way (an event that will not serialize, say) writes nothing
    and leaves no transaction open to hold the database's write lock.
    """
    try:
        return _end_turn(
            conn, task_id, runner_id, status, exit_code, over, row_status, sole, events
        )
    except BaseException:
        conn.rollback()
        raise


def _end_turn(
    conn: sqlite3.Connection,
    task_id: int,
    runner_id: str | None,
    status: str,
    exit_code: int,
    over: tuple[str, ...],
    row_status: str,
    sole: bool,
    events: Sequence[NewEvent],
) -> bool:
    marks = ",".join("?" for _ in over)
    sql = (
        f"UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status IN ({marks}) "
        "AND NOT EXISTS (SELECT 1 FROM runners WHERE id = ? "
        "AND (superseded_at IS NOT NULL OR result_recorded = 1))"
    )
    params: tuple = (status, _now(), task_id, *over, runner_id)
    if sole:
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM runners WHERE task_id = ? AND id IS NOT ? "
            "AND status IN ('starting','running'))"
        )
        params += (task_id, runner_id)
    cur = conn.execute(sql, params)
    if cur.rowcount == 0:
        conn.commit()
        return False
    if runner_id is not None:
        conn.execute(
            "UPDATE runners SET status = ?, exit_code = ?, result_recorded = 1 WHERE id = ?",
            (row_status, exit_code, runner_id),
        )
    row = conn.execute("SELECT run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is not None:
        sync_run_status(conn, int(row["run_id"]))
    for event in events:
        _insert_event(conn, event)
    conn.commit()
    return True


def runner_superseded_recorded(conn: sqlite3.Connection, runner_id: str) -> bool:
    """True once a `runner_superseded` event names this runner: it is said once."""
    row = conn.execute(
        "SELECT 1 FROM events WHERE kind = 'runner_superseded' "
        "AND json_extract(payload, '$.runner') = ? LIMIT 1",
        (runner_id,),
    ).fetchone()
    return row is not None


def is_runner_superseded(conn: sqlite3.Connection, runner_id: str) -> bool:
    row = conn.execute("SELECT superseded_at FROM runners WHERE id = ?", (runner_id,)).fetchone()
    return bool(row is not None and row["superseded_at"])


# --------------------------------------------------------------------------- #
# Sessions and usage
# --------------------------------------------------------------------------- #


def upsert_session(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    provider: str,
    provider_session_id: str | None,
    status: str = "active",
) -> int:
    now = _now()
    existing = conn.execute(
        "SELECT id FROM sessions WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()
    if existing is None:
        cur = conn.execute(
            """
            INSERT INTO sessions
                (task_id, provider, provider_session_id, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (task_id, provider, provider_session_id, status, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)
    conn.execute(
        "UPDATE sessions SET provider_session_id = ?, status = ?, updated_at = ? WHERE id = ?",
        (provider_session_id, status, now, existing["id"]),
    )
    conn.commit()
    return int(existing["id"])


def record_usage(
    conn: sqlite3.Connection,
    *,
    run_id: int | None,
    task_id: int | None,
    provider: str,
    model: str | None,
    reasoning: str | None,
    input_tokens: int,
    output_tokens: int,
) -> None:
    conn.execute(
        """
        INSERT INTO usage
            (run_id, task_id, provider, model, reasoning, input_tokens,
             output_tokens, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, task_id, provider, model, reasoning, input_tokens, output_tokens, _now()),
    )
    conn.commit()


def usage_by_profile(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT provider, model, reasoning,
               COALESCE(SUM(input_tokens),0) AS input,
               COALESCE(SUM(output_tokens),0) AS output,
               COUNT(*) AS calls
        FROM usage WHERE run_id = ?
        GROUP BY provider, model, reasoning
        ORDER BY provider, model
        """,
        (run_id,),
    ).fetchall()
    return [
        {
            "provider": r["provider"],
            "model": r["model"],
            "reasoning": r["reasoning"],
            "input_tokens": int(r["input"]),
            "output_tokens": int(r["output"]),
            "calls": int(r["calls"]),
        }
        for r in rows
    ]


def usage_totals(conn: sqlite3.Connection, run_id: int) -> dict:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(input_tokens),0) AS input,
               COALESCE(SUM(output_tokens),0) AS output
        FROM usage WHERE run_id = ?
        """,
        (run_id,),
    ).fetchone()
    return {"input_tokens": int(row["input"]), "output_tokens": int(row["output"])}


# --------------------------------------------------------------------------- #
# Todos — the manager's intent ledger
# --------------------------------------------------------------------------- #

TODO_STATUSES = ("open", "done", "dropped")


def add_todo(
    conn: sqlite3.Connection,
    text: str,
    *,
    run_id: int | None = None,
    task_id: int | None = None,
    blocked_on: str | None = None,
) -> int:
    now = _now()
    row = conn.execute("SELECT COALESCE(MAX(position), 0) FROM todos").fetchone()
    position = int(row[0]) + 1
    cur = conn.execute(
        """
        INSERT INTO todos (run_id, task_id, text, status, blocked_on, position, created_at,
                           updated_at)
        VALUES (?, ?, ?, 'open', ?, ?, ?, ?)
        """,
        (run_id, task_id, text, blocked_on, position, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_todo(conn: sqlite3.Connection, todo_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM todos WHERE id = ?", (todo_id,)).fetchone()


def list_todos(
    conn: sqlite3.Connection,
    *,
    status: str | None = "open",
    run_id: int | None = None,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    clauses, params = [], []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(run_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    order = "ORDER BY position, id" if status == "open" else "ORDER BY updated_at DESC, id DESC"
    sql = f"SELECT * FROM todos {where} {order}"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return list(conn.execute(sql, params).fetchall())


def update_todo(conn: sqlite3.Connection, todo_id: int, **fields: object) -> None:
    if not fields:
        return
    if fields.get("status") == "done":
        fields.setdefault("done_at", _now())
    cols = ", ".join(f"{k} = ?" for k in fields)
    values = [*fields.values(), _now(), todo_id]
    conn.execute(f"UPDATE todos SET {cols}, updated_at = ? WHERE id = ?", values)
    conn.commit()


def open_todo_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM todos WHERE status = 'open'").fetchone()
    return int(row[0])


# --------------------------------------------------------------------------- #
# Watermarks — the newest processed timestamp per external record
# --------------------------------------------------------------------------- #


def set_watermark(
    conn: sqlite3.Connection, key: str, watermark: str, *, note: str | None = None
) -> None:
    """Record the newest timestamp processed on ``key``, replacing any earlier one."""
    conn.execute(
        """
        INSERT INTO watermarks (key, watermark, recorded_at, note)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            watermark = excluded.watermark,
            recorded_at = excluded.recorded_at,
            note = excluded.note
        """,
        (key, watermark, _now(), note),
    )
    conn.commit()


def get_watermark(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM watermarks WHERE key = ?", (key,)).fetchone()


def list_watermarks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM watermarks ORDER BY key").fetchall())


def delete_watermark(conn: sqlite3.Connection, key: str) -> bool:
    cur = conn.execute("DELETE FROM watermarks WHERE key = ?", (key,))
    conn.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# Worker progress — structured phase reports (events of kind ``worker_progress``)
# --------------------------------------------------------------------------- #


def progress_events(
    conn: sqlite3.Connection, *, task_id: int | None = None, repo_id: int | None = None
) -> list[sqlite3.Row]:
    """Progress reports, newest first, for one task or every task of a repo."""
    if task_id is not None:
        return list(
            conn.execute(
                "SELECT * FROM events WHERE task_id = ? AND kind = 'worker_progress' "
                "ORDER BY id DESC",
                (task_id,),
            ).fetchall()
        )
    if repo_id is not None:
        return list(
            conn.execute(
                "SELECT e.* FROM events e JOIN tasks t ON t.id = e.task_id "
                "WHERE t.repo_id = ? AND e.kind = 'worker_progress' ORDER BY e.id DESC",
                (repo_id,),
            ).fetchall()
        )
    return list(
        conn.execute(
            "SELECT * FROM events WHERE kind = 'worker_progress' ORDER BY id DESC"
        ).fetchall()
    )


def latest_progress(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    rows = progress_events(conn, task_id=task_id)
    return rows[0] if rows else None


def has_progress_phase(conn: sqlite3.Connection, task_id: int, phase: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM events WHERE task_id = ? AND kind = 'worker_progress' "
        "AND json_extract(payload, '$.phase') = ? LIMIT 1",
        (task_id, phase),
    ).fetchone()
    return row is not None
