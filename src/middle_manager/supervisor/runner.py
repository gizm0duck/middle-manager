"""Per-task runner guardian.

Owns exactly one worker subprocess: spawns it in its own process group, streams
its normalized event stream to the spool and SQLite, and records a fail-closed
result. It never infers success from a missing process — a worker that exits
without a result event is a failure to be reconciled, not a silent success.
"""

from __future__ import annotations

import collections
import contextlib
import os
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

from middle_manager import worker_process
from middle_manager.providers.base import ProviderAdapter, TaskSpec, WorkerResult
from middle_manager.state import init_db, store
from middle_manager.supervisor import autocommit, procs
from middle_manager.supervisor.autocommit import GIT_TIMEOUT_SECONDS
from middle_manager.supervisor.spool import EventSpool
from middle_manager.supervisor.threads import guarded_thread


def _git(args: list[str], cwd: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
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
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Middle Manager",
                    "-c",
                    "user.email=manager@mm.local",  # hygiene: allow
                    "commit",
                    "-qm",
                    f"task {spec.task_id}: {summary or spec.title}",
                ],
                cwd=spec.worktree_path,
                capture_output=True,
                text=True,
                check=False,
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


def worker_env(
    base: dict[str, str] | None = None,
    *,
    task_values: dict[str, str] | None = None,
    task_id: int | None = None,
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
    return env


#: The statuses of a task whose launch is under way (dispatch, then resume).
_LAUNCHING = ("requested", "in_progress")

#: The task fact (`mm task env`) holding one task's own turn limit, set by
#: `mm dispatch --time-limit`; absent, the configured limit applies.
TURN_LIMIT_KEY = "turn_limit"

#: How long a worker over its turn limit has to stop after the interrupt before
#: its process group is killed: the same 20 seconds a supervisor stop gives.
TURN_LIMIT_GRACE_SECONDS = 20.0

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
    the worker's ``PATH`` still fails here, as it would without the step.
    """
    if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        return argv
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
        #: Set when the worker's output has ended and its turn is being recorded;
        #: from then on the turn limit no longer applies to it.
        self._output_ended = threading.Event()
        self._limit_lock = threading.Lock()
        #: The limit, in seconds, this turn ran over, once it did.
        self.over_limit: float | None = None

    def interrupt(self) -> None:
        """Request a cooperative stop of the running worker."""
        self._interrupt.set()
        proc = self._proc
        if proc and proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(proc.pid), self.adapter.interrupt_signal())

    def is_running(self) -> bool:
        """True while this runner's worker process has not exited."""
        proc = self._proc
        return proc is not None and proc.poll() is None

    def kill(self) -> None:
        """Stop the worker's whole process group now, for a worker that ignored the interrupt."""
        import signal

        proc = self._proc
        if proc and proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)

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

    def _not_started(self, conn, spec: TaskSpec, runner_id: str, why: str) -> WorkerResult:
        """Retire a launch that never started its worker, and give back its slot."""
        from middle_manager import lifecycle

        self.superseded = True
        store.update_runner(conn, runner_id, status="superseded", exit_code=-1, result_recorded=1)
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
            store.set_task_status(conn, spec.task_id, turn_end.WORKER_STOPPED)
            store.append_event(
                conn,
                kind=turn_end.WORKER_STOPPED,
                payload={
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
        )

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
        store.update_runner(
            conn,
            runner_id,
            pid=self._proc.pid,
            pid_started=procs.process_started(self._proc.pid),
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
            f"task-{spec.task_id}-stderr", _drain_stderr, task_id=spec.task_id, run_id=spec.run_id
        )
        stderr_reader.start()

        events = []
        session_seen: str | None = spec.resume_session_id
        assert self._proc.stdout is not None
        for raw in self._proc.stdout:
            ev = self.adapter.parse_event(raw)
            if ev is None:
                continue
            events.append(ev)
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

        with self._limit_lock:
            # Recording the turn is never cut short by the limit (see _limit_reached).
            self._output_ended.set()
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
            self.over_limit = limit
        self.interrupt()
        if not self._output_ended.wait(TURN_LIMIT_GRACE_SECONDS):
            # The whole group, even when its leader has exited: a child still
            # holding the output open is a hang too. The leader is not reaped
            # until the output ends, so its pid (the group's id) is not reused.
            proc = self._proc
            if proc is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)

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
        self._proc = None
        return result

    def _finish_turn(
        self, conn, spec: TaskSpec, runner_id: str, events, session_seen, stderr_tail, stderr_reader
    ) -> WorkerResult:
        """Record a turn whose worker's output has ended: commit, push, judge it."""
        assert self._proc is not None
        self._proc.wait()
        self.exited_at = time.monotonic()
        stderr_reader.join(timeout=5)
        stderr = "".join(stderr_tail)
        exit_code = self._proc.returncode

        result = self.adapter.result(events, exit_code)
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
        over_limit = over_limit_reason(self.over_limit) if self.over_limit is not None else None
        if result.status == "completed" or over_limit:
            verdict = turn_end.why_stopped(conn, spec.task_id)
        elif self._interrupt.is_set():
            # Only a supervisor stop interrupts a runner it has not retired first (a
            # steer and a close supersede it), so this turn was cut short by the
            # stop, not failed: it is resumable, and says so.
            task_row = store.get_task(conn, spec.task_id)
            ends_at = task_row["ends_at"] if task_row is not None else None
            verdict = turn_end.StopVerdict(
                stopped=True,
                reasons=["the supervisor was stopped and interrupted this turn"],
                expected_phase=ends_at or "done",
            )

        # For a completed task, guarantee a reviewable commit and record head.
        # A turn stopped at its limit gets the same pass: its work is committed to
        # its own branch, and pushed when its newest note is the done note.
        finalized = None
        if (result.status == "completed" or over_limit) and not result.head_sha:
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
                    "held_files": [
                        {"path": path, "reason": reason}
                        for path, reason in sorted(finalized.held.items())
                    ],
                    "summary": (
                        (
                            f"the auto-commit of {len(finalized.refused)} path(s) was refused, "
                            f"so they are not committed: {finalized.error}"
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

        # A worker that filed its done note and left commits behind is missing one
        # thing only its own lease branch can be given, so the harness pushes it —
        # after the auto-commit, so the safety commit goes up with the rest — and
        # judges the turn again on what is true afterwards.
        # Work the safety commit could not commit is in nobody's history: the turn
        # is not done, whatever the worker's note says, and the branch is not
        # pushed, because it holds only part of the work.
        if finalized is not None and finalized.refused:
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
        # Over its limit, the turn is a stop whatever else it says; first among the
        # reasons, and again after a push that judged the turn afresh.
        if over_limit:
            verdict.stopped = True
            if over_limit not in verdict.reasons:
                verdict.reasons.insert(0, over_limit)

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
        if verdict.stopped:
            task_status = turn_end.WORKER_STOPPED
        # Only over the `in_progress` this turn's launch set, and only while this
        # runner is still the task's session; the row closes in the same write.
        # A merge recorded, a close or a resume in the meantime keeps its status,
        # and the turn says only that it was superseded.
        if not store.end_turn(
            conn,
            task_id=spec.task_id,
            runner_id=runner_id,
            status=task_status,
            exit_code=exit_code if exit_code is not None else -1,
        ):
            over = self._turn_over(conn, spec.task_id, runner_id) or _moved_on(conn, spec.task_id)
            return self._record_superseded(
                conn, spec, runner_id, exit_code, session_id, result, over
            )

        # Emit an actionable event for the manager/human loop. Every terminal event
        # carries the session it came from so a late arrival can be attributed.
        if verdict.stopped:
            store.append_event(
                conn,
                kind=turn_end.WORKER_STOPPED,
                payload={
                    "task_id": spec.task_id,
                    "head_sha": result.head_sha,
                    "session_id": session_id,
                    "summary": f"{verdict.summary}{blocked_line}{held_line}",
                    "reasons": verdict.reasons,
                    "unpushed": verdict.unpushed,
                    "phase": verdict.phase,
                    "background_command": verdict.background_command,
                    "expected_phase": verdict.expected_phase,
                    "over_limit": over_limit,
                    "resume_message": verdict.resume_message(
                        pull_request=turn_end.open_pull_request(
                            conn, store.get_task(conn, spec.task_id)
                        )
                    ),
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
        elif result.status == "completed":
            store.append_event(
                conn,
                kind="worker_done",
                payload={
                    "task_id": spec.task_id,
                    "head_sha": result.head_sha,
                    "summary": (
                        f"{result.summary or ''}{held_line}" if held_line else result.summary
                    ),
                    "session_id": session_id,
                    "excluded_from_commit": finalized.excluded if finalized else [],
                    "held_from_commit": [
                        {"path": path, "reason": reason}
                        for path, reason in sorted((finalized.held if finalized else {}).items())
                    ],
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
        elif result.status == "blocked":
            store.append_event(
                conn,
                kind="question",
                payload={
                    "task_id": spec.task_id,
                    "question": result.question,
                    "session_id": session_id,
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
        else:
            store.append_event(
                conn,
                kind="error",
                payload={
                    "task_id": spec.task_id,
                    "summary": f"{result.summary or 'the turn failed'}{blocked_line}",
                    "exit_code": exit_code,
                    "session_id": session_id,
                    "stderr": stderr[-2000:],
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
        if unanswered:
            store.append_event(
                conn,
                kind="question",
                payload={
                    "task_id": spec.task_id,
                    "question": unanswered,
                    "session_id": session_id,
                    "turn_ended": task_status,
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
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
