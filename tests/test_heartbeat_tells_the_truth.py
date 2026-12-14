"""The heartbeat and health tell the truth about time (issue #103, and the sleep finding).

Three things went wrong in opposite directions. Twice (2026-09-23 and 2026-10-06) the
detached heartbeat stayed alive but stopped ticking while a worker was in flight; a
quiet heartbeat writes no line, so nothing could tell quiet from hung, `--detach`
refused to start another beside the hung one, and a person found it about 45 minutes
later. After a power-loss restart nothing said that no heartbeat ran at all. And after
any sleep longer than the quiet threshold, every live worker read "quiet, probably
stuck" on wake, because silence was measured on the wall clock while limits use the
monotonic clock, which stands still while the machine sleeps.

Every clock here is passed in; nothing sleeps for real.
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from middle_manager import awake, cli, daemon, health, watch
from middle_manager.setup import doctor
from middle_manager.state import init_db, store

_SRC = str(Path(__file__).resolve().parents[1] / "src")

#: 02:23 UTC; six hours and twelve minutes of sleep and one awake minute end at 08:36.
DOZE = datetime(2026, 12, 10, 2, 23, tzinfo=UTC)
SIX_HOURS = 6 * 3600 + 12 * 60
QUIET = timedelta(minutes=15)


@pytest.fixture
def conn(mm_home, monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)
    monkeypatch.setattr(health, "_pid_alive", lambda pid: True)
    return init_db()


def _in_flight(conn, *, heard: datetime | None = None, title: str = "build") -> int:
    run_id = store.create_run(conn, title)
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, "in_progress")
    store.register_runner(conn, runner_id=f"r{task_id}", task_id=task_id, provider="claude")
    store.update_runner(conn, f"r{task_id}", pid=4242, status="running")
    if heard is not None:
        conn.execute(
            "INSERT INTO events (run_id, task_id, seq, kind, payload, created_at) "
            "VALUES (?, ?, 1, 'worker_text', '{}', ?)",
            (run_id, task_id, heard.isoformat()),
        )
        conn.commit()
    return task_id


def _slept(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE kind = ? ORDER BY id", (awake.SLEPT_EVENT,)
    ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def _ts(when: datetime) -> float:
    return when.timestamp()


# --------------------------------------------------------------------------- #
# Sleep is recorded, once, and silence is awake time
# --------------------------------------------------------------------------- #


def test_a_six_hour_sleep_makes_no_worker_quiet_and_no_heartbeat_stale(conn) -> None:
    task_id = _in_flight(conn, heard=DOZE)
    assert awake.note(conn, by="heartbeat", wall=_ts(DOZE), mono=1000.0) is None  # first pair
    steps = watch.TickSteps(interval=300, mono=lambda: 1000.0, wall=lambda: _ts(DOZE))
    steps.start()
    steps.finish()

    woke = DOZE + timedelta(seconds=SIX_HOURS + 60)
    said = awake.note(conn, by="heartbeat", wall=_ts(woke), mono=1060.0)
    assert said is not None and said["seconds"] == SIX_HOURS
    assert said["summary"] == "the machine slept 6 h 12 min, until 08:36 UTC"
    assert said["until"] == woke.isoformat(timespec="seconds")

    (entry,) = health.check(conn, quiet_after=QUIET, now=woke)
    assert entry["task_id"] == task_id and entry["verdict"] == "alive"
    assert watch.staleness(os.getpid(), mono=1060.0) is None  # one awake minute, not six hours


def test_fifteen_awake_minutes_of_silence_after_the_wake_make_a_worker_quiet(conn) -> None:
    task_id = _in_flight(conn, heard=DOZE)
    awake.note(conn, by="supervisor", wall=_ts(DOZE), mono=1000.0)
    woke = DOZE + timedelta(seconds=SIX_HOURS + 60)
    awake.note(conn, by="supervisor", wall=_ts(woke), mono=1060.0)

    (entry,) = health.check(conn, quiet_after=QUIET, now=woke + timedelta(minutes=14))
    assert entry["verdict"] == "alive"
    later = woke + timedelta(minutes=16)
    (entry,) = health.check(conn, quiet_after=QUIET, now=later)
    assert entry["verdict"] == "quiet" and entry["silent_seconds"] == 16 * 60
    flagged = health.flag_quiet_workers(conn, quiet_after=QUIET, already_flagged=set(), now=later)
    assert [e["task_id"] for e in flagged] == [task_id]


def test_a_sleep_no_pass_has_recorded_yet_is_not_silence(conn) -> None:
    """The first minute after a wake, before a pass records it: `mm health` reads the pair."""
    _in_flight(conn, heard=DOZE)
    awake.note(conn, by="supervisor", wall=_ts(DOZE), mono=1000.0)
    woke = DOZE + timedelta(seconds=SIX_HOURS + 60)
    (entry,) = health.check(conn, quiet_after=QUIET, now=woke, mono=1060.0)
    assert entry["verdict"] == "alive"
    assert _slept(conn) == []  # a look records nothing


def test_two_sleeps_in_a_row_are_two_events(conn) -> None:
    awake.note(conn, by="heartbeat", wall=_ts(DOZE), mono=0.0)
    first = DOZE + timedelta(hours=2, seconds=300)
    awake.note(conn, by="heartbeat", wall=_ts(first), mono=300.0)
    second = first + timedelta(hours=1, seconds=300)
    awake.note(conn, by="heartbeat", wall=_ts(second), mono=600.0)
    assert [p["seconds"] for p in _slept(conn)] == [7200, 3600]


def test_the_supervisor_and_the_heartbeat_record_one_sleep_once(conn) -> None:
    awake.note(conn, by="supervisor", wall=_ts(DOZE), mono=0.0)
    woke = DOZE + timedelta(hours=3, seconds=60)
    assert awake.note(conn, by="supervisor", wall=_ts(woke), mono=60.0) is not None
    later = woke + timedelta(seconds=240)
    assert awake.note(conn, by="heartbeat", wall=_ts(later), mono=300.0) is None
    assert [(p["noticed_by"], p["seconds"]) for p in _slept(conn)] == [("supervisor", 3 * 3600)]


def test_a_wall_clock_set_backwards_is_not_a_sleep(conn) -> None:
    awake.note(conn, by="heartbeat", wall=_ts(DOZE), mono=0.0)
    back = DOZE - timedelta(hours=1)
    assert awake.note(conn, by="heartbeat", wall=_ts(back), mono=300.0) is None
    assert awake.note(conn, by="heartbeat", wall=_ts(back) + 300, mono=600.0) is None
    assert _slept(conn) == []


def test_a_restart_of_the_machine_or_a_long_gap_is_not_a_sleep(conn) -> None:
    awake.note(conn, by="heartbeat", wall=_ts(DOZE), mono=50_000.0)
    # The monotonic clock went back: the machine restarted.
    assert awake.note(conn, by="heartbeat", wall=_ts(DOZE) + 9000, mono=100.0) is None
    # No pass for over half an hour of awake time: the wake cannot be placed.
    assert awake.note(conn, by="heartbeat", wall=_ts(DOZE) + 99_000, mono=4000.0) is None
    assert _slept(conn) == []


def test_the_heartbeat_says_a_sleep_once(conn, monkeypatch) -> None:
    _in_flight(conn)  # heard from now: it is in flight, so every tick is said
    clocks = {"wall": time.time(), "mono": 10_000.0, "sleeps": 0}

    def sleep(seconds: float) -> None:
        clocks["sleeps"] += 1
        if clocks["sleeps"] == 1:  # the lid closes for six hours during the first wait
            clocks["wall"] += SIX_HOURS
        clocks["wall"] += seconds
        clocks["mono"] += seconds
        if clocks["sleeps"] >= 3:
            raise KeyboardInterrupt

    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        watch.run(
            interval=300,
            out=out,
            sleep=sleep,
            clock=lambda: datetime.fromtimestamp(clocks["wall"], UTC),
            mono=lambda: clocks["mono"],
        )
    lines = out.getvalue().splitlines()
    assert len(lines) == 3
    assert "slept" not in lines[0]
    assert "the machine slept 6 h 12 min, until" in lines[1]
    assert "t1 in_progress alive" in lines[1]  # not quiet: the sleep is not silence
    assert "slept" not in lines[2]
    assert "machine_slept" not in out.getvalue()  # not also counted as an event


def test_the_supervisor_records_the_sleep_before_it_judges_silence(conn, monkeypatch) -> None:
    from middle_manager.supervisor.server import SupervisorServer

    task_id = _in_flight(conn, heard=datetime.now(UTC) - timedelta(hours=6))
    wall, mono = awake.clocks()
    awake.pair_path().parent.mkdir(parents=True, exist_ok=True)
    awake.pair_path().write_text(
        json.dumps({"wall": wall - 6 * 3600 - 60, "mono": mono - 60}), encoding="utf-8"
    )
    server = SupervisorServer(socket_path=str(awake.pair_path().parent / "t.sock"))
    for quiet_step in ("_tick_assessments", "_tick_memory"):
        monkeypatch.setattr(server, quiet_step, lambda: None)
    monkeypatch.setattr(server.supervisor, "mark_orphans", lambda: None)
    monkeypatch.setattr(server.supervisor, "retry_deferred_continuations", lambda: None)

    server._maintenance_pass()

    (said,) = _slept(conn)
    assert said["noticed_by"] == "supervisor" and said["seconds"] >= 6 * 3600 - 5
    kinds = [
        r["kind"] for r in conn.execute("SELECT kind FROM events WHERE task_id = ?", (task_id,))
    ]
    assert "worker_quiet" not in kinds


def _a_recent_sleep(conn, *, ended_ago: timedelta) -> None:
    until = datetime.now(UTC) - ended_ago
    store.append_event(
        conn,
        kind=awake.SLEPT_EVENT,
        payload={
            "from": (until - timedelta(seconds=SIX_HOURS)).isoformat(timespec="seconds"),
            "until": until.isoformat(timespec="seconds"),
            "seconds": SIX_HOURS,
        },
    )


def test_status_and_health_show_a_sleep_that_ended_within_the_hour(conn, capsys) -> None:
    _a_recent_sleep(conn, ended_ago=timedelta(minutes=14))
    cli.main(["status"])
    assert "sleep:   the machine slept 6 h 12 min, until " in capsys.readouterr().out
    cli.main(["health"])
    assert "sleep: the machine slept 6 h 12 min, until " in capsys.readouterr().out
    cli.main(["health", "--json"])
    assert "(14 min ago)" in json.loads(capsys.readouterr().out)["last_sleep"]


def test_a_sleep_that_ended_over_an_hour_ago_is_not_shown(conn, capsys) -> None:
    _a_recent_sleep(conn, ended_ago=timedelta(minutes=61))
    cli.main(["status"])
    cli.main(["health"])
    assert "machine slept" not in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Each tick is recorded; a stale heartbeat is named; a slow tick is said
# --------------------------------------------------------------------------- #


def _old_tick(pid: int, *, intervals: float, step: str | None = None) -> None:
    """A tick record for ``pid`` whose last tick ended ``intervals`` intervals of awake time ago."""
    now = time.monotonic()
    ended = now - intervals * 300
    steps = watch.TickSteps(interval=300, mono=lambda: ended, wall=lambda: _ts(DOZE))
    steps.pid = pid
    steps.start()
    steps.finish()
    if step:
        steps(step)


def test_staleness_is_three_intervals_of_awake_time(conn) -> None:
    steps = watch.TickSteps(interval=300, mono=lambda: 1000.0, wall=lambda: _ts(DOZE))
    steps.start()
    steps.finish()
    assert watch.staleness(os.getpid(), mono=1000.0 + 2.9 * 300) is None
    stale = watch.staleness(os.getpid(), mono=1000.0 + 3 * 300)
    assert stale is not None and stale["intervals"] == 3
    assert watch.describe_stale(stale) == (
        f"alive but no tick for 3 intervals (pid {os.getpid()}; 15 min awake since its "
        "last tick at 02:23 UTC)"
    )
    # Another process's record says nothing about this one; nor does one from before a restart.
    assert watch.staleness(os.getpid() + 1, mono=1000.0 + 9 * 300) is None
    assert watch.staleness(os.getpid(), mono=10.0) is None


def test_a_quiet_heartbeat_is_not_reported(conn) -> None:
    clocks = {"mono": 500.0, "sleeps": 0}

    def sleep(seconds: float) -> None:
        clocks["sleeps"] += 1
        clocks["mono"] += seconds
        if clocks["sleeps"] >= 6:
            raise KeyboardInterrupt

    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=300, out=out, sleep=sleep, mono=lambda: clocks["mono"])
    assert len(out.getvalue().splitlines()) == 2  # a line, the quiet line, then silence
    record = watch.read_tick_record()
    assert record is not None and record["last"]["mono"] == 500.0 + 5 * 300
    assert watch.staleness(os.getpid(), mono=clocks["mono"]) is None


def test_a_slow_tick_names_its_slow_step_once(conn, monkeypatch) -> None:
    clocks = {"mono": 0.0, "sleeps": 0}
    real = watch._pr_states

    def slow_forge(*args, **kwargs):
        if clocks["sleeps"] == 0:
            clocks["mono"] += 400  # the first tick's forge read takes 6 min 40 s
        return real(*args, **kwargs)

    def sleep(seconds: float) -> None:
        clocks["sleeps"] += 1
        clocks["mono"] += seconds
        if clocks["sleeps"] >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch, "_pr_states", slow_forge)
    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=300, out=out, sleep=sleep, mono=lambda: clocks["mono"])
    slow = [line for line in out.getvalue().splitlines() if "slow tick" in line]
    assert slow == [
        slow[0].split(" — ")[0] + " — slow tick: this tick took 6 min 40 s, over its 5 min "
        "interval; the slow step was asking the forge about pull requests (6 min 40 s)"
    ]


def _prove(pid: int):
    real = daemon.recorded
    return lambda name: daemon.PidRecord(name, pid=pid) if name == "watch" else real(name)


def test_status_health_and_doctor_name_a_stale_heartbeat(conn, monkeypatch, capsys) -> None:
    _in_flight(conn)
    monkeypatch.setattr(daemon, "recorded", _prove(4242))
    _old_tick(4242, intervals=4, step="asking the forge about pull requests")
    said = "heartbeat: alive but no tick for 4 intervals (pid 4242; 20 min awake since"

    cli.main(["status"])
    out = capsys.readouterr().out
    assert said in out and "`mm watch --detach` replaces it" in out
    assert 'in step "asking the forge about pull requests"' in out
    cli.main(["health"])
    assert said in capsys.readouterr().out
    report = doctor.render_text(doctor.collect())
    assert said in report and "`mm watch --detach` replaces it" in report


def test_with_no_heartbeat_and_nothing_in_flight_each_command_says_so_plainly(conn, capsys) -> None:
    plain = "heartbeat: not running, and nothing is in flight, so nothing is missed"
    cli.main(["status"])
    out = capsys.readouterr().out
    assert plain in out and "`mm watch --detach` starts it" in out
    cli.main(["health"])
    out = capsys.readouterr().out
    assert plain in out and "`mm watch --detach` starts it" in out
    report = doctor.render_text(doctor.collect())
    assert plain in report and "`mm watch --detach` starts it" in report


def test_with_no_heartbeat_and_work_in_flight_each_command_says_so_loudly(conn, capsys) -> None:
    _in_flight(conn)
    loud = "heartbeat: NOT RUNNING while work waits on its ticks"
    for command in (["status"], ["health"]):
        cli.main(command)
        out = capsys.readouterr().out
        assert loud in out and "`mm watch --detach` starts it" in out, command
    report = doctor.render_text(doctor.collect())
    assert loud in report and "`mm watch --detach` starts it" in report


# --------------------------------------------------------------------------- #
# `--detach` replaces a heartbeat that stopped ticking (child processes)
# --------------------------------------------------------------------------- #

#: A heartbeat in a process of its own, whose monotonic clock reads 1000 s behind, so
#: its first tick already reads as old: nothing here waits for intervals to pass.
HEARTBEAT = """
import sys, threading, time
from middle_manager import watch
watch.supervisor_down = lambda: None
if sys.argv[1] == "forge-never-answers":
    watch._run_gh = lambda args, cwd=None: threading.Event().wait() or (127, "")
else:
    watch._run_gh = lambda args, cwd=None: (127, "")
real = time.monotonic
watch.run(interval=300, mono=lambda: real() - 1000)
"""


def _start_heartbeat(mm_home: Path, case: str) -> subprocess.Popen:
    env = dict(os.environ, MM_HOME=str(mm_home), PYTHONPATH=_SRC)
    return subprocess.Popen(
        [sys.executable, "-c", HEARTBEAT, case],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _until(predicate, what: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _a_branch_the_forge_is_asked_about(conn, tmp_path: Path) -> None:
    clone = tmp_path / "clones" / "widgets"
    clone.mkdir(parents=True)
    repo_id = store.add_repo(
        conn,
        name="widgets",
        origin="https://example.com/acmecorp/widgets.git",
        local_path=str(clone),
        default_branch="main",
        base_sha=None,
    )
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="widgets", repo_id=repo_id)
    worktree = tmp_path / "wt" / "widgets"
    worktree.mkdir(parents=True)
    store.update_task_fields(conn, task_id, branch="mm/widgets", worktree_path=str(worktree))
    store.set_task_status(conn, task_id, "delivered")


def _detach_replaces(proc: subprocess.Popen, monkeypatch, capsys) -> str:
    started: list[str] = []

    def detach(name, body):
        started.append(name)
        return 4343, daemon.log_path(name)

    monkeypatch.setattr(daemon, "detach", detach)
    monkeypatch.setattr(watch, "REPLACE_GRACE_SECONDS", 0.5)
    args = cli.build_parser().parse_args(["watch", "--detach"])
    assert cli._detach_watch(args) == 0
    proc.wait(timeout=20)
    assert started == ["watch"]
    return capsys.readouterr().out


@pytest.mark.integration
def test_a_heartbeat_stuck_on_a_forge_that_never_answers_is_named_and_replaced(
    conn, mm_home, tmp_path, monkeypatch, capsys
) -> None:
    _a_branch_the_forge_is_asked_about(conn, tmp_path)
    proc = _start_heartbeat(mm_home, "forge-never-answers")
    try:
        _until(
            lambda: (
                (watch.read_tick_record() or {}).get("current", {}).get("step")
                == "asking the forge about pull requests"
            ),
            "the heartbeat to be inside its forge read",
        )
        line = watch.heartbeat_line(busy=False)
        assert f"heartbeat: alive but no tick for 3 intervals (pid {proc.pid};" in line
        assert "it has not finished a tick" in line
        assert 'in step "asking the forge about pull requests"' in line
        out = _detach_replaces(proc, monkeypatch, capsys)
        assert f"replaced the heartbeat: pid {proc.pid} was alive but no tick for 3" in out
        assert "watch started detached (pid 4343)" in out
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.integration
def test_a_stopped_heartbeat_process_is_named_and_replaced(
    conn, mm_home, monkeypatch, capsys
) -> None:
    proc = _start_heartbeat(mm_home, "answers")
    try:
        _until(
            lambda: (watch.read_tick_record() or {}).get("last") is not None,
            "the heartbeat to finish a tick",
        )
        os.kill(proc.pid, signal.SIGSTOP)
        line = watch.heartbeat_line(busy=True)
        assert f"heartbeat: alive but no tick for 3 intervals (pid {proc.pid};" in line
        out = _detach_replaces(proc, monkeypatch, capsys)
        assert f"replaced the heartbeat: pid {proc.pid} was alive but no tick" in out
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_heartbeat_that_ticks_is_not_replaced(conn, monkeypatch, capsys) -> None:
    monkeypatch.setattr(daemon, "recorded", _prove(4242))
    _old_tick(4242, intervals=1)
    monkeypatch.setattr(daemon, "stop", lambda *a, **k: pytest.fail("a ticking heartbeat"))
    args = cli.build_parser().parse_args(["watch", "--detach"])
    assert cli._detach_watch(args) == 0
    assert "a watch is already running (pid 4242)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# The sleep record's edges: it never waits, never fails a pass, never misreads
# --------------------------------------------------------------------------- #


def test_a_pass_that_cannot_take_the_lock_or_keep_the_pair_records_nothing(
    conn, monkeypatch
) -> None:
    import fcntl

    awake.note(conn, by="heartbeat", wall=_ts(DOZE), mono=0.0)
    woke = _ts(DOZE) + 3 * 3600
    fd = os.open(str(awake._lock_path()), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:  # another pass is looking: this one leaves it to the next pass
        monkeypatch.setattr(awake, "LOCK_SECONDS", 0.0)
        assert awake.note(conn, by="heartbeat", wall=woke, mono=60.0) is None
    finally:
        os.close(fd)

    def full_disk(wall: float, mono: float) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(awake, "_write_pair", full_disk)
    assert awake.note(conn, by="heartbeat", wall=woke, mono=60.0) is None
    assert _slept(conn) == []


def test_an_unreadable_or_future_sleep_record_is_no_wake(conn) -> None:
    store.append_event(conn, kind=awake.SLEPT_EVENT, payload={})
    conn.execute("UPDATE events SET payload = 'not json' WHERE kind = ?", (awake.SLEPT_EVENT,))
    conn.commit()
    assert awake.last_sleep(conn) is None
    assert awake.recent_sleep_line(conn) is None
    future = DOZE + timedelta(hours=2)
    store.append_event(
        conn, kind=awake.SLEPT_EVENT, payload={"until": future.isoformat(), "seconds": 7200}
    )
    assert awake.last_wake(conn, now=DOZE) is None  # the wall clock was set back since
    assert awake.recent_sleep_line(conn, now=DOZE) is None
    assert awake.describe({"seconds": 7200}) == "the machine slept 2 h, until an unknown time"
