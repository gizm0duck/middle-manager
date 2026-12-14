"""A steer for one task is delivered at once while another task's resume waits.

Steer delivery held one lock for every task. A pending continuation's resume holds
it while it takes a lease, runs the lease tool and fetches, so a steer for any
other task waited behind that resume, possibly for minutes. The lock is now one
per task: two deliveries of the same task's queue still never both read it before
either launch names what it carried, and deliveries for different tasks never
wait on each other.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from middle_manager import process_group, repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.state import init_db, store
from middle_manager.supervisor.core import Supervisor

pytestmark = pytest.mark.integration

STAND_IN_SECONDS = 5


def _wait_for(predicate, timeout: float = 20.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def _events(task_id: int, kind: str) -> list[dict]:
    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id",
            (task_id, kind),
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


@pytest.fixture
def team(mm_home, source_repo):
    save_config(
        MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 4))
    )
    added = repos.add_repo(source_repo)
    sup = Supervisor()
    yield sup, added
    sup.shutdown()
    process_group.reopen()


def _finished_task(sup: Supervisor, repo: str, title: str = "work") -> int:
    task_id = sup.dispatch_task(repo=repo, title=title, provider="fake")["task_id"]
    _wait_for(
        lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive(),
        what="the first turn to end",
    )
    return task_id


def _queue(task_id: int, message: str) -> int:
    conn = init_db()
    run_id = store.get_task(conn, task_id)["run_id"]
    return store.append_event(
        conn,
        kind="steer",
        payload={"task_id": task_id, "mode": "checkpoint_pending", "message": message},
        run_id=run_id,
        task_id=task_id,
    )


def _settled(sup: Supervisor, *task_ids: int) -> bool:
    for task_id in task_ids:
        thread = sup._threads.get(task_id)
        if thread is not None and thread.is_alive():
            return False
        if store.live_runners_for_task(init_db(), task_id):
            return False
    return not any(t.is_alive() for t in list(sup._side_threads))


@pytest.mark.serial
def test_a_steer_for_one_task_is_delivered_while_another_tasks_resume_waits(
    team, gates, tmp_path: Path
):
    """(i) A stand-in lease waits inside task A's resume; B's steer launches at once."""
    sup, added = team
    # Task A: its turn ended with a steer that a full pool refused, still pending.
    task_a = _finished_task(sup, added.name, "a")
    steer_a = _queue(task_a, "for a")
    conn = init_db()
    store.append_event(
        conn,
        kind="continuation_deferred",
        payload={
            "task_id": task_a,
            "kind": "steer",
            "reason": "worker capacity is full",
            "reason_code": "capacity",
            "steer_events": [steer_a],
        },
        run_id=store.get_task(conn, task_a)["run_id"],
        task_id=task_a,
    )
    # Task B: mid-turn, with a steer queued for the turn's end.
    task_b = sup.dispatch_task(
        repo=added.name, title="b", instructions=gates.hold("b-turn"), provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(store.live_runners_for_task(init_db(), task_b)), what="B's turn")
    queued = sup.steer_task(task_b, "for b")
    assert queued["mode"] == "checkpoint_pending", queued

    # A's resume waits in a stand-in lease: a real shell sleep, through process_group.
    entered = threading.Event()
    pid_file = tmp_path / "stand-in.pid"
    real_ensure = sup._ensure_worktree

    def ensure_worktree(conn, task):
        if int(task["id"]) == task_a:
            entered.set()
            process_group.run(
                ["sh", "-c", f"echo $$ > {pid_file}; exec sleep {STAND_IN_SECONDS}"],
                timeout=60,
            )
        return real_ensure(conn, task)

    sup._ensure_worktree = ensure_worktree
    # B's turn-end delivery, timed from its start to its launch.
    real_apply = sup._apply_pending_steer
    b_took: list[float] = []

    def apply(spec):
        started = time.monotonic()
        try:
            return real_apply(spec)
        finally:
            if spec.task_id == task_b:
                b_took.append(time.monotonic() - started)

    sup._apply_pending_steer = apply

    retrying = threading.Thread(target=sup.retry_deferred_continuations, name="maintenance")
    retrying.start()
    try:
        _wait_for(entered.is_set, what="A's resume to reach the stand-in lease")
        _wait_for(lambda: pid_file.exists() and pid_file.read_text().strip(), what="the stand-in")
        assert task_a in sup._steer_locks, "A's delivery holds its own lock"

        gates.release("b-turn")
        _wait_for(lambda: bool(b_took), timeout=STAND_IN_SECONDS * 3, what="B's delivery")
        assert b_took[0] < 1.0, f"B's steer took {b_took[0]:.3f}s while A waited"
        [resumed_b] = _events(task_b, "resumed")
        assert resumed_b["message"] == "for b"
        assert resumed_b["steer_events"] == [queued["steer_event"]]
        assert len(_events(task_b, "steer_applied")) == 1
        assert retrying.is_alive(), "A's resume was still waiting"
        assert _events(task_a, "resumed") == []
    finally:
        retrying.join(60)
    assert not retrying.is_alive()
    [resumed_a] = _events(task_a, "resumed")
    assert resumed_a["message"] == "for a" and resumed_a["steer_events"] == [steer_a]
    _wait_for(lambda: _settled(sup, task_a, task_b), timeout=60, what="both tasks to settle")
    assert sup._steer_locks == {}, "a task with no delivery in flight holds no lock"


def test_two_deliveries_of_one_tasks_queue_make_one_launch_carrying_every_message(team, gates):
    """(ii) The second delivery waits for the first's launch, then finds nothing left."""
    sup, added = team
    task_id = _finished_task(sup, added.name)
    first = _queue(task_id, "FIRST")
    second = _queue(task_id, "SECOND")
    run_id = store.get_task(init_db(), task_id)["run_id"]

    inside, go = threading.Event(), threading.Event()
    real_resume = sup.resume_task
    launches: list[str] = []

    def resume_task(task_id_, message=None, **kwargs):
        launches.append(message)
        if len(launches) == 1:
            inside.set()
            assert go.wait(30), "the test never let the launch go on"
        return real_resume(task_id_, message, **kwargs)

    sup.resume_task = resume_task
    outcomes: dict[str, object] = {}

    def deliver(name: str) -> None:
        outcomes[name] = sup._deliver_pending_steers(init_db(), task_id, run_id)

    one = threading.Thread(target=deliver, args=("one",))
    one.start()
    try:
        _wait_for(inside.is_set, what="the first delivery to reach its launch")
        two = threading.Thread(target=deliver, args=("two",))
        two.start()
        _wait_for(
            lambda: sup._steer_locks[task_id].users == 2,
            what="the second delivery to wait on the task's lock",
        )
        assert two.is_alive()
    finally:
        go.set()
    one.join(30)
    two.join(30)

    assert len(launches) == 1, launches
    assert outcomes["one"]["steer_events"] == [first, second]
    assert outcomes["two"] is None
    [resumed] = _events(task_id, "resumed")
    assert resumed["steer_events"] == [first, second]
    assert "FIRST" in resumed["message"] and "SECOND" in resumed["message"]
    assert len(_events(task_id, "steer_applied")) == 1
    assert _events(task_id, "continuation_deferred") == []
    assert sup._pending_checkpoint_steers(init_db(), task_id) == []
    _wait_for(lambda: _settled(sup, task_id), timeout=60, what="the task to settle")
    assert sup._steer_locks == {}
