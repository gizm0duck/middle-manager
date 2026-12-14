"""Run a command with a time limit in a process group of its own, and stop it cleanly.

``subprocess.run(timeout=...)`` ends a command that runs past its limit with
SIGKILL, which no process can clean up after. git removes its ``index.lock``,
``shallow.lock`` and ref locks when it gets SIGTERM; after SIGKILL they stay, and
every later git command in that repository fails until a person removes them. The
helpers git starts (ssh, ``git-remote-https``, ``upload-pack`` on a local forge)
were never signalled at all, so they could outlive the cut.

Here the command starts in a session (and so a process group) of its own, which
its helpers join. At its limit the whole group gets SIGTERM, then
:data:`TERM_GRACE_SECONDS` to end, then SIGKILL for whatever is left; its output is
then waited for at most :data:`OUTPUT_SECONDS`, because a process outside the group
can still hold the pipes. A wait interrupted any other way (Ctrl-C, ``SystemExit``,
any exception) stops the group the same way before it re-raises: in a session of
its own the command no longer gets the terminal's Ctrl-C.

A command in a session of its own has no controlling terminal, so it can never sit
stopped on a prompt: :func:`run` gives it no terminal on stdin and
``GIT_TERMINAL_PROMPT=0`` unless the caller set it. A command a person runs in the
foreground and may answer (the first clone ``mm repo add`` makes, ``mm receipt``)
does not come here.

In a session of its own, a command no longer ends with the process that started it:
a supervisor that stopped left its git running with nobody enforcing the limit. So
each command here is :func:`tracked` while it runs, and :func:`stop_running` (the
supervisor's drain) stops the groups still running, the same way a cut does. A
command it stopped comes back from :func:`run` as a :class:`StoppedProcess`, so the
caller can say the supervisor stopped it. The drain's last sweep also closes the
door (``stop_running(last=True)``): a thread still alive after it starts nothing
here, and its command answers as a cut (:class:`NotStarted`), so none can outlive
the supervisor. A supervisor that starts opens it again (:func:`reopen`).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence

#: How long a cut group has, after SIGTERM, before SIGKILL. git's own cleanup on
#: SIGTERM (removing its lock and temp files) takes milliseconds, and ssh and
#: ``git-remote-https`` exit at once; a pre-push hook's test runner may need a moment
#: to stop its own children. Five seconds covers those and adds little to a limit
#: of 30 s or more: a cut that cleans up quickly ends as soon as the group is gone.
TERM_GRACE_SECONDS = 5.0

#: How long a stopped command's output is waited for. What still holds it then is
#: outside the group (a process that left it with ``setsid``), so the pipes are
#: closed and the caller goes on.
OUTPUT_SECONDS = 2.0

_POLL_SECONDS = 0.05


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    """Send ``sig`` to ``proc``'s group; to ``proc`` alone when the group cannot be signalled."""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        with contextlib.suppress(OSError):
            proc.send_signal(sig)


def group_alive(pgid: int) -> bool:
    """Whether any process is still in group ``pgid``."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop(proc: subprocess.Popen) -> tuple[str | bytes | None, str | bytes | None, bool]:
    """End ``proc``'s group: SIGTERM, up to :data:`TERM_GRACE_SECONDS`, then SIGKILL.

    ``proc`` must have been started with ``start_new_session=True``. Returns its
    ``(stdout, stderr, held)``: ``held`` is True when something outside the group
    still held the output :data:`OUTPUT_SECONDS` after the group ended, in which
    case the pipes are closed and the output is ``None``.
    """
    _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + TERM_GRACE_SECONDS
    result: tuple | None = None
    while True:
        if result is None:
            # Read the pipes while the group ends, so a process writing as it dies
            # never blocks on a full pipe.
            try:
                result = proc.communicate(timeout=_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                pass
            except (OSError, ValueError):
                result = (None, None)
        else:
            time.sleep(_POLL_SECONDS)
        proc.poll()  # reap the leader, so a group of helpers alone is seen as such
        if not group_alive(proc.pid):
            break
        if time.monotonic() >= deadline:
            _signal_group(proc, signal.SIGKILL)
            break
    if result is not None:
        return result[0], result[1], False
    try:
        out, err = proc.communicate(timeout=OUTPUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=OUTPUT_SECONDS)
        return None, None, isinstance(exc, subprocess.TimeoutExpired)
    return out, err, False


#: The commands started here, in groups of their own, whose callers still wait on them,
#: by the identity of their ``Popen``.
_RUNNING: dict[int, tuple[subprocess.Popen, str, str | None]] = {}
_RUNNING_LOCK = threading.Lock()

#: Of :data:`_RUNNING`, the commands :func:`stop_running` signalled.
_STOPPED: set[int] = set()

#: Set by the drain's last sweep (``stop_running(last=True)``): nothing starts here
#: any more. Read and written under :data:`_RUNNING_LOCK`.
_CLOSED = False


class NotStarted(subprocess.TimeoutExpired):
    """The supervisor's stop has swept, so the command was not run: a cut, read as one.

    A :class:`subprocess.TimeoutExpired`, so every caller that already takes a cut
    as "unknown" takes this the same way. A command started in the same instant as
    the sweep is stopped at once (SIGTERM, the grace, SIGKILL) and answers the same.
    """

    def __init__(self, cmd: object) -> None:
        super().__init__(cmd, 0)

    def __str__(self) -> str:
        return "not started: the supervisor has stopped"


class StoppedProcess(subprocess.CompletedProcess):
    """A command :func:`stop_running` ended before it finished: the supervisor stopped it."""


def closed() -> bool:
    """Whether the drain's last sweep has run, so nothing starts here any more."""
    with _RUNNING_LOCK:
        return _CLOSED


def reopen() -> None:
    """Let commands start again: a supervisor is starting (tests run several in one process)."""
    global _CLOSED
    with _RUNNING_LOCK:
        _CLOSED = False


#: How much of a command :func:`stop_running` names.
_NAMED_CHARS = 160


@contextlib.contextmanager
def tracked(
    proc: subprocess.Popen, argv: Sequence[str], cwd: str | os.PathLike | None
) -> Iterator[None]:
    """Count ``proc`` (started in a session of its own) as running until the block ends.

    Once the drain's last sweep has run (:func:`closed`), ``proc`` started too late
    for it: it is stopped here and :class:`NotStarted` is raised, so it cannot
    outlive the supervisor.
    """
    named = " ".join(str(a) for a in argv)
    if len(named) > _NAMED_CHARS:
        named = named[: _NAMED_CHARS - 3] + "..."
    with _RUNNING_LOCK:
        late = _CLOSED
        if not late:
            _RUNNING[id(proc)] = (proc, named, None if cwd is None else os.fspath(cwd))
    if late:
        stop(proc)
        raise NotStarted(list(argv))
    try:
        yield
    finally:
        with _RUNNING_LOCK:
            _RUNNING.pop(id(proc), None)
            _STOPPED.discard(id(proc))


def stopped_here(proc: subprocess.Popen) -> bool:
    """Whether :func:`stop_running` signalled ``proc`` (inside its :func:`tracked` block)."""
    with _RUNNING_LOCK:
        return id(proc) in _STOPPED


def stop_running(*, last: bool = False) -> list[dict[str, object]]:
    """Stop every group started here that is still running: SIGTERM, the grace, SIGKILL.

    For a process that is about to exit (the supervisor's drain): a command in a
    session of its own would outlive it, running on with nobody enforcing its limit.
    Each group gets SIGTERM, all of them :data:`TERM_GRACE_SECONDS` together to end,
    then SIGKILL for whatever is left. The waiting caller sees its command end as
    any command ended by a signal does, and :func:`run` returns it as a
    :class:`StoppedProcess`. Returns what was stopped: the command, its folder, its
    pid and whether it needed SIGKILL.

    ``last`` (the drain's final sweep) also closes the door, in the same step as it
    looks: a command started after it is never run (:class:`NotStarted`).
    """
    global _CLOSED
    with _RUNNING_LOCK:
        if last:
            _CLOSED = True
        running = list(_RUNNING.values())
    alive = [entry for entry in running if group_alive(entry[0].pid)]
    with _RUNNING_LOCK:
        # Only those still counted: one whose block has ended is no longer waited on.
        _STOPPED.update(id(proc) for proc, _named, _cwd in alive if id(proc) in _RUNNING)
    for proc, _named, _cwd in alive:
        _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + TERM_GRACE_SECONDS
    while time.monotonic() < deadline and any(group_alive(p.pid) for p, _n, _c in alive):
        time.sleep(_POLL_SECONDS)
    stopped: list[dict[str, object]] = []
    for proc, named, cwd in alive:
        killed = group_alive(proc.pid)
        if killed:
            _signal_group(proc, signal.SIGKILL)
        stopped.append({"command": named, "cwd": cwd, "pid": proc.pid, "killed": killed})
    return stopped


#: Told of each command :func:`run` starts and ends, while one is set (:func:`progress`):
#: ``(argv, timeout)`` as it starts, ``(None, None)`` once it has ended. The heartbeat
#: sets it, so its tick record carries the limit of the call it waits on (watch.py).
_PROGRESS: Callable[[Sequence[str] | None, float | None], None] | None = None


@contextlib.contextmanager
def progress(hook: Callable[[Sequence[str] | None, float | None], None]) -> Iterator[None]:
    """Tell ``hook`` of every command :func:`run` starts and ends inside the block."""
    global _PROGRESS
    before, _PROGRESS = _PROGRESS, hook
    try:
        yield
    finally:
        _PROGRESS = before


@contextlib.contextmanager
def marked(argv: Sequence[str], timeout: float) -> Iterator[None]:
    """Tell the :func:`progress` hook, if any, that ``argv`` runs under ``timeout`` now.

    A hook that fails is ignored: telling never stops a command.
    """
    hook = _PROGRESS
    if hook is not None:
        with contextlib.suppress(Exception):
            hook(list(argv), float(timeout))
    try:
        yield
    finally:
        if hook is not None:
            with contextlib.suppress(Exception):
                hook(None, None)


def no_prompt_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """``env`` (or this process's) with ``GIT_TERMINAL_PROMPT=0`` unless it sets it."""
    out = dict(os.environ if env is None else env)
    out.setdefault("GIT_TERMINAL_PROMPT", "0")
    return out


def run(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: str | os.PathLike | None = None,
    env: Mapping[str, str] | None = None,
    input: str | bytes | None = None,
    text: bool = True,
    errors: str | None = None,
    capture_output: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """``subprocess.run`` in a session of its own, stopped by :func:`stop` at ``timeout``.

    Cut at ``timeout``, it raises ``TimeoutExpired`` as ``subprocess.run`` does, once
    the group has ended. Any other exception during the wait (``KeyboardInterrupt``
    included) stops the group the same way and is re-raised. A command the
    supervisor's stop ended comes back as a :class:`StoppedProcess` (``check``
    raises for it as for any failure); one asked for after the stop's last sweep is
    not run, and raises :class:`NotStarted`, a cut.
    """
    if closed():
        raise NotStarted(list(argv))
    with marked(argv, timeout):
        return _run(argv, timeout, cwd, env, input, text, errors, capture_output, check)


def _run(
    argv: Sequence[str],
    timeout: float,
    cwd: str | os.PathLike | None,
    env: Mapping[str, str] | None,
    input: str | bytes | None,
    text: bool,
    errors: str | None,
    capture_output: bool,
    check: bool,
) -> subprocess.CompletedProcess:
    """:func:`run`'s start and wait, once the start is told to the progress hook."""
    pipe = subprocess.PIPE if capture_output else None
    proc = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=no_prompt_env(env),
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=pipe,
        stderr=pipe,
        text=text,
        errors=errors,
        start_new_session=True,
    )
    try:
        with tracked(proc, argv, cwd):
            out, err = proc.communicate(input, timeout=timeout)
            stopped = proc.returncode != 0 and stopped_here(proc)
    except NotStarted:
        raise  # started as the last sweep ran: already stopped by tracked()
    except subprocess.TimeoutExpired:
        out, err, _held = stop(proc)
        raise subprocess.TimeoutExpired(proc.args, timeout, output=out, stderr=err) from None
    except BaseException:
        stop(proc)
        raise
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, out, err)
    done = StoppedProcess if stopped else subprocess.CompletedProcess
    return done(proc.args, proc.returncode, out, err)
