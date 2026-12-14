"""Did the worker finish, or did its turn just end?

A Claude worker started the full backend suite, the tool's foreground cap sent it
to the background, the worker ended its turn to wait for it, and the harness read
that turn ending as ``worker_done``: the backgrounded suite was killed with the
session, the branch was never pushed, and no done note was ever filed (task 103,
2026-09-04; task 104 had the same shape with browser smoke retries). The manager
only noticed because the newest progress report said "test" and nothing had been
pushed.

A turn ending is not evidence of completion. This module asks for the evidence:

1. the newest progress note says the worker reached its stored terminal phase;
2. for a ``done`` task, the branch holds nothing the remote does not already have;
3. the session's last tool call was not a backgrounded command, which dies with
   the session that started it.

Any of those failing means the task stopped mid-gate — a real state
(``worker_stopped``) with a named reason and a resume that says what was cut
short, rather than a finished task nobody looks at again.

One of those three is not the worker giving up, though. On 2026-09-04 three of
four workers filed a done note and still could not get their commits onto the
remote: a push hook that fails on advisories already on the default branch, a
push held by the permission layer, a turn that simply ended first. The work was
finished; only the push was missing, and the manager did it by hand every time.
A task's lease branch belongs to that task and nothing else, so pushing it takes
nothing from anyone — :func:`rescue_unpushed` does it here (issue #50). When the
push itself is refused, the refusal's own words become the stop reason, because
a hook that says why is more useful than the harness guessing.

That push is only safe while nobody is reading the branch. Once the branch backs
an open pull request, a push lands commits nobody reviewed on that pull request,
resets the approvals people already gave it, and skips the manager's review gate,
which is bound to the head it approved. So a task with an open pull request is
never pushed here: the harness records that the commits wait for review, and
``mm review approve`` followed by ``mm deliver`` pushes them.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from middle_manager import git_door, process_group
from middle_manager.state import store

WORKER_STOPPED = "worker_stopped"
PUSHED_BY_MANAGER = "pushed_by_manager"
PUSH_HELD_FOR_REVIEW = "push_held_for_review"
#: mm's push of a lease branch was cut at its time limit (and whether something
#: outside its process group still held its output when mm stopped waiting).
PUSH_CUT = "push_cut"
#: A done turn whose forge branch could not be read left no commit of its own (its
#: head is the task's recorded base), so mm pushed nothing: a push would only have
#: put an empty branch on the forge.
PUSH_SKIPPED_NO_COMMITS = "push_skipped_no_commits"


@dataclass
class StopVerdict:
    """Whether the turn ended mid-gate, and the reasons in the manager's words."""

    stopped: bool = False
    reasons: list[str] = field(default_factory=list)
    unpushed: int = 0
    phase: str | None = None
    background_command: str | None = None
    expected_phase: str = "done"
    #: Why whether the branch is pushed is unknown (its forge read failed or was
    #: cut at its limit); "" when it is known. Recorded as ``unpushed_unknown``.
    unread: str = ""
    #: The forge read the verdict was judged on (``repos.ForgeBranch``): the same
    #: turn's end reuses it rather than asking the forge again before its push.
    forge_read: object = field(default=None, repr=False, compare=False)

    @property
    def summary(self) -> str:
        if not self.stopped:
            return "the worker finished the gate"
        return f"worker stopped before {self.expected_phase}: " + "; ".join(self.reasons)

    def resume_message(self, pull_request: str | None = None) -> str:
        """The default `mm resume` message: what was cut short, and what to do now.

        A branch that backs an open pull request is not pushed by the worker: the
        commits would land on it unreviewed. Then the message says to commit and
        stop, and :func:`hold_push_line` says why.
        """
        if self.expected_phase == "review":
            finish = "file your `mm progress <task_id> --phase review --note ...` report"
        elif pull_request:
            finish = "commit, and file your `mm progress <task_id> --phase done --note ...` report"
        else:
            finish = (
                "commit, and file your `mm progress <task_id> --phase done --note ...` report "
                "(do not push: mm pushes your branch when the turn ends)"
            )
        return (
            "Your turn ended before the work was finished: "
            + "; ".join(self.reasons)
            + ". Pick it back up in this worktree: run the authoritative verification "
            "suite in the foreground (never as a background task — a backgrounded "
            f"command dies with the session), {finish}."
        )


def _unpushed_reason(count: int) -> str:
    """The one reason :func:`rescue_unpushed` can take back, so it matches exactly."""
    return f"the branch has {count} commit(s) no remote holds — the work was never pushed"


def unpushed_reason(count: int) -> str:
    """Why a turn stopped, when its branch holds ``count`` commits no remote has."""
    return _unpushed_reason(count)


def unread_reason(why: str) -> str:
    """Why a turn stopped, when whether its branch is pushed could not be read."""
    return (
        f"whether the branch's commits are on the forge is unknown, because its copy of the "
        f"branch could not be read ({why})"
    )


def uncommitted_line(count: int) -> str:
    """How every surface says what a stopped turn left uncommitted."""
    return f"uncommitted work in the worktree: {count} file{'' if count == 1 else 's'}"


@dataclass(frozen=True)
class LeftInWorktree:
    """What a turn cut short left in its worktree, read from git (no hook runs)."""

    head_sha: str | None = None
    unpushed: int = 0
    uncommitted: int = 0
    #: Why whether the commits are pushed is unknown; "" when it is known.
    unread: str = ""


def uncommitted_count(conn, task) -> int | None:
    """How many files in ``task``'s worktree hold uncommitted work; None if unreadable.

    The task's evidence directory is not counted: it is mm's receipt, never work.
    """
    import os

    from middle_manager import environment
    from middle_manager.supervisor import autocommit

    worktree = task["worktree_path"] if task is not None else None
    if not worktree or not os.path.isdir(worktree):
        return None
    try:
        evidence = environment.task_evidence_dir(conn, task["id"], checkout=worktree)
    except Exception:  # noqa: BLE001 - the count is still worth having without it
        evidence = None
    left = autocommit.work_left_behind(worktree, evidence_dir=evidence)
    return None if left is None else len(left)


def left_in_worktree(conn, task) -> LeftInWorktree:
    """The head, the commits no remote holds and the uncommitted files of ``task``."""
    from middle_manager import stacks

    worktree = task["worktree_path"] if task is not None else None
    if not worktree:
        return LeftInWorktree()
    try:
        head = git_door.run(["rev-parse", "HEAD"], cwd=worktree, timeout=30)
        head_sha = head.stdout.strip() if head.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        head_sha = None
    try:
        left = stacks.unpushed(conn, task)
    except Exception as exc:  # noqa: BLE001 - a stop is recorded even when git cannot say
        left = stacks.Unpushed(unread=f"{type(exc).__name__}: {exc}")
    return LeftInWorktree(
        head_sha=head_sha or None,
        unpushed=left.count,
        uncommitted=uncommitted_count(conn, task) or 0,
        unread=left.unread,
    )


def hold_push_line(branch: str | None, pull_request: str) -> str:
    """What a resumed worker is told when its branch backs an open pull request.

    Workers are told never to push, but one that does anyway would land commits
    nobody reviewed on the open pull request and reset its approvals; the harness
    holds its own push back for the same reason (:func:`push_lease_branch`), so
    the resume says it in so many words.
    """
    target = f"`{branch}`" if branch else "your branch"
    return (
        f"Do not push: {target} backs open {pull_request}, so a push would put unreviewed "
        "commits on it. Commit your work and file your report; the manager reviews it and "
        "pushes it on delivery."
    )


def _payload(row) -> dict:
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _phase(row) -> str | None:
    return _payload(row).get("phase")


def turn_boundary(conn, task_id: int) -> int:
    """The event id the task's newest turn started after: its latest ``resumed``.

    A first turn, with no resume, starts at 0 and so counts every event. Every
    "this turn" question (a note, a question, an answer) is asked against this
    one boundary.
    """
    started = conn.execute(
        "SELECT MAX(id) AS id FROM events WHERE task_id = ? AND kind = 'resumed'", (task_id,)
    ).fetchone()
    return int(started["id"] or 0) if started is not None else 0


def _newest_note(conn, task_id: int) -> tuple[object | None, bool]:
    """The task's newest progress note, and whether it was filed this turn."""
    row = conn.execute(
        "SELECT id, payload FROM events WHERE task_id = ? AND kind = 'worker_progress' "
        "AND json_extract(payload, '$.phase') IS NOT NULL ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None, False
    return row, int(row["id"]) > turn_boundary(conn, task_id)


#: What mm says for a blocked note with no text. `mm progress` refuses an empty
#: blocked note, so this is only ever seen for a row written some other way, and it
#: is never stored as, or answered from, a decision: it would match every other
#: empty note in every task.
NO_REASON = "the worker is blocked and gave no reason"


def turn_question(conn, task_id: int) -> str | None:
    """The question a worker asked this turn, or None.

    A worker that cannot go on files ``mm progress --phase blocked`` with its
    question and stops. Real providers never report a blocked result of their
    own, so this note is what makes the turn a question: the task lands
    ``blocked`` and the note's text, verbatim, is the question ``mm answer`` and
    a stored decision answer.
    """
    row, this_turn = _newest_note(conn, task_id)
    if row is None or not this_turn:
        return None
    payload = _payload(row)
    if payload.get("phase") != "blocked":
        return None
    return str(payload.get("note") or "").strip() or NO_REASON


def pending_question(conn, task_id: int) -> str | None:
    """The question recorded in the task's newest turn, or None once it is answered.

    An answer resumes the task, and the resume starts a new turn, so a question
    from before the newest ``resumed`` event has been answered (or overtaken) and
    is never answered again.
    """
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind IN ('question', 'blocked') "
        "AND json_extract(payload, '$.question') IS NOT NULL AND id > ? "
        "ORDER BY id DESC LIMIT 1",
        (task_id, turn_boundary(conn, task_id)),
    ).fetchone()
    if row is None:
        return None
    question = str(_payload(row).get("question") or "").strip()
    return question or None


def _turn_phases(conn, task_id: int) -> tuple[str | None, str | None]:
    """The newest progress phase of the current turn, and the newest from before it.

    A turn starts at the task's latest ``resumed`` event (a first turn, with none,
    counts every note). Without that boundary a resumed turn that ended without a
    note inherited the last turn's ``done`` and was pushed and marked done.

    Only rows that carry a phase are notes: a provider stream event that happens
    to be typed ``progress`` is recorded under the same kind and says nothing
    about the gate.
    """
    row, this_turn = _newest_note(conn, task_id)
    if row is None:
        return None, None
    if this_turn:
        return _phase(row), None
    return None, _phase(row)


def _tool_calls(payload: object) -> list[dict]:
    """Every tool call in one recorded provider event, in the order they appear.

    Providers wrap tool calls differently — Claude nests ``tool_use`` blocks in an
    assistant message's content — so this walks the payload rather than assuming a
    shape, and accepts anything carrying a name and an input object.
    """
    found: list[dict] = []
    if isinstance(payload, dict):
        is_call = payload.get("type") == "tool_use" or (
            "name" in payload and isinstance(payload.get("input"), dict)
        )
        if is_call and isinstance(payload.get("input"), dict):
            found.append(payload)
        for value in payload.values():
            found.extend(_tool_calls(value))
    elif isinstance(payload, list):
        for item in payload:
            found.extend(_tool_calls(item))
    return found


def last_background_command(conn, task_id: int) -> str | None:
    """The command of the session's last tool call, when that call was backgrounded.

    A backgrounded command is owned by the session that started it; when the turn
    ends, it is killed. If that was the last thing the worker did, whatever it was
    waiting for never finished.
    """
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind LIKE 'worker_%' ORDER BY id DESC",
        (task_id,),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        calls = _tool_calls(payload)
        if not calls:
            continue
        last = calls[-1]
        params = last.get("input") or {}
        if params.get("run_in_background") or params.get("background"):
            return str(params.get("command") or last.get("name") or "a backgrounded command")
        return None
    return None


def why_stopped(conn, task_id: int, *, read=None) -> StopVerdict:
    """Judge a finished turn on evidence. Call it before any supervisor auto-commit.

    The auto-commit is the supervisor's own safety net, not the worker's work, so
    it must not be what makes a task look like it has unpushed commits.

    ``read`` (a ``repos.ForgeBranch``) is what the forge holds for the branch, when
    the caller already knows it: mm's own push just put that commit there.
    """
    from middle_manager import stacks

    task = store.get_task(conn, task_id)
    if task is None:
        return StopVerdict()
    expected = task["ends_at"] if "ends_at" in task.keys() else "done"  # noqa: SIM118
    verdict = StopVerdict(expected_phase=expected)

    verdict.phase, earlier = _turn_phases(conn, task_id)
    if verdict.phase != expected:
        verdict.stopped = True
        if verdict.phase is not None:
            reason = f"the latest progress note is {verdict.phase!r}, not a {expected} note"
        elif earlier is not None:
            reason = (
                f"no {expected} note was filed this turn (the newest note, {earlier!r}, is "
                "from before the resume)"
            )
        else:
            reason = f"no {expected} note was ever filed"
        verdict.reasons.append(reason)

    left = stacks.unpushed(conn, task, read=read) if expected == "done" else stacks.Unpushed()
    verdict.unpushed = left.count
    verdict.unread = left.unread
    verdict.forge_read = left.read
    if left.unread:
        verdict.stopped = True
        verdict.reasons.append(unread_reason(left.unread))
    elif left.count > 0:
        verdict.stopped = True
        verdict.reasons.append(_unpushed_reason(left.count))

    command = last_background_command(conn, task_id)
    if command:
        verdict.background_command = command
        verdict.stopped = True
        verdict.reasons.append(
            f"the last thing the session did was background `{command[:120]}`, which was "
            "killed when the turn ended"
        )
    return verdict


# --------------------------------------------------------------------------- #
# Pushing the lease branch on the worker's behalf
# --------------------------------------------------------------------------- #


@dataclass
class PushResult:
    """What pushing a task's lease branch did, or why it did nothing."""

    task_id: int
    pushed: bool
    branch: str | None = None
    remote: str = "origin"
    sha: str | None = None
    #: The last lines of the push's stderr, or why there was nothing to push to.
    stderr: str = ""
    #: The open pull request the push was held back from, when that is why.
    held_for_review: str | None = None
    #: The push was cut at its time limit and the remote does not show the commit.
    timed_out: bool = False
    #: Not pushed because the turn stopped being the task's: closed, delivered or
    #: resumed while it was being recorded. Why, in words.
    over: str | None = None

    @property
    def note(self) -> str:
        if self.pushed:
            return f"pushed {(self.sha or '')[:8]} to {self.remote}/{self.branch}"
        target = f"{self.remote}/{self.branch}" if self.branch else "its lease branch"
        return f"nothing was pushed to {target} — {self.stderr}"


def _last_lines(text: str, count: int = 20) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return "\n".join(lines[-count:])


def open_pull_request(conn, task) -> str | None:
    """The open pull request a task's branch backs, as mm's own state records it.

    A pull request is on record when ``mm deliver`` opened or found one, or when
    ``mm watch`` saw one for the branch. It stops counting as open once a merge is
    recorded on the task or the watch saw it merge or close. Nothing here asks the
    forge, so the post-turn push can make this check every time.
    """
    from middle_manager import merge_card

    if task is None or (task["merged_sha"] or ""):
        return None
    observed = merge_card.observed(conn, int(task["id"]))
    state = str(observed.get("state") or "").upper()
    if state in ("MERGED", "CLOSED"):
        return None
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'delivered' "
        "ORDER BY id DESC LIMIT 1",
        (int(task["id"]),),
    ).fetchone()
    delivered: dict = {}
    if row is not None:
        try:
            delivered = json.loads(row["payload"]) or {}
        except (TypeError, ValueError):
            delivered = {}
    if delivered.get("pr_url"):
        return str(delivered["pr_url"])
    if delivered.get("pr_exists"):
        return f"the pull request for {task['branch']}"
    if observed.get("pr") is not None:
        return f"PR #{observed['pr']}"
    return None


#: The push time limit for a repository whose pre-push hook runs the full suite
#: (`mm repo set --push-hook-runs-full-suite yes`): its hook is the delivery gate
#: and takes as long as the suite, so the usual 5 minutes would cut every push.
FULL_SUITE_PUSH_SECONDS = 3600


def push_time_limit(conn, task) -> int:
    """How long the harness's push may run: the full suite's, where the hook runs it."""
    from middle_manager import stacks

    row = conn.execute(
        "SELECT push_hook_runs_full_suite FROM repos WHERE id = ?", (task["repo_id"],)
    ).fetchone()
    if row is not None and row["push_hook_runs_full_suite"]:
        return max(FULL_SUITE_PUSH_SECONDS, stacks.GIT_TIMEOUT_SECONDS)
    return stacks.GIT_TIMEOUT_SECONDS


#: How long a cut push's output may stay open after its group was killed. Then
#: only a process outside the group can hold it (a hook's child started in a
#: session of its own), and mm stops waiting: the runner's
#: ``ABANDON_OUTPUT_SECONDS`` does the same for a worker's output. Every command
#: stopped in its group waits the same (:data:`process_group.OUTPUT_SECONDS`).
PUSH_OUTPUT_SECONDS = process_group.OUTPUT_SECONDS


@dataclass(frozen=True)
class PushCut:
    """A push cut at its limit: its group was killed."""

    #: Something outside the group still held the push's output after
    #: :data:`PUSH_OUTPUT_SECONDS`, so the pipes were closed without it.
    held_output: bool = False
    #: Not run at all: the supervisor's stop had made its last sweep.
    not_started: bool = False


def _run_push(
    worktree: str, args: list[str], limit: float
) -> subprocess.CompletedProcess | PushCut:
    """Run a push in its own process group; :class:`PushCut` when it was cut at ``limit``.

    A cut push takes its whole group with it (:func:`process_group.stop`): SIGTERM
    first, so git and the hooks it started (a pre-push suite, say) can clean up,
    then SIGKILL for whatever is left. Its output is then waited for at most
    :data:`PUSH_OUTPUT_SECONDS`: what still holds it is outside the group, and the
    pipes are closed so the turn goes on. A wait interrupted any other way stops the
    group the same way before it re-raises. It never waits on a terminal. Once the
    supervisor's stop has made its last sweep, no push starts: it answers as a cut.
    """
    if process_group.closed():
        return PushCut(not_started=True)
    try:
        git_door.prove(worktree, args)
    except git_door.GitWriteRefused as exc:
        return subprocess.CompletedProcess(args, git_door.REFUSED_EXIT, "", str(exc))
    proc = git_door.popen(
        args,
        cwd=worktree,
        env=process_group.no_prompt_env(None),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    try:
        with process_group.tracked(proc, proc.args, worktree):
            out, err = proc.communicate(timeout=limit)
    except process_group.NotStarted:
        return PushCut(not_started=True)  # started as the last sweep ran: stopped at once
    except subprocess.TimeoutExpired:
        _out, _err, held = process_group.stop(proc)
        return PushCut(held_output=held)
    except BaseException:
        process_group.stop(proc)
        raise
    if proc.returncode < 0:
        # Ended by a signal (the supervisor's stop ends the groups it started): not
        # pushed as far as mm knows, and said so in the result.
        said = f"git push was stopped by signal {-proc.returncode} before it finished"
        err = "\n".join(part for part in ((err or "").rstrip(), said) if part)
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def forge_tips(worktree: str, remote: str, branches: list[str]) -> dict[str, str] | None:
    """The commit ``remote`` has for each of ``branches``; "" for none; None if unreadable.

    Only a line naming exactly ``refs/heads/<branch>`` counts: ``ls-remote``
    matches a pattern against the end of every ref, so ``refs/heads/x/refs/heads/
    <branch>`` is listed too, and sorts first. Ref names are bytes to git: one that
    is not UTF-8 is kept as it came (never equal to a branch name mm holds), and
    never makes the read raise. Lines are split on a newline only, the one byte a
    ref name cannot hold.
    """
    from middle_manager import stacks

    wanted = {f"refs/heads/{branch}": branch for branch in branches}
    try:
        proc = git_door.run(
            ["ls-remote", remote, *wanted],
            cwd=worktree,
            timeout=stacks.GIT_TIMEOUT_SECONDS,
            errors="surrogateescape",
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    tips = dict.fromkeys(branches, "")
    for line in proc.stdout.split("\n"):
        sha, _, ref = line.partition("\t")
        if ref in wanted and sha:
            tips[wanted[ref]] = sha
    return tips


def _remote_tip(worktree: str, remote: str, branch: str) -> str | None:
    """The commit ``remote`` has for ``branch``; "" for no such branch; None if unreadable."""
    tips = forge_tips(worktree, remote, [branch])
    return None if tips is None else tips[branch]


def push_lease_branch(conn, task_id: int, *, turn_over=None, budget=None) -> PushResult:
    """Push a task's worktree head to its own lease branch. Never forces.

    The branch is named after the task and nothing else writes to it, so this is
    the one push the harness can make on a worker's behalf without deciding whose
    commits survive. A rejected push is not raised: it comes back as a result
    carrying the remote's own words, which is what the manager needs to read.

    A branch that backs an open pull request is not pushed at all: the commits
    would land on that pull request unreviewed. The result says so, and an event
    records that they wait for ``mm review approve`` and ``mm deliver``.

    ``turn_over``, from the end of a worker's turn, says why the turn is no
    longer the task's (or None). It is asked again before each outward step, the
    fetch and the push with its hooks: a task closed or delivered meanwhile gets
    nothing pushed onto its branch.

    ``budget`` is the forge check's (:class:`middle_manager.time_budget.Budget`)
    when this is the end of a turn: a check left owed is made inside what is left
    of it, never with a new one; spent, the check stays owed and the push is held.
    """
    from middle_manager import lifecycle, stacks

    def over() -> PushResult | None:
        why = turn_over() if turn_over is not None else None
        if why is None:
            return None
        return PushResult(task_id=task_id, pushed=False, stderr=f"not pushed: {why}", over=why)

    task = store.get_task(conn, task_id)
    if task is None:
        return PushResult(task_id=task_id, pushed=False, stderr="there is no such task")
    if (stop := over()) is not None:
        return stop
    try:
        lifecycle.require_live_lease(conn, task_id)
    except lifecycle.LifecycleError as exc:
        reason = str(exc)
        store.append_event(
            conn,
            kind="push_skipped_no_live_lease",
            payload={
                "task_id": task_id,
                "summary": f"post-turn push skipped: {reason}",
                "reason": reason,
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        return PushResult(task_id=task_id, pushed=False, stderr=reason)
    worktree, branch = task["worktree_path"], task["branch"]
    if not worktree or not branch:
        return PushResult(
            task_id=task_id,
            pushed=False,
            branch=branch,
            stderr="the task has no lease worktree and branch to push from",
        )
    if not Path(worktree).is_dir():
        return PushResult(
            task_id=task_id,
            pushed=False,
            branch=branch,
            stderr=f"the lease worktree {worktree} is gone, so there is nothing left to push",
        )
    from middle_manager import worker_push

    # The slot's own configuration can send the forge remote anywhere: a route that
    # is not the recorded forge is not followed, and nothing is pushed.
    remote, off_route = worker_push.remote_for(conn, task)
    if remote is None:
        return PushResult(task_id=task_id, pushed=False, branch=branch, stderr=off_route or "")
    try:
        head = git_door.run(["rev-parse", "HEAD"], cwd=worktree, timeout=stacks.GIT_TIMEOUT_SECONDS)
        sha = head.stdout.strip() if head.returncode == 0 else None
    except subprocess.TimeoutExpired:
        sha = None
    pull_request = open_pull_request(conn, task)
    if pull_request:
        store.append_event(
            conn,
            kind=PUSH_HELD_FOR_REVIEW,
            payload={
                "task_id": task_id,
                "branch": branch,
                "remote": remote,
                "head_sha": sha,
                "pull_request": pull_request,
                "summary": (
                    f"the worker left {(sha or '')[:8]} on {branch}, which backs open "
                    f"{pull_request}; the harness did not push it, so the commits wait for "
                    f"review (`mm review approve {task_id}`, then `mm deliver {task_id}` "
                    "pushes them)"
                ),
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        return PushResult(
            task_id=task_id,
            pushed=False,
            branch=branch,
            remote=remote,
            sha=sha,
            stderr=(
                f"{branch} backs open {pull_request}; pushing would put unreviewed commits on "
                f"it and reset its approvals, so they wait for review (`mm review approve "
                f"{task_id}`, then `mm deliver {task_id}` pushes them)"
            ),
            held_for_review=pull_request,
        )
    from middle_manager import file_gate, repos

    # A secret-shaped or oversized file this branch adds is never pushed on the
    # worker's behalf. There is no override here: the turn stops and names it.
    # The push sends exactly the commit checked, never HEAD resolved a second time.
    gate = file_gate.check_task_push(conn, task, worktree=worktree, remote=remote, head=sha or "")
    refused = gate.refusal
    if refused or not sha:
        return PushResult(
            task_id=task_id,
            pushed=False,
            branch=branch,
            remote=remote,
            sha=sha,
            stderr=refused or "the worktree has no head commit to push",
        )
    if (stop := over()) is not None:
        return stop
    # A forge read that failed at a turn's end left a check owed: it is made before
    # this push moves the branch, or what was there would never be compared. One
    # still owed afterwards holds the push.
    early = worker_push.before_push(conn, task, budget=budget)
    if early is not None and early.stops_turn:
        return PushResult(
            task_id=task_id, pushed=False, branch=branch, remote=remote, sha=sha, stderr=early.line
        )
    default_branch = repos.recorded_default_branch(conn, task["repo_id"])
    repos.prepare_shallow_push(
        worktree,
        remote,
        [default_branch, branch],
        timeout=stacks.GIT_TIMEOUT_SECONDS,
        listed=gate.tips,
    )
    limit = push_time_limit(conn, task)
    if (stop := over()) is not None:
        return stop
    # Recorded before the push: a crash or a cut push that landed all the same never
    # leaves mm's own commit to be read as a move outside mm.
    worker_push.intend_tip(conn, task, sha, by="mm", remote=remote)
    proc = _run_push(worktree, ["push", remote, f"{sha}:refs/heads/{branch}"], limit)
    if proc is None or isinstance(proc, PushCut):
        held = isinstance(proc, PushCut) and proc.held_output
        how = (
            "was not started: the supervisor has stopped"
            if isinstance(proc, PushCut) and proc.not_started
            else f"was cut at its {limit} s limit"
        )
        cut = f"mm's push of {(sha or '')[:8]} to {remote}/{branch} {how}" + (
            "; something outside its process group (a hook's child in a session of its "
            f"own) still held its output, and mm stopped waiting for it after "
            f"{PUSH_OUTPUT_SECONDS:g} s"
            if held
            else ""
        )
        store.append_event(
            conn,
            kind=PUSH_CUT,
            payload={
                "task_id": task_id,
                "branch": branch,
                "remote": remote,
                "head_sha": sha,
                "limit": limit,
                "held_output": held,
                "summary": cut,
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        # Cut at the limit: the remote may have taken it all the same (a slow
        # post-receive hook holds the reply, not the update), so it is asked.
        landed = _remote_tip(worktree, remote, branch)
        if sha and landed == sha:
            proc = subprocess.CompletedProcess([], 0, "", "")
        else:
            where = (
                "could not be read either"
                if landed is None
                else (f"is at {landed[:8]}" if landed else "has no such branch")
            )
            return PushResult(
                task_id=task_id,
                pushed=False,
                branch=branch,
                remote=remote,
                sha=sha,
                stderr=(
                    f"git push did not finish in {limit} s, and {remote}/{branch} {where}, "
                    f"not {(sha or '')[:8]}"
                    + (
                        "; something outside its process group still held its output"
                        if held
                        else ""
                    )
                ),
                timed_out=True,
            )
    if proc.returncode != 0:
        return PushResult(
            task_id=task_id,
            pushed=False,
            branch=branch,
            remote=remote,
            sha=sha,
            stderr=_last_lines(proc.stderr) or _last_lines(proc.stdout) or "git push failed",
        )
    result = PushResult(task_id=task_id, pushed=True, branch=branch, remote=remote, sha=sha)
    store.append_event(
        conn,
        kind=PUSHED_BY_MANAGER,
        payload={
            "task_id": task_id,
            "branch": branch,
            "remote": remote,
            "head_sha": sha,
            "summary": (
                f"the worker left {(sha or '')[:8]} on {branch}, committed; the harness "
                f"pushed that branch to {remote} itself"
            ),
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    return result


def rescue_unpushed(
    conn,
    task_id: int,
    verdict: StopVerdict,
    *,
    turn_over=None,
    gated: bool = False,
    budget=None,
) -> tuple[StopVerdict, PushResult | None]:
    """Push for a worker that said it finished, and judge the turn again.

    Only a ``done`` task whose turn's *newest* note is ``done`` is rescued: the
    worker claimed the gate. A turn that stopped mid-gate has more missing than a
    push, so its verdict is left exactly as it was and nothing is pushed.

    Call it after the supervisor's auto-commit. The commits are counted again
    here, so the safety commit goes up with the worker's own commits (and on top of
    a branch the worker pushed itself), instead of leaving a ``worker_done`` task
    holding a commit no remote has.

    Returns the verdict to act on. After a successful push the turn is re-judged
    from scratch — the push may have been the only thing wrong, or a backgrounded
    last command may still hold it open. After a refused push the branch is still
    unpushed, so the turn stops and the reason says so in the remote's own words.

    A push held back because the branch backs an open pull request is not a stop:
    the commits are meant to wait for review, so the unpushed reason is taken back
    and the turn stands or falls on whatever else is wrong with it.

    With nothing left to push, the forge already holds the branch, whoever put it
    there, and the secret and size gate reads the forge's tip of it (fetched when
    the worktree does not have it; HEAD only when the forge cannot be read): a
    refused file stops the turn, in the gate's own words (it is on the forge;
    rotate it). ``gated`` says the end of the turn already gated the forge's tip
    (:func:`middle_manager.worker_push.check`), so it is not read twice.

    A forge branch that could not be read is not "nothing to push", with one
    exception: a head that is still the task's recorded base has no commit of its
    own, so there is nothing to put on the forge whatever it holds. That turn is
    not pushed (a push would only make an empty branch there), and is judged as one
    with nothing left to push.
    """
    from middle_manager import stacks

    if not (verdict.expected_phase == "done" and verdict.phase == "done"):
        return verdict, None
    from middle_manager.repos import ForgeBranch

    task = store.get_task(conn, task_id)
    # The forge's branch was read when the turn was judged, and nothing has been
    # pushed since: that read is reused, and only this worktree's commits (the
    # auto-commit may have added one) are counted again.
    left = (
        stacks.unpushed(conn, task, read=verdict.forge_read)
        if task is not None
        else stacks.Unpushed()
    )
    unpushed = left.count
    no_commits = (
        unpushed <= 0 and bool(left.unread) and task is not None and _at_recorded_base(task)
    )
    if no_commits:
        store.append_event(
            conn,
            kind=PUSH_SKIPPED_NO_COMMITS,
            payload={
                "task_id": task_id,
                "branch": task["branch"],
                "base_sha": task["base_sha"],
                "unread": left.unread,
                "summary": (
                    f"the worker left no commit on {task['branch']} (its head is still the "
                    f"recorded base {str(task['base_sha'])[:8]}), so nothing was pushed; the "
                    f"forge's copy of the branch could not be read ({left.unread})"
                ),
            },
            run_id=task["run_id"],
            task_id=task_id,
        )
        if verdict.unread:
            verdict.reasons = [r for r in verdict.reasons if r != unread_reason(verdict.unread)]
        verdict.unread = ""
        verdict.stopped = bool(verdict.reasons)
    if unpushed <= 0 and (no_commits or not left.unread):
        refused = None if gated or task is None else _gate_published(conn, task)
        if refused:
            verdict.stopped = True
            verdict.reasons.append(refused)
        return verdict, None
    # Unknown is not "nothing to push": the push asks the forge itself.
    pushed = push_lease_branch(conn, task_id, turn_over=turn_over, budget=budget)
    if pushed.over is not None:
        return verdict, pushed
    if pushed.pushed:
        # The forge now holds exactly the commit mm pushed: no need to ask it again.
        return why_stopped(conn, task_id, read=ForgeBranch(pushed.sha)), pushed
    taken_back = {
        _unpushed_reason(verdict.unpushed) if verdict.unpushed else None,
        unread_reason(verdict.unread) if verdict.unread else None,
    }
    verdict.reasons = [reason for reason in verdict.reasons if reason not in taken_back]
    verdict.unpushed = unpushed
    verdict.unread = left.unread
    if pushed.held_for_review:
        verdict.stopped = bool(verdict.reasons)
        return verdict, pushed
    verdict.stopped = True
    what = (
        f"whether the branch's commits are on the forge is unknown ({left.unread})"
        if left.unread
        else f"the branch has {unpushed} commit(s) no remote holds"
    )
    tried = (
        "did not finish" if pushed.timed_out else "was refused" + ("" if left.unread else " too")
    )
    verdict.reasons.append(
        f"{what}, and pushing it to {pushed.remote}/{pushed.branch} on the worker's behalf "
        f"{tried}:\n{pushed.stderr}"
    )
    return verdict, pushed


def _at_recorded_base(task) -> bool:
    """Whether the task's worktree head is still its recorded base: no commit of its own."""
    from middle_manager import stacks

    base = task["base_sha"]
    worktree = task["worktree_path"]
    if not base or not worktree:
        return False
    try:
        head = git_door.run(["rev-parse", "HEAD"], cwd=worktree, timeout=stacks.GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    return head.returncode == 0 and head.stdout.strip() == base


def _gate_published(conn, task) -> str | None:
    """The gate's refusal for a branch with nothing left to push, or None.

    Only a refusal over a caught file counts: a range that cannot be read here is
    read again by delivery, which refuses then.
    """
    from middle_manager import file_gate, worker_push

    worktree = task["worktree_path"]
    if not worktree or not task["branch"] or not Path(worktree).is_dir():
        return None
    remote, off_route = worker_push.remote_for(conn, task)
    if remote is None:
        return off_route
    published = worker_push.forge_head(conn, task)
    check = file_gate.check_task_push(
        conn, task, worktree=worktree, remote=remote, head=published or None
    )
    if check.refusal and check.caught:
        return (
            f"nothing was left to push, and the branch as the forge holds it carries what "
            f"the secret and size gate refuses:\n{check.refusal}"
        )
    return None


def latest_stop_verdict(conn, task_id: int) -> StopVerdict | None:
    """Rebuild the recorded verdict for a task, for `mm task` and the default resume."""
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (task_id, WORKER_STOPPED),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return StopVerdict(
        stopped=True,
        reasons=list(payload.get("reasons") or []),
        unpushed=int(payload.get("unpushed") or 0),
        phase=payload.get("phase"),
        background_command=payload.get("background_command"),
        expected_phase=payload.get("expected_phase") or "done",
        unread=str(payload.get("unpushed_unknown") or ""),
    )
