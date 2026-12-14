"""Supervisor business logic (transport-independent).

Owns dispatch, status, actionable-wait, and reconcile. The socket server is a
thin transport around this class; tests drive it directly. Runners execute in
background threads; SQLite is the durable coordination point so state survives a
supervisor restart.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field

from middle_manager import decisions, git_door, lifecycle, process_group
from middle_manager.config import ConfigError, load_config
from middle_manager.providers.base import TaskSpec
from middle_manager.providers.claude import ClaudeAdapter, effective_allowed_tools
from middle_manager.providers.codex import CodexAdapter
from middle_manager.providers.fake import FakeProvider
from middle_manager.router import CeilingError, WorkerProfile, choose_worker, enforce_ceiling
from middle_manager.schemas import SchemaError, validate_task
from middle_manager.state import init_db, store
from middle_manager.supervisor import procs
from middle_manager.supervisor import runner as runner_mod
from middle_manager.supervisor.runner import TURN_LIMIT_KEY, RunnerGuardian
from middle_manager.supervisor.threads import guarded_thread
from middle_manager.worktree import Lease, LeaseError, LeaseManager

#: A task waits on an answer when its newest turn recorded a blocked note and ended:
#: blocked, or failed or stopped after the note (the status says how it ended).
ANSWERABLE_STATUSES = ("blocked", "failed", "worker_stopped")


class SupervisorError(Exception):
    pass


#: Statuses no automatic launch (a deferred continuation, a queued steer, a stored
#: answer, any tick) ever starts from: only a person's resume does.
NO_AUTOMATIC_LAUNCH = ("needs_recovery",)

#: Refusal codes that write no deferral: retrying them every minute could never
#: succeed by itself (the task waits on a person), or would start what must not start.
NOT_RETRIED = ("needs_recovery", "marked_for_recovery", "worktree")

#: The supervisor's stop ended commands it had started that were still running.
COMMANDS_STOPPED_EVENT = "supervisor_stopped_commands"


class LaunchRefused(SupervisorError):
    """A launch refused before anything changed; ``code`` says which check.

    ``tools``, ``disk``, ``pool``, ``capacity``, ``duplicate`` or
    ``marked_for_recovery`` (the task was marked while the launch was checked).
    A deferred continuation is said once per code rather than once per message
    text, since the disk refusal carries live figures that drift on every retry.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Execution:
    """One admitted worker execution, from admission to the provider process's exit.

    The token is the whole identity. A reservation used to be keyed by the
    calling thread and a bound slot by the task (issue #70): two resumes of one
    stopped task could both reserve before either bound, the second binding
    overwrote the first, and a finalizer for an old session released whatever
    slot the task held *now*. Every path that gives a slot back names the
    execution it is giving back, so an old finalizer can never release a newer
    execution's slot, and an execution knows its task from admission — before
    any branch sync, status write, or runner creation — so a duplicate resume
    is refused with no side effects at all.
    """

    token: str
    task_id: int | None
    #: Set once the execution has a runner thread; until then it is pending.
    bound: bool = False


@dataclass
class _SteerLock:
    """One task's steer-delivery lock, and how many deliveries hold or wait for it."""

    lock: threading.RLock = field(default_factory=threading.RLock)
    users: int = 0


def _adapter_for(provider: str):
    if provider == "fake":
        return FakeProvider()
    if provider == "claude":
        return ClaudeAdapter()
    if provider == "codex":
        return CodexAdapter()
    raise SupervisorError(f"unknown provider {provider!r}")


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _clear_stale_registration(base_clone: str | None, path: str | None) -> bool:
    """Clear git's record of ``path`` as a worktree when its folder is gone; True if it was.

    `git worktree prune` removes only registrations whose folder is absent, so a
    worktree that is still on disk is never touched.
    """
    import subprocess
    from pathlib import Path

    if not base_clone or not path or Path(path).exists():
        return False

    def git(*args: str) -> subprocess.CompletedProcess:
        return git_door.run([*args], cwd=base_clone, timeout=60)

    try:
        listed = git("worktree", "list", "--porcelain")
    except (OSError, subprocess.TimeoutExpired):
        return False
    target = os.path.realpath(path)
    registered = any(
        line.startswith("worktree ")
        and os.path.realpath(line[len("worktree ") :].strip()) == target
        for line in listed.stdout.splitlines()
    )
    if not registered:
        return False
    try:
        return git("worktree", "prune").returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _provably_gone(row) -> bool:
    """True when the worker a runner row names is gone, as the per-minute mark sees it.

    No process on the pid at all (what `mm reconcile` checks), or a live process
    whose start time reads and differs from the one the row recorded (the pid was
    reused). A live process the row cannot be compared with (an older row with no
    start time, or `ps` unreadable) is not proven gone, so nothing is marked.
    """
    pid = row["pid"]
    if not _pid_alive(pid):
        return True
    recorded = row["pid_started"] if "pid_started" in row.keys() else None  # noqa: SIM118
    if not recorded:
        return False
    current = procs.process_started(pid)
    return current is not None and current != recorded


def _worker_group_alive(pid: int | None) -> bool:
    """True while ``pid`` is alive and still leads its own process group.

    Every worker is started in its own session, so a live worker's pid is its
    process group id. A pid that no longer leads a group was reused by some
    other process after the worker died, and is never signalled.
    """
    if not _pid_alive(pid):
        return False
    try:
        return os.getpgid(int(pid)) == int(pid)
    except (ProcessLookupError, PermissionError):
        return False


def _signal_group(pid: int, *, runner_signal: str) -> None:
    """Interrupt or kill a worker's process group by its leader's pid."""
    import signal

    sig = signal.SIGINT if runner_signal == "interrupt" else signal.SIGKILL
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(int(pid), sig)


def _start_from_branch(
    worktree_path: str,
    branch: str,
    remote: str = "origin",
    local_source: str | None = None,
) -> str:
    """Move a fresh worktree onto ``branch`` and return the resulting HEAD.

    The branch is looked for in three places, in order: on ``remote`` (the repo's
    forge — for a repo registered from a local path, ``origin`` is that local clone
    and the branch a stack is built on lives on the forge instead); as a local ref
    of the base clone, which every lease worktree shares; and in ``local_source``,
    the lease worktree of the task being stacked on, fetched as a peer.

    The last two are what let a layer start from a parent that has not pushed
    yet. On 2026-09-05 (issue #57) ``--stack-on`` was refused two minutes after
    the parent was dispatched, because only the forge was ever asked — while the
    parent's lease branch sat in the base clone the whole time. Which tip the
    child starts from is recorded as its ``base_sha`` either way; the push comes
    later, with the parent's own delivery.
    """
    import subprocess
    from pathlib import Path

    def git(*args: str) -> subprocess.CompletedProcess:
        return git_door.run([*args], cwd=worktree_path)

    from middle_manager.repos import fetch_branch

    fetched, fetch_error = fetch_branch(worktree_path, remote, branch)
    if fetched:
        target, source = fetched, f"{remote}/{branch}"
    elif git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
        target, source = f"refs/heads/{branch}", f"the local branch {branch}"
    elif (
        local_source
        and Path(local_source).is_dir()
        and (git("fetch", "--quiet", local_source, branch).returncode == 0)
    ):
        target, source = "FETCH_HEAD", f"{branch} in the lease worktree {local_source}"
    else:
        raise SupervisorError(
            f"cannot start from {branch!r}: git fetch {remote} {branch} failed: "
            f"{fetch_error.strip()[:200]}; and no local branch {branch!r} exists in the "
            "base clone either"
        )
    # `--` ends the revisions: a repository can track a file named like a ref
    # (some repositories track a file named FETCH_HEAD), and without it git
    # refuses the reset as ambiguous.
    reset = git("reset", "--hard", "--quiet", target, "--")
    if reset.returncode != 0:
        raise SupervisorError(
            f"cannot start from {branch!r}: git reset --hard onto {source} failed: "
            f"{reset.stderr.strip()[:200]}"
        )
    head = git("rev-parse", "HEAD")
    return head.stdout.strip()


def _lease_worktree_for_branch(conn, branch: str) -> str | None:
    """The lease worktree of the task whose branch this is, if any is recorded."""
    row = conn.execute(
        "SELECT worktree_path FROM tasks WHERE branch = ? ORDER BY id DESC LIMIT 1", (branch,)
    ).fetchone()
    return row["worktree_path"] if row is not None and row["worktree_path"] else None


def _sparse_paths(repo_row) -> list[str] | None:
    """A sparse repository's cone directories for its worktrees; None for a full checkout."""
    from middle_manager.repos import sparse_paths_of

    return sparse_paths_of(repo_row)


#: Where the disk floor in force came from, as a refusal says it.
_FLOOR_SOURCES = {
    "command": "MM_MIN_FREE_GB on this command",
    "environment": "MM_MIN_FREE_GB in the supervisor's environment",
    "config": "config health.min_free_gb",
    "default": "the default floor",
}


def _launch_gates(
    conn,
    *,
    provider: str,
    repo: str | None,
    new_worktree: bool,
    verb: str,
    min_free_gb: object = None,
    by_person: bool = True,
) -> None:
    """Refuse a worker launch that would start broken or starve the machine.

    One function for every launch: a dispatch, `mm resume`, a steer that
    resumes or interrupts, and the supervisor's automatic continuations. These
    checks used to run on dispatch only, so a resume could start a Claude worker
    with no allowed tools, on a full disk, or into a pool with no slot to
    rebuild its worktree in. A refusal happens before any task state changes and
    names a remedy that works from where the launch came; a refused automatic
    continuation stays queued and says why.

    The full disk floor applies only when a worktree must be created or rebuilt.
    A launch into a worktree that exists checks nothing out, so it needs only
    ``preflight.HARD_FLOOR_GB``: a nearly full disk must not stop the manager
    answering a blocked worker. ``min_free_gb`` is the person's own
    ``MM_MIN_FREE_GB``, carried with the request. ``by_person`` is False for the
    supervisor's own continuations, which no command line can override.
    """
    from middle_manager import health, preflight
    from middle_manager.providers.claude import ALLOWED_TOOLS_ENV

    if provider == "claude":
        # A Claude worker with no allowed tools has no shell: it cannot run the
        # suite, commit, or even report progress. That used to happen silently
        # whenever the supervisor was started without MM_CLAUDE_ALLOWED_TOOLS.
        allowed, source = effective_allowed_tools()
        if not allowed:
            if source == ALLOWED_TOOLS_ENV:
                remedy = (
                    f"{ALLOWED_TOOLS_ENV} is set to an empty list in the supervisor's "
                    "environment, and it wins over the config: restart the supervisor from a "
                    "shell where it is unset or names tools (`mm supervisor stop`, then "
                    "`mm supervisor serve --detach`)"
                )
            else:
                remedy = (
                    "restore the profile with `mm config claude --reset`, or set one with "
                    "`mm config claude --allowed-tools 'Read,Edit,Bash(git:*),...'`"
                )
            raise LaunchRefused(
                f"{verb} refused: a claude worker would have no tools at all ({source} is "
                f"empty), so it could not run a command, commit, or report progress; {remedy}",
                code="tools",
            )
    try:
        full, source = preflight.disk_floor(min_free_gb)
    except preflight.FloorError as exc:
        # The request field comes from any socket caller, so it is checked here too.
        raise LaunchRefused(f"{verb} refused: {exc}", code="floor") from exc
    floor = full if new_worktree else preflight.HARD_FLOOR_GB
    free, probe = preflight.free_space()
    if free < floor:
        need = (
            f"a new worktree checkout and dependency install need {floor:g} GB "
            f"({_FLOOR_SOURCES[source]})"
            if new_worktree
            else f"even a launch into the existing worktree needs {floor:g} GB"
        )
        lower = []
        if by_person:
            lower.append(
                f"`{preflight.MIN_FREE_GB_ENV}=<gb>` in front of the same command lowers the "
                "floor for that launch"
            )
        if source == "environment":
            lower.append(
                f"{preflight.MIN_FREE_GB_ENV} is set in the supervisor's environment and wins "
                "over the config; restart the supervisor without it to change the standing floor"
            )
        else:
            lower.append("`mm config health --min-free-gb <gb>` lowers it for every launch")
        raise LaunchRefused(
            f"{verb} refused: only {free:.1f} GB free on the volume holding {probe}; {need}. "
            "Free space with `mm worktree prune`, which reclaims finished tasks' worktrees "
            "(`mm worktree list` shows what each slot holds); or " + "; or ".join(lower),
            code="disk",
        )
    if new_worktree:
        pool = health.pool_capacity(repo, conn=conn)
        if pool["known"] and pool["free_slots"] == 0:
            raise LaunchRefused(
                f"{verb} refused: the worktree pool has no free slot for this worker's "
                "checkout; run `mm worktree prune` to reclaim finished or orphaned worktrees",
                code="pool",
            )


def _needs_new_worktree(task) -> bool:
    """True when a launch must create or rebuild the task's worktree (as `_ensure_worktree`)."""
    from pathlib import Path

    path = task["worktree_path"]
    return not (path and Path(path).is_dir())


def _prove_slot_for_resume(conn, task) -> None:
    """Refuse a resume into a worktree that is not a repository of its own.

    Writes one ``git_write_refused`` event naming the folder and what it holds,
    keeps the lease (the folder may hold the task's only copy of its work) and
    starts nothing.
    """
    worktree = task["worktree_path"]
    task_id = int(task["id"])
    try:
        git_door.prove(worktree, ["commit"])
    except git_door.GitWriteRefused as exc:
        summary = (
            f"task {task_id} was not resumed: its worktree {exc.path} is not a repository "
            f"of its own ({exc.found}); the lease is kept and nothing was started"
        )
        payload = {
            "task_id": task_id,
            "path": exc.path,
            "found": exc.found,
            "command": "resume",
            "summary": summary,
        }
        last = conn.execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (task_id, git_door.REFUSED_EVENT),
        ).fetchone()
        # Said once: a deferred continuation retries the resume on every tick.
        if last is None or json.loads(last["payload"]) != payload:
            store.append_event(conn, kind=git_door.REFUSED_EVENT, payload=payload, task_id=task_id)
        raise LaunchRefused(summary, code="worktree") from None


def _repo_name(conn, task) -> str | None:
    row = conn.execute("SELECT name FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    return row["name"] if row is not None else None


class Supervisor:
    def __init__(self) -> None:
        # A stop's last sweep closed process_group's door in this process; a new
        # supervisor runs commands again (the tests run several in one process).
        process_group.reopen()
        self._lock = threading.Lock()
        #: The tasks whose launch is still being prepared, as the ping reports them:
        #: a copy republished under ``_lock`` each time an execution changes, read
        #: under ``_launching_lock`` alone. ``_lock`` is held across database writes
        #: that can sit in SQLite's busy wait (a turn's ending, admission's ``then``,
        #: an orphan's mark), so the ping never takes it; ``_launching_lock`` is held
        #: for one assignment or one read, never across anything else.
        self._launching_lock = threading.Lock()
        self._launching: tuple[int, ...] = ()
        #: The server's maintenance pass, when one runs (set by the server, read by
        #: `shutdown`, never under a lock): the drain waits for it like a side thread.
        self.maintenance_thread: threading.Thread | None = None
        self._threads: dict[int, threading.Thread] = {}
        self._runners: dict[int, RunnerGuardian] = {}
        self._leases: dict[int, object] = {}
        #: Every admitted execution, pending or bound, by token.
        self._executions: dict[str, _Execution] = {}
        #: Set first thing in `shutdown`: from then on nothing starts a worker, and
        #: what would have is left queued for the next supervisor.
        self._stopping = threading.Event()
        #: Tasks whose failed turn is handing back an untouched worktree right now.
        self._releasing: set[int] = set()
        #: Threads that may start a worker other than the runner threads (the
        #: resume after an interrupt), so a shutdown waits for them too.
        self._side_threads: list[threading.Thread] = []
        #: Runner rows already reported as stuck finishing, so it is said once.
        self._stuck_said: set[str] = set()
        #: One lock per task, held while that task's queued steers are read and
        #: launched, so two deliveries of the same queue (a turn's end, a retry, a
        #: steer that found no turn) never both read it before either launch names
        #: what it carried. Another task's delivery never waits on it: a resume that
        #: leases and fetches for one task once held a steer for every other task
        #: for minutes. A task's entry lives only while a delivery for it is in
        #: flight (see `_steer_delivery`), so the map never outgrows the deliveries
        #: running at once.
        self._steer_locks: dict[int, _SteerLock] = {}
        self._steer_locks_guard = threading.Lock()

    # ------------------------------------------------------------------ #
    # Dispatch
    # ------------------------------------------------------------------ #
    def dispatch_task(
        self,
        *,
        repo: str,
        title: str,
        instructions: str = "",
        provider: str | None = None,
        run_id: int | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        base: str | None = None,
        stack_on: int | None = None,
        prior_attempt: int | None = None,
        brief_path: str | None = None,
        ends_at: str = "done",
        expect_base: str | None = None,
        starting_sha: str | None = None,
        accepted_preflight: list[dict] | None = None,
        preflight_reason: str | None = None,
        min_free_gb: object = None,
        time_limit: str | None = None,
    ) -> dict:
        # A caller that names no provider gets the configured worker provider. It
        # used to get `fake`, which on 2026-09-04 sent a real task to a stub worker
        # that pushed a branch to a live GitHub remote (issue #49). Imported here,
        # not at module scope, so the hermetic suite can substitute its own default.
        from middle_manager.config import default_worker_provider

        provider = provider or default_worker_provider()
        conn = init_db()
        repo_row = store.get_repo(conn, repo)
        if repo_row is None:
            raise SupervisorError(f"repo {repo!r} is not registered (mm repo add)")
        from middle_manager import environment

        try:
            ends_at = environment.validate_ends_at(ends_at)
        except environment.RepoEnvironmentError as exc:
            raise SupervisorError(str(exc)) from exc
        time_limit = _checked_turn_limit(time_limit)

        # A stack is a chain of tasks. Naming the task this one builds on derives
        # the starting branch from its lease, so the manager never has to look up
        # (or misremember) a branch name.
        if stack_on is not None:
            parent = store.get_task(conn, stack_on)
            if parent is None:
                raise SupervisorError(f"cannot stack on task {stack_on}: no such task")
            if not parent["branch"]:
                raise SupervisorError(
                    f"cannot stack on task {stack_on}: it has no branch yet "
                    "(it never got a worktree, so there is nothing to build on)"
                )
            if base and base != parent["branch"]:
                raise SupervisorError(
                    f"--stack-on {stack_on} means starting from {parent['branch']!r}, but "
                    f"--base says {base!r}; pass one or the other"
                )
            base = parent["branch"]

        # Whether another task in this repository is already adding a database
        # migration. Read before this task's row exists, so nothing has to filter
        # it back out, and never allowed to fail a dispatch: it is a suggestion.
        migration_advisory = None
        try:
            from middle_manager import migrations as _migrations

            migration_advisory = _migrations.dispatch_advisory(conn, repo_row, stack_on=stack_on)
        except Exception:  # noqa: BLE001 - an advisory never costs the dispatch
            migration_advisory = None

        # Sequencing (issue #97): two workers on the same files off the same head,
        # or a child stacked on a parent with nothing on its branch yet, are refused
        # here, before any task state exists, unless waved through on the record.
        overlap_advisory, touched = self._sequencing_checks(
            conn, repo_row, instructions, base=base, stack_on=stack_on, accepted=accepted_preflight
        )

        # Validate the task packet contract before doing any work.
        packet = {
            "title": title,
            "repo": repo,
            "instructions": instructions,
            "provider": provider,
            "model": model,
            "reasoning": reasoning,
            "run_id": run_id,
        }
        try:
            validate_task(packet)
        except SchemaError as exc:
            raise SupervisorError(f"invalid task packet: {exc}") from exc

        # Enforce the hard worker ceiling for real providers (runtime, not prompt),
        # after routing has picked a tier for a brief the caller left unpinned.
        routing: dict | None = None
        if provider in ("claude", "codex"):
            model, reasoning, routing = self._route_and_enforce(
                provider, model, reasoning, instructions
            )
        _launch_gates(
            conn,
            provider=provider,
            repo=repo,
            new_worktree=True,
            verb="dispatch",
            min_free_gb=min_free_gb,
        )

        execution = self._admit(conn, limit=self._max_concurrent(provider), task_id=None)
        try:
            return self._launch_dispatched(
                conn,
                execution,
                repo_row=repo_row,
                repo=repo,
                title=title,
                instructions=instructions,
                provider=provider,
                run_id=run_id,
                model=model,
                reasoning=reasoning,
                base=base,
                stack_on=stack_on,
                touched=touched,
                migration_advisory=migration_advisory,
                overlap_advisory=overlap_advisory,
                routing=routing,
                prior_attempt=prior_attempt,
                brief_path=brief_path,
                ends_at=ends_at,
                time_limit=time_limit,
                trust={
                    "expect_base": expect_base,
                    "starting_sha": starting_sha,
                    "accepted": accepted_preflight or [],
                    "reason": preflight_reason,
                },
            )
        except BaseException:
            # Whatever failed — the lease, the branch, provisioning, the adapter's
            # argv, the thread — this execution is over and its slot goes back.
            self._release(execution)
            raise

    def _sequencing_checks(
        self, conn, repo_row, instructions: str, *, base, stack_on, accepted
    ) -> tuple[str | None, list[str]]:
        """Refuse an empty stack parent or overlapping in-flight work, unless accepted.

        An accepted check has the refusal it waved through written into its
        ``accepted`` entry, so the ``preflight_accepted`` event records it. Returns
        the accepted overlap text (for the caller to print) and the brief's paths.
        """
        from middle_manager import overlap as _overlap
        from middle_manager import preflight as _preflight
        from middle_manager import repos as _repos

        entries = {a["check"]: a for a in accepted or []}

        def refuse_or_record(check: str, text: str | None) -> str | None:
            if text is None:
                return None
            if check not in entries:
                raise SupervisorError(f"dispatch refused: {text}")
            entries[check]["overridden"] = text
            return text

        parent = store.get_task(conn, stack_on) if stack_on is not None else None
        if parent is None and base:
            found = _overlap.task_for_branch(conn, repo_row["id"], base)
            parent = found if found is not None and _overlap.is_in_flight(found) else None
        if parent is not None:
            refuse_or_record(
                "empty-parent",
                _preflight.empty_parent_refusal(
                    parent,
                    local_path=repo_row["local_path"],
                    remote=_repos.upstream_remote(repo_row),
                ),
            )
        touched = _overlap.touched_paths(instructions, repo_row["local_path"])
        text = refuse_or_record(
            "overlap",
            _overlap.dispatch_refusal(conn, repo_row, touched, stack_on=stack_on, base=base),
        )
        return (f"overlap accepted on the record: {text}" if text else None), touched

    def _launch_dispatched(
        self,
        conn,
        execution: _Execution,
        *,
        repo_row,
        repo: str,
        title: str,
        instructions: str,
        provider: str,
        run_id: int | None,
        model: str | None,
        reasoning: str | None,
        base: str | None,
        stack_on: int | None,
        touched: list[str],
        migration_advisory: str | None,
        overlap_advisory: str | None,
        ends_at: str,
        routing: dict | None = None,
        prior_attempt: int | None = None,
        brief_path: str | None = None,
        trust: dict | None = None,
        time_limit: str | None = None,
    ) -> dict:
        if run_id is None:
            run_id = store.create_run(conn, title)

        task_id = store.add_task(
            conn,
            run_id=run_id,
            title=title,
            repo_id=repo_row["id"],
            provider=provider,
            model=model,
            reasoning=reasoning,
            ends_at=ends_at,
        )
        if time_limit:
            # Every turn of this task, resumes included, runs under it.
            store.set_task_env(conn, task_id, TURN_LIMIT_KEY, time_limit, source="dispatch")
        with self._lock:
            execution.task_id = task_id  # so a stop can name a launch still in flight
            self._publish_launching_locked()
        # Everything durable about the task is settled before the lease, which on a
        # large sparse repository can outlast the caller's socket timeout. On
        # 2026-12-02 a dispatch timed out while leasing and the supervisor never
        # finished it: the brief had only ever been archived by `mm dispatch` after
        # a reply that never came, so `mm resume` started a worker with a title and
        # no instructions. The archive is the copy a fresh-start resume sends.
        brief_archived = None
        if instructions.strip():
            from middle_manager import preflight as _preflight

            # A disk that cannot take the copy must not leave a half-made task behind.
            with contextlib.suppress(OSError):
                brief_archived = str(_preflight.archive_brief(repo, task_id, instructions))
        # What the work builds on is durable too: a first start from `mm resume` has
        # only the row to learn it from, and without it would start from main.
        store.update_task_fields(conn, task_id, stacked_on=base, stacked_on_task=stack_on)
        # This execution now names its task, so a resume while the lease is still
        # being cut is refused at admission instead of starting a second worker.
        with self._lock:
            execution.task_id = task_id
            self._publish_launching_locked()

        # The task row exists first because the lease's branch name carries the
        # task id. If no worktree can be leased, the row must not linger as a
        # `requested` task with no runner: mark it failed with the reason, and
        # surface that reason to the caller instead of a bare "dispatch failed".
        lease_mgr = LeaseManager()
        try:
            lease = lease_mgr.acquire(
                repo_path=repo_row["local_path"],
                repo_id=repo_row["id"],
                task_id=task_id,
                sparse_paths=_sparse_paths(repo_row),
            )
        except LeaseError as exc:
            _fail_dispatch(
                conn,
                task_id,
                run_id,
                "error",
                {"task_id": task_id, "summary": f"no worktree lease: {exc}"},
            )
            raise SupervisorError(f"task {task_id}: no worktree lease: {exc}") from exc
        if lease.sparse_warning:
            # A sparse repo's worktree that is not sparse still works, but it is never
            # silent: the event is durable and dispatch prints it.
            store.append_event(
                conn,
                kind="warning",
                payload={"task_id": task_id, "summary": lease.sparse_warning},
                run_id=run_id,
                task_id=task_id,
            )
        base_sha = lease.base_sha
        # Stacked work starts from the exact tip of the branch it builds on, not
        # from the repo's base. A worker cannot be redirected after it starts,
        # and a wrong starting commit cost a dispatch on 2026-08-30. A default
        # dispatch starts from the forge's default branch the same way: a reused
        # pool slot is parked wherever its last task left it, and on 2026-09-18
        # that refused a correct dispatch at the lease check. No forge, no reset.
        start_branch = base
        if not start_branch and repo_row["forge_url"]:
            start_branch = repo_row["default_branch"] or "main"
        if start_branch:
            try:
                from middle_manager import repos as _repos

                base_sha = _start_from_branch(
                    lease.worktree_path,
                    start_branch,
                    _repos.upstream_remote(repo_row),
                    local_source=_lease_worktree_for_branch(conn, base) if base else None,
                )
            except SupervisorError as exc:
                _fail_dispatch(
                    conn, task_id, run_id, "error", {"task_id": task_id, "summary": str(exc)}
                )
                with self._lock:
                    self._leases[task_id] = (lease, repo_row["local_path"])
                with contextlib.suppress(Exception):
                    self.release_task_lease(task_id, remove_branch=True)
                raise
        # The lease must sit on the base `mm dispatch` resolved from the forge, or
        # the worker starts on a commit nobody meant (issue #95; tasks 214, 215).
        trust = trust or {}
        accepted = {a["check"]: a.get("overridden") for a in trust.get("accepted") or []}
        from middle_manager import preflight as _preflight

        refusal = _preflight.lease_refusal(
            lease.worktree_path,
            expect_base=trust.get("expect_base"),
            starting_sha=trust.get("starting_sha"),
        )
        if refusal is not None and "lease" not in accepted:
            _fail_dispatch(
                conn,
                task_id,
                run_id,
                "preflight_refused",
                {
                    "task_id": task_id,
                    "check": "lease",
                    "expected": refusal.expected,
                    "actual": refusal.actual,
                    "summary": refusal.message,
                },
            )
            with self._lock:
                self._leases[task_id] = (lease, repo_row["local_path"])
            with contextlib.suppress(Exception):
                self.release_task_lease(task_id, remove_branch=True)
            raise SupervisorError(f"task {task_id}: dispatch refused: {refusal.message}")
        if refusal is not None:
            accepted["lease"] = refusal.message
        for check, overridden in accepted.items():
            store.append_event(
                conn,
                kind="preflight_accepted",
                payload={
                    "task_id": task_id,
                    "check": check,
                    "reason": trust.get("reason"),
                    "overridden": overridden,
                    "summary": f"preflight check {check} accepted: {trust.get('reason')}",
                },
                run_id=run_id,
                task_id=task_id,
            )
        store.update_task_fields(
            conn,
            task_id,
            base_sha=base_sha,
            branch=lease.branch,
            ends_at=ends_at,
            worktree_path=lease.worktree_path,
            lease_id=lease.id,
            stacked_on=base,
            stacked_on_task=stack_on,
        )
        # What this brief says it touches, kept for the next dispatch to compare
        # against before this worker has written a line.
        with contextlib.suppress(Exception):
            from middle_manager import overlap as _overlap

            _overlap.record_touches(conn, task_id, touched)
        store.append_event(
            conn,
            kind="dispatched",
            payload={
                "task_id": task_id,
                "title": title,
                "provider": provider,
                "lease": lease.id,
                "stacked_on": base,
                "stacked_on_task": stack_on,
                "routing": routing,
            },
            run_id=run_id,
            task_id=task_id,
        )

        # Give the worktree whatever head start this repo has configured — a reused
        # virtualenv from the base clone, a provision command — before the worker
        # starts. Opt-in per repo; a repo with nothing configured does nothing here,
        # and a hook that fails costs the head start, never the dispatch.
        from middle_manager.worktree.provision import provision_worktree

        provision_worktree(
            repo_row,
            lease.worktree_path,
            task_id=task_id,
            run_id=run_id,
            conn=conn,
        )

        # Point the worker at this repo's shared memory (learnings + progress log) so
        # it uses and updates it — which is also how the manager follows progress
        # without interrupting. Seeding is idempotent; files already exist from add.
        from middle_manager import memory

        memory.seed_repo_memory(repo)

        # The facts about this repository's environment that cost workers cycles
        # when briefs carried them by hand (issue #60): the evidence directory
        # inside the worktree, the local gate versus CI's full suite, a private
        # database stack assigned to this task, and the push-hook policy. Settled
        # here, recorded on the task, and rendered into the worker's prompt.
        from middle_manager import environment, prior_attempts

        # A re-dispatch — the same objective a closed or failed task in this
        # repository carried, or one named by --prior-attempt — tells the worker
        # how the last try ended, in the block, before it plans (issue #79).
        prior = None
        with contextlib.suppress(Exception):
            prior = prior_attempts.for_dispatch(
                conn, repo_row["id"], title, explicit=prior_attempt, brief_path=brief_path
            )
        if prior is not None and prior.task_id == task_id:
            prior = None
        # Which brief file this task came from, so the next attempt at the same
        # plan position finds this one even after the brief is retitled.
        with contextlib.suppress(Exception):
            prior_attempts.record_brief_path(conn, task_id, brief_path)
        prepared = environment.prepare(
            conn,
            repo_row,
            task_id=task_id,
            worktree=lease.worktree_path,
            branch=lease.branch,
            prior_attempt=prior,
            ends_at=ends_at,
        )
        if prior is not None:
            store.update_task_fields(conn, task_id, prior_attempt_task=prior.task_id)
            store.append_event(
                conn,
                kind="prior_attempt_noted",
                payload={
                    "task_id": task_id,
                    "prior_task": prior.task_id,
                    "prior_status": prior.status,
                    "reason": prior.reason,
                    "summary": f"task {task_id} retries {prior.describe()}",
                },
                run_id=run_id,
                task_id=task_id,
            )
        if prepared.compose_project:
            store.append_event(
                conn,
                kind="environment_assigned",
                payload={
                    "task_id": task_id,
                    "compose_project": prepared.compose_project,
                    "db_port": prepared.db_port,
                    "evidence_path": prepared.evidence_path,
                    "summary": (
                        f"task {task_id} owns compose project {prepared.compose_project}"
                        + (f" on port {prepared.db_port}" if prepared.db_port else "")
                        + "; the block in its brief carries the override recipe"
                    ),
                },
                run_id=run_id,
                task_id=task_id,
            )

        spec = TaskSpec(
            task_id=task_id,
            title=title,
            instructions=instructions,
            worktree_path=lease.worktree_path,
            base_sha=base_sha or "",
            provider=provider,
            model=model,
            reasoning=reasoning,
            run_id=run_id,
            branch=lease.branch,
            memory_preamble=memory.worker_context(repo, task_id=task_id, ends_at=ends_at),
            environment=prepared.block,
            evidence_dir=environment.task_evidence_dir(
                conn, task_id, repo_row, checkout=lease.worktree_path
            ),
            secret_names=environment.for_repo(repo_row).secret_names,
            process_env=prepared.process_env or {},
        )
        adapter = _adapter_for(provider)
        runner = RunnerGuardian(adapter)
        runner.stopping = self._stopping

        with self._lock:
            self._runners[task_id] = runner
            self._leases[task_id] = (lease, repo_row["local_path"])

        thread = guarded_thread(
            f"task-{task_id}-runner",
            self._run_task,
            runner,
            spec,
            execution=execution,
            task_id=task_id,
            run_id=spec.run_id,
        )
        with self._lock:
            self._threads[task_id] = thread
        self._bind(execution, task_id)
        thread.start()

        return {
            "run_id": run_id,
            "task_id": task_id,
            "lease_id": lease.id,
            "branch": lease.branch,
            "worktree_path": lease.worktree_path,
            "migration_advisory": migration_advisory,
            "compose_project": prepared.compose_project,
            "db_port": prepared.db_port,
            "evidence_path": prepared.evidence_path,
            "overlap_advisory": overlap_advisory,
            "routing": routing,
            "prior_attempt": prior.task_id if prior is not None else None,
            "ends_at": ends_at,
            "sparse_advisory": lease.sparse_warning,
            "brief_archived": brief_archived,
        }

    def _route_and_enforce(
        self, provider: str, model: str | None, reasoning: str | None, instructions: str
    ) -> tuple[str, str, dict]:
        """Pick the tier for a fresh dispatch, then prove it is within the ceiling."""
        from middle_manager import routing as _routing

        try:
            config = load_config()
        except ConfigError as exc:
            raise SupervisorError(f"run `mm setup` first: {exc}") from exc
        chosen = _routing.route(
            config, provider=provider, instructions=instructions, model=model, reasoning=reasoning
        )
        model, reasoning = self._resolve_and_enforce(provider, chosen.model, chosen.reasoning)
        return (
            model,
            reasoning,
            {"model": model, "reasoning": reasoning, "tier": chosen.tier, "rule": chosen.rule},
        )

    def _resolve_and_enforce(
        self, provider: str, model: str | None, reasoning: str | None
    ) -> tuple[str, str]:
        """Resolve worker profile and enforce the ceiling (runtime, not prompt).

        Omitted choices use the configured worker defaults. Every real execution
        therefore reaches the provider with a concrete, persisted profile rather
        than inheriting an account or CLI default.
        """
        try:
            config = load_config()
        except ConfigError as exc:
            raise SupervisorError(f"run `mm setup` first: {exc}") from exc

        default = choose_worker(config)
        model = model or default.model
        reasoning = reasoning or default.reasoning

        try:
            enforce_ceiling(config, WorkerProfile(provider, model, reasoning))
        except CeilingError as exc:
            raise SupervisorError(f"worker ceiling: {exc}") from exc
        return model, reasoning

    def _max_concurrent(self, provider: str) -> int:
        """Read the configured active-execution bound.

        Hermetic fake-provider tests historically require no config; they receive
        the schema default. Real providers remain fail-closed in profile resolution.
        """
        try:
            return load_config().worker.max_concurrent
        except ConfigError as exc:
            from middle_manager.paths import config_path

            if provider == "fake" and not config_path().exists():
                from middle_manager.config import WorkerCeiling

                return WorkerCeiling().max_concurrent
            raise SupervisorError(f"run `mm setup` first: {exc}") from exc

    def _duplicate_refusal(self, task_id: int, live) -> str | None:
        """Why a resume of ``task_id`` would duplicate an execution, or None."""
        mine = [row for row in live if row["task_id"] == task_id]
        if any(self._recording_here(row, locked=True) for row in mine):
            task = store.get_task(init_db(), task_id)
            run_id = task["run_id"] if task is not None else "<run id>"
            return (
                f"task {task_id}'s worker exited and its turn is still being recorded "
                f"(committing, pushing); refusing a duplicate resume. `mm wait {run_id}` "
                "(its run), then resume"
            )
        if any(e.task_id == task_id for e in self._executions.values()):
            return (
                f"task {task_id} already has a pending or live execution; refusing a duplicate "
                "resume"
            )
        if mine:
            return f"task {task_id} already has a live execution; refusing a duplicate resume"
        return None

    def _admit_resume(self, conn, *, limit: int, task_id: int, **kwargs) -> _Execution:
        """Admit a resume, waiting out a pristine release that began meanwhile."""
        deadline = time.monotonic() + self.RELEASE_WAIT_SECONDS
        while True:
            try:
                return self._admit(conn, limit=limit, task_id=task_id, **kwargs)
            except LaunchRefused as exc:
                if exc.code != "releasing" or time.monotonic() >= deadline:
                    raise
                self._wait_for_release(task_id, deadline=deadline)

    def _admit(
        self,
        conn,
        *,
        limit: int,
        task_id: int | None,
        ignore_runner_ids: frozenset = frozenset(),
        then=None,
        seen_status: str | None = None,
    ) -> _Execution:
        """Atomically admit one execution, or refuse with nothing changed.

        Normal operation uses one manager-owned :class:`Supervisor` per
        ``MM_HOME`` (enforced by the server's owner lock). The short mutex here
        protects admission inside that process; this is not a distributed
        scheduler. Persisted starting/running rows from an earlier supervisor
        are counted conservatively until reconciliation marks them otherwise.
        A resume names its task at admission, so a second resume of the same
        task — pending or live — is refused here, before any side effect.
        ``ignore_runner_ids`` are rows ``then`` closes once every check has passed
        (a pid a person said is not the worker), still under the lock.

        ``seen_status`` is the task's status as the caller read it before its
        checks. A task that has become `needs_recovery` since was just marked for
        recovery (`mark_orphans` decides and writes under this same lock), and the
        launch is refused rather than started over that mark.
        """
        with self._lock:
            if self._stopping.is_set():
                raise LaunchRefused(
                    "the supervisor is stopping, so no worker is started; anything queued "
                    "stays queued and is tried again when the supervisor next starts",
                    code="stopping",
                )
            if task_id is not None and task_id in self._releasing:
                raise LaunchRefused(
                    f"task {task_id}'s failed turn is handing back its untouched worktree right "
                    "now, so nothing was started; run the command again in a moment, and the "
                    "resume rebuilds the worktree",
                    code="releasing",
                )
            if task_id is not None and seen_status not in (None, *NO_AUTOMATIC_LAUNCH):
                marked = _just_marked_for_recovery(conn, task_id)
                if marked is not None:
                    raise LaunchRefused(marked, code="marked_for_recovery")
            live = [r for r in store.live_runners(conn) if r["id"] not in ignore_runner_ids]
            if task_id is not None:
                refused = self._duplicate_refusal(task_id, live)
                if refused is not None:
                    raise LaunchRefused(refused, code="duplicate")

            # A bound execution and its runner row describe the same process, so
            # count that pair once. Extra live rows for the same task remain
            # counted: they are still consuming provider capacity.
            bound_tasks = [e.task_id for e in self._executions.values() if e.bound]
            persisted = len(live)
            for active_task in bound_tasks:
                if any(row["task_id"] == active_task for row in live):
                    persisted -= 1
            active = len(self._executions) + persisted
            if active >= limit:
                raise LaunchRefused(
                    f"worker capacity is full ({active}/{limit} active); retry after a worker "
                    "exits",
                    code="capacity",
                )
            if then is not None:
                then()
            execution = _Execution(token=uuid.uuid4().hex[:12], task_id=task_id)
            self._executions[execution.token] = execution
            self._publish_launching_locked()
            return execution

    def _bind(self, execution: _Execution, task_id: int) -> None:
        """Attach the runner thread's identity: from here the slot is this task's process."""
        with self._lock:
            if self._executions.get(execution.token) is not execution:
                raise SupervisorError("execution slot was released before worker launch")
            execution.task_id = task_id
            execution.bound = True
            self._publish_launching_locked()

    def _release(self, execution: _Execution | None) -> None:
        """Give this execution's slot back. Idempotent; never touches another execution."""
        if execution is None:
            return
        with self._lock:
            self._release_locked(execution)

    def _release_locked(self, execution: _Execution | None) -> None:
        """`_release`, for a caller that already holds ``self._lock``."""
        if execution is not None and self._executions.get(execution.token) is execution:
            del self._executions[execution.token]
            self._publish_launching_locked()

    def _publish_launching_locked(self) -> None:
        """Republish the launching tasks for the ping; the caller holds ``_lock``.

        Lock order: ``_lock``, then ``_launching_lock``, never the reverse.
        """
        launching = tuple(
            sorted(
                e.task_id
                for e in self._executions.values()
                if e.task_id is not None and not e.bound
            )
        )
        with self._launching_lock:
            self._launching = launching

    def launching(self) -> list[int]:
        """The tasks whose launch is still being prepared (leasing, syncing), for the ping.

        Read without ``_lock``: the ping answers while a turn's ending, an
        admission or an orphan's mark holds that lock across a database write.
        """
        with self._launching_lock:
            return list(self._launching)

    @contextlib.contextmanager
    def _turn_ending(self, execution: _Execution | None):
        """The context a write that ends a turn runs in: release first, then the write.

        A status a resume acts on (`blocked`, `worker_stopped`, `failed`) must never
        be visible while this turn's execution still holds the task, or a resume
        sent the moment it reads so is refused as a duplicate. So the execution is
        given back and the ending written under one hold of the lock, in that order:
        whoever has seen the new status finds no execution, and admission, which
        takes the same lock, never looks between the two. A look that does not
        take the lock (a resume's early check) still finds the turn's live,
        finishing row there, and is told the turn is still being recorded. The
        block holds only the one transaction (``store.end_turn`` with the
        ending's events, or closing the row): no git, no network.

        Lock order: this lock first, then the database, never the reverse. The
        write inside can wait on SQLite's busy timeout (the ``sqlite3.connect``
        default of 5 s; `state.db.connect` sets none), and holds this lock while
        it waits, which is safe only because no path holds an open write
        transaction and then asks for this lock: every store helper commits
        before it returns, and the supervisor's own raw writes commit at once.
        Keep it so. On a turn's end the provider process
        is already reaped (and a launch that never started had none), so the slot
        freed here is one nothing uses any more; a crashed runner's slot was given
        back by `_run_task`'s backstop before, as it always was.
        """
        with self._lock:
            self._release_locked(execution)
            yield

    #: How long a resume waits for a pristine release of its task to finish.
    RELEASE_WAIT_SECONDS = 10.0

    def _wait_for_release(self, task_id: int, *, deadline: float | None = None) -> None:
        if deadline is None:
            deadline = time.monotonic() + self.RELEASE_WAIT_SECONDS
        while time.monotonic() < deadline:
            with self._lock:
                if task_id not in self._releasing:
                    return
            time.sleep(0.02)

    def _admissions_in_flight(self) -> bool:
        """True while an admitted execution has not yet started its runner thread."""
        with self._lock:
            for execution in self._executions.values():
                if not execution.bound:
                    return True
                thread = self._threads.get(execution.task_id)
                if thread is not None and thread.ident is None:
                    return True
        return False

    def _active_executions(self) -> list[dict]:
        with self._lock:
            return [
                {"token": e.token, "task_id": e.task_id, "bound": e.bound}
                for e in self._executions.values()
            ]

    def resume_task(
        self,
        task_id: int,
        message: str | None = None,
        *,
        continuation: dict | None = None,
        ends_at: str | None = None,
        force_unreviewed: str | None = None,
        plan_gate: bool = True,
        plan_via: str = "resume",
        min_free_gb: object = None,
        not_the_worker: int | None = None,
    ) -> dict:
        """Resume a task's provider session (blocked-worker resume / checkpoint steer).

        ``continuation`` names what this resume delivers — the queued steer
        events, or the stored answer — and is written into the ``resumed`` event
        before the runner thread starts. That event is the durable proof of
        consumption (issue #71): a steer or answer counts as delivered when, and
        only when, a launch carrying it was recorded.

        ``plan_gate`` refuses a resume while the newest note is an unreviewed plan
        (see :mod:`middle_manager.plan_review`); the supervisor's own continuations,
        which deliver something already accepted, pass it off. A refusal, for any
        reason, changes nothing: ``--force-unreviewed`` is recorded only once the
        launch is admitted.
        """
        conn = init_db()
        task = store.get_task(conn, task_id)
        if task is None:
            raise SupervisorError(f"task {task_id} not found")
        if continuation is not None and task["status"] in NO_AUTOMATIC_LAUNCH:
            # The supervisor's own continuations (a queued steer, a stored answer)
            # never start a task whose worker vanished: a person looks first, and
            # their `mm resume` carries what was queued.
            raise LaunchRefused(
                f"task {task_id} is {task['status']}: nothing starts it but a person "
                f"(`mm resume {task_id}`, which carries what is queued for it)",
                code="needs_recovery",
            )
        # A closed or cancelled task is over: resuming it (or steering it, which
        # resumes) would lease a worktree again for work the manager ended.
        if task["status"] in ("closed", "cancelled"):
            raise SupervisorError(
                f"task {task_id} is {task['status']}; it is over and is not resumed. "
                "Dispatch a new task, or reopen this one first with "
                f'`mm task set-status {task_id} worker_stopped --note "..."`'
            )
        forced = _plan_gate(conn, task_id, force_unreviewed) if plan_gate else None
        # Past an unreviewed plan there is no review to carry, and the worker was
        # told to wait for one: say it goes ahead, rather than send it nothing.
        if forced is not None and not (message or "").strip():
            message = f"Your plan was not reviewed ({forced}); go ahead with it as planned."
        from middle_manager import environment

        resolved_ends_at = ends_at or (
            task["ends_at"] if "ends_at" in task.keys() else "done"  # noqa: SIM118
        )
        try:
            resolved_ends_at = environment.validate_ends_at(resolved_ends_at)
        except environment.RepoEnvironmentError as exc:
            raise SupervisorError(str(exc)) from exc
        from middle_manager.config import default_worker_provider

        # A worker that is blocked on something (the task is blocked, or its turn
        # failed or stopped after a blocked note) is waiting for an answer. A bare
        # resume would send it back with nothing, so it is refused and pointed at the
        # answer instead. The note can be a statement (a scope conflict, a missing
        # prerequisite) as well as a question, so it is shown as "Blocked".
        if not (message or "").strip() and continuation is None:
            from middle_manager import turn_end

            note = (
                turn_end.pending_question(conn, task_id)
                if task["status"] in ANSWERABLE_STATUSES
                else None
            )
            if task["status"] == "blocked" or note is not None:
                raise SupervisorError(
                    f"task {task_id} is waiting on you. Blocked: {note or 'no note given'}. "
                    f'Answer it with `mm answer {task_id} --answer "..."` (recorded and '
                    "reused), or resume with --message to say something else"
                )
        provider = task["provider"] or default_worker_provider()
        model, reasoning = task["model"], task["reasoning"]
        if provider in ("claude", "codex"):
            model, reasoning = self._resolve_and_enforce(provider, model, reasoning)
        # A failed turn handing back its untouched worktree takes tens of
        # milliseconds; a resume asked for in that moment waits for it (outside
        # the lock) and then rebuilds the worktree. Admission refuses the task
        # while it is still marked, so a hung git ends in a refusal, not a hang.
        self._wait_for_release(task_id)
        # A live process that cannot be proven to be the worker may still be it:
        # nothing is resumed beside it until a person has checked the pid. A pid
        # the person names is cleared only once every other check has passed,
        # inside admission, so a refused resume changes nothing.
        unproven, cleared = self._find_unproven(conn, task, not_the_worker=not_the_worker)
        if unproven:
            raise LaunchRefused(
                _unproven_refusal(task_id, unproven, "nothing was resumed beside it"),
                code="unproven",
            )
        # A row whose process is gone and that no thread here holds is not a live
        # execution: it is closed, and the resume carries on.
        self._close_gone_rows(conn, task)
        ignore = frozenset({cleared["id"]}) if cleared is not None else frozenset()
        # A live execution is the truest answer to a duplicate resume, and costs
        # nothing, so it comes before the gates. `_admit` checks it again, atomically.
        duplicate = self._duplicate_refusal(
            task_id, [r for r in store.live_runners(conn) if r["id"] not in ignore]
        )
        if duplicate is not None:
            raise LaunchRefused(duplicate, code="duplicate")
        # Every launch passes the gates a dispatch does: a resume, a steer and the
        # supervisor's own continuations all come through here.
        _launch_gates(
            conn,
            provider=provider,
            repo=_repo_name(conn, task),
            new_worktree=_needs_new_worktree(task),
            verb="resume",
            min_free_gb=min_free_gb,
            by_person=continuation is None,
        )
        # Admission names the task: a second resume of this task is refused right
        # here, before the worktree is rebuilt or synced, before any status write.
        then = None
        if cleared is not None:

            def then() -> None:
                self._clear_unproven(conn, task, cleared, command="resume")

        execution = self._admit_resume(
            conn,
            limit=self._max_concurrent(provider),
            task_id=task_id,
            ignore_runner_ids=ignore,
            then=then,
            seen_status=task["status"],
        )
        try:
            launched = self._launch_resumed(
                conn,
                execution,
                task,
                provider=provider,
                model=model,
                reasoning=reasoning,
                message=message,
                continuation=continuation,
                ends_at=resolved_ends_at,
            )
        except BaseException:
            self._release(execution)
            raise
        if forced is not None:
            # Said once the worker is running on the unreviewed plan, never for a
            # launch that was refused (the worktree sync, a close mid-resume).
            _record_forced(conn, task_id, forced, via=plan_via)
        return launched

    def _launch_resumed(
        self,
        conn,
        execution: _Execution,
        task,
        *,
        provider: str,
        model: str | None,
        reasoning: str | None,
        message: str | None,
        continuation: dict | None = None,
        ends_at: str = "done",
    ) -> dict:
        task_id = int(task["id"])
        sess = conn.execute(
            "SELECT * FROM sessions WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        session_id = sess["provider_session_id"] if sess else None
        # A task whose turn ended mid-gate is resumed with what was cut short, not
        # with silence: a bare resume used to hand the worker no reason at all, and
        # a worker that does not know what it left unfinished repeats the ending.
        from middle_manager import turn_end

        pull_request = turn_end.open_pull_request(conn, task)
        if message is None:
            recorded = turn_end.latest_stop_verdict(conn, task_id)
            # A worker that stopped after its plan note was told to wait for the
            # plan review; that review is all it should hear, not "you were cut
            # short, finish".
            if (
                recorded is not None
                and task["status"] == turn_end.WORKER_STOPPED
                and recorded.phase != "plan"
            ):
                message = recorded.resume_message(pull_request=pull_request)
        # Review feedback the worker has not heard yet rides this resume: a bare
        # resume after request-changes used to send nothing at all (issue #102).
        # A person's resume carries what was queued for the task and never sent (a
        # steer whose turn ended under another supervisor, or whose delivery was
        # refused): the worker hears it now, not after this whole turn.
        if continuation is None:
            pending = self._pending_checkpoint_steers(conn, task_id)
            if pending:
                included, dropped = _split_replaced(pending)
                queued = _compose_checkpoint(included)
                message = (
                    f"{message}\n\nAlso queued for you and not yet delivered:\n{queued}"
                    if message
                    else queued
                )
                continuation = {
                    "steer_events": [event_id for event_id, _ in included],
                    "superseded_steer_events": [event_id for event_id, _ in dropped],
                    "steers_carried_by": "resume",
                }
        from middle_manager import plan_review

        message, feedback = plan_review.compose_message(conn, task_id, message)
        # Workers never push, but once the branch backs an open pull request a push
        # would land unreviewed commits on it, so every resume says so outright —
        # the harness holds its own push back the same way.
        if pull_request:
            hold = turn_end.hold_push_line(task["branch"], pull_request)
            message = f"{message}\n\n{hold}" if message else hold
        # The worktree may be gone: a failed worker's pristine lease is handed
        # back, and a prune can take a slot. The task is still resumable, so it
        # gets its checkout back before anything tries to run in it (issue #58).
        rebuilt = self._ensure_worktree(conn, task)
        if rebuilt is not None:
            task = store.get_task(conn, task_id)
        lifecycle.require_live_lease(conn, task_id, error_type=SupervisorError)
        # A live lease whose slot has lost its .git since it was granted is no
        # worktree: a worker started there would commit into whatever repository
        # is above it. Proved before anything starts; refused, it keeps the lease
        # and says why once.
        _prove_slot_for_resume(conn, task)
        # A cascade may have rewritten this task's branch while it was stopped.
        # Resuming a worker into a worktree that is behind its own remote ends in
        # a force-push over the cascade, so the worktree is moved onto the remote
        # first — or the resume is refused when both sides hold commits.
        from middle_manager import stacks

        try:
            stacks.sync_worktree_with_remote(task_id)
        except stacks.StackError as exc:
            raise SupervisorError(str(exc)) from exc
        # Any runner still attached to the old session is retired here: it is no
        # longer the task's worker, and its (usually nonzero) exit must not land on
        # the task after this resume. Then say the truth about the task *now* —
        # it is being worked again, not `failed` from the session we just replaced.
        superseded = store.supersede_runners(conn, task_id, reason="resume")
        if not store.set_task_status(conn, task_id, "in_progress"):
            # Closed while this resume was rebuilding or syncing the worktree.
            with contextlib.suppress(lifecycle.LifecycleError):
                lifecycle.release_task_lease(task_id, reason="task closed during a resume")
            raise SupervisorError(f"task {task_id} was closed while it was being resumed")
        store.update_task_fields(conn, task_id, model=model, reasoning=reasoning, ends_at=ends_at)
        task = store.get_task(conn, task_id)

        # A continuation replaces the worker's instructions for the turn. It
        # carries the brief's Goals, Intent, In scope and Out of scope with it, so
        # a steer or answer never silently erases a boundary (issue #77).
        from middle_manager import environment

        finish = environment.finish_instruction(task_id, ends_at)
        terminal_message = (
            f"{message}\n\nTerminal instruction: {finish}"
            if message
            else f"Terminal instruction: {finish}"
        )
        packet, scope_preserved = _self_contained(conn, task, terminal_message)
        repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        process_env = (
            environment.task_process_env(conn, repo_row, task_id) if repo_row is not None else {}
        )
        # No worker session exists to continue: a dispatch that never got as far as
        # starting one, or a launch that died before the provider named a session
        # (a rejected model, a logged-out CLI, an interrupt in the first second).
        # This launch starts a new session with no memory of the task, so it gets
        # what a dispatch would have handed it — the whole archived brief, the repo
        # memory and the environment block — not a continuation.
        fresh = _fresh_start(conn, task, repo_row, message, ends_at) if not session_id else None
        if fresh is not None:
            packet, scope_preserved = fresh["instructions"], True
        spec = TaskSpec(
            task_id=task_id,
            title=task["title"],
            instructions=packet or "",
            worktree_path=task["worktree_path"] or "",
            base_sha=task["base_sha"] or "",
            provider=provider,
            model=model,
            reasoning=reasoning,
            run_id=task["run_id"],
            branch=task["branch"],
            resume_session_id=session_id,
            steer_message=packet if fresh is None else None,
            evidence_dir=environment.task_evidence_dir(
                conn, task_id, repo_row, checkout=task["worktree_path"] or None
            ),
            secret_names=environment.for_repo(repo_row).secret_names if repo_row else (),
            process_env=process_env,
        )
        if fresh is not None:
            spec.memory_preamble = fresh["memory_preamble"]
            spec.environment = fresh["environment"]
            spec.process_env = fresh["process_env"] or process_env
        adapter = _adapter_for(spec.provider)
        runner = RunnerGuardian(adapter)
        runner.stopping = self._stopping
        with self._lock:
            self._runners[task_id] = runner
        thread = guarded_thread(
            f"task-{task_id}-runner",
            self._run_task,
            runner,
            spec,
            execution=execution,
            task_id=task_id,
            run_id=spec.run_id,
        )
        with self._lock:
            self._threads[task_id] = thread
        store.append_event(
            conn,
            kind="resumed",
            payload={
                "task_id": task_id,
                "session_id": session_id,
                "message": message,
                "superseded_runners": superseded,
                "status": "in_progress",
                "scope_preserved": scope_preserved,
                "fresh_start": fresh is not None,
                "ends_at": ends_at,
                "plan_reviews_delivered": feedback.plan_review_ids,
                "reviews_delivered": feedback.review_ids,
                **(continuation or {}),
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        plan_review.mark_delivered(conn, feedback)
        self._bind(execution, task_id)
        thread.start()
        return {
            "task_id": task_id,
            "resumed_session": session_id,
            "status": "in_progress",
            "ends_at": ends_at,
            "superseded_runners": superseded,
            "worktree_rebuilt": rebuilt,
        }

    def _ensure_worktree(self, conn, task) -> dict | None:
        """Give a task whose checkout is gone a new one, on its own branch, at its own head.

        Returns what was done, or None when the worktree was there all along. The
        rebuilt checkout starts from the task's branch on the forge, or in the
        base clone, or — when the branch was never pushed and the pristine
        release deleted it — from the task's recorded base commit. Task 158
        (2026-09-06) had no commits and lost its slot to a prune; `mm resume`
        then crashed twice and the session had to be thrown away.
        """
        from pathlib import Path

        task_id = int(task["id"])
        path = task["worktree_path"]
        if path and Path(path).is_dir():
            return None
        repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        if repo_row is None:
            raise LaunchRefused(
                f"task {task_id}: its worktree {path or '(none)'} is gone and the task has no "
                "registered repository to rebuild one from",
                code="worktree",
            )
        import subprocess

        from middle_manager import repos as _repos
        from middle_manager.worktree.lease import _branch_exists

        branch = task["branch"]
        local = repo_row["local_path"]
        # Decided before the lease exists: leasing on a branch name creates that
        # branch when the clone lacks it, and a branch we just made is no evidence
        # of where the task's commits are.
        kept_locally = bool(branch) and _branch_exists(local, branch)
        # A folder removed outside mm (`rm -rf`) stays registered with git, and git
        # then refuses the branch a new worktree ("already used by worktree at ...").
        # Only a registration whose folder is absent is cleared, and it is said.
        cleared = _clear_stale_registration(local, path)
        try:
            lease = LeaseManager().acquire(
                repo_path=local,
                repo_id=repo_row["id"],
                task_id=task_id,
                branch=branch,
                sparse_paths=_sparse_paths(repo_row),
            )
        except LeaseError as exc:
            raise LaunchRefused(
                f"task {task_id}: its worktree is gone and no new one could be leased: {exc}",
                code="worktree",
            ) from exc

        def git(*args: str) -> subprocess.CompletedProcess:
            return git_door.run([*args], cwd=lease.worktree_path)

        started_from = None
        if kept_locally:
            head = git("rev-parse", "HEAD").stdout.strip()
            started_from = f"branch {branch} at {head[:8]} (kept in the base clone)"
        elif branch:
            remote = _repos.upstream_remote(repo_row)
            fetched, _why = _repos.fetch_branch(lease.worktree_path, remote, branch)
            if fetched and git("reset", "--hard", "--quiet", fetched, "--").returncode == 0:
                head = git("rev-parse", "HEAD").stdout.strip()
                started_from = f"branch {branch} at {head[:8]} (from {remote})"
        base_sha = task["base_sha"]
        if started_from is None and not base_sha:
            # The dispatch never got this far, so the checkout starts where it would
            # have: the branch this task is stacked on, else the forge's default. A
            # reused pool slot is parked wherever its last task left it.
            stacked = task["stacked_on"]
            start = stacked or (
                (repo_row["default_branch"] or "main") if repo_row["forge_url"] else None
            )
            if start:
                try:
                    base_sha = _start_from_branch(
                        lease.worktree_path,
                        start,
                        _repos.upstream_remote(repo_row),
                        local_source=_lease_worktree_for_branch(conn, stacked) if stacked else None,
                    )
                except SupervisorError:
                    # Nothing ran: give the slot back, so the next resume starts clean.
                    with self._lock:
                        self._leases[task_id] = (lease, local)
                    with contextlib.suppress(Exception):
                        self.release_task_lease(task_id, remove_branch=True)
                    raise
                started_from = f"{start} at {base_sha[:8]} (this task never started before)"
        if started_from is None:
            base = base_sha or lease.base_sha
            reset = git("reset", "--hard", "--quiet", base, "--")
            if reset.returncode != 0:
                raise SupervisorError(
                    f"task {task_id}: rebuilt a worktree but could not move it onto the base "
                    f"commit {base[:8]}: {reset.stderr.strip()[:200]}"
                )
            started_from = f"base commit {base[:8]} (nothing of this task's was ever pushed)"
        # A task whose dispatch never finished has no base commit on record, and
        # review and delivery both measure the work from it.
        store.update_task_fields(
            conn,
            task_id,
            worktree_path=lease.worktree_path,
            lease_id=lease.id,
            branch=lease.branch,
            **({} if task["base_sha"] else {"base_sha": base_sha or lease.base_sha}),
        )
        with self._lock:
            self._leases[task_id] = (lease, repo_row["local_path"])
        payload = {
            "task_id": task_id,
            "previous_worktree": path,
            "worktree_path": lease.worktree_path,
            "lease": lease.id,
            "branch": lease.branch,
            "started_from": started_from,
            "summary": (
                f"worktree {path or '(none)'} was gone; leased {lease.worktree_path} and "
                f"started it from {started_from}"
                + (
                    "; git still listed the removed folder as a worktree, so that stale "
                    "registration was cleared (`git worktree prune`)"
                    if cleared
                    else ""
                )
            ),
            "stale_registration_cleared": cleared,
        }
        store.append_event(
            conn, kind="worktree_rebuilt", payload=payload, run_id=task["run_id"], task_id=task_id
        )
        return payload

    def steer_task(
        self,
        task_id: int,
        message: str,
        *,
        delivery: str = "append",
        force_unreviewed: str | None = None,
        interrupt_reason: str | None = None,
        min_free_gb: object = None,
        not_the_worker: int | None = None,
    ) -> dict:
        """Steer a task.

        ``interrupt_reason`` is the manager's explicit override for capability drift:
        when the record proves interrupt steering but the installed CLI is not the
        probed version, the steer interrupts anyway and the reason is recorded. It
        never turns on interrupt steering the record does not prove.

        Interrupt steering is offered only when the provider/version proves it
        (capability-gated). Otherwise steering is checkpoint-at-completion: the
        message is queued and delivered by resuming the session once the current
        turn ends. Queued messages are additive — every one since the last
        delivery goes into that resume, in the order sent — unless ``delivery``
        is ``"replace"``, which makes this message supersede everything queued
        before it. On 2026-09-07 three additive messages were queued and only the
        last survived (issue #75); the response now says what is queued.
        """
        if delivery not in ("append", "replace"):
            raise SupervisorError(f"delivery must be 'append' or 'replace', not {delivery!r}")
        conn = init_db()
        task = store.get_task(conn, task_id)
        if task is None:
            raise SupervisorError(f"task {task_id} not found")
        forced = _plan_gate(conn, task_id, force_unreviewed)
        provider = task["provider"] or "fake"
        if provider in ("claude", "codex"):
            # A steer that interrupts a turn promises to resume it. Revalidate
            # first so lowering the ceiling cannot destroy a currently running
            # allowed-at-launch session and only then discover it may not resume.
            self._resolve_and_enforce(provider, task["model"], task["reasoning"])
        adapter = _adapter_for(provider)
        can_interrupt = getattr(adapter, "supports_interrupt_steer", lambda: False)()
        drifted = None
        if not can_interrupt:
            from middle_manager.providers import capability

            drifted = capability.drift(provider)
        reason = (interrupt_reason or "").strip()
        if interrupt_reason is not None and not reason:
            raise SupervisorError("--interrupt needs a --reason saying why the risk is worth it")
        if reason and not can_interrupt:
            # Only drift may be overridden: the record must prove interrupt steering.
            proven = drifted is not None and adapter.supports_interrupt_steer(check_version=False)
            if not proven:
                raise SupervisorError(
                    f"{provider} has no recorded proof that a turn can be interrupted and "
                    "resumed, so --interrupt cannot override it; the steer was not sent"
                )

        # A steer only reaches a worker that is actually mid-turn. A finished,
        # delivered, blocked, or failed task — or one whose runner process has
        # already exited — has no turn to interrupt and no checkpoint coming, so
        # the only way the message can land is by resuming the session with it.
        # (Queueing it "for the checkpoint" of a turn that already ended is how a
        # steer silently vanished on 2026-08-31.)
        unproven, cleared = self._find_unproven(conn, task, not_the_worker=not_the_worker)
        self._close_gone_rows(conn, task)
        ignored = cleared["id"] if cleared is not None and not unproven else None
        if not self._has_live_turn(conn, task, ignore_runner=ignored):
            try:
                resumed = self.resume_task(
                    task_id,
                    message,
                    force_unreviewed=force_unreviewed,
                    plan_via="steer",
                    min_free_gb=min_free_gb,
                    not_the_worker=not_the_worker if ignored is not None else None,
                )
            except LaunchRefused as exc:
                if exc.code != "stopping":
                    raise
                # Nothing was queued: with no live turn, the steer travels only
                # with the resume this refusal stopped.
                raise LaunchRefused(
                    "the supervisor is stopping, so no worker is started; this steer was not "
                    "queued, so send it again once the supervisor is running",
                    code="stopping",
                ) from None
            return {
                "mode": "resume",
                "note": "no live worker turn; resumed the session with the steer",
                **resumed,
            }

        # Two things turn an interrupt into a queued steer: a stopping supervisor
        # (nothing it interrupts would be resumed), and a live process on the
        # task's row that cannot be proven to be the worker (it is never signalled
        # and nothing runs beside it).
        held = None
        if self._stopping.is_set():
            held = (
                "the supervisor is stopping, so the turn was not interrupted; the steer is "
                "queued, and the next supervisor delivers it by resuming the session"
            )
        elif self._turn_being_recorded(conn, task_id):
            held = _RECORDING_NOT_INTERRUPTED.format(task_id=task_id)
        elif unproven:
            held = (
                f"{_pids(unproven)} on task {task_id}'s runner row is alive but cannot be proven "
                "to be its worker, so it was not interrupted and nothing runs beside it; "
                f"{procs.how_to_check(unproven[0]['pid'])}"
            )
        if held is None and (can_interrupt or reason):
            # An interrupt steer promises to resume the turn it kills, so that
            # resume's gates are checked before anything is interrupted.
            _launch_gates(
                conn,
                provider=provider,
                repo=_repo_name(conn, task),
                new_worktree=_needs_new_worktree(task),
                verb="steer",
                min_free_gb=min_free_gb,
            )
        if forced is not None:
            _record_forced(conn, task_id, forced, via="steer")
        if cleared is not None and not unproven:
            self._clear_unproven(conn, task, cleared, command="steer")
        if held is None and can_interrupt:
            return self._interrupt_steer(conn, task, message, min_free_gb=min_free_gb)
        if held is None and reason:
            store.append_event(
                conn,
                kind="steer_override",
                payload={
                    "task_id": task_id,
                    "reason": reason,
                    "provider": provider,
                    "recorded": drifted["recorded"] if drifted else None,
                    "installed": drifted.get("installed") if drifted else None,
                },
                run_id=task["run_id"],
                task_id=task_id,
            )
            return self._interrupt_steer(conn, task, message, min_free_gb=min_free_gb)

        return self._queue_steer(
            conn,
            task,
            message,
            delivery=delivery,
            why=held or _why_checkpoint(provider, drifted, task_id),
        )

    def _turn_being_recorded(self, conn, task_id: int) -> bool:
        """True while this supervisor records the task's finished turn (`finishing`)."""
        return any(self._recording_here(row) for row in store.live_runners_for_task(conn, task_id))

    def _queue_steer(self, conn, task, message: str, *, delivery: str, why: str) -> dict:
        """Queue a checkpoint steer; the resume after the current turn carries the queue."""
        task_id = int(task["id"])
        # Checkpoint steering: queue the message; the checkpoint delivers the queue.
        event_id = store.append_event(
            conn,
            kind="steer",
            payload={
                "task_id": task_id,
                "mode": "checkpoint_pending",
                "message": message,
                "delivery": delivery,
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        pending = self._pending_checkpoint_steers(conn, task_id)
        included, superseded = _split_replaced(pending)
        queue = [
            {
                "event": eid,
                "delivery": payload.get("delivery", "append"),
                "preview": _preview(payload.get("message")),
                "will_be": "delivered" if (eid, payload) in included else "superseded",
            }
            for eid, payload in pending
        ]
        sent_now = self._deliver_if_no_turn(conn, task_id)
        if sent_now is not None and sent_now.get("steer_events"):
            return {
                "mode": "resume",
                "task_id": task_id,
                "steer_event": event_id,
                "delivery": delivery,
                "queue": queue,
                "note": (
                    "the turn ended as the steer was queued, so nothing was left to deliver "
                    "it; the session was resumed with it now"
                ),
            }
        if sent_now is not None:
            return {
                "mode": "checkpoint_pending",
                "task_id": task_id,
                "steer_event": event_id,
                "delivery": delivery,
                "queue": queue,
                "note": (
                    "the turn ended as the steer was queued, and resuming the session with "
                    f"it was refused ({sent_now.get('reason')}); it stays queued and is "
                    "retried when a slot frees, on reconcile, and every minute"
                ),
            }
        if not self._turn_watched_here(conn, task_id):
            # No runner thread here watches this worker (an earlier supervisor started
            # it): its turn's end delivers nothing. Say what is true.
            what = (
                "queued; no runner of this supervisor watches this worker, so its turn "
                "ending delivers nothing: it travels when the task is next resumed "
                f"(`mm resume {task_id}`)"
            )
            return {
                "mode": "checkpoint_pending",
                "task_id": task_id,
                "steer_event": event_id,
                "delivery": delivery,
                "queue": queue,
                "note": f"{why}; {what}",
            }
        if delivery == "replace":
            what = (
                f"queued as a replacement: it supersedes the {len(superseded)} message(s) "
                "queued before it, which will not be delivered"
                if superseded
                else "queued as a replacement (nothing earlier was queued)"
            )
        else:
            what = (
                f"queued; {len(included)} message(s) will be delivered together, in the "
                "order sent, when the current turn ends"
                if len(included) > 1
                else "queued; delivered when the current turn ends"
            )
        return {
            "mode": "checkpoint_pending",
            "task_id": task_id,
            "steer_event": event_id,
            "delivery": delivery,
            "queue": queue,
            "note": (
                f"{why}; {what}. If that resume is "
                "refused (capacity, the model ceiling, or a launch gate: tools, disk, worktree "
                "pool), the queue stays and is retried when a slot frees, on reconcile, and "
                "every minute"
            ),
        }

    # How long the auto-resume waits for an interrupted worker process to exit
    # before resuming anyway (the resume is by session id, so it is safe either way).
    INTERRUPT_DRAIN_SECONDS = 60.0

    def _interrupt_steer(self, conn, task, message: str, *, min_free_gb: object = None) -> dict:
        """Interrupt the live turn and resume it with the steer, staying in_progress.

        The interrupted process exits nonzero and its adapter reports ``failed``.
        Before the signal goes out the runner is marked superseded, so that exit is
        recorded against the retired session instead of stamping the task — a steer
        is a redirection, not a failure (2026-09-02, task 78). The resume carrying
        the steer text is fired as soon as the old process is gone.
        """
        task_id = int(task["id"])
        with self._lock:
            runner = self._runners.get(task_id)
            thread = self._threads.get(task_id)
        # A worker whose output ended since the steer looked is not interrupted:
        # its row is `finishing`, is left unretired, and the steer is queued for
        # the resume that follows the turn being recorded (never discarding it).
        held = runner is not None and thread is not None and thread.is_alive()
        recording = (runner.runner_id,) if held else ()
        superseded = store.supersede_runners(
            conn, task_id, reason="steer-interrupt", keep_finishing=recording
        )
        kept = runner is not None and not any(r["runner"] == runner.runner_id for r in superseded)
        if kept and self._turn_being_recorded(conn, task_id):
            return self._queue_steer(
                conn,
                task,
                message,
                delivery="append",
                why=_RECORDING_NOT_INTERRUPTED.format(task_id=task_id),
            )
        if not store.set_task_status(conn, task_id, "in_progress"):
            # Closed or cancelled since the steer was read: the close stops the
            # worker; nothing is interrupted, queued or resumed for a task that is over.
            status = (store.get_task(conn, task_id) or {"status": "gone"})["status"]
            raise SupervisorError(f"task {task_id} is {status}; the steer was not sent")
        if runner is not None:
            runner.interrupt()
        unproven: list[int] = []
        for entry in superseded:
            if runner is not None and entry["runner"] == runner.runner_id:
                continue
            # A worker that outlived a supervisor restart has no runner here, only
            # its row. Its process group is interrupted only when the process on
            # that pid provably is the worker the row started; a row naming a dead
            # or unproven process is closed now, unsignalled, so it holds nothing.
            row = store.get_runner(conn, entry["runner"])
            who = procs.row_identity(row) if row is not None else procs.GONE
            if who == procs.WORKER:
                _signal_group(row["pid"], runner_signal="interrupt")
                continue
            if who == procs.UNKNOWN:
                continue  # steer_task queues instead; never closed beside a live process
            self._close_leftover(conn, task, row, reason="steer-interrupt", who=who)
            if who == procs.STRANGER:
                unproven.append(int(row["pid"]))
        store.append_event(
            conn,
            kind="steer",
            payload={
                "task_id": task_id,
                "mode": "interrupt_resume",
                "message": message,
                "superseded_runners": superseded,
                "status": "in_progress",
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        thread = guarded_thread(
            f"task-{task_id}-steer-resume",
            self._resume_after_interrupt,
            task_id,
            message,
            [r["runner"] for r in superseded],
            min_free_gb,
            task_id=task_id,
            run_id=task["run_id"],
        )
        with self._lock:
            self._side_threads = [t for t in self._side_threads if t.is_alive()] + [thread]
        thread.start()
        note = (
            "interrupt delivered; the session is being resumed with the steer — "
            "the task stays in_progress"
        )
        if unproven:
            note += (
                f"; pid {', '.join(map(str, unproven))} on a leftover runner row is not the "
                "worker that row started, so it was not signalled and the row was closed"
            )
        return {
            "mode": "interrupt_resume",
            "task_id": task_id,
            "status": "in_progress",
            "superseded_runners": superseded,
            "unproven_pids": unproven,
            "note": note,
        }

    def _resume_after_interrupt(
        self, task_id: int, message: str, runner_ids: list[str], min_free_gb: object = None
    ) -> None:
        """Wait for the interrupted worker process to die, then resume with the steer."""
        deadline = time.monotonic() + self.INTERRUPT_DRAIN_SECONDS
        while time.monotonic() < deadline:
            if self._stopping.is_set():
                break  # the shutdown stops the worker; the steer stays queued
            conn = init_db()
            pending = False
            for runner_id in runner_ids:
                row = store.get_runner(conn, runner_id)
                if row is None or row["result_recorded"]:
                    continue
                if _pid_alive(row["pid"]):
                    pending = True
            if not pending:
                break
            time.sleep(0.1)
        else:
            # The worker ignored the interrupt. Resuming beside it is refused (its
            # execution still holds the task), so it is killed, as a stop does.
            self._kill_interrupted(task_id, runner_ids)
        conn = init_db()
        task = store.get_task(conn, task_id)
        run_id = task["run_id"] if task else None
        self._settle_interrupted(conn, task, runner_ids)
        if _is_over(conn, task_id):
            # Closed (or delivered, cancelled) while the interrupt drained: the
            # close said what happened; a queued steer or an error here is false.
            return
        # The interrupt has retired the worker; from here the steer is a queued
        # message like any other, delivered by the resume that carries it.
        queued = store.append_event(
            conn,
            kind="steer",
            payload={
                "task_id": task_id,
                "mode": "checkpoint_pending",
                "message": message,
                "delivery": "append",
                "after": "interrupt",
            },
            run_id=run_id,
            task_id=task_id,
        )
        try:
            self.resume_task(
                task_id,
                message,
                continuation={"steer_events": [int(queued or 0)]},
                plan_gate=False,
                min_free_gb=min_free_gb,
            )
        except Exception as exc:  # noqa: BLE001 - a failed resume is visible in events
            # A task closed meanwhile keeps `closed`, and nothing more is said of it.
            if _is_over(conn, task_id):
                return
            # The message stays queued either way, and is retried when a slot
            # frees, on reconcile and every minute.
            code = getattr(exc, "code", None)
            self._defer_continuation(
                conn,
                task_id=task_id,
                run_id=run_id,
                kind="steer",
                reason=str(exc),
                reason_code=code,
                steer_events=[int(queued or 0)],
            )
            if code == "duplicate":
                # Another resume of the task holds it: its worker is launching or
                # running. That turn's end carries the queued steer; nothing was
                # stopped, so no status is written and nothing is wrong.
                return
            # No worker is running now, and saying `in_progress` would claim one
            # is, so the task says `worker_stopped`; but only through a guard that
            # fails while a live runner of the task exists (its turn's end writes
            # the status and carries the steer).
            with self._lock:
                launching = any(e.task_id == task_id for e in self._executions.values())
            if launching or not store.set_status_unless_live(conn, task_id, "worker_stopped"):
                return
            store.append_event(
                conn,
                kind="error",
                payload={
                    "task_id": task_id,
                    "summary": (
                        f"steer interrupt landed but the resume was refused: {exc}. The task "
                        "is worker_stopped with the steer queued; it is retried when a slot "
                        "frees, on reconcile, and every minute, or resume it by hand"
                    ),
                },
                run_id=run_id,
                task_id=task_id,
            )

    def _kill_interrupted(self, task_id: int, runner_ids: list[str]) -> None:
        """Kill interrupted workers that are still running, and wait for their slots."""
        with self._lock:
            runner = self._runners.get(task_id)
            thread = self._threads.get(task_id)
        conn = init_db()
        for runner_id in runner_ids:
            if runner is not None and runner.runner_id == runner_id:
                runner.kill()
                continue
            row = store.get_runner(conn, runner_id)
            if row is not None and procs.row_identity(row) == procs.WORKER:
                _signal_group(row["pid"], runner_signal="kill")
        if thread is not None and thread.is_alive():
            thread.join(timeout=self.STOP_KILL_SECONDS)

    def _settle_interrupted(self, conn, task, runner_ids: list[str]) -> None:
        """Let the interrupted session's rows stop holding the task before it resumes.

        This supervisor's own runner thread records its retired session itself;
        it is given the moment it needs. A row no thread here will close (a
        worker that outlived a restart, now gone) is closed here, as a stop
        closes it, so admission does not take it for a live execution.
        """
        if task is None:
            return
        task_id = int(task["id"])
        with self._lock:
            runner = self._runners.get(task_id)
            thread = self._threads.get(task_id)
        own = runner.runner_id if runner is not None else None
        if own in runner_ids and thread is not None and thread.is_alive():
            thread.join(timeout=self.STOP_KILL_SECONDS)
            # The interrupted worker is gone (the drain waited for it, or killed
            # it); its thread is recording the retired turn, the forge compare
            # included. What it did on the forge is read before the next turn
            # starts, however slow the machine is.
            thread.join(timeout=self.RETIRED_RECORD_SECONDS)
        for runner_id in runner_ids:
            if runner_id == own:
                continue
            row = store.get_runner(conn, runner_id)
            who = procs.row_identity(row) if row is not None else procs.GONE
            if row is not None and who in (procs.GONE, procs.STRANGER):
                self._close_leftover(conn, task, row, reason="steer-interrupt", who=who)

    def _close_leftover(
        self, conn, task, row, *, reason: str, who: str, ending: str | None = None
    ) -> None:
        """Close a runner row that no runner thread here will close.

        ``who`` is what the row's pid turned out to be: ``gone`` (the worker
        exited), or ``stranger`` (a live process that is not the worker the row
        started, which is never signalled, and is said). ``ending`` is the status
        a close is giving the task, when a close is what closes the row.
        """
        if row is None or row["status"] not in ("starting", "running"):
            return
        task_id = int(task["id"])
        store.update_runner(conn, row["id"], status="superseded", exit_code=-1, result_recorded=1)
        if store.runner_superseded_recorded(conn, row["id"]):
            return  # already said, by its own runner thread: once per runner
        store.append_event(
            conn,
            kind="runner_superseded",
            payload={
                "task_id": task_id,
                "runner": row["id"],
                "session_id": row["session_id"],
                "reason": reason,
                **(
                    {"reason_code": runner_mod.TASK_OVER, "found_status": ending}
                    if ending is not None
                    else {}
                ),
                "orphaned": True,
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        if who == procs.STRANGER:
            store.append_event(
                conn,
                kind="error",
                payload={
                    "task_id": task_id,
                    "runner": row["id"],
                    "pid": row["pid"],
                    "summary": (
                        f"runner {row['id']} named pid {row['pid']}, but that process is not "
                        "the worker the row started (its start time differs from the one "
                        "recorded at launch, or none was recorded); nothing was signalled and "
                        "the row is closed"
                    ),
                },
                run_id=task["run_id"],
                task_id=task_id,
            )

    def _find_unproven(self, conn, task, *, not_the_worker: int | None) -> tuple[list, object]:
        """The task's live rows on a pid that is alive and cannot be proven, and the
        one of them a person named with ``not_the_worker``. Writes nothing.

        This supervisor's own runner is never one: its process is here. A pid that
        names no such row is refused, so a typo changes nothing.
        """
        task_id = int(task["id"])
        with self._lock:
            runner = self._runners.get(task_id)
        own = runner.runner_id if runner is not None else None
        unproven, cleared = [], None
        for row in store.live_runners_for_task(conn, task_id):
            if row["id"] == own or procs.row_identity(row) != procs.UNKNOWN:
                continue
            if not_the_worker is not None and int(row["pid"]) == int(not_the_worker):
                cleared = row
                continue
            unproven.append(row)
        if not_the_worker is not None and cleared is None:
            gone = [
                r
                for r in store.live_runners_for_task(conn, task_id)
                if r["pid"] and int(r["pid"]) == int(not_the_worker) and not _pid_alive(r["pid"])
            ]
            if gone:
                raise SupervisorError(
                    f"pid {not_the_worker} is gone, so there is nothing to check; run "
                    f"`mm resume {task_id}` (nothing was changed)"
                )
            raise SupervisorError(
                f"--not-the-worker {not_the_worker}: no runner row of task {task_id} names a live "
                f"pid {not_the_worker} that could not be proven; nothing was changed"
            )
        return unproven, cleared

    def _close_gone_rows(self, conn, task) -> None:
        """Close the task's runner rows whose process is gone and that nobody closes.

        A worker a person killed (as an unproven pid's message tells them to), or
        one that died with an earlier supervisor, leaves its row `running`; a resume
        then read it as a live execution. A row a live runner thread of this
        supervisor holds is its thread's to close, and is left alone. A `finishing`
        row no thread here holds was left by a supervisor that is gone (one killed
        or restarted while it recorded the turn), so it is closed like the rest.
        """
        task_id = int(task["id"])
        with self._lock:
            runner = self._runners.get(task_id)
            thread = self._threads.get(task_id)
        held = runner is not None and thread is not None and thread.is_alive()
        own = runner.runner_id if held else None
        for row in store.live_runners_for_task(conn, task_id):
            if row["id"] == own or not row["pid"]:
                continue
            if procs.row_identity(row) == procs.GONE:
                self._close_leftover(conn, task, row, reason="its process is gone", who=procs.GONE)

    def _clear_unproven(self, conn, task, row, *, command: str) -> None:
        """Close the row of a pid a person checked and said is not the worker; record it."""
        task_id = int(task["id"])
        store.append_event(
            conn,
            kind="unproven_worker_cleared",
            payload={
                "task_id": task_id,
                "runner": row["id"],
                "pid": row["pid"],
                "command": command,
                "summary": (
                    f"a person checked pid {row['pid']} and said it is not task "
                    f"{task_id}'s worker (--not-the-worker on {command}); its row is "
                    "closed and nothing was signalled"
                ),
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        self._close_leftover(conn, task, row, reason=f"not the worker ({command})", who=procs.GONE)

    NO_LIVE_TURN_STATUSES = (
        "worker_done",
        "worker_stopped",
        "delivered",
        "closed",
        "cancelled",
        "blocked",
        "failed",
        "needs_recovery",
    )

    def _has_live_turn(self, conn, task, *, ignore_runner: str | None = None) -> bool:
        """True only while a worker process is actually running a turn for the task."""
        if task["status"] in self.NO_LIVE_TURN_STATUSES:
            return False
        runner = conn.execute(
            "SELECT status FROM runners WHERE task_id = ? AND id IS NOT ? "
            "ORDER BY started_at DESC LIMIT 1",
            (task["id"], ignore_runner),
        ).fetchone()
        return bool(runner) and runner["status"] in ("starting", "running")

    def _turn_watched_here(self, conn, task_id: int) -> bool:
        """Will a runner thread of this supervisor see the task's current turn end?

        True when no worker is live for it at all (the steer is then sent by the
        next resume, which this supervisor makes), or when a thread or a launch here
        holds it. False for a worker only a runner row knows about.
        """
        rows = store.live_runners_for_task(conn, task_id)
        if not rows:
            return True
        with self._lock:
            thread = self._threads.get(task_id)
            if thread is not None and thread.is_alive():
                return True
            if any(e.task_id == task_id for e in self._executions.values()):
                return True
            return any(self._finishing_for_locked(row) is not None for row in rows)

    def _pending_checkpoint_steers(self, conn, task_id: int) -> list[tuple[int, dict]]:
        """Queued checkpoint steers not yet carried by a launch, oldest first.

        A steer is delivered only when a launch names it: a ``resumed`` event
        lists it in ``steer_events`` (or ``superseded_steer_events``, when a later
        steer replaced it), written as part of the launch itself. The ids decide,
        never the position of a ``resumed`` event: two steers sent together are
        both written before the one launch that carries only its own, and the
        other must stay pending. A ``steer_applied`` from before those records
        existed, naming no ids, is still a boundary.
        """
        _boundary, delivered = _steers_delivered(conn, task_id)
        rows = conn.execute(
            "SELECT id, payload FROM events WHERE task_id = ? AND kind = 'steer' AND id > ? "
            "ORDER BY id",
            (task_id, _boundary),
        ).fetchall()
        pending: list[tuple[int, dict]] = []
        for row in rows:
            payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else {}
            if payload.get("mode") != "checkpoint_pending" or int(row["id"]) in delivered:
                continue
            pending.append((int(row["id"]), payload))
        return pending

    def _apply_pending_steer(self, spec: TaskSpec) -> None:
        """Deliver the checkpoint-queued steers now that the worker's turn has ended.

        ``steer_task`` promises delivery at the checkpoint; this is that
        checkpoint. Every queued message since the last delivery goes into one
        resume, in order — unless a message was queued to replace, in which case
        it supersedes what came before it (issue #75). Consumption is the
        launch: a refused resume leaves every message queued and records why
        (issue #71).
        """
        conn = init_db()
        self._deliver_pending_steers(conn, spec.task_id, spec.run_id)

    @contextlib.contextmanager
    def _steer_delivery(self, task_id: int):
        """Hold ``task_id``'s steer-delivery lock; no other task's delivery waits on it.

        The entry is made by the first delivery for the task and dropped by the
        last one to leave, so a task with nothing being delivered holds nothing.
        """
        with self._steer_locks_guard:
            entry = self._steer_locks.get(task_id)
            if entry is None:
                entry = self._steer_locks[task_id] = _SteerLock()
            entry.users += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._steer_locks_guard:
                entry.users -= 1
                if entry.users == 0:
                    del self._steer_locks[task_id]

    def _deliver_pending_steers(self, conn, task_id: int, run_id: int | None) -> dict | None:
        with self._steer_delivery(task_id):
            return self._deliver_pending_steers_locked(conn, task_id, run_id)

    def _deliver_if_no_turn(self, conn, task_id: int) -> dict | None:
        """Deliver the queued steers now when no turn will: none is live or being recorded.

        A steer is queued for the end of the current turn after reading that a
        turn is live. The turn can end, and look for queued steers, between that
        read and the steer's write; then nobody would send it. So the queue is
        looked at again once the steer is written.
        """
        with self._steer_delivery(task_id):
            task = store.get_task(conn, task_id)
            if task is None or task["status"] in lifecycle.TERMINAL_STATUSES:
                return None
            if self._stopping.is_set():
                return None  # the next supervisor delivers it
            with self._lock:
                launching = any(e.task_id == task_id for e in self._executions.values())
            if launching or self._has_live_turn(conn, task):
                return None
            if self._turn_being_recorded(conn, task_id):
                return None
            return self._deliver_pending_steers_locked(conn, task_id, task["run_id"])

    def _deliver_pending_steers_locked(self, conn, task_id: int, run_id: int | None) -> dict | None:
        pending = self._pending_checkpoint_steers(conn, task_id)
        if not pending:
            return None
        included, superseded = _split_replaced(pending)
        message = _compose_checkpoint(included)
        ids = [event_id for event_id, _ in included]
        dropped = [event_id for event_id, _ in superseded]
        try:
            self.resume_task(
                task_id,
                message,
                continuation={"steer_events": ids, "superseded_steer_events": dropped},
                plan_gate=False,
            )
        except Exception as exc:  # noqa: BLE001 - the refusal is recorded, not raised
            return self._defer_continuation(
                conn,
                task_id=task_id,
                run_id=run_id,
                kind="steer",
                reason=str(exc),
                reason_code=getattr(exc, "code", None),
                steer_events=ids,
                superseded_steer_events=dropped,
            )
        applied = {
            "task_id": task_id,
            "steer_event": ids[-1],
            "steer_events": ids,
            "superseded_steer_events": dropped,
            "composed": len(ids) > 1,
        }
        store.append_event(
            conn, kind="steer_applied", payload=applied, run_id=run_id, task_id=task_id
        )
        return applied

    def _defer_continuation(
        self, conn, *, task_id: int, run_id: int | None, kind: str, reason: str, **details
    ) -> dict:
        """Record that a continuation could not launch and stays pending.

        Recorded once per distinct reason: a retry that fails the same way
        appends nothing, so a full pool does not fill the log, while a newly
        lowered ceiling shows up the first time it refuses. A launch refusal is
        compared by its code (``disk``, ``pool``, ``tools``, ``capacity``), not
        its text: the disk text carries free-space figures that drift between
        retries.
        """
        last = _latest_deferred(conn, task_id)
        code = details.pop("reason_code", None)
        payload = {"task_id": task_id, "kind": kind, "reason": reason, **details}
        if code:
            payload["reason_code"] = code
        if code in NOT_RETRIED:
            # Nothing a retry could fix: it stays queued for the person's resume, which
            # carries it, and no tick tries it again.
            payload["not_retried"] = True
            return payload
        if (
            last is not None
            and last.get("kind") == kind
            and (last.get("reason_code") or last.get("reason")) == (code or reason)
        ):
            return payload
        payload["summary"] = (
            f"{kind} for task {task_id} could not be delivered ({reason}); it stays queued "
            "and is retried when a worker slot frees, on reconcile, and every minute; fix "
            "what refused it, or resume the task by hand"
        )
        store.append_event(
            conn, kind="continuation_deferred", payload=payload, run_id=run_id, task_id=task_id
        )
        return payload

    def retry_deferred_continuations(self) -> list[dict]:
        """Try once, now, to launch every continuation a refusal left pending.

        Called whenever a slot frees, from ``reconcile``, and on the server's
        health tick (which is how a pending continuation survives a supervisor
        restart). Each pending continuation is attempted at most once per call;
        one that is refused again simply waits for the next call. Nothing here
        bypasses admission or the ceiling — that is the point. A stopping
        supervisor tries nothing: the next one does, on its first tick.
        """
        if self._stopping.is_set():
            return []
        conn = init_db()
        attempted: list[dict] = []
        for task_id, deferred in _pending_deferred(conn):
            task = store.get_task(conn, task_id)
            if task is None or task["status"] in ("delivered", "closed", "cancelled"):
                continue
            if task["status"] in NO_AUTOMATIC_LAUNCH:
                continue  # a person resumes it, and that resume carries the queue
            kind = deferred.get("kind")
            outcome: dict | None = None
            if kind == "steer":
                outcome = self._deliver_pending_steers(conn, task_id, task["run_id"])
            elif kind == "answer":
                outcome = self._deliver_stored_answer(
                    conn,
                    task_id=task_id,
                    run_id=task["run_id"],
                    question=str(deferred.get("question") or ""),
                    answer=str(deferred.get("answer") or ""),
                    decision_id=deferred.get("decision_id"),
                    scope=deferred.get("scope"),
                )
            if outcome is not None:
                attempted.append({"task_id": task_id, "kind": kind, **outcome})
        return attempted

    def _deliver_stored_answer(
        self,
        conn,
        *,
        task_id: int,
        run_id: int | None,
        question: str,
        answer: str,
        decision_id,
        scope,
    ) -> dict:
        """Resume a blocked task with a stored decision's answer; consumed only on launch."""
        continuation = {"answered_question": question, "decision_id": decision_id}
        try:
            self.resume_task(task_id, answer, continuation=continuation, plan_gate=False)
        except Exception as exc:  # noqa: BLE001 - recorded, and retried later
            return self._defer_continuation(
                conn,
                task_id=task_id,
                run_id=run_id,
                kind="answer",
                reason=str(exc),
                reason_code=getattr(exc, "code", None),
                question=question,
                answer=answer,
                decision_id=decision_id,
                scope=scope,
            )
        payload = {
            "task_id": task_id,
            "question": question,
            "answer": answer,
            "decision_id": decision_id,
            "scope": scope,
        }
        store.append_event(
            conn, kind="auto_answered", payload=payload, run_id=run_id, task_id=task_id
        )
        return payload

    def _run_task(
        self, runner: RunnerGuardian, spec: TaskSpec, execution: _Execution | None = None
    ) -> None:
        # The runner ends its turn (the status write, or closing its row) inside
        # `_turn_ending`, which gives this execution back first, under the lock.
        runner.ending = lambda: self._turn_ending(execution)
        try:
            try:
                result = runner.run(spec)
            finally:
                # The slot covers the provider process only. Follow-up bookkeeping,
                # review waits, and checkpoint auto-resume do not retain it. It is
                # released by identity: this execution's, never "the task's". The
                # turn's ending released it already; this is the backstop for a
                # runner that raised or returned before it ended its turn.
                self._release(execution)
        except Exception as exc:  # noqa: BLE001 - record, never crash the supervisor
            conn = init_db()
            runner.interrupt()
            self._record_crash(conn, runner, spec, exc, execution)
        else:
            if runner.superseded:
                # A retired session's ending is not this task's checkpoint, but its
                # slot is free now: a continuation a full pool, or this turn, held
                # back gets its one try (a steer left queued behind it, say).
                with contextlib.suppress(Exception):
                    self.retry_deferred_continuations()
                return
            if result.status == "blocked" and result.question:
                self._maybe_auto_answer(spec, result.question)
            else:
                self._apply_pending_steer(spec)
        # A task that failed without touching its worktree has nothing worth
        # keeping; hand the slot back so the pool cannot fill up with dead leases.
        with contextlib.suppress(Exception):  # lease hygiene never breaks worker completion
            self._release_lease_if_pristine(spec.task_id)
        # This is a cheap deterministic due check, not a model call. It makes
        # run-count and failure-triggered reviews durable immediately.
        try:
            from middle_manager.assessments import ensure_due

            ensure_due()
        except Exception:  # noqa: BLE001 - maintenance never breaks worker completion
            pass
        # This execution's slot is free: a continuation that a full pool refused
        # earlier gets its one try now.
        with contextlib.suppress(Exception):
            self.retry_deferred_continuations()

    def _record_crash(
        self,
        conn,
        runner: RunnerGuardian,
        spec: TaskSpec,
        exc: Exception,
        execution: _Execution | None = None,
    ) -> None:
        """Record a runner that raised, with the same compare-and-set as a turn's end.

        `failed` is written only while this runner is still the task's session,
        its result is not yet recorded, the task is still the working status its
        launch left and no other runner of it is live. A runner retired by a close
        (which retires it before it writes `closed`) or a task already over says
        `runner_superseded` with `task_over`, never an actionable `error`; one a
        resume or a steer took over says `retired`.
        """
        runner_id = runner.runner_id
        from middle_manager import worker_push

        # A launch refused for a reason of its own says that reason, plainly.
        said = (
            str(exc) if isinstance(exc, worker_push.GuardNotWritten) else f"runner crashed: {exc!r}"
        )
        # Ended as every turn is: its execution (released already by `_run_task`'s
        # backstop) and then the status, with its `error` in the same transaction,
        # under one hold of the lock. A lost compare-and-set writes neither.
        with self._turn_ending(execution):
            recorded_failed = store.end_turn(
                conn,
                task_id=spec.task_id,
                runner_id=runner_id,
                status="failed",
                exit_code=-1,
                over=store.RUNNING_STATUSES,
                row_status="failed",
                sole=True,
                events=[
                    store.NewEvent(
                        "error",
                        {"task_id": spec.task_id, "summary": said},
                        run_id=spec.run_id,
                        task_id=spec.task_id,
                    )
                ],
            )
        if recorded_failed:
            return
        row = store.get_runner(conn, runner_id) if runner_id is not None else None
        recorded = row is not None and bool(row["result_recorded"])
        over = None if recorded else runner_mod.turn_over(conn, spec.task_id, runner_id)
        if row is not None and row["status"] in ("starting", "running"):
            with self._turn_ending(execution):
                store.update_runner(
                    conn,
                    runner_id,
                    status="superseded" if over is not None else "failed",
                    exit_code=-1,
                    result_recorded=1,
                )
        if over is not None:
            runner.superseded = True
            runner_mod.record_superseded(conn, spec, runner_id, over, crashed=repr(exc))
            return
        # Still the task's session, but its turn was already recorded, or another
        # runner of the task is live: the crash is said, and no status is written.
        why = (
            "after its turn was recorded; the task keeps its status"
            if recorded
            else "beside another live runner of the task; the task keeps its status"
        )
        store.append_event(
            conn,
            kind="error",
            payload={"task_id": spec.task_id, "summary": f"runner crashed {why}: {exc!r}"},
            run_id=spec.run_id,
            task_id=spec.task_id,
        )

    def _release_lease_if_pristine(self, task_id: int) -> None:
        """Release a failed task's lease when its worktree holds no work.

        A failed worker that never committed or edited anything (a rejected model
        name, a crashed launch) leaves a pristine worktree. Keeping that lease
        only starves later dispatches. A worktree with uncommitted edits or new
        commits is kept for inspection and ``mm resume``.
        """
        if self._stopping.is_set():
            # A stop removes no worktree: whatever the turn left is there to resume.
            return
        # Only a failed turn hands its worktree back, so only a failed task is
        # marked: a blocked, finished or stopped turn's end must not make a
        # resume sent the moment it reads so wait or be refused.
        task = store.get_task(init_db(), task_id)
        if task is None or task["status"] != "failed":
            return
        # A resume admitted once the worker exited (an `mm answer`, an `mm
        # resume`) runs in this worktree, and releasing it then removed the
        # checkout under that launch. So the decision is taken under the admission
        # lock and the task marked: admission refuses a marked task. Git runs
        # outside the lock, so a slow or hung git holds up nothing else.
        with self._lock:
            if any(e.task_id == task_id for e in self._executions.values()):
                return
            self._releasing.add(task_id)
        try:
            self._release_pristine(task_id)
        finally:
            with self._lock:
                self._releasing.discard(task_id)

    def _release_pristine(self, task_id: int) -> None:
        conn = init_db()
        task = store.get_task(conn, task_id)
        if task is None or task["status"] != "failed":
            return
        # The lease comes from the database, not this process's memory: after a
        # supervisor restart, or for a lease a resume rebuilt, memory has none.
        try:
            row = lifecycle.require_live_lease(conn, task_id)
        except lifecycle.LifecycleError:
            return
        lease = Lease(
            id=row["id"],
            repo_id=row["repo_id"],
            task_id=row["task_id"],
            branch=row["branch"],
            worktree_path=row["worktree_path"],
            base_sha=row["base_sha"],
            backend=row["backend"],
        )
        # The commit the work started from is the task's, recorded after dispatch
        # moved the worktree onto its starting branch (a stack parent, or the
        # forge's default for a reused slot). The lease's own base is where the
        # slot was cut, before that move, so a stacked or reused slot never matched.
        started_at = task["base_sha"] or lease.base_sha or ""
        mgr = LeaseManager(lease.backend)
        try:
            pristine = not mgr.is_dirty(lease) and mgr.head_sha(lease) == started_at
        except LeaseError as exc:
            from pathlib import Path

            if Path(lease.worktree_path).exists():
                # Unreadable is not clean: a corrupt index can sit over real work.
                store.append_event(
                    conn,
                    kind="error",
                    payload={
                        "task_id": task_id,
                        "summary": (
                            f"task {task_id} failed and git could not read its worktree "
                            f"({exc}); it is not known to be clean, so its lease and worktree "
                            f"are kept at {lease.worktree_path}"
                        ),
                    },
                    run_id=task["run_id"],
                    task_id=task_id,
                )
                return
            pristine = True  # the worktree is gone: nothing left to preserve
        if not pristine:
            return
        try:
            lifecycle.release_task_lease(task_id, reason="failed, pristine", remove_branch=True)
        except lifecycle.LifecycleError:
            return
        with self._lock:
            self._leases.pop(task_id, None)

    def _maybe_auto_answer(self, spec: TaskSpec, question: str) -> None:
        """Resolve a blocking question from durable decisions, or leave it for a human.

        A routine question already answered by a scoped decision is resumed
        autonomously. A question that reappears after we applied its stored answer
        is left actionable so the human is not looped.
        """
        from middle_manager import turn_end

        conn = init_db()
        if question == turn_end.NO_REASON:
            return  # mm's placeholder is not a question a decision can answer
        if _auto_answered_before(conn, spec.task_id, question):
            store.append_event(
                conn,
                kind="blocked",
                payload={
                    "task_id": spec.task_id,
                    "question": question,
                    "summary": "recurring question after auto-answer; escalating to human",
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
            return
        context = _task_context(conn, spec.task_id)
        try:
            match = decisions.find_matching(
                conn, question, run_id=spec.run_id, task_id=spec.task_id, context=context
            )
        except decisions.StaleDecision as stale:
            # A prior answer exists but the premise changed: ask for the delta.
            store.append_event(
                conn,
                kind="blocked",
                payload={
                    "task_id": spec.task_id,
                    "question": question,
                    "summary": "premise changed since a prior decision; confirmation needed",
                    "prior_decision_id": stale.decision.id,
                    "prior_answer": stale.decision.answer,
                },
                run_id=spec.run_id,
                task_id=spec.task_id,
            )
            return
        if match is None:
            return  # leave the `question` event actionable for a human
        # The fingerprint is remembered, and `auto_answered` written, only once
        # the resume carrying the answer has launched; a refusal leaves the
        # question actionable and the answer pending for retry.
        self._deliver_stored_answer(
            conn,
            task_id=spec.task_id,
            run_id=spec.run_id,
            question=question,
            answer=match.answer,
            decision_id=match.id,
            scope=match.scope,
        )

    def answer_question(
        self,
        task_id: int,
        answer: str,
        *,
        scope: str = "run",
        rationale: str | None = None,
        min_free_gb: object = None,
        not_the_worker: int | None = None,
    ) -> dict:
        """Resume the task with the user's answer, then record it as a durable decision.

        Only the unanswered question from the task's newest turn is answered, on a
        task whose turn has ended (blocked, or failed or stopped after its blocked
        note). The decision is stored only once the resume carrying the answer has
        launched: a refused resume stores nothing, so a stored decision never pairs
        an answer with a question it was not given for.
        """
        from middle_manager import turn_end

        conn = init_db()
        task = store.get_task(conn, task_id)
        if task is None:
            raise SupervisorError(f"task {task_id} not found")
        status = task["status"]
        question = (
            turn_end.pending_question(conn, task_id) if status in ANSWERABLE_STATUSES else None
        )
        if question is None:
            if status == "in_progress" and turn_end.turn_question(conn, task_id) is not None:
                raise SupervisorError(
                    f"task {task_id}'s worker has filed a blocked note but has not ended its "
                    "turn; answer once it stops. Nothing was recorded"
                )
            raise SupervisorError(
                f"task {task_id} has nothing to answer: no unanswered blocked note from its "
                f"newest turn (it is {status}). Nothing was recorded"
            )
        message = f'{answer}\n\nThis answers what you were blocked on: "{question}"'
        resumed = self.resume_task(
            task_id,
            message,
            plan_gate=False,
            min_free_gb=min_free_gb,
            not_the_worker=not_the_worker,
        )
        decision_id = None
        # mm's own placeholder for an empty note would match every other empty note
        # in every task, so it is never stored as a decision.
        if question != turn_end.NO_REASON:
            decision_id = decisions.record_decision(
                conn,
                question=question,
                answer=answer,
                scope=scope,
                run_id=task["run_id"],
                task_id=task_id,
                rationale=rationale,
                context=_task_context(conn, task_id),
            )
        return {"task_id": task_id, **resumed, "decision_id": decision_id}

    # ------------------------------------------------------------------ #
    # Status and wait
    # ------------------------------------------------------------------ #
    def task_status(self, task_id: int) -> dict:
        conn = init_db()
        row = store.get_task(conn, task_id)
        if row is None:
            raise SupervisorError(f"task {task_id} not found")
        return dict(row)

    def run_status(self, run_id: int) -> dict:
        conn = init_db()
        run = store.get_run(conn, run_id)
        if run is None:
            raise SupervisorError(f"run {run_id} not found")
        tasks = [dict(t) for t in store.list_tasks(conn, run_id)]
        actionable = [
            {"seq": e["seq"], "kind": e["kind"], "payload": e["payload"]}
            for e in store.actionable_events(conn, run_id)
        ]
        return {
            "run": dict(run),
            "tasks": tasks,
            "actionable": actionable,
            "usage": store.usage_totals(conn, run_id),
        }

    def _all_terminal(self, run_id: int) -> bool:
        conn = init_db()
        tasks = store.list_tasks(conn, run_id)
        if not tasks:
            return False
        # Settled for now: no worker is on any task, so nothing more arrives until
        # the manager acts. A stopped or recovering task waits on it too.
        if any(t["status"] in store.RUNNING_STATUSES for t in tasks):
            return False
        # Not settled while a task is about to start again by itself: a queued steer
        # its runner thread here is about to deliver (the turn just ended, the resume
        # is next), or a continuation a refusal deferred, retried every minute. A
        # manager told "all terminal" reviews a head that is about to move.
        return not any(self._restarts_by_itself(conn, t) for t in tasks)

    def _restarts_by_itself(self, conn, task) -> bool:
        if task["status"] in lifecycle.TERMINAL_STATUSES:
            return False
        task_id = int(task["id"])
        with self._lock:
            thread = self._threads.get(task_id)
            here = (thread is not None and thread.is_alive()) or any(
                e.task_id == task_id for e in self._executions.values()
            )
        if here:
            # Its turn has ended and its thread here is still at work: it may resume the
            # task itself (a queued steer, a stored answer to the question it ended on).
            return True
        if task["status"] in NO_AUTOMATIC_LAUNCH:
            return False  # nothing restarts it but a person
        return any(pending == task_id for pending, _ in _pending_deferred(conn))

    def wait_actionable(self, run_id: int, timeout: float = 30.0, after_seq: int = 0) -> dict:
        """Block until the run has actionable events newer than ``after_seq`` (a cursor).

        Without the cursor a caller keeps seeing the same finished worker forever;
        watchers keyed on status strings then produce false "done" ticks. Pass the
        highest ``seq`` already handled to hear only what is new.
        """
        from middle_manager.command_center import wake

        if store.get_run(init_db(), run_id) is None:
            # Nothing would ever arrive for it: refuse at once, never wait it out.
            raise SupervisorError(
                f"run {run_id} not found; `mm board` lists the runs and their tasks"
            )
        deadline = time.monotonic() + timeout
        while True:
            conn = init_db()
            # Terminal first, events second, and the answer carries this pass's
            # terminal, never a later look. A turn's ending writes its status and its
            # events in one transaction (`store.end_turn`), so a run terminal at this
            # look has every ending's events committed for the read below. Read the
            # other way round, a turn ending between the two looks was "nothing new,
            # all finished" at the moment a worker finished with news.
            terminal = self._all_terminal(run_id)
            actionable = [
                e for e in store.actionable_events(conn, run_id) if int(e["seq"]) > after_seq
            ]
            # What the user did in the Command Center belongs to no run, so it has no
            # seq to put behind a cursor: it wakes every wait once, until it is seen.
            browser = wake.unseen(conn)
            if actionable or browser or terminal:
                wake.mark_seen(conn, [int(r["id"]) for r in browser])
                return {
                    "run_id": run_id,
                    "actionable": [
                        {"seq": e["seq"], "kind": e["kind"], "payload": e["payload"]}
                        for e in actionable
                    ],
                    "browser": [
                        {
                            "request_id": r["id"],
                            "kind": r["kind"],
                            "subject": r["subject"],
                            "summary": r["summary"],
                            "then": r["ack"],
                        }
                        for r in browser
                    ],
                    "all_terminal": terminal,
                }
            if time.monotonic() > deadline:
                return {
                    "run_id": run_id,
                    "actionable": [],
                    "all_terminal": False,
                    "timed_out": True,
                }
            time.sleep(0.1)

    # ------------------------------------------------------------------ #
    # Reconcile
    # ------------------------------------------------------------------ #
    def mark_orphans(self) -> list[dict]:
        """The marking half of reconcile, for the supervisor's per-minute tick.

        A runner row no thread of this supervisor holds belongs to a worker nobody
        watches: one an earlier supervisor started, or a `finishing` row whose
        recording supervisor is gone. When that worker is provably gone (no process
        runs on the pid, or one with another start time than the row recorded
        does: see `_provably_gone`) its turn can never be recorded, so the task is marked
        `needs_recovery` and an `error` event says so: the event wakes `mm wait`,
        and the heartbeat names the task under "needs me". A live process that
        cannot be proven either way is left alone (`mm health` names it).

        It never relaunches anything: no continuation is retried and no queued steer
        is sent; the task moves only when a person resumes or closes it. A stopping
        supervisor marks nothing (its drain records every turn it interrupts), and
        two marks at once write one status and one event: the status is the same
        compare-and-set a turn's end uses.

        Deciding and writing are one step under ``_lock``, the lock admission takes,
        so a mark and a launch of the same task happen in one order. An admitted
        launch lives in ``_executions`` (and then ``_threads``) before it has a
        runner row of its own, so ``held`` is computed again under the lock, with the
        row's own status, just before the write: a launch admitted first means
        nothing is marked and nothing written. A mark written first is seen by
        admission, which reads the task's status under the same lock and refuses a
        launch whose task became `needs_recovery` since it was read
        (``_just_marked_for_recovery``). The slow parts stay outside the lock: the
        ``ps`` reads that prove a worker gone run before it is taken, and the forge
        check after it is let go. Nothing under it waits on a tool or the forge;
        only the database write, as a turn's ending does (``_turn_ending``).
        """
        if self._stopping.is_set():
            return []
        conn = init_db()
        marked: list[dict] = []
        for row in store.live_runners(conn):
            task_id = int(row["task_id"])
            with self._lock:
                held = self._held_locked(row)
            if held or self._stopping.is_set():
                continue
            # Outside the lock: each proof reads `ps`.
            if not _provably_gone(row):
                continue
            finishing = row["phase"] == store.FINISHING
            # Another row of the task names a process that is not proven gone: the
            # task is not without a worker. Only this row is closed, and nothing said.
            accompanied = any(
                other["id"] != row["id"] and not _provably_gone(other)
                for other in store.live_runners_for_task(conn, task_id)
            )
            task = store.get_task(conn, task_id)
            recovered = closed = False
            with self._lock:
                # The same question again, now that nothing can be admitted: a
                # launch admitted since the read above, or a row closed by a resume
                # or a close, means this mark is no longer true. Nothing is written.
                if self._stopping.is_set() or self._held_locked(row):
                    continue
                if not _row_still_live(conn, row["id"]):
                    continue
                if accompanied:
                    closed = _close_orphaned_row(conn, row["id"])
                else:
                    recovered = self._write_orphan_mark(conn, row, task, finishing=finishing)
                    if not recovered:
                        # The task moved on (closed, delivered, resumed) or another
                        # mark won: close the row, write nothing. The turn's pushes
                        # happened either way, so the forge is compared whatever the
                        # task's status is now.
                        closed = _close_orphaned_row(conn, row["id"])
            # The forge check reads the forge: after the lock is let go.
            if accompanied:
                continue
            if recovered or closed:
                _forge_after_orphan(conn, task_id)
            if recovered:
                marked.append({"runner": row["id"], "task_id": task_id, "finishing": finishing})
        return marked

    def _held_locked(self, row) -> bool:
        """Does this supervisor hold ``row``'s task? A thread, a launch, or a recording.

        For a caller that holds ``_lock``: a runner thread alive for the task, an
        admitted execution naming it (a launch still leasing or syncing, before any
        runner row of its own exists), or this supervisor's thread recording the
        row's finished turn.
        """
        task_id = int(row["task_id"])
        thread = self._threads.get(task_id)
        return (
            self._finishing_for_locked(row) is not None
            or (thread is not None and thread.is_alive())
            or any(e.task_id == task_id for e in self._executions.values())
        )

    @staticmethod
    def _write_orphan_mark(conn, row, task, *, finishing: bool) -> bool:
        """Mark the task `needs_recovery` and close ``row`` as orphaned, in one transaction."""
        task_id = int(row["task_id"])
        what = (
            "its turn was being recorded by a supervisor that is gone"
            if finishing
            else "its worker process is gone and no supervisor recorded its turn"
        )
        # The status and the `error` that says it are one transaction, so no
        # reader sees `needs_recovery` without its reason: a `mm wait` between
        # the two used to answer "nothing new, all finished".
        return store.end_turn(
            conn,
            task_id=task_id,
            runner_id=row["id"],
            status="needs_recovery",
            exit_code=-1,
            over=store.RUNNING_STATUSES,
            row_status="orphaned",
            events=[
                store.NewEvent(
                    "error",
                    {
                        "task_id": task_id,
                        "runner": row["id"],
                        "reason_code": "orphan_gone",
                        "summary": (
                            f"task {task_id}: {what}; marked needs_recovery. Nothing "
                            f"restarts it by itself: `mm resume {task_id}` carries on "
                            f"(with any steer queued for it), or `mm task close "
                            f"{task_id}` lets it go"
                        ),
                    },
                    run_id=task["run_id"] if task else None,
                    task_id=task_id,
                )
            ],
        )

    def guard_stamps(self) -> dict[str, dict]:
        """What each runner's launch wrote to its worker's git configuration, by task.

        Held in the runner's memory for the turn, so `mm health` compares a task's
        file with it rather than with a record the worker could rewrite.
        """
        with self._lock:
            runners = dict(self._runners)
        return {
            str(task_id): stamp.payload()
            for task_id, runner in runners.items()
            if (stamp := getattr(runner, "guard_stamp", None)) is not None
        }

    def reconcile(self) -> dict:
        """Find half-alive runners and mark them for recovery (fail-closed)."""
        conn = init_db()
        findings = []
        for row in store.live_runners(conn):
            pid = row["pid"]
            finishing = self._finishing_for(row)
            if finishing is not None:
                # The worker exited and this supervisor's runner thread is still
                # recording the turn: committing, pushing, judging it. The row says
                # `running` until it is done; that is not a vanished runner, but a
                # thread that has been at it for ten minutes is stuck, and is said.
                if finishing > self.FINISHING_LIMIT_SECONDS:
                    findings.append(self._stuck_finishing(conn, row, finishing))
                continue
            # A `finishing` row no thread here holds is an orphan: `finishing`
            # belongs to the supervisor running now, and this is it (reconcile
            # runs in the supervisor). One left by a supervisor killed or restarted
            # mid-recording is closed at once, like any vanished runner.
            if not _pid_alive(pid):
                # Process is gone but no result was recorded: never assume success.
                # The status is written by the same compare-and-set as a turn's end,
                # so a task closed, delivered or taken over meanwhile keeps its own.
                task = store.get_task(conn, row["task_id"])
                # The `error` is written with the status, in one transaction.
                recovered = store.end_turn(
                    conn,
                    task_id=int(row["task_id"]),
                    runner_id=row["id"],
                    status="needs_recovery",
                    exit_code=-1,
                    over=store.RUNNING_STATUSES,
                    row_status="orphaned",
                    events=[
                        store.NewEvent(
                            "error",
                            {
                                "task_id": row["task_id"],
                                "summary": "runner process vanished without a result; "
                                "marked needs_recovery",
                            },
                            run_id=task["run_id"] if task else None,
                            task_id=row["task_id"],
                        )
                    ],
                )
                if not recovered:
                    store.update_runner(conn, row["id"], status="orphaned")
                    # The task moved on meanwhile; its turn's pushes are compared anyway.
                    _forge_after_orphan(conn, int(row["task_id"]))
                if recovered:
                    _forge_after_orphan(conn, int(row["task_id"]))
                findings.append(
                    {
                        "runner": row["id"],
                        "task_id": row["task_id"],
                        "action": "orphaned->needs_recovery",
                    }
                )
        # Recovery may have freed slots, and a restart has no other trigger.
        retried = self.retry_deferred_continuations()
        return {"reconciled": findings, "continuations": retried}

    #: How long a runner thread may spend recording a turn after its worker
    #: exited (committing, pushing, judging it) before reconcile calls it stuck.
    FINISHING_LIMIT_SECONDS = 600.0

    def _finishing_for(self, row) -> float | None:
        """Seconds this supervisor's own thread has been finishing ``row``'s turn.

        None when no thread here holds the row. Zero while the worker is still
        running (the row is live for the ordinary reason).
        """
        with self._lock:
            return self._finishing_for_locked(row)

    def _finishing_for_locked(self, row) -> float | None:
        """`_finishing_for`, for a caller that already holds ``self._lock``."""
        runner = self._runners.get(int(row["task_id"]))
        thread = self._threads.get(int(row["task_id"]))
        if (
            runner is None
            or runner.runner_id != row["id"]
            or thread is None
            or not thread.is_alive()
        ):
            return None
        exited = runner.exited_at
        return 0.0 if exited is None else time.monotonic() - exited

    def _recording_here(self, row, *, locked: bool = False) -> bool:
        """True while a runner thread of this supervisor records ``row``'s finished turn.

        That is what `finishing` means: the worker exited and the supervisor
        running now is committing, pushing and judging its turn. A `finishing`
        row no thread here holds was left by a supervisor that is gone.
        """
        if row["phase"] != store.FINISHING or row["status"] not in ("starting", "running"):
            return False
        held = self._finishing_for_locked(row) if locked else self._finishing_for(row)
        return held is not None

    def _stuck_finishing(self, conn, row, seconds: float) -> dict:
        minutes = int(seconds // 60)
        task_id = int(row["task_id"])
        if row["id"] not in self._stuck_said:
            self._stuck_said.add(row["id"])
            task = store.get_task(conn, task_id)
            store.append_event(
                conn,
                kind="error",
                payload={
                    "task_id": task_id,
                    "runner": row["id"],
                    "summary": (
                        f"task {task_id}'s worker exited {minutes} minutes ago and its runner "
                        f"is still recording the turn: a commit, push or hook in its worktree "
                        f"has not returned in {minutes} min. It may be slow or hung; look for "
                        "the git process there. The task keeps its status until the runner "
                        "finishes"
                    ),
                },
                run_id=task["run_id"] if task else None,
                task_id=task_id,
            )
        return {
            "runner": row["id"],
            "task_id": task_id,
            "action": f"stuck finishing for {minutes} min",
        }

    # How long a stop waits for an interrupted worker to exit before killing it,
    # and then for the runner thread to finish recording the retired session.
    STOP_DRAIN_SECONDS = 20.0
    STOP_KILL_SECONDS = 5.0
    #: How long a resume waits for an interrupted turn whose worker has exited to
    #: finish recording (its forge compare reads and may fetch).
    RETIRED_RECORD_SECONDS = 120.0

    def stop_task(
        self,
        task_id: int,
        *,
        reason: str,
        not_the_worker: int | None = None,
        ending: str = "closed",
    ) -> dict:
        """Stop the task's worker and retire its session, without touching its status.

        ``ending`` is the status the caller is about to give the task (a close:
        ``closed``). The retired turn's ending says the task is over, with that
        status, not that a newer session took it over: no newer session exists.

        Used by `mm task close`: a task the manager ends must not keep a worker
        running in a worktree that is about to be removed. The runner is marked
        superseded *before* the signal, so its exit is recorded as a retired
        session (``runner_superseded``) rather than stamped on the task as
        ``failed``. A worker that ignores the interrupt is killed. A launch still
        starting sees the supersede and never starts its worker.

        A worker this supervisor did not start (it outlived a supervisor restart)
        has no runner here, only a runner row with its pid. Workers run in their
        own session, so the pid is its process group: that group is interrupted
        and then killed the same way, and the row is closed out here because no
        runner thread will.
        """
        conn = init_db()
        task = store.get_task(conn, task_id)
        if task is None:
            raise SupervisorError(f"task {task_id} not found")
        unproven, cleared = self._find_unproven(conn, task, not_the_worker=not_the_worker)
        if cleared is not None and not unproven:
            self._clear_unproven(conn, task, cleared, command="close")
        if unproven:
            # It may be the worker: nothing is signalled, the row is kept, and the
            # caller (close) refuses, so no worktree is removed from under it.
            pids = [int(r["pid"]) for r in unproven]
            note = (
                f"{_pids(unproven)} on task {task_id}'s runner row is alive but cannot be proven "
                "to be its worker, so nothing was signalled and the task is unchanged; "
                f"{procs.how_to_check(pids[0])}"
            )
            store.append_event(
                conn,
                kind="worker_stop",
                payload={
                    "task_id": task_id,
                    "reason": reason,
                    "unproven_pids": pids,
                    "was_running": True,
                    "killed": False,
                    "still_running": True,
                    "note": note,
                },
                run_id=task["run_id"],
                task_id=task_id,
            )
            return {
                "task_id": task_id,
                "was_running": True,
                "killed": False,
                "stopped": False,
                "superseded_runners": [],
                "unproven_pids": pids,
                "note": note,
            }
        with self._lock:
            runner = self._runners.get(task_id)
            thread = self._threads.get(task_id)
        if (
            runner is not None
            and runner.exited_at is not None
            and thread is not None
            and thread.is_alive()
        ):
            # The worker exited and its turn is being recorded (commit, push,
            # verdict). That is waited for, not cut: the worktree is removed only
            # once nothing runs in it, and the turn's own ending comes first.
            thread.join(timeout=self.STOP_DRAIN_SECONDS + self.STOP_KILL_SECONDS)
            if thread.is_alive():
                return self._refuse_while_finishing(conn, task, runner, reason, retired=False)
            with self._lock:
                runner = self._runners.get(task_id)
                thread = self._threads.get(task_id)
        retired = store.supersede_runners(conn, task_id, reason=reason, ending=ending)
        own = runner.runner_id if runner is not None else None
        orphans = []
        for entry in retired:
            if entry["runner"] == own:
                continue
            # Only a process that provably is the worker its row started is
            # signalled; a row naming a dead or unproven process is closed as is.
            row = store.get_runner(conn, entry["runner"])
            who = procs.row_identity(row) if row is not None else procs.GONE
            if who == procs.WORKER:
                orphans.append({**entry, "pid_started": row["pid_started"]})
            else:
                self._close_leftover(conn, task, row, reason=reason, who=who, ending=ending)
        was_running = (runner is not None and runner.is_running()) or bool(orphans)
        killed = False
        if runner is not None:
            runner.interrupt()
        for orphan in orphans:
            _signal_group(orphan["pid"], runner_signal="interrupt")
        deadline = time.monotonic() + self.STOP_DRAIN_SECONDS
        if thread is not None and thread.is_alive():
            thread.join(timeout=self.STOP_DRAIN_SECONDS)
        while orphans and time.monotonic() < deadline:
            if not any(_worker_group_alive(o["pid"]) for o in orphans):
                break
            time.sleep(0.1)
        if runner is not None and runner.is_running():
            runner.kill()
            killed = True
        for orphan in orphans:
            # Proven again: up to a whole drain has passed since the first proof,
            # and a pid freed in that time may already be someone else's.
            if _still_the_worker(orphan):
                _signal_group(orphan["pid"], runner_signal="kill")
                killed = True
        # The runner thread may still be recording the turn (or, after a natural
        # exit, committing and pushing it); let it finish before the caller moves on.
        if thread is not None and thread.is_alive():
            thread.join(timeout=self.STOP_KILL_SECONDS)
        kill_deadline = time.monotonic() + self.STOP_KILL_SECONDS
        while orphans and time.monotonic() < kill_deadline:
            if not any(_worker_group_alive(o["pid"]) for o in orphans):
                break
            time.sleep(0.1)
        still_running = (runner is not None and runner.is_running()) or any(
            _still_the_worker(o) for o in orphans
        )
        if not still_running and runner is not None and thread is not None and thread.is_alive():
            # The process is gone but its runner has not returned from the last
            # step it began (a commit hook, a push): the worktree stays.
            return self._refuse_while_finishing(conn, task, runner, reason, retired=True)
        for orphan in orphans:
            if _still_the_worker(orphan):
                continue
            store.update_runner(
                conn, orphan["runner"], status="superseded", exit_code=-1, result_recorded=1
            )
            if store.runner_superseded_recorded(conn, orphan["runner"]):
                continue  # its own runner thread already said it: once per runner
            store.append_event(
                conn,
                kind="runner_superseded",
                payload={
                    "task_id": task_id,
                    "runner": orphan["runner"],
                    "session_id": orphan["session_id"],
                    "reason": reason,
                    "reason_code": runner_mod.TASK_OVER,
                    "found_status": ending,
                    "orphaned": True,
                },
                run_id=task["run_id"],
                task_id=task_id,
            )
        store.append_event(
            conn,
            kind="worker_stop",
            payload={
                "task_id": task_id,
                "reason": reason,
                "superseded_runners": retired,
                "orphaned_workers": [o["pid"] for o in orphans],
                "was_running": was_running,
                "killed": killed,
                "still_running": still_running,
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        return {
            "task_id": task_id,
            "was_running": was_running,
            "killed": killed,
            "stopped": not still_running,
            "superseded_runners": retired,
        }

    def _refuse_while_finishing(self, conn, task, runner, reason: str, *, retired: bool) -> dict:
        """A stop that cannot go ahead because the turn's last step is still running."""
        task_id = int(task["id"])
        exited = runner.exited_at
        age = 0 if exited is None else int(time.monotonic() - exited)
        minutes, seconds = divmod(age, 60)
        took = f"{minutes} min {seconds} s" if minutes else f"{seconds} s"
        if retired:
            note = (
                f"task {task_id}'s worker has stopped, and its turn was retired so it records "
                f"nothing more, but its runner has been in the turn's last step (a commit, a "
                f"push or a hook) for {took} since the worker exited. The task and its "
                f"worktree are unchanged; close again once `mm health` no longer shows task "
                f"{task_id} finishing"
            )
        else:
            note = (
                f"task {task_id}'s worker exited {took} ago and its runner is still recording "
                f"the turn (committing, pushing); nothing was changed and the worktree is "
                f"kept. `mm wait {task['run_id']}` (its run), then close again"
            )
        store.append_event(
            conn,
            kind="worker_stop",
            payload={
                "task_id": task_id,
                "reason": reason,
                "was_running": False,
                "killed": False,
                "still_running": False,
                "finishing_seconds": age,
                "note": note,
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        return {
            "task_id": task_id,
            "was_running": False,
            "killed": False,
            "stopped": False,
            "finishing_seconds": age,
            "superseded_runners": [],
            "note": note,
        }

    def release_task_lease(self, task_id: int, *, remove_branch: bool = False) -> None:
        with self._lock:
            entry = self._leases.pop(task_id, None)
        if entry is None:
            return
        lease, repo_path = entry
        LeaseManager(lease.backend).release(lease, repo_path=repo_path, remove_branch=remove_branch)

    def shutdown(self) -> dict:
        """Stop starting workers, interrupt every running one, and wait for each turn.

        The stopping flag goes up first: from then on admission refuses, so the
        end of an interrupted turn cannot start a new worker (a queued steer, a
        stored answer or a deferred continuation stays queued and is tried by the
        next supervisor), and no worktree is removed. The runner threads are
        daemon threads: returning straight after the interrupt let the process
        exit before any of them recorded its turn. Each thread gets one shared
        bounded drain; a worker still running after it is killed. An interrupted
        turn is recorded as `worker_stopped`, for `mm resume`.

        A worker is its whole process group: a leader that exited while a child in
        its group still holds the output is still running, and is interrupted and
        killed through the group (with proof the group is still this turn's, see
        ``RunnerGuardian._signal_group``). Output still open after the group's kill
        is held by a process outside the group; the runner stops waiting for it and
        records the turn, naming the holder.

        Returns the tasks interrupted, killed, whose output a process outside the
        group held (``held_open``, with the holders' pids), and still recording their
        turn when it gave up (``unfinished``).

        The git, gh and treehouse commands the supervisor started run in process
        groups of their own, so they would outlive it. A turn's end (its auto-commit,
        its forge read, its push) is waited for inside the drain; whatever is still
        running when the drain's time is up is stopped like a cut (SIGTERM, the
        grace, SIGKILL; :func:`process_group.stop_running`) before the threads get
        their last wait, so a stopped push is recorded as not pushed, and once more
        after it; from that last sweep on, nothing starts there (a command a thread
        still asks for answers as a cut). Those are returned as ``stopped_commands``
        and recorded in one event. Stopping them loses no work: what a stopped
        commit or push would have sent is still in the worktree, for ``mm resume``.
        """
        self._stopping.set()
        drain_deadline = time.monotonic() + self.STOP_DRAIN_SECONDS
        # The running workers are interrupted first, so they get the whole drain.
        interrupted = self._interrupt_running(set())
        # A launch admitted before the flag went up may still be leasing, syncing
        # or provisioning, and is in no snapshot yet. Wait for each to start its
        # runner thread (which then refuses to start the worker) or to give its
        # slot back; then look again, so those threads are joined too, and a
        # worker that started across the flag is interrupted.
        while self._admissions_in_flight() and time.monotonic() < drain_deadline:
            time.sleep(0.05)
        interrupted = self._interrupt_running(interrupted)
        with self._lock:
            threads = dict(self._threads)
            side = list(self._side_threads)
        # The server's maintenance pass is waited for like a side thread: a launch it
        # prepares (a pending continuation's resume) ends as any launch does at a
        # stop, and its git, gh and treehouse are stopped below with the rest.
        maintenance = self.maintenance_thread
        if maintenance is not None:
            side.append(maintenance)
        waiting = [*threads.values(), *side]
        for thread in waiting:
            if thread.is_alive():
                thread.join(timeout=max(0.0, drain_deadline - time.monotonic()))
        killed = []
        with self._lock:
            runners = dict(self._runners)
        for task_id, runner in runners.items():
            if runner.is_running():  # every runner now, not only those first seen
                runner.kill()
                killed.append(task_id)
        # A turn's end still in a git command (a slow push, say) when the drain's time
        # is up: the command is stopped, and the thread gets the wait below to record
        # the turn as not pushed.
        stopped = process_group.stop_running()
        deadline = time.monotonic() + self.STOP_KILL_SECONDS
        for thread in waiting:
            if thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        # Nothing in a killed group can still hold its output, so a process outside
        # the group does: stop waiting for it, so the turn is recorded all the same.
        held_open = []
        for task_id, runner in runners.items():
            still_open = getattr(runner, "output_still_open", None)
            if still_open is not None and still_open():
                runner.abandon_output()
                held_open.append({"task_id": task_id, "holders": list(runner.output_holders)})
        if held_open:
            deadline = time.monotonic() + self.STOP_KILL_SECONDS
            for entry in held_open:
                thread = threads.get(entry["task_id"])
                if thread is not None and thread.is_alive():
                    thread.join(timeout=max(0.0, deadline - time.monotonic()))
        drained = {
            "interrupted": sorted(interrupted),
            "killed": sorted(killed),
            "unfinished": sorted(t for t, thread in threads.items() if thread.is_alive()),
            "launching": self._record_launches_cut_short(),
        }
        if held_open:
            drained["held_open"] = held_open
        # Anything a thread started in its last wait is stopped too, and from here a
        # thread still alive starts nothing (its command answers as a cut): none
        # outlives us.
        stopped += process_group.stop_running(last=True)
        if stopped:
            drained["stopped_commands"] = stopped
            with contextlib.suppress(Exception):
                store.append_event(
                    init_db(),
                    kind=COMMANDS_STOPPED_EVENT,
                    payload={
                        "commands": stopped,
                        "summary": (
                            f"the supervisor stopped {len(stopped)} command(s) it had started "
                            "that were still running: "
                            + "; ".join(str(c["command"]) for c in stopped)
                        ),
                    },
                )
        return drained

    def _interrupt_running(self, already: set[int]) -> set[int]:
        """Interrupt every running worker not interrupted yet; return all interrupted."""
        with self._lock:
            runners = dict(self._runners)
        done = set(already)
        for task_id, runner in runners.items():
            if task_id not in done and runner.is_running():
                runner.interrupt()
                done.add(task_id)
        return done

    def _record_launches_cut_short(self) -> list[int]:
        """Tasks whose launch was still being prepared when the drain ran out.

        No worker of theirs will start (the runner checks the stopping flag), but
        nothing else would say so: the task stays `requested` holding a lease. Each
        is recorded `worker_stopped` here, for `mm resume`.
        """
        with self._lock:
            tasks = sorted(
                {
                    e.task_id
                    for e in self._executions.values()
                    if e.task_id is not None
                    and (
                        not e.bound
                        or (
                            self._threads.get(e.task_id) is not None
                            and self._threads[e.task_id].ident is None
                        )
                    )
                }
            )
        if not tasks:
            return []
        from middle_manager import turn_end

        conn = init_db()
        for task_id in tasks:
            task = store.get_task(conn, task_id)
            if task is None:
                continue
            summary = (
                "the supervisor stopped while this launch was still being prepared, so no "
                f"worker started; `mm resume {task_id}` starts it once the supervisor is running"
            )
            # The same compare-and-set as a turn's end, with its event in the same
            # transaction: only over the launch's working status, and a task closed
            # meanwhile keeps its status with no `worker_stopped` said over it.
            store.end_turn(
                conn,
                task_id=task_id,
                runner_id=None,
                status=turn_end.WORKER_STOPPED,
                exit_code=-1,
                over=store.RUNNING_STATUSES,
                events=[
                    store.NewEvent(
                        turn_end.WORKER_STOPPED,
                        {
                            "task_id": task_id,
                            "head_sha": None,
                            "session_id": None,
                            "summary": summary,
                            "reasons": [summary],
                            "unpushed": 0,
                            "phase": "not_started",
                        },
                        run_id=task["run_id"],
                        task_id=task_id,
                    )
                ],
            )
        return tasks


#: Why a steer during `finishing` is queued, not sent as an interrupt.
_RECORDING_NOT_INTERRUPTED = (
    "task {task_id}'s worker already exited and its turn is being recorded "
    "(committing, pushing), so there is nothing left to interrupt: the turn is recorded "
    "and the steer travels with the resume that follows it"
)


def _fail_dispatch(conn, task_id: int, run_id: int, kind: str, payload: dict) -> bool:
    """Mark a task whose dispatch could not start its worker `failed`, with the event why.

    The same compare-and-set as a turn's end (`store.end_turn`, no runner): the
    status and its event are one transaction, so no reader sees `failed` without
    the reason, and a task closed meanwhile keeps its status and gets neither.
    """
    return store.end_turn(
        conn,
        task_id=task_id,
        runner_id=None,
        status="failed",
        exit_code=-1,
        over=store.RUNNING_STATUSES,
        events=[store.NewEvent(kind, payload, run_id=run_id, task_id=task_id)],
    )


def _checked_turn_limit(value: object) -> str | None:
    """A dispatch's own turn limit as it will be stored, or None for the configured one."""
    from middle_manager.config import ConfigError, parse_turn_limit

    if value is None or str(value).strip() == "":
        return None
    try:
        parse_turn_limit(str(value))
    except ConfigError as exc:
        raise SupervisorError(f"--time-limit: {exc}") from exc
    return str(value).strip()


def _is_over(conn, task_id: int) -> bool:
    """True when the task was ended by the manager: closed, cancelled or delivered."""
    task = store.get_task(conn, task_id)
    return task is None or task["status"] in lifecycle.TERMINAL_STATUSES


def _just_marked_for_recovery(conn, task_id: int) -> str | None:
    """The refusal for a launch whose task was marked for recovery since it was read.

    Read under the supervisor's lock, the one `mark_orphans` writes its mark under,
    so the mark and this launch happen in one order: a launch admitted first is
    seen by the mark, and a mark written first is seen here.
    """
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None or row["status"] not in NO_AUTOMATIC_LAUNCH:
        return None
    return (
        f"task {task_id} was just marked for recovery: its worker's process is gone and no "
        "supervisor recorded its turn, so nothing was started. Run `mm reconcile`, then "
        f"`mm resume {task_id}`"
    )


def _row_still_live(conn, runner_id: str) -> bool:
    """Is the runner row still `starting` or `running`, as live rows are read?"""
    row = conn.execute("SELECT status FROM runners WHERE id = ?", (runner_id,)).fetchone()
    return row is not None and row["status"] in ("starting", "running")


def _close_orphaned_row(conn, runner_id: str) -> bool:
    """Close a gone worker's row as orphaned, only while it is still open; say if it was."""
    closed = conn.execute(
        "UPDATE runners SET status = 'orphaned' WHERE id = ? AND status IN ('starting', 'running')",
        (runner_id,),
    ).rowcount
    conn.commit()
    return bool(closed)


def _forge_after_orphan(conn, task_id: int) -> None:
    """A turn nobody recorded still had its forge compared: now, as the orphan is reaped.

    The read kept at the turn's launch is the baseline, and the compare spans that
    turn (what moved may be fetched to be read), so a push the worker made before
    its supervisor died is judged now, not at a next launch that may never come.
    Best effort: a check that fails leaves it to the next launch's compare.
    """
    from middle_manager import worker_push

    with contextlib.suppress(Exception):
        worker_push.check_all(conn, task_id, during_turn=True)


def _still_the_worker(orphan: dict) -> bool:
    """True while the pid an orphan entry names is still, provably, that worker."""
    return procs.identity(orphan["pid"], orphan.get("pid_started")) == procs.WORKER


def _pids(rows) -> str:
    pids = [str(r["pid"]) for r in rows]
    return f"pid {pids[0]}" if len(pids) == 1 else f"pids {', '.join(pids)}"


def _unproven_refusal(task_id: int, rows, what: str) -> str:
    return (
        f"{_pids(rows)} on task {task_id}'s runner row is alive but cannot be proven to be its "
        f"worker (the row kept no start time, or ps could not read one), so {what}; "
        f"{procs.how_to_check(rows[0]['pid'])}"
    )


def _self_contained(conn, task, message: str | None) -> tuple[str | None, bool]:
    """The message plus the brief's standing scope, and whether any scope was found.

    A bare resume (no message) sends nothing new, so nothing is appended: the
    session already holds the brief. A brief archived without the four sections
    — from before they were required — is passed through unchanged.
    """
    if not message:
        return message, False
    try:
        from middle_manager import brief_lint, pr_body

        scope = brief_lint.standing_scope(pr_body.archived_brief(conn, task))
    except Exception:  # noqa: BLE001 - a missing archive never blocks a resume
        scope = None
    if not scope:
        return message, False
    return f"{message}\n\n{scope}", True


def _fresh_start(conn, task, repo_row, message: str | None, ends_at: str) -> dict | None:
    """What a first launch from ``mm resume`` hands the worker, or None to resume as usual.

    Only a task with an archived brief qualifies: without one there is nothing
    more to send than the continuation already carries.
    """
    try:
        from middle_manager import pr_body

        brief = pr_body.archived_brief(conn, task)
    except Exception:  # noqa: BLE001 - a missing archive falls back to a plain resume
        brief = ""
    if not brief.strip():
        return None
    from middle_manager import environment, memory

    task_id = int(task["id"])
    instructions = f"{brief.rstrip()}\n\n{message}" if message else brief
    block = process_env = None
    if repo_row is not None and task["worktree_path"]:
        prepared = environment.prepare(
            conn,
            repo_row,
            task_id=task_id,
            worktree=task["worktree_path"],
            branch=task["branch"],
            ends_at=ends_at,
        )
        block, process_env = prepared.block, prepared.process_env
    repo = repo_row["name"] if repo_row is not None else None
    return {
        "instructions": instructions,
        "memory_preamble": (
            memory.worker_context(repo, task_id=task_id, ends_at=ends_at) if repo else None
        ),
        "environment": block,
        "process_env": process_env,
    }


def _plan_gate(conn, task_id: int, force_reason: str | None) -> str | None:
    """Refuse an unreviewed plan; return the --force-unreviewed reason to record, or None.

    The reason is recorded by :func:`_record_forced` only once the launch is
    admitted, so a launch the gates then refuse leaves nothing behind.
    """
    from middle_manager import plan_review

    refused = plan_review.refusal(conn, task_id)
    if refused is None:
        return None
    reason = (force_reason or "").strip()
    if not reason:
        raise SupervisorError(refused)
    return reason


def _record_forced(conn, task_id: int, reason: str, *, via: str) -> None:
    from middle_manager import plan_review

    try:
        plan_review.require_reviewed(conn, task_id, force_reason=reason, via=via)
    except plan_review.PlanReviewError as exc:
        raise SupervisorError(str(exc)) from exc


def _preview(message: object, width: int = 72) -> str:
    text = " ".join(str(message or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _why_checkpoint(provider: str, drifted: dict | None, task_id: int) -> str:
    """Why a steer waits for the turn to end, said where it bites."""
    if drifted is None or provider == "codex":  # Codex never interrupt-steers
        return "provider does not support mid-flight steer"
    installed = drifted.get("installed")
    seen = (
        f"installed {provider} {installed}"
        if installed
        else f"{provider}'s version can't be read and"
    )
    return (
        f"queued until the turn ends because {seen} differs from the probed "
        f"{drifted['recorded']}; re-probe with `{drifted['remedy']}`, or interrupt anyway "
        f'with `mm steer {task_id} --interrupt --reason "..."`'
    )


def _split_replaced(pending: list[tuple[int, dict]]) -> tuple[list, list]:
    """Everything after the last replacing message is included; the rest is superseded."""
    cut = 0
    for index, (_event_id, payload) in enumerate(pending):
        if payload.get("delivery") == "replace":
            cut = index
    return pending[cut:], pending[:cut]


def _compose_checkpoint(included: list[tuple[int, dict]]) -> str:
    """One message a worker can act on from several queued ones, in the order sent."""
    if len(included) == 1:
        return str(included[0][1].get("message") or "")
    parts = [
        f"{len(included)} messages were queued while your last turn ran. They are given in "
        "the order they were sent; each later one supplements the earlier ones unless it "
        "says otherwise."
    ]
    for number, (event_id, payload) in enumerate(included, start=1):
        parts.append(
            f"--- message {number} of {len(included)} (steer event {event_id}) ---\n"
            f"{payload.get('message') or ''}"
        )
    return "\n\n".join(parts)


def _latest_deferred(conn, task_id: int) -> dict | None:
    """The deferral still in force: the newest one, unless a launch followed it.

    A resume after it ends that episode, so the next refusal for the same reason
    is a new deferral, and is said (as `_pending_deferred` reads it too).
    """
    row = conn.execute(
        "SELECT id, payload FROM events WHERE task_id = ? AND kind = 'continuation_deferred' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    launched = conn.execute(
        "SELECT 1 FROM events WHERE task_id = ? AND kind = 'resumed' AND id > ? LIMIT 1",
        (task_id, row["id"]),
    ).fetchone()
    if launched is not None:
        return None
    try:
        return json.loads(row["payload"])
    except (ValueError, TypeError):
        return None


def _steers_delivered(conn, task_id: int) -> tuple[int, set[int]]:
    """The task's steer ids a launch carried, and the id of the newest legacy boundary.

    A ``resumed`` (or ``steer_applied``) names the steers it delivered; a
    ``steer_applied`` that names none is from before that record existed and
    marks everything older as delivered (its id is the boundary, else 0).
    """
    delivered: set[int] = set()
    boundary = 0
    for row in conn.execute(
        "SELECT id, kind, payload FROM events WHERE task_id = ? "
        "AND kind IN ('resumed', 'steer_applied')",
        (task_id,),
    ).fetchall():
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            continue
        ids = [
            *(payload.get("steer_events") or ()),
            *(payload.get("superseded_steer_events") or ()),
        ]
        if ids:
            delivered.update(int(i) for i in ids if i)
        elif row["kind"] == "steer_applied":
            boundary = max(boundary, int(row["id"]))
    return boundary, delivered


def _pending_deferred(conn) -> list[tuple[int, dict]]:
    """Tasks whose newest deferred continuation has not been launched.

    A deferred steer is launched only when a launch carried its steers (every
    one of them is named by a ``resumed``); another steer's resume, written
    after it, does not count. Any other deferral is launched by the first
    ``resumed`` after it.
    """
    rows = conn.execute(
        "SELECT task_id, MAX(id) AS last FROM events WHERE kind = 'continuation_deferred' "
        "GROUP BY task_id"
    ).fetchall()
    out: list[tuple[int, dict]] = []
    for row in rows:
        payload_row = conn.execute(
            "SELECT payload FROM events WHERE id = ?", (row["last"],)
        ).fetchone()
        try:
            payload = json.loads(payload_row["payload"])
        except (ValueError, TypeError):
            continue
        task_id = int(row["task_id"])
        steers = [int(i) for i in payload.get("steer_events") or () if i]
        if payload.get("kind") == "steer" and steers:
            boundary, delivered = _steers_delivered(conn, task_id)
            if all(i in delivered or i <= boundary for i in steers):
                continue
        else:
            launched = conn.execute(
                "SELECT 1 FROM events WHERE task_id = ? AND kind = 'resumed' AND id > ? LIMIT 1",
                (task_id, row["last"]),
            ).fetchone()
            if launched is not None:
                continue
        out.append((task_id, payload))
    return out


def _task_context(conn, task_id: int) -> str | None:
    """A compact premise fingerprint for a task's decisions.

    Uses the task's repo base SHA: if the repository state a decision was made
    under has moved, the decision is treated as premise-changed on reuse. This is
    a conservative proxy for "relevant repository facts changed".
    """
    row = conn.execute("SELECT base_sha FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    base = row["base_sha"]
    return f"repo@{base[:12]}" if base else None


def _auto_answered_before(conn, task_id: int, question: str) -> bool:
    """Whether a stored decision already answered this question for this task.

    Read from the recorded ``auto_answered`` events, so the guard against looping
    a worker on the same answer survives a supervisor restart.
    """
    import json

    fp = decisions.fingerprint(question)
    for row in conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'auto_answered'", (task_id,)
    ).fetchall():
        try:
            asked = json.loads(row["payload"]).get("question")
        except (TypeError, ValueError):
            continue
        if asked and decisions.fingerprint(str(asked)) == fp:
            return True
    return False
