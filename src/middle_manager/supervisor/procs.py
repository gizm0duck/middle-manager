"""Whether the process a runner row names is still the worker that row started.

A runner row keeps the worker's pid after the supervisor that started it is
gone. Pids are reused: by the time a later supervisor reads the row, the pid
may belong to anything, and "alive and leads its own process group" is true of
plenty of processes that are not workers. So the row also keeps the process's
start time, read at launch, and nothing is signalled through a row unless the
process on that pid still has the start time the row recorded.

A live process that cannot be compared (the row kept no start time, as every
row from before start times were kept, or ``ps`` could not be read) is
``unknown``, not a stranger: it may well be the worker, so it is neither
signalled nor run beside, and its row is kept until a person has checked it.
"""

from __future__ import annotations

import os
import subprocess

#: What :func:`identity` says about the process a row names.
GONE = "gone"
WORKER = "worker"
STRANGER = "stranger"
UNKNOWN = "unknown"


def how_to_check(pid: int | None) -> str:
    """What a person does about a live pid that could not be proven, in one sentence."""
    return (
        f"check it with `ps -p {pid}`: if it is the worker, kill it and run the command "
        f"again; if it is not, run the command again with --not-the-worker {pid}"
    )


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
            # UTC: a time-zone change, or a supervisor started from a shell with
            # another TZ, must not change how the same start time reads.
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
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
    """What the live process on ``pid`` is, compared with the start time a row recorded.

    ``gone``: no such process leads a group. ``worker``: both start times read
    and match. ``stranger``: both read and differ. ``unknown``: alive, but the
    row recorded no start time or ``ps`` could not read the current one.
    """
    if not leads_group(pid):
        return GONE
    if not recorded_start:
        return UNKNOWN
    current = process_started(pid)
    if current is None:
        return UNKNOWN
    return WORKER if current == recorded_start else STRANGER


def row_identity(row) -> str:
    """:func:`identity` for a runner row (``sqlite3.Row`` or dict)."""
    keys = row.keys()
    return identity(row["pid"], row["pid_started"] if "pid_started" in keys else None)


_THIS_PROCESS: tuple[int, str | None] | None = None


def this_process() -> tuple[int, str | None]:
    """This process's pid and start time: how a row names the supervisor that owns it.

    Read once per process (a forked child reads its own).
    """
    global _THIS_PROCESS
    pid = os.getpid()
    if _THIS_PROCESS is None or _THIS_PROCESS[0] != pid:
        _THIS_PROCESS = (pid, process_started(pid))
    return _THIS_PROCESS


def still_running(pid: int | None, recorded_start: str | None) -> bool:
    """True while the process a row named as its owner is still that process.

    A row that names no owner has none to find. A live pid whose start time
    cannot be compared (none recorded, or ``ps`` unreadable) is believed: the
    row's own staleness bound still applies to it.
    """
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OverflowError, ValueError):
        return False
    if not recorded_start:
        return True
    current = process_started(pid)
    return current is None or current == recorded_start
