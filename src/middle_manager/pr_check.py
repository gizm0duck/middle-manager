"""Ask the forge what became of the pull requests the deck wants merged.

The deck renders from state, so a merge card is only as true as the last look at
its pull request. ``mm watch`` looks while a manager session runs it; between
sessions nothing did, and a pull request merged or closed on the forge stayed on
the deck as ready to merge.

:func:`check` looks up each one and records what it saw, with the time, so the card
goes away or says when it was last checked. The Command Center calls :func:`kick`
when Your desk is opened: at most one look every :data:`MAX_AGE` seconds, in the
background, so a slow or signed-out forge never holds a page up. A look that fails
records nothing: the card keeps saying when it was last really checked.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from middle_manager import merge_card

#: The ``app_meta`` key for when the last look began.
META = "pull_requests_checked_at"
#: Seconds between looks.
MAX_AGE = 300

Lookup = Callable[[str, str | None], dict[str, Any]]
_running = threading.Lock()


def _lookup(branch: str, cwd: str | None) -> dict[str, Any]:
    from middle_manager import watch

    return watch._lookup_pr(branch, cwd)


def check(
    conn: sqlite3.Connection, *, lookup: Lookup = _lookup, now: datetime | None = None
) -> int:
    """Look up every pull request the deck asks the user to merge; return how many answered."""
    from middle_manager.watch import _first_existing

    seen = 0
    for task_id in merge_card.waiting_tasks(conn):
        row = conn.execute(
            "SELECT t.branch, t.worktree_path, r.local_path FROM tasks t "
            "LEFT JOIN repos r ON r.id = t.repo_id WHERE t.id = ?",
            (task_id,),
        ).fetchone()
        if row is None or not row["branch"]:
            continue
        cwd = _first_existing(row["worktree_path"], row["local_path"])
        entry = lookup(str(row["branch"]), cwd)
        if not entry.get("known") or entry.get("pr") is None:
            continue  # the forge could not be read: keep what was last really seen
        merge_card.record_observation(conn, task_id, entry, now=now or datetime.now(UTC))
        seen += 1
    return seen


def due(conn: sqlite3.Connection, *, now: datetime | None = None) -> bool:
    from middle_manager.command_center import wake

    last = wake.parse_time(wake.get_meta(conn, META))
    now = now or datetime.now(UTC)
    return last is None or (now - last).total_seconds() >= MAX_AGE


def kick(connect: Callable[[], sqlite3.Connection]) -> threading.Thread | None:
    """Look in the background when the last look is old enough; the thread, if one started."""
    from middle_manager.command_center import wake

    def run() -> None:
        # A look is a convenience: whatever goes wrong in it must not reach the app.
        try:
            with contextlib.suppress(Exception), contextlib.closing(connect()) as conn:
                check(conn)
        finally:
            _running.release()

    if not _running.acquire(blocking=False):
        return None
    started = False
    try:
        with contextlib.closing(connect()) as conn:
            if due(conn) and merge_card.waiting_tasks(conn):
                wake.set_meta(conn, META, wake.now_iso())
                thread = threading.Thread(target=run, name="pr-check", daemon=True)
                thread.start()
                started = True
                return thread
    except sqlite3.Error:
        pass
    finally:
        if not started:
            _running.release()
    return None
