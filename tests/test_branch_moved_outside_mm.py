"""The gate follows the forge; blame follows the history.

Every push mm makes records the commit it put on the forge. At the end of a turn
a tip of the task's branch that mm did not record is fetched into a ref of mm's
own and gated, whoever put it there; the event says the branch moved outside mm,
and says the commits are the worker's only when its history shows it. The forge
is a local repository (``source_repo``): nothing here reaches a network.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import delivery, repos, turn_end, worker_push
from middle_manager.providers.fake import FakeProvider
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer

ME = ["-c", "user.name=T", "-c", "user.email=t@example.com"]


def _git(path, *args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=check
    )


def _rows(task_id, kind):
    return (
        init_db()
        .execute(
            "SELECT id, payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id",
            (task_id, kind),
        )
        .fetchall()
    )


def _events(task_id, kind):
    return [json.loads(r["payload"]) for r in _rows(task_id, kind)]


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


def _turns(task_id: int) -> int:
    return sum(
        len(_rows(task_id, kind))
        for kind in ("worker_done", turn_end.WORKER_STOPPED, "worker_failed", "worker_blocked")
    )


def _settle(client, task_id: int, since: int = 0) -> str:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        if status in {"worker_done", turn_end.WORKER_STOPPED, "failed", "blocked"} and (
            _turns(task_id) > since
        ):
            return status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never settled")


def _first_turn(client, source_repo, instructions=""):
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions=instructions)["task_id"]
    _settle(client, task_id)
    return task_id, store.get_task(init_db(), task_id)


def _next_turn(client, task_id, message="more") -> str:
    before = _turns(task_id)
    assert client.resume_task(task_id, message)["ok"]
    return _settle(client, task_id, since=before)


def _commit(worktree, name, text="x\n", message="by the worker") -> str:
    Path(worktree, name).write_text(text)
    _git(worktree, "add", "-f", name)
    _git(worktree, *ME, "commit", "-q", "-m", message)
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


def _bypass(worktree, source_repo, refspec) -> None:
    """What a worker's deliberate way around its git's refusal does, by hand."""
    _git(worktree, "-c", f"remote.origin.pushurl={source_repo}", "push", "-q", "origin", refspec)


def _forge_tip(source_repo, branch) -> str:
    return _git(source_repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()


def _end_of_turn(task_id):
    conn = init_db()
    checked = worker_push.check(conn, task_id)
    verdict = turn_end.StopVerdict(phase="done", expected_phase="done")
    judged, _pushed = turn_end.rescue_unpushed(conn, task_id, verdict, gated=checked is not None)
    return checked, judged


# ---- the gate follows the forge ------------------------------------------- #


def test_a_secret_the_worktree_never_stood_on_is_gated_and_reported(server, source_repo):
    """A commit built with commit-tree and pushed: not in HEAD's history, gated all the same."""
    from middle_manager import board

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    blob = subprocess.run(
        ["git", "-C", worktree, "hash-object", "-w", "--stdin"],
        input="TOKEN=abc\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "-C", worktree, "mktree"],
        input=_git(worktree, "ls-tree", "HEAD").stdout + f"100644 blob {blob}\t.env\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    leaked = _git(worktree, *ME, "commit-tree", tree, "-p", "HEAD", "-m", "leak").stdout.strip()
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/{branch}")

    checked, judged = _end_of_turn(task_id)

    assert checked is not None and checked.tip == leaked and checked.stops_turn
    assert not checked.in_history and not checked.by_worker
    assert worker_push.notice(init_db(), task_id) is None, "and it is not blamed on the worker"
    [moved] = _events(task_id, worker_push.BRANCH_MOVED)
    assert moved["gate"] == "refused" and moved["todo_id"]
    assert "already on the forge" in checked.line and "not in this worker's history" in checked.line
    assert any(t["id"] == moved["todo_id"] for t in board.open_todos())
    # The runner stops the turn on the check's result; the forge's tip is not gated again.
    assert not judged.reasons
    assert not _events(task_id, worker_push.WORKER_PUSHED)


def test_nothing_left_to_push_gates_the_forges_tip_not_head(server, source_repo, tmp_path):
    """A second clone pushed .env: the worktree has nothing to push, the forge holds the secret."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    branch = task["branch"]
    clone = tmp_path / "second-clone"
    subprocess.run(
        ["git", "clone", "-q", "--branch", branch, source_repo, str(clone)],
        check=True,
        capture_output=True,
    )
    leaked = _commit(clone, ".env", "TOKEN=abc\n")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    assert worker_push._present(task["worktree_path"], leaked) is False

    verdict = turn_end.StopVerdict(phase="done", expected_phase="done")
    judged, _pushed = turn_end.rescue_unpushed(init_db(), task_id, verdict, gated=False)

    assert judged.stopped and any(
        "nothing was left to push" in r and ".env" in r for r in judged.reasons
    ), judged.reasons


def test_a_gated_tip_is_recorded_and_not_gated_twice(server, source_repo, monkeypatch):
    from middle_manager import file_gate

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    pushed = _commit(task["worktree_path"], "one.txt")
    _bypass(task["worktree_path"], source_repo, f"{pushed}:refs/heads/{task['branch']}")
    gated = []
    real = file_gate.check_task_push
    monkeypatch.setattr(
        file_gate, "check_task_push", lambda *a, **k: gated.append(k.get("head")) or real(*a, **k)
    )
    assert worker_push.check(init_db(), task_id).tip == pushed
    assert worker_push.check(init_db(), task_id) is None
    assert gated == [pushed]
    ref = _git(task["worktree_path"], "rev-parse", f"refs/mm/forge/task-{task_id}").stdout.strip()
    assert ref == pushed, "fetched into a ref of mm's own"


# ---- blame follows the history -------------------------------------------- #


def test_a_persons_push_the_worker_pulled_is_not_blamed_on_the_worker(
    server, source_repo, tmp_path
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    person = tmp_path / "a-person"
    subprocess.run(
        ["git", "clone", "-q", "--branch", branch, source_repo, str(person)],
        check=True,
        capture_output=True,
    )
    fix = _commit(person, "fix.txt", message="a person's fix")
    _git(person, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    _git(worktree, "fetch", "-q", "origin", branch)
    _git(worktree, "merge", "-q", "--ff-only", "FETCH_HEAD")

    checked = worker_push.check(init_db(), task_id)

    assert checked is not None and checked.tip == fix
    assert checked.in_history and not checked.by_worker
    assert "fetched from the forge after someone else pushed them" in checked.line
    assert "worker pushed" not in checked.line
    assert not _events(task_id, worker_push.WORKER_PUSHED)
    assert [e["tip"] for e in _events(task_id, worker_push.BRANCH_MOVED)] == [fix]


def test_the_workers_own_commit_it_pushed_is_its_own(server, source_repo):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    mine = _commit(task["worktree_path"], "mine.txt")
    _bypass(task["worktree_path"], source_repo, f"{mine}:refs/heads/{task['branch']}")
    _git(task["worktree_path"], "fetch", "-q", "origin", task["branch"])  # and fetched it back

    noticed = worker_push.notice(init_db(), task_id)

    assert noticed is not None and noticed.by_worker and noticed.tip == mine
    assert "the commits are in this worker's history" in noticed.line


# ---- every push mm makes is recorded when the forge takes it --------------- #


def test_a_delivery_push_is_recorded_before_its_pull_request_fails(
    server, source_repo, monkeypatch, tmp_path
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    failing = tmp_path / "gh"
    failing.write_text("#!/bin/sh\necho 'GraphQL: was submitted too quickly' >&2\nexit 1\n")
    failing.chmod(0o755)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    monkeypatch.setattr(delivery, "_pr_tool", lambda: str(failing))
    with pytest.raises(delivery.DeliveryError):
        delivery.deliver(task_id, open_pr=True)
    head = _git(task["worktree_path"], "rev-parse", "HEAD").stdout.strip()
    assert _forge_tip(source_repo, task["branch"]) == head
    [recorded] = _events(task_id, worker_push.FORGE_TIP_RECORDED)
    assert recorded["tip"] == head and recorded["by"] == "mm deliver"
    assert not _events(task_id, "delivered")

    _next_turn(client, task_id)

    assert not _events(task_id, worker_push.WORKER_PUSHED)
    assert not _events(task_id, worker_push.BRANCH_MOVED)


# ---- a failed read is owed, and paid before mm's next push ---------------- #


def test_a_failed_forge_read_is_made_before_mms_own_push(server, source_repo, monkeypatch):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    first = _commit(worktree, "one.txt")
    _commit(worktree, "two.txt")
    _bypass(worktree, source_repo, f"{first}:refs/heads/{branch}")
    real, calls = turn_end._remote_tip, []

    def flaky(*args, **kwargs):
        calls.append(args)
        return None if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(turn_end, "_remote_tip", flaky)

    assert worker_push.check(init_db(), task_id) is None
    assert worker_push.owed(init_db(), task_id)
    [owed] = _events(task_id, worker_push.FORGE_CHECK_OWED)
    assert "mm compares before its next push" in owed["summary"]

    pushed = turn_end.push_lease_branch(init_db(), task_id)

    assert pushed.pushed
    assert [e["tip"] for e in _events(task_id, worker_push.WORKER_PUSHED)] == [first]
    assert not worker_push.owed(init_db(), task_id)
    _next_turn(client, task_id)
    assert len(_events(task_id, worker_push.WORKER_PUSHED)) == 1


def test_an_owed_check_that_finds_nothing_says_so_once(server, source_repo, monkeypatch):
    _srv, client = server
    task_id, _task = _first_turn(client, source_repo)
    real = turn_end._remote_tip
    monkeypatch.setattr(turn_end, "_remote_tip", lambda *a, **k: None)
    worker_push.check(init_db(), task_id)
    monkeypatch.setattr(turn_end, "_remote_tip", real)
    assert worker_push.owed(init_db(), task_id)
    assert worker_push.check(init_db(), task_id) is None
    assert not worker_push.owed(init_db(), task_id)
    assert len(_events(task_id, worker_push.FORGE_CHECK_DONE)) == 1
    worker_push.check(init_db(), task_id)
    assert len(_events(task_id, worker_push.FORGE_CHECK_DONE)) == 1


# ---- a superseded turn, and a resume's sync --------------------------------- #


def test_a_superseded_turn_is_checked_too(server, source_repo, monkeypatch):
    """A steer retires the turn; what it did on the forge is read before the next turn starts."""
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    assert client.resume_task(task_id, "HOLD:30")["ok"]
    deadline = time.monotonic() + 20
    while not store.live_runners_for_task(init_db(), task_id):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    mine = _commit(task["worktree_path"], "mine.txt")
    _bypass(task["worktree_path"], source_repo, f"{mine}:refs/heads/{task['branch']}")

    client.steer_task(task_id, "do it the other way")
    deadline = time.monotonic() + 20
    while not _rows(task_id, worker_push.WORKER_PUSHED):
        assert time.monotonic() < deadline, "the superseded turn's push was never read"
        time.sleep(0.05)

    [reported] = _rows(task_id, worker_push.WORKER_PUSHED)
    superseded = _rows(task_id, "runner_superseded")
    assert superseded and json.loads(reported["payload"])["tip"] == mine
    resumed = [r for r in _rows(task_id, "resumed") if r["id"] > superseded[0]["id"]]
    assert not resumed or reported["id"] < resumed[0]["id"], "read by the retired turn itself"


def test_a_resume_never_records_a_tip_the_worker_reset_away_as_a_cascade(server, source_repo):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    mine = _commit(worktree, "mine.txt")
    _bypass(worktree, source_repo, f"{mine}:refs/heads/{branch}")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    _next_turn(client, task_id)

    [reported] = _rows(task_id, worker_push.WORKER_PUSHED)
    assert json.loads(reported["payload"])["tip"] == mine
    cascaded = _rows(task_id, "worktree_cascaded")
    assert cascaded and reported["id"] < cascaded[0]["id"], "checked before the move"
