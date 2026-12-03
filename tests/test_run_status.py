"""A run's status follows its tasks, so "running" means something is running."""

from __future__ import annotations

import pytest

from middle_manager import assessments
from middle_manager.state import db, init_db, store


def _run(conn, *statuses: str) -> int:
    run_id = store.create_run(conn, "A goal")
    for n, status in enumerate(statuses):
        task_id = store.add_task(conn, run_id=run_id, title=f"Task {n}")
        store.set_task_status(conn, task_id, status)
    return run_id


def _status(conn, run_id: int) -> str:
    return store.get_run(conn, run_id)["status"]


@pytest.mark.parametrize(
    ("tasks", "status"),
    [
        (["in_progress"], "running"),
        (["requested", "delivered"], "running"),
        (["worker_done", "delivered"], "waiting"),
        (["worker_stopped"], "waiting"),
        (["blocked", "in_progress"], "running"),
        (["needs_recovery", "failed"], "waiting"),
        (["failed", "delivered"], "failed"),
        (["delivered", "closed"], "delivered"),
        (["closed"], "closed"),
        (["cancelled", "closed"], "closed"),
    ],
)
def test_a_run_reads_as_its_tasks_do(mm_home, tasks, status) -> None:
    conn = init_db()
    assert _status(conn, _run(conn, *tasks)) == status


def test_a_finished_run_runs_again_when_a_task_is_added(mm_home) -> None:
    conn = init_db()
    run_id = _run(conn, "delivered")
    assert _status(conn, run_id) == "delivered"
    store.add_task(conn, run_id=run_id, title="One more")
    assert _status(conn, run_id) == "running"


def test_a_run_without_tasks_keeps_its_status(mm_home) -> None:
    conn = init_db()
    run_id = store.create_run(conn, "Nothing yet")
    store.set_run_status(conn, run_id, "completed")
    init_db()
    assert _status(conn, run_id) == "completed"


def test_old_runs_are_corrected_once_and_keep_their_dates(mm_home) -> None:
    conn = init_db()
    ids = {s: _run(conn, s) for s in ("delivered", "failed", "in_progress", "closed")}
    conn.execute("UPDATE runs SET status = 'running', updated_at = '2026-01-01T00:00:00+00:00'")
    conn.execute("PRAGMA user_version = 28")
    conn.commit()
    before = assessments.collect_evidence(conn)
    conn = init_db()
    assert {s: _status(conn, i) for s, i in ids.items()} == {
        "delivered": "delivered",
        "failed": "failed",
        "in_progress": "running",
        "closed": "closed",
    }
    dates = {r["updated_at"] for r in conn.execute("SELECT updated_at FROM runs")}
    assert dates == {"2026-01-01T00:00:00+00:00"}
    after = assessments.collect_evidence(conn)
    assert {k: v for k, v in after.items() if "run" in k} == {
        k: v for k, v in before.items() if "run" in k
    }
    assert db.schema_version(conn) == db.SCHEMA_VERSION
