"""A plan awaiting review is said on the heartbeat under "needs me" until it is reviewed.

On 2026-12-17 two workers posted plans and `mm health` listed both as awaiting
review, but every tick said "needs me: none new". The manager reads the ticks, so
it never heard a review was owed, and the plans waited until the user asked for
status. A plan awaiting review gates the worker's resume and steer, so the tick
now names it with the command that answers it, paced like any task that needs a
decision: by name for a day after it was posted, then in the daily count line.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import cli, plan_review, progress, watch
from middle_manager.state import init_db, store


@pytest.fixture(autouse=True)
def no_real_forge(monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    return init_db()


def _planned(conn, title: str, *, days_ago: float = 0.0, status: str = "in_progress") -> int:
    run_id = store.create_run(conn, "work")
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, status)
    event_id = progress.record(task_id, phase="plan", note="the approach", conn=conn)
    when = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    conn.execute("UPDATE events SET created_at = ? WHERE id = ?", (when, event_id))
    conn.commit()
    return task_id


def _approve(conn, task_id: int) -> None:
    plan_review.record(
        task_id, checked=["the claim => read the file"], verdict="approved", conn=conn
    )


def test_a_plan_awaiting_review_is_named_under_needs_me_with_its_command(home) -> None:
    conn = home
    first = _planned(conn, "add a cache")
    second = _planned(conn, "split the parser")

    snap = watch.tick(conn, announce=False)
    rows = snap["needs_me"]
    assert [(r["id"], r["status"]) for r in rows] == [
        (first, watch.PLAN_AWAITING),
        (second, watch.PLAN_AWAITING),
    ]
    assert all(r["recent"] for r in rows)

    line = watch.render(snap)
    assert (
        f'needs me: t{first} plan awaiting review "add a cache" (`mm review plan {first}`), '
        f't{second} plan awaiting review "split the parser" (`mm review plan {second}`)'
    ) in line
    assert "needs me: none" not in line
    assert watch.is_idle(snap) is False, "a plan owed a review holds the watch open"


def test_a_reviewed_plan_an_ended_task_or_a_newer_note_drops_out(home) -> None:
    conn = home
    reviewed = _planned(conn, "reviewed")
    ended = _planned(conn, "ended")
    moved_on = _planned(conn, "moved on")
    waiting = _planned(conn, "still waiting")

    _approve(conn, reviewed)
    store.set_task_status(conn, ended, "closed")
    progress.record(moved_on, phase="implement", note="writing it", conn=conn)

    needs = _needs_segment(watch.render(watch.tick(conn, announce=False)))
    assert needs == f'needs me: t{waiting} plan awaiting review "still waiting" ' + (
        f"(`mm review plan {waiting}`)"
    )

    _approve(conn, waiting)
    snap = watch.tick(conn, announce=False)
    assert snap["needs_me"] == []
    assert _needs_segment(watch.render(snap)) == "needs me: none"


def _needs_segment(line: str) -> str:
    return next(part for part in line.split(" | ") if part.startswith("needs me:"))


def _stopped_with_an_old_plan(conn, title: str) -> int:
    """A worker that posted its plan three days ago and whose turn then ended."""
    task_id = _planned(conn, title, days_ago=3, status="worker_stopped")
    when = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (when, task_id))
    conn.commit()
    return task_id


def test_an_older_plan_joins_the_daily_count_line_counted_once_per_task(home) -> None:
    conn = home
    _stopped_with_an_old_plan(conn, "an old plan")
    said: dict[str, float] = {}
    # Nothing new since the last tick, so only what is owed can keep the line talking.
    snap = watch.tick(conn, since_event_id=watch.max_event_id(conn), announce=False)
    assert len(snap["needs_me"]) == 1, "the stopped turn and its plan are one task"

    watch._pace_needs_me(snap, said, 1000.0)
    assert snap["needs_me_older_due"] is True
    line = watch.render(snap)
    assert "needs me: 1 older task needs a decision: `mm status --needs-me`" in line
    assert "an old plan" not in line

    watch._pace_needs_me(snap, said, 1000.0 + 3600)
    assert snap["needs_me_older_due"] is False and snap["idle"] is True
    assert "needs me: none new" in watch.render(snap)
    assert "idle; 1 task still needs a decision" in watch._idle_words(snap)

    watch._pace_needs_me(snap, said, 1000.0 + watch.NEEDS_ME_NAMED_SECONDS)
    assert snap["needs_me_older_due"] is True and snap["idle"] is False


def test_mm_status_needs_me_lists_plans_awaiting_review(home, capsys) -> None:
    conn = home
    old = _planned(conn, "an old plan", days_ago=3)
    run_id = store.create_run(conn, "work")
    blocked = store.add_task(conn, run_id=run_id, title="a question")
    store.set_task_status(conn, blocked, "blocked")

    assert cli.main(["status", "--needs-me"]) == 0
    out = capsys.readouterr().out
    assert "needs me: 2 task(s), oldest wait first" in out
    assert f'task {old} plan awaiting review for 72h00m: "an old plan"' in out
    assert f"(`mm review plan {old}`)" in out
    assert out.index(f"task {old} plan") < out.index(f"task {blocked} blocked")

    _approve(conn, old)
    assert cli.main(["status", "--needs-me"]) == 0
    out = capsys.readouterr().out
    assert "plan awaiting review" not in out
    assert "needs me: 1 task(s)" in out


def _status_rows(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("  task ")]


def test_a_finished_turn_with_a_plan_awaiting_review_is_one_task_everywhere(home, capsys) -> None:
    """A worker that posted a blocking plan and ended its turn waits on two things,
    and is still one task: one name on the line, one row in the list its count
    points at, and a header that counts the rows it prints."""
    conn = home
    task = _planned(conn, "add a cache", status="worker_done")

    snap = watch.tick(conn, announce=False)
    assert [r["id"] for r in snap["needs_me"]] == [task]
    assert _needs_segment(watch.render(snap)) == (
        f'needs me: t{task} worker_done "add a cache" with a plan awaiting review '
        f"(`mm review plan {task}`)"
    )
    assert "1 task still needs a decision" in watch._idle_words(snap)

    assert cli.main(["status", "--needs-me"]) == 0
    out = capsys.readouterr().out
    assert "needs me: 1 task(s), oldest wait first" in out
    rows = _status_rows(out)
    assert len(rows) == 1, out
    assert rows[0].startswith(f"  task {task} worker_done for ")
    assert ", plan awaiting review for " in rows[0]
    assert rows[0].endswith(f'"add a cache" (`mm review plan {task}`, `mm task show {task}`)')


@pytest.mark.parametrize(
    ("turn_days_ago", "plan_days_ago"),
    [
        pytest.param(0.0, 2.0, id="an-old-plan-on-a-turn-that-just-ended"),
        pytest.param(2.0, 0.0, id="a-fresh-plan-on-a-turn-that-ended-long-ago"),
    ],
)
def test_a_task_with_one_recent_wait_is_named_and_not_also_counted_older(
    home, capsys, turn_days_ago: float, plan_days_ago: float
) -> None:
    conn = home
    task = _planned(conn, "mixed ages", days_ago=plan_days_ago, status="worker_done")
    when = (datetime.now(UTC) - timedelta(days=turn_days_ago)).isoformat()
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (when, task))
    conn.commit()

    snap = watch.tick(conn, since_event_id=watch.max_event_id(conn), announce=False)
    watch._pace_needs_me(snap, {}, 1000.0)
    line = watch.render(snap)
    assert _needs_segment(line) == (
        f'needs me: t{task} worker_done "mixed ages" with a plan awaiting review '
        f"(`mm review plan {task}`)"
    )
    assert "older task" not in line
    assert snap["needs_me_older_due"] is False

    assert cli.main(["status", "--needs-me"]) == 0
    out = capsys.readouterr().out
    assert "needs me: 1 task(s)" in out and len(_status_rows(out)) == 1, out


def test_a_failing_plan_lookup_drops_plan_rows_and_the_tick_goes_on(home, monkeypatch) -> None:
    conn = home
    planned = _planned(conn, "a plan")
    run_id = store.create_run(conn, "work")
    blocked = store.add_task(conn, run_id=run_id, title="a question")
    store.set_task_status(conn, blocked, "blocked")

    def broken(conn=None):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(plan_review, "all_awaiting", broken)
    snap = watch.tick(conn, announce=False)
    assert [(r["id"], r["status"]) for r in snap["needs_me"]] == [(blocked, "blocked")]
    assert [int(e["task_id"]) for e in snap["in_flight"]] == [planned], "the rest ran"
    line = watch.render(snap)
    assert f'needs me: t{blocked} blocked "a question"' in line
    assert "plan awaiting review" not in line


@pytest.mark.parametrize("status", ["worker_stopped", "in_progress"])
def test_a_plan_alone_owes_the_heartbeat_no_tick(home, status: str) -> None:
    """A plan waits on the manager, not on a tick, so it never makes a missing
    heartbeat loud: only a worker in flight or a duty a tick moves does."""
    conn = home
    _planned(conn, "a plan awaiting review", status=status)
    assert plan_review.all_awaiting(conn), "the plan does await review"

    owed = watch.ticks_owed(conn)
    assert owed.duties == ()
    assert owed.in_flight is (status == "in_progress")
