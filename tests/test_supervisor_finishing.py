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
    }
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

        assert drained == {"interrupted": [task_id], "killed": [], "unfinished": []}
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


def test_a_stop_after_a_restart_never_signals_a_process_it_cannot_prove(team):
    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="earlier turn", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not _live(task_id))
    stranger = _stranger()
    try:
        _leftover_row(task_id, stranger.pid, started=None)  # a row from before start times

        result = Supervisor().stop_task(task_id, reason="closing")

        assert stranger.poll() is None
        assert result["was_running"] is False
        assert not _live(task_id)
    finally:
        stranger.kill()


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
    assert stacks._git(str(tmp_path), "fetch") == (124, "")
    assert calls == [stacks.GIT_TIMEOUT_SECONDS]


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
