"""Lifecycle bookkeeping the manager used to do with Python one-liners.

`mm task close`, `mm task set-status`, `mm lease release`, and
`mm deliver --merged` exist so that closing out a task, repairing a status,
freeing a stuck slot, and recording a PR merged on GitHub each leave an event
behind instead of a silent UPDATE against `.mm/state.db`.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import lifecycle, repos
from middle_manager.cli import main
from middle_manager.delivery import DeliveryError, record_merged
from middle_manager.state import init_db, store
from middle_manager.supervisor import procs
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer


@pytest.fixture
def server(mm_home):
    srv = SupervisorServer()
    srv.start_background()
    client = SupervisorClient(srv.socket_path)
    for _ in range(50):
        try:
            if client.ping().get("ok"):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    yield srv, client
    srv.stop()


def _finished_task(client, repo_name, title="ship"):
    task_id = client.dispatch_task(repo=repo_name, title=title)["task_id"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if client.task_status(task_id)["task"]["status"] == "worker_done":
            return task_id
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never finished")


def _events(task_id, kind):
    conn = init_db()
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


def _status(task_id):
    return store.get_task(init_db(), task_id)["status"]


# --------------------------------------------------------------------------- #
# mm task close
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_close_sets_closed_records_the_reason_and_releases_the_lease(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    worktree = store.get_task(init_db(), task_id)["worktree_path"]
    assert Path(worktree).exists()

    assert main(["task", "close", str(task_id), "--reason", "superseded by task 91"]) == 0

    assert _status(task_id) == "closed"
    closed = _events(task_id, "task_closed")
    assert closed and closed[-1]["reason"] == "superseded by task 91"
    assert closed[-1]["previous_status"] == "worker_done"
    assert closed[-1]["lease_released"] is True
    assert _events(task_id, "lease_released")
    assert not Path(worktree).exists(), "closing a task must hand its worktree slot back"
    conn = init_db()
    lease = conn.execute("SELECT status FROM leases WHERE task_id = ?", (task_id,)).fetchone()
    assert lease["status"] == "released"


@pytest.mark.integration
def test_close_refuses_without_a_reason(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.close_task(task_id, "   ")
    assert _status(task_id) == "worker_done"


@pytest.mark.integration
def test_closing_a_task_keeps_its_branch(server, source_repo):
    """A released slot must never destroy commits that were never pushed."""
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    task = store.get_task(init_db(), task_id)
    repo_path = store.get_repo(init_db(), added.name)["local_path"]

    lifecycle.close_task(task_id, "user changed direction")

    branches = subprocess.run(
        ["git", "-C", repo_path, "branch", "--list", task["branch"]],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert task["branch"] in branches


def _wait_for(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("timed out waiting")


def _running_task(client, repo_name, hold="30"):
    task_id = client.dispatch_task(
        repo=repo_name, title="long turn", instructions=f"HOLD:{hold}", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "worker_progress")))
    return task_id


@pytest.mark.integration
def test_closing_a_task_stops_its_running_worker_and_stays_closed(server, source_repo):
    """A closed task's worker must not keep running, nor write its status over `closed`."""
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _running_task(client, added.name)
    [runner] = store.live_runners_for_task(init_db(), task_id)

    res = lifecycle.close_task(task_id, "user cancelled")

    assert res["worker"]["was_running"] is True
    assert res["worker"]["stopped"] is True
    assert res["lease"]["released"] is True
    assert not store.live_runners_for_task(init_db(), task_id)
    assert store.get_runner(init_db(), runner["id"])["status"] == "superseded"
    time.sleep(0.3)
    assert _status(task_id) == "closed"
    # The interrupted turn is a retired session, not a failure or a finished turn.
    assert _events(task_id, "runner_superseded")
    assert not _events(task_id, "error")
    assert not _events(task_id, "worker_done")
    assert _events(task_id, "task_closed")[-1]["worker_stopped"] is True


@pytest.fixture
def orphan_worker():
    """A live process in its own session, as a worker is, that no supervisor started."""
    import sys
    import threading

    procs = []

    def start(ignore_interrupt=False):
        code = "import signal, time\n"
        if ignore_interrupt:
            code += "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        code += "time.sleep(60)\n"
        proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        # Reap it as soon as it dies, so a killed worker is not a live zombie.
        threading.Thread(target=proc.wait, daemon=True).start()
        procs.append(proc)
        time.sleep(0.2)
        return proc

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.kill()


def _task_with_runner(pid, status="running"):
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="orphaned")
    store.register_runner(conn, runner_id=f"r-{pid}", task_id=task_id, provider="fake")
    # The start time the runner records at launch: proof the pid is still this worker.
    started = procs.process_started(pid)
    store.update_runner(conn, f"r-{pid}", pid=pid, pid_started=started, status=status)
    return task_id


@pytest.mark.integration
def test_closing_refuses_when_a_worker_runs_and_no_supervisor_can_stop_it(mm_home, orphan_worker):
    proc = orphan_worker()
    task_id = _task_with_runner(proc.pid)

    with pytest.raises(lifecycle.LifecycleError) as exc:
        lifecycle.close_task(task_id, "user cancelled")

    assert "still running" in str(exc.value)
    assert _status(task_id) != "closed"
    assert proc.poll() is None


@pytest.mark.integration
@pytest.mark.parametrize("ignore_interrupt", [False, True])
def test_closing_stops_a_worker_that_outlived_a_supervisor_restart(
    server, orphan_worker, monkeypatch, ignore_interrupt
):
    """After a restart the worker has a runner row and a live pid, but no runner here."""
    srv, client = server
    monkeypatch.setattr(srv.supervisor, "STOP_DRAIN_SECONDS", 0.5)
    proc = orphan_worker(ignore_interrupt=ignore_interrupt)
    task_id = _task_with_runner(proc.pid)

    res = lifecycle.close_task(task_id, "user cancelled")

    assert res["worker"]["was_running"] is True
    assert res["worker"]["stopped"] is True
    assert res["worker"]["killed"] is ignore_interrupt
    _wait_for(lambda: proc.poll() is not None, timeout=5)
    assert _status(task_id) == "closed"
    row = store.get_runner(init_db(), f"r-{proc.pid}")
    assert row["status"] == "superseded" and row["result_recorded"] == 1
    assert _events(task_id, "runner_superseded")[-1]["orphaned"] is True


@pytest.mark.integration
def test_a_killed_worker_still_alive_at_the_first_look_is_looked_at_again(
    server, orphan_worker, monkeypatch
):
    """After the kill, a group that has not died yet is waited for, not taken as gone.

    The first look after SIGKILL usually finds the group gone already; on a loaded
    machine it can still find it alive, and the stop then waits and looks again.
    That look is made to see the group alive once, so the wait runs every time.
    """
    from middle_manager.supervisor import core

    srv, client = server
    monkeypatch.setattr(srv.supervisor, "STOP_DRAIN_SECONDS", 0.5)
    real_signal, real_alive = core._signal_group, core._worker_group_alive
    killed: list[int] = []
    looks_after_kill: list[int] = []

    def signal_group(pid, *, runner_signal):
        real_signal(pid, runner_signal=runner_signal)
        if runner_signal == "kill":
            killed.append(pid)

    def alive(pid):
        if killed:
            looks_after_kill.append(pid)
            if len(looks_after_kill) == 1:
                return True  # the kill has not landed yet
        return real_alive(pid)

    monkeypatch.setattr(core, "_signal_group", signal_group)
    monkeypatch.setattr(core, "_worker_group_alive", alive)
    proc = orphan_worker(ignore_interrupt=True)
    task_id = _task_with_runner(proc.pid)

    res = lifecycle.close_task(task_id, "user cancelled")

    assert killed == [proc.pid]
    assert res["worker"]["killed"] is True and res["worker"]["stopped"] is True
    assert len(looks_after_kill) >= 2, "the stop looked again after finding the group alive"
    _wait_for(lambda: proc.poll() is not None, timeout=5)
    assert _status(task_id) == "closed"


@pytest.mark.integration
def test_a_dead_workers_reused_pid_is_never_signalled(server, orphan_worker):
    """A pid that no longer leads its own process group is not the worker any more."""
    import os

    srv, client = server
    task_id = _task_with_runner(os.getpid())  # alive, but not a process-group leader

    res = lifecycle.close_task(task_id, "worker long gone")

    assert res["worker"]["was_running"] is False
    assert _status(task_id) == "closed"


def test_an_ended_task_is_not_brought_back_by_a_runtime_status_write(mm_home):
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="ended")
    store.set_task_status(conn, task_id, "closed")

    for working in ("in_progress", "worker_done", "failed", "needs_recovery"):
        assert store.set_task_status(conn, task_id, working) is False
        assert _status(task_id) == "closed"
    # Recording a merge is still a move to a final status, and set-status reopens.
    assert store.set_task_status(conn, task_id, "delivered") is True
    lifecycle.set_task_status(task_id, "worker_stopped", "reopened on purpose")
    assert _status(task_id) == "worker_stopped"


@pytest.mark.integration
def test_a_closed_task_is_not_resumed_or_steered_back_to_life(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    lifecycle.close_task(task_id, "superseded")

    resumed = client.resume_task(task_id, "one more thing")
    steered = client.steer_task(task_id, "one more thing")

    for resp in (resumed, steered):
        assert resp["ok"] is False
        assert "is closed" in resp["error"]
    assert _status(task_id) == "closed"
    assert not _events(task_id, "resumed")
    lease = (
        init_db()
        .execute(
            "SELECT COUNT(*) AS n FROM leases WHERE task_id = ? AND status = 'active'", (task_id,)
        )
        .fetchone()
    )
    assert lease["n"] == 0


@pytest.mark.integration
def test_a_turn_ending_after_the_task_was_cancelled_keeps_cancelled(server, source_repo):
    """A status set while the turn ran is the manager's; the runner never overwrites it."""
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _running_task(client, added.name, hold="0.5")

    lifecycle.set_task_status(task_id, "cancelled", "user cancelled mid-turn")
    _wait_for(lambda: not store.live_runners_for_task(init_db(), task_id))
    time.sleep(0.2)

    assert _status(task_id) == "cancelled"
    assert _events(task_id, "runner_superseded")
    assert not _events(task_id, "worker_done")
    assert not _events(task_id, "error")


# --------------------------------------------------------------------------- #
# mm task set-status
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_set_status_records_the_transition_and_the_note(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)

    rc = main(
        [
            "task",
            "set-status",
            str(task_id),
            "in_progress",
            "--note",
            "runner was alive; status was stale",
        ]
    )
    assert rc == 0
    assert _status(task_id) == "in_progress"
    recorded = _events(task_id, "status_set")
    assert recorded[-1] == {
        "task_id": task_id,
        "from": "worker_done",
        "to": "in_progress",
        "note": "runner was alive; status was stale",
    }


@pytest.mark.integration
def test_set_status_rejects_a_status_no_reader_understands(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    with pytest.raises(lifecycle.LifecycleError) as exc:
        lifecycle.set_task_status(task_id, "done-ish")
    assert "allowed" in str(exc.value)
    assert _status(task_id) == "worker_done"
    # argparse refuses it before it ever reaches the store.
    with pytest.raises(SystemExit):
        main(["task", "set-status", str(task_id), "done-ish"])


@pytest.mark.integration
def test_task_id_shorthand_still_snapshots(server, source_repo, capsys):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    assert main(["task", str(task_id)]) == 0
    assert f"task {task_id}" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# mm lease release
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_lease_release_frees_the_slot_with_an_event(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    worktree = store.get_task(init_db(), task_id)["worktree_path"]

    assert main(["lease", "release", str(task_id), "--reason", "worker died, slot stuck"]) == 0

    assert not Path(worktree).exists()
    released = _events(task_id, "lease_released")
    assert released[-1]["reason"] == "worker died, slot stuck"
    assert released[-1]["removed_branch"] is False
    # The task itself is untouched: releasing a slot is not a verdict on the work.
    assert _status(task_id) == "worker_done"


def _git(repo_path, *args):
    return subprocess.run(
        ["git", "-C", repo_path, *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.mark.integration
def test_lease_release_commits_uncommitted_work_to_the_branch_first(server, source_repo):
    """A forced worktree removal must not take edits nobody committed with it."""
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    task = store.get_task(init_db(), task_id)
    repo_path = store.get_repo(init_db(), added.name)["local_path"]
    Path(task["worktree_path"], "half-done.txt").write_text("partial work\n")

    res = lifecycle.release_task_lease(task_id, reason="worker died")

    assert res["released"] is True
    assert res["saved_uncommitted"] == ["half-done.txt"]
    assert not Path(task["worktree_path"]).exists()
    assert "half-done.txt" in _git(repo_path, "ls-tree", "--name-only", task["branch"])
    assert _events(task_id, "lease_released")[-1]["saved_uncommitted"] == ["half-done.txt"]


@pytest.mark.integration
def test_lease_release_keeps_the_lease_when_the_work_cannot_be_committed(
    server, source_repo, tmp_path
):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    task = store.get_task(init_db(), task_id)
    Path(task["worktree_path"], "half-done.txt").write_text("partial work\n")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _git(task["worktree_path"], "config", "core.hooksPath", str(hooks))

    with pytest.raises(lifecycle.LifecycleError) as exc:
        lifecycle.release_task_lease(task_id, reason="worker died")

    assert "could not be committed" in str(exc.value)
    assert Path(task["worktree_path"], "half-done.txt").exists()
    assert not _events(task_id, "lease_released")


@pytest.mark.integration
def test_lease_release_refuses_when_it_cannot_tell_what_is_uncommitted(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    worktree = Path(store.get_task(init_db(), task_id)["worktree_path"])
    (worktree / ".git").rename(worktree / "git-link-moved")  # git status now fails

    with pytest.raises(lifecycle.LifecycleError) as exc:
        lifecycle.release_task_lease(task_id, reason="worker died")
    # Refused by the proof before any git ran: named, kept, and recorded.
    assert str(worktree) in str(exc.value)
    assert "no .git" in str(exc.value)
    assert "The lease is kept" in str(exc.value)
    assert worktree.exists()
    refused = _events(task_id, "git_write_refused")
    assert len(refused) == 1 and refused[0]["path"] == str(worktree)
    assert not _events(task_id, "lease_released")

    released = lifecycle.release_task_lease(task_id, reason="discard it", remove_branch=True)
    assert released["released"] is True


@pytest.mark.integration
def test_lease_release_is_idempotent(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    lifecycle.release_task_lease(task_id)
    again = lifecycle.release_task_lease(task_id)
    assert again["released"] is False
    assert "already released" in again["note"]


def test_lease_release_on_a_task_with_no_lease_says_so(mm_home):
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="never dispatched")
    with pytest.raises(lifecycle.LifecycleError) as exc:
        lifecycle.release_task_lease(task_id)
    assert "no lease on record" in str(exc.value)


# --------------------------------------------------------------------------- #
# mm deliver --merged
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_deliver_merged_records_delivery_without_pushing(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    branch = store.get_task(init_db(), task_id)["branch"]
    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

    def _remote_tip() -> str:
        return subprocess.run(
            ["git", "-C", source_repo, "rev-parse", branch],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    before = _remote_tip()  # mm pushed the branch when the worker's turn ended

    assert main(["deliver", str(task_id), "--merged", sha]) == 0

    assert _status(task_id) == "delivered"
    delivered = _events(task_id, "delivered")
    assert delivered[-1]["head_sha"] == sha
    assert delivered[-1]["merged_outside_mm"] is True
    assert delivered[-1]["pr_url"] is None

    # Nothing left the machine: recording a merge moves no ref on the origin.
    assert _remote_tip() == before


@pytest.mark.integration
def test_deliver_merged_needs_a_real_sha(server, source_repo):
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    with pytest.raises(DeliveryError):
        record_merged(task_id, "the-one-i-merged")
    assert _status(task_id) == "worker_done"


def test_deliver_merged_refuses_a_task_whose_worker_is_running(mm_home, capsys):
    """A wrong task id must not mark live work delivered and tear down its database."""
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="still working")
    store.set_task_status(conn, task_id, "in_progress")
    sha = "0123456789abcdef0123456789abcdef01234567"
    assert main(["deliver", str(task_id), "--merged", sha]) == 1
    err = capsys.readouterr().err
    assert "still has a worker running" in err
    # No runner row is something `mm reconcile` cannot see; the repair is named.
    assert f"mm task set-status {task_id}" in err
    assert _status(task_id) == "in_progress"
    assert store.get_task(init_db(), task_id)["merged_sha"] is None
    assert _events(task_id, "delivered") == []

    # A live runner row refuses too, whatever the status says.
    store.set_task_status(conn, task_id, "worker_done")
    store.register_runner(conn, runner_id="r-live", task_id=task_id, provider="fake", pid=1)
    with pytest.raises(DeliveryError) as exc:
        record_merged(task_id, sha, refuse_live_worker=True)
    assert "1 live runner(s)" in str(exc.value)
    assert _status(task_id) == "worker_done"


def test_a_merge_seen_on_the_forge_is_recorded_but_a_live_workers_stack_stays_up(mm_home):
    """The heartbeat and `mm stack merge` report a fact: record it, keep the database."""
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="merged while reworking")
    store.set_task_status(conn, task_id, "in_progress")
    sha = "0123456789abcdef0123456789abcdef01234567"
    res = record_merged(task_id, sha, note="mm watch observed pull request #9 merged")
    assert res.compose is None
    assert "compose stack was left up" in res.note
    assert store.get_task(init_db(), task_id)["merged_sha"] == sha
    delivered = _events(task_id, "delivered")
    assert delivered[-1]["compose_teardown_skipped"].startswith("a worker is still running")
    assert _events(task_id, "compose_down") == []


@pytest.mark.integration
def test_deliver_merged_does_not_need_an_approved_review(server, source_repo):
    """The commit already shipped; the exact-HEAD gate has nothing left to guard."""
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = _finished_task(client, added.name)
    res = record_merged(task_id, "0123456789abcdef0123456789abcdef01234567")
    assert res.pushed is False
    assert res.pr_url is None
    assert _status(task_id) == "delivered"
    # The landing goes on the task itself, so the heartbeat stops asking the
    # forge about a branch whose merge is already known.
    task = store.get_task(init_db(), task_id)
    assert task["merged_sha"] == "0123456789abcdef0123456789abcdef01234567"
    assert task["merged_at"]


def test_a_runner_crash_after_the_task_was_closed_keeps_closed(mm_home):
    """The crash path never stamps `failed` over a closed task, nor raises an
    actionable error for it: the crash is recorded against the session only."""
    from middle_manager.providers.base import TaskSpec
    from middle_manager.supervisor.core import Supervisor

    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="closed mid-turn")
    store.set_task_status(conn, task_id, "closed")

    class Crashing:
        runner_id = None
        superseded = False

        def run(self, spec):
            raise RuntimeError("boom")

        def interrupt(self):
            pass

    spec = TaskSpec(
        task_id=task_id,
        title="closed mid-turn",
        instructions="",
        worktree_path="",
        base_sha="",
        provider="fake",
        run_id=run_id,
    )
    Supervisor()._run_task(Crashing(), spec)

    assert _status(task_id) == "closed"
    assert _events(task_id, "error") == []
    assert "runner then crashed" in _events(task_id, "runner_superseded")[-1]["reason"]
