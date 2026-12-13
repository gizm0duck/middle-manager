"""Hermetic end-to-end test of the fake provider through the runner guardian."""

from __future__ import annotations

import os

import pytest

from middle_manager import repos
from middle_manager.providers.base import TaskSpec
from middle_manager.providers.fake import FakeProvider
from middle_manager.state import init_db, store
from middle_manager.supervisor.runner import RunnerGuardian
from middle_manager.worktree import LeaseManager


def _dispatch_spec(source_repo, instructions=""):
    added = repos.add_repo(source_repo)
    conn = init_db()
    run_id = store.create_run(conn, "demo")
    repo_row = store.get_repo(conn, added.name)
    task_id = store.add_task(
        conn, run_id=run_id, title="do work", repo_id=repo_row["id"], provider="fake"
    )
    lease = LeaseManager(backend="git").acquire(
        repo_path=added.local_path, repo_id=repo_row["id"], task_id=task_id
    )
    spec = TaskSpec(
        task_id=task_id,
        title="do work",
        instructions=instructions,
        worktree_path=lease.worktree_path,
        base_sha=lease.base_sha or "",
        provider="fake",
        run_id=run_id,
    )
    return spec, run_id, task_id


@pytest.mark.integration
def test_fake_worker_completes_and_commits(mm_home, source_repo) -> None:
    spec, run_id, task_id = _dispatch_spec(source_repo)
    result = RunnerGuardian(FakeProvider()).run(spec)

    assert result.status == "completed"
    assert result.head_sha
    assert result.session_id
    assert os.path.exists(os.path.join(spec.worktree_path, f"mm-fake-{task_id}.txt"))

    conn = init_db()
    assert store.get_task(conn, task_id)["status"] == "worker_done"
    assert store.usage_totals(conn, run_id)["input_tokens"] == 250
    # A durable session id was recorded.
    sess = conn.execute("SELECT * FROM sessions WHERE task_id = ?", (task_id,)).fetchone()
    assert sess["provider_session_id"] == result.session_id


@pytest.mark.integration
def test_fake_worker_blocked_path(mm_home, source_repo) -> None:
    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="ASK: which API?")
    result = RunnerGuardian(FakeProvider()).run(spec)
    assert result.status == "blocked"
    assert "which API" in (result.question or "")
    conn = init_db()
    assert store.get_task(conn, task_id)["status"] == "blocked"
    kinds = [e["kind"] for e in store.actionable_events(conn, run_id)]
    assert "question" in kinds


@pytest.mark.integration
def test_fake_worker_failure_is_not_silent_success(mm_home, source_repo) -> None:
    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="FAIL")
    result = RunnerGuardian(FakeProvider()).run(spec)
    assert result.status == "failed"
    conn = init_db()
    assert store.get_task(conn, task_id)["status"] == "failed"


def _status(task_id):
    return store.get_task(init_db(), task_id)["status"]


def _superseded_events(task_id):
    import json

    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = 'runner_superseded'",
            (task_id,),
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


def test_a_launch_for_a_task_closed_while_it_leased_never_starts(mm_home, source_repo) -> None:
    """A close that lands before the worker starts ends the launch and frees its slot."""
    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="HOLD:30")
    store.set_task_status(init_db(), task_id, "closed")

    result = RunnerGuardian(FakeProvider()).run(spec)

    assert result.status == "failed" and "not started" in result.summary
    assert _status(task_id) == "closed"
    [retired] = _superseded_events(task_id)
    assert retired["started"] is False and retired["lease_released"] is True
    assert not os.path.exists(spec.worktree_path)
    assert not store.live_runners_for_task(init_db(), task_id)


def test_a_launch_stopped_while_it_was_starting_never_starts(
    mm_home, source_repo, monkeypatch
) -> None:
    from middle_manager.supervisor import runner as runner_mod

    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="HOLD:30")
    real_env = runner_mod.worker_env

    def stop_arrives(*args, **kwargs):
        # `mm task close` asks the supervisor to stop the task while it is starting.
        store.supersede_runners(init_db(), task_id, reason="task closed")
        return real_env(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "worker_env", stop_arrives)
    guardian = RunnerGuardian(FakeProvider())
    result = guardian.run(spec)

    assert "not started" in result.summary and guardian.superseded
    assert _status(task_id) != "in_progress"
    assert _superseded_events(task_id)[0]["started"] is False


@pytest.mark.integration
def test_a_close_landing_as_the_worker_starts_stops_it_at_once(
    mm_home, source_repo, monkeypatch
) -> None:
    import subprocess as sp
    import time

    from middle_manager.supervisor import runner as runner_mod

    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="HOLD:30")
    real_popen = sp.Popen

    def popen_then_close(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        # The worker itself, not a git call (one with a time limit has a session too).
        if kwargs.get("start_new_session") and os.path.basename(args[0][0]) != "git":
            store.set_task_status(init_db(), task_id, "closed")
        return proc

    monkeypatch.setattr(runner_mod.subprocess, "Popen", popen_then_close)
    started = time.monotonic()
    RunnerGuardian(FakeProvider()).run(spec)

    assert time.monotonic() - started < 10  # killed, not held for 30 seconds
    assert _status(task_id) == "closed"
    [retired] = _superseded_events(task_id)
    assert "started" not in retired  # it did start, and was retired when it ended
    kinds = [e["kind"] for e in store.actionable_events(init_db(), run_id)]
    assert "worker_done" not in kinds and "error" not in kinds


@pytest.mark.integration
def test_a_merge_recorded_as_the_worker_starts_keeps_delivered(
    mm_home, source_repo, monkeypatch
) -> None:
    """`delivered` is not kept by the status write itself, so the launch must not write."""
    import subprocess as sp
    import time

    from middle_manager.supervisor import runner as runner_mod

    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="HOLD:30")
    real_popen = sp.Popen

    def popen_then_deliver(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        # The worker itself, not a git call (one with a time limit has a session too).
        if kwargs.get("start_new_session") and os.path.basename(args[0][0]) != "git":
            store.set_task_status(init_db(), task_id, "delivered")
        return proc

    monkeypatch.setattr(runner_mod.subprocess, "Popen", popen_then_deliver)
    started = time.monotonic()
    guardian = RunnerGuardian(FakeProvider())
    guardian.run(spec)

    assert time.monotonic() - started < 10
    assert _status(task_id) == "delivered"
    assert guardian.superseded
    assert _superseded_events(task_id)
    kinds = [e["kind"] for e in store.actionable_events(init_db(), run_id)]
    assert "worker_done" not in kinds and "error" not in kinds


@pytest.mark.integration
def test_a_worker_that_fills_its_stderr_pipe_does_not_hang_the_runner(mm_home, source_repo) -> None:
    """stderr is drained while stdout is read, so a chatty CLI cannot deadlock the runner.

    Reading stdout to EOF first left a worker blocked writing to a full stderr pipe
    and the runner blocked reading stdout: the task stayed in progress forever.
    """
    import threading

    class Chatty(FakeProvider):
        def start(self, spec):
            script = (
                "import sys; sys.stderr.buffer.write(b'\\xff\\xfe not utf-8\\n'); "
                "sys.stderr.write('x' * 400_000 + '\\nthe last words\\n'); "
                "sys.stderr.flush(); print('{}')"
            )
            return ["python3", "-c", script]

    spec, run_id, task_id = _dispatch_spec(source_repo, instructions="FAIL")
    outcome: dict = {}
    thread = threading.Thread(
        target=lambda: outcome.setdefault("result", RunnerGuardian(Chatty()).run(spec)),
        daemon=True,
    )
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), "the runner deadlocked on a full stderr pipe"
    assert outcome["result"].status == "failed"
    conn = init_db()
    error = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'error'", (task_id,)
    ).fetchone()
    assert "the last words" in error["payload"], "the stderr tail still reaches the event"
