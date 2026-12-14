"""Awake time: when the machine slept, so a sleep never reads as a fault.

The runtime measures time two ways. Its limits use the monotonic clock, which
stands still while the machine sleeps (macOS and Linux). A worker's silence used
the wall clock, which does not: after any sleep longer than the quiet threshold,
every live worker read "quiet, probably stuck" the moment the machine woke, while
the turn limit said the same worker had used no time at all. On a laptop that
sleeps often (190 sleep entries in one day's power log, 2026-12-10) that is news
the manager is told once per worker on every wake, and it invites someone to
interrupt healthy work.

So the supervisor's maintenance pass and the heartbeat's tick each take the pair
(wall time, monotonic time) when they pass, and compare it with the pair the last
pass left. When the wall clock has moved further than the monotonic clock by more
than :data:`SLEEP_MIN_SECONDS`, the machine slept for the difference. That is
recorded once as a ``machine_slept`` event (from, until, seconds), which the
heartbeat says once, and a worker's quiet clock starts again at the wake.

The pair is one file for the home (``run/awake.json``), written by whichever pass
ran last, under a lock held only while the file is read and written. So the
supervisor and the heartbeat each notice a sleep on their own, the one that
passes first records it, and the other then finds a pair taken after the wake
and records nothing: one sleep, one event. The file outlives a restart of either
process; a sleep while neither ran is recorded by the first pass after, as long
as the pair is recent enough in awake time to place the wake
(:data:`PLACEABLE_AWAKE_SECONDS`). A wall clock set backwards is not a sleep, and
a monotonic clock that went backwards means the machine restarted: the pair is
taken afresh and nothing is recorded. A wall clock stepped forward by more than
a minute (set by hand, or a large network time correction) reads as a sleep of
that step: there is no telling the two apart from these clocks, and the cost is
one line and a quiet clock started again early.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from middle_manager.paths import run_dir

#: The event a recorded sleep leaves; the heartbeat says it by its own cursor.
SLEPT_EVENT = "machine_slept"

#: A wall clock ahead of the monotonic clock by more than this is a sleep.
SLEEP_MIN_SECONDS = 60.0

#: How far back in awake time a pair can be and still place a wake. A pair older
#: than this (no pass for half an hour: nothing was watching) is taken afresh
#: rather than read as a sleep whose end cannot be placed.
PLACEABLE_AWAKE_SECONDS = 1800.0

#: How long after a sleep ended `mm status` and `mm health` still show it.
SHOWN_FOR_SECONDS = 3600.0

#: How long a pass waits for the pair's lock before it leaves the look to the next pass.
LOCK_SECONDS = 0.5


def pair_path() -> Path:
    """The (wall, monotonic) pair the last pass of the supervisor or the heartbeat left."""
    return run_dir() / "awake.json"


def _lock_path() -> Path:
    return run_dir() / "awake.lock"


def clocks() -> tuple[float, float]:
    """The wall clock (Unix seconds) and the monotonic clock, read together."""
    return time.time(), time.monotonic()


def _read_pair() -> tuple[float, float] | None:
    try:
        record = json.loads(pair_path().read_text(encoding="utf-8"))
        return float(record["wall"]), float(record["mono"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _write_pair(wall: float, mono: float) -> None:
    path = pair_path()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"wall": wall, "mono": mono}), encoding="utf-8")
    tmp.replace(path)


@contextlib.contextmanager
def _locked() -> Iterator[bool]:
    """Hold the pair's lock for the read and the write only; False when it was not taken."""
    from middle_manager import time_budget

    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        yield time_budget.flock_within(fd, LOCK_SECONDS)
    finally:
        os.close(fd)  # closing drops the flock


def measure(then: tuple[float, float] | None, wall: float, mono: float) -> float | None:
    """Seconds the machine slept between the pair ``then`` and (``wall``, ``mono``), or None.

    None when there is no earlier pair, the monotonic clock went backwards (the
    machine restarted), the pair is too old in awake time to place the wake, or
    the wall clock moved no further than the monotonic clock by more than a
    minute (a clock set backwards is not a sleep).
    """
    if then is None:
        return None
    wall0, mono0 = then
    awake = mono - mono0
    if awake < 0 or awake > PLACEABLE_AWAKE_SECONDS:
        return None
    slept = (wall - wall0) - awake
    return slept if slept > SLEEP_MIN_SECONDS else None


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


def span(seconds: float) -> str:
    """``6 h 12 min``, ``45 min``: how long, in the words the heartbeat says it."""
    minutes = max(1, int(seconds // 60))
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def describe(payload: dict[str, Any]) -> str:
    """``the machine slept 6 h 12 min, until 08:36 UTC``."""
    until = str(payload.get("until") or "")
    clock = until[11:16] + " UTC" if len(until) >= 16 else "an unknown time"
    return f"the machine slept {span(float(payload.get('seconds') or 0))}, until {clock}"


def note(
    conn: sqlite3.Connection,
    *,
    by: str,
    wall: float | None = None,
    mono: float | None = None,
) -> dict[str, Any] | None:
    """One pass's look at the clocks: record a sleep since the last pass, once.

    ``by`` names the pass (``heartbeat`` or ``supervisor``). Returns the
    ``machine_slept`` payload when this pass recorded one, else None. Never waits
    longer than :data:`LOCK_SECONDS` and calls nothing outside this process: a
    pass that cannot take the lock leaves the look to the next pass.
    """
    if wall is None or mono is None:
        wall, mono = clocks()
    try:
        with _locked() as held:
            if not held:
                return None
            slept = measure(_read_pair(), wall, mono)
            _write_pair(wall, mono)
    except OSError:
        return None  # a pair that cannot be kept would record one sleep on every pass
    if slept is None:
        return None
    from middle_manager.state import store

    payload: dict[str, Any] = {
        "from": _iso(wall - slept),
        "until": _iso(wall),
        "seconds": int(round(slept)),
        "noticed_by": by,
    }
    payload["summary"] = describe(payload)
    store.append_event(conn, kind=SLEPT_EVENT, payload=payload)
    return payload


def _payload(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _parse(value: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def last_sleep(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The newest recorded sleep's payload, or None. Found by the event-kind index."""
    return _payload(
        conn.execute(
            "SELECT payload FROM events WHERE kind = ? ORDER BY id DESC LIMIT 1", (SLEPT_EVENT,)
        ).fetchone()
    )


def last_wake(
    conn: sqlite3.Connection, *, now: datetime, mono: float | None = None
) -> datetime | None:
    """When the machine last woke, as far as mm knows; None when it has not slept.

    The newest recorded sleep's end. With ``mono`` (the monotonic clock read with
    ``now``), a sleep the pair shows but no pass has recorded yet (the first
    minute after a wake) counts too, as a wake just now. A wake later than ``now``
    (the wall clock was set back since) is not counted.
    """
    woke = _parse((last_sleep(conn) or {}).get("until"))
    if mono is not None and measure(_read_pair(), now.timestamp(), mono) is not None:
        woke = now
    if woke is not None and woke > now:
        return None
    return woke


def recent_sleep_line(conn: sqlite3.Connection, *, now: datetime | None = None) -> str | None:
    """The last sleep, when it ended within :data:`SHOWN_FOR_SECONDS`; else None.

    So a person reading a strange gap in the log or the heartbeat sees why.
    """
    now = now or datetime.now(UTC)
    payload = last_sleep(conn)
    until = _parse((payload or {}).get("until"))
    if payload is None or until is None:
        return None
    ago = (now - until).total_seconds()
    if ago < 0 or ago > SHOWN_FOR_SECONDS:
        return None
    when = "just now" if ago < 60 else f"{span(ago)} ago"
    return f"{describe(payload)} ({when})"


def news_since(conn: sqlite3.Connection, after_event_id: int, *, upto: int) -> list[str]:
    """The sleeps recorded after ``after_event_id`` (through ``upto``), oldest first."""
    rows = conn.execute(
        "SELECT payload FROM events WHERE kind = ? AND id > ? AND id <= ? ORDER BY id",
        (SLEPT_EVENT, after_event_id, upto),
    ).fetchall()
    return [describe(p) for p in (_payload(row) for row in rows) if p is not None]
