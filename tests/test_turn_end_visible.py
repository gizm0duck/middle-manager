"""The end of a turn is visible, and nothing acts on a task that has moved on.

After a worker exits, its runner thread still commits, pushes and judges the
turn. These tests hold the turn in that window and check what every other
command sees and does: health says `finishing` (never DEAD), reconcile leaves it,
a resume and `mm deliver` refuse and say why, a close waits or refuses with the
time it has waited, and a turn whose task was closed, delivered or resumed
meanwhile writes no status and no verdict over it.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from middle_manager import delivery, health, repos, turn_end
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.state import init_db, store
from middle_manager.supervisor import runner as runner_mod
from middle_manager.supervisor.core import LaunchRefused, Supervisor, SupervisorError

pytestmark = pytest.mark.integration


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


def _row(task_id: int):
    return store.task_runners(init_db(), task_id)[-1]


def _has_session(task_id: int) -> bool:
    rows = store.task_runners(init_db(), task_id)
    return bool(rows and rows[-1]["session_id"])


@pytest.fixture
def team(mm_home, source_repo):
    save_config(
        MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 4))
    )
    added = repos.add_repo(source_repo)
    return Supervisor(), added


@pytest.fixture
def held_turn_end(monkeypatch):
    """Hold every turn's end at its verdict until the test lets it go."""
    entered, release = threading.Event(), threading.Event()
    real = turn_end.why_stopped

    def held(conn, task_id, *a, **k):
        entered.set()
        release.wait(30)
        return real(conn, task_id, *a, **k)

    monkeypatch.setattr(turn_end, "why_stopped", held)
    yield entered, release
    release.set()


def _finishing_task(team, held_turn_end, instructions: str = "quick") -> int:
    sup, added = team
    entered, _release = held_turn_end
    task_id = sup.dispatch_task(
        repo=added.name, title="finishing", instructions=instructions, provider="fake"
    )["task_id"]
    assert entered.wait(15)
    return task_id


def _let_go(team, held_turn_end, task_id: int) -> None:
    sup, _ = team
    held_turn_end[1].set()
    _wait_for(lambda: not sup._threads[task_id].is_alive())


# --------------------------------------------------------------------------- #
# What every other command sees while a turn is being recorded
# --------------------------------------------------------------------------- #


def test_the_phase_is_written_while_the_workers_pid_still_answers(team, monkeypatch):
    sup, added = team
    seen = []
    real = store.mark_finishing

    def mark(conn, runner_id, **owner):
        pid = store.get_runner(conn, runner_id)["pid"]
        seen.append(health._pid_alive(pid))
        return real(conn, runner_id, **owner)

    monkeypatch.setattr(store, "mark_finishing", mark)
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())
    # Not yet reaped, so no reader could have seen the pid gone before the phase.
    assert seen == [True]


def test_a_finishing_turn_is_finishing_to_health_reconcile_and_a_resume(team, held_turn_end):
    sup, _ = team
    task_id = _finishing_task(team, held_turn_end)
    try:
        row = _row(task_id)
        assert row["phase"] == "finishing" and row["status"] == "running"
        assert row["phase_owner_pid"] == os.getpid()
        assert not health._pid_alive(row["pid"])

        [entry] = health.check(init_db())
        assert entry["verdict"] == "finishing"
        assert "finishing its turn" in health.describe(entry)
        assert "DEAD" not in health.describe(entry)

        assert sup.reconcile()["reconciled"] == []
        assert _status(task_id) == "in_progress"
        assert _row(task_id)["status"] == "running"

        with pytest.raises(LaunchRefused, match="still being recorded"):
            sup.resume_task(task_id, "more")
    finally:
        _let_go(team, held_turn_end, task_id)
    assert _status(task_id) == "worker_done"


def test_a_stale_finishing_row_is_recoverable(team, held_turn_end, monkeypatch):
    task_id = _finishing_task(team, held_turn_end)
    try:
        monkeypatch.setattr(store, "FINISHING_STALE_SECONDS", -1)
        [entry] = health.check(init_db())
        assert entry["verdict"] == "dead"
    finally:
        monkeypatch.setattr(store, "FINISHING_STALE_SECONDS", 600)
        _let_go(team, held_turn_end, task_id)


def test_the_status_and_the_row_close_together(team, monkeypatch):
    sup, added = team
    seen = []
    real = store._insert_event

    def watch(conn, event):
        if event.kind == "worker_done":
            # Inside the ending's transaction: what it commits together, and what
            # another connection sees until it commits (nothing of it yet).
            task_id = event.payload["task_id"]
            row = store.task_runners(conn, task_id)[-1]
            seen.append((store.get_task(conn, task_id)["status"], row["status"]))
            seen.append(("outside", _status(task_id)))
        return real(conn, event)

    monkeypatch.setattr(store, "_insert_event", watch)
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: not sup._threads[task_id].is_alive() and _status(task_id) == "worker_done")
    # No reader sees a finished task with a running row (to-do 915's cause), nor a
    # finished task without its `worker_done`: the three are one transaction.
    assert seen == [("worker_done", "exited"), ("outside", "in_progress")]
    assert len(_events(task_id, "worker_done")) == 1


def test_an_ending_that_fails_part_way_writes_nothing_and_holds_no_lock(mm_home):
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="ends")
    store.set_task_status(conn, task_id, "in_progress")
    store.register_runner(conn, runner_id="r-ends", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-ends", status="running")

    with pytest.raises(TypeError):
        store.end_turn(
            conn,
            task_id=task_id,
            runner_id="r-ends",
            status="worker_done",
            exit_code=0,
            events=[store.NewEvent("worker_done", {"task_id": task_id, "bad": object()})],
        )

    assert _status(task_id) == "in_progress"
    assert _row(task_id)["status"] == "running"
    assert _events(task_id, "worker_done") == []
    # The failed write left no transaction open: another connection writes at once.
    other = init_db()
    other.execute("PRAGMA busy_timeout = 0")
    store.set_task_status(other, task_id, "blocked")
    assert _status(task_id) == "blocked"


# --------------------------------------------------------------------------- #
# A turn whose task moved on writes nothing over it
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("how", ["delivered", "closed", "cancelled"])
def test_a_task_ended_while_its_turn_is_recorded_keeps_the_status_it_was_given(
    team, held_turn_end, how
):
    task_id = _finishing_task(team, held_turn_end)
    sha = "0123456789abcdef0123456789abcdef01234567"
    if how == "delivered":
        delivery.record_merged(task_id, sha)
    else:
        store.set_task_status(init_db(), task_id, how)
    _let_go(team, held_turn_end, task_id)

    assert _status(task_id) == how
    if how == "delivered":
        assert store.get_task(init_db(), task_id)["merged_sha"] == sha
    assert _events(task_id, "worker_done") == []
    assert _events(task_id, "error") == []
    [superseded] = _events(task_id, "runner_superseded")
    assert superseded["reason"] == f"task {how}"
    assert superseded["reason_code"] == "task_over"
    assert superseded["found_status"] == how
    assert "newer" not in superseded["summary"]
    assert _row(task_id)["status"] == "superseded"


def test_a_turn_kept_off_an_ended_task_is_said_once_and_is_not_news(team, held_turn_end):
    from middle_manager import watch

    since = watch.max_event_id(init_db())
    task_id = _finishing_task(team, held_turn_end)
    store.set_task_status(init_db(), task_id, "closed")
    _let_go(team, held_turn_end, task_id)

    assert len(_events(task_id, "runner_superseded")) == 1
    snapshot = watch.tick(init_db(), since_event_id=since, announce=False)
    assert "runner_superseded" not in snapshot["new_events"]
    assert all("newer" not in health.describe(e) for e in health.check(init_db()))


def test_a_turn_retired_by_a_steer_says_so_with_its_own_code(team, monkeypatch):
    from middle_manager import watch
    from middle_manager.providers.fake import FakeProvider

    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))
    since = watch.max_event_id(init_db())
    sup.steer_task(task_id, "change course")
    try:
        _wait_for(lambda: bool(_events(task_id, "runner_superseded")), timeout=20)
        [retired] = _events(task_id, "runner_superseded")
        assert retired["reason_code"] == "retired"
        assert retired["found_status"] is None
        snapshot = watch.tick(init_db(), since_event_id=since, announce=False)
        assert snapshot["new_events"].get("runner_superseded") == 1
    finally:
        _wait_for(lambda: not any(t.is_alive() for t in list(sup._side_threads)), timeout=20)
        sup.stop_task(task_id, reason="test over")


def test_nothing_is_auto_committed_for_a_task_closed_at_its_verdict(
    team, held_turn_end, monkeypatch
):
    committed = []
    monkeypatch.setattr(runner_mod, "_finalize_worktree", lambda *a: committed.append(a))
    task_id = _finishing_task(team, held_turn_end, instructions="NOCOMMIT")
    store.set_task_status(init_db(), task_id, "closed")
    _let_go(team, held_turn_end, task_id)

    assert committed == []
    assert _events(task_id, "autocommit") == []
    assert _status(task_id) == "closed"


def test_nothing_is_pushed_for_a_task_closed_before_its_push(team, monkeypatch):
    sup, added = team
    pushes = []
    real_rescue = turn_end.rescue_unpushed

    def close_then_rescue(conn, task_id, verdict, **k):
        store.set_task_status(conn, task_id, "closed")
        return real_rescue(conn, task_id, verdict, **k)

    monkeypatch.setattr(turn_end, "rescue_unpushed", close_then_rescue)
    monkeypatch.setattr(turn_end, "_run_push", lambda *a: pushes.append(a))
    task_id = sup.dispatch_task(
        repo=added.name, title="unpushed", instructions="NOPUSH", provider="fake"
    )["task_id"]
    _wait_for(lambda: not sup._threads[task_id].is_alive() and _row(task_id)["status"] != "running")

    assert pushes == []
    assert _events(task_id, turn_end.PUSHED_BY_MANAGER) == []
    assert _events(task_id, "worker_stopped") == []
    assert _status(task_id) == "closed"
    assert _events(task_id, "runner_superseded")[-1]["reason"] == "task closed"


def test_the_push_asks_before_the_fetch_and_before_the_push(team, monkeypatch):
    sup, added = team
    monkeypatch.setattr(turn_end, "rescue_unpushed", lambda conn, t, v, **k: (v, None))
    task_id = sup.dispatch_task(
        repo=added.name, title="unpushed", instructions="NOPUSH", provider="fake"
    )["task_id"]
    _wait_for(lambda: task_id in sup._threads and not sup._threads[task_id].is_alive())
    asked, pushes = [], []
    monkeypatch.setattr(turn_end, "_run_push", lambda *a: pushes.append(a))
    from middle_manager import repos as repos_mod

    real_fetch = repos_mod.prepare_shallow_push
    monkeypatch.setattr(
        repos_mod,
        "prepare_shallow_push",
        lambda *a, **k: asked.append("fetch") or real_fetch(*a, **k),
    )

    def over():
        asked.append("ask")
        return "task closed" if asked.count("ask") == 3 else None

    result = turn_end.push_lease_branch(init_db(), task_id, turn_over=over)

    assert asked == ["ask", "ask", "fetch", "ask"]
    assert result.over == "task closed" and not result.pushed
    assert pushes == []


# --------------------------------------------------------------------------- #
# Close and deliver
# --------------------------------------------------------------------------- #


def test_a_stop_waits_for_a_short_finishing_turn(team, held_turn_end):
    sup, _ = team
    task_id = _finishing_task(team, held_turn_end)
    threading.Timer(0.3, held_turn_end[1].set).start()

    result = sup.stop_task(task_id, reason="closing")

    assert result["stopped"] is True
    assert _status(task_id) == "worker_done"
    assert _events(task_id, "worker_done")


def test_a_stop_refuses_while_the_turns_last_step_runs_and_says_for_how_long(
    team, held_turn_end, monkeypatch
):
    sup, _ = team
    monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 0.3)
    monkeypatch.setattr(sup, "STOP_KILL_SECONDS", 0.1)
    task_id = _finishing_task(team, held_turn_end)
    worktree = store.get_task(init_db(), task_id)["worktree_path"]
    try:
        result = sup.stop_task(task_id, reason="closing")

        assert result["stopped"] is False
        assert "still recording the turn" in result["note"]
        assert result["finishing_seconds"] >= 0
        assert " s ago" in result["note"]
        assert _status(task_id) == "in_progress"
        assert not store.is_runner_superseded(init_db(), _row(task_id)["id"])
        assert os.path.isdir(worktree)
    finally:
        _let_go(team, held_turn_end, task_id)
    assert _status(task_id) == "worker_done"


def test_deliver_refuses_a_live_worker_and_names_wait_and_steer(team):
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))
    try:
        with pytest.raises(delivery.DeliveryError) as refused:
            delivery.deliver(task_id)
        assert "still has a worker running" in str(refused.value)
        run_id = store.get_task(init_db(), task_id)["run_id"]
        assert f"mm wait {run_id}" in str(refused.value)
        assert f"mm steer {task_id}" in str(refused.value)
    finally:
        sup.stop_task(task_id, reason="test over")


def test_deliver_refuses_a_finishing_turn_and_says_so(team, held_turn_end):
    task_id = _finishing_task(team, held_turn_end)
    try:
        with pytest.raises(delivery.DeliveryError) as refused:
            delivery.deliver(task_id)
        assert "finishing its turn" in str(refused.value)
        run_id = store.get_task(init_db(), task_id)["run_id"]
        assert f"mm wait {run_id}" in str(refused.value)
    finally:
        _let_go(team, held_turn_end, task_id)


# --------------------------------------------------------------------------- #
# I5: a steer's interrupt then a close
# --------------------------------------------------------------------------- #


def test_a_close_during_a_steers_interrupt_leaves_no_false_events(team, monkeypatch):
    from middle_manager.providers.fake import FakeProvider

    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))
    real_settle = Supervisor._settle_interrupted

    def closed_meanwhile(self, conn, task, runner_ids):
        real_settle(self, conn, task, runner_ids)
        store.set_task_status(conn, task["id"], "closed")

    monkeypatch.setattr(Supervisor, "_settle_interrupted", closed_meanwhile)
    sup.steer_task(task_id, "change course")
    _wait_for(lambda: not any(t.is_alive() for t in list(sup._side_threads)), timeout=20)
    _wait_for(lambda: not sup._threads[task_id].is_alive())

    assert _status(task_id) == "closed"
    assert _events(task_id, "error") == []
    assert _events(task_id, "continuation_deferred") == []
    assert [e for e in _events(task_id, "steer") if e.get("after") == "interrupt"] == []


def test_a_steer_that_finds_the_task_closed_interrupts_nothing(team, monkeypatch):
    from middle_manager.providers.fake import FakeProvider

    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))
    real_supersede = store.supersede_runners

    first = []

    def closed_meanwhile(conn, tid, **k):
        retired = real_supersede(conn, tid, **k)
        if not first:
            first.append(tid)
            store.set_task_status(conn, tid, "closed")
        return retired

    monkeypatch.setattr(store, "supersede_runners", closed_meanwhile)
    try:
        with pytest.raises(SupervisorError, match="is closed; the steer was not sent"):
            sup.steer_task(task_id, "change course")
        assert _events(task_id, "error") == []
    finally:
        sup.stop_task(task_id, reason="test over")


# --------------------------------------------------------------------------- #
# U2: a worker a person killed does not hold the task
# --------------------------------------------------------------------------- #


def _unproven_then_killed(team) -> tuple[int, int]:
    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="earlier", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    conn = init_db()
    store.register_runner(conn, runner_id="r-left-over", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-left-over", pid=proc.pid, status="running")
    store.set_task_status(conn, task_id, "in_progress")
    # What mm's message tells the person to do once they have checked it.
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    return task_id, proc.pid


def test_a_resume_after_the_person_killed_the_worker_goes_ahead(team):
    task_id, _pid = _unproven_then_killed(team)

    resumed = Supervisor().resume_task(task_id, "carry on")

    assert resumed["status"] == "in_progress"
    assert store.get_runner(init_db(), "r-left-over")["status"] == "superseded"
    _wait_for(
        lambda: (
            _status(task_id) == "worker_done"
            and not store.live_runners_for_task(init_db(), task_id)
        )
    )


def test_the_flag_with_a_gone_pid_says_to_resume_plainly(team):
    task_id, pid = _unproven_then_killed(team)

    with pytest.raises(SupervisorError, match=f"pid {pid} is gone.*`mm resume {task_id}`"):
        Supervisor().resume_task(task_id, "carry on", not_the_worker=pid)

    assert store.get_runner(init_db(), "r-left-over")["status"] == "running"


def test_a_row_a_live_thread_holds_is_never_closed_as_gone(team, held_turn_end):
    sup, _ = team
    task_id = _finishing_task(team, held_turn_end)
    try:
        row = _row(task_id)
        # Its process is gone, but its own runner thread is recording the turn.
        with pytest.raises(LaunchRefused, match="still being recorded"):
            sup.resume_task(task_id, "more")
        assert store.get_runner(init_db(), row["id"])["status"] == "running"
    finally:
        _let_go(team, held_turn_end, task_id)
    assert _status(task_id) == "worker_done"


# --------------------------------------------------------------------------- #
# `mm deliver` asks about a worker process, never the status alone
# --------------------------------------------------------------------------- #


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    return proc.pid


@pytest.mark.parametrize("status", ["requested", "in_progress"])
@pytest.mark.parametrize("gone_row", [False, True])
def test_deliver_is_not_refused_on_a_status_with_no_live_worker(team, status, gone_row, tmp_path):
    _sup, added = team
    conn = init_db()
    run_id = store.create_run(conn, "deliver")
    repo_row = store.get_repo(conn, added.name)
    task_id = store.add_task(conn, run_id=run_id, title="ship it", repo_id=repo_row["id"])
    # The task's own worktree: delivery never writes in the base clone.
    worktree = tmp_path / "slot"
    subprocess.run(
        ["git", "-C", added.local_path, "worktree", "add", "-q", "-b", "mm/x", str(worktree)],
        check=True,
    )
    store.update_task_fields(conn, task_id, worktree_path=str(worktree), branch="mm/x")
    store.set_task_status(conn, task_id, status)
    if gone_row:
        # A row whose process is gone names no worker either.
        store.register_runner(conn, runner_id="r-gone", task_id=task_id, provider="fake")
        store.update_runner(conn, "r-gone", pid=_dead_pid(), status="running")

    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(task_id)
    # It goes on to the next gate, the review.
    assert "worker running" not in str(refused.value)
    assert "no review recorded" in str(refused.value)


# --------------------------------------------------------------------------- #
# A runner's crash is written by the same compare-and-set as its turn's end
# --------------------------------------------------------------------------- #


def test_a_crash_in_a_runner_a_close_retired_is_not_a_failure(team, monkeypatch):
    from middle_manager.providers.fake import FakeProvider

    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))

    def boom(self, events, exit_code):
        raise RuntimeError("crash while recording the turn")

    monkeypatch.setattr(FakeProvider, "result", boom)
    # A close stops the worker first and writes `closed` once the stop returns.
    assert sup.stop_task(task_id, reason="task closed: dropped")["stopped"] is True
    _wait_for(lambda: not sup._threads[task_id].is_alive())

    assert _status(task_id) == "in_progress"  # the close writes `closed` next
    assert _events(task_id, "error") == []
    [event] = _events(task_id, "runner_superseded")
    assert event["reason_code"] == "task_over"
    assert event["found_status"] == "closed"
    assert "crashed" in event["summary"]
    assert _row(task_id)["status"] == "superseded"


def test_a_crash_after_the_turn_was_recorded_keeps_its_status(team, monkeypatch):
    sup, added = team
    real = runner_mod._FinishingRefresher.stop

    def boom(self):
        # The last step of `run`, once the turn's ending is committed.
        real(self)
        raise RuntimeError("crash after the status was written")

    monkeypatch.setattr(runner_mod._FinishingRefresher, "stop", boom)
    task_id = sup.dispatch_task(repo=added.name, title="quick", provider="fake")["task_id"]
    _wait_for(lambda: task_id in sup._threads and not sup._threads[task_id].is_alive())

    assert _status(task_id) == "worker_done"
    assert _row(task_id)["status"] == "exited"
    [error] = _events(task_id, "error")
    assert "after its turn was recorded" in error["summary"]


# --------------------------------------------------------------------------- #
# `finishing` belongs to the supervisor running now
# --------------------------------------------------------------------------- #


def _done_task(team) -> int:
    sup, added = team
    task_id = sup.dispatch_task(repo=added.name, title="earlier", provider="fake")["task_id"]
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())
    return task_id


def _left_finishing(task_id: int, runner_id: str = "r-left") -> None:
    """What a supervisor killed or restarted while it recorded a turn leaves behind."""
    conn = init_db()
    store.register_runner(conn, runner_id=runner_id, task_id=task_id, provider="fake")
    store.update_runner(conn, runner_id, pid=_dead_pid(), status="running")
    store.mark_finishing(
        conn, runner_id, owner_pid=_dead_pid(), owner_started="Thu Jan  1 00:00:00 2026"
    )
    store.set_task_status(conn, task_id, "in_progress")


def test_a_finishing_row_left_by_a_gone_supervisor_is_an_orphan_at_once(team):
    task_id = _done_task(team)
    _left_finishing(task_id)
    restarted = Supervisor()

    [entry] = health.check(init_db())
    assert entry["verdict"] == "dead"
    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(task_id)
    assert "finishing" not in str(refused.value)
    assert "worker running" not in str(refused.value)

    [finding] = restarted.reconcile()["reconciled"]
    assert finding["action"] == "orphaned->needs_recovery"
    assert _status(task_id) == "needs_recovery"
    assert store.get_runner(init_db(), "r-left")["status"] == "orphaned"


def test_a_resume_and_a_steer_carry_on_past_a_gone_supervisors_finishing_row(team):
    task_id = _done_task(team)
    _left_finishing(task_id)
    restarted = Supervisor()

    resumed = restarted.resume_task(task_id, "carry on")
    assert resumed["status"] == "in_progress"
    assert store.get_runner(init_db(), "r-left")["status"] == "superseded"
    _wait_for(
        lambda: _status(task_id) == "worker_done" and not restarted._threads[task_id].is_alive()
    )

    _left_finishing(task_id, "r-left-2")
    steered = Supervisor().steer_task(task_id, "one more thing")
    assert steered["mode"] == "resume"
    assert store.get_runner(init_db(), "r-left-2")["status"] == "superseded"


# --------------------------------------------------------------------------- #
# The reason code says what retired the runner
# --------------------------------------------------------------------------- #


def test_a_close_of_a_running_worker_is_task_over_and_not_news(team):
    from middle_manager import watch

    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))
    since = watch.max_event_id(init_db())

    # As `mm task close` does: stop the worker, then write the status.
    assert sup.stop_task(task_id, reason="task closed: dropped")["stopped"] is True
    store.set_task_status(init_db(), task_id, "closed")
    _wait_for(lambda: not sup._threads[task_id].is_alive())

    [event] = _events(task_id, "runner_superseded")
    assert event["reason_code"] == "task_over"
    assert event["found_status"] == "closed"
    assert "newer" not in event["summary"]
    snapshot = watch.tick(init_db(), since_event_id=since, announce=False)
    assert "runner_superseded" not in snapshot["new_events"]


# --------------------------------------------------------------------------- #
# A steer during `finishing` has nothing to interrupt
# --------------------------------------------------------------------------- #


def test_an_interrupt_steer_during_finishing_is_queued_and_the_turn_is_kept(
    team, held_turn_end, monkeypatch
):
    from middle_manager.providers.fake import FakeProvider

    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    sup, _ = team
    task_id = _finishing_task(team, held_turn_end)

    steer = sup.steer_task(task_id, "change course")
    assert steer["mode"] == "checkpoint_pending"
    assert "nothing left to interrupt" in steer["note"]
    assert not store.is_runner_superseded(init_db(), _row(task_id)["id"])

    held_turn_end[1].set()
    _wait_for(lambda: bool(_events(task_id, "steer_applied")), timeout=20)
    assert _events(task_id, "worker_done")  # the finished turn is recorded
    assert _events(task_id, "runner_superseded") == []
    assert _events(task_id, "error") == []
    _wait_for(lambda: len(store.task_runners(init_db(), task_id)) == 2)
    _wait_for(lambda: _status(task_id) == "worker_done", timeout=20)


def test_an_interrupt_that_finds_the_output_ended_queues_instead(team, held_turn_end):
    sup, _ = team
    task_id = _finishing_task(team, held_turn_end)
    try:
        conn = init_db()
        # The steer looked before the worker's output ended; the interrupt finds it ended.
        steer = sup._interrupt_steer(conn, store.get_task(conn, task_id), "change course")
        assert steer["mode"] == "checkpoint_pending"
        assert not store.is_runner_superseded(init_db(), _row(task_id)["id"])
    finally:
        _let_go(team, held_turn_end, task_id)
    assert _events(task_id, "worker_done")


# --------------------------------------------------------------------------- #
# Steers sent together, and a steer-resume refused under a live worker
# --------------------------------------------------------------------------- #


def _settle(sup, task_id: int, timeout: float = 60.0) -> None:
    """Wait until no thread, side thread or live row of the task is left, for 1.5 s."""

    def quiet() -> bool:
        side = any(t.is_alive() for t in list(sup._side_threads))
        thread = sup._threads.get(task_id)
        live = store.live_runners_for_task(init_db(), task_id)
        return not side and not live and (thread is None or not thread.is_alive())

    stable, deadline = 0, time.monotonic() + timeout
    while time.monotonic() < deadline and stable < 30:
        stable = stable + 1 if quiet() else 0
        time.sleep(0.05)


def test_a_steer_resume_refused_as_a_duplicate_writes_nothing_over_the_live_worker(team, gates):
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions=gates.hold("turn"), provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))

    # The branch the second of two steers sent together takes: its resume is
    # refused because the first one's worker holds the task.
    sup._resume_after_interrupt(task_id, "a second steer", [])

    assert _status(task_id) == "in_progress"
    assert _events(task_id, "error") == []
    gates.release("turn")
    _wait_for(lambda: _status(task_id) == "worker_done" and _events(task_id, "resumed"), 40)
    _settle(sup, task_id)
    # The live worker's turn is recorded as its own, and the steer rides the next resume.
    assert _events(task_id, "worker_done")
    assert [
        e for e in _events(task_id, "runner_superseded") if e["reason_code"] == "task_over"
    ] == []
    [resumed] = _events(task_id, "resumed")
    assert "a second steer" in resumed["message"]


def test_a_no_worker_status_is_never_written_beside_a_live_runner(team):
    task_id = _done_task(team)
    conn = init_db()
    store.set_task_status(conn, task_id, "in_progress")
    store.register_runner(conn, runner_id="r-live", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-live", status="running")

    assert store.set_status_unless_live(conn, task_id, "worker_stopped") is False
    assert _status(task_id) == "in_progress"
    store.supersede_runners(conn, task_id, reason="resume")  # retired: holds no turn
    assert store.set_status_unless_live(conn, task_id, "worker_stopped") is True
    store.set_task_status(conn, task_id, "closed")
    assert store.set_status_unless_live(conn, task_id, "worker_stopped") is False


def test_a_turn_kept_off_its_task_still_gives_queued_work_its_try(team, held_turn_end, monkeypatch):
    sup, _ = team
    tried = []
    real = sup.retry_deferred_continuations
    monkeypatch.setattr(sup, "retry_deferred_continuations", lambda: tried.append(1) or real())
    task_id = _finishing_task(team, held_turn_end)
    store.set_task_status(init_db(), task_id, "closed")
    _let_go(team, held_turn_end, task_id)

    assert _events(task_id, "runner_superseded")[0]["reason_code"] == "task_over"
    assert tried


def test_a_steer_is_delivered_only_by_a_launch_that_names_it(team):
    sup, _ = team
    task_id = _done_task(team)
    conn = init_db()
    run_id = store.get_task(conn, task_id)["run_id"]

    def add(event_kind, /, **payload):
        return store.append_event(
            conn,
            kind=event_kind,
            payload={"task_id": task_id, **payload},
            run_id=run_id,
            task_id=task_id,
        )

    first = add("steer", mode="checkpoint_pending", message="FIRST")
    second = add("steer", mode="checkpoint_pending", message="SECOND")
    add("continuation_deferred", kind="steer", reason="duplicate", steer_events=[second])
    # The winner's launch is written after both steers and carries only its own.
    add("resumed", message="FIRST", steer_events=[first])

    assert [i for i, _ in sup._pending_checkpoint_steers(conn, task_id)] == [second]
    from middle_manager.supervisor import core

    assert [t for t, _ in core._pending_deferred(conn)] == [task_id]
    add("resumed", message="SECOND", steer_events=[second])
    assert sup._pending_checkpoint_steers(conn, task_id) == []
    assert core._pending_deferred(conn) == []


@pytest.mark.parametrize("i", range(3))
def test_two_interrupt_steers_sent_together_are_both_delivered(i, team, gates, monkeypatch):
    from middle_manager.providers.fake import FakeProvider

    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions="HOLD:30", provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))
    hold = gates.hold("resumed")

    sup.steer_task(task_id, f"FIRST steer {hold}")
    sup.steer_task(task_id, f"SECOND steer {hold}")
    _wait_for(lambda: not any(t.is_alive() for t in list(sup._side_threads)), timeout=60)
    _wait_for(lambda: len(store.live_runners_for_task(init_db(), task_id)) >= 1, timeout=20)
    gates.release("resumed")
    _settle(sup, task_id)

    messages = " ".join(e.get("message", "") for e in _events(task_id, "resumed"))
    assert "FIRST" in messages and "SECOND" in messages
    assert _events(task_id, "error") == []
    over = [e for e in _events(task_id, "runner_superseded") if e["reason_code"] == "task_over"]
    assert over == []
    assert _status(task_id) == "worker_done"


# --------------------------------------------------------------------------- #
# A steer queued as the turn ends is sent, not left behind
# --------------------------------------------------------------------------- #


def test_a_steer_queued_as_the_turn_ends_is_sent_at_once(team, gates):
    sup, added = team
    task_id = sup.dispatch_task(
        repo=added.name, title="live", instructions=gates.hold("turn"), provider="fake"
    )["task_id"]
    _wait_for(lambda: _has_session(task_id))
    about_to_queue, go = threading.Event(), threading.Event()
    real = sup._queue_steer

    def late(conn, task, message, **k):
        about_to_queue.set()
        go.wait(30)
        return real(conn, task, message, **k)

    sup._queue_steer = late
    out = {}
    steering = threading.Thread(target=lambda: out.update(sup.steer_task(task_id, "one more")))
    steering.start()
    # The steer read "a turn is live"; the turn then ends before the steer is written.
    assert about_to_queue.wait(15)
    gates.release("turn")
    _wait_for(lambda: not sup._threads[task_id].is_alive())
    go.set()
    steering.join(15)

    assert out["mode"] == "resume"
    _wait_for(lambda: bool(_events(task_id, "resumed")), timeout=20)
    [resumed] = _events(task_id, "resumed")
    assert resumed["steer_events"] == [out["steer_event"]]
    assert sup._pending_checkpoint_steers(init_db(), task_id) == []
    _settle(sup, task_id)


# --------------------------------------------------------------------------- #
# Only a row this supervisor records is kept from a steer's interrupt
# --------------------------------------------------------------------------- #


def test_a_finishing_row_with_a_gone_owner_and_a_live_worker_is_interrupted(team, monkeypatch):
    from middle_manager.providers.fake import FakeProvider
    from middle_manager.supervisor import procs

    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    task_id = _done_task(team)
    conn = init_db()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
    )
    try:
        store.register_runner(conn, runner_id="r-left", task_id=task_id, provider="fake")
        store.update_runner(
            conn,
            "r-left",
            pid=proc.pid,
            status="running",
            pid_started=procs.process_started(proc.pid),
        )
        # A supervisor killed after the worker's output ended, before it exited.
        store.mark_finishing(conn, "r-left", owner_pid=_dead_pid(), owner_started="long ago")
        store.set_task_status(conn, task_id, "in_progress")
        restarted = Supervisor()

        steer = restarted.steer_task(task_id, "change course")
        assert steer["mode"] == "interrupt_resume"
        assert [r["runner"] for r in steer["superseded_runners"]] == ["r-left"]
        _wait_for(lambda: proc.poll() is not None, timeout=20)  # it was interrupted
        _wait_for(lambda: _status(task_id) == "worker_done" and _events(task_id, "resumed"), 40)
        assert "change course" in _events(task_id, "resumed")[-1]["message"]
        _settle(restarted, task_id)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


# --------------------------------------------------------------------------- #
# Every `mm wait` the turn-end messages name is the task's run, and wakes
# --------------------------------------------------------------------------- #


def test_every_wait_the_messages_name_is_the_run_and_running_it_wakes(
    mm_home, source_repo, held_turn_end, monkeypatch, capsys
):
    import re

    from middle_manager import cli, liveness
    from middle_manager.supervisor.client import SupervisorClient
    from middle_manager.supervisor.server import SupervisorServer

    save_config(
        MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 4))
    )
    added = repos.add_repo(source_repo)
    store.create_run(init_db(), "an earlier run")  # so the task's run is not its id
    srv = SupervisorServer()
    srv.start_background()
    try:
        client = SupervisorClient(srv.socket_path)
        _wait_for(lambda: bool(client.ping().get("ok")))
        sup = srv.supervisor
        monkeypatch.setattr(sup, "STOP_DRAIN_SECONDS", 0.2)
        monkeypatch.setattr(sup, "STOP_KILL_SECONDS", 0.1)
        task_id = sup.dispatch_task(repo=added.name, title="finishing", provider="fake")["task_id"]
        assert held_turn_end[0].wait(15)
        task = store.get_task(init_db(), task_id)
        run_id = task["run_id"]
        assert run_id != task_id

        messages = []
        with pytest.raises(delivery.DeliveryError) as refused:
            delivery.deliver(task_id)
        messages.append(str(refused.value))
        messages.append(delivery.refusal_for_live_worker(task, "status x", action="deliver it"))
        [entry] = health.check(init_db())
        messages.append(health.describe(entry))
        messages.append(liveness.verify(task_id, timeout=1).describe(task_id))
        with pytest.raises(LaunchRefused) as resume_refused:
            sup.resume_task(task_id, "more")
        messages.append(str(resume_refused.value))
        messages.append(sup.stop_task(task_id, reason="closing")["note"])

        named = [re.findall(r"`mm wait (\d+)`", m) for m in messages]
        assert all(len(n) == 1 for n in named), messages
        assert {int(n[0]) for n in named} == {run_id}

        held_turn_end[1].set()
        _wait_for(lambda: _status(task_id) == "worker_done")
        capsys.readouterr()
        code = cli.main(["wait", named[0][0], "--timeout", "5"])
        printed = capsys.readouterr().out
        assert code == 0, printed
        assert "no actionable state" not in printed, printed
        assert "worker_done" in printed, printed
    finally:
        held_turn_end[1].set()
        srv.stop()
