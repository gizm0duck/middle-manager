"""The heartbeat's loud lines fire exactly when something is owed its ticks.

On 2026-12-13 a home with nothing in flight and two tasks waiting on a person (one
stopped, one finished) printed "heartbeat: NOT RUNNING while work waits on its
ticks" from `mm status`, `mm health` and `mm doctor`, and would have for as long as
the two waited: the line counted every task that needs the user as owed a tick,
though a tick cannot answer one. An alarm that is always on teaches the reader to
ignore it. Now one test, `watch.ticks_owed`, decides it: a worker in flight, or a
duty only a tick moves (`watch.duties`). The line asks it, and a heartbeat run with
`--exit-when-idle` asks it before it exits, so the two never disagree.

Then the same home printed the loud line over 23 branches "waiting to merge": months-old
deliveries whose pull requests had closed, or whose forge could not be read, and a
finished branch never delivered. No tick could move any of them. A branch is a duty
now only while it is in motion (`watch.branch_motions`), and the rest wait on a
person: `mm health` names them in one plain line.
"""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from conftest import make_git_repo
from middle_manager import cli, daemon, health, merge_card, watch
from middle_manager.setup import doctor
from middle_manager.state import init_db, store

PLAIN = "heartbeat: not running, and nothing is in flight, so nothing is missed"
LOUD = "heartbeat: NOT RUNNING while work waits on its ticks"
WAITING = "1 pull request(s) with checks running"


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


def _delivered(
    conn,
    branch: str,
    *,
    ago: timedelta,
    look: dict | None = None,
    repo_id: int | None = None,
    looked_ago: timedelta = timedelta(0),
) -> int:
    """A task delivered ``ago`` with a pull request, and the heartbeat's last look at it,
    taken ``looked_ago``."""
    task_id = _task(conn, f"shipped {branch}", "delivered", branch=branch, days_ago=3)
    if repo_id is not None:
        store.update_task_fields(conn, task_id, repo_id=repo_id)
    store.append_event(conn, kind="delivered", payload={"pr_exists": True}, task_id=task_id)
    when = (datetime.now(UTC) - ago).isoformat()
    conn.execute(
        "UPDATE events SET created_at = ? WHERE task_id = ? AND kind = 'delivered'",
        (when, task_id),
    )
    conn.commit()
    if look is not None:
        merge_card.record_observation(
            conn, task_id, {"pr": 7, **look}, now=datetime.now(UTC) - looked_ago
        )
    return task_id


def _deliver_again(conn, task_id: int, *, ago: timedelta) -> None:
    """A follow-up turn delivered to the same pull request ``ago``."""
    store.append_event(conn, kind="delivered", payload={"pr_exists": True}, task_id=task_id)
    when = (datetime.now(UTC) - ago).isoformat()
    conn.execute(
        "UPDATE events SET created_at = ? WHERE id = (SELECT MAX(id) FROM events "
        "WHERE task_id = ? AND kind = 'delivered')",
        (when, task_id),
    )
    conn.commit()


def _branch_waiting(conn) -> None:
    _delivered(conn, "mm/landing", ago=timedelta(days=3), look={"state": "OPEN", "ci": "pending"})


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


# --------------------------------------------------------------------------- #
# Verdict 70: a branch owes a tick only while a tick can still move it
# --------------------------------------------------------------------------- #

HOUR, MONTH = timedelta(hours=1), timedelta(days=30)


def _forge_less_repo(conn, tmp_path) -> int:
    """A registration whose only remote is a checkout on this machine: no forge to ask."""
    checkout = make_git_repo(tmp_path / "checkout")
    clone = tmp_path / "clones" / "widgets"
    clone.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", checkout, str(clone)], check=True, capture_output=True)
    return store.add_repo(
        conn,
        name="widgets",
        origin=checkout,
        local_path=str(clone),
        default_branch="main",
        base_sha=None,
        forge_url=None,
    )


def _unrecorded_merge(conn, tmp_path) -> None:
    _delivered(conn, "mm/merged", ago=MONTH, look={"state": "MERGED", "ci": "none"})


def _checks_running(conn, tmp_path) -> None:
    _delivered(conn, "mm/running", ago=MONTH, look={"state": "OPEN", "ci": "pending"})


def _open_green(conn, tmp_path) -> None:
    _delivered(conn, "mm/green", ago=HOUR, look={"state": "OPEN", "ci": "pass"})


def _open_red(conn, tmp_path) -> None:
    _delivered(conn, "mm/red", ago=HOUR, look={"state": "OPEN", "ci": "fail"})


def _closed(conn, tmp_path) -> None:
    _delivered(conn, "mm/closed", ago=HOUR, look={"state": "CLOSED", "ci": "pass"})


def _unreadable_forge(conn, tmp_path) -> None:
    # In motion by its last look, but no tick can ask its forge again.
    repo_id = _forge_less_repo(conn, tmp_path)
    _delivered(conn, "mm/local", ago=HOUR, look={"state": "OPEN", "ci": "pending"}, repo_id=repo_id)


def _undelivered_worker_done(conn, tmp_path) -> None:
    _task(conn, "finished, never delivered", "worker_done", branch="mm/finished", days_ago=40)


def _delivered_an_hour_ago_unseen(conn, tmp_path) -> None:
    _delivered(conn, "mm/fresh", ago=HOUR)


def _delivered_a_month_ago_unseen(conn, tmp_path) -> None:
    _delivered(conn, "mm/old", ago=MONTH)


# R1(a): checks a forge has not registered yet, seen on the first look after delivery.
def _no_checks_yet(conn, tmp_path) -> None:
    _delivered(conn, "mm/new", ago=timedelta(minutes=2), look={"state": "OPEN", "ci": "none"})


def _checks_unknown_yet(conn, tmp_path) -> None:
    _delivered(conn, "mm/new", ago=timedelta(minutes=2), look={"state": "OPEN", "ci": "unknown"})


def _no_checks_past_the_window(conn, tmp_path) -> None:
    _delivered(conn, "mm/new", ago=timedelta(minutes=31), look={"state": "OPEN", "ci": "none"})


# R1(b): a follow-up delivered to an open pull request after its last look.
def _delivered_again_after_a_green_look(conn, tmp_path) -> None:
    task_id = _delivered(
        conn,
        "mm/follow-up",
        ago=timedelta(days=3),
        look={"state": "OPEN", "ci": "pass"},
        looked_ago=timedelta(hours=2),
    )
    _deliver_again(conn, task_id, ago=HOUR)


def _delivered_again_then_looked_at_green(conn, tmp_path) -> None:
    _delivered_again_after_a_green_look(conn, tmp_path)
    merge_card.record_observation(
        conn, 1, {"pr": 7, "state": "OPEN", "ci": "pass"}, now=datetime.now(UTC)
    )


CHECKS_RUNNING = "1 pull request(s) with checks running"
FIRST_LOOK = "1 branch(es) delivered in the last day, not yet looked at"


@pytest.mark.parametrize(
    ("state", "duty"),
    [
        pytest.param(
            _unrecorded_merge,
            "merged on the forge, not recorded in mm: task 1",
            id="unrecorded-merge",
        ),
        pytest.param(
            _checks_running, "1 pull request(s) with checks running", id="open-checks-running"
        ),
        pytest.param(_open_green, None, id="open-green"),
        pytest.param(_open_red, None, id="open-red"),
        pytest.param(_closed, None, id="closed"),
        pytest.param(_unreadable_forge, None, id="unreadable-forge"),
        pytest.param(_undelivered_worker_done, None, id="undelivered-worker-done"),
        pytest.param(
            _delivered_an_hour_ago_unseen,
            "1 branch(es) delivered in the last day, not yet looked at",
            id="delivered-an-hour-ago-unseen",
        ),
        pytest.param(_delivered_a_month_ago_unseen, None, id="delivered-a-month-ago-unseen"),
        pytest.param(_no_checks_yet, CHECKS_RUNNING, id="2-min-after-delivery-ci-none"),
        pytest.param(_checks_unknown_yet, CHECKS_RUNNING, id="2-min-after-delivery-ci-unknown"),
        pytest.param(_no_checks_past_the_window, None, id="31-min-after-delivery-ci-none"),
        pytest.param(_delivered_again_after_a_green_look, FIRST_LOOK, id="green-then-delivered"),
        pytest.param(
            _delivered_again_then_looked_at_green, None, id="green-delivered-then-looked-green"
        ),
    ],
)
def test_a_branch_is_owed_a_tick_only_while_a_tick_can_still_move_it(
    conn, tmp_path, state, duty
) -> None:
    """Each tracked branch state: owed or not, the line loud or plain, and a heartbeat run
    with `--exit-when-idle` staying or exiting, all by the one test. The forge does not
    answer, so the last look is all any tick has."""
    state(conn, tmp_path)
    owed = duty is not None
    assert watch.ticks_owed(conn) == watch.Owed(duties=(duty,) if owed else ())
    assert watch.unsettled_branches(conn) == ([] if owed else [1])
    exits = _exits_when_idle(conn)
    line = watch.heartbeat_report(conn)
    assert exits is not owed
    assert (LOUD in line) is owed and (PLAIN in line) is not owed, line


def test_health_names_the_branches_waiting_on_a_person_in_one_plain_line(conn, capsys) -> None:
    """The 23 of verdict 70: no tick moves them, so the heartbeat's line stays plain, and
    `mm health` says once how many wait, which, and how each is settled."""
    closed = _delivered(conn, "mm/closed", ago=MONTH, look={"state": "CLOSED", "ci": "pass"})
    green = _delivered(conn, "mm/green", ago=HOUR, look={"state": "OPEN", "ci": "pass"})
    old = _delivered(conn, "mm/old", ago=MONTH)
    finished = _task(conn, "never delivered", "worker_done", branch="mm/finished", days_ago=40)
    assert not watch.ticks_owed(conn)

    cli.main(["health"])
    out = capsys.readouterr().out.splitlines()
    assert any(PLAIN in line for line in out), out
    said = [line for line in out if line.startswith("branches:")]
    assert said == [
        f"branches: 4 tracked branches wait on a person, not on a tick "
        f"(t{closed}, t{green}, t{old}, t{finished}): settle each with "
        "`mm deliver <id> --merged <sha>` once it has merged, or "
        '`mm task close <id> --reason "..."`; a running heartbeat still asks the forge '
        "about each"
    ]
    assert not any("NOT RUNNING" in line for line in out), out

    # A branch in motion beside them makes the heartbeat's line loud, never this one.
    _branch_waiting(conn)
    cli.main(["health"])
    out = capsys.readouterr().out.splitlines()
    assert any(LOUD in line for line in out), out
    assert [line for line in out if line.startswith("branches:")] == said

    cli.main(["health", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["branches_waiting_on_a_person"] == [closed, green, old, finished]


def test_the_plain_line_names_the_oldest_and_counts_the_rest() -> None:
    line = health.describe_unsettled(list(range(1, 14)))
    assert line is not None
    assert line.startswith(
        "13 tracked branches wait on a person, not on a tick "
        "(t1, t2, t3, t4, t5, t6, t7, t8, t9, t10 and 3 more)"
    ), line
    assert health.describe_unsettled([5]).startswith("1 tracked branch waits on a person")
    assert health.describe_unsettled([]) is None
