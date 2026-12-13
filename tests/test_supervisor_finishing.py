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

from middle_manager import process_group, repos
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


@pytest.mark.integration
def test_reconcile_leaves_a_runner_this_supervisor_is_still_finishing(mm_home):
    """The worker exited; the runner thread is committing and pushing. Not vanished."""
    sup = Supervisor()
    task_id = _task()
    _running_row(task_id, "r-finishing")

    class Holding:
        runner_id = "r-finishing"
        exited_at = time.monotonic()  # the worker exited a moment ago

        def is_running(self):
            return False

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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
def test_a_pristine_failure_keeps_its_worktree_for_a_resume_already_admitted(team, monkeypatch):
    """`mm answer` admitted as the failed turn ended: its worktree was removed under it."""
    sup, added = team
    with monkeypatch.context() as m:
        m.setattr(sup, "_release_lease_if_pristine", lambda task_id: None)
        task_id = sup.dispatch_task(
            repo=added.name, title="doomed", instructions="FAIL", provider="fake"
        )["task_id"]
        _wait_for(lambda: _status(task_id) == "failed" and not _live(task_id))
        _wait_for(lambda: not any(t.is_alive() for t in list(sup._threads.values())))
    worktree = store.get_task(init_db(), task_id)["worktree_path"]

    resume = sup._admit(init_db(), limit=4, task_id=task_id)  # a resume, mid-launch
    try:
        sup._release_lease_if_pristine(task_id)  # the failed turn's own tail, late
    finally:
        sup._release(resume)

    from pathlib import Path

    assert Path(worktree).is_dir()
    assert _active_lease(task_id) is not None


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
@pytest.mark.parametrize("ignores_interrupt", [False, True])
def test_stopping_the_supervisor_records_each_interrupted_turn(
    team, monkeypatch, ignores_interrupt
):
    sup, added = team
    # A worker that obeys is waited for as long as it takes; one that ignores is not.
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 1.0 if ignores_interrupt else 15.0)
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
    assert drained == {
        "interrupted": [task_id],
        "killed": [task_id] if ignores_interrupt else [],
        "unfinished": [],
        "launching": [],
    }
    assert _status(task_id) == "worker_stopped"
    [stopped] = _events(task_id, "worker_stopped")
    assert "supervisor was stopped" in stopped["summary"]
    assert not _live(task_id)
    assert not _events(task_id, "error")


# --------------------------------------------------------------------------- #
# An interrupt-steer whose worker ignores the interrupt
# --------------------------------------------------------------------------- #


@pytest.mark.integration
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


@pytest.mark.integration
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


# --------------------------------------------------------------------------- #
# Batch 14: stopping starts nothing, signals only proven workers, bounds the skip
# --------------------------------------------------------------------------- #


def _kill_leftovers(task_id: int) -> None:
    """Kill fake workers this test started, by their own recorded identity."""
    import os
    import signal

    from middle_manager.supervisor import procs

    for row in store.task_runners(init_db(), task_id):
        if procs.row_identity(row) == procs.WORKER:
            os.killpg(row["pid"], signal.SIGKILL)


@pytest.mark.integration
def test_stopping_with_a_queued_steer_starts_no_new_worker(team, monkeypatch):
    """The end of the interrupted turn used to resume the task during the shutdown."""
    sup, added = team
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 15.0)
    task_id = sup.dispatch_task(
        repo=added.name, title="long turn", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))
    assert sup.steer_task(task_id, "HOLD:30 also this")["mode"] == "checkpoint_pending"

    try:
        drained = sup.shutdown()

        assert drained == {
            "interrupted": [task_id],
            "killed": [],
            "unfinished": [],
            "launching": [],
        }
        assert _events(task_id, "resumed") == []
        assert not _live(task_id)
        assert _status(task_id) == "worker_stopped"
        # The steer is still queued, and says why, for the next supervisor to deliver.
        [deferred] = _events(task_id, "continuation_deferred")
        assert deferred["reason_code"] == "stopping"
        assert sup._pending_checkpoint_steers(init_db(), task_id) != []
    finally:
        _kill_leftovers(task_id)

    # The next supervisor delivers it on its first retry.
    after = Supervisor()
    assert [c["task_id"] for c in after.retry_deferred_continuations()] == [task_id]
    _wait_for(lambda: bool(_events(task_id, "resumed")))
    assert _events(task_id, "resumed")[-1]["message"] == "HOLD:30 also this"
    after.STOP_DRAIN_SECONDS = 0.0
    after.shutdown()


@pytest.mark.integration
def test_a_stopping_supervisor_refuses_every_launch(team):
    sup, added = team
    done = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: _status(done) == "worker_done" and sup._active_executions() == [])
    sup.shutdown()

    from middle_manager.supervisor.core import SupervisorError

    with pytest.raises(SupervisorError, match="stopping"):
        sup.dispatch_task(repo=added.name, title="another", provider="fake")
    with pytest.raises(SupervisorError, match="stopping"):
        sup.resume_task(done, "more")
    assert sup.retry_deferred_continuations() == []


@pytest.mark.integration
@pytest.mark.parametrize("status", ["failed", "worker_stopped", "needs_recovery"])
def test_stopping_the_supervisor_removes_no_worktree(team, monkeypatch, status):
    """A stop leaves every worktree a task can still be resumed or inspected in."""
    sup, added = team
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 1.0)
    # A turn in flight that leaves its worktree untouched: the one a failed turn
    # would hand back as pristine.
    task_id = sup.dispatch_task(
        repo=added.name, title="ends in the stop", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))
    worktree = store.get_task(init_db(), task_id)["worktree_path"]

    sup.shutdown()
    # Whatever status the task is left in, the end of a turn during the stop
    # removes nothing; this is the call that would.
    store.set_task_status(init_db(), task_id, status)
    sup._release_lease_if_pristine(task_id)

    from pathlib import Path

    assert Path(worktree).is_dir()
    assert _active_lease(task_id) is not None


@pytest.mark.integration
def test_an_unreadable_worktree_is_not_pristine(team, monkeypatch):
    """A corrupt index over an uncommitted file used to lose the file with the lease."""
    import os
    from pathlib import Path

    sup, added = team
    monkeypatch.setattr(sup, "_release_lease_if_pristine", lambda task_id: None)
    task_id = sup.dispatch_task(repo=added.name, title="half done", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    store.set_task_status(init_db(), task_id, "failed")
    worktree = store.get_task(init_db(), task_id)["worktree_path"]
    (Path(worktree) / "uncommitted.txt").write_text("work in progress\n")
    gitdir = subprocess.run(
        ["git", "-C", worktree, "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    Path(os.path.join(gitdir, "index")).write_bytes(b"garbage")

    Supervisor()._release_lease_if_pristine(task_id)

    assert (Path(worktree) / "uncommitted.txt").exists()
    assert _active_lease(task_id) is not None
    assert any("not known to be clean" in e["summary"] for e in _events(task_id, "error"))


def _stranger(ignore_int: bool = False) -> subprocess.Popen:
    """A process that leads its own group and is no mm worker."""
    code = "import signal, time\n"
    if ignore_int:
        code += "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    code += "time.sleep(120)\n"
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()
    time.sleep(0.3)
    return proc


def _leftover_row(task_id: int, pid: int, *, started: str | None) -> None:
    """The row a supervisor crash leaves: in_progress, a `running` row with a pid."""
    conn = init_db()
    store.register_runner(conn, runner_id="r-left-over", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-left-over", pid=pid, pid_started=started, status="running")
    store.set_task_status(conn, task_id, "in_progress")


@pytest.mark.integration
def test_a_steer_after_a_restart_never_signals_a_process_it_cannot_prove(team, monkeypatch):
    sup, added = team
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    task_id = sup.dispatch_task(repo=added.name, title="earlier turn", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    stranger = _stranger()
    try:
        # The pid is now some other process: the start time the row kept is not its.
        _leftover_row(task_id, stranger.pid, started="Thu Jan  1 00:00:00 1970")

        after_restart = Supervisor()
        resp = after_restart.steer_task(task_id, "turn left")

        assert str(stranger.pid) in resp["note"]
        assert stranger.poll() is None  # never signalled
        row = store.get_runner(init_db(), "r-left-over")
        assert row["status"] == "superseded" and row["result_recorded"]
        assert any("nothing was signalled" in e["summary"] for e in _events(task_id, "error"))
        # The closed row holds nothing: the resume carrying the steer launches.
        _wait_for(lambda: bool(_events(task_id, "resumed")))
        assert _events(task_id, "resumed")[-1]["message"] == "turn left"
    finally:
        stranger.kill()


@pytest.mark.integration
def test_a_steer_after_a_restart_interrupts_its_proven_worker_and_resumes(team, monkeypatch):
    from middle_manager.supervisor import procs

    sup, added = team
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    task_id = sup.dispatch_task(repo=added.name, title="earlier turn", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    worker = _stranger()  # stands in for a worker that outlived its supervisor
    try:
        _leftover_row(task_id, worker.pid, started=procs.process_started(worker.pid))

        Supervisor().steer_task(task_id, "turn left")

        _wait_for(lambda: worker.poll() is not None)  # interrupted: it was proven
        _wait_for(lambda: bool(_events(task_id, "resumed")))
        row = store.get_runner(init_db(), "r-left-over")
        assert row["status"] == "superseded"
        assert not _events(task_id, "continuation_deferred")
    finally:
        worker.kill()


@pytest.mark.integration
def test_a_stop_after_a_restart_never_signals_a_process_it_cannot_prove(team):
    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="earlier turn", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    stranger = _stranger()
    try:
        # Both start times read, and they differ: provably not the worker.
        _leftover_row(task_id, stranger.pid, started="Thu Jan  1 00:00:00 1970")

        result = Supervisor().stop_task(task_id, reason="closing")

        assert stranger.poll() is None
        assert result["was_running"] is False
        assert not _live(task_id)
    finally:
        stranger.kill()


# --------------------------------------------------------------------------- #
# A live process that cannot be proven is neither signalled nor run beside
# --------------------------------------------------------------------------- #


def _unproven_worker(team):
    """A task whose row names a live process and kept no start time (a row from
    before start times were kept, at the first restart after the update)."""
    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="earlier turn", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    process = _stranger()
    _leftover_row(task_id, process.pid, started=None)
    return task_id, process


@pytest.mark.integration
def test_a_stop_keeps_a_live_process_it_cannot_prove_and_says_how_to_check(team):
    from middle_manager import lifecycle

    task_id, process = _unproven_worker(team)
    try:
        result = Supervisor().stop_task(task_id, reason="closing")

        assert process.poll() is None  # never signalled
        assert result["stopped"] is False
        assert result["unproven_pids"] == [process.pid]
        assert f"ps -p {process.pid}" in result["note"]
        assert f"--not-the-worker {process.pid}" in result["note"]
        assert store.get_runner(init_db(), "r-left-over")["status"] == "running"  # kept
        with pytest.raises(lifecycle.LifecycleError, match=f"pid {process.pid}"):
            lifecycle._stop_live_worker(init_db(), task_id, "closing")
    finally:
        process.kill()


@pytest.mark.integration
def test_a_person_who_checked_the_pid_gets_through_and_it_is_recorded(team):
    task_id, process = _unproven_worker(team)
    try:
        with pytest.raises(Exception, match="nothing was changed"):
            Supervisor().stop_task(task_id, reason="closing", not_the_worker=process.pid + 1)
        result = Supervisor().stop_task(task_id, reason="closing", not_the_worker=process.pid)

        assert result["stopped"] is True
        assert process.poll() is None  # cleared, still never signalled
        assert store.get_runner(init_db(), "r-left-over")["status"] == "superseded"
        [cleared] = _events(task_id, "unproven_worker_cleared")
        assert cleared["pid"] == process.pid and cleared["command"] == "close"
    finally:
        process.kill()


@pytest.mark.integration
def test_a_resume_beside_a_live_process_it_cannot_prove_is_refused(team):
    from middle_manager.supervisor.core import LaunchRefused

    task_id, process = _unproven_worker(team)
    try:
        with pytest.raises(LaunchRefused, match=f"ps -p {process.pid}") as refused:
            Supervisor().resume_task(task_id, "more")
        assert refused.value.code == "unproven"
        assert not _events(task_id, "resumed")
    finally:
        process.kill()


@pytest.mark.integration
def test_mm_health_lists_a_live_process_it_cannot_prove(team):
    from middle_manager import health

    task_id, process = _unproven_worker(team)
    try:
        [entry] = health.unproven_workers()
        assert entry["task_id"] == task_id and entry["pid"] == process.pid
        assert f"ps -p {process.pid}" in health.describe_unproven_worker(entry)
    finally:
        process.kill()


@pytest.mark.integration
def test_a_real_worker_with_no_start_time_is_not_run_beside_after_a_restart(team, monkeypatch):
    """A live worker whose row kept no start time, steered by the next supervisor."""
    sup, added = team
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    task_id = sup.dispatch_task(
        repo=added.name, title="outlives", instructions="HOLD:25", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))
    [row] = store.live_runners_for_task(init_db(), task_id)
    store.update_runner(init_db(), row["id"], pid_started=None)
    try:
        resp = Supervisor().steer_task(task_id, "turn left")

        assert resp["mode"] == "checkpoint_pending"
        assert f"ps -p {row['pid']}" in resp["note"]
        time.sleep(0.5)
        assert not _events(task_id, "resumed")  # nothing runs beside it
        assert [r["id"] for r in store.live_runners_for_task(init_db(), task_id)] == [row["id"]]
        assert _worker_alive(row["pid"])  # not interrupted
    finally:
        sup._runners[task_id].kill()


def _worker_alive(pid: int) -> bool:
    from middle_manager.supervisor.core import _worker_group_alive

    return _worker_group_alive(pid)


@pytest.mark.integration
def test_a_time_zone_change_does_not_make_a_worker_a_stranger(monkeypatch):
    from middle_manager.supervisor import procs

    worker = _stranger()
    try:
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        recorded = procs.process_started(worker.pid)
        monkeypatch.setenv("TZ", "Asia/Tokyo")
        assert procs.identity(worker.pid, recorded) == procs.WORKER
    finally:
        worker.kill()


@pytest.mark.integration
def test_ps_that_cannot_be_read_leaves_a_live_process_unknown(monkeypatch):
    from middle_manager.supervisor import procs

    worker = _stranger()
    try:
        recorded = procs.process_started(worker.pid)
        monkeypatch.setattr(procs, "process_started", lambda _pid: None)
        assert procs.identity(worker.pid, recorded) == procs.UNKNOWN
        assert procs.identity(worker.pid, None) == procs.UNKNOWN
    finally:
        worker.kill()


@pytest.mark.integration
def test_a_stop_proves_the_worker_again_before_killing_it(team, monkeypatch):
    from middle_manager.supervisor import procs

    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="earlier", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    process = _stranger(ignore_int=True)
    _leftover_row(task_id, process.pid, started=procs.process_started(process.pid))
    after = Supervisor()
    monkeypatch.setattr(after, "STOP_DRAIN_SECONDS", 1.0)
    monkeypatch.setattr(after, "STOP_KILL_SECONDS", 1.0)
    real, calls = procs.process_started, []

    def first_proof_only(pid):
        calls.append(pid)
        # After the first proof, the pid belongs to someone else.
        return real(pid) if len(calls) == 1 else "Thu Jan  1 00:00:00 1970"

    monkeypatch.setattr(procs, "process_started", first_proof_only)
    try:
        result = after.stop_task(task_id, reason="closing")

        time.sleep(0.3)
        assert process.poll() is None  # the kill was not sent to a pid it could not prove
        assert result["killed"] is False
        assert len(calls) > 1
    finally:
        process.kill()


# --------------------------------------------------------------------------- #
# Stopping: launches admitted before it, and steers during it
# --------------------------------------------------------------------------- #


def _no_worker_started(task_id: int) -> bool:
    return all(not r["pid"] for r in store.task_runners(init_db(), task_id))


def test_a_dispatch_admitted_before_the_stop_never_starts_its_worker(team, monkeypatch):
    from middle_manager.worktree import provision

    sup, added = team
    entered, hold = threading.Event(), threading.Event()
    real = provision.provision_worktree

    def slow(*a, **k):
        entered.set()
        hold.wait(30)
        return real(*a, **k)

    monkeypatch.setattr(provision, "provision_worktree", slow)
    box: dict = {}

    def dispatch():
        box["task"] = sup.dispatch_task(
            repo=added.name, title="late", instructions="HOLD:20", provider="fake"
        )["task_id"]

    worker = threading.Thread(target=dispatch, daemon=True)
    worker.start()
    assert entered.wait(15)
    stop = threading.Thread(target=lambda: box.update(drained=sup.shutdown()), daemon=True)
    stop.start()
    time.sleep(0.3)
    assert stop.is_alive(), "shutdown waits for the admitted launch"
    hold.set()
    stop.join(20)
    worker.join(5)
    assert not stop.is_alive()
    task_id = box["task"]
    assert _no_worker_started(task_id)
    assert _status(task_id) == "worker_stopped"
    assert _events(task_id, "worker_stopped")[-1]["phase"] == "not_started"
    assert sup._active_executions() == []


@pytest.mark.integration
def test_a_resume_admitted_before_the_stop_never_starts_its_worker(team, monkeypatch):
    from middle_manager import stacks

    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and sup._active_executions() == [])
    _wait_for(lambda: not sup._threads[task_id].is_alive())
    started_before = sum(1 for r in store.task_runners(init_db(), task_id) if r["pid"])
    entered, hold = threading.Event(), threading.Event()
    real = stacks.sync_worktree_with_remote

    def slow(*a, **k):
        entered.set()
        hold.wait(30)
        return real(*a, **k)

    monkeypatch.setattr(stacks, "sync_worktree_with_remote", slow)
    resume = threading.Thread(target=lambda: sup.resume_task(task_id, "HOLD:20 more"), daemon=True)
    resume.start()
    assert entered.wait(15)
    stop = threading.Thread(target=sup.shutdown, daemon=True)
    stop.start()
    time.sleep(0.3)
    hold.set()
    stop.join(20)
    resume.join(5)
    assert not stop.is_alive()
    started = sum(1 for r in store.task_runners(init_db(), task_id) if r["pid"])
    assert started == started_before  # the resume's runner never started a process
    assert _status(task_id) == "worker_stopped"


@pytest.mark.integration
def test_an_interrupt_steer_while_stopping_is_queued_and_says_so(team, monkeypatch, gates):
    sup, added = team
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions=gates.hold("live"), provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))
    sup._stopping.set()  # what shutdown() does first
    try:
        resp = sup.steer_task(task_id, "turn left")

        assert resp["mode"] == "checkpoint_pending"
        assert "stopping" in resp["note"] and "not interrupted" in resp["note"]
        assert not _events(task_id, "runner_superseded")
        assert [p["message"] for _, p in sup._pending_checkpoint_steers(init_db(), task_id)] == [
            "turn left"
        ]
    finally:
        gates.release("live")
        sup.shutdown()


@pytest.mark.integration
def test_a_steer_refused_while_stopping_with_no_live_turn_says_it_was_not_queued(team):
    from middle_manager.supervisor.core import LaunchRefused

    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    sup._stopping.set()
    with pytest.raises(LaunchRefused, match="was not queued, so send it again"):
        sup.steer_task(task_id, "also this")
    assert sup._pending_checkpoint_steers(init_db(), task_id) == []


# --------------------------------------------------------------------------- #
# The pristine release runs git outside the admission lock
# --------------------------------------------------------------------------- #


@pytest.mark.serial
@pytest.mark.integration
def test_a_slow_pristine_check_holds_up_no_dispatch_and_no_stop(team, monkeypatch):
    from middle_manager.supervisor.core import LaunchRefused
    from middle_manager.worktree import LeaseManager

    sup, added = team
    entered, hold = threading.Event(), threading.Event()
    real = LeaseManager.is_dirty

    def slow(self, lease):
        entered.set()
        hold.wait(30)
        return real(self, lease)

    monkeypatch.setattr(LeaseManager, "is_dirty", slow)
    monkeypatch.setattr(sup, "RELEASE_WAIT_SECONDS", 0.3)
    task_id = sup.dispatch_task(
        repo=added.name, title="fails", instructions="FAIL", provider="fake"
    )["task_id"]
    assert entered.wait(20), "the failed turn's tail reached the pristine check"
    try:
        # A resume of the task being released waits a moment, then is refused
        # with its own reason rather than waiting on git.
        with pytest.raises(LaunchRefused, match="run the command again") as refused:
            sup.resume_task(task_id, "again")
        assert refused.value.code == "releasing"

        started = time.monotonic()
        other = sup.dispatch_task(repo=added.name, title="other", provider="fake")["task_id"]
        assert time.monotonic() - started < 2.0
        _wait_for(lambda: _status(other) == "worker_done" and not _live(other))
    finally:
        hold.set()
    _wait_for(lambda: not sup._threads[task_id].is_alive())
    assert task_id not in sup._releasing


@pytest.mark.integration
def test_a_resume_asked_for_during_a_quick_release_waits_and_launches(team, monkeypatch):
    from middle_manager.worktree import LeaseManager

    sup, added = team
    entered, hold = threading.Event(), threading.Event()
    real = LeaseManager.is_dirty

    def held(self, lease):
        entered.set()
        hold.wait(30)
        return real(self, lease)

    monkeypatch.setattr(LeaseManager, "is_dirty", held)
    task_id = sup.dispatch_task(
        repo=added.name, title="fails", instructions="FAIL", provider="fake"
    )["task_id"]
    assert entered.wait(20)
    threading.Timer(0.3, hold.set).start()

    resumed = sup.resume_task(task_id, "again")  # waits out the release, then rebuilds

    assert resumed["status"] == "in_progress"
    assert resumed["worktree_rebuilt"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))


@pytest.mark.integration
def test_reconcile_says_a_turn_stuck_finishing_by_name(mm_home, monkeypatch):
    sup = Supervisor()
    task_id = _task()
    _running_row(task_id, "r-stuck")

    class Holding:
        runner_id = "r-stuck"
        exited_at = time.monotonic() - 11 * 60

        def is_running(self):
            return False

    hold = threading.Event()
    thread = threading.Thread(target=hold.wait, daemon=True)
    thread.start()
    sup._runners[task_id] = Holding()
    sup._threads[task_id] = thread
    try:
        found = sup.reconcile()["reconciled"]
        again = sup.reconcile()["reconciled"]
    finally:
        hold.set()

    assert found == [
        {"runner": "r-stuck", "task_id": task_id, "action": "stuck finishing for 11 min"}
    ]
    assert again == found  # still reported, and still not marked vanished
    assert _status(task_id) == "in_progress"
    stuck = [e for e in _events(task_id, "error") if "still recording the turn" in e["summary"]]
    assert len(stuck) == 1  # said once


def test_a_hung_end_of_turn_git_call_times_out(tmp_path, monkeypatch):
    from middle_manager import stacks

    calls = []

    def hung(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    monkeypatch.setattr(stacks.subprocess, "run", hung)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", hung)
    assert stacks._git(str(tmp_path), "fetch") == (124, "")
    assert calls == [stacks.GIT_TIMEOUT_SECONDS]


def _held_provisioning(monkeypatch):
    from middle_manager.worktree import provision

    entered, hold = threading.Event(), threading.Event()
    real = provision.provision_worktree

    def slow(*a, **k):
        entered.set()
        hold.wait(60)
        return real(*a, **k)

    monkeypatch.setattr(provision, "provision_worktree", slow)
    return entered, hold


def _dispatch_in_background(sup, added, box: dict) -> threading.Thread:
    def go():
        try:
            box["task"] = sup.dispatch_task(
                repo=added.name, title="late", instructions="HOLD:20", provider="fake"
            )["task_id"]
        except Exception as exc:  # noqa: BLE001 - the test reads it
            box["error"] = repr(exc)

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread


def _kill_task_workers(task_id: int) -> None:
    import os
    import signal

    from middle_manager.supervisor import procs

    # By the row's recorded identity: a group that is gone may have its pid reused
    # by another xdist worker's process.
    for row in store.task_runners(init_db(), task_id):
        if row["pid"] and procs.row_identity(row) == procs.WORKER:
            os.killpg(row["pid"], signal.SIGKILL)


@pytest.mark.integration
def test_a_launch_in_flight_costs_the_running_workers_none_of_their_drain(team, monkeypatch):
    from middle_manager.supervisor import runner as runner_mod

    sup, added = team
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 3.0)
    monkeypatch.setattr(sup, "STOP_KILL_SECONDS", 3.0)
    live = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:60", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(live, "worker_progress")))
    entered, hold = _held_provisioning(monkeypatch)
    box: dict = {}
    launch = _dispatch_in_background(sup, added, box)
    assert entered.wait(15)
    signals: list[tuple[str, float]] = []
    real_interrupt, real_kill = runner_mod.RunnerGuardian.interrupt, runner_mod.RunnerGuardian.kill
    started = time.monotonic()

    def interrupt(self):
        signals.append(("interrupt", time.monotonic() - started))
        return real_interrupt(self)

    def kill(self):
        signals.append(("kill", time.monotonic() - started))
        return real_kill(self)

    monkeypatch.setattr(runner_mod.RunnerGuardian, "interrupt", interrupt)
    monkeypatch.setattr(runner_mod.RunnerGuardian, "kill", kill)
    try:
        drained = sup.shutdown()

        assert signals and signals[0][0] == "interrupt" and signals[0][1] < 1.0
        assert live in drained["interrupted"] and live not in drained["killed"]
        assert _status(live) == "worker_stopped"
    finally:
        hold.set()
        launch.join(15)
        for thread in list(sup._threads.values()):
            _wait_for(lambda t=thread: not t.is_alive())
        for row in init_db().execute("SELECT id FROM tasks").fetchall():
            _kill_task_workers(row["id"])


@pytest.mark.integration
def test_a_launch_still_in_flight_when_the_drain_runs_out_is_named_and_recorded(team, monkeypatch):
    from middle_manager import cli

    sup, added = team
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 0.5)
    monkeypatch.setattr(sup, "STOP_KILL_SECONDS", 0.2)
    entered, hold = _held_provisioning(monkeypatch)
    box: dict = {}
    launch = _dispatch_in_background(sup, added, box)
    assert entered.wait(15)
    try:
        drained = sup.shutdown()

        [task_id] = drained["launching"]
        assert _status(task_id) == "worker_stopped"
        assert _events(task_id, "worker_stopped")[-1]["phase"] == "not_started"
        assert f"`mm resume {task_id}`" in cli._drained(drained)
    finally:
        hold.set()
        launch.join(15)
        thread = sup._threads.get(task_id)
        _wait_for(lambda: thread is None or not thread.is_alive())
    assert all(not r["pid"] for r in store.task_runners(init_db(), task_id))
    assert _status(task_id) == "worker_stopped"


@pytest.mark.integration
def test_a_worker_started_across_the_stop_that_ignores_the_interrupt_is_killed(team, monkeypatch):
    from middle_manager.supervisor import runner as runner_mod

    sup, added = team
    monkeypatch.setattr(FakeProvider, "interrupt_signal", lambda self: 0, raising=False)
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 2.0)
    monkeypatch.setattr(sup, "STOP_KILL_SECONDS", 1.0)
    passed, hold = threading.Event(), threading.Event()
    real = runner_mod.RunnerGuardian._ended
    calls = {"n": 0}

    def ended(self, conn, task_id, runner_id):
        calls["n"] += 1
        why = real(self, conn, task_id, runner_id)
        if calls["n"] == 1:  # said "go"; the process is not started yet
            passed.set()
            hold.wait(30)
        return why

    monkeypatch.setattr(runner_mod.RunnerGuardian, "_ended", ended)
    task_id = sup.dispatch_task(
        repo=added.name, title="across", instructions="HOLD:40", provider="fake"
    )["task_id"]
    assert passed.wait(15)
    box: dict = {}
    stop = threading.Thread(target=lambda: box.update(drained=sup.shutdown()), daemon=True)
    stop.start()
    time.sleep(0.5)  # the first look found nothing running
    hold.set()
    stop.join(20)
    try:
        assert task_id in box["drained"]["killed"]
        _wait_for(lambda: not any(_worker_alive(r["pid"]) for r in _pids_of(task_id)), timeout=5)
    finally:
        _kill_task_workers(task_id)


def _pids_of(task_id: int):
    return [r for r in store.task_runners(init_db(), task_id) if r["pid"]]


@pytest.mark.integration
def test_a_blocked_turns_end_does_not_mark_its_task_as_releasing(team, monkeypatch):
    sup, added = team
    calls = []
    real = Supervisor._release_pristine
    monkeypatch.setattr(
        Supervisor, "_release_pristine", lambda self, t: calls.append(t) or real(self, t)
    )
    task_id = sup.dispatch_task(
        repo=added.name, title="asks", instructions="BLOCKNOTE:which endpoint?", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "blocked" and not sup._threads[task_id].is_alive())
    assert calls == []


@pytest.mark.integration
def test_resumes_sent_the_moment_a_task_reads_blocked_are_never_refused(team):
    from middle_manager.supervisor.core import LaunchRefused

    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="asks", instructions="BLOCKNOTE:which endpoint?", provider="fake"
    )["task_id"]
    refused = []
    for _ in range(20):
        _wait_for(lambda: _status(task_id) == "blocked", timeout=20)
        before = len(store.task_runners(init_db(), task_id))
        try:
            sup.resume_task(task_id, "BLOCKNOTE:which endpoint?")
        except LaunchRefused as exc:
            refused.append(exc.code)
            _wait_for(lambda: not sup._threads[task_id].is_alive())
            sup.resume_task(task_id, "BLOCKNOTE:which endpoint?")
        _wait_for(lambda n=before: len(store.task_runners(init_db(), task_id)) > n)
    _wait_for(lambda: _status(task_id) == "blocked" and not sup._threads[task_id].is_alive())
    assert refused == []


def _hold_after_the_ending_write(monkeypatch) -> tuple[threading.Event, threading.Event]:
    """Hold the runner once its turn's ending write has returned, before the runner returns.

    Returns (held, go): ``held`` is set once the first ending write (status, closed
    row and the ending's events, one transaction) has committed and the lock is
    given back; the runner goes on when the test sets ``go``.
    """
    import contextlib

    from middle_manager.supervisor.runner import RunnerGuardian

    held, go = threading.Event(), threading.Event()
    real = RunnerGuardian.ending_write

    @contextlib.contextmanager
    def ending_write(self):
        with real(self):
            yield
        if not held.is_set():
            held.set()
            assert go.wait(30), "the test never let the runner go on"

    monkeypatch.setattr(RunnerGuardian, "ending_write", ending_write)
    return held, go


@pytest.mark.integration
def test_an_answer_sent_while_a_blocked_turn_is_still_ending_finds_its_question(team, monkeypatch):
    """The status reads `blocked`, the runner has not returned: admitted, question found."""
    sup, added = team
    held, go = _hold_after_the_ending_write(monkeypatch)
    task_id = sup.dispatch_task(
        repo=added.name, title="asks", instructions="BLOCKNOTE:which endpoint?", provider="fake"
    )["task_id"]
    try:
        _wait_for(held.is_set, timeout=20)
        old = sup._threads[task_id]
        assert _status(task_id) == "blocked" and old.is_alive()
        before = len(store.task_runners(init_db(), task_id))

        sup.answer_question(task_id, "use /v2", scope="task")

        _wait_for(lambda: len(store.task_runners(init_db(), task_id)) > before)
        assert len(store.task_runners(init_db(), task_id)) == before + 1
        assert old.is_alive(), "the answer was admitted while the old turn was still ending"
        message = _events(task_id, "resumed")[-1]["message"]
        assert 'This answers what you were blocked on: "which endpoint?"' in message
    finally:
        go.set()
    old.join(20)
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())
    assert not _live(task_id)


def test_a_lost_compare_and_set_writes_none_of_the_endings_events(mm_home):
    """A task closed before its turn's end keeps `closed`, its row stays, no event is said."""
    task_id = _task("closed")
    conn = init_db()
    store.register_runner(conn, runner_id="r-late", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-late", status="running")
    run_id = store.get_task(conn, task_id)["run_id"]
    kinds = ("worker_stopped", "worker_done", "question", "error")

    written = store.end_turn(
        conn,
        task_id=task_id,
        runner_id="r-late",
        status="blocked",
        exit_code=0,
        events=[
            store.NewEvent(kind, {"task_id": task_id}, run_id=run_id, task_id=task_id)
            for kind in kinds
        ],
    )

    assert written is False
    assert _status(task_id) == "closed"
    assert store.get_runner(init_db(), "r-late")["status"] == "running"
    assert all(_events(task_id, kind) == [] for kind in kinds)


def test_a_close_landing_before_a_not_started_launch_is_recorded_stays_closed(mm_home, monkeypatch):
    """The stop's `worker_stopped` is a compare-and-set: never over a close, never said."""
    from middle_manager.providers.base import TaskSpec
    from middle_manager.supervisor import runner as runner_mod

    task_id = _task("in_progress")
    conn = init_db()
    store.register_runner(conn, runner_id="r-unstarted", task_id=task_id, provider="fake")
    spec = TaskSpec(
        task_id=task_id,
        title="finishing",
        instructions="",
        worktree_path="",
        base_sha="",
        provider="fake",
        run_id=store.get_task(conn, task_id)["run_id"],
    )
    real = store.end_turn
    retired_first = []

    def end_turn(conn, **kwargs):
        # The row is retired; a close is recorded before the status write.
        retired_first.append(store.get_runner(conn, "r-unstarted")["status"])
        store.set_task_status(init_db(), task_id, "closed")
        return real(conn, **kwargs)

    monkeypatch.setattr(store, "end_turn", end_turn)
    runner = runner_mod.RunnerGuardian(FakeProvider())

    runner._not_started(conn, spec, "r-unstarted", runner_mod.SUPERVISOR_STOPPING)

    assert retired_first == ["superseded"]
    assert _status(task_id) == "closed"
    assert _events(task_id, "worker_stopped") == []


@pytest.mark.integration
def test_between_the_release_and_the_status_a_resume_is_still_refused(team, monkeypatch):
    """The two happen under one lock; a look between them finds the turn still recording."""
    sup, added = team
    held, go = threading.Event(), threading.Event()
    seen = {}
    real = store.end_turn

    def end_turn(conn, **kwargs):
        if not held.is_set():
            task_id = kwargs["task_id"]
            seen["status"] = store.get_task(conn, task_id)["status"]
            seen["executions"] = [e.task_id for e in sup._executions.values()]
            seen["refusal"] = sup._duplicate_refusal(task_id, store.live_runners(conn))
            held.set()
            assert go.wait(30), "the test never let the runner go on"
        return real(conn, **kwargs)

    monkeypatch.setattr(store, "end_turn", end_turn)
    task_id = sup.dispatch_task(
        repo=added.name, title="asks", instructions="BLOCKNOTE:which endpoint?", provider="fake"
    )["task_id"]
    try:
        _wait_for(held.is_set, timeout=20)
        assert sup._lock.locked(), "the ending write runs under the supervisor's lock"
    finally:
        go.set()
    _wait_for(lambda: _status(task_id) == "blocked" and not sup._threads[task_id].is_alive())
    assert seen["status"] == "in_progress"
    assert seen["executions"] == [], "the execution is released before the status is written"
    assert "still being recorded" in (seen["refusal"] or "")


@pytest.mark.integration
def test_admission_refusing_a_release_in_progress_waits_and_admits(team):
    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())
    real_wait = sup._wait_for_release
    first = {"skipped": False}

    def wait_once_skipped(tid, *, deadline=None):
        # The first look happens before the mark; admission then sees it.
        if not first["skipped"]:
            first["skipped"] = True
            with sup._lock:
                sup._releasing.add(tid)
            threading.Timer(0.3, lambda: sup._releasing.discard(tid)).start()
            return None
        return real_wait(tid, deadline=deadline)

    sup._wait_for_release = wait_once_skipped
    resumed = sup.resume_task(task_id, "more")
    assert resumed["status"] == "in_progress"
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))


@pytest.mark.integration
def test_a_refused_command_never_clears_the_pid_a_person_named(team):
    from middle_manager.supervisor.core import LaunchRefused

    task_id, process = _unproven_worker(team)
    sup = Supervisor()
    sup._stopping.set()
    try:
        with pytest.raises(LaunchRefused) as refused:
            sup.resume_task(task_id, "more", not_the_worker=process.pid)
        assert refused.value.code == "stopping"
        assert store.get_runner(init_db(), "r-left-over")["status"] == "running"
        assert not _events(task_id, "unproven_worker_cleared")
    finally:
        process.kill()


@pytest.mark.integration
def test_mm_answer_takes_the_flag_its_refusal_names(team):
    from middle_manager.cli import build_parser

    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="asks", instructions="BLOCKNOTE:which endpoint?", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "blocked" and not sup._threads[task_id].is_alive())
    process = _stranger()
    try:
        conn = init_db()
        store.register_runner(conn, runner_id="r-left-over", task_id=task_id, provider="fake")
        store.update_runner(conn, "r-left-over", pid=process.pid, status="running")
        with pytest.raises(Exception, match=f"--not-the-worker {process.pid}"):
            Supervisor().answer_question(task_id, "use /v2", scope="task")

        Supervisor().answer_question(task_id, "use /v2", scope="task", not_the_worker=process.pid)

        assert process.poll() is None
        assert _events(task_id, "unproven_worker_cleared")[-1]["command"] == "resume"
        assert _events(task_id, "resumed")
        args = build_parser().parse_args(
            ["answer", str(task_id), "--answer", "x", "--not-the-worker", str(process.pid)]
        )
        assert args.not_the_worker == process.pid
    finally:
        process.kill()


def test_the_shallow_fetch_before_a_push_gives_up_at_the_time_limit(tmp_path, monkeypatch):
    calls = []

    def hung(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    monkeypatch.setattr(repos, "is_shallow", lambda _path: True)
    monkeypatch.setattr(repos.subprocess, "run", hung)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", hung)
    assert repos.prepare_shallow_push(str(tmp_path), "origin", ["main"], timeout=7) == []
    assert calls == [7]


def _held_before_the_push(team, monkeypatch, *, title: str):
    """A task whose worker left its commit unpushed, held just before the harness pushes."""
    from middle_manager import turn_end

    sup, added = team
    gate, entered = threading.Event(), threading.Event()
    real_rescue = turn_end.rescue_unpushed

    def held(conn, tid, verdict, **kwargs):
        entered.set()
        gate.wait(30)
        return real_rescue(conn, tid, verdict, **kwargs)

    monkeypatch.setattr(turn_end, "rescue_unpushed", held)
    task_id = sup.dispatch_task(
        repo=added.name, title=title, instructions="NOPUSH", provider="fake"
    )["task_id"]
    assert entered.wait(20)
    return task_id, gate


def _git_out(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()


def _hook(path: str, body: str) -> None:
    import os

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)


@pytest.mark.integration
def test_a_push_the_remote_took_is_not_recorded_as_refused_when_its_reply_is_slow(
    team, monkeypatch
):
    from middle_manager import stacks

    task_id, gate = _held_before_the_push(team, monkeypatch, title="slow reply")
    task = store.get_task(init_db(), task_id)
    wt = task["worktree_path"]
    remote = stacks.push_remote(init_db(), task)
    url = _git_out("-C", wt, "remote", "get-url", remote)
    hooks = _git_out("-C", url, "rev-parse", "--absolute-git-dir") + "/hooks"
    _hook(f"{hooks}/post-receive", "sleep 8\n")  # the update is in; the reply is not
    monkeypatch.setattr(stacks, "GIT_TIMEOUT_SECONDS", 3)
    gate.set()
    _wait_for(lambda: _status(task_id) != "in_progress" and not _live(task_id), timeout=60)

    head = _git_out("-C", wt, "rev-parse", "HEAD")
    assert _git_out("-C", url, "rev-parse", f"refs/heads/{task['branch']}") == head
    assert _status(task_id) != "worker_stopped"
    assert not _events(task_id, "worker_stopped")


@pytest.mark.integration
def test_a_push_cut_at_its_limit_says_it_did_not_finish_and_takes_its_hook_with_it(
    team, monkeypatch, tmp_path
):

    from middle_manager import stacks

    task_id, gate = _held_before_the_push(team, monkeypatch, title="slow hook")
    wt = store.get_task(init_db(), task_id)["worktree_path"]
    child = tmp_path / "hook-child.pid"
    # A pre-push hook whose work outlives git push unless its group is killed.
    _hook(
        _git_out("-C", wt, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
        + "/pre-push",
        f"sleep 60 &\necho $! > {child}\nwait\n",
    )
    monkeypatch.setattr(stacks, "GIT_TIMEOUT_SECONDS", 2)
    gate.set()
    _wait_for(lambda: _status(task_id) != "in_progress" and not _live(task_id), timeout=60)

    [stopped] = _events(task_id, "worker_stopped")
    reason = stopped["reasons"][-1]
    assert "did not finish" in reason and "was refused" not in reason
    assert stopped["unpushed"] == 1
    pid = int(child.read_text())
    _wait_for(lambda: not _pid_running(pid), timeout=5)


def _pid_running(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.integration
def test_a_repo_whose_push_hook_runs_the_full_suite_gets_the_suites_time(team):
    from middle_manager import stacks, turn_end

    sup, added = team
    conn = init_db()
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    task = store.get_task(conn, task_id)
    assert turn_end.push_time_limit(conn, task) == stacks.GIT_TIMEOUT_SECONDS
    conn.execute("UPDATE repos SET push_hook_runs_full_suite = 1 WHERE id = ?", (task["repo_id"],))
    conn.commit()
    assert turn_end.push_time_limit(conn, task) == turn_end.FULL_SUITE_PUSH_SECONDS


def test_mm_supervisor_stop_prints_who_was_stopped(monkeypatch, capsys):
    from middle_manager import cli
    from middle_manager.supervisor import client as client_mod

    monkeypatch.setattr(
        client_mod.SupervisorClient,
        "shutdown",
        lambda self: {"ok": True, "interrupted": [3, 5], "killed": [5], "unfinished": [7]},
    )
    assert cli.main(["supervisor", "stop"]) == 0
    out = capsys.readouterr().out
    assert "interrupted: task 3, task 5" in out
    assert "killed after ignoring the interrupt: task 5" in out
    assert "still recording its turn when the supervisor exited: task 7" in out


def test_a_death_whose_message_changes_is_recorded_once(mm_home):
    from middle_manager.supervisor import threads

    def tick(n):
        raise ValueError(f"lookup failed at {time.time()} for request {n}")

    for n in range(5):
        thread = threads.guarded_thread("request-test", tick, n)
        thread.start()
        thread.join(timeout=5)

    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE kind = 'error' AND payload LIKE '%request-test%'"
        )
        .fetchall()
    )
    assert len(rows) == 1


def test_a_current_database_is_opened_without_a_write(mm_home, monkeypatch):
    from middle_manager.state import db

    init_db()
    ran = []
    monkeypatch.setattr(db, "_migrate", lambda conn: ran.append("migrate"))

    conn = init_db()

    assert ran == []
    assert not conn.in_transaction
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    init_db()
    assert ran == ["migrate"]


def test_a_run_less_thread_death_reaches_mm_health(mm_home, capsys):
    """A plan tick or request handler has no run, so no run's events showed its death."""
    from middle_manager import cli
    from middle_manager.supervisor import threads

    def tick():
        raise KeyError("plans")

    thread = threads.guarded_thread("plan-tick-health", tick)
    thread.start()
    thread.join(timeout=5)

    cli.main(["health"])
    out = capsys.readouterr().out
    assert "supervisor thread plan-tick-health died" in out
    assert "test_supervisor_finishing.py" in out  # the site it died at


@pytest.mark.integration
def test_mm_supervisor_stop_through_the_server_prints_who_was_stopped(team, monkeypatch, capsys):
    """The real path: CLI -> socket -> server -> shutdown -> back to the CLI.

    The server used to drop what shutdown returned, so the CLI said only
    "shutdown requested". Three workers: two obey the interrupt, and one's
    turn is still being recorded when the drain gives up.
    """
    from middle_manager import cli
    from middle_manager.supervisor.client import SupervisorClient
    from middle_manager.supervisor.server import SupervisorServer

    _, added = team
    srv = SupervisorServer()
    sup = srv.supervisor
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 15.0)
    monkeypatch.setattr(sup, "STOP_KILL_SECONDS", 0.5)
    srv.start_background()
    client = SupervisorClient(srv.socket_path)
    _wait_for(lambda: client.ping().get("ok"))

    ids = [
        sup.dispatch_task(
            repo=added.name, title=f"worker {n}", instructions="HOLD:30", provider="fake"
        )["task_id"]
        for n in range(3)
    ]
    for task_id in ids:
        _wait_for(lambda task_id=task_id: bool(_events(task_id, "worker_progress")))
    # The last one's turn is still being recorded when the drain ends.
    stuck = ids[-1]
    release = threading.Event()
    real_apply = sup._apply_pending_steer

    def hold_the_last(spec):
        if spec.task_id == stuck:
            release.wait(30)
        return real_apply(spec)

    monkeypatch.setattr(sup, "_apply_pending_steer", hold_the_last)
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 3.0)

    try:
        assert cli.main(["supervisor", "stop"]) == 0
        out = capsys.readouterr().out
    finally:
        release.set()
        srv.stop()

    tasks = ", ".join(f"task {i}" for i in ids)
    assert f"interrupted: {tasks}" in out
    assert "killed after ignoring the interrupt: none" in out
    assert f"still recording its turn when the supervisor exited: task {stuck}" in out
    for task_id in ids[:-1]:
        assert _status(task_id) == "worker_stopped"
