"""A task that needs the user is named for a day, then counted once a day.

Tasks that wait on the user pile up: a decision put off for a week was named on
every heartbeat line, and kept the heartbeat from ever going quiet. Each one is
now named when it starts needing the user and for a day after; older ones
collapse to one count line, said at most once a day. Nothing is closed or hidden:
`mm status --needs-me` lists them all.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import cli, watch
from middle_manager.state import init_db, store


@pytest.fixture(autouse=True)
def no_real_forge(monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    return init_db()


def _needs_me(conn, title: str, *, days_ago: float) -> int:
    run_id = store.create_run(conn, "work")
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, "blocked")
    when = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (when, task_id))
    conn.commit()
    return task_id


def test_a_task_that_needs_me_is_named_for_a_day_then_counted(home) -> None:
    conn = home
    fresh = _needs_me(conn, "pick a database", days_ago=0.1)
    old = [_needs_me(conn, f"old question {n}", days_ago=3) for n in range(3)]

    line = watch.render(watch.tick(conn, announce=False))
    # Nobody has acted on it for over two intervals, so it is marked unseen too.
    assert f'needs me: t{fresh} blocked "pick a database" (unseen 2 h 24 min), ' in line
    assert "3 older tasks need a decision: `mm status --needs-me`" in line
    for task_id in old:
        assert f"t{task_id} " not in line
        assert store.get_task(conn, task_id)["status"] == "blocked", "nothing is closed"


def test_mm_status_needs_me_lists_every_waiting_task(home, capsys) -> None:
    conn = home
    fresh = _needs_me(conn, "pick a database", days_ago=0.1)
    old = _needs_me(conn, "an old question", days_ago=9)
    assert cli.main(["status", "--needs-me"]) == 0
    out = capsys.readouterr().out
    assert "needs me: 2 task(s), oldest wait first" in out
    assert out.index(f"task {old} blocked") < out.index(f"task {fresh} blocked")
    assert '"an old question"' in out and f"`mm task show {old}`" in out


def test_the_heartbeat_says_the_older_count_once_a_day_and_then_goes_quiet(home) -> None:
    conn = home
    _needs_me(conn, "an old question", days_ago=3)
    out = io.StringIO()
    naps: list[float] = []

    class HeldOpen(Exception):
        pass

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) > 10:
            raise HeldOpen("an old task kept the watch talking")

    watch.run(interval=300, out=out, sleep=sleep, exit_when_idle=True)
    lines = out.getvalue().splitlines()
    assert sum("1 older task needs a decision" in line for line in lines) == 1
    assert "needs me: none new" in lines[1]
    assert lines[-1].endswith("watch exiting (--exit-when-idle)")
    # Going quiet is not saying nothing waits: the exit line carries the count.
    assert "idle; 1 task still needs a decision, see `mm status --needs-me`" in lines[-1]
    assert len(naps) == 2, "an old task held the watch open"


def test_the_quiet_line_says_how_many_tasks_still_wait(home) -> None:
    conn = home
    for n in range(2):
        _needs_me(conn, f"old question {n}", days_ago=3)
    out = io.StringIO()
    naps: list[float] = []

    class Stop(Exception):
        pass

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) > 3:
            raise Stop

    with pytest.raises(Stop):
        watch.run(interval=300, out=out, sleep=sleep)
    quiet = [line for line in out.getvalue().splitlines() if "watch quiet" in line]
    assert quiet, out.getvalue()
    assert "2 tasks still need a decision, see `mm status --needs-me`" in quiet[0]


def test_the_older_count_comes_back_after_a_day(home) -> None:
    conn = home
    _needs_me(conn, "an old question", days_ago=3)
    said: dict[str, float] = {}
    snap = watch.tick(conn, announce=False)
    watch._pace_needs_me(snap, said, 1000.0)
    assert snap["needs_me_older_due"] is True
    watch._pace_needs_me(snap, said, 1000.0 + 3600)
    assert snap["needs_me_older_due"] is False and snap["idle"] is True
    watch._pace_needs_me(snap, said, 1000.0 + watch.NEEDS_ME_NAMED_SECONDS)
    assert snap["needs_me_older_due"] is True and snap["idle"] is False
