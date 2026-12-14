"""The heartbeat's loud lines fire exactly when something is owed its ticks.

On 2026-12-13 a home with nothing in flight and two tasks waiting on a person (one
stopped, one finished) printed "heartbeat: NOT RUNNING while work waits on its
ticks" from `mm status`, `mm health` and `mm doctor`, and would have for as long as
the two waited: the line counted every task that needs the user as owed a tick,
though a tick cannot answer one. An alarm that is always on teaches the reader to
ignore it. Now one test, `watch.ticks_owed`, decides it: a worker in flight, or a
duty only a tick moves (`watch.duties`). The line asks it, and a heartbeat run with
`--exit-when-idle` asks it before it exits, so the two never disagree.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import cli, daemon, health, watch
from middle_manager.setup import doctor
from middle_manager.state import init_db, store

PLAIN = "heartbeat: not running, and nothing is in flight, so nothing is missed"
LOUD = "heartbeat: NOT RUNNING while work waits on its ticks"
WAITING = "1 branch(es) waiting to merge"


@pytest.fixture
def conn(mm_home, monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)
    monkeypatch.setattr(health, "_pid_alive", lambda pid: True)
    return init_db()


def _task(conn, title: str, status: str, *, branch: str | None = None, days_ago=0.0) -> int:
    run_id = store.create_run(conn, title)
    task_id = store.add_task(conn, run_id=run_id, title=title)
    if branch:
        store.update_task_fields(conn, task_id, branch=branch)
    store.set_task_status(conn, task_id, status)
    if days_ago:
        when = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
        conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (when, task_id))
        conn.commit()
    return task_id


def _needs_me_only(conn) -> None:
    """Two long-paused tasks waiting on a person, and nothing a tick moves."""
    _task(conn, "paused mid-turn", "worker_stopped", branch="mm/paused", days_ago=3)
    _task(conn, "a question for you", "blocked", days_ago=3)


def _branch_waiting(conn) -> None:
    _task(conn, "shipped", "delivered", branch="mm/landing", days_ago=3)


def _in_flight(conn) -> None:
    task_id = _task(conn, "building", "in_progress")
    store.register_runner(conn, runner_id=f"r{task_id}", task_id=task_id, provider="claude")
    store.update_runner(conn, f"r{task_id}", pid=4242, status="running")


def _lines(capsys) -> list[str]:
    """The heartbeat line `mm status`, `mm health` and `mm doctor` each print."""
    said = []
    for command in (["status"], ["health"]):
        cli.main(command)
        out = capsys.readouterr().out
        said.append(next(line for line in out.splitlines() if "heartbeat:" in line))
    report = doctor.render_text(doctor.collect())
    said.append(next(line for line in report.splitlines() if "heartbeat:" in line))
    return said


def test_tasks_waiting_on_a_person_are_not_owed_a_tick(conn, capsys) -> None:
    _needs_me_only(conn)
    assert not watch.ticks_owed(conn)
    for line in _lines(capsys):
        assert PLAIN in line and "`mm watch --detach` starts it" in line, line
        assert "NOT RUNNING" not in line, line


def test_a_branch_waiting_to_merge_beside_them_is_said_loudly_and_named(conn, capsys) -> None:
    _needs_me_only(conn)
    _branch_waiting(conn)
    assert watch.ticks_owed(conn) == watch.Owed(in_flight=False, duties=(WAITING,))
    for line in _lines(capsys):
        assert f"{LOUD} ({WAITING})" in line and "`mm watch --detach` starts it" in line, line


def test_a_running_heartbeat_nobody_listens_to_is_loud_by_the_same_test(conn, monkeypatch) -> None:
    monkeypatch.setattr(
        daemon,
        "recorded",
        lambda name: daemon.PidRecord(name, pid=4242 if name == "watch" else None),
    )
    _needs_me_only(conn)
    line = watch.heartbeat_report(conn)
    assert line.startswith("heartbeat: running (pid 4242)") and line.endswith("no listener"), line
    _branch_waiting(conn)
    line = watch.heartbeat_report(conn)
    assert f"but nothing is listening to the heartbeat ({WAITING})" in line, line


class _HeldOpen(Exception):
    pass


def _exits_when_idle(conn) -> bool:
    """Does a heartbeat run with `--exit-when-idle` on this state end by itself?"""
    naps: list[float] = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) > 6:
            raise _HeldOpen

    out = io.StringIO()
    try:
        assert watch.run(interval=300, out=out, sleep=sleep, exit_when_idle=True) == 0
    except _HeldOpen:
        return False
    assert out.getvalue().splitlines()[-1].endswith("watch exiting (--exit-when-idle)")
    return True


@pytest.mark.parametrize(
    ("states", "owed"),
    [
        pytest.param((), False, id="nothing"),
        pytest.param((_needs_me_only,), False, id="needs-me-only"),
        pytest.param((_needs_me_only, _branch_waiting), True, id="needs-me-and-a-branch"),
        pytest.param((_in_flight,), True, id="a-worker-in-flight"),
    ],
)
def test_the_heartbeat_exits_as_idle_exactly_when_its_absence_is_said_plainly(
    conn, states, owed
) -> None:
    for state in states:
        state(conn)
    assert bool(watch.ticks_owed(conn)) is owed
    exits = _exits_when_idle(conn)
    line = watch.heartbeat_report(conn)  # the heartbeat has ended: no pid is recorded
    assert exits is not owed
    assert (LOUD in line) is owed and (PLAIN in line) is not owed, line
