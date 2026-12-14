"""Pull-request delivery, gated by the exact-HEAD review.

Delivery is the only path that leaves the machine, so it is the most conservative
step: it refuses unless an approved review is bound to the worktree's current
head, and a final report (see :mod:`middle_manager.final_report`) is bound to that
same commit. Push uses plain git (works against any origin); PR creation uses ``gh``
(preferred: ``gh-axi`` when present), or ``twg bb`` on an install configured for
Bitbucket (see :mod:`middle_manager.forge`), and is skippable for local fixtures.
"""

from __future__ import annotations

import contextlib
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from middle_manager import compose, forge, git_door, process_group, repos
from middle_manager.companions import pr_tool
from middle_manager.review import ReviewError, head_sha, is_approved_at_head
from middle_manager.state import init_db, store


class DeliveryError(Exception):
    pass


class PullRequestNotOpened(DeliveryError):
    """The branch was pushed but no pull request exists, so nothing was delivered."""


_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}\Z")
#: A pull request's web URL, wherever it sits in a tool's output. Plain ``gh``
#: prints exactly the URL; ``gh-axi`` prints a structured record followed by
#: help lines, so the last line of stdout was "Run `gh-axi pr checks 72 ...` to
#: monitor CI" and that string was persisted as the PR URL of #72 (issue #73).
_PR_URL_RE = re.compile(
    r"https?://[^\s`'\"<>()]+/(?:pull|pulls|pr|merge_requests|pull-requests)/\d+"
)


@dataclass
class DeliveryResult:
    task_id: int
    branch: str
    head_sha: str
    pushed: bool
    pr_url: str | None
    note: str
    #: What tearing down the task's compose stack did, when it owned one.
    compose: dict | None = None
    #: Whether a pull request exists for the branch after this delivery — created
    #: now, or found already open. ``True`` with ``pr_url`` None means the PR is
    #: real but its address could not be read back; retrying creation would only
    #: be refused as a duplicate.
    pr_exists: bool = False


def extract_pr_url(text: str | None) -> str | None:
    """The first pull-request URL anywhere in ``text``, or None."""
    if not text:
        return None
    match = _PR_URL_RE.search(text)
    return match.group(0) if match else None


def _lookup_pr_url(tool: str, branch: str, forge_slug: str | None, cwd: str) -> str | None:
    """A bounded follow-up: ask the forge which open PR has this head branch.

    Used only when creation reported success without a readable URL. Plain
    ``gh`` answers in JSON; ``gh-axi`` answers in its own text, which is searched
    for a URL the same way the creation output was.
    """
    is_plain_gh = Path(tool).name == "gh"
    argv = [tool, "pr", "list", "--head", branch, "--state", "open"]
    if is_plain_gh:
        argv += ["--json", "url", "--jq", ".[0].url"]
    if forge_slug:
        argv += ["--repo", forge_slug]
    proc = _run(argv, cwd=cwd)
    if proc.returncode != 0:
        return None
    return extract_pr_url(proc.stdout)


#: How long one call of the forge's own tool (``gh``, ``gh-axi``) may take: the limit
#: every other forge call of a delivery has (``stacks.GIT_TIMEOUT_SECONDS``).
FORGE_TOOL_SECONDS = 300


def _run(argv: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run the forge's tool; one that does not answer in time is an ordinary failure (124).

    It runs in a process group of its own, with no terminal to prompt on, and is
    stopped there at its limit (SIGTERM, then SIGKILL), with the git it started.
    """
    try:
        return process_group.run(argv, cwd=cwd, timeout=FORGE_TOOL_SECONDS)
    except subprocess.TimeoutExpired:
        name = Path(argv[0]).name if argv else "the forge's tool"
        return subprocess.CompletedProcess(
            argv,
            git_door.CUT_EXIT,
            "",
            f"{name} did not answer within {FORGE_TOOL_SECONDS} seconds",
        )


def _prove_worktree(task_id: int, worktree: str) -> None:
    """Refuse a delivery whose worktree is not a repository of its own.

    Delivery resets onto the remote and pushes from this folder. A folder that
    lost its ``.git`` would have both land in whatever repository is above it.
    """
    try:
        git_door.prove(worktree, ["push"])
    except git_door.GitWriteRefused as exc:
        raise DeliveryError(
            f"refusing to deliver task {task_id}: its worktree {exc.path} is not a "
            f"repository of its own ({exc.found})"
        ) from None


def _push(
    worktree: str, remote: str, refspec: str, *, limit: float = git_door.DEFAULT_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess:
    """Push ``refspec`` to ``remote`` from the task's worktree, through the door, within ``limit``.

    Run the way the end of a turn runs mm's push (``turn_end``): in a process group
    of its own, stopped with its hooks at ``limit`` (SIGTERM, then SIGKILL). A cut
    push comes back as an ordinary failure (exit 124) that says so.
    """
    from middle_manager import turn_end

    args = ["push", remote, refspec]
    proc = turn_end._run_push(worktree, args, limit)
    if isinstance(proc, turn_end.PushCut):
        why = (
            f"git push did not finish within {limit:g} seconds, and was stopped with its hooks"
            + (
                "; something outside its process group still held its output"
                if proc.held_output
                else ""
            )
        )
        return subprocess.CompletedProcess(args, git_door.CUT_EXIT, "", why)
    return proc


def _push_seconds(conn, task) -> int:
    """The limit of delivery's push: the end of a turn's rule (``turn_end.push_time_limit``)."""
    from middle_manager import turn_end

    return turn_end.push_time_limit(conn, task)


def _git_lines(worktree: str, *args: str, needed: bool = False) -> list[str]:
    """The lines git prints; ``[]`` when it fails, or a :class:`DeliveryError` when ``needed``.

    ``needed`` is for a read whose empty answer would let a gate check nothing: a
    failed or cut read there is not "no commits".
    """
    proc = git_door.run(list(args), cwd=worktree)
    if proc.returncode != 0:
        if needed:
            said = (proc.stderr or "").strip().splitlines()
            raise DeliveryError(
                f"git {args[0]} could not be read, so whether this branch carries another "
                f"task's commits is unknown: {said[-1] if said else f'exit {proc.returncode}'}"
            )
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _resolved_ref(worktree: str, *candidates: str | None) -> str | None:
    for candidate in candidates:
        if not candidate:
            continue
        lines = _git_lines(worktree, "rev-parse", "--verify", candidate)
        if lines:
            return lines[0]
    return None


def _patch_ids(worktree: str, commits: set[str]) -> dict[str, str]:
    """Stable patch-id -> commit for ``commits``; merges and empty commits have none."""
    if not commits:
        return {}
    shown = git_door.run(["log", "-p", "--no-color", "--no-walk", *sorted(commits)], cwd=worktree)
    ids = (
        git_door.run(["patch-id", "--stable"], cwd=worktree, input=shown.stdout)
        if shown.returncode == 0 and shown.stdout
        else shown
    )
    if shown.returncode != 0 or ids.returncode != 0:
        # No patch ids is not "no copies": a copied commit would go unseen.
        said = (ids.stderr or "").strip().splitlines()
        raise DeliveryError(
            "the commits' patches could not be read, so whether this branch carries copies of "
            f"another task's commits is unknown: {said[-1] if said else 'git failed'}"
        )
    if not shown.stdout:
        return {}
    pairs = (line.split() for line in ids.stdout.splitlines())
    return {pair[0]: pair[1] for pair in pairs if len(pair) == 2}


def _stack_parent_head(worktree: str, sibling, *, remote: str, delivering: int) -> str | None:
    """The head of the branch ``sibling`` is stacked on, as far as it may be trusted.

    A child that was dispatched onto an empty parent branch records the default
    branch's SHA as its ``base_sha``; once it rebases onto the parent's pushed
    head, ``base_sha..HEAD`` holds the parent's commits too. On 2026-09-17 that
    refused delivery of a parent because its own child "carried" its commits.
    Whatever the parent's branch reaches is the parent's, not the child's.

    When the parent is the task being delivered, only its *published* head
    counts: its local head is exactly what is under inspection, and excluding it
    would wave through a child commit that found its way onto the parent's branch.
    """
    parent_branch = (sibling["stacked_on"] or "").strip()
    if not parent_branch:
        return None
    published = f"{remote}/{parent_branch}"
    if sibling["stacked_on_task"] is not None and int(sibling["stacked_on_task"]) == delivering:
        return _resolved_ref(worktree, published)
    return _resolved_ref(worktree, published, parent_branch)


def _own_commits(
    worktree: str, sibling, *, head: str, remote: str, main_tip: str | None, delivering: int
) -> set[str]:
    """The commits ``sibling`` wrote itself: none that main or its stack parent already holds."""
    excluded = [sibling["base_sha"]]
    for ref in (
        main_tip,
        _stack_parent_head(worktree, sibling, remote=remote, delivering=delivering),
    ):
        if ref:
            excluded.append(ref)
    return set(
        _git_lines(worktree, "rev-list", head, *(f"^{ref}" for ref in excluded), needed=True)
    )


def composition_tasks(conn, task, *, remote: str, base: str | None, head: str) -> list[dict]:
    """Open sibling tasks whose own commits appear in this task's proposed PR diff.

    A commit counts when its SHA is in the diff, or when a copy of it is — the same
    patch cherry-picked under a new SHA carries the sibling's work just the same.
    """
    worktree = task["worktree_path"]
    if not worktree:
        return []
    default_branch = repos.recorded_default_branch(conn, task["repo_id"])
    # The default branch as the remote has it now, not as this worktree last saw it.
    # Two tasks that each merged a newer main than `<remote>/<default>` records both
    # hold that main's commits; against the stale ref they read as each other's work,
    # and delivery refused a branch that carried nothing of its sibling's.
    main_tip, _why = repos.fetch_branch(worktree, remote, default_branch)
    main_tip = main_tip or _resolved_ref(worktree, f"{remote}/{default_branch}")
    base_name = base or default_branch
    if base_name == default_branch and main_tip:
        base_sha = main_tip
    else:
        base_sha = _resolved_ref(worktree, f"{remote}/{base_name}", base_name, task["base_sha"])
    if not base_sha:
        return []
    # A shallow root is the clone's own boundary, not anyone's work, and its patch
    # is the whole tree (see ``repos.shallow_roots``).
    roots = repos.shallow_roots(worktree)
    proposed = set(_git_lines(worktree, "rev-list", f"{base_sha}..{head}", needed=True)) - roots
    if not proposed:
        return []
    rows = conn.execute(
        "SELECT * FROM tasks WHERE repo_id = ? AND id != ? "
        "AND (merged_sha IS NULL OR merged_sha = '') "
        "AND status NOT IN ('closed', 'cancelled') ORDER BY id",
        (task["repo_id"], task["id"]),
    ).fetchall()
    conflicts: list[dict] = []
    proposed_patches: dict[str, str] | None = None
    for sibling in rows:
        sibling_head = _resolved_ref(
            worktree,
            f"{remote}/{sibling['branch']}" if sibling["branch"] else None,
            sibling["branch"],
        )
        if sibling_head is None and sibling["lease_id"] and sibling["worktree_path"]:
            lease = conn.execute(
                "SELECT * FROM leases WHERE id = ? AND status = 'active'",
                (sibling["lease_id"],),
            ).fetchone()
            if (
                lease is not None
                and lease["task_id"] == sibling["id"]
                and lease["worktree_path"] == sibling["worktree_path"]
            ):
                sibling_head = _resolved_ref(sibling["worktree_path"], "HEAD")
        sibling_base = sibling["base_sha"]
        if not sibling_head or not sibling_base:
            continue
        own_commits = _own_commits(
            worktree,
            sibling,
            head=sibling_head,
            remote=remote,
            main_tip=main_tip,
            delivering=int(task["id"]),
        )
        own_commits -= roots
        shared_shas = proposed & own_commits
        copied = own_commits - shared_shas
        if copied:
            if proposed_patches is None:
                proposed_patches = _patch_ids(worktree, proposed)
            shared_shas |= {
                proposed_patches[pid]
                for pid in _patch_ids(worktree, copied)
                if pid in proposed_patches
            }
        shared = sorted(shared_shas)
        if shared:
            conflicts.append(
                {
                    "task_id": int(sibling["id"]),
                    "title": sibling["title"],
                    "commits": shared,
                }
            )
    return conflicts


def _pr_tool() -> str | None:
    # One resolver for both directions: see ``companions.pr_tool``.
    return pr_tool()


def _pr_body(task_id: int, head: str, body_file: str | None) -> str:
    """The pull request body: the caller's file if given, else a composed one.

    ``--body-file`` overrides everything — a manager who has written the body by
    hand should never have it second-guessed. Otherwise the body is composed from
    the brief, the worker's reports, and the review; see
    :mod:`middle_manager.pr_body`.
    """
    if body_file:
        return Path(body_file).expanduser().read_text(encoding="utf-8")
    from middle_manager import pr_body

    return pr_body.compose(task_id, head_sha=head)


def _forge_for_task(conn, task) -> tuple[str, str | None]:
    """The remote to push through and the ``owner/name`` to open the PR against.

    A repo registered from a local path has a local ``origin``: pushing there
    reaches nobody and there is no forge to open a pull request on. The
    registration now carries the forge URL, and the base clone gets a ``forge``
    remote when its ``origin`` is not it — so delivery pushes and opens the pull
    request where the work is actually reviewed.
    """
    from middle_manager import repos

    repo_id = task["repo_id"] if "repo_id" in task.keys() else None  # noqa: SIM118 - sqlite3.Row
    if not repo_id:
        return "origin", None
    row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
    if row is None:
        return "origin", None
    try:
        return repos.upstream_remote(row), repos.forge_slug(row["forge_url"])
    except repos.RepoError:
        return "origin", repos.forge_slug(row["forge_url"])


def _forge_url(conn, task) -> str | None:
    repo_id = task["repo_id"] if "repo_id" in task.keys() else None  # noqa: SIM118 - sqlite3.Row
    if not repo_id:
        return None
    row = conn.execute("SELECT forge_url FROM repos WHERE id = ?", (repo_id,)).fetchone()
    return row["forge_url"] if row is not None else None


def deliver(
    task_id: int,
    *,
    push: bool = True,
    open_pr: bool = True,
    remote: str | None = None,
    base: str | None = None,
    title: str | None = None,
    body_file: str | None = None,
    allow_files: list[str] | None = None,
    allow_reason: str | None = None,
    allow_history: list[str] | None = None,
) -> DeliveryResult:
    conn = init_db()
    task = store.get_task(conn, task_id)
    if task is None:
        raise DeliveryError(f"task {task_id} not found")
    # A turn still running, or still committing and pushing after its worker
    # exited, would be retired by the delivery: no commit, no push, a worker
    # nobody can steer. Nothing is delivered until the turn has ended.
    live = worker_process(conn, task)
    if live:
        raise DeliveryError(refusal_for_live_worker(task, live, action="deliver it"))
    forge_remote, forge_slug = _forge_for_task(conn, task)
    remote = remote or forge_remote
    worktree = task["worktree_path"]
    branch = task["branch"]
    if not worktree or not branch:
        raise DeliveryError("task has no worktree/branch to deliver")
    if not Path(worktree).is_dir():
        raise DeliveryError(
            f"task {task_id}'s worktree {worktree} is gone (a finished task's slot can be "
            f"pruned); `mm resume {task_id}` rebuilds it from the task's branch"
        )
    # Every git write below (the cascade reset, the push) lands in this folder.
    _prove_worktree(task_id, worktree)
    explicit_base = base is not None
    if base is None and "stacked_on" in task.keys():  # noqa: SIM118 - sqlite3.Row: `in` scans values
        # A task dispatched with --base opens its PR against that branch unless
        # the caller says otherwise; stacked PRs no longer depend on remembering.
        base = task["stacked_on"] or None

    # The gate runs first on the head the worktree holds, so a delivery refused for
    # want of a review resets nothing and records no cascade.
    approved, reason = is_approved_at_head(task_id)
    if not approved:
        raise DeliveryError(f"refusing to deliver: {reason}")

    # A cascade may have rewritten this branch since the worker last touched it.
    # Delivering from a stale worktree force-pushes the cascade away, so move onto
    # the remote first — or refuse, when both sides hold commits. If that moves the
    # head, the gate below asks for a review of the new one.
    from middle_manager import stacks

    cascaded = None
    try:
        result = stacks.sync_worktree_with_remote(task_id)
        cascaded = result if result.get("action") == "reset" else None
    except stacks.StackError as exc:
        raise DeliveryError(str(exc)) from exc

    # A layer whose parent has already merged cannot target the parent's branch;
    # one whose parent has not merged is refused against the default branch, and
    # against a parent branch the forge has not seen, unless --base says otherwise.
    base_note = None
    if base:
        try:
            base, base_note = stacks.delivery_base(
                conn, task, base, explicit=explicit_base, remote=remote
            )
        except stacks.StackError as exc:
            raise DeliveryError(str(exc)) from exc

    head = head_sha(worktree)
    compositions = composition_tasks(conn, task, remote=remote, base=base, head=head)
    if compositions:
        carried = ", ".join(f'task {item["task_id"]} "{item["title"]}"' for item in compositions)
        raise DeliveryError(
            f'refusing composition: task {task_id} "{task["title"]}" would carry commits '
            f"from another open task ({carried}). Keep the layer pull requests and merge them "
            f"as one stack with `mm stack merge {task_id}`."
        )

    # The gate: never ship work that was not reviewed at its current head.
    approved, reason = is_approved_at_head(task_id)
    if not approved:
        raise DeliveryError(f"refusing to deliver: {reason}")
    # And never without the worker's final report for that same commit: the merge
    # card and the pull request body tell the change's story from it.
    from middle_manager import final_report

    try:
        final_report.require_for_delivery(task_id, head)
    except final_report.ReportError as exc:
        raise DeliveryError(f"refusing to deliver: {exc}") from exc

    # Never push, or open a pull request for, a branch that adds a secret-shaped or
    # oversized file — including a branch the worker already pushed itself, which
    # is how a person hears about it before any merge. `--allow-file` lets a named
    # file's content at the head through, `--allow-history` its other contents, each
    # with a reason, and that is recorded. The push sends exactly the commit checked.
    from middle_manager import file_gate

    allowed = [path.strip() for path in (allow_files or []) if path.strip()]
    allowed_old = [path.strip() for path in (allow_history or []) if path.strip()]
    if (allowed or allowed_old) and not (allow_reason or "").strip():
        raise DeliveryError(
            '--allow-file and --allow-history need --reason "..." saying why the file belongs'
        )
    check = file_gate.check_task_push(
        conn,
        task,
        worktree=worktree,
        remote=remote,
        head=head,
        allow_paths=allowed,
        allow_history=allowed_old,
    )
    if check.unmatched and not (check.refusal or "").startswith(
        "refusing to push: the files this branch adds cannot be listed"
    ):
        raise DeliveryError(
            "refusing to push: "
            + "; ".join(check.unmatched)
            + " (give each caught file's exact path, as the refusal names it)"
        )
    if check.refusal:
        raise DeliveryError(check.refusal)
    # Recorded by content: the same path with other content needs a new decision.
    let_through = check.let_through
    if let_through:
        store.append_event(
            conn,
            kind=file_gate.OVERRIDE_EVENT,
            payload={
                "task_id": task_id,
                "head_sha": head,
                "files": [
                    {"path": item.path, "blob": item.blob, "reason": why}
                    for item, why in sorted(let_through.items(), key=lambda kv: kv[0].path)
                ],
                "reason": allow_reason.strip(),
                "summary": (
                    f"delivered task {task_id} with "
                    f"{file_gate.describe(file_gate.by_path(let_through))} on the "
                    f"branch, allowed by the manager: {allow_reason.strip()}"
                ),
            },
            run_id=task["run_id"],
            task_id=task_id,
        )

    pushed = False
    if push:
        from middle_manager import worker_push

        # The slot's route to the forge is compared first: a rewrite in its own
        # configuration is not followed.
        if forge_url := _forge_url(conn, task):
            off_route = repos.forge_route_problem(worktree, remote, forge_url)
            if off_route:
                raise DeliveryError(worker_push.route_changed(conn, task, off_route))
        # A forge read that failed at a turn's end is made before this push moves
        # the branch over whatever is there now; one still owed holds the push.
        early = worker_push.before_push(conn, task)
        if early is not None and early.stops_turn:
            raise DeliveryError(early.line)
        repos.prepare_shallow_push(
            worktree,
            remote,
            [base or repos.recorded_default_branch(conn, task["repo_id"]), branch],
            listed=check.tips,
        )
        worker_push.intend_tip(conn, task, head, by="mm deliver", remote=remote)
        proc = _push(
            worktree, remote, f"{head}:refs/heads/{branch}", limit=_push_seconds(conn, task)
        )
        if proc.returncode == git_door.CUT_EXIT:
            raise DeliveryError(
                f"{proc.stderr.strip()}; whether {remote}/{branch} took it is unknown, and "
                f"`mm deliver {task_id}` again pushes it or finds it there"
            )
        if proc.returncode != 0:
            raise DeliveryError(f"git push failed: {proc.stderr.strip()}")
        pushed = True
        # Recorded the moment the forge took it, not at the delivered event: a pull
        # request that then fails to open must not leave mm's own push unrecorded.
        worker_push.record_tip(conn, task, head, by="mm deliver", remote=remote)

    pr_url: str | None = None
    pr_exists = False
    pr_created = False
    note = "pushed" if pushed else "no-op"
    if open_pr and forge.is_bitbucket():
        opened = forge.open_pr(
            branch=branch,
            base=base,
            title=title or task["title"],
            body=_pr_body(task_id, head, body_file),
            slug=forge_slug,
            cwd=worktree,
        )
        pr_exists, pr_created, pr_url, note = (
            opened["exists"],
            opened["created"],
            opened["url"],
            opened["note"],
        )
    elif open_pr:
        tool = _pr_tool()
        if tool is None:
            note = "pushed; no gh/gh-axi found, PR not opened"
        else:
            argv = [
                tool,
                "pr",
                "create",
                "--head",
                branch,
                "--title",
                title or task["title"],
                "--body",
                _pr_body(task_id, head, body_file),
            ]
            if base:
                argv += ["--base", base]
            if forge_slug:
                # The worktree's `origin` may be a local clone; name the forge
                # explicitly so `gh` opens the pull request in the right place.
                argv += ["--repo", forge_slug]
            proc = _run(argv, cwd=worktree)
            if proc.returncode == 0:
                pr_exists = pr_created = True
                pr_url = extract_pr_url(proc.stdout) or extract_pr_url(proc.stderr)
                if pr_url is None:
                    pr_url = _lookup_pr_url(tool, branch, forge_slug, worktree)
                note = (
                    "pushed; PR opened"
                    if pr_url
                    else "pushed; PR opened, but its URL could not be read from the tool's "
                    f"output or looked up by branch — find it with `{Path(tool).name} pr list "
                    f"--head {branch}`; do not create another"
                )
            else:
                # `gh` refuses a second PR for the same head and names the one that
                # exists. That is the retry path: the PR is real, so record it.
                pr_url = extract_pr_url(proc.stderr) or extract_pr_url(proc.stdout)
                if pr_url and "already exists" in (proc.stderr + proc.stdout):
                    pr_exists = True
                    note = "pushed; a PR for this branch was already open"
                elif proc.returncode == git_door.CUT_EXIT and (
                    found := _lookup_pr_url(tool, branch, forge_slug, worktree)
                ):
                    # Cut at its limit, the forge may have opened the pull request all
                    # the same: asked by branch, it is recorded instead of a second one.
                    pr_url, pr_exists = found, True
                    note = "pushed; PR opened (found by branch after the tool was cut)"
                else:
                    pr_url = None
                    note = f"pushed; PR creation failed: {proc.stderr.strip()[:200]}"

    # Delivery means a pull request a person can merge. When one was asked for and
    # none exists, the task is not delivered: it keeps its status (and its place in
    # "needs me"), and the same command is the retry.
    if open_pr and not pr_exists:
        raise PullRequestNotOpened(
            f"{note}. Task {task_id} stays {task['status']}: nothing was delivered. Fix "
            f"that and run `mm deliver {task_id}` again (the push is safe to repeat), or "
            f"`mm deliver {task_id} --no-pr` to deliver without a pull request."
        )

    # A stacked layer's pull request joins its GitHub stack; an explicit --base for
    # one that already existed retargets it (unstacking first when GitHub insists).
    # Neither can fail the delivery: the push and the pull request already happened.
    stack = None
    if pr_exists:
        from middle_manager import gh_stack

        stack = gh_stack.after_delivery(
            conn,
            task,
            base=base,
            retarget_to_base=explicit_base and not pr_created,
            cwd=worktree,
            slug=forge_slug,
        )

    store.set_task_status(conn, task_id, "delivered")
    store.append_event(
        conn,
        kind="delivered",
        payload={
            "task_id": task_id,
            "branch": branch,
            "head_sha": head,
            "pushed": pushed,
            "pr_url": pr_url,
            "pr_exists": pr_exists,
            "remote": remote,
            "forge": forge_slug,
            "base": base,
            "base_note": base_note,
            "cascaded": cascaded,
            "stack": stack,
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    for extra in (
        cascaded["summary"] if cascaded else None,
        base_note,
        *(stack["notes"] if stack else []),
    ):
        if extra:
            note = f"{note}; {extra}"
    return DeliveryResult(task_id, branch, head, pushed, pr_url, note, pr_exists=pr_exists)


def record_merged(
    task_id: int,
    merged_sha: str,
    *,
    note: str | None = None,
    refuse_live_worker: bool = False,
    keep_closed: bool = False,
) -> DeliveryResult:
    """Record delivery against a commit that is already merged upstream. Pushes nothing.

    When the manager merges a task's PR on GitHub outside ``mm deliver``, the task
    stays ``worker_done``: the heartbeat keeps listing it as work awaiting the
    manager, and the worktree is never eligible for reclamation. There is nothing
    left to push and no review gate to satisfy — the commit shipped — so this is
    pure bookkeeping: it names the merge commit and closes the task out.

    A squash or rebase merge produces a *new* commit that the task's worktree has
    never seen, so the SHA is validated by shape only and taken at its word.

    A task whose worker is still running is refused when ``refuse_live_worker`` is
    set (`mm deliver --merged`, typed by hand). Callers that saw the merge on the
    forge record it anyway and leave the worker's compose stack up.

    ``keep_closed`` records the merge on a closed or cancelled task without
    reopening it: only a person reopens a closed task, and a forge read is not one.
    """
    if not _SHA_RE.match((merged_sha or "").strip()):
        raise DeliveryError(
            f"--merged wants the commit SHA the work landed as; {merged_sha!r} is not one "
            "(7-40 hex characters)"
        )
    merged_sha = merged_sha.strip().lower()
    conn = init_db()
    # Serialize the read-and-set so a watch tick racing a hand-run
    # ``mm deliver --merged`` produces exactly one delivery/teardown event.
    conn.execute("BEGIN IMMEDIATE")
    task = store.get_task(conn, task_id)
    if task is None:
        conn.rollback()
        raise DeliveryError(f"task {task_id} not found")
    branch = task["branch"] or ""
    recorded = (task["merged_sha"] or "").lower()
    if recorded:
        if recorded != merged_sha:
            conn.rollback()
            raise DeliveryError(
                f"task {task_id} is already recorded merged at {recorded}; refusing to "
                f"replace it with {merged_sha}"
            )
        conn.rollback()
        return DeliveryResult(
            task_id=task_id,
            branch=branch,
            head_sha=recorded,
            pushed=False,
            pr_url=None,
            note=f"merge {recorded[:8]} was already recorded; nothing changed",
        )
    # A worker that is still running would keep editing a task this marks over, and
    # the compose teardown below would pull its database out from under it. Typed by
    # hand, that is most likely a wrong task id, so it is refused. A merge the
    # forge reports is a fact and is recorded, but the worker's database stays up.
    live = live_worker(conn, task)
    if live and refuse_live_worker:
        conn.rollback()
        raise DeliveryError(refusal_for_live_worker(task, live, action="record it merged"))
    # Record the landing on the task, not only in the event stream: a delivered
    # task never leaves that status, so without a merge on the row the heartbeat
    # would re-ask the forge about this branch on every tick, forever.
    store.update_task_fields(
        conn, task_id, merged_sha=merged_sha, merged_at=datetime.now(UTC).isoformat()
    )
    if not (keep_closed and task["status"] in ("closed", "cancelled")):
        store.set_task_status(conn, task_id, "delivered")
    store.append_event(
        conn,
        kind="delivered",
        payload={
            "task_id": task_id,
            "branch": branch,
            "head_sha": merged_sha,
            "pr_url": None,
            "merged_outside_mm": True,
            "note": note or "recorded against an already-merged commit; nothing was pushed",
            "compose_teardown_skipped": (
                f"a worker is still running ({live}); its compose stack was left up"
                if live
                else None
            ),
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    # A merge refused as unchecked is now recorded by a person: its to-do is done.
    from middle_manager import stack_merge

    with contextlib.suppress(Exception):
        stack_merge.close_unchecked_todos(conn, task_id)
    summary = f"recorded as delivered at {merged_sha[:8]} (already merged; nothing pushed)"
    if live:
        return DeliveryResult(
            task_id=task_id,
            branch=branch,
            head_sha=merged_sha,
            pushed=False,
            pr_url=None,
            note=f"{summary}; a worker is still running ({live}), so its compose stack was left up",
        )
    # The task is over, so the database it brought up for itself is over too. This
    # is the last moment anything knows the stack belongs to this task.
    torn_down = compose.teardown_for_task(task_id, trigger="deliver --merged", conn=conn)
    # And the git configuration written for its worker, which no worker runs under.
    from middle_manager import worker_push

    with contextlib.suppress(Exception):
        worker_push.forget(conn, task_id)
    return DeliveryResult(
        task_id=task_id,
        branch=branch,
        head_sha=merged_sha,
        pushed=False,
        pr_url=None,
        note=summary,
        compose=torn_down,
    )


#: What `live_worker` says of a turn whose worker exited and is being recorded.
FINISHING_TURN = (
    "finishing its turn: its worker exited and the turn is still being recorded "
    "(committing, pushing)"
)


def worker_process(conn, task) -> str | None:
    """Which worker process of ``task`` a delivery would collide with, or None.

    Asked of runner rows, never of the task's status: a ``requested`` or
    ``in_progress`` task with no live row has no process to retire. A row
    counts while its turn is being recorded (``finishing``, by the supervisor
    running now), while it is still starting (no pid yet), and while its pid is
    proven to be the worker or is alive and cannot be proven otherwise. A row
    whose process is gone, or whose pid now belongs to another process, is left
    to `mm reconcile` and the next resume, and does not hold the delivery.
    """
    from middle_manager.supervisor import procs

    rows = store.live_runners_for_task(conn, int(task["id"]))
    if any(store.finishing_since(row) is not None for row in rows):
        return FINISHING_TURN
    live = [
        row
        for row in rows
        if not row["pid"] or procs.row_identity(row) in (procs.WORKER, procs.UNKNOWN)
    ]
    if live:
        return f"status {task['status']}, {len(live)} live runner(s)"
    return None


def live_worker(conn, task) -> str | None:
    """Why ``task`` still has a worker running, or None when it has none.

    A live runner row is a running process; a ``requested`` or ``in_progress``
    status is a dispatch or a turn the runtime believes is under way, even when the
    supervisor that owned it is gone.
    """
    live = store.live_runners_for_task(conn, int(task["id"]))
    if any(store.finishing_since(row) is not None for row in live):
        return FINISHING_TURN
    if live:
        return f"status {task['status']}, {len(live)} live runner(s)"
    if task["status"] in ("requested", "in_progress"):
        return f"status {task['status']}"
    return None


def refusal_for_live_worker(task, live: str, *, action: str) -> str:
    task_id = int(task["id"])
    # `mm wait` takes the task's run, not the task.
    run_id = task["run_id"]
    if live == FINISHING_TURN:
        return (
            f"task {task_id} is {FINISHING_TURN}; refusing to {action} until the turn is "
            f"recorded. `mm wait {run_id}` (its run), then try again"
        )
    return (
        f"task {task_id} still has a worker running ({live}); refusing to {action}. Check "
        f"the task id; if it is right, let the turn end first (`mm wait {run_id}`, its run) or "
        f'redirect it (`mm steer {task_id} "..."`). If no worker is really '
        f"running: `mm reconcile` clears a dead runner, and when there is no runner at "
        f'all, `mm task set-status {task_id} <status> --note "..."` repairs the status.'
    )


__all__ = [
    "DeliveryError",
    "DeliveryResult",
    "PullRequestNotOpened",
    "ReviewError",
    "deliver",
    "extract_pr_url",
    "record_merged",
]
