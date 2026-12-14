"""Worktree lease lifecycle.

A lease is an identity-bound, isolated Git worktree branched from a repository's
base clone. Workers only ever touch their leased worktree.

Two backends implement the same ``Lease`` contract:

- ``git`` — the always-available reference backend using plain ``git worktree``
  under ``.mm/worktree-pools/``.
- ``treehouse`` — the pinned companion (https://github.com/kunchenguid/treehouse),
  which maintains a pool of pre-warmed, reusable worktrees. We use its
  non-interactive lease interface: ``treehouse get --lease --json`` durably
  reserves a pooled worktree and prints ``{path, lease_id, ...}``; ``treehouse
  return <path> --force --if-lease-id <id>`` releases it.

Backend selection: an explicit ``backend`` argument wins; otherwise ``auto``
consults ``MM_LEASE_BACKEND`` and then prefers ``treehouse`` when its binary is on
PATH, falling back to ``git``. Either way the lease is recorded in SQLite so
recovery and reconcile can find and clean up orphans.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from middle_manager import git_door, process_group
from middle_manager.companions import companion_bin, has_companion
from middle_manager.paths import worktree_pools_dir
from middle_manager.state import init_db, store


class LeaseError(Exception):
    pass


@dataclass
class Lease:
    id: str
    repo_id: int | None
    task_id: int | None
    branch: str
    worktree_path: str
    base_sha: str | None
    backend: str
    #: Set when a sparse repository's worktree could not be made sparse: the worker
    #: then has more of the repository than it should, and dispatch says so.
    sparse_warning: str | None = None


#: The same bound as every other end-of-turn git call: a hung git (a lock, a
#: credential prompt, a hook) gives up instead of holding the caller forever.
GIT_TIMEOUT_SECONDS = 300


def _git(args: list[str], cwd: str) -> str:
    try:
        proc = git_door.run([*args], cwd=cwd, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise LeaseError(
            f"git {' '.join(args)} did not finish in {GIT_TIMEOUT_SECONDS} s"
        ) from None
    if proc.returncode != 0:
        raise LeaseError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


# --------------------------------------------------------------------------- #
# Treehouse backend helpers (pure argv/JSON so they are unit-testable)
# --------------------------------------------------------------------------- #


def _th_acquire_argv(holder: str) -> list[str]:
    return ["treehouse", "get", "--lease", "--json", "--lease-holder", holder]


def _th_return_argv(path: str, lease_id: str) -> list[str]:
    return ["treehouse", "return", path, "--force", "--if-lease-id", lease_id]


def _th_status_argv() -> list[str]:
    return ["treehouse", "status", "--json"]


def _parse_lease_json(text: str) -> dict:
    """Parse ``treehouse get --lease --json`` stdout into a lease dict."""
    try:
        data = json.loads(text.strip())
    except (ValueError, TypeError) as exc:
        raise LeaseError(f"could not parse treehouse lease JSON: {text!r}") from exc
    if "path" not in data or "lease_id" not in data:
        raise LeaseError(f"treehouse lease JSON missing path/lease_id: {data!r}")
    return data


class TreehouseCut(LeaseError):
    """treehouse did not answer within its limit: an ordinary lease failure, said so."""


#: How long one ``treehouse get`` may take. It fetches ``origin`` before it hands
#: out a slot (mm does not pass ``--no-fetch``), so it waits on the forge.
TREEHOUSE_GET_SECONDS = 300

#: How long one lease may spend asking treehouse for slots, over every attempt.
#: The supervisor thread serving the dispatch waits on it, holding an admission slot.
TREEHOUSE_LEASE_SECONDS = 600

#: How long a ``treehouse return`` (local) may take.
TREEHOUSE_RETURN_SECONDS = 60


def _run_treehouse(argv: list[str], cwd: str, *, timeout: float = TREEHOUSE_RETURN_SECONDS) -> str:
    """Run treehouse; a failure, or no answer within ``timeout``, is a :class:`LeaseError`.

    treehouse runs git (a ``get`` fetches ``origin`` first), so it runs in a process
    group of its own, with no terminal to prompt on, and at its limit the group is
    stopped (SIGTERM, then SIGKILL) and its git with it.
    """
    # Prefer the provisioned copy under .mm/tools/bin; fall back to PATH. The argv
    # builders stay pure (argv[0] == "treehouse") so only the executable is swapped.
    resolved = companion_bin(argv[0]) or argv[0]
    try:
        proc = process_group.run([resolved, *argv[1:]], cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TreehouseCut(
            f"{' '.join(argv[:2])} did not answer within {timeout:g} seconds"
        ) from None
    if proc.returncode < 0:
        # Ended by a signal before it answered (the supervisor's stop ends the groups
        # it started): as unfinished as a cut, and it may have leased a slot too.
        raise TreehouseCut(f"{' '.join(argv[:2])} was stopped by signal {-proc.returncode}")
    if proc.returncode != 0:
        # Update banners go to stderr; only surface it on failure.
        raise LeaseError(f"{' '.join(argv)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def resolve_backend(backend: str | None) -> str:
    """Resolve a backend name. Explicit wins; else env; else auto-detect.

    ``MM_LEASE_BACKEND`` lets the runtime prefer git (e.g. the hermetic test
    suite) or force treehouse without code changes.
    """
    if backend not in (None, "auto"):
        if backend not in ("git", "treehouse"):
            raise LeaseError(f"unknown lease backend {backend!r}")
        return backend
    env = os.environ.get("MM_LEASE_BACKEND")
    if env in ("git", "treehouse"):
        return env
    if env not in (None, "", "auto"):
        raise LeaseError(f"unknown MM_LEASE_BACKEND {env!r}")
    return "treehouse" if has_companion("treehouse") else "git"


class LeaseManager:
    """Acquire and release worktree leases against a repository base clone."""

    def __init__(self, backend: str | None = None) -> None:
        self.backend = resolve_backend(backend)

    def acquire(
        self,
        *,
        repo_path: str,
        repo_id: int | None = None,
        task_id: int | None = None,
        branch_prefix: str = "mm",
        branch: str | None = None,
        sparse_paths: list[str] | None = None,
    ) -> Lease:
        """Lease a fresh worktree; a fresh branch unless ``branch`` names the task's own.

        ``branch`` is for a task getting its worktree *back* (issue #58): the
        pull request, the remote, and every record already carry that name, so
        the rebuilt checkout is put on it — the existing local branch when the
        base clone still has one, a new branch at the clone's head otherwise.
        The caller moves it to the right commit afterwards.

        ``sparse_paths`` (a sparse repository's cone directories) makes the worktree
        sparse on exactly those; None is a full checkout, exactly as before. A
        worktree that could not be made sparse is still handed out, with
        ``sparse_warning`` saying why.
        """
        if self.backend == "treehouse":
            return self._acquire_treehouse(
                repo_path, repo_id, task_id, branch_prefix, branch, sparse_paths
            )
        return self._acquire_git(repo_path, repo_id, task_id, branch_prefix, branch, sparse_paths)

    def _acquire_git(
        self,
        repo_path: str,
        repo_id: int | None,
        task_id: int | None,
        branch_prefix: str,
        branch: str | None,
        sparse_paths: list[str] | None = None,
    ) -> Lease:
        problem = None
        for _attempt in range(2):
            lease_id = uuid.uuid4().hex[:12]
            pool = worktree_pools_dir()
            pool.mkdir(parents=True, exist_ok=True)
            worktree_path = str(pool / lease_id)
            base_sha = _git(["rev-parse", "HEAD"], cwd=repo_path)
            made_branch, warning = self._add_git_worktree(
                repo_path, worktree_path, branch, branch_prefix, task_id, lease_id, sparse_paths
            )
            # The same proof a pooled slot passes: a slot that is not a linked
            # worktree of this base clone is never leased.
            problem = git_door.slot_problem(worktree_path, repo_path)
            if problem is None:
                lease = self._record(
                    lease_id, repo_id, task_id, made_branch, worktree_path, base_sha
                )
                lease.sparse_warning = warning
                return lease
            _record_skipped_slot(worktree_path, problem, backend="git", task_id=task_id)
        raise LeaseError(
            f"no usable worktree: two freshly built slots were not linked worktrees of "
            f"{repo_path} ({problem})"
        )

    def _add_git_worktree(
        self,
        repo_path: str,
        worktree_path: str,
        branch: str | None,
        branch_prefix: str,
        task_id: int | None,
        lease_id: str,
        sparse_paths: list[str] | None,
    ) -> tuple[str, str | None]:
        """Add the git backend's slot; returns its branch and any sparse warning."""
        # A sparse repository's worktree is created empty, made sparse, and only
        # then checked out, so a large repository is never materialized in full.
        no_checkout = ["--no-checkout"] if sparse_paths is not None else []
        if branch and _branch_exists(repo_path, branch):
            _git(["worktree", "add", "-q", *no_checkout, worktree_path, branch], cwd=repo_path)
        else:
            branch = branch or f"{branch_prefix}/task-{task_id or 'adhoc'}-{lease_id}"
            _git(
                ["worktree", "add", "-q", *no_checkout, "-b", branch, worktree_path, "HEAD"],
                cwd=repo_path,
            )
        warning = None
        if sparse_paths is not None:
            warning = _make_sparse(worktree_path, sparse_paths)
            # The empty worktree's index and files come from HEAD, inside the cone.
            _git(["read-tree", "-mu", "HEAD"], cwd=worktree_path)
        return branch, warning

    def _acquire_treehouse(
        self,
        repo_path: str,
        repo_id: int | None,
        task_id: int | None,
        branch_prefix: str,
        branch: str | None,
        sparse_paths: list[str] | None = None,
    ) -> Lease:
        worktree_path, lease_id = self._treehouse_slot(repo_path, task_id)
        base_sha = _git(["rev-parse", "HEAD"], cwd=worktree_path)
        # Treehouse hands out a pooled checkout; give the task its own branch so
        # delivery can push its head to <branch> exactly as with the git backend.
        if branch and _branch_exists(worktree_path, branch):
            _git(["switch", branch], cwd=worktree_path)
        else:
            branch = branch or f"{branch_prefix}/task-{task_id or 'adhoc'}-{lease_id[:12]}"
            _git(["switch", "-c", branch], cwd=worktree_path)
        # A pooled worktree is reused across tasks and repo settings, so it follows
        # the repository's current sparse setting on every lease. git (2.36+) copies
        # the base clone's sparse patterns into a new worktree, but a reused one
        # keeps whatever it had, so the setting is applied (or removed) each time.
        warning = _treehouse_sparse(worktree_path, sparse_paths)
        lease = self._record(lease_id, repo_id, task_id, branch, worktree_path, base_sha)
        lease.sparse_warning = warning
        return lease

    def _treehouse_slot(self, repo_path: str, task_id: int | None) -> tuple[str, str]:
        """A pooled slot that is a linked worktree of ``repo_path``: its path and lease id.

        A slot that is not (one that lost its ``.git`` and holds only leftovers,
        say) is never leased to a task: it is skipped with one event and held
        while the next is asked for, so treehouse hands out another or builds a
        fresh one, then returned untouched. Nothing here repairs or deletes it;
        ``mm doctor`` names it and how to rebuild it.
        """
        holder = f"mm-task-{task_id or 'adhoc'}"
        skipped: list[tuple[str, str]] = []
        deadline = time.monotonic() + TREEHOUSE_LEASE_SECONDS
        try:
            for _attempt in range(MAX_SLOT_ATTEMPTS):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise LeaseError(
                        f"no usable worktree within {TREEHOUSE_LEASE_SECONDS} s of asking "
                        f"treehouse ({len(skipped)} slot(s) skipped)"
                    )
                try:
                    answer = _run_treehouse(
                        _th_acquire_argv(holder),
                        cwd=repo_path,
                        timeout=min(TREEHOUSE_GET_SECONDS, left),
                    )
                except TreehouseCut as exc:
                    settled = _after_a_cut_get(
                        repo_path, holder, task_id, skip={held for _path, held in skipped}
                    )
                    raise LeaseError(
                        f"{exc}; it fetches origin first, so the forge may be slow. {settled}"
                    ) from None
                data = _parse_lease_json(answer)
                problem = git_door.slot_problem(data["path"], repo_path)
                if problem is None:
                    return data["path"], data["lease_id"]
                # Noted for handing back first: if the event cannot be written (a
                # locked database), the slot still goes back to the pool.
                skipped.append((data["path"], data["lease_id"]))
                _record_skipped_slot(data["path"], problem, backend="treehouse", task_id=task_id)
            raise LeaseError(
                f"no usable worktree after {MAX_SLOT_ATTEMPTS} slots: none was a linked "
                f"worktree of {repo_path} ({', '.join(path for path, _ in skipped)}); "
                "`mm doctor` names each and how to rebuild it"
            )
        finally:
            for path, held in skipped:
                with contextlib.suppress(LeaseError):
                    _run_treehouse(_th_return_argv(path, held), cwd=repo_path)

    def _record(
        self,
        lease_id: str,
        repo_id: int | None,
        task_id: int | None,
        branch: str,
        worktree_path: str,
        base_sha: str,
    ) -> Lease:
        conn = init_db()
        store.add_lease(
            conn,
            lease_id=lease_id,
            repo_id=repo_id,
            task_id=task_id,
            branch=branch,
            worktree_path=worktree_path,
            base_sha=base_sha,
            backend=self.backend,
        )
        return Lease(lease_id, repo_id, task_id, branch, worktree_path, base_sha, self.backend)

    def release(self, lease: Lease, *, repo_path: str, remove_branch: bool = True) -> None:
        if lease.backend == "treehouse":
            self._release_treehouse(lease)
        else:
            self._release_git(lease, repo_path, remove_branch)
        conn = init_db()
        store.release_lease(conn, lease.id)

    def _release_git(self, lease: Lease, repo_path: str, remove_branch: bool) -> None:
        try:
            _git(["worktree", "remove", "--force", lease.worktree_path], cwd=repo_path)
        except LeaseError:
            _git(["worktree", "prune"], cwd=repo_path)
        if remove_branch:
            with_suppressed_branch_delete(repo_path, lease.branch)

    def _release_treehouse(self, lease: Lease) -> None:
        # Guarded by the lease id so we never return someone else's worktree.
        # cwd is irrelevant to `treehouse return <path>`; use the worktree itself.
        cwd = lease.worktree_path if Path(lease.worktree_path).exists() else os.getcwd()
        with contextlib.suppress(LeaseError):
            _run_treehouse(_th_return_argv(lease.worktree_path, lease.id), cwd=cwd)

    def head_sha(self, lease: Lease) -> str:
        if not Path(lease.worktree_path).exists():
            raise LeaseError(f"worktree {lease.worktree_path} is missing")
        return _git(["rev-parse", "HEAD"], cwd=lease.worktree_path)

    def is_dirty(self, lease: Lease) -> bool:
        out = _git(["status", "--porcelain"], cwd=lease.worktree_path)
        return bool(out.strip())


#: A ``treehouse get`` was cut and treehouse could not then say what its holder
#: holds: a slot may still be leased to it. ``mm health`` names it.
SLOT_MAYBE_HELD_EVENT = "lease_slot_maybe_held"

#: A slot a cut ``treehouse get`` had leased to its holder, handed back to the pool.
SLOT_RETURNED_AFTER_CUT_EVENT = "lease_slot_returned_after_cut"


def held_unrecorded(
    repo_path: str, holders: set[str], *, timeout: float = TREEHOUSE_RETURN_SECONDS
) -> list[dict]:
    """Slots treehouse says are leased to one of ``holders`` that no lease row records.

    Asked of treehouse itself (``treehouse status --json`` in the base clone, within
    ``timeout``), each slot with its ``path``, ``lease_id`` and ``lease_holder``. A
    slot of ours has a lease row from the moment its lease is recorded (released ones
    keep theirs), so one with none was handed out and never taken. Raises
    :class:`LeaseError` when treehouse cannot answer (:class:`TreehouseCut` past
    ``timeout``), or answers in a shape it does not recognise.
    """
    if not os.path.isdir(repo_path):
        raise LeaseError(f"the base clone {repo_path} is not there to ask from")
    try:
        answer = _run_treehouse(_th_status_argv(), cwd=repo_path, timeout=timeout)
    except OSError as exc:
        raise LeaseError(f"treehouse could not be run: {exc}") from None
    try:
        slots = json.loads(answer)
    except ValueError:
        raise LeaseError(f"treehouse status gave no JSON: {answer[:200]!r}") from None
    if not isinstance(slots, list):
        raise LeaseError(f"treehouse status gave {type(slots).__name__}, not a list of slots")
    held = [
        slot
        for slot in slots
        if isinstance(slot, dict)
        and slot.get("status") == "leased"
        and slot.get("lease_holder") in holders
        and isinstance(slot.get("path"), str)
        and isinstance(slot.get("lease_id"), str)
        and slot["path"]
        and slot["lease_id"]
    ]
    if not held:
        return []
    conn = init_db()
    return [
        slot
        for slot in held
        if conn.execute("SELECT 1 FROM leases WHERE id = ?", (slot["lease_id"],)).fetchone() is None
    ]


def _after_a_cut_get(repo_path: str, holder: str, task_id: int | None, *, skip: set[str]) -> str:
    """Hand back what a cut ``treehouse get`` left leased to ``holder``; what happened.

    Only a slot treehouse itself says ``holder`` holds, and that no lease row of
    ours records, goes back. When treehouse cannot be asked, nothing is returned:
    an event records the holder, and ``mm health`` names it with the commands that
    find and free it. ``skip`` is the slots this lease already holds to hand back.
    """

    def maybe_held(found: str) -> None:
        store.append_event(
            init_db(),
            kind=SLOT_MAYBE_HELD_EVENT,
            payload={
                "task_id": task_id,
                "holder": holder,
                "repo_path": repo_path,
                "found": found,
                "summary": (
                    f"a cut `treehouse get` may have left a slot leased to {holder}: {found}"
                ),
            },
            task_id=task_id,
        )

    try:
        held = [s for s in held_unrecorded(repo_path, {holder}) if s["lease_id"] not in skip]
    except LeaseError as exc:
        maybe_held(f"treehouse could not be asked which ({exc})")
        return (
            f"A slot it was handing out may still be leased to {holder}, and treehouse "
            f"could not be asked which ({exc}); `mm health` names it"
        )
    returned, kept = [], []
    for slot in held:
        try:
            _run_treehouse(_th_return_argv(slot["path"], slot["lease_id"]), cwd=repo_path)
        except LeaseError as exc:
            kept.append(f"{slot['path']} ({exc})")
            continue
        returned.append(slot["path"])
        store.append_event(
            init_db(),
            kind=SLOT_RETURNED_AFTER_CUT_EVENT,
            payload={
                "task_id": task_id,
                "holder": holder,
                "path": slot["path"],
                "lease_id": slot["lease_id"],
                "summary": (
                    f"a cut `treehouse get` had leased {slot['path']} to {holder}; no lease "
                    "recorded it, so it was handed back to the pool"
                ),
            },
            task_id=task_id,
        )
    said = []
    if returned:
        said.append(f"treehouse had leased {', '.join(returned)} to {holder}; handed back")
    if kept:
        maybe_held(f"it could not be handed back: {'; '.join(kept)}")
        said.append(
            f"could not hand back {'; '.join(kept)}, still leased to {holder}; `mm health` names it"
        )
    return "; ".join(said) if said else f"treehouse holds no slot for {holder}"


#: How many pooled slots one lease asks for before it gives up on finding a usable one.
MAX_SLOT_ATTEMPTS = 8

#: The event a slot that was never leased is recorded as.
SLOT_SKIPPED_EVENT = "lease_slot_skipped"


def _record_skipped_slot(path: str, problem: str, *, backend: str, task_id: int | None) -> None:
    conn = init_db()
    store.append_event(
        conn,
        kind=SLOT_SKIPPED_EVENT,
        payload={
            "task_id": task_id,
            "path": path,
            "backend": backend,
            "found": problem,
            "summary": f"skipped worktree slot {path}, not leased: {problem}",
        },
        task_id=task_id,
    )


def _make_sparse(worktree_path: str, sparse_paths: list[str]) -> str | None:
    """Make a worktree sparse; the reason it is not, as a dispatch warning, or None."""
    from middle_manager.repos import apply_sparse

    failed = apply_sparse(worktree_path, sparse_paths)
    if failed:
        return (
            f"this repository is sparse but worktree {worktree_path} is not: {failed}. "
            "The worker sees more of the repository than configured."
        )
    return None


def _treehouse_sparse(worktree_path: str, sparse_paths: list[str] | None) -> str | None:
    """Bring a pooled worktree in line with its repository's sparse setting."""
    if sparse_paths is not None:
        return _make_sparse(worktree_path, sparse_paths)
    enabled = git_door.run(
        ["config", "--get", "core.sparseCheckout"], cwd=worktree_path
    ).stdout.strip()
    if enabled != "true":
        return None
    from middle_manager.repos import disable_sparse

    failed = disable_sparse(worktree_path)
    if failed:
        return (
            f"pooled worktree {worktree_path} is still sparse from an earlier task, but this "
            f"repository is a full checkout: {failed}. The worker is missing files."
        )
    return None


def _branch_exists(repo_path: str, branch: str) -> bool:
    proc = git_door.run(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo_path)
    return proc.returncode == 0


def with_suppressed_branch_delete(repo_path: str, branch: str) -> None:
    """Delete a lease branch, ignoring the not-found case."""
    with contextlib.suppress(LeaseError):
        _git(["branch", "-D", branch], cwd=repo_path)
