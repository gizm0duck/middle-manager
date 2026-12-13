"""A turn that ended mid-gate is not `worker_done`.

Task 103 (2026-09-04): the Claude worker started the full backend suite, the
tool's foreground cap sent it to the background, the worker ended its turn to
wait for it, and the harness read that as `worker_done`. The suite died with the
session, the branch was never pushed, and no done note was ever filed. Task 104
had the same shape with browser smoke retries. The manager only noticed because
`mm review show` had a "test" note as the newest report and nothing was pushed.

The push half of that is no longer the manager's job to finish by hand. A worker
that files its done note and still cannot get its commits onto the remote has its
own lease branch pushed for it (issue #50); only a refusal from the remote itself
leaves the task stopped, and then in the remote's words.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from middle_manager import repos, turn_end
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer


@pytest.fixture
def server(mm_home):
    srv = SupervisorServer()
    srv.start_background()
    client = SupervisorClient(srv.socket_path)
    for _ in range(50):
        try:
            if client.ping().get("ok"):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    yield srv, client
    srv.stop()


def _wait_status(client, task_id, wanted, timeout=20.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.task_status(task_id)["task"]["status"]
        if last in wanted:
            return last
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached {wanted} (last {last})")


def _wait_for_turns_ended(task_id, turns, timeout=20.0):
    """Until ``turns`` runners of the task have started and none is still live."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runners = store.task_runners(init_db(), task_id)
        if len(runners) >= turns and not store.live_runners_for_task(init_db(), task_id):
            return
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never ended {turns} turns")


def _events(task_id, kind):
    conn = init_db()
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


def _dispatch(client, source_repo, instructions: str) -> dict:
    added = repos.add_repo(source_repo)
    return client.dispatch_task(repo=added.name, title="run the gate", instructions=instructions)


def _git(path, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _branch_sha(remote_path, branch: str | None) -> str | None:
    """What the remote holds for a branch, or None when it has never seen it."""
    proc = subprocess.run(
        ["git", "-C", str(remote_path), "rev-parse", "--verify", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _reject_pushes(source_repo, message: str) -> Path:
    """Give the remote a pre-receive hook that refuses, the way a real one does."""
    hook = Path(source_repo) / ".git" / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho '{message}' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    return hook


# --------------------------------------------------------------------------- #
# The compliant worker still finishes
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_worker_that_pushed_and_filed_a_done_note_is_done(server, source_repo) -> None:
    srv, client = server
    resp = _dispatch(client, source_repo, "")
    _wait_status(client, resp["task_id"], {"worker_done"})
    assert not _events(resp["task_id"], turn_end.WORKER_STOPPED)


def test_a_note_from_before_the_resume_does_not_decide_the_resumed_turn(
    mm_home, source_repo
) -> None:
    from middle_manager import progress

    added = repos.add_repo(source_repo)
    conn = init_db()
    run_id = store.create_run(conn, "review it")
    task_id = store.add_task(
        conn,
        run_id=run_id,
        title="review handoff",
        repo_id=store.get_repo(conn, added.name)["id"],
        ends_at="review",
    )
    store.update_task_fields(
        conn,
        task_id,
        worktree_path=source_repo,
        branch="never-pushed",
        base_sha=_git(source_repo, "rev-parse", "HEAD"),
    )
    progress.record(task_id, phase="review", note="ready for the manager", conn=conn)
    assert turn_end.why_stopped(conn, task_id).stopped is False

    # Changes were requested and the task resumed; the new turn files nothing.
    store.append_event(
        conn, kind="resumed", payload={"task_id": task_id}, run_id=run_id, task_id=task_id
    )
    verdict = turn_end.why_stopped(conn, task_id)
    assert verdict.stopped
    assert verdict.phase is None
    assert "no review note was filed this turn" in verdict.reasons[0]

    progress.record(task_id, phase="review", note="addressed the findings", conn=conn)
    assert turn_end.why_stopped(conn, task_id).stopped is False


def test_review_terminal_phase_needs_review_note_and_does_not_need_a_push(
    mm_home, source_repo
) -> None:
    from middle_manager import progress

    added = repos.add_repo(source_repo)
    conn = init_db()
    run_id = store.create_run(conn, "review it")
    task_id = store.add_task(
        conn,
        run_id=run_id,
        title="review handoff",
        repo_id=store.get_repo(conn, added.name)["id"],
        ends_at="review",
    )
    store.update_task_fields(
        conn,
        task_id,
        worktree_path=source_repo,
        branch="never-pushed",
        base_sha=_git(source_repo, "rev-parse", "HEAD"),
    )
    progress.record(task_id, phase="review", note="ready for the manager", conn=conn)

    verdict = turn_end.why_stopped(conn, task_id)
    assert verdict.stopped is False
    assert verdict.expected_phase == "review"
    assert verdict.unpushed == 0


# --------------------------------------------------------------------------- #
# Each trigger, on its own
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_no_done_note_stops_the_task_with_that_reason(server, source_repo) -> None:
    srv, client = server
    resp = _dispatch(client, source_repo, "NODONE")
    _wait_status(client, resp["task_id"], {turn_end.WORKER_STOPPED})

    stopped = _events(resp["task_id"], turn_end.WORKER_STOPPED)[-1]
    assert "no done note was ever filed" in stopped["summary"]
    assert not _events(resp["task_id"], "worker_done"), "a stopped turn is never also done"


@pytest.mark.integration
def test_a_note_that_never_reached_done_stops_the_task(server, source_repo) -> None:
    """The incident's own shape: the newest report said `test`, and the turn ended."""
    srv, client = server
    resp = _dispatch(client, source_repo, "NODONE")
    from middle_manager import progress

    _wait_status(client, resp["task_id"], {turn_end.WORKER_STOPPED})
    progress.record(resp["task_id"], phase="test", note="running the suite")
    conn = init_db()
    verdict = turn_end.why_stopped(conn, resp["task_id"])
    assert verdict.stopped
    assert "'test', not a done note" in verdict.reasons[0]


@pytest.mark.integration
def test_a_backgrounded_last_command_stops_the_task(server, source_repo) -> None:
    srv, client = server
    resp = _dispatch(client, source_repo, "BACKGROUND")
    _wait_status(client, resp["task_id"], {turn_end.WORKER_STOPPED})

    stopped = _events(resp["task_id"], turn_end.WORKER_STOPPED)[-1]
    assert stopped["background_command"] == "make test"
    assert "killed when the turn ended" in stopped["summary"]
    assert stopped["phase"] == "done" and stopped["unpushed"] == 0, (
        "the other two signals were clean: the backgrounded command alone is enough"
    )


@pytest.mark.integration
def test_a_cascaded_branch_is_not_mistaken_for_unpushed_work(server, source_repo) -> None:
    """A rebase upstream renames every commit; that is not work the worker withheld."""
    from middle_manager import stacks

    srv, client = server
    resp = _dispatch(client, source_repo, "")
    _wait_status(client, resp["task_id"], {"worker_done"})
    task = client.task_status(resp["task_id"])["task"]

    # GitHub's cascade: main moves, the branch is rebased onto it upstream.
    with open(f"{source_repo}/moved.txt", "w", encoding="utf-8") as fh:
        fh.write("the layer below merged\n")
    _git(source_repo, "add", "-A")
    _git(source_repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main moved")
    cascade = f"{source_repo}-cascade"
    _git(source_repo, "worktree", "add", "-q", cascade, task["branch"])
    _git(cascade, "-c", "user.name=t", "-c", "user.email=t@t", "rebase", "-q", "main")
    _git(source_repo, "worktree", "remove", "--force", cascade)

    conn = init_db()
    row = store.get_task(conn, resp["task_id"])
    assert stacks.unpushed(conn, row) == stacks.Unpushed(0)
    assert turn_end.why_stopped(conn, resp["task_id"]).stopped is False


# --------------------------------------------------------------------------- #
# The one thing the harness finishes for the worker: the push
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_done_note_with_unpushed_commits_gets_its_branch_pushed_for_it(
    server, source_repo
) -> None:
    """The worker finished and only the push was missing, so the harness pushed it."""
    srv, client = server
    resp = _dispatch(client, source_repo, "NOPUSH")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {"worker_done"})

    task = client.task_status(task_id)["task"]
    pushed = _events(task_id, turn_end.PUSHED_BY_MANAGER)
    assert len(pushed) == 1, "the branch is pushed once, by the harness, and named as such"
    assert pushed[0]["branch"] == task["branch"]
    assert _branch_sha(source_repo, task["branch"]) == pushed[0]["head_sha"]
    assert not _events(task_id, turn_end.WORKER_STOPPED), (
        "nothing was left for the manager to finish by hand"
    )


@pytest.mark.integration
def test_a_worker_that_never_filed_a_done_note_is_not_pushed_for(server, source_repo) -> None:
    """A turn that stopped mid-gate is missing more than a push; pushing it would lie."""
    srv, client = server
    resp = _dispatch(client, source_repo, "NODONE NOPUSH")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})

    task = client.task_status(task_id)["task"]
    assert not _events(task_id, turn_end.PUSHED_BY_MANAGER)
    assert _branch_sha(source_repo, task["branch"]) is None


@pytest.mark.integration
def test_a_remote_that_refuses_the_push_keeps_the_task_stopped_in_its_own_words(
    server, source_repo
) -> None:
    srv, client = server
    _reject_pushes(source_repo, "the advisory scan is already failing on the default branch")
    resp = _dispatch(client, source_repo, "NOPUSH")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})

    stopped = _events(task_id, turn_end.WORKER_STOPPED)[-1]
    assert "the advisory scan is already failing on the default branch" in stopped["summary"], (
        "the hook's own message is what tells the manager what to fix"
    )
    assert stopped["phase"] == "done" and stopped["unpushed"] >= 1
    assert not _events(task_id, turn_end.PUSHED_BY_MANAGER)


@pytest.mark.integration
def test_pushing_a_stopped_task_by_hand_finishes_the_job(server, source_repo) -> None:
    """`mm task push` is the same push, for when the hook that refused has been fixed."""
    from middle_manager.cli import main

    srv, client = server
    hook = _reject_pushes(source_repo, "the advisory scan is already failing")
    resp = _dispatch(client, source_repo, "NOPUSH")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})
    assert main(["task", "push", str(task_id)]) == 1, "while the hook refuses, so does mm"

    hook.unlink()
    assert main(["task", "push", str(task_id)]) == 0
    task = client.task_status(task_id)["task"]
    assert _branch_sha(source_repo, task["branch"]) == _git(
        task["worktree_path"], "rev-parse", "HEAD"
    )
    assert _events(task_id, turn_end.PUSHED_BY_MANAGER)[-1]["branch"] == task["branch"]


@pytest.mark.integration
@pytest.mark.parametrize("pushed_first", [False, True])
def test_the_safety_commit_goes_up_with_the_workers_commits(
    server, source_repo, pushed_first
) -> None:
    """A worker that left an edit and filed done must not end holding a commit.

    ``pushed_first``: the worker committed part of its work and pushed that commit
    itself (around its git's refusal) before the safety commit. That push is
    reported, and the safety commit still goes up on top of it.
    """
    from middle_manager import worker_push

    srv, client = server
    marks = "NOCOMMIT COMMITFIRST BYPASSPUSH" if pushed_first else "NOCOMMIT"
    resp = _dispatch(client, source_repo, marks)
    task_id = resp["task_id"]
    _wait_status(client, task_id, {"worker_done", turn_end.WORKER_STOPPED})

    task = client.task_status(task_id)["task"]
    assert task["status"] == "worker_done"
    head = _git(task["worktree_path"], "rev-parse", "HEAD")
    assert _events(task_id, "autocommit")[-1]["head_sha"] == head
    assert _branch_sha(source_repo, task["branch"]) == head, "the safety commit was pushed"
    assert _events(task_id, turn_end.PUSHED_BY_MANAGER)[-1]["head_sha"] == head
    reported = _events(task_id, worker_push.WORKER_PUSHED)
    if pushed_first:
        workers_own = _git(task["worktree_path"], "rev-parse", "HEAD~1")
        assert workers_own != task["base_sha"], "the worker pushed a commit of its own"
        assert [event["tip"] for event in reported] == [workers_own]
        assert _git(task["worktree_path"], "merge-base", "--is-ancestor", workers_own, head) == ""
    else:
        assert reported == []


@pytest.mark.integration
def test_a_resumed_turn_does_not_inherit_the_last_turns_done_note(server, source_repo) -> None:
    """After a resume, the turn is judged on the notes it filed, not the turn before."""
    srv, client = server
    resp = _dispatch(client, source_repo, "")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {"worker_done"})
    task = client.task_status(task_id)["task"]
    pushed_before = _branch_sha(source_repo, task["branch"])
    # The first turn's branch went up the one way a branch does: mm pushed it.
    pushes_before = len(_events(task_id, turn_end.PUSHED_BY_MANAGER))
    assert pushes_before == 1

    # The worker commits a partial fix and ends the turn without a note.
    assert client.resume_task(task_id, "NODONE NOPUSH address the review")["ok"]
    _wait_status(client, task_id, {"worker_done", turn_end.WORKER_STOPPED})

    assert client.task_status(task_id)["task"]["status"] == turn_end.WORKER_STOPPED
    stopped = _events(task_id, turn_end.WORKER_STOPPED)[-1]
    assert "no done note was filed this turn" in stopped["summary"]
    assert "'done', is from before the resume" in stopped["summary"]
    assert _branch_sha(source_repo, task["branch"]) == pushed_before, "nothing was pushed"
    assert len(_events(task_id, turn_end.PUSHED_BY_MANAGER)) == pushes_before


# --------------------------------------------------------------------------- #
# A branch behind an open pull request waits for review instead
# --------------------------------------------------------------------------- #

_PR_URL = "https://forge.example.com/acmecorp/widgets/pull/7"


def _stopped_with_unpushed_commits(client, source_repo) -> int:
    """A finished worker whose push was refused, then the refusal cleared."""
    hook = _reject_pushes(source_repo, "refused for the test")
    task_id = _dispatch(client, source_repo, "NOPUSH")["task_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})
    hook.unlink()
    return task_id


def _record_delivery(conn, task_id: int, pr_url: str | None) -> None:
    task = store.get_task(conn, task_id)
    store.append_event(
        conn,
        kind="delivered",
        payload={"task_id": task_id, "branch": task["branch"], "pr_url": pr_url},
        run_id=task["run_id"],
        task_id=task_id,
    )


@pytest.mark.integration
def test_a_branch_behind_an_open_pull_request_is_not_pushed_for_the_worker(
    server, source_repo
) -> None:
    """Pushing would land unreviewed commits on the PR and reset its approvals."""
    from middle_manager.cli import main

    srv, client = server
    task_id = _stopped_with_unpushed_commits(client, source_repo)
    conn = init_db()
    _record_delivery(conn, task_id, _PR_URL)

    verdict = turn_end.why_stopped(conn, task_id)
    assert verdict.stopped and verdict.phase == "done" and verdict.unpushed >= 1
    verdict, pushed = turn_end.rescue_unpushed(conn, task_id, verdict)

    task = store.get_task(conn, task_id)
    assert pushed is not None and pushed.pushed is False
    assert pushed.held_for_review == _PR_URL
    assert _branch_sha(source_repo, task["branch"]) is None, "nothing reached the remote"
    assert not _events(task_id, turn_end.PUSHED_BY_MANAGER)
    held = _events(task_id, turn_end.PUSH_HELD_FOR_REVIEW)
    assert held and held[-1]["pull_request"] == _PR_URL
    assert f"mm review approve {task_id}" in held[-1]["summary"]
    assert f"mm deliver {task_id}" in held[-1]["summary"]
    assert verdict.stopped is False, "commits waiting for review are not a stopped turn"

    assert main(["task", "push", str(task_id)]) == 1, "the hand push holds back too"
    assert _branch_sha(source_repo, task["branch"]) is None


@pytest.mark.integration
def test_a_pull_request_seen_by_the_watch_also_holds_the_push(server, source_repo) -> None:
    """A PR opened outside `mm deliver` still backs the branch."""
    from middle_manager import merge_card

    srv, client = server
    task_id = _stopped_with_unpushed_commits(client, source_repo)
    conn = init_db()
    merge_card.record_observation(conn, task_id, {"pr": 7, "state": "OPEN", "ci": "pass"})

    pushed = turn_end.push_lease_branch(conn, task_id)
    assert pushed.pushed is False and pushed.held_for_review == "PR #7"


@pytest.mark.integration
def test_a_pull_request_that_closed_no_longer_holds_the_push(server, source_repo) -> None:
    from middle_manager import merge_card

    srv, client = server
    task_id = _stopped_with_unpushed_commits(client, source_repo)
    conn = init_db()
    _record_delivery(conn, task_id, _PR_URL)
    merge_card.record_observation(conn, task_id, {"pr": 7, "state": "CLOSED", "ci": "pass"})

    pushed = turn_end.push_lease_branch(conn, task_id)
    task = store.get_task(conn, task_id)
    assert pushed.pushed is True and pushed.held_for_review is None
    assert _branch_sha(source_repo, task["branch"]) == pushed.sha


@pytest.mark.integration
def test_a_delivery_without_a_pull_request_does_not_hold_the_push(server, source_repo) -> None:
    """`mm deliver --no-pr` pushed a branch nobody reviews on a forge; keep rescuing it."""
    srv, client = server
    task_id = _stopped_with_unpushed_commits(client, source_repo)
    conn = init_db()
    _record_delivery(conn, task_id, None)

    verdict, pushed = turn_end.rescue_unpushed(conn, task_id, turn_end.why_stopped(conn, task_id))
    assert pushed is not None and pushed.pushed is True
    assert not _events(task_id, turn_end.PUSH_HELD_FOR_REVIEW)
    assert verdict.stopped is False


@pytest.mark.integration
def test_a_resume_with_an_open_pull_request_tells_the_worker_not_to_push(
    server, source_repo
) -> None:
    """The command rules say push; behind an open pull request that push is unreviewed."""
    srv, client = server
    task_id = _stopped_with_unpushed_commits(client, source_repo)
    conn = init_db()
    _record_delivery(conn, task_id, _PR_URL)
    branch = store.get_task(conn, task_id)["branch"]

    assert client.resume_task(task_id)["ok"]
    message = _events(task_id, "resumed")[-1]["message"]
    assert "push your branch" not in message, "the default resume must not say push"
    assert f"Do not push: `{branch}` backs open {_PR_URL}" in message

    _wait_status(client, task_id, {"worker_done", turn_end.WORKER_STOPPED})
    assert client.resume_task(task_id, "address the review")["ok"]
    message = _events(task_id, "resumed")[-1]["message"]
    assert message.startswith("address the review")
    assert f"backs open {_PR_URL}" in message, "an explicit message gets the hold too"


@pytest.mark.integration
def test_a_resume_without_a_pull_request_says_nothing_about_holding_the_push(
    server, source_repo
) -> None:
    srv, client = server
    resp = _dispatch(client, source_repo, "NODONE NOPUSH")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})

    assert client.resume_task(task_id)["ok"]
    message = _events(task_id, "resumed")[-1]["message"]
    assert "Do not push:" not in message, "no open pull request to hold the push for"
    assert "mm pushes your branch when the turn ends" in message


# --------------------------------------------------------------------------- #
# What the manager sees, and what a bare resume sends
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_run_and_task_snapshots_name_the_reason(server, source_repo, capsys) -> None:
    from middle_manager.cli import main

    srv, client = server
    resp = _dispatch(client, source_repo, "NODONE")
    task_id, run_id = resp["task_id"], resp["run_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})

    assert main(["run", str(run_id)]) == 0
    out = capsys.readouterr().out
    assert "worker_stopped" in out
    assert "no done note was ever filed" in out, "the kind alone is not actionable"

    assert main(["task", str(task_id)]) == 0
    out = capsys.readouterr().out
    assert "worker_stopped" in out
    assert "no done note was ever filed" in out
    assert "mm resume" in out


@pytest.mark.integration
def test_a_bare_resume_tells_the_worker_what_was_cut_short(server, source_repo) -> None:
    srv, client = server
    resp = _dispatch(client, source_repo, "NODONE NOPUSH")
    task_id = resp["task_id"]
    _wait_status(client, task_id, {turn_end.WORKER_STOPPED})

    assert client.resume_task(task_id)["ok"]
    resumed = _events(task_id, "resumed")[-1]
    message = resumed["message"]
    assert message, "a bare resume must not hand the worker silence"
    assert "commit(s) no remote holds" in message
    assert "foreground" in message and "background" in message
    assert "do not push: mm pushes your branch when the turn ends" in message

    # An explicit message still wins, once the resumed turn has ended: the task's
    # status stays the first turn's until the resume's runner starts, so a wait on
    # the status alone could return before the second turn began, and the second
    # resume was then refused unseen.
    _wait_for_turns_ended(task_id, 2)
    _wait_status(client, task_id, {"worker_done", turn_end.WORKER_STOPPED})
    assert client.resume_task(task_id, "do this instead")["ok"]
    assert _events(task_id, "resumed")[-1]["message"] == "do this instead"


@pytest.mark.integration
def test_a_bare_resume_sent_while_a_stopped_turn_is_still_ending_carries_what_was_cut_short(
    server, source_repo, monkeypatch
) -> None:
    """The status reads `worker_stopped`, the runner has not returned: admitted, not silent."""
    from middle_manager.supervisor.runner import RunnerGuardian

    srv, client = server
    held, go = threading.Event(), threading.Event()
    real = RunnerGuardian.ending_write

    @contextlib.contextmanager
    def ending_write(self):
        # Held once the turn's ending write has committed and the lock is given
        # back, before the runner returns; it goes on when the test says go.
        with real(self):
            yield
        if not held.is_set():
            held.set()
            assert go.wait(30), "the test never let the runner go on"

    monkeypatch.setattr(RunnerGuardian, "ending_write", ending_write)
    task_id = _dispatch(client, source_repo, "NODONE NOPUSH")["task_id"]
    try:
        assert held.wait(20)
        old = srv.supervisor._threads[task_id]
        assert client.task_status(task_id)["task"]["status"] == turn_end.WORKER_STOPPED
        assert old.is_alive()
        before = len(store.task_runners(init_db(), task_id))

        resumed = client.resume_task(task_id)

        assert resumed["ok"], resumed
        message = _events(task_id, "resumed")[-1]["message"]
        assert message and "commit(s) no remote holds" in message
        deadline = time.monotonic() + 20
        while len(store.task_runners(init_db(), task_id)) == before:
            assert time.monotonic() < deadline, "the resumed runner never registered"
            time.sleep(0.05)
        assert old.is_alive(), "the resume was admitted while the old turn was still ending"
    finally:
        go.set()
    old.join(20)
    _wait_status(client, task_id, {"worker_done", turn_end.WORKER_STOPPED})
    deadline = time.monotonic() + 20
    while store.live_runners_for_task(init_db(), task_id):
        assert time.monotonic() < deadline, "the resumed turn never ended"
        time.sleep(0.05)
    assert len(store.task_runners(init_db(), task_id)) == before + 1


def test_worker_stopped_is_a_real_lifecycle_status() -> None:
    from middle_manager.lifecycle import TASK_STATUSES, TERMINAL_STATUSES

    assert turn_end.WORKER_STOPPED in TASK_STATUSES
    assert turn_end.WORKER_STOPPED not in TERMINAL_STATUSES, "a stopped turn still needs finishing"
    assert turn_end.WORKER_STOPPED in store.ACTIONABLE_KINDS
