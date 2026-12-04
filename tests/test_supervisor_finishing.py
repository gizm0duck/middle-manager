"""The supervisor finishes what it started: reconcile, dead leases, stopping, steering.

- reconcile must not call a runner "vanished" while this supervisor's own thread
  is still committing and pushing its turn;
- a worker that failed on its first instant gives its lease back, also on a
  stacked or reused slot and after a supervisor restart;
- stopping the supervisor records every interrupted turn, and kills a worker
  that ignores the interrupt rather than leaving it holding a slot;
- an interrupt-steer whose worker ignores the interrupt kills it and resumes.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time

import pytest

from middle_manager import repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.providers.fake import FakeProvider
from middle_manager.state import init_db, store
from middle_manager.supervisor.core import Supervisor


def _wait_for(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("timed out waiting")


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


def _live(task_id: int) -> bool:
    return bool(store.live_runners_for_task(init_db(), task_id))


def _active_lease(task_id: int):
    return (
        init_db()
        .execute("SELECT * FROM leases WHERE task_id = ? AND status = 'active'", (task_id,))
        .fetchone()
    )


@pytest.fixture
def team(mm_home, source_repo):
    save_config(
        MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 4))
    )
    added = repos.add_repo(source_repo)
    return Supervisor(), added


# --------------------------------------------------------------------------- #
# Reconcile and a runner that is still finishing
# --------------------------------------------------------------------------- #


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _running_row(task_id: int, runner_id: str) -> None:
    conn = init_db()
    store.register_runner(conn, runner_id=runner_id, task_id=task_id, provider="fake")
    store.update_runner(conn, runner_id, pid=_dead_pid(), status="running")


def _task(status: str = "in_progress") -> int:
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="finishing")
    store.set_task_status(conn, task_id, status)
    return task_id


def test_reconcile_leaves_a_runner_this_supervisor_is_still_finishing(mm_home):
    """The worker exited; the runner thread is committing and pushing. Not vanished."""
    sup = Supervisor()
    task_id = _task()
    _running_row(task_id, "r-finishing")

    class Holding:
        runner_id = "r-finishing"

    release = threading.Event()
    thread = threading.Thread(target=release.wait, daemon=True)
    thread.start()
    sup._runners[task_id] = Holding()
    sup._threads[task_id] = thread
    try:
        found = sup.reconcile()["reconciled"]
    finally:
        release.set()

    assert found == []
    assert _status(task_id) == "in_progress"
    assert not _events(task_id, "error")
    assert store.get_runner(init_db(), "r-finishing")["status"] == "running"


def test_reconcile_still_marks_a_runner_nobody_holds(mm_home):
    sup = Supervisor()
    task_id = _task()
    _running_row(task_id, "r-vanished")

    found = sup.reconcile()["reconciled"]

    assert [f["runner"] for f in found] == ["r-vanished"]
    assert _status(task_id) == "needs_recovery"


# --------------------------------------------------------------------------- #
# A worker that failed on its first instant gives its lease back
# --------------------------------------------------------------------------- #


def test_an_instant_failure_on_a_stacked_slot_gives_its_lease_back(team):
    """The pristine check compares with where the work started, not where the slot was cut."""
    sup, added = team
    parent = sup.dispatch_task(repo=added.name, title="parent", provider="fake")["task_id"]
    _wait_for(lambda: _status(parent) == "worker_done")

    child = sup.dispatch_task(
        repo=added.name, title="child", instructions="FAIL", provider="fake", stack_on=parent
    )["task_id"]
    _wait_for(lambda: _status(child) == "failed")

    _wait_for(lambda: _active_lease(child) is None, timeout=5)
    assert _events(child, "lease_released")[-1]["reason"] == "failed, pristine"


def test_an_instant_failure_gives_its_lease_back_after_a_restart(team, monkeypatch):
    sup, added = team
    # The supervisor that ran the worker went away before it could hand the lease back.
    monkeypatch.setattr(sup, "_release_lease_if_pristine", lambda task_id: None)
    task_id = sup.dispatch_task(
        repo=added.name, title="doomed", instructions="FAIL", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "failed")
    _wait_for(lambda: not _live(task_id))
    assert _active_lease(task_id) is not None

    Supervisor()._release_lease_if_pristine(task_id)

    assert _active_lease(task_id) is None
    assert _events(task_id, "lease_released")[-1]["reason"] == "failed, pristine"


def test_a_failure_that_left_work_behind_keeps_its_lease_after_a_restart(team, monkeypatch):
    sup, added = team
    monkeypatch.setattr(sup, "_release_lease_if_pristine", lambda task_id: None)
    task_id = sup.dispatch_task(
        repo=added.name, title="half done", instructions="DIRTY_FAIL", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "failed")
    _wait_for(lambda: not _live(task_id))

    Supervisor()._release_lease_if_pristine(task_id)

    assert _active_lease(task_id) is not None


# --------------------------------------------------------------------------- #
# Stopping the supervisor records every interrupted turn
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ignores_interrupt", [False, True])
def test_stopping_the_supervisor_records_each_interrupted_turn(
    team, monkeypatch, ignores_interrupt
):
    sup, added = team
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 1.0)
    if ignores_interrupt:
        # Signal 0 delivers nothing: a worker that ignores the interrupt.
        monkeypatch.setattr(FakeProvider, "interrupt_signal", lambda self: 0, raising=False)
    task_id = sup.dispatch_task(
        repo=added.name, title="long turn", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))

    started = time.monotonic()
    drained = sup.shutdown()

    assert time.monotonic() - started < 10
    assert drained == {"interrupted": 1, "killed": int(ignores_interrupt), "unfinished": 0}
    assert _status(task_id) == "worker_stopped"
    [stopped] = _events(task_id, "worker_stopped")
    assert "supervisor was stopped" in stopped["summary"]
    assert not _live(task_id)
    assert not _events(task_id, "error")


# --------------------------------------------------------------------------- #
# An interrupt-steer whose worker ignores the interrupt
# --------------------------------------------------------------------------- #


def test_an_interrupt_steer_kills_a_worker_that_ignores_it_and_resumes(team, monkeypatch):
    sup, added = team
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    monkeypatch.setattr(FakeProvider, "interrupt_signal", lambda self: 0, raising=False)
    monkeypatch.setattr(sup, "INTERRUPT_DRAIN_SECONDS", 0.5)
    task_id = sup.dispatch_task(
        repo=added.name, title="stubborn", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))

    resp = sup.steer_task(task_id, "turn left")
    assert resp["mode"] == "interrupt_resume"

    _wait_for(lambda: bool(_events(task_id, "resumed")), timeout=10)
    assert _events(task_id, "resumed")[-1]["message"] == "turn left"
    assert not _events(task_id, "continuation_deferred")


# --------------------------------------------------------------------------- #
# A supervisor thread that dies says so
# --------------------------------------------------------------------------- #


def test_a_runner_thread_that_dies_after_its_turn_records_why(team, monkeypatch):
    """A queued steer lost to a crashed thread used to leave no trace at all."""
    sup, added = team

    def boom(spec):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(sup, "_apply_pending_steer", boom)
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]

    _wait_for(lambda: any(e.get("thread") for e in _events(task_id, "error")))
    [died] = [e for e in _events(task_id, "error") if e.get("thread")]
    assert died["thread"] == f"task-{task_id}-runner"
    assert "database is locked" in died["summary"]


def test_a_thread_failing_the_same_way_every_tick_is_recorded_once(mm_home):
    from middle_manager.supervisor import core

    def tick():
        raise ValueError("plans table is unreadable")

    for _ in range(3):
        thread = core.guarded_thread("plan-tick-test", tick)
        thread.start()
        thread.join(timeout=5)

    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE kind = 'error' AND payload LIKE '%plan-tick-test%'"
        )
        .fetchall()
    )
    assert len(rows) == 1
    assert "plans table is unreadable" in json.loads(rows[0]["payload"])["summary"]
