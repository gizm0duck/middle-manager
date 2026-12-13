"""Per-task runner guardian.

Owns exactly one worker subprocess: spawns it in its own process group, streams
its normalized event stream to the spool and SQLite, and records a fail-closed
result. It never infers success from a missing process — a worker that exits
without a result event is a failure to be reconciled, not a silent success.
"""

from __future__ import annotations

import codecs
import collections
import contextlib
import os
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from middle_manager import git_door, worker_process, worker_push
from middle_manager.providers.base import ProviderAdapter, TaskSpec, WorkerResult
from middle_manager.state import init_db, store
from middle_manager.supervisor import autocommit, procs
from middle_manager.supervisor.autocommit import GIT_TIMEOUT_SECONDS
from middle_manager.supervisor.spool import EventSpool
from middle_manager.supervisor.threads import guarded_thread


def _git(args: list[str], cwd: str) -> str:
    try:
        proc = git_door.run([*args], cwd=cwd, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


@dataclass
class Finalized:
    """The outcome of the end-of-task auto-commit."""

    head_sha: str | None = None
    committed: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    #: Paths git refused to stage or commit (a hook, a signing rule, a locked
    #: index), with git's own words in ``error``. They are not committed.
    refused: list[str] = field(default_factory=list)
    error: str = ""
    #: New files held back because they look like secrets or are over the size
    #: cap, each with the reason. Also in ``excluded``; never a refusal.
    held: dict[str, str] = field(default_factory=dict)
    #: Set when the worktree is not a repository of its own (``git_door.prove``),
    #: or git could not list what it holds (:class:`autocommit.Unreadable`): nothing
    #: was staged or committed, and this says where and what was found.
    refusal: str = ""

    def held_sentence(self) -> str:
        """The end-of-turn line's one sentence about them; empty when there are none."""
        if not self.held:
            return ""
        from middle_manager import file_gate

        return (
            f" Held back from the commit as secret-shaped or oversized, still in the "
            f"worktree: {file_gate.describe(self.held)}."
        )


def _finalize_worktree(spec: TaskSpec, summary: str) -> Finalized:
    """Ensure completed work is committed; report what was staged and what was not.

    Workers may or may not commit. The manager owns the reviewable commit, so a
    completed task with a dirty worktree is committed here with a generated
    message — but only for the paths that belong on the branch. The task's
    evidence directory, where a worker writes receipts for the review, is held back (see
    ``supervisor.autocommit``); they stay in the worktree and are named in the
    task's event, never silently swept into the commit.
    """
    if not spec.worktree_path:
        return Finalized()
    # A worktree that lost its .git would stage and commit into the repository
    # above it. Nothing runs; the turn records that nothing was committed, and why.
    try:
        git_door.prove(spec.worktree_path, ["commit"])
    except git_door.GitWriteRefused as exc:
        return Finalized(error=str(exc), refusal=str(exc))
    from middle_manager import file_gate

    try:
        # Secret-shaped and oversized new files are held back, never refused: the
        # rest of the work is committed and the file is named.
        held = autocommit.gated_files(
            spec.worktree_path, file_gate.rules_for(extra_names=spec.secret_names)
        )
        committed, excluded = autocommit.stage(
            spec.worktree_path, evidence_dir=spec.evidence_dir, also_hold=held
        )
    except autocommit.StageError as exc:
        head = _git(["rev-parse", "HEAD"], cwd=spec.worktree_path)
        return Finalized(
            head_sha=head or None,
            excluded=exc.excluded,
            refused=exc.staged,
            error=exc.error,
        )
    except autocommit.Unreadable as exc:
        # Not knowing which files are new is not "none": the secret-file gate would
        # check nothing. Nothing is committed, nor pushed, and the turn says why.
        head = _git(["rev-parse", "HEAD"], cwd=spec.worktree_path)
        why = f"the auto-commit could not run: {exc}"
        return Finalized(head_sha=head or None, error=why, refusal=why)
    except OSError as exc:
        # Anything else that stops the staging is a refused safety commit too:
        # the turn stops with the reason instead of escaping the runner.
        head = _git(["rev-parse", "HEAD"], cwd=spec.worktree_path)
        return Finalized(
            head_sha=head or None,
            refused=autocommit.changed_paths(spec.worktree_path),
            error=f"the auto-commit could not run: {exc}",
        )
    refused: list[str] = []
    error = ""
    if committed:
        try:
            proc = git_door.run(
                [
                    "-c",
                    "user.name=Middle Manager",
                    "-c",
                    "user.email=manager@mm.local",  # hygiene: allow
                    "commit",
                    "-qm",
                    f"task {spec.task_id}: {summary or spec.title}",
                ],
                cwd=spec.worktree_path,
                timeout=GIT_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            # A commit hook that never returns must not hold the turn open for good.
            proc = subprocess.CompletedProcess(
                [], 124, "", f"git commit did not finish in {GIT_TIMEOUT_SECONDS} s"
            )
        if proc.returncode != 0:
            lines = [
                line for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()
            ]
            error = "\n".join(lines[-20:]) or f"git commit exited {proc.returncode}"
            committed, refused = [], committed
    head = _git(["rev-parse", "HEAD"], cwd=spec.worktree_path)
    return Finalized(
        head_sha=head or None,
        committed=committed,
        excluded=excluded,
        refused=refused,
        error=error,
        held={path: reason for path, reason in held.items() if path in excluded},
    )


_TERMINAL_STATUS = {"completed": "worker_done", "blocked": "blocked", "failed": "failed"}


#: What :func:`worker_env` sets that makes a process act as a worker: ``mm`` refuses
#: manager commands under the first two, and git refuses every push under the
#: last. A process that is not a worker, but was started by one (this repository's
#: suite, run by a worker), drops them.
WORKER_ENV_KEYS = (worker_process.ENV, worker_process.TASK_ENV, "GIT_CONFIG_GLOBAL")


def worker_env(
    base: dict[str, str] | None = None,
    *,
    task_values: dict[str, str] | None = None,
    task_id: int | None = None,
    worktree: str | None = None,
    launch: bool = False,
) -> dict[str, str]:
    """Environment for a worker process: it can call ``mm``, and it can install things.

    ``mm`` resolves ``.mm`` from the cwd unless ``MM_HOME`` is set, and a worker's cwd
    is its leased worktree — so pin ``MM_HOME`` to this instance and put the repo's
    ``bin/`` first on PATH. That is what makes ``mm progress`` work for workers.

    Both directories are created here rather than assumed. Three workers in the
    2026-08-31 window lost roughly ten minutes each before touching the task:
    ``uv``'s default cache was not writable from a Codex sandbox, and writing
    progress needed a sandbox escalation. A cache under ``.mm`` is inside the
    sandbox's writable root, and it is shared rather than per-task on purpose —
    the cost being paid was re-downloading the same wheels for every dispatch, so
    a cold cache per task would give back nothing.

    Its git reads a configuration of its own that refuses every push
    (:mod:`middle_manager.worker_push`); ``worktree`` names the slot whose remotes
    that configuration covers by URL. ``launch`` says this is a worker's launch,
    the only thing that writes a task's own file while its worker runs
    (:func:`worker_push.write_for`). Raises ``OSError`` when it cannot be written:
    a worker is never launched without it.
    """
    from middle_manager.manager.launch import repo_root
    from middle_manager.paths import mm_home, uv_cache_dir

    env = dict(base if base is not None else os.environ)
    # The manager's interpreter and database are never authority for a worker.
    # Remove them before applying the task's resolved values so a missing repo
    # setting cannot silently fall back to the manager shell.
    for inherited in ("VIRTUAL_ENV", "DATABASE_URL", "TEST_DATABASE_URL"):
        env.pop(inherited, None)
    home = mm_home()
    cache = uv_cache_dir()
    for directory in (home, cache):
        with contextlib.suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
    env["MM_HOME"] = str(home)
    env["UV_CACHE_DIR"] = str(cache)
    env.update(task_values or {})
    # Last, so no task value can clear it: a worker never acts as the user, and runs
    # only its own task's commands (see worker_process).
    env[worker_process.ENV] = "1"
    env.pop(worker_process.TASK_ENV, None)
    if task_id is not None:
        env[worker_process.TASK_ENV] = str(task_id)
    for cache_key in ("UV_CACHE_DIR", "RUFF_CACHE_DIR", "MYPY_CACHE_DIR"):
        configured = env.get(cache_key)
        if configured:
            with contextlib.suppress(OSError):
                Path(configured).mkdir(parents=True, exist_ok=True)
    bin_dir = os.path.join(repo_root(), "bin")
    env["PATH"] = os.pathsep.join([bin_dir, env.get("PATH", "")])
    # A worker's git never walks up into the manager's checkout. Its worktree (a
    # git-backend slot under <checkout>/.mm/worktree-pools included) has a .git of
    # its own, found before the walk reaches the checkout; a folder without one,
    # or a temp folder inside the checkout, is "not a git repository" instead of
    # the checkout itself. Appended last, so no task value can drop it.
    env["GIT_CEILING_DIRECTORIES"] = worker_git_ceiling(env.get("GIT_CEILING_DIRECTORIES"))
    # A worker does not push: its git reads a configuration that sends every push
    # URL to a helper that refuses it, and includes the user's own global files.
    # Set last, so no task value can point it elsewhere.
    env["GIT_CONFIG_GLOBAL"] = str(worker_push.write_for(env, task_id, worktree, launch=launch))
    # git's own repository variables (GIT_DIR, GIT_INDEX_FILE, ...; a supervisor
    # started from a git hook has them) would send a worker's git to the
    # repository they name, past its worktree and the ceiling. None reach it.
    return git_door.without_git_env(env)


def worker_git_ceiling(existing: str | None) -> str:
    """``existing`` ceiling directories with the manager's checkout appended."""
    from middle_manager.paths import checkout

    manager = git_door.on_disk(checkout())
    entries = [e for e in (existing or "").split(os.pathsep) if e]
    if manager not in entries:
        entries.append(manager)
    return os.pathsep.join(entries)


#: The statuses of a task whose launch is under way (dispatch, then resume).
_LAUNCHING = ("requested", "in_progress")

#: The task fact (`mm task env`) holding one task's own turn limit, set by
#: `mm dispatch --time-limit`; absent, the configured limit applies.
TURN_LIMIT_KEY = "turn_limit"

#: How long a worker over its turn limit has to stop after the interrupt before
#: its process group is killed: the same 20 seconds a supervisor stop gives.
TURN_LIMIT_GRACE_SECONDS = 20.0

#: How long the output may stay open after the worker's group was killed before
#: the runner stops waiting for it: then only a process outside the group can be
#: holding it (a server the worker started with `setsid` or `nohup`).
ABANDON_OUTPUT_SECONDS = 2.0

#: Runs first in a worker launched while SIGINT is ignored: puts SIGINT back to
#: its default, then becomes the worker (same pid, same process group).
_DEFAULT_SIGINT = (
    "import os,signal,sys;signal.signal(signal.SIGINT,signal.SIG_DFL);"
    "os.execvp(sys.argv[1],sys.argv[1:])"
)


def interruptible_argv(argv: list[str], env: dict[str, str]) -> list[str]:
    """``argv``, started so the worker can be interrupted whatever the supervisor ignores.

    Exec resets a signal the parent *handles* to its default, but keeps one it
    *ignores*. A supervisor started with SIGINT ignored (from a non-interactive
    shell's background job, say) passed that to every worker, so the interrupt
    a stop, a steer or a time limit sends did nothing and each worker died only
    at the kill 20 seconds later. Then the worker is started through a two-line
    Python step that resets SIGINT and execs it. ``-I -S`` keep that step from
    importing anything from the worktree it starts in. A program that is not on
    the worker's ``PATH`` still fails here, as it would without the step. A
    program named by a path is passed as it is: a relative one is the worktree's,
    where the step runs, not the supervisor's.
    """
    if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        return argv
    if argv and os.sep in argv[0]:
        program = argv[0]
    else:
        program = shutil.which(argv[0], path=env.get("PATH")) if argv else None
    if program is None:
        raise FileNotFoundError(f"no such worker program on PATH: {argv[0] if argv else ''!r}")
    return [sys.executable, "-I", "-S", "-c", _DEFAULT_SIGINT, program, *argv[1:]]


def turn_limit_for(conn, task_id: int) -> float | None:
    """Seconds this task's turns may run, or None for no limit (asked for by name).

    The task's own limit (`mm dispatch --time-limit`) wins; zero or nothing there
    means the configured one, and the configuration's own zero or nothing means
    4 hours. A stored value that no longer parses falls back the same way rather
    than leaving the turn unlimited.
    """
    from middle_manager import config

    configured = config.turn_limit_seconds()
    try:
        return config.parse_turn_limit(
            store.get_task_env(conn, task_id, TURN_LIMIT_KEY), default=configured
        )
    except config.ConfigError:
        return configured


#: The kinds of event that carry a worker's result, by provider: once one has been
#: read, the result decides how the turn ended, whatever the limit does after it.
RESULT_KINDS = frozenset({"result", "turn.completed"})

#: A git operation a worker can be cut in the middle of, by the file that marks it:
#: what it is called, and how the worker finishes or abandons it.
_OPERATIONS = (
    ("MERGE_HEAD", "a merge", "`git merge --continue` or `git merge --abort`"),
    ("CHERRY_PICK_HEAD", "a cherry-pick", "`git cherry-pick --continue` or `--abort`"),
    ("REVERT_HEAD", "a revert", "`git revert --continue` or `--abort`"),
    ("rebase-merge", "a rebase", "`git rebase --continue` or `git rebase --abort`"),
    ("rebase-apply", "a rebase or `git am`", "`git rebase --continue`/`--abort` or `git am`"),
)


def operation_in_progress(worktree: str | None) -> tuple[str, str, str] | None:
    """The git operation ``worktree`` is in the middle of: (what, marker, how to end it).

    A commit made then would conclude a merge with its conflict markers, or land
    in the middle of a rebase; such a worktree is left exactly as it is.
    """
    if not worktree or not os.path.isdir(worktree):
        return None
    for marker, what, how in _OPERATIONS:
        path = _git(["rev-parse", "--git-path", marker], worktree)
        if not path:
            # git could not say where the marker would be: an operation in progress
            # is not ruled out, so the worktree is left as it is.
            return (
                "an operation git could not rule out",
                "",
                "`git status` in the worktree says which one, if any",
            )
        full = path if os.path.isabs(path) else os.path.join(worktree, path)
        if os.path.exists(full):
            return what, marker, how
    return None


def output_holders(fd: int) -> list[int]:
    """The pids, other than this process, holding the other end of the pipe on ``fd``.

    Best effort, through ``lsof``: an empty list when it is missing or says nothing.
    On macOS each end of a pipe names the other's address; on Linux both ends share
    an inode.
    """
    if shutil.which("lsof") is None:
        return []
    me = os.getpid()

    def entries(*args: str) -> list[dict]:
        try:
            done = subprocess.run(
                ["lsof", "-nP", "-F", "pfdin", *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        found: list[dict] = []
        pid: int | None = None
        current: dict | None = None
        for line in done.stdout.splitlines():
            if not line:
                continue
            tag, value = line[0], line[1:]
            if tag == "p":
                pid = int(value) if value.isdigit() else None
                current = None
            elif tag == "f":
                current = {"pid": pid, "f": value}
                found.append(current)
            elif current is not None:
                current[tag] = value
        return found

    own = entries("-a", "-p", str(me), "-d", str(fd))
    if not own:
        return []
    peer = own[0].get("n", "")
    if peer.startswith("->"):
        address = peer[2:]
        wanted = [e for e in entries() if e.get("d") == address]
    elif own[0].get("i"):
        inode = own[0]["i"]
        wanted = [e for e in entries() if e.get("i") == inode]
    else:
        return []
    return sorted({e["pid"] for e in wanted if e["pid"] and e["pid"] != me})


def over_limit_reason(seconds: float) -> str:
    """The stop reason for a turn that hit its limit: "ran 4 h, over the limit"."""
    from middle_manager.config import describe_duration

    return f"ran {describe_duration(seconds)}, over the limit"


#: Why a launch admitted before a supervisor stop is not started.
SUPERVISOR_STOPPING = "the supervisor is stopping"


class RunnerGuardian:
    def __init__(self, adapter: ProviderAdapter) -> None:
        self.adapter = adapter
        self._proc: subprocess.Popen | None = None
        self.runner_id: str | None = None
        self._interrupt = threading.Event()
        # Set when this runner's session was retired mid-flight (a resume or a
        # steer's interrupt started a newer session for the same task).
        self.superseded = False
        #: When the worker process exited (monotonic), while the turn is recorded.
        self.exited_at: float | None = None
        #: The supervisor's stopping flag: once it is up, no worker is started.
        self.stopping: threading.Event | None = None
        #: The supervisor's turn ending (`Supervisor._turn_ending`): a write that
        #: ends this turn runs inside it, which gives back the turn's execution
        #: first, under the supervisor's lock. None for a runner on its own.
        self.ending: Callable[[], contextlib.AbstractContextManager] | None = None
        #: Set when the worker's output has ended, or its read gave up, or the
        #: runner thread left `run` for any reason: from then on the turn limit no
        #: longer applies to it, and its watchdog ends.
        self._output_ended = threading.Event()
        self._limit_lock = threading.Lock()
        #: The limit, in seconds, this turn ran over, once it did.
        self.over_limit: float | None = None
        #: What the launch wrote to the worker's git configuration
        #: (:class:`worker_push.Stamp`), compared at the end of the turn.
        self.guard_stamp: worker_push.Stamp | None = None
        #: Every ref of the forge, read as the worker launched (None: not read):
        #: the end of the turn compares with this, never with a file the worker
        #: could rewrite.
        self.launch_refs: worker_push.RefsRead | None = None
        #: What the launch's read found moved since the last read kept (between
        #: turns): it stops this turn as the end's own findings do.
        self.launch_found: list[worker_push.Noticed] = []
        #: The worker's start time, read at launch: part of the proof a signal needs.
        self._pid_started: str | None = None
        #: Set to stop reading output that a process outside the group holds open.
        self._abandon = threading.Event()
        #: Why the output was given up on, said with the turn's ending.
        self.output_abandoned: str | None = None
        #: The pids found holding the output when it was given up on.
        self.output_holders: list[int] = []
        #: Set once an event carrying the worker's result has been read.
        self._result_in = False
        #: The limit, in seconds, at which a worker that had already given its
        #: result was ended because its process had not exited yet.
        self.ended_after_result: float | None = None
        #: Held while the leader is checked and signalled, and while it is reaped,
        #: so no signal can reach a pid freed between the proof and the kill.
        self._reap_lock = threading.Lock()

    def _unreaped(self) -> bool:
        """True while the worker's leader is this process's child and not yet reaped.

        Only this runner reaps it (:meth:`_reap`, and the abandon path), always
        under ``_reap_lock``, and ``returncode`` is set by that reap. So, read under
        the lock, an unset ``returncode`` proves the pid, and with it the process
        group's id, has not been given to any other process: the kernel keeps an
        unreaped child's pid, a zombie's included. Nothing here reaps, and nothing
        needs a call missing from a supported Python (``os.waitid`` is absent on
        macOS before 3.13).
        """
        proc = self._proc
        return proc is not None and proc.returncode is None

    def _leader_exited(self) -> bool:
        """Whether the unreaped leader has exited (a zombie), read without reaping it."""
        proc = self._proc
        if proc is None:
            return True
        try:
            done = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(proc.pid)],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False  # unreadable: believed running, as procs.py believes a live pid
        state = done.stdout.strip()
        return not state or state.startswith("Z")

    def _signal_group(self, sig: int) -> bool:
        """Signal the worker's process group, only with proof it is still this turn's.

        The proof: the group's leader is this process's own child, not yet reaped
        (:meth:`_unreaped`, checked under the lock every reap takes), so its pid,
        the group's id, cannot have been reused; and its start time still reads as
        it did at launch when both can be read (the proof ``procs`` gives
        everywhere else). The group is signalled even when its leader has exited:
        a child left in the group is still this turn's worker. Returns whether the
        signal was sent.
        """
        proc = self._proc
        if proc is None:
            return False
        with self._reap_lock:
            if not self._unreaped():
                return False
            if self._pid_started is not None:
                now = procs.process_started(proc.pid)
                if now is not None and now != self._pid_started:
                    return False
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return False
            return True

    def _reap(self) -> None:
        """Wait for the worker's leader to exit and reap it, never while it is signalled.

        Each look is a non-blocking reap under the lock every signal takes, so no
        signal can fall between a proof and the pid being freed.
        """
        proc = self._proc
        assert proc is not None
        pause = 0.01
        while True:
            with self._reap_lock:
                if proc.poll() is not None:
                    return
            time.sleep(pause)
            pause = min(pause * 2, 0.2)

    def interrupt(self) -> None:
        """Request a cooperative stop of the running worker."""
        self._interrupt.set()
        self._signal_group(self.adapter.interrupt_signal())

    def is_running(self) -> bool:
        """True while this turn's worker is live: its leader runs, or its output is open.

        A leader that exited while a child in its group still holds the output
        has not ended its turn; that child is what a stop has to reach.
        """
        if not self._unreaped():
            return False
        if not self._output_ended.is_set():
            return True
        return not self._leader_exited()

    def kill(self) -> None:
        """Stop the worker's whole process group now, for a worker that ignored the interrupt."""
        self._signal_group(signal.SIGKILL)

    def output_still_open(self) -> bool:
        """True while this turn's output has neither ended nor been given up on."""
        return self._proc is not None and not self._output_ended.is_set()

    def abandon_output(self) -> None:
        """Stop waiting for output a process outside the worker's group holds open.

        Called once the group has been killed and the output is still open: only
        a process the group's kill cannot reach (one in a session of its own) can
        be holding it. The read ends, the runner closes its end, and the turn is
        recorded saying so, with the holder's pid when it can be found.
        """
        if self._abandon.is_set() or self._output_ended.is_set():
            return
        proc = self._proc
        holders: list[int] = []
        with contextlib.suppress(OSError, ValueError):
            holders = output_holders(proc.stdout.fileno()) if proc and proc.stdout else []
        self.output_holders = holders
        named = (
            f" (pid {', '.join(str(pid) for pid in holders)})"
            if holders
            else " (its pid could not be found)"
        )
        self.output_abandoned = (
            "a process outside the worker's process group still holds its output"
            f"{named}, so the turn was recorded without waiting for it"
        )
        self._abandon.set()

    def _output_lines(self, stream):
        """The worker's output, line by line, until it ends or is given up on.

        Read from the descriptor with a timeout rather than by a blocking read, so
        output a process outside the worker's group holds open can be given up on
        (:meth:`abandon_output`) instead of holding the turn forever.
        """
        fd = stream.fileno()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while not self._abandon.is_set():
                if not selector.select(timeout=0.5):
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                pending += decoder.decode(chunk)
                *lines, pending = pending.split("\n")
                for line in lines:
                    yield line + "\n"
        pending += decoder.decode(b"", final=True)
        if pending:
            yield pending

    def _ended(self, conn, task_id: int, runner_id: str) -> str | None:
        """Why this launch must not run: the task's terminal status, a stop, or shutdown."""
        from middle_manager.lifecycle import TERMINAL_STATUSES

        task = store.get_task(conn, task_id)
        if task is not None and task["status"] in TERMINAL_STATUSES:
            return f"task {task['status']}"
        if store.is_runner_superseded(conn, runner_id):
            return "stopped before it started"
        if self.stopping is not None and self.stopping.is_set():
            return SUPERVISOR_STOPPING
        return None

    def ending_write(self) -> contextlib.AbstractContextManager:
        """The context one write that ends this turn runs in (see :attr:`ending`).

        A status a resume acts on is never visible while this turn's execution
        still holds the task: the execution is given back, then the write made,
        under one hold of the supervisor's lock. Only that one write goes inside.
        """
        return self.ending() if self.ending is not None else contextlib.nullcontext()

    def _not_started(self, conn, spec: TaskSpec, runner_id: str, why: str) -> WorkerResult:
        """Retire a launch that never started its worker, and give back its slot."""
        from middle_manager import lifecycle

        self.superseded = True
        # The slot goes back with the row's close, before any status below is written.
        with self.ending_write():
            store.update_runner(
                conn, runner_id, status="superseded", exit_code=-1, result_recorded=1
            )
        released = None
        task = store.get_task(conn, spec.task_id)
        if task is not None and task["status"] in store.REOPENED_ONLY_BY_HAND:
            with contextlib.suppress(lifecycle.LifecycleError):
                released = lifecycle.release_task_lease(
                    spec.task_id, reason=f"{why} before its worker started"
                )
        store.append_event(
            conn,
            kind="runner_superseded",
            payload={
                "task_id": spec.task_id,
                "runner": runner_id,
                "started": False,
                "reason": why,
                "lease_released": bool(released and released.get("released")),
            },
            run_id=spec.run_id,
            task_id=spec.task_id,
        )
        if why == SUPERVISOR_STOPPING and task is not None and task["status"] in _LAUNCHING:
            # Admitted before the stop, so the task says it is starting; say what
            # happened instead, as an interrupted turn is recorded.
            from middle_manager import turn_end

            summary = (
                "the supervisor stopped before this worker started, so nothing ran; "
                f"`mm resume {spec.task_id}` starts it once the supervisor is running"
            )
            stopped = store.NewEvent(
                turn_end.WORKER_STOPPED,
                {
                    "task_id": spec.task_id,
                    "head_sha": None,
                    "session_id": spec.resume_session_id,
                    "summary": summary,
                    "reasons": [summary],
                    "unpushed": 0,
                    "phase": "not_started",
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
            # The same compare-and-set as a turn's end: only over the launch's
            # working status, with its event in the same transaction. A close or
            # a cancel recorded since the read above keeps its status, and no
            # `worker_stopped` is said. (The row was closed above.)
            with self.ending_write():
                store.end_turn(
                    conn,
                    task_id=spec.task_id,
                    runner_id=None,
                    status=turn_end.WORKER_STOPPED,
                    exit_code=-1,
                    over=_LAUNCHING,
                    events=[stopped],
                )
        return WorkerResult(status="failed", summary=f"not started: {why}")

    def run(
        self,
        spec: TaskSpec,
        *,
        on_event: Callable[[str, dict], None] | None = None,
    ) -> WorkerResult:
        conn = init_db()
        runner_id = uuid.uuid4().hex[:12]
        self.runner_id = runner_id
        store.register_runner(
            conn, runner_id=runner_id, task_id=spec.task_id, provider=self.adapter.name
        )
        spool = EventSpool(spec.run_id, spec.task_id)

        argv = self.adapter.resume(spec) if spec.resume_session_id else self.adapter.start(spec)
        env = worker_env(
            self.adapter.child_env() if hasattr(self.adapter, "child_env") else None,
            task_values=spec.process_env,
            task_id=spec.task_id,
            worktree=spec.worktree_path,
            launch=True,
        )
        # What the launch wrote to the worker's git configuration, held for the turn:
        # the end of the turn compares with this, never with a record the worker
        # could rewrite along with the file.
        self.guard_stamp = worker_push.Stamp.of(Path(env["GIT_CONFIG_GLOBAL"]))
        # Every ref of the forge, read once before the worker can push anything: a
        # push to another branch or a tag is what has moved by the end of the turn.
        # Only once the guard is written: a launch refused for it reads nothing.
        self.launch_refs, self.launch_found = None, []
        try:
            self.launch_refs, self.launch_found = worker_push.read_at_launch(conn, spec.task_id)
        except Exception:  # noqa: BLE001 - the end of the turn uses the last read kept
            self.launch_refs, self.launch_found = None, []

        # `mm task close` may land while the launch is still leasing or starting:
        # a task that is already over is never started.
        ended = self._ended(conn, spec.task_id, runner_id)
        if ended is not None:
            return self._not_started(conn, spec, runner_id, ended)

        self._proc = subprocess.Popen(
            interruptible_argv(argv, env),
            cwd=spec.worktree_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # One undecodable byte must not end a reader: the stderr drain dying
            # brings the full-pipe deadlock back, and stdout would crash the turn.
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        # The start time proves, later, that a pid is still this worker: a
        # supervisor that outlives it signals nothing it cannot prove (procs.py).
        self._pid_started = procs.process_started(self._proc.pid)
        store.update_runner(
            conn,
            runner_id,
            pid=self._proc.pid,
            pid_started=self._pid_started,
            status="running",
        )
        # The close (or a recorded merge) may also land between that check and the
        # process starting. Then the worker is stopped at once, its runner retired so
        # the turn is recorded as superseded when it ends, and no status is written:
        # the task keeps the one it was given.
        ended = self._ended(conn, spec.task_id, runner_id)
        if ended == SUPERVISOR_STOPPING:
            # A shutdown that began meanwhile: interrupted like every other turn
            # it finds, and recorded the same way (`worker_stopped`).
            store.set_task_status(conn, spec.task_id, "in_progress")
            self.interrupt()
        elif ended is not None:
            self.kill()
            store.supersede_runners(
                conn, spec.task_id, reason=ended, ending=_ending_of(conn, spec.task_id)
            )
        else:
            store.set_task_status(conn, spec.task_id, "in_progress")
        try:
            # Each turn has its own clock, started at its launch: a resume is a new turn.
            self._watch_turn_limit(spec, turn_limit_for(conn, spec.task_id))

            # Drain stderr while stdout is read. Reading stdout to EOF first left a
            # worker that filled the stderr pipe blocked on its write, and the runner
            # blocked on its read, holding the slot forever. Only the tail is kept.
            stderr_tail: collections.deque[str] = collections.deque(maxlen=200)
            stderr_pipe = self._proc.stderr

            def _drain_stderr() -> None:
                if stderr_pipe is None:
                    return
                with contextlib.suppress(OSError, ValueError):
                    for line in stderr_pipe:
                        stderr_tail.append(line)

            stderr_reader = guarded_thread(
                f"task-{spec.task_id}-stderr",
                _drain_stderr,
                task_id=spec.task_id,
                run_id=spec.run_id,
            )
            stderr_reader.start()

            events = []
            session_seen: str | None = spec.resume_session_id
            assert self._proc.stdout is not None
            for raw in self._output_lines(self._proc.stdout):
                ev = self.adapter.parse_event(raw)
                if ev is None:
                    continue
                events.append(ev)
                if ev.kind in RESULT_KINDS:
                    with self._limit_lock:
                        self._result_in = True
                spool.append(ev.kind, ev.raw)
                store.append_event(
                    conn,
                    kind=f"worker_{ev.kind}",
                    payload=ev.raw,
                    run_id=spec.run_id,
                    task_id=spec.task_id,
                )
                if ev.session_id:
                    session_seen = ev.session_id
                    store.upsert_session(
                        conn,
                        task_id=spec.task_id,
                        provider=self.adapter.name,
                        provider_session_id=ev.session_id,
                    )
                    store.update_runner(conn, runner_id, session_id=ev.session_id)
                if on_event:
                    on_event(ev.kind, ev.raw)
        finally:
            # Set however the read ended, a crash in it included: the limit never
            # cuts short a turn being recorded, and its watchdog never outlives
            # the turn (see _limit_reached).
            with self._limit_lock:
                self._output_ended.set()
        if self._abandon.is_set():
            # A process outside the group holds the output; this end is let go, and
            # the leader, if the group's kill could not be proven, is ended directly
            # (its own Popen still holds it unreaped, so that pid is still the worker).
            with contextlib.suppress(OSError, ValueError):
                self._proc.stdout.close()
            with contextlib.suppress(OSError), self._reap_lock:
                if self._proc.poll() is None:
                    self._proc.kill()
        # The worker's output has ended. Before its process is reaped (until then
        # its pid still answers), the row says the turn is being recorded, so no
        # other command takes the gone pid for a vanished worker: health, reconcile,
        # a resume and `mm deliver` read the phase. It is refreshed while the
        # recording lasts, which a commit hook or a pre-push suite can make long.
        owner_pid, owner_started = procs.this_process()
        store.mark_finishing(conn, runner_id, owner_pid=owner_pid, owner_started=owner_started)
        refresher = _FinishingRefresher(runner_id, spec)
        refresher.start()
        try:
            return self._finish_turn(
                conn, spec, runner_id, events, session_seen, stderr_tail, stderr_reader
            )
        finally:
            refresher.stop()

    def _watch_turn_limit(self, spec: TaskSpec, limit: float | None) -> None:
        """Stop this turn if its worker is still working ``limit`` seconds after launch."""
        if limit is None:
            return
        guarded_thread(
            f"task-{spec.task_id}-turn-limit",
            self._limit_reached,
            limit,
            task_id=spec.task_id,
            run_id=spec.run_id,
        ).start()

    def _limit_reached(self, limit: float) -> None:
        """Wait out the limit; then interrupt the worker, and kill it if it will not stop.

        A worker whose output has already ended is finishing its turn (committing,
        pushing, being judged), which the limit never cuts short. The stop goes
        through the same interrupt a supervisor stop sends, so the turn is
        recorded by the ordinary end of turn: auto-commit, push gate and verdict.
        """
        if self._output_ended.wait(limit):
            return
        with self._limit_lock:
            if self._output_ended.is_set():
                return
            if self._result_in:
                # The worker gave its result inside the limit; only its process is
                # still running. The result decides how the turn ended: the process
                # is ended, and the turn is recorded as the result says.
                self.ended_after_result = limit
            else:
                self.over_limit = limit
        self.interrupt()
        if self._output_ended.wait(TURN_LIMIT_GRACE_SECONDS):
            return
        # The whole group, even when its leader has exited: a child still holding
        # the output open is a hang too. Signalled only with proof (_signal_group).
        self.kill()
        if self._output_ended.wait(ABANDON_OUTPUT_SECONDS):
            return
        # Nothing in the group is left to hold the output, so something outside it
        # does. The limit always ends the turn's bookkeeping: stop waiting for it.
        self.abandon_output()

    def _turn_over(self, conn, task_id: int, runner_id: str) -> TurnOver | None:
        """Why this turn is no longer the task's, or None while it still is (`turn_over`)."""
        return turn_over(conn, task_id, runner_id)

    def _record_superseded(
        self, conn, spec: TaskSpec, runner_id: str, exit_code, session_id, result, over: TurnOver
    ) -> WorkerResult:
        """Record a turn that is no longer the task's: one event, no status, no verdict.

        Recorded once per turn. ``reason_code`` says which: ``task_over`` (the
        task was closed, delivered, cancelled or set by hand, so it already says
        what happened and this is not news) or ``retired`` (a newer session).
        """
        self.superseded = True
        retired = {}
        if not store.is_runner_superseded(conn, runner_id):
            retired = {"superseded_at": store.now(), "supersede_reason": over.reason}
        with self.ending_write():
            store.update_runner(
                conn,
                runner_id,
                **retired,
                status="superseded",
                exit_code=exit_code if exit_code is not None else -1,
                result_recorded=1,
            )
        record_superseded(
            conn,
            spec,
            runner_id,
            over,
            session_id=session_id,
            exit_code=exit_code,
            worker_status=result.status,
            worker_summary=result.summary,
        )
        # The turn is no longer the task's, but what it did on the forge is: a
        # task closed or delivered meanwhile has no later turn to read it.
        _check_forge(conn, spec, self.launch_refs, self.launch_found)
        self._proc = None
        return result

    def _finish_turn(
        self, conn, spec: TaskSpec, runner_id: str, events, session_seen, stderr_tail, stderr_reader
    ) -> WorkerResult:
        """Record a turn whose worker's output has ended: commit, push, judge it."""
        assert self._proc is not None
        self._reap()
        self.exited_at = time.monotonic()
        # Output given up on is held by a process outside the group, which holds its
        # stderr too as often as not: the tail read so far is all there will be.
        stderr_reader.join(timeout=0.5 if self._abandon.is_set() else 5)
        stderr = "".join(stderr_tail)
        exit_code = self._proc.returncode

        # A process this runner ended after its result exited because it was
        # ended; that exit code says nothing about the turn, so it is not read.
        ended_by_us = self.ended_after_result is not None or self.over_limit is not None
        result = self.adapter.result(events, None if ended_by_us and self._result_in else exit_code)
        if result.usage is not None:
            store.record_usage(
                conn,
                run_id=spec.run_id,
                task_id=spec.task_id,
                provider=result.usage.provider,
                model=result.usage.model or spec.model,
                reasoning=result.usage.reasoning or spec.reasoning,
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
            )

        # A runner superseded by a resume (or by a steer's interrupt) is no longer
        # the task's session. Its exit — usually a nonzero code from the interrupt
        # that ended it — must not rewrite the task's status or raise an actionable
        # error, or a live resumed worker reads as `failed` (2026-09-01, codex).
        session_id = result.session_id or session_seen
        # A task closed, cancelled, delivered or resumed while this turn ran is
        # over: its ending is recorded against the retired session, never written
        # over the status the manager chose, and nothing is committed or pushed
        # into a worktree that may be gone. Asked here and again before each step.
        over = self._turn_over(conn, spec.task_id, runner_id)
        if over is not None:
            return self._record_superseded(
                conn, spec, runner_id, exit_code, session_id, result, over
            )

        # A turn ending is not evidence that the gate was finished. Judge it on the
        # evidence *before* the auto-commit below, so the supervisor's own safety
        # commit is never what makes the worker look like it left work unpushed.
        from middle_manager import turn_end

        verdict = turn_end.StopVerdict()
        from middle_manager.config import describe_duration

        # The result decides: a turn that gave a completed result is never recorded
        # as over its limit, even when the limit ended its process after the result.
        over_limit = None
        ended_note = ""
        limit_hit = self.over_limit if self.over_limit is not None else self.ended_after_result
        if result.status == "completed" and limit_hit is not None:
            ended_note = (
                f" Its process was still running at the {describe_duration(limit_hit)} "
                "limit, after it had given its result, and was ended."
            )
        elif self.over_limit is not None:
            over_limit = over_limit_reason(self.over_limit)
        # A worker cut in the middle of a merge or a rebase: committing its worktree
        # would conclude the merge with conflict markers in it. Left as it is.
        in_operation = operation_in_progress(spec.worktree_path) if over_limit else None
        held_operation = None
        if in_operation is not None:
            what, marker, how = in_operation
            held_operation = (
                (
                    f"{what} was in progress in the worktree ({marker} exists)"
                    if marker
                    else "git could not say whether a merge, a rebase or a cherry-pick was in "
                    "progress in the worktree"
                )
                + ", so nothing was auto-committed or pushed; finish it or abandon it "
                f"({how}) before you commit"
            )
        if result.status == "completed" or over_limit:
            verdict = turn_end.why_stopped(conn, spec.task_id)
        elif self._interrupt.is_set():
            # Only a supervisor stop interrupts a runner it has not retired first (a
            # steer and a close supersede it), so this turn was cut short by the
            # stop, not failed: it is resumable, and says so. Nothing is committed
            # on a stop; what the worktree holds is said instead (read from git).
            task_row = store.get_task(conn, spec.task_id)
            ends_at = task_row["ends_at"] if task_row is not None else None
            verdict = turn_end.StopVerdict(
                stopped=True,
                reasons=["the supervisor was stopped and interrupted this turn"],
                expected_phase=ends_at or "done",
            )
            left = turn_end.left_in_worktree(conn, task_row)
            verdict.unpushed = left.unpushed
            verdict.unread = left.unread
            if left.unread:
                verdict.reasons.append(turn_end.unread_reason(left.unread))
            elif left.unpushed:
                verdict.reasons.append(turn_end.unpushed_reason(left.unpushed))
            if left.uncommitted:
                verdict.reasons.append(turn_end.uncommitted_line(left.uncommitted))
            result.head_sha = result.head_sha or left.head_sha

        # For a completed task, guarantee a reviewable commit and record head.
        # A turn stopped at its limit gets the same pass: its work is committed to
        # its own branch, and pushed when its newest note is the done note.
        finalized = None
        if held_operation is not None:
            verdict.stopped = True
            verdict.reasons.append(held_operation)
            result.head_sha = result.head_sha or _git(["rev-parse", "HEAD"], spec.worktree_path)
        elif (result.status == "completed" or over_limit) and not result.head_sha:
            over = self._turn_over(conn, spec.task_id, runner_id)
            if over is not None:
                return self._record_superseded(
                    conn, spec, runner_id, exit_code, session_id, result, over
                )
            finalized = _finalize_worktree(
                spec,
                result.summary if result.status == "completed" else f"work so far ({over_limit})",
            )
            result.head_sha = finalized.head_sha
            # Say out loud what the auto-commit staged and what it held back, so a
            # missing file is a recorded decision rather than a surprise at review.
            store.append_event(
                conn,
                kind="autocommit",
                payload={
                    "task_id": spec.task_id,
                    "head_sha": finalized.head_sha,
                    "committed": finalized.committed,
                    "excluded": finalized.excluded,
                    "refused": finalized.refused,
                    "error": finalized.error,
                    "proof_refused": finalized.refusal or None,
                    "held_files": [
                        {"path": path, "reason": reason}
                        for path, reason in sorted(finalized.held.items())
                    ],
                    "summary": (
                        (
                            f"nothing was auto-committed: {finalized.refusal}"
                            if finalized.refusal
                            else f"the auto-commit of {len(finalized.refused)} path(s) was "
                            f"refused, so they are not committed: {finalized.error}"
                            if finalized.refused
                            else f"auto-committed {len(finalized.committed)} path(s)"
                        )
                        + f"; left {len(finalized.excluded)} out of the commit"
                        + (f": {', '.join(finalized.excluded)}" if finalized.excluded else "")
                        + finalized.held_sentence()
                    ),
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )

        # Every turn, however it ended: did the task's branch move on the forge
        # outside mm? The worker's git refuses a push, so a move went around that
        # (or came from somewhere else). Read before the harness's own push moves
        # the tip, and gated now, whoever moved it: a secret it carried is already
        # on the forge, and the turn stops saying so instead of waiting for
        # delivery to find it. The worker's git configuration is compared too.
        # One time budget for the forge check of this turn's end, shared with the
        # check mm's push makes first when this one left it owed. It counts only
        # while a check runs: the push, its hooks and the commit spend none of it.
        forge_budget = _turn_budget(conn, spec)
        checked = _check_forge(conn, spec, self.launch_refs, self.launch_found, forge_budget)
        noticed = checked.branch
        for stop in checked.stopping():
            verdict.stopped = True
            verdict.reasons.append(stop.line)
        with contextlib.suppress(Exception):
            worker_push.check_config(conn, spec.task_id, self.guard_stamp)

        # A worker that filed its done note and left commits behind is missing one
        # thing only its own lease branch can be given, so the harness pushes it —
        # after the auto-commit, so the safety commit goes up with the rest — and
        # judges the turn again on what is true afterwards.
        # Work the safety commit could not commit is in nobody's history: the turn
        # is not done, whatever the worker's note says, and the branch is not
        # pushed, because it holds only part of the work.
        if held_operation is not None:
            pass  # nothing is pushed from the middle of a merge or a rebase
        elif finalized is not None and finalized.refusal:
            # Not a repository of its own: nothing was committed, and nothing is
            # pushed from it. The turn is recorded as stopped, once, with why.
            verdict.stopped = True
            verdict.reasons.append(f"nothing was committed or pushed: {finalized.refusal}")
        elif finalized is not None and finalized.refused:
            verdict.stopped = True
            verdict.reasons.append(
                f"the supervisor's safety commit of {len(finalized.refused)} path(s) was "
                f"refused, so that work is not committed:\n{finalized.error}"
            )
        else:
            verdict, pushed = turn_end.rescue_unpushed(
                conn,
                spec.task_id,
                verdict,
                turn_over=lambda: _reason(self._turn_over(conn, spec.task_id, runner_id)),
                gated=noticed is not None and noticed.gate in ("clean", "refused"),
                budget=forge_budget,
            )
            if pushed is not None and pushed.over is not None:
                over = self._turn_over(conn, spec.task_id, runner_id) or _moved_on(
                    conn, spec.task_id
                )
                return self._record_superseded(
                    conn, spec, runner_id, exit_code, session_id, result, over
                )

        # A worker that filed a `blocked` note this turn asked a question and
        # stopped. Claude and Codex report only completed or failed, so the note is
        # the only way a real worker blocks; its text is the question, verbatim.
        # A turn that failed or stopped after its blocked note keeps that status,
        # which is how it ended, but its question is still recorded and quoted, so
        # `mm answer` can answer it and a bare resume is not sent back with nothing.
        # A move of the branch outside mm that carried a refused file stops the
        # turn, and still does after a push of the harness's that judged it afresh.
        for stop in checked.stopping():
            verdict.stopped = True
            if stop.line not in verdict.reasons:
                verdict.reasons.append(stop.line)
        # Over its limit, the turn is a stop whatever else it says; first among the
        # reasons, and again after a push that judged the turn afresh.
        if over_limit:
            verdict.stopped = True
            if over_limit not in verdict.reasons:
                verdict.reasons.insert(0, over_limit)
        if self.output_abandoned and result.status != "completed":
            verdict.stopped = True
            if self.output_abandoned not in verdict.reasons:
                verdict.reasons.append(self.output_abandoned)
        elif self.output_abandoned:
            ended_note += f" {self.output_abandoned[0].upper()}{self.output_abandoned[1:]}."

        unanswered: str | None = None
        if result.status == "completed" and not over_limit:
            question = turn_end.turn_question(conn, spec.task_id)
            if question is not None:
                result.status = "blocked"
                result.question = question
                verdict = turn_end.StopVerdict()
        elif result.status != "blocked":
            unanswered = turn_end.turn_question(conn, spec.task_id)
        blocked_line = f' Blocked: "{unanswered}"' if unanswered else ""
        held_line = finalized.held_sentence() if finalized is not None else ""

        task_status = _TERMINAL_STATUS.get(result.status, "failed")
        uncommitted_files = None
        if verdict.stopped:
            task_status = turn_end.WORKER_STOPPED
            # Read now, not between the status and its event: a reader that sees
            # the status must find the event beside it.
            with contextlib.suppress(Exception):
                uncommitted_files = turn_end.uncommitted_count(
                    conn, store.get_task(conn, spec.task_id)
                )
        # Emit an actionable event for the manager/human loop. Every terminal event
        # carries the session it came from so a late arrival can be attributed.
        # They are built here and written with the status, in one transaction: a
        # reader that sees the status finds them beside it (a bare resume's
        # reasons, the question an answer answers).
        ending: list[store.NewEvent] = []

        def say(kind: str, payload: dict) -> None:
            ending.append(store.NewEvent(kind, payload, run_id=spec.run_id, task_id=spec.task_id))

        if verdict.stopped:
            say(
                turn_end.WORKER_STOPPED,
                {
                    "task_id": spec.task_id,
                    "head_sha": result.head_sha,
                    "session_id": session_id,
                    "summary": f"{verdict.summary}{blocked_line}{held_line}",
                    "reasons": verdict.reasons,
                    "unpushed": verdict.unpushed,
                    "unpushed_unknown": verdict.unread or None,
                    "phase": verdict.phase,
                    "background_command": verdict.background_command,
                    "expected_phase": verdict.expected_phase,
                    "over_limit": over_limit,
                    "operation_in_progress": in_operation[0] if in_operation else None,
                    "output_abandoned": self.output_abandoned,
                    "uncommitted_files": uncommitted_files,
                    # False when the worktree's proof refused the auto-commit.
                    "committed": False if finalized is not None and finalized.refusal else None,
                    "commit_refused": (finalized.refusal or None)
                    if finalized is not None
                    else None,
                    "resume_message": verdict.resume_message(
                        pull_request=turn_end.open_pull_request(
                            conn, store.get_task(conn, spec.task_id)
                        )
                    ),
                },
            )
        elif result.status == "completed":
            say(
                "worker_done",
                {
                    "task_id": spec.task_id,
                    "head_sha": result.head_sha,
                    "summary": (
                        f"{result.summary or ''}{held_line}{ended_note}"
                        if held_line or ended_note
                        else result.summary
                    ),
                    "ended_at_limit": ended_note.strip() or None,
                    "session_id": session_id,
                    "excluded_from_commit": finalized.excluded if finalized else [],
                    "held_from_commit": [
                        {"path": path, "reason": reason}
                        for path, reason in sorted((finalized.held if finalized else {}).items())
                    ],
                },
            )
        elif result.status == "blocked":
            say(
                "question",
                {"task_id": spec.task_id, "question": result.question, "session_id": session_id},
            )
        else:
            say(
                "error",
                {
                    "task_id": spec.task_id,
                    "summary": f"{result.summary or 'the turn failed'}{blocked_line}",
                    "exit_code": exit_code,
                    "session_id": session_id,
                    "stderr": stderr[-2000:],
                },
            )
        if unanswered:
            say(
                "question",
                {
                    "task_id": spec.task_id,
                    "question": unanswered,
                    "session_id": session_id,
                    "turn_ended": task_status,
                },
            )

        # Only over the `in_progress` this turn's launch set, and only while this
        # runner is still the task's session; the row closes and the events above
        # are written in the same transaction. A merge recorded, a close or a
        # resume in the meantime keeps its status, none of those events is
        # written, and the turn says only that it was superseded. The execution is
        # given back first, under the same hold of the supervisor's lock
        # (`ending_write`): a resume sent the moment the task reads blocked or
        # stopped is admitted, not refused as a duplicate of a turn still ending.
        with self.ending_write():
            written = store.end_turn(
                conn,
                task_id=spec.task_id,
                runner_id=runner_id,
                status=task_status,
                exit_code=exit_code if exit_code is not None else -1,
                events=ending,
            )
        if not written:
            over = self._turn_over(conn, spec.task_id, runner_id) or _moved_on(conn, spec.task_id)
            return self._record_superseded(
                conn, spec, runner_id, exit_code, session_id, result, over
            )

        self._proc = None
        return result


#: Why a turn's ending was kept off its task (`runner_superseded`'s ``reason_code``).
TASK_OVER = "task_over"
RETIRED = "retired"


@dataclass(frozen=True)
class TurnOver:
    code: str
    reason: str
    found_status: str | None


def _reason(over: TurnOver | None) -> str | None:
    return over.reason if over is not None else None


def _turn_budget(conn, spec: TaskSpec):
    """The forge check's budget for one turn's end (the repository's); None if unknown."""
    task = store.get_task(conn, spec.task_id)
    if task is None:
        return None
    try:
        return worker_push.budget_for(conn, task)
    except Exception:  # noqa: BLE001 - the check makes its own
        return None


def _check_forge(
    conn,
    spec: TaskSpec,
    launch_refs: worker_push.RefsRead | None = None,
    launch_found: list | None = None,
    budget=None,
):
    """:func:`worker_push.check_all` for a turn's end, with what the launch's read found.

    ``budget`` is the turn's (:func:`_turn_budget`); without one the check makes
    its own. A check that raises is recorded, owed.
    """
    found = list(launch_found or [])
    try:
        checked = worker_push.check_all(
            conn, spec.task_id, launch_refs=launch_refs, during_turn=True, budget=budget
        )
        checked.refs[:0] = found
        return checked
    except Exception as exc:  # noqa: BLE001 - the turn is still recorded
        store.append_event(
            conn,
            kind=worker_push.FORGE_CHECK_OWED,
            payload={
                "task_id": spec.task_id,
                "error": str(exc),
                "summary": (
                    f"could not check whether the branch moved on the forge outside mm: {exc}; "
                    "the check is owed, and mm compares before its next push of the branch"
                ),
            },
            run_id=spec.run_id,
            task_id=spec.task_id,
        )
        return worker_push.Checked(refs=found)


def _ending_of(conn, task_id: int) -> str | None:
    """The task's status when it is over (delivered, closed, cancelled), else None."""
    from middle_manager.lifecycle import TERMINAL_STATUSES

    task = store.get_task(conn, task_id)
    if task is not None and task["status"] in TERMINAL_STATUSES:
        return task["status"]
    return None


def _moved_on(conn, task_id: int) -> TurnOver:
    """A compare-and-set that changed nothing although a second look finds no reason."""
    task = store.get_task(conn, task_id)
    status = task["status"] if task is not None else "gone"
    return TurnOver(TASK_OVER, f"task {status}", found_status=status)


def turn_over(conn, task_id: int, runner_id: str | None) -> TurnOver | None:
    """Why a turn is no longer its task's, or None while it still is.

    The reason comes from what retired the runner, not from the order of two
    writes: a resume or a steer's interrupt is a takeover (``retired``, a newer
    session owns the task); a stop for a close, or a launch that found its task
    over, is ``task_over`` with the status the task is going to. A runner not
    retired whose task is no longer the `in_progress` its launch set (a close, a
    delivery, a status set by hand) is ``task_over`` too. Asked again before each
    outward step of a turn's ending, and by a runner that crashed.
    """
    row = store.get_runner(conn, runner_id) if runner_id else None
    task = store.get_task(conn, task_id)
    status = task["status"] if task is not None else "gone"
    if row is not None and row["superseded_at"]:
        why = row["supersede_reason"] or "replaced"
        if why in store.TAKEOVER_REASONS:
            return TurnOver(RETIRED, f"retired: {why}", found_status=None)
        going = row["supersede_ending"] or _ending_of(conn, task_id) or status
        return TurnOver(TASK_OVER, why, found_status=going)
    if status != "in_progress":
        return TurnOver(TASK_OVER, f"task {status}", found_status=status)
    return None


def record_superseded(
    conn,
    spec: TaskSpec,
    runner_id: str | None,
    over: TurnOver,
    *,
    session_id: str | None = None,
    exit_code: int | None = None,
    worker_status: str | None = None,
    worker_summary: str | None = None,
    crashed: str | None = None,
) -> None:
    """Say once, as `runner_superseded`, that a turn's ending was kept off its task."""
    if runner_id is not None and store.runner_superseded_recorded(conn, runner_id):
        return
    if over.code == TASK_OVER:
        task = store.get_task(conn, spec.task_id)
        now = task["status"] if task is not None else "gone"
        if over.found_status == now:
            summary = f"task {spec.task_id} was already {now} when this turn ended"
        else:
            summary = f"task {spec.task_id} is being {over.found_status} ({over.reason})"
        summary += ", so its ending is not recorded over that"
    else:
        summary = f"this turn's runner was {over.reason}; a newer session owns the task"
    reason = over.reason
    if crashed:
        summary += f"; its runner then crashed: {crashed}"
        reason += f"; its runner then crashed: {crashed}"
    store.append_event(
        conn,
        kind="runner_superseded",
        payload={
            "task_id": spec.task_id,
            "runner": runner_id,
            "session_id": session_id,
            "exit_code": exit_code,
            "worker_status": worker_status,
            "worker_summary": worker_summary,
            "reason_code": over.code,
            "found_status": over.found_status,
            "reason": reason,
            "summary": summary,
        },
        run_id=spec.run_id,
        task_id=spec.task_id,
    )


class _FinishingRefresher:
    """Keeps a finishing runner row's `phase_at` fresh while its turn is recorded.

    Its own connection, on its own thread: a reader judges the row by this
    timestamp, so it must move even while a hook holds the runner thread.
    """

    #: How often the timestamp is refreshed; well inside FINISHING_STALE_SECONDS.
    INTERVAL_SECONDS = 60.0

    def __init__(self, runner_id: str, spec: TaskSpec) -> None:
        self._runner_id = runner_id
        self._spec = spec
        self._done = threading.Event()
        self._thread = guarded_thread(
            f"task-{spec.task_id}-finishing",
            self._run,
            task_id=spec.task_id,
            run_id=spec.run_id,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        conn = init_db()
        while not self._done.wait(self.INTERVAL_SECONDS):
            store.refresh_finishing(conn, self._runner_id)
