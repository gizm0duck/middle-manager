"""How a turn's ending is recorded when the limit or a stop finds it in an awkward state.

Verdict 28 on the supervisor-stop and turn-limit change found eight ways the
first version recorded a turn wrongly or not at all. Each test here drives the
real runner and supervisor with a worker that puts the turn in that state:

- a worker that gave its result inside the limit, then was slow to exit (M3);
- a runner thread that crashed while its worker ran, leaving a watchdog (M4);
- a worker cut at its limit in the middle of a merge (M5);
- a supervisor stop that cut a turn holding unpushed and uncommitted work (M6);
- a worker whose output a process outside its group holds open (M7);
- a worker whose leader exited while a child in its group holds the output (M8);
- and an old turn's watchdog after a steer replaced the turn.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import kill_if_still
from middle_manager import cli, process_group, repos, turn_end
from middle_manager.providers import fake as fake_provider
from middle_manager.state import init_db, store
from middle_manager.supervisor import runner
from middle_manager.supervisor.core import Supervisor

pytestmark = pytest.mark.integration


def _wait_for(predicate, timeout: float = 30.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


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


def _runners(task_id: int) -> list[dict]:
    rows = init_db().execute("SELECT * FROM runners WHERE task_id = ?", (task_id,)).fetchall()
    return [dict(r) for r in rows]


_ENDS = ("worker_done", turn_end.WORKER_STOPPED, "question", "error")


def _settled(task_id: int, turns: int = 1) -> bool:
    conn = init_db()
    marks = ",".join("?" for _ in _ENDS)
    ended = conn.execute(
        f"SELECT COUNT(*) FROM events WHERE task_id = ? AND kind IN ({marks})",
        (task_id, *_ENDS),
    ).fetchone()[0]
    live = conn.execute(
        "SELECT COUNT(*) FROM runners WHERE task_id = ? AND status IN ('starting','running')",
        (task_id,),
    ).fetchone()[0]
    return ended >= turns and not live and _status(task_id) not in ("requested", "in_progress")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _started(pid_file: str) -> tuple[int, str | None]:
    """The pid a worker's script wrote, and its start time: what `kill_if_still` checks."""
    pid = int(Path(pid_file).read_text())
    return pid, runner.procs.process_started(pid)


def _limit_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.endswith("-turn-limit")]


@pytest.fixture
def repo(mm_home, source_repo) -> str:
    return repos.add_repo(source_repo).name


def _worker(monkeypatch, body: str) -> None:
    """Run ``body`` (python; sees ``spec`` and ``fw``, the fake worker) as the worker."""
    prelude = (
        "import json, os, sys, time, subprocess, signal\n"
        "from middle_manager.providers import fake_worker as fw\n"
        "spec = json.loads(sys.argv[sys.argv.index('--spec') + 1])\n"
    )

    def argv(self, spec):
        payload = {
            "task_id": spec.task_id,
            "title": spec.title,
            "instructions": spec.instructions,
            "worktree_path": spec.worktree_path,
            "branch": spec.branch,
            "resume_session_id": spec.resume_session_id,
            "steer_message": spec.steer_message,
        }
        return [sys.executable, "-c", prelude + body, "--spec", json.dumps(payload)]

    monkeypatch.setattr(fake_provider.FakeProvider, "_argv", argv)


def _git(worktree: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", worktree, *args], capture_output=True, text=True, check=False
    ).stdout.strip()


# --------------------------------------------------------------------------- #
# M3: the result decides
# --------------------------------------------------------------------------- #


def test_a_turn_that_gave_its_result_before_the_limit_is_done_not_stopped(
    repo, monkeypatch
) -> None:
    """The worker gives its result in time, then its process takes seconds to exit."""
    _worker(monkeypatch, "rc = fw.main(sys.argv[1:])\nsys.stdout.flush()\ntime.sleep(30)\n")
    supervisor = Supervisor()
    started = time.monotonic()
    task_id = supervisor.dispatch_task(
        repo=repo, title="done, slow to exit", instructions="quick", time_limit="3s"
    )["task_id"]
    _wait_for(lambda: _settled(task_id), what="the turn to be recorded")
    assert _status(task_id) == "worker_done"
    assert not _events(task_id, turn_end.WORKER_STOPPED)
    done = _events(task_id, "worker_done")
    assert len(done) == 1
    # The process was ended at the limit, after its result, and the event says so.
    assert "after it had given its result" in done[0]["ended_at_limit"]
    assert time.monotonic() - started < 25
    assert not _limit_threads()


# --------------------------------------------------------------------------- #
# M4: no watchdog outlives its turn, and no signal goes without proof
# --------------------------------------------------------------------------- #


def test_no_watchdog_outlives_a_runner_that_crashed(repo, monkeypatch) -> None:
    from middle_manager.supervisor import spool as spool_mod

    real = spool_mod.EventSpool.append
    calls = {"n": 0}

    def append(self, kind, raw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full while spooling")
        return real(self, kind, raw)

    monkeypatch.setattr(spool_mod.EventSpool, "append", append)
    killed: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def killpg(pgid, sig):
        killed.append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(runner, "TURN_LIMIT_GRACE_SECONDS", 1.0)
    supervisor = Supervisor()
    task_id = supervisor.dispatch_task(
        repo=repo, title="crash", instructions="HOLD:30", time_limit="3s"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "failed", what="the crash to be recorded")
    _wait_for(lambda: not _limit_threads(), timeout=3, what="the watchdog to end with its turn")
    time.sleep(4.5)  # past the 3 s limit and the 1 s grace
    assert not [k for k in killed if k[1] == signal.SIGKILL], killed


def test_a_group_is_never_signalled_without_proof_it_is_still_the_turns(mm_home) -> None:
    """A leader whose start time no longer reads as it did at launch is not signalled."""
    guardian = runner.RunnerGuardian(fake_provider.FakeProvider())
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        guardian._proc = proc
        guardian._pid_started = "Thu Jan  1 00:00:00 1970"
        guardian.kill()
        guardian.interrupt()
        time.sleep(0.3)
        assert proc.poll() is None, "a group was signalled on a pid that failed its proof"
        guardian._pid_started = runner.procs.process_started(proc.pid)
        guardian.kill()
        assert proc.wait(timeout=5) == -signal.SIGKILL
        # Reaped: its pid may be anyone's now, so nothing is signalled through it.
        assert guardian._signal_group(signal.SIGKILL) is False
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# --------------------------------------------------------------------------- #
# M5: the limit's auto-commit holds back in the middle of a merge
# --------------------------------------------------------------------------- #


def test_the_limit_commits_nothing_in_the_middle_of_a_merge_and_says_so(repo, monkeypatch) -> None:
    _worker(
        monkeypatch,
        "wt = spec['worktree_path']\n"
        "def g(*a):\n"
        "    return subprocess.run(['git', '-c', 'user.name=w', '-c', "
        "'user.email=w@example.invalid', *a], cwd=wt, capture_output=True, text=True)\n"
        "fw._emit({'type': 'session', 'session_id': 's1'})\n"
        "base = g('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()\n"
        "g('checkout', '-q', '-b', 'side')\n"
        "open(wt + '/README.md', 'w').write('side\\n'); g('commit', '-qam', 'side')\n"
        "g('checkout', '-q', base)\n"
        "open(wt + '/README.md', 'w').write('mine\\n'); g('commit', '-qam', 'mine')\n"
        "g('merge', 'side')\n"
        "time.sleep(60)\n",
    )
    supervisor = Supervisor()
    task_id = supervisor.dispatch_task(
        repo=repo, title="mid merge", instructions="x", time_limit="4s"
    )["task_id"]
    _wait_for(lambda: _settled(task_id), what="the limit to stop the turn")
    wt = store.get_task(init_db(), task_id)["worktree_path"]
    head_before = _git(wt, "rev-parse", "HEAD")
    assert "<<<<<<<" not in _git(wt, "show", "HEAD:README.md")
    assert _git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD"), "the merge was concluded"
    assert not _events(task_id, "autocommit")
    assert _status(task_id) == turn_end.WORKER_STOPPED
    (stopped,) = _events(task_id, turn_end.WORKER_STOPPED)
    assert stopped["operation_in_progress"] == "a merge"
    assert stopped["over_limit"] and stopped["head_sha"] == head_before
    assert any("a merge was in progress" in r for r in stopped["reasons"])
    assert "a merge was in progress" in stopped["resume_message"]
    assert "git merge --abort" in stopped["resume_message"]
    # Nothing was pushed from that state: the remote has no branch for the task.
    branch = store.get_task(init_db(), task_id)["branch"]
    assert not _git(wt, "ls-remote", "origin", branch)


# --------------------------------------------------------------------------- #
# M6: a supervisor stop says what the cut turn left
# --------------------------------------------------------------------------- #


def test_a_stop_records_the_head_the_unpushed_commits_and_the_uncommitted_files(
    repo, monkeypatch, capsys
) -> None:
    _worker(
        monkeypatch,
        "wt = spec['worktree_path']\n"
        "fw._emit({'type': 'session', 'session_id': 's1'})\n"
        "open(wt + '/committed.txt', 'w').write('a\\n')\n"
        "subprocess.run(['git', 'add', 'committed.txt'], cwd=wt)\n"
        "subprocess.run(['git', '-c', 'user.name=w', '-c', 'user.email=w@example.invalid',"
        " 'commit', '-qm', 'local only'], cwd=wt)\n"
        "open(wt + '/uncommitted.txt', 'w').write('b\\n')\n"
        "open(wt + '/also-uncommitted.txt', 'w').write('c\\n')\n"
        "fw._emit({'type': 'progress', 'session_id': 's1', 'text': 'ready'})\n"
        "time.sleep(60)\n",
    )
    supervisor = Supervisor()
    task_id = supervisor.dispatch_task(repo=repo, title="cut", instructions="x")["task_id"]
    _wait_for(
        lambda: any(e.get("text") == "ready" for e in _events(task_id, "worker_progress")),
        what="the worker to have made its work",
    )
    supervisor.shutdown()
    # The stop's last sweep closes process_group for the rest of the supervisor's
    # process, which then exits; this test goes on to read git as `mm` does.
    process_group.reopen()
    wt = store.get_task(init_db(), task_id)["worktree_path"]
    (stopped,) = _events(task_id, turn_end.WORKER_STOPPED)
    assert stopped["head_sha"] == _git(wt, "rev-parse", "HEAD")
    assert stopped["unpushed"] == 1
    assert stopped["uncommitted_files"] == 2
    assert "uncommitted work in the worktree: 2 files" in stopped["reasons"]
    # A stop commits nothing: the files are still uncommitted.
    assert not _events(task_id, "autocommit")
    # `mm task show` asks the supervisor for the row; this one has stopped, so the
    # client is answered from the database, as a running supervisor answers it.
    from middle_manager.supervisor.client import SupervisorClient

    monkeypatch.setattr(
        SupervisorClient,
        "task_status",
        lambda _self, tid: {"task": dict(store.get_task(init_db(), tid))},
    )
    capsys.readouterr()
    cli.main(["task", "show", str(task_id)])
    assert "uncommitted work in the worktree: 2 files" in capsys.readouterr().out
    cli.main(["health"])
    shown = capsys.readouterr().out
    assert f"task {task_id}" in shown and "uncommitted work in the worktree: 2 files" in shown


# --------------------------------------------------------------------------- #
# M7: output held by a process outside the group never holds the bookkeeping
# --------------------------------------------------------------------------- #


def test_output_held_outside_the_group_still_ends_the_turn_at_the_limit(
    repo, monkeypatch, mm_home
) -> None:
    monkeypatch.setattr(runner, "TURN_LIMIT_GRACE_SECONDS", 1.0)
    helper_pid_file = str(mm_home / "helper.pid")
    _worker(
        monkeypatch,
        "fw._emit({'type': 'session', 'session_id': 's1'})\n"
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'],"
        " start_new_session=True)\n"
        "open(os.path.join(os.environ['MM_HOME'], 'helper.pid'), 'w').write(str(helper.pid))\n"
        "time.sleep(60)\n",
    )
    supervisor = Supervisor()
    task_id = supervisor.dispatch_task(
        repo=repo, title="hung behind a helper", instructions="x", time_limit="1s"
    )["task_id"]
    helper: tuple[int | None, str | None] = (None, None)
    try:
        _wait_for(lambda: os.path.exists(helper_pid_file), what="the helper to start")
        helper = _started(helper_pid_file)
        _wait_for(lambda: _settled(task_id), timeout=15, what="the turn to be recorded")
        assert _status(task_id) == turn_end.WORKER_STOPPED
        (stopped,) = _events(task_id, turn_end.WORKER_STOPPED)
        assert stopped["over_limit"]
        assert "outside the worker's process group" in stopped["output_abandoned"]
        if runner.shutil.which("lsof"):
            assert f"pid {helper[0]}" in stopped["output_abandoned"]
        assert all(r["status"] not in ("starting", "running") for r in _runners(task_id))
        assert _alive(helper[0]), "the helper is outside the group; nothing here ends it"
    finally:
        kill_if_still(*helper)


# --------------------------------------------------------------------------- #
# M8: the drain looks at the whole group
# --------------------------------------------------------------------------- #


def test_a_stop_ends_a_group_whose_leader_exited_and_records_the_turn(
    repo, monkeypatch, mm_home
) -> None:
    child_file = str(mm_home / "child.pid")
    _worker(
        monkeypatch,
        "fw._emit({'type': 'session', 'session_id': 's1'})\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'])\n"
        "open(os.path.join(os.environ['MM_HOME'], 'child.pid'), 'w').write(str(child.pid))\n"
        "sys.stdout.flush()\n"
        "os._exit(0)\n",
    )
    supervisor = Supervisor()
    supervisor.STOP_DRAIN_SECONDS = 2.0
    supervisor.STOP_KILL_SECONDS = 2.0
    task_id = supervisor.dispatch_task(
        repo=repo, title="leader gone", instructions="x", time_limit="none"
    )["task_id"]
    child: tuple[int | None, str | None] = (None, None)
    try:
        _wait_for(lambda: os.path.exists(child_file) and Path(child_file).read_text(), what="child")
        child = _started(child_file)
        time.sleep(1.0)
        drained = supervisor.shutdown()
        assert not _alive(child[0]), drained
        assert drained["interrupted"] == [task_id]
        assert drained["unfinished"] == [] and "held_open" not in drained
        assert _status(task_id) == turn_end.WORKER_STOPPED
        assert all(r["status"] not in ("starting", "running") for r in _runners(task_id))
    finally:
        kill_if_still(*child)


def test_a_stop_reports_output_held_outside_the_group_as_what_it_is(
    repo, monkeypatch, mm_home
) -> None:
    helper_pid_file = str(mm_home / "helper.pid")
    _worker(
        monkeypatch,
        "fw._emit({'type': 'session', 'session_id': 's1'})\n"
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'],"
        " start_new_session=True)\n"
        "open(os.path.join(os.environ['MM_HOME'], 'helper.pid'), 'w').write(str(helper.pid))\n"
        "time.sleep(60)\n",
    )
    supervisor = Supervisor()
    supervisor.STOP_DRAIN_SECONDS = 1.0
    # The supervisor's own window for recording a turn after the kill: this test is
    # about what the stop reports, not about how fast the turn's end is recorded
    # (the end of a turn reads the forge and the worker's git file, as every turn's).
    assert supervisor.STOP_KILL_SECONDS == 5.0
    task_id = supervisor.dispatch_task(
        repo=repo, title="helper", instructions="x", time_limit="none"
    )["task_id"]
    helper: tuple[int | None, str | None] = (None, None)
    try:
        _wait_for(lambda: os.path.exists(helper_pid_file), what="the helper to start")
        helper = _started(helper_pid_file)
        drained = supervisor.shutdown()
        assert [h["task_id"] for h in drained["held_open"]] == [task_id]
        assert drained["unfinished"] == []
        line = cli._drained(drained)
        assert "outside its worker's process group" in line
        assert "still recording" not in line
        assert _status(task_id) == turn_end.WORKER_STOPPED
        (stopped,) = _events(task_id, turn_end.WORKER_STOPPED)
        assert "outside the worker's process group" in stopped["output_abandoned"]
    finally:
        kill_if_still(*helper)


# --------------------------------------------------------------------------- #
# An old turn's watchdog after a steer
# --------------------------------------------------------------------------- #


def test_an_old_turns_watchdog_never_signals_the_turn_that_replaced_it(repo, monkeypatch) -> None:
    """Turn 1 has a 4 s limit and is replaced at about 2 s by an interrupting steer.

    The new turn runs its own 4 s, and the first turn's watchdog sends it nothing.
    """
    monkeypatch.setattr(
        fake_provider.FakeProvider,
        "supports_interrupt_steer",
        lambda self, check_version=True: True,
        raising=False,
    )
    signalled: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def killpg(pgid, sig):
        signalled.append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    supervisor = Supervisor()
    started = time.monotonic()
    task_id = supervisor.dispatch_task(
        repo=repo, title="replaced", instructions="HOLD:60", time_limit="4s"
    )["task_id"]
    _wait_for(
        lambda: any(r["status"] == "running" and r["pid"] for r in _runners(task_id)),
        what="the first worker",
    )
    first_pid = next(r["pid"] for r in _runners(task_id) if r["pid"])
    time.sleep(2.0)
    supervisor.steer_task(task_id, "HOLD:60 again")
    replaced_at = time.monotonic() - started
    _wait_for(
        lambda: any(r["pid"] and r["pid"] != first_pid for r in _runners(task_id)),
        what="the second worker",
    )
    second_pid = next(r["pid"] for r in _runners(task_id) if r["pid"] and r["pid"] != first_pid)
    # Past the first turn's 4 s: nothing may have reached the second worker yet.
    _wait_for(lambda: time.monotonic() - started > 4.8, timeout=10, what="the first limit")
    assert not [s for s in signalled if s[0] == second_pid], signalled
    _wait_for(lambda: _settled(task_id), timeout=40, what="the second turn to be stopped")
    took = time.monotonic() - started
    stopped = _events(task_id, turn_end.WORKER_STOPPED)
    assert len(stopped) == 1 and stopped[0]["over_limit"]
    assert took >= replaced_at + 3.5
    assert not _events(task_id, "error")


# --------------------------------------------------------------------------- #
# The drain stops the commands the supervisor started
# --------------------------------------------------------------------------- #


def test_a_push_still_running_when_the_drain_ends_is_stopped_and_the_turn_says_not_pushed(
    repo, mm_home, source_repo
) -> None:
    """A turn's-end push whose forge hangs: waited for inside the drain, then stopped
    (its whole group, the forge's hook with it), recorded as not pushed, and named."""
    marker = mm_home / "hook.pid"
    hook = Path(source_repo) / ".git" / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho $$ > {marker}\nexec sleep 60\n")
    hook.chmod(0o755)
    supervisor = Supervisor()
    supervisor.STOP_DRAIN_SECONDS = 1.0
    task_id = supervisor.dispatch_task(repo=repo, title="slow forge", instructions="x")["task_id"]
    hook_pid: int | None = None
    try:
        _wait_for(lambda: marker.exists() and marker.read_text().strip(), what="the push")
        hook_pid = int(marker.read_text())
        drained = supervisor.shutdown()
        assert drained["unfinished"] == [], drained
        [stopped] = drained["stopped_commands"]
        assert str(stopped["command"]).startswith("git push")
        assert not _alive(hook_pid), "the forge's hook outlived the stop"
        assert _status(task_id) == turn_end.WORKER_STOPPED
        [said] = _events(task_id, turn_end.WORKER_STOPPED)
        assert any("stopped by signal" in reason for reason in said["reasons"]), said
        assert _events(task_id, turn_end.PUSHED_BY_MANAGER) == []
        line = cli._drained(drained)
        assert "stopped 1 command(s)" in line and "`git push" in line
        [recorded] = [
            json.loads(r["payload"])
            for r in init_db().execute(
                "SELECT payload FROM events WHERE kind = 'supervisor_stopped_commands'"
            )
        ]
        assert recorded["commands"][0]["command"] == stopped["command"]
    finally:
        if hook_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(hook_pid, signal.SIGKILL)
