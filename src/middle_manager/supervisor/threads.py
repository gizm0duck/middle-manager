"""Supervisor background threads that never die silently.

Supervisor threads are daemon threads, and an exception that escaped one used to
end it with a traceback in a log nobody reads: a runner thread that died after
its turn left a queued steer unapplied, with nothing to say so. Whatever kills a
thread started here is recorded as an ``error`` event naming the thread, the
error and where it was raised, and the traceback still goes to the log.
"""

from __future__ import annotations

import contextlib
import sys
import threading
import traceback

from middle_manager.state import init_db, store

#: Thread deaths already recorded by this process, by thread, exception type and
#: the line that raised it: a failure that repeats on every tick, or whose
#: message carries a timestamp, is one event, not one a minute.
_REPORTED_DEATHS: set[tuple[str, str, str]] = set()
#: A process that keeps finding new ways to die says the first few and stops;
#: the log still has every traceback.
MAX_REPORTED_DEATHS = 64


def guarded_thread(
    name: str,
    target,
    *args,
    task_id: int | None = None,
    run_id: int | None = None,
    **kwargs,
) -> threading.Thread:
    """A daemon thread whose death, if anything escapes ``target``, is recorded."""

    def run() -> None:
        try:
            target(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - recorded, never silent
            record_thread_death(name, exc, task_id=task_id, run_id=run_id)

    return threading.Thread(target=run, name=name, daemon=True)


def _site(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "?"
    last = frames[-1]
    return f"{last.filename}:{last.lineno}"


def record_thread_death(
    name: str, exc: BaseException, *, task_id: int | None = None, run_id: int | None = None
) -> None:
    """Record that a supervisor thread died, once per thread, error type and site."""
    traceback.print_exception(exc, file=sys.stderr)
    # A request handler's name is the same for every request; the task names the rest.
    key = (name, type(exc).__name__, _site(exc))
    if key in _REPORTED_DEATHS or len(_REPORTED_DEATHS) >= MAX_REPORTED_DEATHS:
        return
    _REPORTED_DEATHS.add(key)
    with contextlib.suppress(Exception):  # the record is best effort; the log has it
        store.append_event(
            init_db(),
            kind="error",
            payload={
                "thread": name,
                "error": repr(exc),
                "site": key[2],
                "task_id": task_id,
                "summary": f"supervisor thread {name} died: {exc!r}",
            },
            run_id=run_id,
            task_id=task_id,
        )
