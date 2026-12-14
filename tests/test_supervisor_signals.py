"""A supervisor ended by a signal drains its workers the way `mm supervisor stop` does.

A detached supervisor took SIGTERM as "leave the serve loop": the socket and pid
file went, the runner threads died with the process, and every worker was left
running with no supervisor and a runner row nobody would close (to-do 932, B11).
Ctrl-C on `mm supervisor serve` drained, but nothing tested it. And a supervisor
started with SIGINT ignored passed the ignore to every worker, so the interrupt
a stop sends did nothing and each worker died only at the kill (to-do 940).

These tests spawn the real `mm supervisor serve` in a temp ``MM_HOME`` and signal
it, except where the thing under test is the in-process supervisor itself.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import middle_manager
from middle_manager import config, daemon, repos, turn_end
from middle_manager.state import init_db, store
from middle_manager.supervisor import procs
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.core import Supervisor

_SRC = os.path.dirname(os.path.dirname(middle_manager.__file__))

#: The real CLI's `main`, with the supervisor's drain bound shortened: the one
#: change a test makes to the code a spawned supervisor runs.
_SHORT_DRAIN = (
    "import sys\n"
    "from middle_manager.supervisor.core import Supervisor\n"
    "Supervisor.STOP_DRAIN_SECONDS = float(sys.argv[1])\n"
    "from middle_manager.cli import main\n"
    "sys.exit(main(sys.argv[2:]))\n"
)


def _env(home: Path) -> dict[str, str]:
    return dict(os.environ, MM_HOME=str(home), PYTHONPATH=_SRC)


def _mm(home: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "middle_manager", *args],
        env=_env(home),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _wait_for(predicate, timeout: float = 20.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0); `ps` says whether it is really running.
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _runners(task_id: int) -> list[dict]:
    rows = init_db().execute("SELECT * FROM runners WHERE task_id = ?", (task_id,)).fetchall()
    return [dict(r) for r in rows]


def _live_worker_pid(task_id: int) -> int | None:
    for row in _runners(task_id):
        if row["status"] == "running" and row["pid"]:
            return int(row["pid"])
    return None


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


@pytest.fixture
def home(mm_home, source_repo):
    """A temp home with a registered repo and a config that needs no disk headroom."""
    mm_home.mkdir(parents=True, exist_ok=True)
    cfg = config.MMConfig()
    cfg.health.min_free_gb = 0.0
    config.save_config(cfg, mm_home / "config.toml")
    added = repos.add_repo(source_repo)
    mm_home.joinpath("repo-name").write_text(added.name)
    yield mm_home
    # Never leave a supervisor or a worker behind, whatever the test did.
    with contextlib.suppress(Exception):
        daemon.stop("supervisor", grace=30.0)
    with contextlib.suppress(Exception):
        rows = init_db().execute("SELECT * FROM runners WHERE pid IS NOT NULL")
        for row in rows:
            # Only a group that is still this test's worker, by its recorded start.
            if procs.row_identity(row) != procs.WORKER:
                continue
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(int(row["pid"]), signal.SIGKILL)


def _dispatch(home: Path, instructions: str) -> int:
    resp = SupervisorClient().dispatch_task(
        repo=(home / "repo-name").read_text(),
        title="hold the turn open",
        instructions=instructions,
        provider="fake",
    )
    task_id = int(resp["task_id"])
    _wait_for(lambda: _ready_worker_pid(task_id) is not None, what="the worker to start")
    return task_id


def _ready_worker_pid(task_id: int) -> int | None:
    """The worker's pid once it answers SIGINT as its instructions say.

    The stand-in worker sets its SIGINT handler before it says its session, so a
    runner row with a session is a worker whose handler is in place. A signal sent
    on the pid alone, under load, could land before that and end it with no line in
    its SIGLOG (seen once at 14 workers).
    """
    for row in _runners(task_id):
        if row["status"] == "running" and row["pid"] and row["session_id"]:
            return int(row["pid"])
    return None


def _start_detached(home: Path, *, drain_seconds: float | None = None) -> int:
    args = ["supervisor", "serve", "--detach"]
    if drain_seconds is None:
        started = _mm(home, *args)
    else:
        started = subprocess.run(
            [sys.executable, "-c", _SHORT_DRAIN, str(drain_seconds), *args],
            env=_env(home),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    assert started.returncode == 0, started.stderr
    pid = daemon.running_pid("supervisor")
    assert pid is not None
    return pid


def _assert_recorded_and_closed(task_id: int, worker_pid: int) -> None:
    """The turn is `worker_stopped` and resumable, its row closed, its worker gone."""
    task = store.get_task(init_db(), task_id)
    assert task["status"] == turn_end.WORKER_STOPPED
    stopped = _events(task_id, turn_end.WORKER_STOPPED)
    assert len(stopped) == 1
    assert "the supervisor was stopped and interrupted this turn" in stopped[0]["summary"]
    assert not _events(task_id, "error")
    for row in _runners(task_id):
        assert row["status"] not in ("starting", "running"), row
        assert row["result_recorded"] == 1, row
    assert not _alive(worker_pid)


@pytest.mark.integration
def test_sigterm_to_a_detached_supervisor_drains_its_worker_and_a_restart_finds_nothing_dead(
    home,
) -> None:
    """B11: SIGTERM runs the same drain as `mm supervisor stop`, and says so in the log."""
    pid = _start_detached(home)
    task_id = _dispatch(home, "HOLD:60")
    worker = _live_worker_pid(task_id)
    assert worker is not None

    os.kill(pid, signal.SIGTERM)
    _wait_for(lambda: not _alive(pid), timeout=40, what="the supervisor to exit")

    _assert_recorded_and_closed(task_id, worker)
    log = (home / "run" / "supervisor.log").read_text()
    assert f"interrupted: task {task_id}" in log
    assert "supervisor stopped" in log
    assert not (home / "run" / "supervisor.pid").exists()

    # The next start needs no `mm reconcile`: nothing is dead, unknown or unproven.
    _start_detached(home)
    health = _mm(home, "health")
    assert health.returncode == 0, health.stderr
    for word in ("DEAD", "unknown", "unproven", "finishing"):
        assert word not in health.stdout, health.stdout
    status = _mm(home, "status")
    assert "INCIDENT" not in status.stdout, status.stdout
    resumed = _mm(home, "resume", str(task_id), "--message", "finish it")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    _wait_for(
        lambda: store.get_task(init_db(), task_id)["status"] == "worker_done",
        what="the resumed turn to finish",
    )


@pytest.mark.integration
def test_a_second_sigterm_during_the_drain_does_not_cut_it_short(home, tmp_path) -> None:
    """The drain is bounded; a second signal while it runs is said, and changes nothing."""
    pid = _start_detached(home)
    siglog = tmp_path / "sigint.log"
    task_id = _dispatch(home, f"HOLD:60 LINGER:2 SIGLOG:{siglog}")
    worker = _live_worker_pid(task_id)

    os.kill(pid, signal.SIGTERM)
    _wait_for(siglog.exists, what="the worker to be interrupted")
    os.kill(pid, signal.SIGTERM)  # while the worker winds down
    _wait_for(lambda: not _alive(pid), timeout=40, what="the supervisor to exit")

    _assert_recorded_and_closed(task_id, worker)
    assert siglog.read_text().splitlines() == ["SIGINT"]  # interrupted once, not twice
    log = (home / "run" / "supervisor.log").read_text()
    assert "SIGTERM: already stopping" in log
    assert f"interrupted: task {task_id}" in log


@pytest.mark.integration
def test_a_worker_that_ignores_the_interrupt_is_killed_by_the_drain_and_recorded(home) -> None:
    """Never left running with no supervisor and no record: the drain kills and says so."""
    pid = _start_detached(home, drain_seconds=1.0)
    task_id = _dispatch(home, "HOLD:60 IGNOREINT")
    worker = _live_worker_pid(task_id)

    os.kill(pid, signal.SIGTERM)
    _wait_for(lambda: not _alive(pid), timeout=40, what="the supervisor to exit")

    _assert_recorded_and_closed(task_id, worker)
    log = (home / "run" / "supervisor.log").read_text()
    assert f"killed after ignoring the interrupt: task {task_id}" in log


@pytest.mark.integration
def test_ctrl_c_on_supervisor_serve_drains_once_and_reaches_workers_only_through_it(
    home, tmp_path
) -> None:
    """946 b and 940: Ctrl-C, pressed twice, interrupts each worker exactly once.

    The terminal's Ctrl-C goes to the supervisor's whole process group; workers run
    in sessions of their own, so the only SIGINT they get is the drain's.
    """
    serve = subprocess.Popen(
        [sys.executable, "-m", "middle_manager", "supervisor", "serve"],
        env=_env(home),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,  # its own group, as a terminal's foreground job is
        # A terminal's foreground job has SIGINT at its default, whatever this test
        # runner inherited (a background job of a script has it ignored).
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        _wait_for(lambda: _ping_ok(), what="the supervisor to listen")
        siglog = tmp_path / "sigint.log"
        task_id = _dispatch(home, f"HOLD:60 LINGER:2 SIGLOG:{siglog}")
        worker = _live_worker_pid(task_id)

        os.killpg(serve.pid, signal.SIGINT)
        _wait_for(siglog.exists, what="the worker to be interrupted")
        os.killpg(serve.pid, signal.SIGINT)  # the impatient second press
        out, _ = serve.communicate(timeout=40)
    finally:
        if serve.poll() is None:
            serve.kill()
    assert serve.returncode == 0, out
    _assert_recorded_and_closed(task_id, worker)
    assert siglog.read_text().splitlines() == ["SIGINT"]
    assert "SIGINT: already stopping" in out
    assert f"interrupted: task {task_id}" in out and "supervisor stopped" in out


def _past_the_reset(pid: int) -> bool:
    """Whether ``pid`` has exec'd past :data:`runner._DEFAULT_SIGINT` into the worker."""
    shown = subprocess.run(
        ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True
    ).stdout
    return bool(shown.strip()) and "SIG_DFL" not in shown


def _ping_ok() -> bool:
    try:
        return bool(SupervisorClient().ping(timeout=1.0).get("ok"))
    except Exception:  # noqa: BLE001 - not listening yet
        return False


@pytest.mark.integration
def test_a_supervisor_with_sigint_ignored_still_interrupts_its_workers(
    mm_home, source_repo
) -> None:
    """940: the ignore is not passed on; the worker stops at the interrupt, not the kill."""
    added = repos.add_repo(source_repo)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        supervisor = Supervisor()
        supervisor.STOP_DRAIN_SECONDS = 8.0
        task_id = supervisor.dispatch_task(
            repo=added.name, title="hold", instructions="HOLD:60", provider="fake"
        )["task_id"]
        _wait_for(lambda: _live_worker_pid(task_id) is not None, what="the worker to start")
        worker = _live_worker_pid(task_id)
        # The launch's step that resets SIGINT runs for a few milliseconds after the
        # pid is recorded; an interrupt sent before it is ignored like the
        # supervisor's own, so the test interrupts what the step started.
        _wait_for(lambda: _past_the_reset(worker), what="the worker past its SIGINT reset")
        # And once the worker runs its own code: an interrupt that lands while the
        # interpreter is still starting can be swallowed by a site hook (a measured
        # coverage run's .pth catches everything while it imports).
        _wait_for(lambda: _ready_worker_pid(task_id) is not None, what="the worker to run")
        started = time.monotonic()
        drained = supervisor.shutdown()
        took = time.monotonic() - started
    finally:
        signal.signal(signal.SIGINT, previous)
    assert drained["interrupted"] == [task_id]
    assert drained["killed"] == [], drained
    assert took < 8.0
    _assert_recorded_and_closed(task_id, worker)


@pytest.mark.integration
def test_a_worker_launched_with_sigint_handled_is_started_as_it_was(mm_home) -> None:
    """Exec already resets a handled SIGINT, so the launch is unchanged unless it is ignored."""
    from middle_manager.supervisor.runner import interruptible_argv

    argv = [sys.executable, "-c", "pass"]
    # Handled, as in a supervisor started from a terminal, whatever this test
    # runner inherited (a background job of a script has SIGINT ignored).
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        assert interruptible_argv(argv, dict(os.environ)) == argv
    finally:
        signal.signal(signal.SIGINT, previous)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        wrapped = interruptible_argv(argv, dict(os.environ))
        with pytest.raises(FileNotFoundError):
            interruptible_argv(["no-such-worker-program"], {"PATH": "/nonexistent"})
    finally:
        signal.signal(signal.SIGINT, previous)
    assert wrapped[:4] == [sys.executable, "-I", "-S", "-c"]
    assert wrapped[-2:] == ["-c", "pass"]
    # The step really resets it: a child started through it with SIGINT ignored
    # reports the default disposition.
    probe = [
        sys.executable,
        "-c",
        "import signal; print(signal.getsignal(signal.SIGINT) is signal.SIG_IGN)",
    ]
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        plain = subprocess.run(probe, capture_output=True, text=True, check=True).stdout
        reset = subprocess.run(
            interruptible_argv(probe, dict(os.environ)), capture_output=True, text=True, check=True
        ).stdout
    finally:
        signal.signal(signal.SIGINT, previous)
    assert plain.strip() == "True" and reset.strip() == "False"


@pytest.mark.integration
def test_a_serve_loop_that_crashes_drains_its_workers_before_it_goes(
    mm_home, source_repo, tmp_path
) -> None:
    """B11's crash half: a worker is never left running with no supervisor and no record."""
    from middle_manager.supervisor.server import SupervisorServer

    added = repos.add_repo(source_repo)
    server = SupervisorServer(socket_path=f"/tmp/mm-crash-{os.getpid()}.sock")
    crash = {"now": False}
    # The maintenance runs on a thread of its own; the step the loop itself takes
    # is starting it, so that is where the loop is made to break.
    real_tick = server._tick_maintenance

    def tick() -> None:
        if crash["now"]:
            raise RuntimeError("the serve loop broke")
        real_tick()

    server._tick_maintenance = tick
    server.start_background()
    try:
        task_id = server.supervisor.dispatch_task(
            repo=added.name, title="hold", instructions="HOLD:60", provider="fake"
        )["task_id"]
        _wait_for(lambda: _live_worker_pid(task_id) is not None, what="the worker to start")
        worker = _live_worker_pid(task_id)
        crash["now"] = True
        assert server._thread is not None
        server._thread.join(timeout=40)
        assert not server._thread.is_alive()
    finally:
        server.stop()
    _assert_recorded_and_closed(task_id, worker)
    assert server.drained is not None and server.drained["interrupted"] == [task_id]
    deaths = [
        json.loads(r["payload"])
        for r in init_db().execute("SELECT payload FROM events WHERE kind = 'error'").fetchall()
    ]
    assert any("serve-loop" in json.dumps(d) for d in deaths)
    assert not os.path.exists(server.socket_path)


# --------------------------------------------------------------------------- #
# A detached process that fails after it reported ready (verdict 28, M1)
# --------------------------------------------------------------------------- #

#: The real CLI's `main`, with the serve loop's own step (starting the maintenance
#: pass, which runs on a thread of its own) made to raise once a flag file exists:
#: a serve loop that fails long after `ready("ok")`.
_CRASHING_SUPERVISOR = (
    "import os, sys\n"
    "from middle_manager.supervisor.server import SupervisorServer\n"
    "flag = os.environ['MM_TEST_CRASH_FLAG']\n"
    "real = SupervisorServer._tick_maintenance\n"
    "def tick(self):\n"
    "    if os.path.exists(flag):\n"
    "        raise RuntimeError('the serve loop broke')\n"
    "    return real(self)\n"
    "SupervisorServer._tick_maintenance = tick\n"
    "from middle_manager.cli import main\n"
    "sys.exit(main(sys.argv[1:]))\n"
)

#: The real CLI's `main`, with the detached watch's loop replaced by one that opens
#: the state database (as every tick does) and then fails.
_CRASHING_WATCH = (
    "import sys\n"
    "from middle_manager import watch\n"
    "from middle_manager.state import init_db\n"
    "def run(**_kw):\n"
    "    held = [init_db() for _ in range(4)]\n"
    "    for conn in held:\n"
    "        conn.execute('SELECT COUNT(*) FROM tasks').fetchone()\n"
    "    raise RuntimeError('the watch loop broke')\n"
    "watch.run = run\n"
    "from middle_manager.cli import main\n"
    "sys.exit(main(sys.argv[1:]))\n"
)


def _database_intact(home: Path) -> None:
    head = (home / "state.db").read_bytes()[:16]
    assert head == b"SQLite format 3\x00", f"the head of state.db was overwritten: {head!r}"
    init_db().execute("SELECT COUNT(*) FROM tasks").fetchone()


@pytest.mark.integration
def test_a_detached_supervisor_whose_serve_loop_fails_leaves_its_database_whole(
    home, tmp_path
) -> None:
    """M1: the failure's reason went to the ready pipe's closed descriptor, the database's."""
    flag = tmp_path / "crash.flag"
    env = dict(_env(home), MM_TEST_CRASH_FLAG=str(flag))
    started = subprocess.run(
        [sys.executable, "-c", _CRASHING_SUPERVISOR, "supervisor", "serve", "--detach"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert started.returncode == 0, started.stderr
    pid = daemon.running_pid("supervisor")
    assert pid is not None
    task_id = _dispatch(home, "HOLD:60")
    worker = _live_worker_pid(task_id)
    flag.touch()
    _wait_for(lambda: not _alive(pid), timeout=40, what="the supervisor to exit")
    _database_intact(home)
    _assert_recorded_and_closed(task_id, worker)
    log = (home / "run" / "supervisor.log").read_text()
    # The drain's summary and the reason are in the log, in that order, before it exits.
    said = log.index(f"interrupted: task {task_id}")
    failed = log.index("supervisor stopped: its serve loop failed (RuntimeError")
    assert said < failed
    assert "supervisor stopped: RuntimeError: the serve loop broke" in log
    assert "refused:" not in log


@pytest.mark.integration
def test_a_detached_watch_whose_loop_fails_leaves_the_database_whole(home) -> None:
    """M1 for `mm watch --detach`, which runs through the same detach."""
    init_db().execute("SELECT 1").fetchone()  # the database exists, with its header
    started = subprocess.run(
        [sys.executable, "-c", _CRASHING_WATCH, "watch", "--detach"],
        env=_env(home),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert started.returncode == 0, started.stderr
    log = home / "run" / "watch.log"
    _wait_for(lambda: daemon.running_pid("watch") is None, what="the watch to exit")
    _database_intact(home)
    assert "watch stopped: RuntimeError: the watch loop broke" in log.read_text()


def test_the_ready_pipe_is_never_written_after_it_is_closed(tmp_path) -> None:
    """M1's mark: once said (or closed), the descriptor's number is forgotten."""
    read_end, write_end = os.pipe()
    pipe = daemon._ReadyPipe(write_end)
    assert pipe.is_open
    pipe.say("ok")
    assert not pipe.is_open
    assert os.read(read_end, 100) == b"ok\n"
    os.close(read_end)
    # The number is reused by the next file opened, as the database's was.
    reused = os.open(tmp_path / "db", os.O_RDWR | os.O_CREAT)
    try:
        pipe.say("refused: too late")
        pipe.close()
        assert os.read(reused, 100) == b""
        assert (tmp_path / "db").read_bytes() == b""
    finally:
        os.close(reused)


# --------------------------------------------------------------------------- #
# SIGHUP drains too (verdict 28, M2)
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_sighup_to_a_detached_supervisor_drains_like_sigterm(home) -> None:
    """A closed terminal or `kill -HUP` drains: the worker is interrupted and recorded."""
    pid = _start_detached(home)
    task_id = _dispatch(home, "HOLD:60")
    worker = _live_worker_pid(task_id)
    os.kill(pid, signal.SIGHUP)
    _wait_for(lambda: not _alive(pid), timeout=40, what="the supervisor to drain and exit")
    _assert_recorded_and_closed(task_id, worker)
    assert f"interrupted: task {task_id}" in (home / "run" / "supervisor.log").read_text()


def test_sighup_drains_a_foreground_serve_and_stays_ignored_under_nohup(home) -> None:
    """Foreground: SIGHUP drains. Started with SIGHUP ignored (`nohup`), it stays ignored."""
    from middle_manager.supervisor.server import SupervisorServer

    server = SupervisorServer(socket_path=f"/tmp/mm-hup-{os.getpid()}.sock")
    previous = {
        sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    }
    try:
        server.stop_on_signals()
        assert signal.getsignal(signal.SIGHUP) not in (signal.SIG_DFL, signal.SIG_IGN)
        signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)
        assert server._drain_on_exit and server._stop.is_set()
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        server.stop_on_signals()
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
