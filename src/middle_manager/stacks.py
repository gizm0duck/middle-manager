"""Stacked pull requests as a first-class thing `mm` understands.

Stacked pull requests are the documented working model for related changes in one
repository, but the mechanics were entirely manual: the manager had to look up
the previous task's lease branch and pass it as ``--base``, nothing recorded that
the two tasks were one stack, and nothing noticed that GitHub's cascading rebase
had rewritten a branch out from under a worktree. On 2026-09-03, tasks 88-100
were each dispatched from ``main`` and merged serially, costing a rebase and a CI
rerun per merge.

Three things live here:

- **The chain.** A task records the task it is stacked on, so `mm stack` can walk
  a stack bottom-up without the manager remembering branch names.
- **The view.** Each layer's branch, pull request, base, review state, and — the
  question that decides whether the next merge is safe — whether the pull
  request's base still matches the layer below it, i.e. whether GitHub's cascade
  has run.
- **Cascade awareness.** A cascade *rewrites* the upper branches. Before a resume
  or a delivery, a worktree whose remote branch has moved on without it is
  fast-forwarded onto the remote; a worktree that has commits of its own *and* is
  behind is refused, naming both commits. A force-push over a rebased branch is
  never the answer: it destroys the cascade and whatever else landed with it.

Merging a stack lives in :mod:`middle_manager.stack_merge`, and GitHub's native
stacks (``gh stack``) in :mod:`middle_manager.gh_stack`.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field

from middle_manager import git_door
from middle_manager.repos import ForgeBranch, fetch_branch, read_forge_branch
from middle_manager.state import init_db, store


class StackError(Exception):
    """A stack operation was refused at its current layer."""


# --------------------------------------------------------------------------- #
# Branch state against the remote
# --------------------------------------------------------------------------- #


@dataclass
class BranchState:
    """How a worktree stands against the branch it pushes to.

    ``ahead`` counts commits whose *patch* is not upstream, not commits whose SHA
    is not upstream. A rebase — which is what GitHub's cascade does — gives every
    replayed commit a new SHA, so counting SHAs would report a freshly cascaded
    branch as full of unpushed work and refuse every resume and delivery in the
    stack. ``git cherry`` answers the question that actually matters: is there
    anything here that upstream does not already contain?
    """

    branch: str
    remote: str
    local_sha: str
    remote_sha: str | None
    ahead: int = 0  # commits here whose patch is nowhere on the remote branch
    behind: int = 0  # commits on the remote that this worktree does not have
    replayed: int = 0  # local commits the remote already holds under a new SHA
    #: Why the remote branch could not be read (a fetch that failed or was cut at
    #: its limit): then ``remote_sha`` is unset because nobody knows it, not
    #: because the remote has no such branch.
    unread: str = ""
    #: The forge read this state was judged on, for :func:`unpushed` to reuse.
    read: ForgeBranch | None = field(default=None, repr=False, compare=False)

    @property
    def on_remote(self) -> bool:
        return self.remote_sha is not None

    @property
    def diverged(self) -> bool:
        return self.ahead > 0 and self.behind > 0

    @property
    def rewritten_upstream(self) -> bool:
        """The remote moved and this worktree has nothing of its own: a cascade."""
        return self.behind > 0 and self.ahead == 0


#: A fetch or push that hangs (a network stall, a hook waiting on input) must not
#: hold the end of a worker's turn, or a stack command, open for good.
GIT_TIMEOUT_SECONDS = 300


def _git(worktree: str, *args: str) -> tuple[int, str]:
    try:
        proc = git_door.run([*args], cwd=worktree, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return 124, ""
    return proc.returncode, proc.stdout.strip()


def branch_state(
    worktree: str, branch: str, remote: str = "origin", *, read: ForgeBranch | None = None
) -> BranchState:
    """Compare the worktree's head with ``<remote>/<branch>``, fetching first.

    A branch the remote has never seen comes back with ``remote_sha`` unset and no
    counts — there is nothing to be behind or ahead of yet. One whose fetch failed
    or was cut at its time limit comes back the same, with ``unread`` saying why:
    whether the remote has it is unknown. ``read`` is a read of the same branch
    made earlier in the same piece of work, reused instead of asking the forge again.
    """
    rc, local = _git(worktree, "rev-parse", "HEAD")
    if rc == 124:
        raise StackError(
            f"git rev-parse HEAD did not answer within {GIT_TIMEOUT_SECONDS} seconds in {worktree}"
        )
    if rc != 0:
        raise StackError(f"{worktree} is not a readable git worktree")
    got = read if read is not None else read_forge_branch(worktree, remote, branch)
    remote_sha = got.sha
    if not remote_sha:
        return BranchState(
            branch=branch,
            remote=remote,
            local_sha=local,
            remote_sha=None,
            unread=(got.why or "the forge did not answer") if got.unread else "",
            read=got,
        )
    rc, behind_out = _git(worktree, "rev-list", "--count", f"{local}..{remote_sha}")
    behind = int(behind_out) if rc == 0 and behind_out.isdigit() else 0
    rc, cherry = _git(worktree, "cherry", remote_sha, local)
    ahead = replayed = 0
    if rc == 0:
        for line in cherry.splitlines():
            if line.startswith("+"):
                ahead += 1
            elif line.startswith("-"):
                replayed += 1
    return BranchState(
        branch=branch,
        remote=remote,
        local_sha=local,
        remote_sha=remote_sha,
        ahead=ahead,
        behind=behind,
        replayed=replayed,
        read=got,
    )


def push_remote(conn, task) -> str:
    """The remote a task's branch belongs on: its repo's forge, else ``origin``.

    A worktree inherits the base clone's ``origin``, which for a repo registered
    from a local path reaches nobody. Every question about where this branch
    stands — and every push of it — goes through the same answer.

    Raises :class:`repos.RepoError` when that remote is not the forge: a checkout
    on this machine (:func:`repos.upstream_remote`), or, for a repository with a
    recorded forge, a slot whose own configuration resolves the remote's fetch or
    push URL anywhere else (:class:`repos.ForgeRouteChanged`). Nothing is read
    from or pushed to it.
    """
    from middle_manager import repos

    repo_id = task["repo_id"] if "repo_id" in task.keys() else None  # noqa: SIM118 - sqlite3.Row
    if not repo_id:
        return "origin"
    row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
    if row is None:
        return "origin"
    worktree = task["worktree_path"] if "worktree_path" in task.keys() else None  # noqa: SIM118
    if row["forge_url"] and worktree and os.path.isdir(worktree):
        named = repos.ensure_forge_remote(row["local_path"], row["forge_url"])
        problem = repos.forge_route_problem(worktree, named, row["forge_url"])
        if problem:
            raise repos.ForgeRouteChanged(problem)
    return repos.upstream_remote(row)


class ForgeRouteError(StackError):
    """:func:`push_remote` refused: the branch's remote is not the forge."""


def _remote_for(conn, task) -> str:
    """:func:`push_remote`, its refusal as a :class:`ForgeRouteError`."""
    from middle_manager import repos

    try:
        return push_remote(conn, task)
    except repos.RepoError as exc:
        raise ForgeRouteError(f"task {task['id']}: {exc}") from exc


def task_branch_state(conn, task, *, read: ForgeBranch | None = None) -> BranchState | None:
    """``branch_state`` for a task, resolved through its repo's forge remote."""
    worktree, branch = task["worktree_path"], task["branch"]
    if not worktree or not branch:
        return None
    return branch_state(worktree, branch, _remote_for(conn, task), read=read)


@dataclass(frozen=True)
class Unpushed:
    """How many commits exist only in a task's worktree, and whether that is known."""

    count: int = 0
    #: Why whether the branch is pushed is unknown (the forge's branch could not be
    #: read, or the commits could not be counted); "" when it is known. ``count`` is
    #: then only what no remote-tracking ref holds, never proof that all is pushed.
    unread: str = ""
    #: The forge read this was judged on: reused by a later judgement of the same
    #: turn's end, so the forge is not asked twice when nothing was pushed between.
    read: ForgeBranch | None = field(default=None, repr=False, compare=False)


def unpushed(conn, task, *, read: ForgeBranch | None = None) -> Unpushed:
    """How many commits exist only in this task's worktree.

    The same question ``mm worktree prune`` asks before removing a slot, and the
    one that says whether a worker actually pushed its work. It is answered by
    patch, not by SHA (see :class:`BranchState`), so a branch that GitHub's
    cascade rebased upstream reads as pushed — which it is — instead of as a pile
    of unpushed work. A branch the remote has never seen falls back to "commits on
    no remote at all", because there is no branch to compare against yet.

    A forge read that failed or was cut at its limit is not a branch the remote
    has never seen: the count still falls back, but ``unread`` says the answer is
    unknown, so a cut read never reads as "everything is pushed". ``read`` reuses a
    read of the branch made earlier in the same turn's end (:attr:`Unpushed.read`).
    """
    worktree = task["worktree_path"]
    if not worktree:
        return Unpushed()
    try:
        state = task_branch_state(conn, task, read=read)
    except ForgeRouteError:
        # The forge cannot be asked through this slot: what no remote holds is
        # still counted, so nothing reads as pushed that may not be.
        state = None
    except StackError as exc:
        # The worktree's own head could not be read (failed, or cut at its limit):
        # nothing can be counted, and that is unknown, never "nothing unpushed".
        return Unpushed(unread=f"the worktree's head could not be read ({exc})")
    if state is not None and state.on_remote:
        return Unpushed(state.ahead, read=state.read)
    unread = state.unread if state is not None else ""
    rc, out = _git(worktree, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if rc != 0 or not out.isdigit():
        unread = unread or "git could not count the commits no remote holds"
    count = int(out) if rc == 0 and out.isdigit() else 0
    return Unpushed(count, unread=unread, read=state.read if state is not None else None)


def sync_worktree_with_remote(task_id: int) -> dict:
    """Bring a task's worktree onto its rebased remote branch, or refuse.

    Called before ``mm resume`` and ``mm deliver``. GitHub's cascade rewrites the
    branches above a merged layer, which leaves the worktree pointing at commits
    that no longer exist upstream; resuming or delivering from there either
    force-pushes the cascade away or opens a pull request full of duplicates.

    - Remote moved, worktree has nothing of its own -> reset onto the remote and
      record it as an event.
    - Both sides have commits -> refuse, naming both commits. A force-push here
      would destroy work; which side is right is the manager's call, not ours.
    - Anything else -> no-op.

    Either way, a stacked task whose worktree now builds on a newer head of its
    parent's branch records that head as its ``base_sha`` (see
    :func:`refresh_stacked_base`).
    """
    conn = init_db()
    task = store.get_task(conn, task_id)
    if task is None:
        raise StackError(f"task {task_id} not found")
    result = _sync_worktree(conn, task)
    refresh_stacked_base(conn, task)
    return result


def refresh_stacked_base(conn, task) -> str | None:
    """Record the parent head a stacked task is built on as its ``base_sha``.

    A child dispatched onto a parent branch with no commits yet records the
    default branch's SHA: that is all there was to start from. Once the parent
    pushes and the child rebases onto it, that ``base_sha`` still claims every
    parent commit as the child's own; on 2026-09-17 it made delivery of the
    parent refuse itself as a composition with its own child.

    The parent's branch is fetched from the task's push remote; its head is
    recorded when the worktree's HEAD contains it and the recorded base does not
    already. Only moves forward; a parent that has merged is left alone (its
    branch is gone or about to be, and the child now builds on the default
    branch). Returns the new ``base_sha``, or None when nothing changed.
    """
    parent_id = task["stacked_on_task"]
    parent_branch = (task["stacked_on"] or "").strip()
    worktree = task["worktree_path"]
    if not parent_id or not parent_branch or not worktree:
        return None
    parent = store.get_task(conn, int(parent_id))
    if parent is None or parent["merged_sha"]:
        return None
    parent_head, _why = fetch_branch(worktree, _remote_for(conn, task), parent_branch)
    recorded = task["base_sha"] or ""
    if not parent_head or parent_head == recorded:
        return None
    contains, _out = _git(worktree, "merge-base", "--is-ancestor", parent_head, "HEAD")
    if contains != 0:
        return None
    if recorded:
        behind, _out = _git(worktree, "merge-base", "--is-ancestor", parent_head, recorded)
        if behind == 0:
            return None
    store.update_task_fields(conn, int(task["id"]), base_sha=parent_head)
    store.append_event(
        conn,
        kind="base_refreshed",
        payload={
            "task_id": int(task["id"]),
            "parent_task_id": int(parent_id),
            "parent_branch": parent_branch,
            "from": recorded or None,
            "to": parent_head,
        },
        run_id=task["run_id"],
        task_id=int(task["id"]),
    )
    return parent_head


def _sync_worktree(conn, task) -> dict:
    task_id = int(task["id"])
    try:
        state = task_branch_state(conn, task)
    except ForgeRouteError:
        raise  # the forge cannot be asked through this slot: a person sorts it out
    except StackError:
        # An unreadable worktree is not this check's problem to report: whatever
        # runs next (a push, a diff, a resume) fails on it with a better message.
        return {"task_id": task_id, "action": "none", "note": "no readable worktree to compare"}
    if state is not None and state.unread:
        # Nothing is moved onto a tip nobody read; whatever runs next reads it again.
        note = f"the remote branch could not be read, so nothing was compared: {state.unread}"
        return {"task_id": task_id, "action": "none", "note": note}
    if state is None or not state.on_remote:
        return {"task_id": task_id, "action": "none", "note": "no remote branch to compare with"}
    if state.diverged:
        raise StackError(
            f"task {task_id}: the worktree and {state.remote}/{state.branch} have both moved "
            f"— worktree at {state.local_sha[:8]} with {state.ahead} commit(s) the remote "
            f"lacks (nothing upstream matches those patches), remote at "
            f"{state.remote_sha[:8]} with {state.behind} the worktree lacks. "
            "This is what a cascade plus local work looks like; sort out which commits "
            "survive before resuming or delivering. Nothing was force-pushed."
        )
    if not state.rewritten_upstream:
        return {"task_id": task_id, "action": "none", "note": "worktree matches the remote branch"}

    # The move below is recorded as a cascade, which makes the forge's tip one mm
    # knows. A tip mm never recorded is checked first, against the worktree as the
    # worker left it. One in this worker's history (a push it made, then reset
    # away) is no cascade: it is reported as what it is, and the worktree is not
    # moved onto it. Nor is it moved onto a tip the check could not read or refused.
    from middle_manager import worker_push

    if state.remote_sha and state.remote_sha not in worker_push.known_tips(conn, task_id):
        noticed = worker_push.check(conn, task_id)
        if noticed is None or noticed.in_history or noticed.gate != "clean":
            why = (
                noticed.line.split("\n", 1)[0]
                if noticed is not None
                else "the forge could not be read or gated, and the check is owed"
            )
            return {
                "task_id": task_id,
                "action": "none",
                "note": (
                    f"{state.remote}/{state.branch} is at {state.remote_sha[:8]}, which mm "
                    f"did not put there, so the worktree was not moved onto it: {why}"
                ),
            }

    # The move is a hard reset, which throws away uncommitted edits to tracked
    # files (work a refused auto-commit left behind on purpose, or a stopped
    # worker's edits) and overwrites an untracked file whose path the remote
    # tracks. Both are refused, never moved over. Other untracked files survive.
    wt = task["worktree_path"]
    rc, dirty = _git(wt, "diff", "--name-only", "HEAD", "--")
    paths = [line for line in dirty.splitlines() if line.strip()] if rc == 0 else []
    what = "uncommitted changes to {}"
    if rc == 0 and not paths:
        rc, incoming = _git(
            wt,
            "diff",
            "--name-only",
            "--no-renames",
            "--diff-filter=A",
            "HEAD",
            state.remote_sha or "",
            "--",
        )
        paths = [
            p for p in incoming.splitlines() if p.strip() and os.path.lexists(os.path.join(wt, p))
        ]
        what = "untracked files the remote now tracks: {}"
    if rc != 0 or paths:
        shown = ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
        what = what.format(shown) if paths else "a state git cannot read"
        raise StackError(
            f"task {task_id}: {state.remote}/{state.branch} was rewritten upstream (a stack "
            f"cascade), but the worktree holds {what}. Moving it onto the remote is a hard "
            "reset that would throw that away, so nothing was moved. To keep them, commit "
            f"them in the worktree, then `git -C {wt} rebase {state.remote}/{state.branch}` "
            "(it drops the commits the remote already holds and replays yours), then resume."
        )

    # A hard reset in a folder that is not its own repository's top level resets
    # the repository above it: proved before it runs, and refused by name.
    try:
        git_door.prove(task["worktree_path"], ["reset", "--hard"])
    except git_door.GitWriteRefused as exc:
        raise StackError(
            f"task {task_id}: not moving the worktree onto {state.remote}/{state.branch}: "
            f"{exc.path} is not a repository of its own ({exc.found})"
        ) from None
    rc, _out = _git(
        task["worktree_path"], "reset", "--hard", "--quiet", state.remote_sha or "", "--"
    )
    if rc != 0:
        raise StackError(
            f"task {task_id}: could not move the worktree onto {state.remote}/{state.branch}"
        )
    payload = {
        "task_id": task_id,
        "branch": state.branch,
        "remote": state.remote,
        "from": state.local_sha,
        "to": state.remote_sha,
        "behind": state.behind,
        "replayed": state.replayed,
        "summary": (
            f"{state.remote}/{state.branch} was rewritten upstream (a stack cascade); "
            f"moved the worktree from {state.local_sha[:8]} to {(state.remote_sha or '')[:8]} "
            f"— its {state.replayed} commit(s) are already there under new SHAs and it held "
            "nothing else"
        ),
    }
    store.append_event(
        conn,
        kind="worktree_cascaded",
        payload=payload,
        run_id=task["run_id"],
        task_id=task_id,
    )
    return {"task_id": task_id, "action": "reset", **payload}


# --------------------------------------------------------------------------- #
# The forge view of a layer
# --------------------------------------------------------------------------- #


def _pr_tool() -> str | None:
    from middle_manager.companions import companion_bin

    # This module consumes gh's JSON field contract. gh-axi deliberately has a
    # different surface, so using it with --json makes every PR look absent.
    return companion_bin("gh")


def existing_dir(*paths: str | None) -> str | None:
    """The first of ``paths`` that is a directory on disk, or None.

    A task's recorded worktree can be gone (``mm worktree prune`` takes a finished
    task's slot), so a forge query that only needs *a* checkout of the repository
    falls back to the base clone instead of crashing on a missing cwd.
    """
    for path in paths:
        if path and os.path.isdir(path):
            return path
    return None


#: A forge CLI that has not answered in this long is treated as a failed call, so
#: a hung `gh` (no network, an auth prompt) cannot hang prune, a stack view or a merge.
FORGE_TIMEOUT_SECONDS = 120
#: The exit code `_run_forge` gives a forge call that did not answer in time.
FORGE_TIMEOUT_CODE = 124


def _run_forge(argv: list[str], *, cwd: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=FORGE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            argv,
            FORGE_TIMEOUT_CODE,
            "",
            f"{argv[0]} did not answer within {FORGE_TIMEOUT_SECONDS}s",
        )


def pull_request_for(
    branch: str, *, cwd: str | None = None, slug: str | None = None
) -> dict | None:
    """The pull request opened from ``branch``, or None. Tolerates a missing ``gh``.

    Everything a layer view needs from the forge comes from here, so a machine
    without ``gh`` renders the stack from local state instead of failing.
    """
    from middle_manager import forge

    if forge.is_bitbucket():
        return forge.pull_request_for(branch, cwd=cwd, slug=slug)
    tool = _pr_tool()
    if tool is None:
        return None
    argv = [
        tool,
        "pr",
        "view",
        branch,
        "--json",
        "number,baseRefName,state,isDraft,title,url,mergedAt,mergeCommit,headRefOid,"
        "mergeStateStatus",
    ]
    if slug:
        argv += ["--repo", slug]
    proc = _run_forge(argv, cwd=cwd)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    merge_commit = data.get("mergeCommit")
    merge_oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
    data["merged"] = bool(
        str(data.get("state") or "").upper() == "MERGED"
        and isinstance(data.get("mergedAt"), str)
        and data.get("mergedAt")
        and isinstance(merge_oid, str)
    )
    data["merge_commit"] = merge_oid if isinstance(merge_oid, str) else None
    return data


# --------------------------------------------------------------------------- #
# The stack itself
# --------------------------------------------------------------------------- #


@dataclass
class Layer:
    """One task in a stack, with everything needed to decide what to merge next."""

    task_id: int
    title: str
    status: str
    branch: str | None
    parent_task_id: int | None
    parent_branch: str | None
    review: str
    pr_number: int | None = None
    pr_base: str | None = None
    pr_state: str | None = None
    pr_url: str | None = None
    pr_head: str | None = None
    #: GitHub's mergeStateStatus; BEHIND on an upper layer means it no longer
    #: contains the layer below it.
    pr_merge_state: str | None = None
    cascade_pending: bool | None = None
    recorded_merged: bool = False
    next_action: str | None = None
    notes: list[str] = field(default_factory=list)


def _review_state(task_id: int) -> str:
    from middle_manager.review import ReviewError, is_approved_at_head, latest_review

    review = latest_review(task_id)
    if review is None:
        return "not reviewed"
    try:
        approved, reason = is_approved_at_head(task_id)
    except ReviewError:
        return f"{review['verdict']} (worktree unreadable)"
    return "approved at head" if approved else reason


def _chain_for_task(conn, task_id: int) -> list:
    """The whole stack a task belongs to, bottom-up.

    Walks to the bottom of the chain, then back up through the children — naming
    any layer renders the same stack, because "what has to merge before this" is
    the question, whichever layer the manager happens to be looking at.
    """
    bottom = store.get_task(conn, task_id)
    if bottom is None:
        raise StackError(f"task {task_id} not found")
    climbed = {int(bottom["id"])}
    while True:
        parent_id = bottom["stacked_on_task"] if "stacked_on_task" in bottom.keys() else None  # noqa: SIM118
        if not parent_id or int(parent_id) in climbed:
            break
        parent = store.get_task(conn, int(parent_id))
        if parent is None:
            break
        climbed.add(int(parent["id"]))
        bottom = parent
    chain = [bottom]
    walked = {int(bottom["id"])}
    while True:
        child = _next_layer(conn, int(chain[-1]["id"]), climbed)
        if child is None or int(child["id"]) in walked:
            break
        walked.add(int(child["id"]))
        chain.append(child)
    return chain


# A layer abandoned in one of these is not part of the stack any more; a retry
# dispatched on the same parent takes its place.
_ABANDONED = ("closed", "cancelled")


def _next_layer(conn, parent_id: int, path: set[int]):
    """The layer stacked on ``parent_id`` that belongs in this stack, or None.

    The layer the walk climbed through comes first, so naming any task keeps that
    task in its own stack. Otherwise the oldest child that was not abandoned: a
    layer closed and dispatched again on the same parent left two children, and
    following the closed one hid the retry from `mm stack` and `mm stack merge`.
    """
    children = conn.execute(
        "SELECT * FROM tasks WHERE stacked_on_task = ? ORDER BY id", (parent_id,)
    ).fetchall()
    for child in children:
        if int(child["id"]) in path:
            return child
    for child in children:
        if child["status"] not in _ABANDONED:
            return child
    return None


def run_layers(conn, run_id: int) -> list:
    """A run's tasks as a stack: every task in it but the ones closed or cancelled."""
    marks = ",".join("?" for _ in _ABANDONED)
    return list(
        conn.execute(
            f"SELECT * FROM tasks WHERE run_id = ? AND status NOT IN ({marks}) ORDER BY id",
            (run_id, *_ABANDONED),
        ).fetchall()
    )


def left_out_siblings(conn, task_id: int, chain_ids: set[int]) -> list[int]:
    """Live tasks stacked on ``task_id`` that this view of the stack does not follow.

    A stack is one chain, so when two live layers sit on the same parent (a fork)
    the walk follows one. The other is named rather than silently dropped.
    """
    marks = ",".join("?" for _ in _ABANDONED)
    rows = conn.execute(
        f"SELECT id FROM tasks WHERE stacked_on_task = ? AND status NOT IN ({marks}) "
        "AND (merged_sha IS NULL OR merged_sha = '') ORDER BY id",
        (task_id, *_ABANDONED),
    ).fetchall()
    return [int(row["id"]) for row in rows if int(row["id"]) not in chain_ids]


def stack_layers(identifier: int) -> list[Layer]:
    """The stack containing task ``identifier``, bottom-up.

    When no task has that id, ``identifier`` is read as a run id and every stacked
    task in the run is rendered instead — the two ways a manager refers to work in
    flight.
    """
    conn = init_db()
    if store.get_task(conn, identifier) is not None:
        chain = _chain_for_task(conn, identifier)
    elif store.get_run(conn, identifier) is not None:
        chain = run_layers(conn, identifier)
        if not chain:
            raise StackError(f"run {identifier} has no tasks")
    else:
        raise StackError(f"no task or run {identifier}")

    from middle_manager import repos

    layers: list[Layer] = []
    chain_ids = {int(task["id"]) for task in chain}
    for index, task in enumerate(chain):
        slug = None
        repo_row = None
        if task["repo_id"]:
            repo_row = conn.execute(
                "SELECT * FROM repos WHERE id = ?", (task["repo_id"],)
            ).fetchone()
            if repo_row is not None:
                slug = repos.forge_slug(repo_row["forge_url"])
        below = chain[index - 1] if index else None
        expected_base = below["branch"] if below is not None else (task["stacked_on"] or None)
        layer = Layer(
            task_id=int(task["id"]),
            title=task["title"],
            status=task["status"],
            branch=task["branch"],
            parent_task_id=(
                int(task["stacked_on_task"]) if task["stacked_on_task"] else None  # type: ignore[index]
            ),
            parent_branch=task["stacked_on"],
            review=_review_state(int(task["id"])),
            recorded_merged=bool(task["merged_at"]),
        )
        pr = (
            pull_request_for(
                task["branch"],
                cwd=existing_dir(
                    task["worktree_path"], repo_row["local_path"] if repo_row else None
                ),
                slug=slug,
            )
            if task["branch"]
            else None
        )
        for sibling in left_out_siblings(conn, int(task["id"]), chain_ids):
            layer.notes.append(
                f"task {sibling} is also stacked on this layer and is not in this view; "
                f"`mm stack {sibling}` shows its stack"
            )
        if pr is None:
            layer.notes.append("no pull request found (or no gh on this machine)")
        else:
            layer.pr_number = pr.get("number")
            layer.pr_base = pr.get("baseRefName")
            layer.pr_state = (
                "merged" if pr.get("mergedAt") or task["merged_at"] else pr.get("state")
            )
            layer.pr_url = pr.get("url")
            layer.pr_head = pr.get("headRefOid")
            layer.pr_merge_state = pr.get("mergeStateStatus")
            if expected_base:
                layer.cascade_pending = layer.pr_base != expected_base
                if layer.cascade_pending:
                    layer.notes.append(
                        f"pull request targets {layer.pr_base!r}, not the layer below "
                        f"({expected_base!r}) — the cascade has already retargeted it, or "
                        "it was opened against the wrong branch"
                    )
        layers.append(layer)
    first_pending = next((layer for layer in layers if not layer.recorded_merged), None)
    for layer in layers:
        if layer.recorded_merged:
            layer.next_action = "merged and recorded"
        elif layer is first_pending:
            layer.next_action = (
                f"deliver task {layer.task_id} first"
                if layer.pr_number is None
                else f"mm stack merge {layer.task_id}"
            )
        else:
            layer.next_action = f"wait for task {first_pending.task_id} to merge"
    return layers


def render_stack(layers: list[Layer]) -> str:
    """The stack bottom-up, one block per layer, in the order it must be merged."""
    if not layers:
        return "no layers"
    out: list[str] = []
    for index, layer in enumerate(layers, start=1):
        base = layer.parent_branch or "main"
        head = f'{index}. task {layer.task_id} "{layer.title}" [{layer.status}]'
        out.append(head)
        out.append(f"     branch {layer.branch or '(none)'} onto {base}")
        if layer.pr_number:
            out.append(
                f"     PR #{layer.pr_number} ({layer.pr_state or '?'}) -> base "
                f"{layer.pr_base or '?'}"
            )
        for note in layer.notes:
            out.append(f"     note: {note}")
        out.append(f"     review: {layer.review}")
        out.append(f"     next: {layer.next_action}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Merging (see middle_manager.stack_merge)
# --------------------------------------------------------------------------- #


def _repo_context(conn, task) -> tuple[str | None, str, str | None]:
    """Forge slug, default branch, and a usable command cwd for one layer."""
    from middle_manager import repos

    default_branch = "main"
    slug = None
    cwd = task["worktree_path"]
    if task["repo_id"]:
        repo = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        if repo is not None:
            default_branch = repo["default_branch"] or "main"
            slug = repos.forge_slug(repo["forge_url"])
            cwd = existing_dir(cwd, repo["local_path"])
    return slug, default_branch, cwd


def rebuild_layer(task_id: int) -> dict:
    """Apply the same cascade-safe branch synchronization used before resume."""
    return sync_worktree_with_remote(task_id)


# --------------------------------------------------------------------------- #
# Delivery base
# --------------------------------------------------------------------------- #


def merge_order(conn, task) -> str | None:
    """Where a layer sits in its stack and what must merge before it, from local state.

    Read into `mm review show` and the pull request body. Only a task that records
    a stack parent gets one; the bottom of a stack, or a task on no stack, is
    described by the pull request body's own default-branch sentence. No forge is
    consulted: the order is a fact about the chain, and the merged marks come
    from what `mm deliver --merged` recorded.
    """
    parent_id = task["stacked_on_task"] if "stacked_on_task" in task.keys() else None  # noqa: SIM118
    if not parent_id:
        return None
    chain = _chain_for_task(conn, int(task["id"]))
    position = next(
        (i for i, row in enumerate(chain, start=1) if int(row["id"]) == int(task["id"])), None
    )
    if position is None:
        return None
    ahead = chain[: position - 1]
    if not ahead:
        return None
    steps = []
    for row in ahead:
        merged = "merged" if row["merged_at"] else "unmerged"
        steps.append(f'task {int(row["id"])} "{row["title"]}" (branch {row["branch"]}, {merged})')
    parent = ahead[-1]
    return (
        f"stack: layer {position} of {len(chain)}; its pull request targets "
        f"{parent['branch']}. Merge order: "
        + ", then ".join(steps)
        + f", then this task {int(task['id'])}."
    )


def delivery_base(
    conn, task, base: str | None, *, explicit: bool = False, remote: str = "origin"
) -> tuple[str | None, str | None]:
    """The base a stacked layer's pull request should target, and why if it changed.

    When the layer below has already merged, its branch is gone (or about to be):
    opening a pull request against it either fails or shows a diff nobody can
    review. GitHub's cascade retargets an *existing* pull request in that
    situation; a pull request being opened now has to be aimed at the default
    branch itself.

    While the layer below is *not* merged, this layer is refused two ways unless
    ``explicit`` says the caller passed ``--base`` and means it: opening against
    the default branch (the diff would carry the parent's commits and the merge
    would land them twice), and opening against a parent branch the forge has
    never seen (the pull request cannot be created; deliver the parent first).

    Only a task that records a stack parent is checked: a bare ``--base`` says
    where to open the pull request and nothing about a chain, and asking the forge
    about it on every delivery would be a network call for no information.
    """
    parent_id = task["stacked_on_task"] if "stacked_on_task" in task.keys() else None  # noqa: SIM118
    if not base or not parent_id:
        return base, None
    slug = None
    default_branch = "main"
    if task["repo_id"]:
        from middle_manager import repos

        repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        if repo_row is not None:
            slug = repos.forge_slug(repo_row["forge_url"])
            default_branch = repo_row["default_branch"] or "main"
    parent = store.get_task(conn, int(parent_id))
    parent_short = f"task {int(parent_id)}"
    parent_label = (
        f'{parent_short} "{parent["title"]}" (branch {parent["branch"]})'
        if parent is not None
        else parent_short
    )
    parent_merged = parent is not None and bool(parent["merged_at"])
    if base == default_branch:
        if explicit or parent_merged:
            return base, None
        raise StackError(
            f"refusing to open task {int(task['id'])} against {default_branch}: its stack "
            f"parent {parent_label} has not merged, so this pull request would carry the "
            f"parent's commits too. Merge {parent_short} first, or pass --base "
            f"{default_branch} to open it there anyway."
        )
    pr = pull_request_for(base, cwd=task["worktree_path"], slug=slug)
    if pr is None:
        if explicit or parent_merged or _branch_on_remote(task["worktree_path"], remote, base):
            return base, None
        raise StackError(
            f"refusing to open task {int(task['id'])} against {base}: its stack parent "
            f"{parent_label} has not been pushed to the forge yet, so no pull request can "
            f"target that branch. Deliver {parent_short} first (or `mm task push "
            f"{int(parent_id)}`), or pass --base to override."
        )
    if not pr.get("mergedAt"):
        return base, None
    return default_branch, (
        f"the layer below (task {int(parent_id)}, pull request #{pr.get('number')} on {base}) "
        f"has merged, so this pull request targets {default_branch} instead of a merged "
        "branch; GitHub's cascade has not retargeted it because it did not exist yet"
    )


def _branch_on_remote(worktree: str | None, remote: str, branch: str) -> bool:
    """Does the forge have this branch at all? Asked only when it has no pull request."""
    if not worktree:
        return False
    rc, out = _git(worktree, "ls-remote", "--heads", remote, branch)
    return rc == 0 and bool(out.strip())
