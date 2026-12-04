"""Every worker launch passes the gates a dispatch does.

A resume, a steer that resumes, and the supervisor's automatic continuations
used to skip the empty-tool-profile refusal, the disk floor and the pool check,
so a worker could be relaunched with no allowed tools at all.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from middle_manager import repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.providers.claude import ALLOWED_TOOLS_ENV
from middle_manager.state import init_db, store
from middle_manager.supervisor.core import Supervisor, SupervisorError


@pytest.fixture
def stopped_claude_task(mm_home, source_repo):
    """A Claude task whose turn ended mid-gate, ready to be resumed."""
    save_config(MMConfig(worker=WorkerCeiling("claude", "sonnet", "medium")))
    added = repos.add_repo(source_repo)
    conn = init_db()
    repo_row = store.get_repo(conn, added.name)
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(
        conn, run_id=run_id, title="half done", repo_id=repo_row["id"], provider="claude"
    )
    store.set_task_status(conn, task_id, "worker_stopped")
    return task_id


def _leases(task_id: int) -> int:
    return (
        init_db().execute("SELECT COUNT(*) FROM leases WHERE task_id = ?", (task_id,)).fetchone()[0]
    )


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def test_a_resume_refuses_a_claude_worker_with_no_tools(stopped_claude_task, monkeypatch):
    monkeypatch.setenv(ALLOWED_TOOLS_ENV, "")
    sup = Supervisor()

    with pytest.raises(SupervisorError) as exc:
        sup.resume_task(stopped_claude_task, "carry on")

    assert "no tools at all" in str(exc.value)
    assert "mm config claude --reset" in str(exc.value)
    # Refused before anything changed: same status, no worktree leased, nothing running.
    assert _status(stopped_claude_task) == "worker_stopped"
    assert _leases(stopped_claude_task) == 0
    assert sup._active_executions() == []


def test_a_steer_that_resumes_is_refused_the_same_way(stopped_claude_task, monkeypatch):
    monkeypatch.setenv(ALLOWED_TOOLS_ENV, "")

    with pytest.raises(SupervisorError) as exc:
        Supervisor().steer_task(stopped_claude_task, "turn left")

    assert "no tools at all" in str(exc.value)
    assert _status(stopped_claude_task) == "worker_stopped"


def test_an_automatic_continuation_is_deferred_with_the_reason(stopped_claude_task, monkeypatch):
    """A queued steer the supervisor delivers itself stays queued and says why."""
    monkeypatch.setenv(ALLOWED_TOOLS_ENV, "")
    conn = init_db()
    task = store.get_task(conn, stopped_claude_task)
    store.append_event(
        conn,
        kind="steer",
        payload={
            "task_id": stopped_claude_task,
            "mode": "checkpoint_pending",
            "message": "turn left",
            "delivery": "append",
        },
        run_id=task["run_id"],
        task_id=stopped_claude_task,
    )

    outcome = Supervisor()._deliver_pending_steers(conn, stopped_claude_task, task["run_id"])

    assert "no tools at all" in outcome["reason"]
    deferred = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'continuation_deferred'",
        (stopped_claude_task,),
    ).fetchall()
    assert "no tools at all" in json.loads(deferred[-1]["payload"])["summary"]
    assert _leases(stopped_claude_task) == 0


def test_a_resume_refuses_below_the_disk_floor(stopped_claude_task, monkeypatch):
    monkeypatch.setenv("MM_MIN_FREE_GB", str(10**9))

    with pytest.raises(SupervisorError) as exc:
        Supervisor().resume_task(stopped_claude_task, "carry on")

    assert "resume refused" in str(exc.value)
    assert "mm worktree prune" in str(exc.value)
    assert _status(stopped_claude_task) == "worker_stopped"
    assert _leases(stopped_claude_task) == 0


def _full_pool(monkeypatch):
    from middle_manager import health

    monkeypatch.setattr(
        health,
        "pool_capacity",
        lambda repo=None, conn=None: {
            "backend": "treehouse",
            "known": True,
            "free_slots": 0,
            "total_slots": 4,
        },
    )


def test_a_resume_that_must_rebuild_its_worktree_needs_a_free_slot(
    stopped_claude_task, monkeypatch
):
    _full_pool(monkeypatch)

    with pytest.raises(SupervisorError) as exc:
        Supervisor().resume_task(stopped_claude_task, "carry on")

    assert "no free slot" in str(exc.value)
    assert _status(stopped_claude_task) == "worker_stopped"
    assert _leases(stopped_claude_task) == 0


def test_a_resume_into_its_own_worktree_does_not_need_a_free_slot(
    stopped_claude_task, monkeypatch, tmp_path
):
    """The pool check is about a new checkout; a worktree on disk takes no slot."""
    _full_pool(monkeypatch)
    worktree = tmp_path / "still-here"
    worktree.mkdir()
    store.update_task_fields(init_db(), stopped_claude_task, worktree_path=str(worktree))

    with pytest.raises(SupervisorError) as exc:
        Supervisor().resume_task(stopped_claude_task, "carry on")

    # It gets past the gates and fails later, on the lease this test never made.
    assert "no free slot" not in str(exc.value)
    assert Path(worktree).is_dir()
