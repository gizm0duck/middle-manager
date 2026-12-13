"""Event seqs stay unique per run, and `mm wait` settles once no worker is on the run."""

from __future__ import annotations

import threading

import pytest

from middle_manager import cli
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.core import Supervisor


def test_concurrent_writers_never_share_a_seq(mm_home) -> None:
    """A `mm wait --after-seq` cursor skips a second event that shares a seq."""
    conn = init_db()
    run_id = store.create_run(conn, "busy run")
    writers, per_writer = 8, 25
    start = threading.Barrier(writers)

    def write() -> None:
        own = init_db()  # every runner thread and CLI process has its own connection
        start.wait()
        for i in range(per_writer):
            store.append_event(own, kind="worker_item.x", payload={"i": i}, run_id=run_id)
        own.close()

    threads = [threading.Thread(target=write) for _ in range(writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    seqs = [r["seq"] for r in conn.execute("SELECT seq FROM events WHERE run_id = ?", (run_id,))]
    assert sorted(seqs) == list(range(1, writers * per_writer + 1))


def test_seq_counts_per_run_and_for_events_with_no_run(mm_home) -> None:
    conn = init_db()
    a, b = store.create_run(conn, "a"), store.create_run(conn, "b")
    for run_id in (a, b, a, None, None):
        store.append_event(conn, kind="error", payload={}, run_id=run_id)
    rows = conn.execute("SELECT run_id, seq FROM events ORDER BY id").fetchall()
    assert [(r["run_id"], r["seq"]) for r in rows] == [
        (a, 1),
        (b, 1),
        (a, 2),
        (None, 1),
        (None, 2),
    ]


@pytest.mark.parametrize("status", ["worker_stopped", "needs_recovery", "failed", "worker_done"])
def test_wait_settles_once_no_worker_is_on_the_run(mm_home, status) -> None:
    conn = init_db()
    run_id = store.create_run(conn, "settled")
    task = store.add_task(conn, run_id=run_id, title="waits on the manager")
    store.set_task_status(conn, task, status)

    waited = Supervisor().wait_actionable(run_id, timeout=5)
    assert waited["all_terminal"] is True, waited
    assert "timed_out" not in waited, waited


@pytest.mark.parametrize("status", ["requested", "in_progress"])
def test_wait_keeps_waiting_while_a_worker_is_on_the_run(mm_home, status) -> None:
    conn = init_db()
    run_id = store.create_run(conn, "running")
    task = store.add_task(conn, run_id=run_id, title="being worked")
    store.set_task_status(conn, task, status)

    waited = Supervisor().wait_actionable(run_id, timeout=0.3)
    assert waited.get("timed_out") is True, waited


def test_reconcile_reports_a_supervisor_error_instead_of_nothing_to_do(
    mm_home, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(SupervisorClient, "reconcile", lambda self: {"ok": False, "error": "boom"})
    assert cli.main(["reconcile"]) == 1
    out, err = capsys.readouterr()
    assert "nothing to reconcile" not in out
    assert "reconcile failed: boom" in err


def test_wait_never_says_nothing_new_all_finished_when_a_turn_ends_mid_look(
    mm_home, monkeypatch
) -> None:
    """A turn that ends between the events read and the terminal read is still news.

    `wait_actionable` used to read the events, then whether the run was terminal,
    in two looks. A worker whose ending committed between them was missed by the
    first look and counted by the second: `{"actionable": [], "all_terminal": True}`,
    "nothing new, all finished", at the moment it finished with news.
    """
    conn = init_db()
    run_id = store.create_run(conn, "racing")
    task = store.add_task(conn, run_id=run_id, title="finishing now")
    store.set_task_status(conn, task, "in_progress")

    real = store.actionable_events
    ended = threading.Event()

    def read_then_end_the_turn(conn, run_id_):
        rows = real(conn, run_id_)
        if not ended.is_set():
            ended.set()  # the turn ends after this read, before the terminal read
            own = init_db()
            assert store.end_turn(
                own,
                task_id=task,
                runner_id=None,
                status="worker_done",
                exit_code=0,
                events=[store.NewEvent("worker_done", {"summary": "done"}, run_id, task)],
            )
            own.close()
        return rows

    monkeypatch.setattr(store, "actionable_events", read_then_end_the_turn)

    waited = Supervisor().wait_actionable(run_id, timeout=5)

    assert ended.is_set()
    assert "timed_out" not in waited
    assert [e["kind"] for e in waited["actionable"]] == ["worker_done"]
    assert waited["all_terminal"] is True
