"""The supervisor answers while its once-a-minute maintenance waits on tools.

The serve loop ran the maintenance ticks (due reviews, worker health with its
orphan marks and pending continuations, retiring notes) on the thread that
accepts connections. A tick that waited (a forge check per orphan, a pending
continuation's resume leasing and fetching, a memory sweep's git reads) kept
every command waiting with it: `mm status` and `mm health` said the supervisor
may be hung, and a stop could time out. The maintenance now runs on a thread of
its own, the ping says which step it is in, and a mark of an orphan and a
launch of the same task happen in one order.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from middle_manager import health, process_group, repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.state import init_db, store
from middle_manager.supervisor import core, version
from middle_manager.supervisor.client import (
    SupervisorClient,
    SupervisorNotAnswering,
    SupervisorUnavailable,
)
from middle_manager.supervisor.core import LaunchRefused, Supervisor
from middle_manager.supervisor.server import SupervisorServer, default_socket_path


def _wait_for(predicate, timeout: float = 20.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def _runner(runner_id: str):
    return store.get_runner(init_db(), runner_id)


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


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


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


def _config(limit: int = 4) -> None:
    save_config(
        MMConfig(
            worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", limit)
        )
    )


@pytest.fixture
def team(mm_home, source_repo):
    _config()
    added = repos.add_repo(source_repo)
    return Supervisor(), added


def _finished_task(sup: Supervisor, repo: str) -> int:
    """A task whose first turn ran and ended, with its lease, worktree and session."""
    task_id = sup.dispatch_task(repo=repo, title="work", provider="fake")["task_id"]
    _wait_for(
        lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive(),
        what="the first turn to end",
    )
    return task_id


def _orphan(task_id: int, runner_id: str = "r-gone") -> str:
    """Make the task look like an earlier supervisor's: `in_progress`, its worker gone."""
    conn = init_db()
    store.set_task_status(conn, task_id, "in_progress")
    store.register_runner(conn, runner_id=runner_id, task_id=task_id, provider="fake")
    store.update_runner(
        conn, runner_id, pid=_dead_pid(), pid_started="Thu Dec  3 00:00:00 2026", status="running"
    )
    return runner_id


# --------------------------------------------------------------------------- #
# The maintenance runs on a thread of its own (ruling points 1 and 2)
# --------------------------------------------------------------------------- #


def test_a_pass_runs_off_the_loop_one_at_a_time_in_the_old_order_once_a_minute(mm_home):
    server = SupervisorServer(socket_path=str(mm_home / "unused.sock"))
    ran: list[tuple[str, str]] = []
    go = threading.Event()

    def step(name: str):
        def tick() -> None:
            ran.append((name, threading.current_thread().name))
            if name == "health":
                assert go.wait(30), "the test never let the pass go on"

        return tick

    server._tick_assessments = step("assessments")
    server._tick_health = step("health")
    server._tick_memory = step("memory")

    started = time.monotonic()
    server._tick_maintenance()
    assert time.monotonic() - started < 0.5, "starting a pass waited on it"
    _wait_for(lambda: len(ran) == 2, what="the pass to reach its health step")
    first = server._maintenance_thread
    # The minute has passed, but the pass still runs: no second one starts beside it.
    server._last_maintenance_tick = 0.0
    server._tick_maintenance()
    assert server._maintenance_thread is first
    go.set()
    first.join(10)
    assert [name for name, _ in ran] == ["assessments", "health", "memory"]
    assert {where for _, where in ran} == {"maintenance"}
    assert server.supervisor.maintenance_thread is first, "the drain is told of the pass"
    # Within the minute nothing starts; past it, the next pass does.
    server._last_maintenance_tick = time.monotonic()
    server._tick_maintenance()
    assert server._maintenance_thread is first
    server._last_maintenance_tick = 0.0
    server._tick_maintenance()
    assert server._maintenance_thread is not first
    server._maintenance_thread.join(10)
    assert [name for name, _ in ran][3:] == ["assessments", "health", "memory"]


def test_no_pass_starts_once_the_supervisor_is_stopping_and_a_stop_ends_one_between_steps(
    mm_home,
):
    server = SupervisorServer(socket_path=str(mm_home / "unused.sock"))
    ran: list[str] = []
    server._tick_assessments = lambda: (ran.append("assessments"), server._stop.set())
    server._tick_health = lambda: ran.append("health")
    server._tick_memory = lambda: ran.append("memory")
    server._tick_maintenance()
    server._maintenance_thread.join(10)
    assert ran == ["assessments"], "a stop ends the pass at its next step"

    server = SupervisorServer(socket_path=str(mm_home / "unused.sock"))
    server.supervisor._stopping.set()
    server._tick_maintenance()
    assert server._maintenance_thread is None


# --------------------------------------------------------------------------- #
# The ping says the pass and its step; `mm health` names a long one (point 4)
# --------------------------------------------------------------------------- #


def test_the_ping_says_how_long_the_pass_has_run_and_its_step(mm_home, monkeypatch):
    server = SupervisorServer(socket_path=str(mm_home / "unused.sock"))
    inside, go = threading.Event(), threading.Event()

    def mark_orphans():
        inside.set()
        assert go.wait(30), "the test never let the mark go on"
        return []

    monkeypatch.setattr(server.supervisor, "mark_orphans", mark_orphans)
    assert server._dispatch({"cmd": "ping"})["maintenance"] is None
    server._tick_maintenance()
    try:
        _wait_for(inside.is_set, what="the pass to reach the orphan step")
        time.sleep(0.2)
        said = server._dispatch({"cmd": "ping"})["maintenance"]
        assert said["step"] == "marking orphaned workers (ps, forge check)"
        assert said["seconds"] >= 0.2
    finally:
        go.set()
    server._maintenance_thread.join(10)
    assert server._dispatch({"cmd": "ping"})["maintenance"] is None


def test_mm_health_names_a_pass_past_five_minutes(mm_home, monkeypatch, capsys):
    from middle_manager.cli import main

    step = "retrying pending continuations (lease, worktree sync)"
    assert health.long_maintenance_pass(None) is None
    assert health.long_maintenance_pass({"ok": True}) is None  # too old to say
    assert health.long_maintenance_pass({"maintenance": None}) is None
    young = {"maintenance": {"step": step, "seconds": 299.0}}
    assert health.long_maintenance_pass(young) is None
    old = {"ok": True, "maintenance": {"step": step, "seconds": 7 * 60 + 5.0}}
    line = health.long_maintenance_pass(old)
    assert line is not None and "7m" in line and step in line

    monkeypatch.setattr(version, "probe", lambda: (old, None))
    monkeypatch.setattr(version, "mismatch", lambda ping: None)
    main(["health"])
    assert line in capsys.readouterr().out
    main(["health", "--json"])
    assert json.loads(capsys.readouterr().out)["supervisor_long_pass"] == line


# --------------------------------------------------------------------------- #
# The ping never waits on the supervisor's lock (point 6)
# --------------------------------------------------------------------------- #


def test_the_ping_answers_while_the_supervisors_lock_is_held(mm_home):
    server = SupervisorServer(socket_path=str(mm_home / "unused.sock"))
    sup = server.supervisor
    sup._executions["leasing"] = core._Execution(token="leasing", task_id=7)
    with sup._lock:
        sup._publish_launching_locked()
    answered: list[dict] = []
    # Held as a turn's ending holds it across a database write in SQLite's busy wait.
    with sup._lock:
        asker = threading.Thread(target=lambda: answered.append(server._dispatch({"cmd": "ping"})))
        started = time.monotonic()
        asker.start()
        asker.join(2)
        took = time.monotonic() - started
        assert answered, "the ping waited on the supervisor's lock"
    assert took < 0.5
    assert answered[0]["launching"] == [7]


class _OwnedLock:
    """``threading.Lock`` that knows which thread holds it, to catch a tool call under it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.owner: int | None = None

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        got = self._lock.acquire(blocking, timeout)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self) -> None:
        self.owner = None
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


@pytest.mark.integration
def test_the_supervisors_lock_is_never_held_across_a_tool_call(team, monkeypatch):
    """Every process started while a launch, a turn's end, a mark and a drain run."""
    sup, added = team
    held = _OwnedLock()
    sup._lock = held
    started: list[str] = []
    under_lock: list[str] = []
    real_init = subprocess.Popen.__init__

    def init(self, args, *a, **kw):
        named = " ".join(map(str, args)) if isinstance(args, list | tuple) else str(args)
        started.append(named)
        if held.owner == threading.get_ident():
            under_lock.append(named)
        real_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)

    task_id = _finished_task(sup, added.name)
    runner = _orphan(task_id)
    assert [m["task_id"] for m in sup.mark_orphans()] == [task_id]
    assert _runner(runner)["status"] == "orphaned"
    sup.reconcile()
    sup.resume_task(task_id, "carry on")
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())
    sup.retry_deferred_continuations()
    sup.shutdown()

    assert any("git" in s for s in started) and any("fake_worker" in s for s in started)
    assert under_lock == []


# --------------------------------------------------------------------------- #
# Orphan marking and launch admission happen in one order (point 1b)
# --------------------------------------------------------------------------- #


def _hold_the_mark_after_its_proof(monkeypatch, runner_id: str):
    """Hold `mark_orphans` once `ps` has proven ``runner_id``'s worker gone, before it locks."""
    decided, go = threading.Event(), threading.Event()
    real = core._provably_gone

    def provably_gone(row) -> bool:
        gone = real(row)
        if gone and row["id"] == runner_id and not decided.is_set():
            decided.set()
            assert go.wait(30), "the test never let the mark go on"
        return gone

    monkeypatch.setattr(core, "_provably_gone", provably_gone)
    return decided, go


def _in_thread(target) -> tuple[threading.Thread, dict]:
    out: dict = {}

    def run() -> None:
        try:
            out["result"] = target()
        except BaseException as exc:  # noqa: BLE001 - the test reads it
            out["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, out


@pytest.mark.integration
def test_a_resume_admitted_just_before_the_mark_runs_and_nothing_is_marked(
    team, gates, monkeypatch
):
    """(i) The mark has proven the worker gone; a resume is admitted; then the mark looks."""
    sup, added = team
    task_id = _finished_task(sup, added.name)
    old = _orphan(task_id)
    decided, go_mark = _hold_the_mark_after_its_proof(monkeypatch, old)
    admitted, go_launch = threading.Event(), threading.Event()
    real_launch = sup._launch_resumed

    def launch(*args, **kwargs):
        admitted.set()
        assert go_launch.wait(30), "the test never let the launch go on"
        return real_launch(*args, **kwargs)

    monkeypatch.setattr(sup, "_launch_resumed", launch)
    marking, mark = _in_thread(sup.mark_orphans)
    try:
        _wait_for(decided.is_set, what="the mark to prove the worker gone")
        resuming, resume = _in_thread(
            lambda: sup.resume_task(task_id, f"carry on {gates.hold('resumed')}")
        )
        _wait_for(admitted.is_set, what="the resume to be admitted")
        assert sup.launching() == [task_id], "admitted, with no runner row of its own yet"
        go_mark.set()
        marking.join(20)
        assert mark == {"result": []}, mark
        assert _status(task_id) == "in_progress"
        assert _events(task_id, "error") == []
    finally:
        go_mark.set()
        go_launch.set()
    resuming.join(30)
    assert "error" not in resume, resume
    _wait_for(lambda: any(r["status"] == "running" for r in store.task_runners(init_db(), task_id)))
    assert _status(task_id) == "in_progress"
    rows = store.task_runners(init_db(), task_id)
    assert [r["id"] for r in rows if r["status"] == "orphaned"] == []
    assert _runner(old)["status"] != "orphaned", "the resume closed it, the mark never did"
    # A later mark leaves the running worker alone: its thread holds it.
    assert sup.mark_orphans() == []
    gates.release("resumed")
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())


@pytest.mark.integration
def test_a_launch_admitted_while_the_row_is_still_open_is_seen_by_the_mark(team, monkeypatch):
    """(i) In memory only: the row is still `running`, no runner of the launch exists yet."""
    sup, added = team
    task_id = _finished_task(sup, added.name)
    old = _orphan(task_id)
    decided, go_mark = _hold_the_mark_after_its_proof(monkeypatch, old)
    marking, mark = _in_thread(sup.mark_orphans)
    try:
        _wait_for(decided.is_set, what="the mark to prove the worker gone")
        # Admitted beside the open row, as a resume past a pid a person cleared is.
        execution = sup._admit(
            init_db(), limit=4, task_id=task_id, ignore_runner_ids=frozenset({old})
        )
    finally:
        go_mark.set()
    marking.join(20)
    assert mark == {"result": []}, mark
    assert _status(task_id) == "in_progress"
    assert _runner(old)["status"] == "running", "nothing was written"
    assert _events(task_id, "error") == []
    sup._release(execution)


@pytest.mark.integration
def test_a_resume_checked_across_the_mark_is_refused_and_reconcile_then_resume_work(
    team, gates, monkeypatch
):
    """(ii) The resume read the task, the mark wrote first: refused, with what to do."""
    sup, added = team
    task_id = _finished_task(sup, added.name)
    old = _orphan(task_id)
    checking, go = threading.Event(), threading.Event()
    real_close = sup._close_gone_rows

    def close_gone_rows(conn, task):
        checking.set()
        assert go.wait(30), "the test never let the resume go on"
        return real_close(conn, task)

    monkeypatch.setattr(sup, "_close_gone_rows", close_gone_rows)
    resuming, resume = _in_thread(lambda: sup.resume_task(task_id, "carry on"))
    try:
        _wait_for(checking.is_set, what="the resume to read the task")
        assert [m["task_id"] for m in sup.mark_orphans()] == [task_id]
    finally:
        go.set()
    resuming.join(30)
    refused = resume.get("error")
    assert isinstance(refused, LaunchRefused), resume
    assert refused.code == "marked_for_recovery"
    assert f"task {task_id} was just marked for recovery" in str(refused)
    assert f"Run `mm reconcile`, then `mm resume {task_id}`" in str(refused)
    assert _status(task_id) == "needs_recovery"
    assert _runner(old)["status"] == "orphaned"
    assert sup.launching() == [] and not _events(task_id, "resumed")[1:]

    monkeypatch.setattr(sup, "_close_gone_rows", real_close)
    sup.reconcile()
    sup.resume_task(task_id, f"carry on {gates.hold('again')}")
    _wait_for(lambda: any(r["status"] == "running" for r in store.task_runners(init_db(), task_id)))
    assert _status(task_id) == "in_progress"
    gates.release("again")
    _wait_for(lambda: _status(task_id) == "worker_done" and not sup._threads[task_id].is_alive())


# --------------------------------------------------------------------------- #
# Connections: a read limit, and "did not answer" vs "not running" (point 5)
# --------------------------------------------------------------------------- #


def _started(server: SupervisorServer) -> SupervisorClient:
    server.start_background()
    client = SupervisorClient(server.socket_path)
    _wait_for(lambda: _pings(client), what="the supervisor to answer")
    return client


def _pings(client: SupervisorClient) -> bool:
    with contextlib.suppress(Exception):
        return bool(client.ping(timeout=1).get("ok"))
    return False


@pytest.mark.integration
def test_a_client_that_sends_nothing_is_dropped_at_the_read_limit(mm_home, monkeypatch):
    monkeypatch.setattr(SupervisorServer, "READ_LIMIT_SECONDS", 0.5)
    server = SupervisorServer(socket_path=f"/tmp/mm-silent-{os.getpid()}.sock")
    client = _started(server)
    try:
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        silent.settimeout(10)
        silent.connect(server.socket_path)
        started = time.monotonic()
        with silent:
            assert client.ping(timeout=2)["ok"], "a silent client holds up nobody"
            assert silent.recv(1) == b"", "the connection was dropped"
        assert time.monotonic() - started < 5
    finally:
        server.stop()


def test_a_connect_that_times_out_did_not_answer(mm_home, monkeypatch):
    from middle_manager.supervisor import client as client_mod

    class Slow(socket.socket):
        def connect(self, _address) -> None:
            raise TimeoutError("timed out")

    monkeypatch.setattr(client_mod.socket, "socket", Slow)
    with pytest.raises(SupervisorNotAnswering):
        SupervisorClient().ping(timeout=0.2)
    ping, down = version.probe(timeout=0.2)
    assert ping is None and down.startswith("supervisor: did not answer within 0.2s")


def test_a_full_queue_did_not_answer_and_a_refusal_with_nobody_there_is_not_running(mm_home):
    """macOS refuses a connect when the listen queue is full; Linux waits until it times out."""
    from middle_manager.supervisor.server import owner_lock_path

    path = default_socket_path()
    os.makedirs(os.path.dirname(owner_lock_path()), exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)
    queued: list[socket.socket] = []
    owner = os.open(owner_lock_path(), os.O_RDWR | os.O_CREAT, 0o644)
    import fcntl

    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a supervisor runs, and accepts nothing
    try:
        for _ in range(64):
            waiting = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            waiting.settimeout(0.2)
            queued.append(waiting)
            try:
                waiting.connect(path)
            except OSError:
                break
        else:
            raise AssertionError("the listen queue never filled")
        ping, down = version.probe(timeout=0.3)
        assert ping is None and down.startswith("supervisor: did not answer")
    finally:
        os.close(owner)
        for waiting in queued:
            waiting.close()
        listener.close()
        os.unlink(path)

    # Nothing holds the lock and nothing listens on the path left behind: not running.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(path)
    stale.close()
    try:
        with pytest.raises(SupervisorUnavailable):
            SupervisorClient().ping(timeout=0.3)
        assert version.probe(timeout=0.3) == (None, version.NOT_RUNNING)
    finally:
        os.unlink(path)


# --------------------------------------------------------------------------- #
# A stand-in lease waiting inside a pending continuation's resume (point 7)
# --------------------------------------------------------------------------- #


STAND_IN_SECONDS = 5


def _pending_continuation(added, gates) -> int:
    """A finished task with a steer queued and deferred: the next supervisor's pass resumes it."""
    sup = Supervisor()
    task_id = _finished_task(sup, added.name)
    conn = init_db()
    run_id = store.get_task(conn, task_id)["run_id"]
    steer = store.append_event(
        conn,
        kind="steer",
        payload={
            "task_id": task_id,
            "mode": "checkpoint_pending",
            "message": f"after restart {gates.hold('continued')}",
        },
        run_id=run_id,
        task_id=task_id,
    )
    store.append_event(
        conn,
        kind="continuation_deferred",
        payload={
            "task_id": task_id,
            "kind": "steer",
            "reason": "worker capacity is full",
            "reason_code": "capacity",
            "steer_events": [steer],
        },
        run_id=run_id,
        task_id=task_id,
    )
    sup.shutdown()
    process_group.reopen()
    return task_id


def _with_stand_in_lease(server: SupervisorServer, tmp_path: Path):
    """The resume's lease step first runs a stand-in that waits, through process_group."""
    entered = threading.Event()
    pid_file = tmp_path / "stand-in.pid"
    sup = server.supervisor
    real = sup._ensure_worktree

    def ensure_worktree(conn, task):
        entered.set()
        process_group.run(
            ["sh", "-c", f"echo $$ > {pid_file}; exec sleep {STAND_IN_SECONDS}"], timeout=60
        )
        return real(conn, task)

    sup._ensure_worktree = ensure_worktree
    return entered, pid_file


def _while_the_stand_in_waits(server, client, added, gates, entered, pid_file, task_id) -> float:
    """What a person can do while the pass waits: ping, and dispatch another task."""
    _wait_for(entered.is_set, what="the pass to reach the stand-in lease")
    _wait_for(lambda: pid_file.exists() and pid_file.read_text().strip(), what="the stand-in")
    started = time.monotonic()
    ping = client.ping(timeout=5)
    took = time.monotonic() - started
    assert took < 0.5, f"the ping took {took:.3f}s"
    assert ping["maintenance"]["step"] == "retrying pending continuations (lease, worktree sync)"
    assert ping["launching"] == [task_id]
    other = client.dispatch_task(
        repo=added.name, title="other", instructions=gates.hold("other"), provider="fake"
    )
    assert other.get("ok") and other["task_id"] != task_id, other
    assert server._maintenance_thread.is_alive(), "the pass was still waiting"
    return took


@pytest.mark.integration
@pytest.mark.serial
def test_while_a_stand_in_lease_waits_the_supervisor_answers_and_a_stop_drains(
    mm_home, source_repo, gates, tmp_path
):
    _config()
    added = repos.add_repo(source_repo)
    task_id = _pending_continuation(added, gates)
    server = SupervisorServer(socket_path=f"/tmp/mm-stand-in-{os.getpid()}.sock")
    entered, pid_file = _with_stand_in_lease(server, tmp_path)
    client = _started(server)
    try:
        _while_the_stand_in_waits(server, client, added, gates, entered, pid_file, task_id)
        stand_in = int(pid_file.read_text())
        started = time.monotonic()
        drained = client.shutdown()
        took = time.monotonic() - started
    finally:
        server.stop()
    limit = Supervisor.STOP_DRAIN_SECONDS + Supervisor.STOP_KILL_SECONDS
    assert drained.get("ok") and took < limit, (took, drained)
    assert not _alive(stand_in), "the stand-in outlived the stop"
    assert not server._maintenance_thread.is_alive(), "the drain joined the pass"


@pytest.mark.integration
@pytest.mark.serial
def test_while_a_stand_in_lease_waits_a_stop_signal_is_acted_on_within_a_second(
    mm_home, source_repo, gates, tmp_path
):
    _config()
    added = repos.add_repo(source_repo)
    task_id = _pending_continuation(added, gates)
    server = SupervisorServer(socket_path=f"/tmp/mm-stand-in-sig-{os.getpid()}.sock")
    entered, pid_file = _with_stand_in_lease(server, tmp_path)
    previous = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    try:
        client = _started(server)
        server.stop_on_signals()
        _while_the_stand_in_waits(server, client, added, gates, entered, pid_file, task_id)
        stand_in = int(pid_file.read_text())
        started = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)
        _wait_for(server.supervisor._stopping.is_set, timeout=1.0, what="the drain to start")
        acted = time.monotonic() - started
        assert server._thread is not None
        limit = Supervisor.STOP_DRAIN_SECONDS + Supervisor.STOP_KILL_SECONDS
        server._thread.join(limit)
        took = time.monotonic() - started
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        server.stop()
    assert acted < 1.0
    assert not server._thread.is_alive() and took < limit, took
    assert server.drained is not None
    assert not _alive(stand_in), "the stand-in outlived the stop"
    assert not server._maintenance_thread.is_alive(), "the drain joined the pass"
