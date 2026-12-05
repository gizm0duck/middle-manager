"""`mm stack merge`: land a stack of pull requests, atomically by default.

The default is GitHub's native stack merge (see :mod:`middle_manager.gh_stack`):
every unmerged layer must have an open pull request whose checks are green, the
chain is linked as a GitHub stack on the forge's default branch, and one ``gh stack
merge`` lands all of it in a single all-or-nothing operation and one CI pass. Each
layer's merge is then confirmed on the forge and recorded, exactly as ``mm deliver
--merged`` records it (which also tears down the task's compose stack).

Layer by layer — merge the lowest layer, retarget the next, repeat — is what
``mm stack merge`` did until 2026-09-23. On a repository that requires up-to-date
branches it costs an update-branch and a full CI run per layer, so it is now only
the explicit ``--layer-by-layer`` fallback, and the automatic one when ``gh stack``
is not installed.

"Green" means the pull request's required checks, or — on a repository with no
branch protection, where ``gh pr checks --required`` reports that there are none
rather than an empty list — every check in the pull request's status rollup:
all completed, none failing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field

from middle_manager import gh_stack, stacks
from middle_manager.stacks import StackError
from middle_manager.state import init_db, store


@dataclass
class StackMergeResult:
    identifier: int
    merged: list[dict] = field(default_factory=list)
    retargeted: list[dict] = field(default_factory=list)
    stopped: str | None = None
    #: "atomic" (one `gh stack merge`) or "layer-by-layer".
    mode: str = "atomic"
    notes: list[str] = field(default_factory=list)
    #: Layers brought back into order with `gh pr update-branch` (nothing merged then).
    repaired: list[dict] = field(default_factory=list)


def _require_merge_authority() -> None:
    from middle_manager.config import MERGE_OFF, ConfigError, load_config

    try:
        allowed = load_config().authority.merge
    except ConfigError as exc:
        raise StackError(f"cannot merge without a valid config: {exc}") from exc
    if not allowed:
        raise StackError(MERGE_OFF)


def _merge_chain(conn, identifier: int) -> list | None:
    """Every layer a merge of ``identifier`` stands on: a task's stack, or a run's stacks.

    A run is the stacks of its live tasks, each walked in full, so a closed layer
    below one of them is seen here exactly as it is when the task is named.
    """
    if store.get_task(conn, identifier) is not None:
        return stacks._chain_for_task(conn, identifier)
    if store.get_run(conn, identifier) is None:
        return None  # stack_layers names the missing task or run
    chain: list = []
    seen: set[int] = set()
    for task in stacks.run_layers(conn, identifier):
        for row in stacks._chain_for_task(conn, int(task["id"])):
            if int(row["id"]) not in seen:
                seen.add(int(row["id"]))
                chain.append(row)
    return chain


def _merged_on_forge(conn, task) -> str | None:
    """The merge commit of a task's pull request if the forge says it merged, else None."""
    if not task["branch"]:
        return None
    slug, _default, cwd = stacks._repo_context(conn, task)
    try:
        return _merge_sha(stacks.pull_request_for(task["branch"], cwd=cwd, slug=slug))
    except Exception:  # noqa: BLE001 - no answer is "not known to have merged"
        return None


def _refuse_live_workers(identifier: int) -> None:
    """Refuse, before anything merges, a stack with a layer still being worked or abandoned.

    Once a layer merges on the forge its merge is recorded whatever its worker is
    doing, so the only safe moment to stop is before the first merge. The layers
    are the ones ``stacks.stack_layers`` would walk, unmerged ones, read from state.
    A closed or cancelled layer is the one exception that asks the forge: if its
    pull request did merge there, that merge is recorded and the stack goes on.
    """
    from middle_manager.delivery import live_worker, record_merged, refusal_for_live_worker

    conn = init_db()
    chain = _merge_chain(conn, identifier)
    if chain is None:
        return
    for task in chain:
        if task["merged_at"] or task["merged_sha"]:
            continue
        if task["status"] in stacks._ABANDONED:
            task_id = int(task["id"])
            merged = _merged_on_forge(conn, task)
            if merged:
                record_merged(
                    task_id,
                    merged,
                    note=f"mm stack merge found task {task_id}'s pull request merged on the forge",
                    keep_closed=True,
                )
                continue
            # Merging through it would also flip a closed task to `delivered`.
            raise StackError(
                f"layer task {task_id} is {task['status']}, so nothing can merge through it. "
                "Close its pull request on the forge if it is still open, and dispatch the "
                "work stacked on it again on a live layer (`mm dispatch --stack-on <task>`) "
                f"or on the default branch. If it did merge, `mm deliver {task_id} --merged "
                "<sha>` records that and the stack can go on. Nothing was merged."
            )
        live = live_worker(conn, task)
        if live:
            raise StackError(
                "layer "
                + refusal_for_live_worker(task, live, action="merge this stack")
                + " Nothing was merged."
            )


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #

#: What `gh pr checks` says instead of printing JSON when there is nothing to list:
#: "no required checks reported on the '<branch>' branch" (exit 1, empty stdout).
_NO_CHECKS = re.compile(r"no (?:required )?checks reported", re.IGNORECASE)
_ROLLUP_PASS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_STATUS_PENDING = {"PENDING", "EXPECTED"}


def _repo_flag(slug: str | None) -> list[str]:
    return ["--repo", slug] if slug else []


def required_checks(pr_number: int, *, cwd: str | None, slug: str | None = None) -> list[dict]:
    """Required check rows for a PR; ``[]`` when the repository requires none.

    An unreadable forge is a refusal, not green.
    """
    tool = stacks._pr_tool()
    if tool is None:
        raise StackError("cannot read required checks because plain `gh` is unavailable")
    argv = [tool, "pr", "checks", str(pr_number), "--required", "--json", "name,bucket"]
    proc = stacks._run_forge(argv + _repo_flag(slug), cwd=cwd)
    if proc.returncode != 0 and _NO_CHECKS.search(f"{proc.stderr or ''}\n{proc.stdout or ''}"):
        return []
    try:
        rows = json.loads(proc.stdout)
    except (TypeError, ValueError) as exc:
        raise StackError(f"could not read required checks for PR #{pr_number}") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise StackError(f"could not read required checks for PR #{pr_number}")
    return rows


def rollup_checks(pr_number: int, *, cwd: str | None, slug: str | None = None) -> list[dict]:
    """Every check on a PR's head, as ``name``/``bucket`` rows like `gh pr checks` gives."""
    tool = stacks._pr_tool()
    if tool is None:
        raise StackError("cannot read checks because plain `gh` is unavailable")
    argv = [tool, "pr", "view", str(pr_number), "--json", "statusCheckRollup"]
    proc = stacks._run_forge(argv + _repo_flag(slug), cwd=cwd)
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError) as exc:
        raise StackError(f"could not read the checks on PR #{pr_number}") from exc
    items = data.get("statusCheckRollup") if isinstance(data, dict) else None
    if items is None and isinstance(data, dict) and proc.returncode == 0:
        items = []
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise StackError(f"could not read the checks on PR #{pr_number}")
    rows = []
    for item in items:
        name = item.get("name") or item.get("context") or "a check"
        if "status" in item or "conclusion" in item:  # a check run
            if str(item.get("status") or "").upper() != "COMPLETED":
                bucket = "pending"
            elif str(item.get("conclusion") or "").upper() in _ROLLUP_PASS:
                bucket = "pass"
            else:
                bucket = "fail"
        else:  # a commit status
            state = str(item.get("state") or "").upper()
            bucket = (
                "pass" if state == "SUCCESS" else "pending" if state in _STATUS_PENDING else "fail"
            )
        rows.append({"name": str(name), "bucket": bucket})
    return rows


def layer_checks(pr_number: int, *, cwd: str | None, slug: str | None = None) -> list[dict]:
    """The checks that decide whether a layer may merge: required, else the whole rollup.

    On Bitbucket: the build statuses on the head commit, plus every merge check
    Bitbucket reports as blocking (``pull-requests mergeability``).
    """
    from middle_manager import forge

    if forge.is_bitbucket():
        rows = forge.checks(pr_number, cwd=cwd, slug=slug)
        if rows is None:
            raise StackError(f"could not read the build statuses on PR #{pr_number}")
        return rows
    rows = required_checks(pr_number, cwd=cwd, slug=slug)
    return rows or rollup_checks(pr_number, cwd=cwd, slug=slug)


def _not_green(checks: list[dict]) -> tuple[list[str], list[str]]:
    """Names of the red checks and of the ones still running."""
    red, running = [], []
    for check in checks:
        bucket = check.get("bucket")
        if not isinstance(bucket, str):
            continue
        name = check.get("name")
        name = name if isinstance(name, str) and name else "a check"
        if bucket.lower() in {"fail", "cancel"}:
            red.append(name)
        elif bucket.lower() == "pending":
            running.append(name)
    return sorted(red), sorted(running)


_FULL_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _full(sha: object) -> str | None:
    """A full 40-character SHA, lower-cased, or ``None``: a short one names nothing here."""
    value = str(sha or "").strip().lower()
    return value if _FULL_SHA.fullmatch(value) else None


def _sha_words(sha: str | None) -> str:
    """A commit as a line names it: its first 12 characters, or that it could not be read."""
    return sha[:12] if sha else "a head the forge did not report"


def _same_commit(a: object, b: object) -> bool:
    """Two full SHAs naming the same commit. A short SHA on either side matches nothing."""
    full_a, full_b = _full(a), _full(b)
    return full_a is not None and full_a == full_b


def _approved_head(conn, task_id: int) -> tuple[str | None, int, str | None]:
    """The head the task's newest review approved, the id of that review's event, or why not.

    The newest verdict wins: a later "changes requested" withdraws an earlier approval.
    The approval must be pinned to the commit the reviewer read (`mm review approve
    --head`); one that took whatever the worktree held when it ran proves nothing
    about the commit about to merge.
    """
    review = conn.execute(
        "SELECT verdict, head_sha FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if review is None:
        return None, 0, "has no review on record"
    head = _full(review["head_sha"])
    if review["verdict"] != "approved":
        at = f" at {head[:12]}" if head else ""
        return None, 0, f"has a newer review that requests changes{at}"
    if head is None:
        return None, 0, "has an approval that names no full commit"
    event = conn.execute(
        "SELECT id, payload FROM events WHERE task_id = ? AND kind = 'reviewed' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    try:
        payload = json.loads(event["payload"] or "{}") if event is not None else {}
    except ValueError:
        payload = {}
    if not (_same_commit(payload.get("head_sha"), head) and payload.get("pinned") is True):
        return None, 0, f"has an approval of {head[:12]} that was not pinned to it"
    return head, int(event["id"]), None


#: The event a merge call leaves *before* it runs: the pull request and the head
#: checked for it. A process killed between the call and the comparison after it
#: would otherwise leave nothing to compare the merge with; the heartbeat compares
#: the head that merged with this one when it records the merge.
MERGE_INTENT_EVENT = "merge_intent"


def record_intent(conn, layer, head: str, *, how: str) -> None:
    """Write down, before the merge call, which head this merge was checked at."""
    task = store.get_task(conn, layer.task_id)
    store.append_event(
        conn,
        kind=MERGE_INTENT_EVENT,
        payload={
            "task_id": layer.task_id,
            "pr": layer.pr_number,
            "checked_head": head,
            "how": how,
        },
        run_id=task["run_id"] if task is not None else None,
        task_id=layer.task_id,
    )


def accepted_heads(conn, task_id: int) -> set[str]:
    """Every head a merge of this task's pull request may land at without a new look.

    Built from the task's history in order, so the newest word wins: an approval
    accepts the head it names (pinned or not: the deliver gate bound it to the head
    it delivered) and drops whatever an older review or intent accepted; each
    `gh pr update-branch` mm made from an accepted head accepts the commit it made;
    a merge intent accepts the head it was checked at; a review that requests
    changes accepts nothing until the next approval. Empty too while the newest row
    in the reviews table is not an approval, or there is none: then nothing that
    merges was reviewed.
    """
    review = conn.execute(
        "SELECT verdict, head_sha FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    reviewed = _full(review["head_sha"]) if review is not None else None
    if not reviewed or review["verdict"] != "approved":
        return set()
    rows = conn.execute(
        "SELECT kind, payload FROM events WHERE task_id = ? AND kind IN "
        "('reviewed', 'review_requested', 'pr_branch_updated', ?) ORDER BY id",
        (task_id, MERGE_INTENT_EVENT),
    ).fetchall()
    # An approval from before review events were written has no event: it starts
    # the history, as the reviews table's newest row.
    if not any(r["kind"] in ("reviewed", "review_requested") for r in rows):
        heads: set[str] = {reviewed}
    else:
        heads = set()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}") or {}
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        kind = row["kind"]
        if kind == "reviewed":
            approved = _full(payload.get("head_sha"))
            heads = {approved} if approved else set()
        elif kind == "review_requested":
            heads = set()
        elif kind == "pr_branch_updated":
            start, made = _full(payload.get("from")), _full(payload.get("to"))
            if start in heads and made:
                heads.add(made)
        else:
            checked = _full(payload.get("checked_head"))
            if checked:
                heads.add(checked)
    return heads


def expected_head(conn, task_id: int) -> str | None:
    """The head a merge of this task was expected at, to name it: the intent's, or the review's."""
    for kind, key in ((MERGE_INTENT_EVENT, "checked_head"), ("reviewed", "head_sha")):
        row = conn.execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (task_id, kind),
        ).fetchone()
        if row is None:
            continue
        try:
            head = _full((json.loads(row["payload"] or "{}") or {}).get(key))
        except (TypeError, ValueError):
            head = None
        if head:
            return head
    return None


def close_unchecked_todos(conn, task_id: int) -> list[int]:
    """Close the to-dos an unchecked merge of this task opened: its merge is now recorded."""
    from middle_manager import board

    closed: list[int] = []
    for row in conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ?",
        (task_id, UNCHECKED_MERGE_EVENT),
    ).fetchall():
        try:
            todo = (json.loads(row["payload"] or "{}") or {}).get("todo")
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(todo, int):
            continue
        current = store.get_todo(conn, todo)
        if current is not None and current["status"] == "open":
            board.done(todo, conn=conn)
            closed.append(todo)
    return closed


def unchecked_since(conn, task_id: int, pr: object, landed: object) -> str | None:
    """When the unchecked merge of this pull request at this head was first said, or None."""
    for row in conn.execute(
        "SELECT payload, created_at FROM events WHERE task_id = ? AND kind = ? ORDER BY id",
        (task_id, UNCHECKED_MERGE_EVENT),
    ).fetchall():
        try:
            before = json.loads(row["payload"] or "{}") or {}
        except (TypeError, ValueError):
            continue
        if before.get("pr") == pr and before.get("merged_head") == landed:
            return str(row["created_at"])
    return None


def landed_on_accepted(landed: object, accepted: set[str]) -> bool:
    """Did the pull request merge at one of ``accepted``, by the head the forge reports?

    GitHub reports a full head. Bitbucket reports 12 characters, compared as the
    prefix it is; anything shorter, or nothing at all, proves nothing.
    """
    value = str(landed or "").strip().lower()
    if _full(value):
        return value in accepted
    return len(value) >= 12 and any(head.startswith(value) for head in accepted)


def _updated_heads(conn, task_id: int, reviewed: str, after_event: int) -> set[str]:
    """The reviewed head and every head mm's own `gh pr update-branch` made from it.

    Each update records the exact commit it produced (``to``), checked when it was made
    to be a merge of the base branch's tip into the head it updated (``from``). Only a
    chain that starts at the reviewed head counts, so a second update is accepted too.
    """
    accepted = {reviewed}
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'pr_branch_updated' "
        "AND id > ? ORDER BY id",
        (task_id, after_event),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}") or {}
        except ValueError:
            continue
        start, made = _full(payload.get("from")), _full(payload.get("to"))
        if start in accepted and made:
            accepted.add(made)
    return accepted


def _full_head(layer, *, cwd) -> str | None:
    """The layer's forge head as a full SHA.

    GitHub reports full SHAs. Bitbucket reports 12 characters, so the branch tip is
    read from the forge with `git ls-remote` and must start with them; a prefix
    alone is never matched against a commit mm already has.
    """
    raw = str(layer.pr_head or "").strip().lower()
    if _full(raw):
        return raw
    if not raw or not layer.branch or not cwd:
        return None
    from middle_manager.repos import FORGE_REMOTE

    for remote in (FORGE_REMOTE, "origin"):
        proc = subprocess.run(
            ["git", "-C", cwd, "ls-remote", remote, f"refs/heads/{layer.branch}"],
            capture_output=True,
            text=True,
            check=False,
        )
        tip = _full((proc.stdout or "").split("\t", 1)[0]) if proc.returncode == 0 else None
        if tip and tip.startswith(raw):
            return tip
    return None


def forge_head(conn, task) -> str | None:
    """The full head of the task's pull request on the forge, or ``None``."""
    from types import SimpleNamespace

    if task is None or not task["branch"]:
        return None
    slug, _default, cwd = stacks._repo_context(conn, task)
    pr = stacks.pull_request_for(task["branch"], cwd=cwd, slug=slug)
    if not pr:
        return None
    layer = SimpleNamespace(pr_head=pr.get("headRefOid"), branch=task["branch"])
    return _full_head(layer, cwd=cwd or task["worktree_path"])


def _worktree_head(worktree: str | None) -> str | None:
    if not worktree:
        return None
    proc = subprocess.run(
        ["git", "-C", worktree, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    return _full(proc.stdout) if proc.returncode == 0 else None


def _forge_remote(task) -> str:
    """The git remote this task's repository reaches its forge through."""
    from middle_manager.delivery import _forge_for_task

    try:
        return _forge_for_task(init_db(), task)[0] or "origin"
    except Exception:  # noqa: BLE001 - a remote that can't be named is the default one
        return "origin"


def _fast_forward(
    worktree: str, remote_name: str, branch: str | None, local: str, remote: str
) -> bool | None:
    """Would `git pull --ff-only` take the worktree from ``local`` to ``remote``?

    ``None`` when it can't be told (the forge commit can't be fetched).
    """
    if branch:
        subprocess.run(
            ["git", "-C", worktree, "fetch", "--quiet", remote_name, branch],
            capture_output=True,
            text=True,
            check=False,
        )
    proc = subprocess.run(
        ["git", "-C", worktree, "merge-base", "--is-ancestor", local, remote],
        capture_output=True,
        text=True,
        check=False,
    )
    return {0: True, 1: False}.get(proc.returncode)


def worktree_gone(task) -> str | None:
    """Why there is no worktree to review from, or ``None`` when there is one."""
    path = task["worktree_path"]
    if path and os.path.isdir(path):
        return None
    return (
        f"task {task['id']} has no worktree (it was pruned or closed), so there is no "
        "commit `mm review show` can display and nothing to approve. No mm command "
        f"brings a worktree back for branch {task['branch'] or '(none)'} on its own today; "
        f"`mm resume {task['id']}` rebuilds one, but it also starts the worker. A head "
        "on the forge is never approved in its place"
    )


def _path_to_merge(task, forge_sha: str) -> str:
    """The commands that get this forge head reviewed, in order, with the head filled in.

    An approval names the worktree's HEAD and nothing else, so a forge head the
    worktree isn't at is pulled first, then reviewed, then approved.
    """
    task_id = int(task["id"])
    gone = worktree_gone(task)
    if gone:
        return gone
    worktree = task["worktree_path"]
    remote = _forge_remote(task)
    local = _worktree_head(worktree)
    steps = []
    once = ""
    if local != forge_sha:
        if local and _fast_forward(worktree, remote, task["branch"], local, forge_sha) is False:
            return (
                f"the worker's branch in the worktree ({local[:12]}) and the forge "
                f"({forge_sha[:12]}) disagree: a fast-forward pull would not bring the "
                "worktree to the forge's head, so they need a look by hand before anything "
                "is reviewed"
            )
        steps.append(
            f"pull it into the worktree (`git -C {worktree} pull --ff-only {remote} "
            f"{task['branch'] or '<branch>'}`)"
        )
        once = " once the worktree is at this commit"
    steps.append(f"review it (`mm review show {task_id}`)")
    steps.append(f"approve it with `mm review approve {task_id} --head {forge_sha}`{once}")
    return ", ".join(steps[:-1]) + ", then " + steps[-1]


def _unreviewed_head(conn, layer, *, cwd, slug) -> tuple[str | None, str | None]:
    """The full head this layer may merge at, or why its pull request must not merge.

    The forge head has to be the head the newest review approved, pinned. The only
    move accepted on top of it is the base merge `mm stack merge` itself asked for
    with `gh pr update-branch`, by the exact commit that call produced. A rebuilt or
    cascaded branch is new code and needs a fresh review. Every refusal that a
    review can clear names the approve command with the forge's head filled in.
    """
    del slug  # the forge's view is the layer's head; nothing else is asked
    task = store.get_task(conn, layer.task_id)
    worktree = task["worktree_path"] if task is not None else None
    where = f"task {layer.task_id} PR #{layer.pr_number}"
    forge_sha = _full_head(layer, cwd=cwd or worktree)
    if not forge_sha:
        return None, (
            f"{where}: the forge did not say which full commit the pull request is at "
            f"({layer.pr_head or 'no head'})"
        )
    reviewed, approved_at, why = _approved_head(conn, layer.task_id)
    if why:
        if task is None:
            path = ""
        elif "requests changes" in why:
            path = (
                f". Resume its worker with those findings (`mm resume {layer.task_id}`), "
                f"then review its new head (`mm review show {layer.task_id}`) and approve "
                f"that one (`mm review approve {layer.task_id} --head <the head it shows>`)"
            )
        else:
            path = f". It is at {forge_sha[:12]} on the forge: " + _path_to_merge(task, forge_sha)
        return None, f"{where} {why}, so no reviewed head matches the forge's head{path}"
    if forge_sha in _updated_heads(conn, layer.task_id, reviewed, approved_at):
        return forge_sha, None
    path = _path_to_merge(task, forge_sha) if task is not None else ""
    return None, (
        f"{where} is at {forge_sha[:12]} on the forge, but the head that was reviewed "
        f"is {reviewed[:12]}: a commit landed after review. To merge it, {path}"
    )


def _contains(cwd: str | None, ancestor: str | None, head: str | None) -> bool | None:
    """Is ``ancestor`` in ``head``'s history? ``None`` when git can't tell."""
    if not cwd or not ancestor or not head:
        return None
    proc = subprocess.run(
        ["git", "-C", cwd, "merge-base", "--is-ancestor", ancestor, head],
        capture_output=True,
        text=True,
        check=False,
    )
    return {0: True, 1: False}.get(proc.returncode)


def _default_tip(cwd: str | None, remote: str, branch: str) -> str | None:
    """The default branch's head as the forge reports it, fetched here; ``None`` if unread.

    Asked of the forge, not read from a local ref: refs are shared with every
    worker's worktree, so a local branch proves nothing.
    """
    if not cwd:
        return None
    proc = subprocess.run(
        ["git", "-C", cwd, "ls-remote", remote, f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    tip = _full((proc.stdout or "").split("\t", 1)[0]) if proc.returncode == 0 else None
    if tip:
        subprocess.run(
            ["git", "-C", cwd, "fetch", "--quiet", remote, branch],
            capture_output=True,
            text=True,
            check=False,
        )
    return tip


def _reviewed_base(conn, task) -> str | None:
    """The commit the newest review measured this task's work from."""
    row = conn.execute(
        "SELECT base_sha FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (int(task["id"]),),
    ).fetchone()
    return _full(row["base_sha"] if row is not None else None) or _full(task["base_sha"])


def base_below(
    conn,
    task,
    below: str | None,
    *,
    cwd: str | None,
    default_branch: str,
    base: str | None = None,
) -> tuple[bool | None, str]:
    """Does this layer's reviewed range start inside the accepted layer below it?

    A review shows ``base..head``. When ``base`` is not in the layer below (the
    accepted head of the layer under it, or the default branch for the bottom
    layer), whatever sits between them merges inside this layer and no review
    listed it: a lower layer that dropped a commit by a reset after this one was
    built on it leaves exactly that. ``below=None`` means the default branch, read
    from the forge. Returns whether it does (``None``: can't tell) and what to say.
    """
    task_id = int(task["id"])
    base = _full(base) or _reviewed_base(conn, task)
    lower_id = task["stacked_on_task"]
    # The worktree holds the task's commits; the base clone shares them with it.
    cwd = stacks.existing_dir(task["worktree_path"], cwd)
    if below is None:
        below = _default_tip(cwd, _forge_remote(task), default_branch)
        under = f"the default branch {default_branch}"
        again = f"on {default_branch} (`mm dispatch`)"
    else:
        under = f"the reviewed head {below[:12]} of the layer below (task {lower_id})"
        again = f"stacked on task {lower_id} (`mm dispatch --stack-on {lower_id}`)"
    inside = _contains(cwd, base, below)
    if inside:
        return True, ""
    where = f"task {task_id}'s work was reviewed from {_sha_words(base)}"
    rebuild = (
        f"This layer must be rebuilt and reviewed again: close it (`mm task close {task_id} "
        f'--reason "rebuilt"`), dispatch its work again {again}, and review the new layer'
    )
    if inside is None:
        return None, (
            f"{where}, and mm could not tell whether that commit is in {under}, so it "
            f"can't show that everything under this layer was reviewed. {rebuild}"
        )
    return False, (
        f"{where}, which is not in {under}: the layer below was rewritten after this "
        f"layer was built on it, so a commit under this layer is in no review. {rebuild}"
    )


def _repo_facts(conn, task) -> tuple[bool, str]:
    """Whether the task's repo declared it has no CI, and the repo's name."""
    from middle_manager import repos

    if not task["repo_id"]:
        return False, "<repo>"
    row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    if row is None:
        return False, "<repo>"
    return repos.has_no_ci(row), row["name"]


def _blocked(layer, checks: list[dict], *, no_ci: bool, repo: str) -> str | None:
    """Why a layer may not merge yet, or None when its checks are green.

    No checks at all is not green: on a repository with CI it means CI has not
    registered its runs yet, and merging then lands untested work. Only a repository
    declared to have no CI (`mm repo set <repo> --no-ci`) merges with none.
    """
    if not checks and not no_ci:
        return (
            f"task {layer.task_id} PR #{layer.pr_number} has no checks at all yet (CI may not "
            f"have registered them); wait for them, or if {repo} has no CI run "
            f"`mm repo set {repo} --no-ci`"
        )
    red, running = _not_green(checks)
    parts = []
    if red:
        parts.append("red check(s): " + ", ".join(red))
    if running:
        parts.append("check(s) still running: " + ", ".join(running))
    if not parts:
        return None
    return f"task {layer.task_id} PR #{layer.pr_number} has " + "; ".join(parts)


def _merge_sha(pr: dict | None) -> str | None:
    """A strictly typed merge confirmation from the normalized forge payload."""
    if not isinstance(pr, dict) or pr.get("merged") is not True:
        return None
    value = pr.get("merge_commit")
    if not isinstance(value, str):
        commit = pr.get("mergeCommit")
        value = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(value, str):
        return None
    from middle_manager.delivery import _SHA_RE

    return value if _SHA_RE.fullmatch(value) else None


def _record(result: StackMergeResult, layer, merged_sha: str, note: str) -> bool:
    from middle_manager.delivery import DeliveryError, record_merged

    try:
        recorded = record_merged(layer.task_id, merged_sha, note=note)
    except DeliveryError as exc:
        result.stopped = str(exc)
        return False
    result.merged.append(
        {
            "task_id": layer.task_id,
            "pr": layer.pr_number,
            "merge_commit": merged_sha,
            "compose": recorded.compose,
        }
    )
    return True


# --------------------------------------------------------------------------- #
# Layers out of order
# --------------------------------------------------------------------------- #

#: What `gh stack merge` says when an upper layer no longer contains the one below:
#: "Stack needs to be rebased: PR #159's branch is not a linear descendant of PR #157's".
_OUT_OF_ORDER = re.compile(r"needs to be rebased|not a linear descendant", re.IGNORECASE)
_NOT_DESCENDANT = re.compile(r"PR #(\d+)'s branch is not a linear descendant", re.IGNORECASE)


def _behind(lower, upper, *, cwd: str | None, slug: str | None) -> bool:
    """Does ``upper`` lack commits ``lower`` has — is it no longer stacked on it?

    GitHub's ``mergeStateStatus`` says BEHIND when the pull request's base (the
    layer below) has moved on without it; the compare API answers the same
    question by commit and does not depend on branch protection. A compare that
    cannot be read claims nothing: ``gh stack merge`` then says so itself.
    """
    if str(upper.pr_merge_state or "").upper() == "BEHIND":
        return True
    tool = stacks._pr_tool()
    if tool is None or not slug or not lower.pr_head or not upper.pr_head:
        return False
    proc = stacks._run_forge(
        [tool, "api", f"repos/{slug}/compare/{lower.pr_head}...{upper.pr_head}"], cwd=cwd
    )
    if proc.returncode != 0:
        return False
    try:
        behind_by = json.loads(proc.stdout).get("behind_by")
    except (AttributeError, TypeError, ValueError):
        return False
    return isinstance(behind_by, int) and not isinstance(behind_by, bool) and behind_by > 0


def _first_out_of_order(pending: list, *, cwd: str | None, slug: str | None) -> int | None:
    for index in range(1, len(pending)):
        if _behind(pending[index - 1], pending[index], cwd=cwd, slug=slug):
            return index
    return None


def _git_out(cwd: str, *args: str) -> str | None:
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _clean_merge(
    made: str, before: str, base_tip: str, *, cwd: str | None, remote: str, branches: list[str]
) -> bool:
    """Is ``made`` exactly the clean merge of ``base_tip`` into ``before``?

    Parents alone prove nothing: a hand-made merge with the same two parents can
    carry any tree. So mm fetches the commit, computes the clean merge of the two
    heads it already accepted (`git merge-tree --write-tree`), and takes ``made``
    only when its parents are those two and its tree is that tree. A merge that
    can't be computed (old git, a conflict, a failed fetch) answers no.
    """
    if not cwd:
        return False
    subprocess.run(
        ["git", "-C", cwd, "fetch", "--quiet", remote, *[b for b in branches if b]],
        capture_output=True,
        text=True,
        check=False,
    )
    parents = _git_out(cwd, "rev-list", "--parents", "-n", "1", made)
    if parents is None or parents.split()[1:] != [before, base_tip]:
        return False
    computed = _git_out(cwd, "merge-tree", "--write-tree", before, base_tip)
    tree = _git_out(cwd, "rev-parse", f"{made}^{{tree}}")
    return bool(computed and tree) and computed.splitlines()[0] == tree


def _head_after_update(layer, before: str, *, cwd, slug, sleep, attempts: int = 20) -> str | None:
    """The head `gh pr update-branch` moved the pull request to (it answers before it lands)."""
    for attempt in range(attempts):
        pr = stacks.pull_request_for(layer.branch or "", cwd=cwd, slug=slug)
        head = _full((pr or {}).get("headRefOid"))
        if head and head != before:
            return head
        if attempt + 1 < attempts:
            sleep(0.5)
    return None


def _repair_order(
    result: StackMergeResult,
    identifier: int,
    pending: list,
    start: int,
    why: str,
    ctx,
    *,
    sleep,
    checked: dict[int, str],
) -> StackMergeResult:
    """Bring layers ``start``.. back onto the layer below each, bottom-up, and stop.

    ``gh pr update-branch`` merges each layer's base into it — a normal push, never a
    force-push. Every layer above a repaired one is behind it afterwards, so all of
    them are updated. Their CI then re-runs, which the running-checks guard waits
    out on the next ``mm stack merge``.

    Each update records the exact commit it produced, and only when it is the clean
    merge (by a tree mm computed itself) of two heads mm had accepted: the head it
    updated and the tip of the layer below. ``checked`` holds the heads accepted at
    the start; a layer whose update can't be confirmed has no accepted head, so the
    layer above it can't be confirmed against it either. The next ``mm stack merge``
    accepts a confirmed commit, and nothing else, without a new review.
    """
    tool = stacks._pr_tool()
    heads = {layer.task_id: _full(layer.pr_head) for layer in pending}
    accepted: dict[int, str | None] = {
        layer.task_id: checked.get(layer.task_id) for layer in pending
    }
    conn = init_db()
    updated: list = []
    unconfirmed: list[str] = []
    failure = None
    for index in range(start, len(pending)):
        layer = pending[index]
        if tool is None:
            failure = "plain `gh` is unavailable"
            break
        before = accepted.get(layer.task_id)
        lower = pending[index - 1] if index else None
        base_tip = accepted.get(lower.task_id) if lower is not None else None
        argv = [tool, "pr", "update-branch", str(layer.pr_number)] + _repo_flag(ctx.slug)
        proc = stacks._run_forge(argv, cwd=ctx.cwd)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "forge refused").strip()[:240]
            failure = f"`gh pr update-branch {layer.pr_number}` failed: {detail}"
            break
        updated.append(layer)
        made = (
            _head_after_update(layer, before, cwd=ctx.cwd, slug=ctx.slug, sleep=sleep)
            if before
            else None
        )
        task = store.get_task(conn, layer.task_id)
        own = bool(
            made
            and before
            and base_tip
            and task is not None
            and _clean_merge(
                made,
                before,
                base_tip,
                cwd=ctx.cwd,
                remote=_forge_remote(task),
                branches=[layer.branch, lower.branch if lower is not None else None],
            )
        )
        if made:
            heads[layer.task_id] = made
        accepted[layer.task_id] = made if own else None
        if not own:
            unconfirmed.append(f"PR #{layer.pr_number}")
        store.append_event(
            conn,
            kind="pr_branch_updated",
            payload={
                "task_id": layer.task_id,
                "pr": layer.pr_number,
                "from": before,
                # Only a commit checked to be this call's merge of the base is accepted.
                "to": made if own else None,
                "base": base_tip,
                "seen": made,
            },
            run_id=task["run_id"] if task is not None else None,
            task_id=layer.task_id,
        )
    names = ", ".join(f"task {layer.task_id} (PR #{layer.pr_number})" for layer in updated)
    result.repaired = [{"task_id": layer.task_id, "pr": layer.pr_number} for layer in updated]
    doubt = (
        f" mm could not confirm the commit the update made on {', '.join(unconfirmed)} "
        "(it is not the clean merge of two heads mm accepted), so that layer needs a "
        "fresh review of its new head before it merges."
        if unconfirmed
        else ""
    )
    if failure:
        result.stopped = (
            f"the stack's layers are out of order ({why}); updated {names or 'no layer'} "
            f"before {failure}. Nothing was merged.{doubt}"
        )
    else:
        result.stopped = (
            f"the stack's layers are out of order ({why}); updated layers {names} with "
            "`gh pr update-branch` (a merge push, never a force-push). CI is re-running on "
            f"them: run `mm stack merge {identifier}` again when they are green. "
            f"Nothing was merged.{doubt}"
        )
    return result


# --------------------------------------------------------------------------- #
# The merge
# --------------------------------------------------------------------------- #


def merge_stack(
    identifier: int,
    *,
    all_layers: bool = False,
    layer_by_layer: bool = False,
    sleep=time.sleep,
    confirm_attempts: int = 120,
) -> StackMergeResult:
    """Merge a stack: atomically with ``gh stack``, or layer by layer when asked or forced.

    A merge is confirmed on the forge every half second, ``confirm_attempts`` times
    (a minute by default): a stack of several layers can take GitHub that long.
    """
    from middle_manager import forge

    _require_merge_authority()
    _refuse_live_workers(identifier)
    result = StackMergeResult(identifier)
    if not layer_by_layer and forge.is_bitbucket():
        result.notes.append(f"{forge.NO_STACKS}, so this stack merges layer by layer")
    elif not layer_by_layer:
        if gh_stack.available():
            return _merge_atomically(
                identifier, result, sleep=sleep, confirm_attempts=confirm_attempts
            )
        result.notes.append(
            "`gh stack` is not installed, so this stack merges layer by layer (one CI run "
            f"per layer); install it with `{gh_stack.INSTALL_HINT}`"
        )
    result.mode = "layer-by-layer"
    return _merge_layer_by_layer(
        identifier, result, all_layers=all_layers, sleep=sleep, confirm_attempts=confirm_attempts
    )


def _merge_atomically(
    identifier: int, result: StackMergeResult, *, sleep, confirm_attempts: int
) -> StackMergeResult:
    layers = stacks.stack_layers(identifier)
    pending = [layer for layer in layers if not layer.recorded_merged]
    if not pending:
        return result
    # Naming a layer whose upper layers have no pull request yet merges up to it.
    named = next((i for i, layer in enumerate(pending) if layer.task_id == identifier), None)
    if named is not None and any(layer.pr_number is None for layer in pending[named + 1 :]):
        pending = pending[: named + 1]
        result.notes.append(
            f"merging up to task {identifier}: the layers above it have no pull request yet"
        )
    for layer in pending:
        if layer.pr_number is None:
            result.stopped = f"task {layer.task_id} has no pull request; deliver that layer first"
            return result
        if str(layer.pr_state or "").upper() != "OPEN":
            result.stopped = (
                f"task {layer.task_id} PR #{layer.pr_number} is {layer.pr_state or 'unknown'}, "
                "not open"
            )
            return result
    if len(pending) == 1:
        # One pull request is no stack; it merges on its own.
        result.mode = "layer-by-layer"
        return _merge_layer_by_layer(
            identifier, result, all_layers=False, sleep=sleep, confirm_attempts=confirm_attempts
        )

    conn = init_db()
    top = store.get_task(conn, pending[-1].task_id)
    if top is None:
        result.stopped = f"task {pending[-1].task_id} disappeared before merge"
        return result
    chain = [
        int(row["id"])
        for row in stacks._chain_for_task(conn, int(top["id"]))
        if not row["merged_at"]
    ]
    if int(top["id"]) in chain:
        chain = chain[: chain.index(int(top["id"])) + 1]
    if chain != [layer.task_id for layer in pending]:
        result.stopped = (
            "the unmerged layers are not one chain ("
            + ", ".join(f"task {layer.task_id}" for layer in pending)
            + "); name a task in the stack, not a run. Nothing was merged"
        )
        return result
    ctx = gh_stack.repo_context(conn, top)
    checked: dict[int, str] = {}
    moved = []
    for layer in pending:
        head, reason = _unreviewed_head(conn, layer, cwd=ctx.cwd, slug=ctx.slug)
        if reason:
            moved.append(reason)
        elif head:
            checked[layer.task_id] = head
    if moved:
        result.stopped = "nothing was merged: " + "; ".join(moved)
        return result
    # Each layer's reviewed range must start inside the accepted layer below it, the
    # bottom one inside the default branch; otherwise a commit merges unreviewed.
    for index, layer in enumerate(pending):
        task = store.get_task(conn, layer.task_id)
        below = checked[pending[index - 1].task_id] if index else None
        inside, why = base_below(conn, task, below, cwd=ctx.cwd, default_branch=ctx.base)
        if not inside:
            result.stopped = f"nothing was merged: {why}"
            return result

    # A bottom layer that took the default branch in (a repository that requires
    # up-to-date branches) leaves every layer above it off the chain, and GitHub
    # refuses the stack merge. Repair that first: the CI it re-runs is the wait.
    out_of_order = _first_out_of_order(pending, cwd=ctx.cwd, slug=ctx.slug)
    if out_of_order is not None:
        lower, upper = pending[out_of_order - 1], pending[out_of_order]
        why = (
            f"PR #{upper.pr_number}'s branch no longer contains PR #{lower.pr_number}'s, "
            "so it is not a linear descendant of it"
        )
        return _repair_order(
            result, identifier, pending, out_of_order, why, ctx, sleep=sleep, checked=checked
        )

    no_ci, repo_name = _repo_facts(conn, top)
    blocked = []
    for layer in pending:
        try:
            checks = layer_checks(layer.pr_number, cwd=ctx.cwd, slug=ctx.slug)
        except StackError as exc:
            result.stopped = f"task {layer.task_id}: {exc}; nothing was merged"
            return result
        reason = _blocked(layer, checks, no_ci=no_ci, repo=repo_name)
        if reason:
            blocked.append(reason)
    if blocked:
        result.stopped = "nothing was merged: " + "; ".join(blocked)
        return result

    linked = gh_stack.link_chain(conn, top, upto=int(top["id"]), ctx=ctx)
    if not linked["linked"]:
        result.stopped = (
            "could not link the layers as a GitHub stack, so nothing was merged: "
            f"{linked['detail']}"
        )
        return result
    result.notes.append(
        f"linked {len(pending)} pull requests as a GitHub stack on {linked['base']}"
    )
    # `gh stack merge` cannot be pinned to commits, so every head is read again right
    # before it runs; a push since the check stops the merge.
    moved = []
    for layer in pending:
        pr = stacks.pull_request_for(layer.branch or "", cwd=ctx.cwd, slug=ctx.slug)
        now = _full((pr or {}).get("headRefOid"))
        if now != checked[layer.task_id]:
            moved.append(
                f"task {layer.task_id} PR #{layer.pr_number} moved from the checked head "
                f"{checked[layer.task_id][:12]} to {_sha_words(now)}"
            )
    if moved:
        result.stopped = "nothing was merged: " + "; ".join(moved)
        return result
    # Written before the call: if this process dies before the comparison below,
    # the heartbeat compares what merged with these heads when it records it.
    for layer in pending:
        record_intent(conn, layer, checked[layer.task_id], how="gh stack merge")
    call = gh_stack.merge(pending[-1].pr_number, cwd=ctx.cwd, slug=ctx.slug)
    if not call.ok:
        if _OUT_OF_ORDER.search(call.detail):
            named_pr = _NOT_DESCENDANT.search(call.detail)
            start = next(
                (
                    i
                    for i, layer in enumerate(pending)
                    if i and named_pr and layer.pr_number == int(named_pr.group(1))
                ),
                1,
            )
            why = call.detail.splitlines()[0].strip()
            return _repair_order(
                result, identifier, pending, start, why, ctx, sleep=sleep, checked=checked
            )
        result.stopped = f"the forge refused the stack merge, so nothing was merged: {call.detail}"
        return result

    confirmed: dict[int, str] = {}
    unchecked: list[str] = []
    wrong: set[int] = set()
    for attempt in range(confirm_attempts):
        for layer in pending:
            if layer.task_id not in confirmed:
                pr = stacks.pull_request_for(layer.branch or "", cwd=ctx.cwd, slug=ctx.slug)
                merged_sha = _merge_sha(pr)
                if merged_sha:
                    confirmed[layer.task_id] = merged_sha
                    landed = _full((pr or {}).get("headRefOid"))
                    if landed != checked[layer.task_id]:
                        # Compared before it is recorded: a merge of a head nobody
                        # checked is said, and the task is not marked delivered.
                        wrong.add(layer.task_id)
                        unchecked.append(
                            _unchecked_merge(layer, checked, landed, merge_commit=merged_sha)
                        )
        if len(confirmed) == len(pending):
            break
        if attempt + 1 < confirm_attempts:
            sleep(0.5)
    tops = pending[-1].pr_number
    for layer in pending:
        if layer.task_id in wrong:
            continue
        if layer.task_id in confirmed and not _record(
            result,
            layer,
            confirmed[layer.task_id],
            f"mm stack merge merged pull request #{layer.pr_number} in one stack merge "
            f"up to #{tops}",
        ):
            return result
    missing = [layer for layer in pending if layer.task_id not in confirmed]
    if missing:
        result.stopped = (
            "`gh stack merge` succeeded but the forge has not returned a merge commit for "
            + ", ".join(f"task {layer.task_id} PR #{layer.pr_number}" for layer in missing)
            + "; the heartbeat compares each with its checked head and records it when the "
            "forge reports the merge (or check them and record each with `mm deliver <task> "
            "--merged <sha>`)"
        )
    if unchecked:
        result.stopped = "; ".join([*unchecked, *([result.stopped] if result.stopped else [])])
    return result


#: The event a pull request that merged at a head the check never saw leaves.
UNCHECKED_MERGE_EVENT = "merged_unchecked_head"


def _unchecked_merge(
    layer, checked: dict[int, str], landed: str | None, *, merge_commit: str | None = None
) -> str:
    """The loud line for a pull request that merged at a head the check never saw.

    The merge is not recorded: the task is not marked delivered on a commit nobody
    reviewed. The line is recorded instead, as an actionable event and a to-do, so
    the heartbeat, `mm wait` and the next session say it; a line on one terminal is
    easily lost. Said once per pull request and merged head.
    """
    return unchecked_merge(
        layer.task_id,
        layer.pr_number,
        checked.get(layer.task_id),
        landed,
        merge_commit=merge_commit,
    )


def unchecked_merge(
    task_id: int,
    pr: int | None,
    checked: str | None,
    landed: str | None,
    *,
    merge_commit: str | None = None,
    seen_by: str = "the merge",
) -> str:
    """:func:`_unchecked_merge` by ids, for the heartbeat as well as `mm stack merge`."""
    expected = f"the reviewed head {checked[:12]}" if checked else "any head mm reviewed"
    record = f"`mm deliver {task_id} --merged {merge_commit or '<merge sha>'}`"
    said = (
        f"ALREADY MERGED AT AN UNCHECKED HEAD: task {task_id} PR #{pr} "
        f"merged at {_sha_words(landed)}, not {expected}; {seen_by} did not record it. "
        f"Review what merged now and tell the user; {record} records it once you have"
    )
    try:
        from middle_manager import board

        conn = init_db()
        for row in conn.execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ?",
            (task_id, UNCHECKED_MERGE_EVENT),
        ).fetchall():
            try:
                before = json.loads(row["payload"] or "{}") or {}
            except ValueError:
                continue
            if before.get("pr") == pr and before.get("merged_head") == landed:
                return said  # already said and on the ledger
        task = store.get_task(conn, task_id)
        todo = board.add(said, task_id=task_id if task is not None else None, conn=conn)
        store.append_event(
            conn,
            kind=UNCHECKED_MERGE_EVENT,
            payload={
                "task_id": task_id,
                "pr": pr,
                "checked": checked,
                "merged_head": landed,
                "merge_commit": merge_commit,
                "todo": todo,
                "said": said,
                "summary": said,
            },
            run_id=task["run_id"] if task is not None else None,
            task_id=task_id,
        )
    except Exception:  # noqa: BLE001 - the line is still said if the record fails
        pass
    return said


def _retarget_children(conn, task, *, new_base: str) -> list[dict]:
    from middle_manager import forge

    if not forge.is_bitbucket() and stacks._pr_tool() is None:
        raise StackError("cannot retarget child pull requests because plain `gh` is unavailable")
    slug, _default, parent_cwd = stacks._repo_context(conn, task)
    changed = []
    # A closed or cancelled child is not part of the stack any more; its worktree
    # may be gone, and its pull request is not ours to move.
    marks = ",".join("?" for _ in stacks._ABANDONED)
    children = conn.execute(
        "SELECT * FROM tasks WHERE stacked_on_task = ? "
        f"AND (merged_sha IS NULL OR merged_sha = '') AND status NOT IN ({marks}) ORDER BY id",
        (task["id"], *stacks._ABANDONED),
    ).fetchall()
    for child in children:
        if not child["branch"]:
            continue
        cwd = stacks.existing_dir(child["worktree_path"], parent_cwd)
        pr = stacks.pull_request_for(child["branch"], cwd=cwd, slug=slug)
        if pr is None or pr.get("state") != "OPEN" or pr.get("baseRefName") == new_base:
            continue
        number = pr.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            raise StackError(f"task {child['id']} has a pull request with no numeric id")
        try:
            changed.append(
                gh_stack.retarget(
                    conn, child, pr_number=number, new_base=new_base, cwd=cwd, slug=slug
                )
            )
        except StackError as exc:
            raise StackError(f"PR #{number} merged below it, but {exc}") from exc
    return changed


def _merge_one(
    pr_number: int, head: str, *, cwd: str | None, slug: str | None, branch: str | None = None
) -> str | None:
    """Merge one pull request at ``head`` with a merge commit; why not, or None.

    GitHub refuses the merge if the head moved (``--match-head-commit``). Bitbucket's
    merge has no such pin, so the head is checked again just before it and after it.

    A merge call that times out may have merged all the same: the forge took the
    request and answered late. So the pull request is read again before anything is
    said; a merged one carries on to the confirmation, as if the call had answered.
    """
    from middle_manager import forge

    if forge.is_bitbucket():
        failed = forge.merge(pr_number, cwd=cwd, slug=slug)
        if failed and branch:
            # A slow or cut-off `twg` call can fail after Bitbucket merged it.
            pr = stacks.pull_request_for(branch, cwd=cwd, slug=slug)
            if str((pr or {}).get("state") or "").upper() == "MERGED":
                return None
        return f"forge refused PR #{pr_number}: {failed}" if failed else None
    tool = stacks._pr_tool()
    if tool is None:
        return "cannot merge because plain `gh` is unavailable"
    argv = [
        tool,
        "pr",
        "merge",
        str(pr_number),
        "--merge",
        "--match-head-commit",
        head,
    ] + _repo_flag(slug)
    proc = stacks._run_forge(argv, cwd=cwd)
    if proc.returncode == stacks.FORGE_TIMEOUT_CODE:
        return _after_timeout(pr_number, branch, cwd=cwd, slug=slug)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "forge refused").strip()[:240]
        return f"forge refused PR #{pr_number}: {detail}"
    return None


def _after_timeout(pr_number: int, branch: str | None, *, cwd, slug) -> str | None:
    """What a merge call that timed out did, read from the pull request itself."""
    pr = stacks.pull_request_for(branch or "", cwd=cwd, slug=slug) if branch else None
    state = str((pr or {}).get("state") or "").upper()
    if state == "MERGED" or _merge_sha(pr):
        return None  # it landed; the confirmation compares and records it
    waited = f"{stacks.FORGE_TIMEOUT_SECONDS}s"
    if state == "OPEN":
        return (
            f"the merge call for PR #{pr_number} did not answer within {waited} and the pull "
            "request is still open, so nothing is recorded; the forge may still merge it. "
            "The heartbeat compares and records a merge when the forge reports one; look at "
            "the pull request before you run `mm stack merge` again"
        )
    return (
        f"the merge call for PR #{pr_number} did not answer within {waited} and the pull "
        f"request could not be read back ({state.lower() or 'no answer'}), so nothing is "
        "recorded and it may have merged. The heartbeat compares and records a merge when "
        "the forge reports one; look at the pull request before anything else"
    )


def _targets_a_merged_parent(conn, layer, default_branch: str) -> bool:
    """Does this layer's pull request still target the branch of a parent that merged?"""
    if layer.parent_task_id is None or not layer.pr_base or layer.pr_base == default_branch:
        return False
    parent = store.get_task(conn, int(layer.parent_task_id))
    if parent is None or not (parent["merged_sha"] or parent["merged_at"]):
        return False
    return layer.pr_base == parent["branch"]


def _merged_at(head: str, landed: str) -> bool:
    """Did the pull request merge at ``head``, by the head the forge reports after merging?

    This is a check after the fact, not the gate: Bitbucket may delete the source branch
    on merge, so its 12-character head is compared as the prefix it is.
    """
    if _full(landed):
        return landed == head
    return len(landed) >= 12 and head.startswith(landed)


def _with_head(layer, *, pr: dict | None = None, cwd=None, slug=None):
    """The layer with its pull request's head as the forge reports it now (or in ``pr``)."""
    from dataclasses import replace

    if pr is None:
        pr = stacks.pull_request_for(layer.branch or "", cwd=cwd, slug=slug)
    return replace(layer, pr_head=(pr or {}).get("headRefOid"))


def _merge_layer_by_layer(
    identifier: int,
    result: StackMergeResult,
    *,
    all_layers: bool,
    sleep,
    confirm_attempts: int,
) -> StackMergeResult:
    """Merge the lowest unmerged layer natively; optionally repeat upward."""
    while True:
        layers = stacks.stack_layers(identifier)
        layer = next((item for item in layers if not item.recorded_merged), None)
        if layer is None:
            return result
        if layer.pr_number is None:
            result.stopped = f"task {layer.task_id} has no pull request; deliver that layer first"
            return result
        if str(layer.pr_state or "").upper() != "OPEN":
            result.stopped = (
                f"task {layer.task_id} PR #{layer.pr_number} is {layer.pr_state or 'unknown'}, "
                "not open"
            )
            return result
        conn = init_db()
        task = store.get_task(conn, layer.task_id)
        if task is None:
            result.stopped = f"task {layer.task_id} disappeared before merge"
            return result
        slug, default_branch, cwd = stacks._repo_context(conn, task)
        if _targets_a_merged_parent(conn, layer, default_branch):
            # Merged on the forge by hand, so `mm` never retargeted what sat on it.
            # Merging now would land this layer in a branch that is already done.
            parent = store.get_task(conn, int(layer.parent_task_id or 0))
            try:
                moved = _retarget_children(conn, parent, new_base=default_branch)
            except StackError as exc:
                result.stopped = str(exc)
                return result
            result.retargeted.extend(moved)
            if not any(item.get("task_id") == layer.task_id for item in moved):
                result.stopped = (
                    f"PR #{layer.pr_number} still targets {layer.pr_base}, the branch of task "
                    f"{layer.parent_task_id}, which has already merged, and the forge did not "
                    f"let `mm` move it. Retarget it to {default_branch} on the forge, then run "
                    "`mm stack merge` again."
                )
                return result
            result.stopped = (
                f"PR #{layer.pr_number} still targeted {layer.pr_base}, the branch of task "
                f"{layer.parent_task_id}, which has already merged. It now targets "
                f"{default_branch}; run `mm stack merge` again once its checks have run there."
            )
            return result
        head, moved = _unreviewed_head(conn, layer, cwd=cwd, slug=slug)
        if not moved and head:
            # The lowest unmerged layer sits on the default branch.
            inside, why = base_below(conn, task, None, cwd=cwd, default_branch=default_branch)
            moved = None if inside else why
        if moved or not head:
            more = " more" if result.merged else ""
            result.stopped = f"{moved}. Nothing{more} was merged"
            return result
        no_ci, repo_name = _repo_facts(conn, task)
        try:
            checks = layer_checks(layer.pr_number, cwd=cwd, slug=slug)
            reason = _blocked(layer, checks, no_ci=no_ci, repo=repo_name)
        except StackError as exc:
            result.stopped = str(exc)
            return result
        if reason:
            result.stopped = reason
            return result
        now = _full_head(_with_head(layer, cwd=cwd, slug=slug), cwd=cwd)
        if now != head:
            more = " more" if result.merged else ""
            result.stopped = (
                f"task {layer.task_id} PR #{layer.pr_number} moved from the checked head "
                f"{head[:12]} to {_sha_words(now)}. Nothing{more} was merged"
            )
            return result
        # Written before the call: if this process dies before the comparison below,
        # the heartbeat compares what merged with this head when it records it.
        record_intent(conn, layer, head, how="merge")
        refused = _merge_one(layer.pr_number, head, cwd=cwd, slug=slug, branch=layer.branch)
        if refused:
            result.stopped = refused
            return result
        merged_sha = None
        pr = None
        for attempt in range(confirm_attempts):
            pr = stacks.pull_request_for(layer.branch or "", cwd=cwd, slug=slug)
            merged_sha = _merge_sha(pr)
            if merged_sha:
                break
            if attempt + 1 < confirm_attempts:
                sleep(0.5)
        if not merged_sha:
            result.stopped = (
                f"PR #{layer.pr_number} accepted the merge command but the forge did not "
                "return a typed merge commit"
            )
            return result
        # Compared before it is recorded: a merge of a head nobody checked is said,
        # and the task is not marked delivered.
        landed = str((pr or {}).get("headRefOid") or "").lower()
        if not _merged_at(head, landed):
            result.stopped = _unchecked_merge(
                layer, {layer.task_id: head}, landed or None, merge_commit=merged_sha
            )
            return result
        if not _record(
            result, layer, merged_sha, f"mm stack merge merged pull request #{layer.pr_number}"
        ):
            return result
        try:
            result.retargeted.extend(_retarget_children(conn, task, new_base=default_branch))
        except StackError as exc:
            result.stopped = str(exc)
            return result
        if not all_layers:
            return result
