"""Every writer that ends a working task writes its status and its event in one transaction.

The rule a turn's end follows (`store.end_turn`), held by the writers that wrote
the status, committed it, and appended the event that says why in a second
commit: the three dispatch failures, the shutdown sweep of launches that never
started, the per-minute orphan mark and `mm reconcile`. Between the two commits a
reader saw the new status without its reason; `mm wait` there answered "nothing
new, all finished". Each test watches the event's insert: inside the transaction
the new status is there, and another connection still sees the old one.
"""

from __future__ import annotations

import subprocess
import threading

import pytest

from middle_manager import preflight, repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.state import init_db, store
from middle_manager.supervisor import core
from middle_manager.supervisor.core import Supervisor, SupervisorError
from middle_manager.worktree import LeaseError, LeaseManager


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def _kinds(task_id: int) -> list[str]:
    rows = init_db().execute("SELECT kind FROM events WHERE task_id = ? ORDER BY id", (task_id,))
    return [r["kind"] for r in rows]


@pytest.fixture
def seen(monkeypatch):
    """What the insert of each watched event saw, inside its transaction and outside it."""
    out: list[tuple[str, str, str]] = []
    real = store._insert_event

    def watch(conn, event):
        task_id = event.task_id
        if task_id is not None and event.kind in ("error", "preflight_refused", "worker_stopped"):
            out.append((event.kind, store.get_task(conn, task_id)["status"], _status(int(task_id))))
        return real(conn, event)

    monkeypatch.setattr(store, "_insert_event", watch)
    return out


@pytest.fixture
def team(mm_home, source_repo):
    save_config(
        MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 4))
    )
    return Supervisor(), repos.add_repo(source_repo)


def _last_task() -> int:
    return int(init_db().execute("SELECT id FROM tasks ORDER BY id DESC LIMIT 1").fetchone()["id"])


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    return proc.pid


def _orphan(conn) -> tuple[int, int]:
    """A task `in_progress` whose worker is gone and whose runner row nobody holds."""
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="left behind")
    store.set_task_status(conn, task_id, "in_progress")
    runner = f"old-{task_id}"
    store.register_runner(conn, runner_id=runner, task_id=task_id, provider="fake")
    store.update_runner(conn, runner, pid=_dead_pid(), status="running")
    return run_id, task_id


# --------------------------------------------------------------------------- #
# The dispatch failures
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_no_worktree_lease_writes_failed_with_its_error(team, seen, monkeypatch):
    sup, added = team

    def no_lease(self, **kwargs):
        raise LeaseError("pool exhausted")

    monkeypatch.setattr(LeaseManager, "acquire", no_lease)
    with pytest.raises(SupervisorError, match="no worktree lease"):
        sup.dispatch_task(repo=added.name, title="never starts", provider="fake")
    assert seen == [("error", "failed", "requested")]
    assert _status(_last_task()) == "failed"


@pytest.mark.integration
def test_a_start_branch_that_fails_writes_failed_with_its_error(team, seen, monkeypatch):
    sup, added = team

    def no_branch(*args, **kwargs):
        raise SupervisorError("cannot start from branch feature/base")

    monkeypatch.setattr(core, "_start_from_branch", no_branch)
    with pytest.raises(SupervisorError, match="cannot start from branch"):
        sup.dispatch_task(
            repo=added.name, title="never starts", provider="fake", base="feature/base"
        )
    assert seen == [("error", "failed", "requested")]
    assert _status(_last_task()) == "failed"


@pytest.mark.integration
def test_a_lease_preflight_refusal_writes_failed_with_its_reason(team, seen, monkeypatch):
    sup, added = team
    refusal = preflight.LeaseRefusal(message="not on the base", expected="aaa", actual="bbb")
    monkeypatch.setattr(preflight, "lease_refusal", lambda *a, **k: refusal)
    with pytest.raises(SupervisorError, match="dispatch refused"):
        sup.dispatch_task(repo=added.name, title="never starts", provider="fake")
    assert seen == [("preflight_refused", "failed", "requested")]
    assert _status(_last_task()) == "failed"


# --------------------------------------------------------------------------- #
# The shutdown sweep of launches that never started
# --------------------------------------------------------------------------- #


def _launch_in_flight(sup: Supervisor, task_id: int) -> None:
    with sup._lock:
        sup._executions["held"] = core._Execution(token="held", task_id=task_id)


def test_the_sweep_writes_worker_stopped_with_its_event(mm_home, seen):
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="still launching")
    sup = Supervisor()
    _launch_in_flight(sup, task_id)

    assert sup._record_launches_cut_short() == [task_id]
    assert seen == [("worker_stopped", "worker_stopped", "requested")]
    assert _kinds(task_id) == ["worker_stopped"]


def test_the_sweep_says_nothing_over_a_task_closed_meanwhile(mm_home, seen):
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="closed while launching")
    store.set_task_status(conn, task_id, "closed")
    sup = Supervisor()
    _launch_in_flight(sup, task_id)

    sup._record_launches_cut_short()
    # A lost compare-and-set writes neither the status nor the event.
    assert _status(task_id) == "closed"
    assert seen == [] and "worker_stopped" not in _kinds(task_id)


# --------------------------------------------------------------------------- #
# The orphan mark and `mm reconcile`
# --------------------------------------------------------------------------- #


def test_the_orphan_mark_writes_needs_recovery_with_its_error(mm_home, seen):
    _run_id, task_id = _orphan(init_db())
    assert Supervisor().mark_orphans()
    assert seen == [("error", "needs_recovery", "in_progress")]
    assert _status(task_id) == "needs_recovery"


def test_reconcile_writes_needs_recovery_with_its_error(mm_home, seen):
    _run_id, task_id = _orphan(init_db())
    assert Supervisor().reconcile()["reconciled"]
    assert seen == [("error", "needs_recovery", "in_progress")]
    assert _status(task_id) == "needs_recovery"


def test_a_wait_across_the_orphan_mark_hears_its_error(mm_home, monkeypatch):
    """The wait polls while the mark's write is open, and answers once it commits."""
    run_id, _task_id = _orphan(init_db())
    sup = Supervisor()
    inside, looked = threading.Event(), threading.Event()
    real_insert, real_events = store._insert_event, store.actionable_events

    def insert(conn, event):
        if event.kind == "error":
            inside.set()
            # Held until the wait has looked at least once; a hold that times out fails.
            assert looked.wait(10), "the wait never looked while the orphan mark was held"
        return real_insert(conn, event)

    def events(conn, run_id_):
        rows = real_events(conn, run_id_)
        if inside.is_set():
            looked.set()
        return rows

    monkeypatch.setattr(store, "_insert_event", insert)
    monkeypatch.setattr(store, "actionable_events", events)
    box: dict = {}
    waiter = threading.Thread(target=lambda: box.update(sup.wait_actionable(run_id, timeout=10)))
    waiter.start()
    sup.mark_orphans()
    waiter.join(15)

    assert looked.is_set(), "the wait looked while the mark was being written"
    assert "timed_out" not in box
    assert [e["kind"] for e in box["actionable"]] == ["error"]
    assert box["all_terminal"] is True
