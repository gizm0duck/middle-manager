"""Every worker launch passes the gates a dispatch does.

A resume, a steer that resumes, and the supervisor's automatic continuations
used to skip the empty-tool-profile refusal, the disk floor and the pool check,
so a worker could be relaunched with no allowed tools at all.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections import namedtuple
from pathlib import Path

import pytest

from middle_manager import repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.providers.claude import ALLOWED_TOOLS_ENV
from middle_manager.providers.fake import FakeProvider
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


# --------------------------------------------------------------------------- #
# Batch 13: the gates come first, say once, and can be got through
# --------------------------------------------------------------------------- #

Usage = namedtuple("Usage", "total used free")


def _free_gb(monkeypatch, *values: float) -> None:
    """The disk reports these free figures in turn, the last one from then on."""
    figures = list(values)

    def usage(_path):
        value = figures.pop(0) if len(figures) > 1 else figures[0]
        return Usage(100e9, 100e9 - value * 1e9, value * 1e9)

    monkeypatch.setattr(shutil, "disk_usage", usage)


def _wait_for(predicate, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("timed out waiting")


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


@pytest.fixture
def team(mm_home, source_repo):
    save_config(
        MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 2))
    )
    added = repos.add_repo(source_repo)
    return Supervisor(), added


def _settled(supervisor) -> None:
    """Every runner thread has finished recording its turn.

    A thread still recording when the test ends goes on writing to whatever
    database the next test points ``MM_HOME`` at.
    """
    _wait_for(lambda: not any(t.is_alive() for t in list(supervisor._threads.values())))


def _finished_task(supervisor, added) -> int:
    task_id = supervisor.dispatch_task(
        repo=added.name, title="quick", instructions="", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) in ("worker_done", "worker_stopped", "failed"))
    _wait_for(lambda: supervisor._active_executions() == [])
    _settled(supervisor)
    return task_id


def _queue_steer(task_id: int) -> None:
    conn = init_db()
    task = store.get_task(conn, task_id)
    store.append_event(
        conn,
        kind="steer",
        payload={
            "task_id": task_id,
            "mode": "checkpoint_pending",
            "message": "turn left",
            "delivery": "append",
        },
        run_id=task["run_id"],
        task_id=task_id,
    )


@pytest.mark.integration
def test_an_interrupt_steer_is_refused_before_the_turn_is_interrupted(team, monkeypatch):
    """The resume an interrupt promises is gated first, so a refusal kills nothing."""
    supervisor, added = team
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    task_id = supervisor.dispatch_task(
        repo=added.name, title="interruptible", instructions="HOLD:8", provider="fake"
    )["task_id"]
    # Running: the runner is registered and the worker started (`in_progress` is
    # written once its process exists, a moment after the runner row).
    _wait_for(lambda: _live(task_id) and _status(task_id) == "in_progress")
    _free_gb(monkeypatch, 0.2)  # below even the hard floor of a launch into its worktree

    with pytest.raises(SupervisorError) as exc:
        supervisor.steer_task(task_id, "turn left")

    assert "steer refused" in str(exc.value)
    assert _live(task_id)  # the turn is still running
    assert _status(task_id) == "in_progress"
    assert _events(task_id, "steer") == []
    supervisor.stop_task(task_id, reason="test over")


@pytest.mark.integration
def test_a_disk_refusal_is_said_once_while_the_free_space_drifts(team, monkeypatch):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    _queue_steer(task_id)
    # No worktree on disk: the full floor applies, and every retry sees new figures.
    _without_worktree(task_id)
    _free_gb(monkeypatch, 4.31, 4.18, 4.02, 3.94, 3.90)
    monkeypatch.delenv("MM_MIN_FREE_GB", raising=False)  # the configured 5 GB applies
    conn = init_db()
    task = store.get_task(conn, task_id)

    supervisor._deliver_pending_steers(conn, task_id, task["run_id"])
    for _ in range(4):
        supervisor.retry_deferred_continuations()

    deferred = _events(task_id, "continuation_deferred")
    assert len(deferred) == 1
    assert deferred[0]["reason_code"] == "disk"
    # The supervisor never walks the worktrees to measure what prune would reclaim.
    assert "would reclaim" not in deferred[0]["reason"]
    # An automatic continuation has no command line to put an override on.
    assert "in front of the same command" not in deferred[0]["reason"]
    assert "mm config health --min-free-gb" in deferred[0]["reason"]


@pytest.mark.integration
def test_a_launch_into_its_own_worktree_needs_only_the_hard_floor(team, monkeypatch):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    assert Path(store.get_task(init_db(), task_id)["worktree_path"]).is_dir()
    _free_gb(monkeypatch, 3.0)  # under the 5 GB floor, over the 1 GB hard floor

    resumed = supervisor.resume_task(task_id, "carry on")

    assert resumed["status"] == "in_progress"
    _wait_for(lambda: supervisor._active_executions() == [])
    _free_gb(monkeypatch, 0.5)
    with pytest.raises(SupervisorError) as exc:
        supervisor.resume_task(task_id, "carry on")
    assert "even a launch into the existing worktree needs 1 GB" in str(exc.value)


def test_a_new_worktree_needs_the_full_floor(stopped_claude_task, monkeypatch):
    _free_gb(monkeypatch, 3.0)

    with pytest.raises(SupervisorError) as exc:
        Supervisor().resume_task(stopped_claude_task, "carry on")

    message = str(exc.value)
    assert "a new worktree checkout and dependency install need 5 GB" in message
    assert "`MM_MIN_FREE_GB=<gb>` in front of the same command" in message
    assert "mm config health --min-free-gb" in message
    assert _leases(stopped_claude_task) == 0


def _without_worktree(task_id: int) -> None:
    """The task's worktree is gone, so a resume rebuilds it and the full floor applies."""
    conn = init_db()
    task = store.get_task(conn, task_id)
    shutil.rmtree(task["worktree_path"])
    base = conn.execute("SELECT local_path FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    subprocess.run(["git", "-C", base[0], "worktree", "prune"], check=True, capture_output=True)


@pytest.mark.integration
def test_the_persons_floor_travels_with_the_request(team, monkeypatch):
    """`MM_MIN_FREE_GB=... mm resume` works although the check runs in the supervisor."""
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    _without_worktree(task_id)
    _free_gb(monkeypatch, 3.0)
    monkeypatch.setenv("MM_MIN_FREE_GB", "50")  # the supervisor's own environment

    with pytest.raises(SupervisorError) as exc:
        supervisor.resume_task(task_id, "carry on")
    assert "need 50 GB (MM_MIN_FREE_GB in the supervisor's environment)" in str(exc.value)

    resumed = supervisor.resume_task(task_id, "carry on", min_free_gb="2")
    assert resumed["status"] == "in_progress"
    _wait_for(lambda: supervisor._active_executions() == [])


def test_the_client_sends_the_callers_floor_with_every_launch(monkeypatch):
    from middle_manager.supervisor import client as client_mod

    sent: list[dict] = []

    class Sock:
        def settimeout(self, _t):
            pass

        def connect(self, _path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(client_mod.socket, "socket", lambda *a: Sock())
    monkeypatch.setattr(client_mod, "send_request", lambda _s, request: sent.append(request) or {})
    monkeypatch.setenv("MM_MIN_FREE_GB", "2")
    client = client_mod.SupervisorClient("/nowhere.sock")

    client.resume_task(7, "go")
    client.steer_task(7, "go")
    client.answer_question(7, "yes")
    client.dispatch_task(repo="r", title="t")
    client.task_status(7)

    assert [r.get("min_free_gb") for r in sent] == ["2", "2", "2", "2", None]


@pytest.mark.integration
def test_the_standing_floor_is_a_config_key(team, monkeypatch):
    from middle_manager import cli
    from middle_manager.config import load_config

    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    _without_worktree(task_id)
    monkeypatch.delenv("MM_MIN_FREE_GB", raising=False)
    assert cli.main(["config", "health", "--min-free-gb", "2"]) == 0
    assert load_config().health.min_free_gb == 2.0
    _free_gb(monkeypatch, 1.5)

    with pytest.raises(SupervisorError) as exc:
        supervisor.resume_task(task_id, "carry on")
    assert "need 2 GB (config health.min_free_gb)" in str(exc.value)

    _free_gb(monkeypatch, 3.0)
    assert supervisor.resume_task(task_id, "carry on")["status"] == "in_progress"
    _wait_for(lambda: supervisor._active_executions() == [])


@pytest.mark.integration
def test_force_unreviewed_is_recorded_only_when_the_launch_is_admitted(team, monkeypatch):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    conn = init_db()
    task = store.get_task(conn, task_id)
    store.append_event(
        conn,
        kind="worker_progress",
        payload={"task_id": task_id, "phase": "plan", "summary": "the plan"},
        run_id=task["run_id"],
        task_id=task_id,
    )
    _free_gb(monkeypatch, 0.2)

    with pytest.raises(SupervisorError):
        supervisor.resume_task(task_id, "go", force_unreviewed="in a hurry")
    with pytest.raises(SupervisorError):
        supervisor.steer_task(task_id, "go", force_unreviewed="in a hurry")

    assert _events(task_id, "plan_review_forced") == []


def test_a_duplicate_resume_says_live_execution_before_any_gate(team, monkeypatch):
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="long", instructions="HOLD:5", provider="fake"
    )["task_id"]
    _wait_for(lambda: _live(task_id))
    _free_gb(monkeypatch, 0.2)

    with pytest.raises(SupervisorError) as exc:
        supervisor.resume_task(task_id, "go")

    assert "live execution" in str(exc.value)
    assert "GB free" not in str(exc.value)
    supervisor.stop_task(task_id, reason="test over")


@pytest.mark.integration
def test_a_closed_task_says_closed_before_any_gate(team, monkeypatch):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    store.set_task_status(init_db(), task_id, "closed")
    _free_gb(monkeypatch, 0.2)

    for launch in (supervisor.resume_task, supervisor.steer_task):
        with pytest.raises(SupervisorError) as exc:
            launch(task_id, "go")
        assert "is closed" in str(exc.value)


def test_dispatch_refuses_below_the_floor_and_into_a_full_pool(team, monkeypatch):
    supervisor, added = team
    _free_gb(monkeypatch, 0.2)
    with pytest.raises(SupervisorError) as exc:
        supervisor.dispatch_task(repo=added.name, title="t", instructions="", provider="fake")
    assert "dispatch refused" in str(exc.value)

    _free_gb(monkeypatch, 500.0)
    _full_pool(monkeypatch)
    with pytest.raises(SupervisorError) as exc:
        supervisor.dispatch_task(repo=added.name, title="t", instructions="", provider="fake")
    assert "no free slot" in str(exc.value)
    assert init_db().execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_the_tools_gate_names_the_environment_when_that_is_what_is_empty(
    stopped_claude_task, monkeypatch
):
    monkeypatch.setenv(ALLOWED_TOOLS_ENV, "")
    with pytest.raises(SupervisorError) as exc:
        Supervisor().resume_task(stopped_claude_task, "carry on")
    assert "in the supervisor's environment" in str(exc.value)
    assert "mm config claude --reset" not in str(exc.value)


def test_the_tools_gate_names_the_config_when_that_is_what_is_empty(
    stopped_claude_task, monkeypatch
):
    from middle_manager.config import load_config

    monkeypatch.delenv(ALLOWED_TOOLS_ENV, raising=False)
    cfg = load_config()
    cfg.claude.allowed_tools = []
    save_config(cfg)
    with pytest.raises(SupervisorError) as exc:
        Supervisor().resume_task(stopped_claude_task, "carry on")
    assert "config claude.allowed_tools is empty" in str(exc.value)
    assert "mm config claude --reset" in str(exc.value)


@pytest.mark.integration
def test_a_codex_worker_is_not_held_to_the_claude_tools_gate(team, monkeypatch):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    store.update_task_fields(init_db(), task_id, provider="codex")
    monkeypatch.setenv(ALLOWED_TOOLS_ENV, "")

    try:
        supervisor.resume_task(task_id, "carry on")
    except SupervisorError as exc:  # codex is not installed here; only the gate matters
        assert "no tools at all" not in str(exc)
    _wait_for(lambda: supervisor._active_executions() == [])


@pytest.mark.integration
def test_an_answer_and_a_stored_answer_meet_the_gates(team, monkeypatch):
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions="ASK:which way?", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) not in ("queued", "in_progress", "starting"))
    _wait_for(lambda: supervisor._active_executions() == [])
    _free_gb(monkeypatch, 0.2)

    with pytest.raises(SupervisorError) as exc:
        supervisor.answer_question(task_id, "left")
    assert "resume refused" in str(exc.value)

    conn = init_db()
    outcome = supervisor._deliver_stored_answer(
        conn,
        task_id=task_id,
        run_id=store.get_task(conn, task_id)["run_id"],
        question="which way?",
        answer="left",
        decision_id=None,
        scope="run",
    )
    assert outcome["reason_code"] == "disk"
    assert _events(task_id, "continuation_deferred")[-1]["kind"] == "answer"


def test_a_refused_steer_says_the_message_was_not_queued(monkeypatch, capsys):
    from middle_manager import cli
    from middle_manager.supervisor import client as client_mod

    monkeypatch.setattr(
        client_mod.SupervisorClient,
        "steer_task",
        lambda self, *a, **k: {"ok": False, "error": "resume refused: disk", "code": "disk"},
    )
    monkeypatch.setattr(
        "middle_manager.preflight.reclaim_hint", lambda: "`mm worktree prune` would reclaim 3 GB"
    )

    code = cli.main(["steer", "7", "--message", "turn left"])

    err = capsys.readouterr().err
    assert code == 1
    assert "Your message was not queued" in err
    # Only a person asking pays for the reclaimable figure.
    assert "would reclaim 3 GB" in err


# --------------------------------------------------------------------------- #
# Batch 18: said once per deferral, a fixed hard floor, forced after the launch
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_second_deferral_for_the_same_reason_after_a_launch_is_said(team, monkeypatch):
    """Said once per deferral: a launch between two refusals ends the first episode."""
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    conn = init_db()
    run_id = store.get_task(conn, task_id)["run_id"]
    _queue_steer(task_id)
    _free_gb(monkeypatch, 0.2)
    supervisor._deliver_pending_steers(conn, task_id, run_id)
    assert len(_events(task_id, "continuation_deferred")) == 1
    _free_gb(monkeypatch, 9.0)
    assert supervisor.retry_deferred_continuations() != []
    _wait_for(lambda: _status(task_id) in ("worker_done", "worker_stopped", "failed"))
    _settled(supervisor)

    _queue_steer(task_id)  # a later steer meets the same gate
    _free_gb(monkeypatch, 0.2)
    supervisor._deliver_pending_steers(conn, task_id, run_id)

    deferred = _events(task_id, "continuation_deferred")
    assert len(deferred) == 2
    assert deferred[-1]["reason_code"] == "disk"
    _free_gb(monkeypatch, 9.0)
    assert [c["task_id"] for c in supervisor.retry_deferred_continuations()] == [task_id]
    _settled(supervisor)


@pytest.mark.integration
@pytest.mark.parametrize("value", ["0", "-3", "nan", "inf", "junk", 0, -1.0])
def test_a_floor_override_never_removes_the_hard_floor_and_bad_values_are_refused(
    team, monkeypatch, value
):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    _without_worktree(task_id)  # the launch needs a new worktree: the full floor
    _free_gb(monkeypatch, 0.01)

    with pytest.raises(SupervisorError) as exc:
        supervisor.resume_task(task_id, "go", min_free_gb=value)

    message = str(exc.value)
    if value in ("0", 0):
        assert "need 1 GB" in message  # lowered to the hard floor, never below it
    else:
        assert "a disk floor must be a number of GB, zero or more" in message
    assert _events(task_id, "resumed") == []
    _settled(supervisor)


@pytest.mark.integration
def test_the_hard_floor_holds_for_a_resume_into_its_own_worktree(team, monkeypatch):
    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    _free_gb(monkeypatch, 0.5)

    with pytest.raises(SupervisorError, match="needs 1 GB"):
        supervisor.resume_task(task_id, "go", min_free_gb="0")


def test_a_bad_floor_is_refused_at_the_cli_before_it_is_sent(monkeypatch):
    from middle_manager import cli
    from middle_manager.supervisor import client as client_mod

    sent = []
    monkeypatch.setattr(
        client_mod, "send_request", lambda sock, request: sent.append(request), raising=False
    )
    monkeypatch.setenv("MM_MIN_FREE_GB", "nan")
    resp = client_mod.SupervisorClient("/nonexistent.sock")._call(
        {"cmd": "resume_task", "task_id": 1}
    )
    assert resp["ok"] is False and resp["code"] == "floor"
    assert sent == []
    with pytest.raises(SystemExit):
        cli.main(["config", "health", "--min-free-gb", "-1"])


@pytest.mark.integration
def test_force_unreviewed_is_recorded_only_once_the_worker_launched(team, monkeypatch):
    """A refusal after admission (here the branch sync) must not record the forcing."""
    from middle_manager import stacks

    supervisor, added = team
    task_id = _finished_task(supervisor, added)
    conn = init_db()
    task = store.get_task(conn, task_id)
    store.append_event(
        conn,
        kind="worker_progress",
        payload={"task_id": task_id, "phase": "plan", "summary": "the plan"},
        run_id=task["run_id"],
        task_id=task_id,
    )

    def diverged(_task_id):
        raise stacks.StackError("the branch and its remote both hold commits")

    with monkeypatch.context() as m:
        m.setattr(stacks, "sync_worktree_with_remote", diverged)
        with pytest.raises(SupervisorError, match="both hold commits"):
            supervisor.resume_task(task_id, "go", force_unreviewed="in a hurry")
    assert _events(task_id, "plan_review_forced") == []

    supervisor.resume_task(task_id, "go", force_unreviewed="in a hurry")
    assert len(_events(task_id, "plan_review_forced")) == 1
    _settled(supervisor)


@pytest.mark.integration
def test_a_plan_part_refused_by_the_supervisors_gate_stays_ready_with_the_remedy(
    team, tmp_path, monkeypatch
):
    """The part goes through `mm dispatch` and the socket; the supervisor's gate refuses."""
    import json as json_mod

    from middle_manager import plan_parts, preflight
    from middle_manager.supervisor.client import SupervisorClient
    from middle_manager.supervisor.server import SupervisorServer

    _, added = team
    briefs = tmp_path / "briefs"
    briefs.mkdir()
    (briefs / "a.md").write_text(
        "# Part A\n\n## Goals\nShip the A layer with tests.\n\n## Intent\nUsers want "
        "to keep a search and run it again later.\n\n## In scope\nThe A layer only.\n"
        "Pre-authorised adjacent changes: none.\n\n## Out of scope\nEvery other layer.\n"
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(
        json_mod.dumps(
            {
                "summary": "One pull request.",
                "parts": [
                    {
                        "id": "A",
                        "title": "Part A title",
                        "goal": "Goal of A.",
                        "repo": added.name,
                        "brief": "briefs/a.md",
                    }
                ],
            }
        )
    )
    conn = init_db()
    plan_parts.add_plan(conn, key="gated", title="Gated plan", file=plan_file)
    plan_parts.approve(conn, "gated")
    tasks_before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]

    # The supervisor's own plan tick starts the part, once, when the test says.
    tick = SupervisorServer._tick_plans
    monkeypatch.setattr(SupervisorServer, "_tick_plans", lambda self: None)
    srv = SupervisorServer()
    srv.start_background()
    try:
        client = SupervisorClient(srv.socket_path)
        _wait_for(lambda: client.ping().get("ok"))
        # The command line's own early check passes; the supervisor's gate does not.
        monkeypatch.setattr(preflight, "check_disk", lambda *a, **k: 9.0)
        _free_gb(monkeypatch, 0.2)
        tick(srv)
        srv._plan_thread.join(timeout=30)
        said = [
            json.loads(r["payload"]).get("said", "")
            for r in conn.execute(
                "SELECT payload FROM events WHERE kind = 'plan_part_refused'"
            ).fetchall()
        ]
        again = plan_parts.advance(conn)
    finally:
        srv.stop()

    row = conn.execute(
        "SELECT pp.* FROM plan_parts pp JOIN plans p ON p.id = pp.plan_id "
        "WHERE p.key = 'gated' AND pp.part = 'A'"
    ).fetchone()
    assert row["state"] == "ready" and row["task_id"] is None, (row["state"], row["last_error"])
    assert "dispatch refused" in row["last_error"]
    assert "mm worktree prune" in row["last_error"]
    assert any("part A is ready but its start was refused" in line for line in said)
    assert not any("refused" in line for line in again)  # said once
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == tasks_before
    assert conn.execute("SELECT COUNT(*) FROM runners").fetchone()[0] == 0
