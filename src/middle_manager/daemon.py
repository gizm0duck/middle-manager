"""Run a long-lived `mm` process detached from the harness that started it.

On 2026-09-09 the harness killed the supervisor and `mm watch` under memory
pressure, orphaning three live workers; six resumes were needed in that window,
three for that one event, and `mm watch` went the same way twice more the next
day until it was relaunched under `nohup` (issue #80). A harness-tracked
background task is the first thing the harness reclaims. So the supervisor and
the watch can be started *detached*: a double fork with ``setsid`` puts the
process in its own session with no controlling terminal and no parent the
harness tracks, stdio goes to a log under ``.mm/run/``, and the pid is written
where ``mm supervisor status`` and ``mm watch --stop`` can find it.

The parent does not return until the child says it is ready (or has refused),
so ``mm supervisor start`` printing a pid means a supervisor that has already
taken the owner lock and bound its socket.

A pid file is never trusted on its own (:func:`recorded`): a crash or a reboot
leaves it behind, and by then its pid may belong to anything. On 2026-12-04 a
stale ``run/watch.pid`` naming an unrelated process made `mm status` report that
process as the heartbeat and `mm watch --stop` kill it.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import select
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from middle_manager.paths import run_dir


class DetachError(Exception):
    """The detached process refused or never reported ready; nothing is running."""


def log_path(name: str) -> Path:
    return run_dir() / f"{name}.log"


def pid_path(name: str) -> Path:
    return run_dir() / f"{name}.pid"


def detach(
    name: str,
    body: Callable[[Callable[[str], None]], None],
    *,
    ready_timeout: float = 15.0,
) -> tuple[int, Path]:
    """Fork ``body`` into a detached process; return its pid and log once it reports ready.

    ``body`` receives a ``ready`` callable and must call it once — with ``"ok"``
    when it is serving, or with ``"refused: <why>"`` (then return or raise) when
    it cannot — before doing anything long-lived. The grandchild's stdout and
    stderr are appended to ``<MM_HOME>/run/<name>.log``; its pid is written to
    ``<MM_HOME>/run/<name>.pid``.
    """
    run_dir().mkdir(parents=True, exist_ok=True)
    log = log_path(name)
    read_end, write_end = os.pipe()
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        # Child: leave the session the harness tracks, then fork again so the
        # process that serves can never reacquire a controlling terminal.
        os.close(read_end)
        os.setsid()
        if os.fork() > 0:
            os._exit(0)
        _redirect_stdio(log)
        owns_pid_file = False
        pipe = _ReadyPipe(write_end)
        try:

            def ready(message: str) -> None:
                nonlocal owns_pid_file
                if message.startswith("ok"):
                    # Only a process that is actually serving claims the pid
                    # file; one that was refused must not touch the owner's.
                    write_pid_file(name)
                    owns_pid_file = True
                pipe.say(message)

            body(ready)
        except BaseException as exc:  # noqa: BLE001 - the parent or the log gets the reason
            if pipe.is_open:
                pipe.say(f"refused: {exc}")
            else:
                # Serving had begun, so nobody reads the pipe any more; the reason
                # goes to the log, the one place that outlives this process.
                import traceback

                with contextlib.suppress(Exception):
                    print(f"{name} stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
                    traceback.print_exc()
                    sys.stderr.flush()
            _release_pid_file(name, owns_pid_file)
            os._exit(1)
        pipe.close()
        _release_pid_file(name, owns_pid_file)
        os._exit(0)

    # Parent: reap the intermediate child, then wait for the grandchild's word.
    os.close(write_end)
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, 0)
    message = _read_line(read_end, ready_timeout)
    os.close(read_end)
    if message is None:
        raise DetachError(f"{name} did not report ready within {ready_timeout:.0f}s; see {log}")
    if not message.startswith("ok"):
        raise DetachError(message)
    started = _read_pid(name)
    if started is None:
        raise DetachError(f"{name} reported ready but wrote no pid file; see {log}")
    return started, log


class _ReadyPipe:
    """The child's end of the ready pipe, written at most once and never after it is closed.

    A closed descriptor's number is handed to the next file the process opens. On
    2026-12-04 a detached supervisor whose serve loop raised after it had reported
    ready wrote "refused: ..." to the number `ready` had closed, which by then was
    the state database's: its header was overwritten and every task's state was
    lost. So the number is forgotten the moment it is closed, and :meth:`say` and
    :meth:`close` do nothing once it is.
    """

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    @property
    def is_open(self) -> bool:
        return self._fd is not None

    def say(self, message: str) -> None:
        """Write one line for the parent, then close: the parent reads only the first."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            with contextlib.suppress(OSError):
                os.write(fd, f"{message}\n".encode())
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _release_pid_file(name: str, owned: bool) -> None:
    if not owned or _read_pid(name) != os.getpid():
        return
    with contextlib.suppress(OSError):
        pid_path(name).unlink()


def _redirect_stdio(log: Path) -> None:
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    sys.stdout = os.fdopen(1, "w", buffering=1)
    sys.stderr = os.fdopen(2, "w", buffering=1)


def _read_line(fd: int, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    buffer = b""
    while time.monotonic() < deadline:
        remaining = max(0.0, deadline - time.monotonic())
        readable, _, _ = select.select([fd], [], [], remaining)
        if not readable:
            break
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buffer += chunk
        if b"\n" in buffer:
            break
    line = buffer.split(b"\n", 1)[0].decode(errors="replace").strip()
    return line or None


#: The OS lock each process holds for its whole life, by pid-file name. The
#: kernel drops a lock when its holder exits, however it exits, so a free lock
#: proves the pid file beside it is stale. The listener (``watch-follow``) holds
#: no lock; its proof is the start time stored in its pid file.
LOCKS = {"supervisor": "supervisor.lock", "watch": "watch.lock"}

#: What each pid file's process is called in what mm prints.
LABELS = {"supervisor": "supervisor", "watch": "watch", "watch-follow": "listener"}

#: How long a start keeps asking for its owner lock before it refuses. A reader
#: (:func:`lock_held`) takes the lock for an instant to ask whether anyone holds
#: it; a start that asked once in that instant refused beside nobody.
OWNER_LOCK_START_SECONDS = 0.5


def take_owner_lock(fd: int) -> bool:
    """Take the owner lock on ``fd`` for a start; False only when an owner keeps it.

    Asked once, then again every ``time_budget.LOCK_POLL_SECONDS`` (50 ms) for
    :data:`OWNER_LOCK_START_SECONDS`, so a reader's instant passes and a real owner,
    which holds the lock for its whole life, is still refused.
    """
    from middle_manager import time_budget

    try:
        return time_budget.flock_within(fd, OWNER_LOCK_START_SECONDS)
    except OSError:
        return False


def _read_record(name: str) -> tuple[int | None, str | None]:
    """The pid a pid file names, and the start time stored beside it (None if none was)."""
    try:
        lines = pid_path(name).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, None
    if not lines:
        return None, None
    try:
        pid = int(lines[0].strip() or 0) or None
    except ValueError:
        return None, None
    started = lines[1].strip() if len(lines) > 1 else ""
    return pid, started or None


def _read_pid(name: str) -> int | None:
    return _read_record(name)[0]


def write_pid_file(name: str, pid: int | None = None) -> None:
    """Record ``pid`` (this process by default) and its start time, the proof read later.

    The first line is the pid, the second its start time as ``ps`` prints it. A
    pid alone proves nothing once its process is gone: a crash or a reboot leaves
    the file behind, and the pid is reused by whatever starts next.
    """
    from middle_manager.supervisor import procs

    pid = pid or os.getpid()
    started = procs.process_started(pid) or ""
    path = pid_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(f"{pid}\n{started}\n", encoding="utf-8")
    tmp.replace(path)


@dataclass(frozen=True)
class PidRecord:
    """A pid file, checked: a proven pid, a stale one that was removed, or neither.

    ``pid`` is set only when the live process is proven to be the one the file
    recorded. ``stale`` is a pid the file named that is provably not it; the file
    was removed and nothing was signalled. ``unproven`` is a live pid that could
    not be compared: it is neither signalled, nor reported as running or as not
    running, nor removed. ``older`` says why: the file is from before start times
    were kept, so the process may be the one older code started, which held no
    lock (the watch and the listener) or wrote only its pid.
    """

    name: str
    pid: int | None = None
    stale: int | None = None
    unproven: int | None = None
    started: str | None = None
    older: bool = False
    #: The command line ``ps`` read for an ``unproven`` pid, None when it could not.
    command: str | None = None

    @property
    def label(self) -> str:
        return LABELS.get(self.name, self.name)

    def note(self) -> str | None:
        """One sentence about a pid that was not acted on, or None when there was none."""
        where = f"run/{self.name}.pid"
        if self.stale is not None:
            return (
                f"removed a stale {where}: pid {self.stale} is not the {self.label}, "
                "so nothing was signalled"
            )
        if self.unproven is None:
            return None
        pid = self.unproven
        # What runs on the pid, so the reader can decide without running `ps`.
        seen = (
            f"pid {pid} is running: {self.command}"
            if self.command
            else f"its command line could not be read; check it with `ps -p {pid}`"
        )
        ours = is_watch_command(self.command)
        if self.older and self.name == "watch":
            if ours:
                advice = (
                    f"it looks like `mm watch`: `mm watch --stop --pid {pid}` stops it, "
                    "then start the new one"
                )
            else:
                advice = (
                    f"if it is not `mm watch`, `mm watch --stop --not-the-watch {pid}` "
                    "clears the file"
                    if not self.command
                    else f"that is not a Middle Manager watch: "
                    f"`mm watch --stop --not-the-watch {pid}` clears the file"
                )
            return (
                f"a heartbeat from older code may be running as pid {pid} ({seen}); {advice}. "
                "Nothing was signalled or removed"
            )
        if self.older and self.name == "watch-follow":
            if ours:
                advice = (
                    "it looks like `mm watch --follow`: end it (its harness task) and arm "
                    "the new one"
                )
            else:
                advice = (
                    f"if it is not a listener, `mm watch --follow --not-the-listener {pid}` "
                    "arms the new one"
                )
            return (
                f"a listener from older code may be running as pid {pid} ({seen}); {advice}. "
                "Nothing was signalled or removed"
            )
        if self.older:
            return (
                f"a {self.label} from older code may be running as pid {pid} ({seen}). "
                "Nothing was signalled or removed"
            )
        return (
            f"pid {pid} in {where} could not be proven to be the {self.label} ({seen}), "
            "so nothing was signalled"
        )


def command_of(pid: int) -> str | None:
    """The command line of process ``pid`` as ``ps`` prints it; None when it cannot be read."""
    import subprocess

    try:
        proc = subprocess.run(
            ["ps", "-o", "command=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    command = " ".join(proc.stdout.split())
    return command or None


def is_watch_command(command: str | None) -> bool:
    """Is this command line a Middle Manager watch (`mm watch`, `python -m middle_manager watch`)?

    A pid file's word is not enough to signal the pid it names, and neither is the
    caller's: the caller is often a manager session following printed advice. The
    process itself has to say it is a watch.
    """
    if not command:
        return False
    tokens = command.split()
    launcher = "middle_manager" in command or any(os.path.basename(t) == "mm" for t in tokens)
    return launcher and "watch" in tokens


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lock_path(name: str) -> Path | None:
    """The lock the process recorded under ``name`` holds, or None if it holds none."""
    lock = LOCKS.get(name)
    return None if lock is None else run_dir() / lock


def _lock_owner(lock: Path) -> int | None:
    """The pid the lock's holder wrote inside it once it held the lock."""
    try:
        return int(lock.read_text(encoding="utf-8").strip() or 0) or None
    except (OSError, ValueError):
        return None


def lock_held(lock: Path) -> bool:
    """Does a live process hold ``lock``? Asked of the kernel, never of a pid file.

    The lock is taken only for the moment of the question and nothing is written
    to it; a process starting in that moment asks again (:func:`take_owner_lock`).
    """
    return not _if_lock_free(lock, lambda: None)


def _if_lock_free(lock: Path, then: Callable[[], None], *, missing_is_free: bool = True) -> bool:
    """Run ``then`` while holding ``lock`` if nobody else holds it; say whether it was free.

    A missing lock file means nobody holds the lock. It does not mean nothing runs:
    older code ran the watch with no lock at all, so a pid file is never judged
    stale by a missing lock (``missing_is_free=False``).
    """
    try:
        fd = os.open(str(lock), os.O_RDONLY)
    except FileNotFoundError:
        if not missing_is_free:
            return False
        then()
        return True
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        then()
        return True
    finally:
        os.close(fd)  # closing drops the flock


def _remove_if_names(name: str, pid: int) -> None:
    """Remove the pid file, unless it has meanwhile been rewritten for another pid."""
    if _read_pid(name) == pid:
        with contextlib.suppress(OSError):
            pid_path(name).unlink()


def recorded(name: str) -> PidRecord:
    """Check ``<MM_HOME>/run/<name>.pid``: which pid, if any, is proven to be ours.

    A dead pid is stale. A file from before start times were kept, naming a live
    process, is proven only when its lock (the supervisor's, the watch's) is held
    and names that pid inside; otherwise it is ``unproven`` and ``older``: the
    code that wrote it may have held no lock at all (the old watch held none), so
    neither a free nor a missing lock says it has stopped. A file with a start
    time is stale when its lock exists and is free (the code that writes start
    times always holds it); then the stored start time must match the live
    process's. A stale file is removed (while holding its lock, where there is
    one, so a starting owner's fresh file is never the one removed). Nothing is
    ever signalled here.
    """
    from middle_manager.supervisor import procs

    pid, started = _read_record(name)
    if pid is None:
        return PidRecord(name)
    if pid == os.getpid():
        return PidRecord(name, pid=pid, started=started)
    lock = lock_path(name)
    if not _alive(pid):
        _remove_if_names(name, pid)
        return PidRecord(name, stale=pid)
    if started is None:
        if lock is not None and lock_held(lock) and _lock_owner(lock) == pid:
            return PidRecord(name, pid=pid)
        return PidRecord(name, unproven=pid, older=True, command=command_of(pid))
    if lock is not None and _if_lock_free(
        lock, lambda: _remove_if_names(name, pid), missing_is_free=False
    ):
        return PidRecord(name, stale=pid)
    current = procs.process_started(pid)
    if current is None:
        return PidRecord(name, unproven=pid, command=command_of(pid))
    if current != started:
        _remove_if_names(name, pid)
        return PidRecord(name, stale=pid)
    return PidRecord(name, pid=pid, started=started)


def settle_checked(
    name: str, pid: int, *, stop_it: bool, grace: float = 5.0
) -> tuple[str, str | None]:
    """Act on a pid the caller says it checked, when the file names it and nothing proves it.

    Returns ``(outcome, command)``: ``done``; ``not_named`` (the file does not name
    ``pid`` as live and unproven); ``not_a_watch`` or ``unreadable`` (``stop_it``
    only). Nothing is done for any outcome but ``done``.

    ``stop_it``: the caller says it is the process the file says (an older
    heartbeat). The caller's word is not enough to signal it: the caller is often a
    manager session following printed advice. So the process's own command line
    must show it is a Middle Manager watch (:func:`is_watch_command`); only then is
    it asked to stop (SIGKILL after ``grace``, only while it is still the same
    process) and the file removed. Without ``stop_it`` the caller says it is not,
    so only the file is removed and nothing is signalled.
    """
    from middle_manager.supervisor import procs

    if recorded(name).unproven != pid:
        return "not_named", None
    command = command_of(pid)
    if stop_it:
        if command is None:
            return "unreadable", None
        if not is_watch_command(command):
            return "not_a_watch", command
        started = procs.process_started(pid)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.05)
        if _alive(pid) and started is not None and procs.process_started(pid) == started:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
    _remove_if_names(name, pid)
    return "done", command


def running_pid(name: str) -> int | None:
    """The process's pid when it is proven to be the one its pid file recorded, else None."""
    return recorded(name).pid


def stop(name: str, *, grace: float = 5.0) -> PidRecord:
    """Ask the recorded process to stop, only if its pid is proven ours; say what was found.

    A pid :func:`recorded` cannot prove is never signalled: a crash or a reboot
    leaves a pid file behind, and its pid may by now be anyone's.
    """
    from middle_manager.supervisor import procs

    found = recorded(name)
    pid = found.pid
    if pid is None:
        return found
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.05)
    # Escalate only against the same process: its start time must still match.
    if _alive(pid) and (found.started is None or procs.process_started(pid) == found.started):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    _remove_if_names(name, pid)
    return found
