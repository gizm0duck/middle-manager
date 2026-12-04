"""Whether the process a runner row names is still the worker that row started.

A runner row keeps the worker's pid after the supervisor that started it is
gone. Pids are reused: by the time a later supervisor reads the row, the pid
may belong to anything, and "alive and leads its own process group" is true of
plenty of processes that are not workers. So the row also keeps the process's
start time, read at launch, and nothing is signalled through a row unless the
process on that pid still has the start time the row recorded.
"""

from __future__ import annotations

import os
import subprocess

#: What :func:`identity` says about the process a row names.
GONE = "gone"
WORKER = "worker"
STRANGER = "stranger"


def process_started(pid: int | None) -> str | None:
    """When process ``pid`` started, as ``ps`` prints it; None when it cannot be read.

    Second resolution is enough: for a pid to be reused by a process started in
    the same second as the worker, the worker would have to die and the pid
    space wrap within that second.
    """
    if not pid:
        return None
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    started = " ".join(proc.stdout.split())
    return started or None


def leads_group(pid: int | None) -> bool:
    """True while ``pid`` is alive and leads its own process group (as a worker does)."""
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        return os.getpgid(int(pid)) == int(pid)
    except (ProcessLookupError, PermissionError):
        return False


def identity(pid: int | None, recorded_start: str | None) -> str:
    """``gone``, ``worker`` (provably the process the row started) or ``stranger``.

    A row with no recorded start time (written before start times were kept)
    proves nothing, so a live process on its pid is a stranger too.
    """
    if not leads_group(pid):
        return GONE
    if recorded_start and process_started(pid) == recorded_start:
        return WORKER
    return STRANGER


def row_identity(row) -> str:
    """:func:`identity` for a runner row (``sqlite3.Row`` or dict)."""
    keys = row.keys()
    return identity(row["pid"], row["pid_started"] if "pid_started" in keys else None)
