"""A plan awaiting review is said on the heartbeat under "needs me" until it is reviewed.

On 2026-12-17 two workers posted plans and `mm health` listed both as awaiting
review, but every tick said "needs me: none new". The manager reads the ticks, so
it never heard a review was owed, and the plans waited until the user asked for
status. A plan awaiting review gates the worker's resume and steer, so the tick
now names it with the command that answers it, paced like any task that needs a
decision: by name for a day after it was posted, then in the daily count line.
"""

from __future__ import annotations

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
    rows = [r for r in snap["needs_me"] if r.get("kind") == watch.PLAN_REVIEW_KIND]
    assert [r["id"] for r in rows] == [first, second]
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
    assert len(snap["needs_me"]) == 2, "the stopped turn and the plan are both owed"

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
