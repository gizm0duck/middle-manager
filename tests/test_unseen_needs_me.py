"""A needs-me item nobody has acted on is marked on the tick and named once at turn end.

On 2026-12-17 a worker posted a plan and waited for review. The heartbeat named it
on every tick, but the manager's listener was a background shell command, which
wakes the session only when it exits, so no tick reached it and the user had to
ask for status twenty minutes later. Now an item that stands two heartbeat
intervals with no manager action on its task is marked ``(unseen N min)`` on the
line, the manager's Stop hook hands the turn back once naming it, and every doc
that says how to arm the listener says to use a line-by-line monitor.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from middle_manager import board, handoff, hooks, plan_review, progress, unseen, watch
from middle_manager.state import init_db, store

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_real_forge(monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    monkeypatch.delenv("MM_DEV", raising=False)
    return init_db()


def _ago(minutes: float) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()


def _task(conn, title: str, status: str, *, minutes_ago: float) -> int:
    run_id = store.create_run(conn, "work")
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, status)
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (_ago(minutes_ago), task_id))
    conn.commit()
    return task_id


def _plan(conn, task_id: int, *, minutes_ago: float) -> int:
    event_id = progress.record(task_id, phase="plan", note="the approach", conn=conn)
    conn.execute("UPDATE events SET created_at = ? WHERE id = ?", (_ago(minutes_ago), event_id))
    conn.commit()
    return event_id


def _act(conn, task_id: int, kind: str, *, minutes_ago: float) -> None:
    event_id = store.append_event(conn, kind=kind, payload={"task_id": task_id}, task_id=task_id)
    conn.execute("UPDATE events SET created_at = ? WHERE id = ?", (_ago(minutes_ago), event_id))
    conn.commit()


def _needs_segment(line: str) -> str:
    return next(part for part in line.split(" | ") if part.startswith("needs me:"))


# --------------------------------------------------------------------------- #
# The tick marks an item nobody has acted on
# --------------------------------------------------------------------------- #


def test_a_plan_standing_two_intervals_with_no_action_is_marked_unseen(home) -> None:
    """The 2026-12-17 shape: a stopped worker with a plan, twelve minutes, no review."""
    conn = home
    task_id = _task(conn, "add a cache", "worker_stopped", minutes_ago=12)
    _plan(conn, task_id, minutes_ago=12)

    snap = watch.tick(conn, announce=False, interval=300)
    assert _needs_segment(watch.render(snap)) == (
        f'needs me: t{task_id} worker_stopped "add a cache" with a plan awaiting review '
        f"(`mm review plan {task_id}`) (unseen 12 min)"
    )


def test_under_two_intervals_is_not_marked(home) -> None:
    conn = home
    task_id = _task(conn, "fresh", "worker_done", minutes_ago=9)

    line = watch.render(watch.tick(conn, announce=False, interval=300))
    assert "unseen" not in line
    assert f't{task_id} worker_done "fresh"' in line
    # The window is two of the heartbeat's own intervals, not a fixed ten minutes.
    assert "(unseen 9 min)" in watch.render(watch.tick(conn, announce=False, interval=60))


@pytest.mark.parametrize(
    "kind", ["reviewed", "review_requested", "resumed", "steer", "status_set", "plan_reviewed"]
)
def test_a_manager_action_since_the_wait_began_clears_the_mark(home, kind) -> None:
    conn = home
    task_id = _task(conn, "acted on", "worker_done", minutes_ago=30)
    _act(conn, task_id, kind, minutes_ago=5)

    line = watch.render(watch.tick(conn, announce=False, interval=300))
    assert f't{task_id} worker_done "acted on"' in line
    assert "unseen" not in line


def test_an_action_before_the_wait_began_or_a_look_does_not_count(home) -> None:
    conn = home
    task_id = _task(conn, "waiting again", "worker_done", minutes_ago=20)
    _act(conn, task_id, "steer", minutes_ago=40)  # answered an earlier wait
    _act(conn, task_id, "worker_progress", minutes_ago=5)  # the worker, not the manager

    line = watch.render(watch.tick(conn, announce=False, interval=300))
    assert "(unseen 20 min)" in line


def test_a_reviewed_plan_drops_out_and_takes_its_mark_with_it(home) -> None:
    conn = home
    task_id = _task(conn, "plan only", "in_progress", minutes_ago=40)
    _plan(conn, task_id, minutes_ago=15)
    assert "(unseen 15 min)" in watch.render(watch.tick(conn, announce=False, interval=300))

    plan_review.record(task_id, checked=["claim => read it"], verdict="approved", conn=conn)
    snap = watch.tick(conn, announce=False, interval=300)
    assert snap["needs_me"] == []


def test_the_look_uses_the_running_heartbeats_interval(home) -> None:
    conn = home
    _task(conn, "slow beat", "worker_done", minutes_ago=12)
    assert unseen.heartbeat_interval() == unseen.DEFAULT_INTERVAL_SECONDS

    watch._write_tick_record({"pid": 1, "interval": 600.0})  # a 10-minute heartbeat
    assert unseen.heartbeat_interval() == 600.0
    assert "unseen" not in watch.render(watch.tick(conn, announce=False))


def test_the_marks_words_and_edges() -> None:
    assert unseen.words(12 * 60 + 59) == "unseen 12 min"
    assert unseen.words(65 * 60) == "unseen 1 h 5 min"
    assert unseen.words(120 * 60) == "unseen 2 h"
    assert unseen.wait_start({"since": None, "plan_since": None}) is None
    assert unseen.wait_start({"since": "not a time"}) is None
    naive = unseen.wait_start({"since": "2026-12-17T06:20:00"})
    assert naive == datetime(2026, 12, 17, 6, 20, tzinfo=UTC)
    assert unseen.mark(None, [{"id": 1, "since": None}], datetime.now(UTC), 300) == []


# --------------------------------------------------------------------------- #
# The manager's Stop hook names each unseen item once
# --------------------------------------------------------------------------- #


def _stop(payload: dict | None = None) -> dict:
    return hooks.handle_hook_stdin("Stop", json.dumps(payload or {}))


def _unseen_team(conn) -> tuple[int, int, int]:
    planned = _task(conn, "add a cache", "worker_stopped", minutes_ago=14)
    _plan(conn, planned, minutes_ago=14)
    blocked = _task(conn, "which port", "blocked", minutes_ago=25)
    done = _task(conn, "split the parser", "worker_done", minutes_ago=11)
    # A next step is on the ledger, so only the unseen items can hold the turn.
    board.add("follow the team", conn=conn)
    return planned, blocked, done


def test_stop_blocks_once_listing_each_unseen_item_with_its_command(home) -> None:
    planned, blocked, done = _unseen_team(home)

    first = _stop()
    assert first["decision"] == "block"
    reason = first["reason"]
    assert "3 items have waited on you" in reason
    assert (
        f'- t{planned} worker_stopped "add a cache" (unseen 14 min): `mm review plan {planned}`'
    ) in reason
    assert f"`mm review plan {planned}`" in reason
    assert f'`mm answer {blocked} --answer "..."`' in reason
    assert f"`mm task show {done}`" in reason
    assert "mm status --needs-me" in reason
    assert "Monitor tool" in reason

    # The same items, the same waits: never named again, whoever they wait on.
    assert "decision" not in _stop()
    assert "decision" not in _stop()


def test_stop_names_only_what_is_new_and_drops_what_was_acted_on(home) -> None:
    conn = home
    planned, blocked, done = _unseen_team(conn)
    assert _stop()["decision"] == "block"

    _act(conn, done, "reviewed", minutes_ago=0)
    assert "decision" not in _stop()

    # A new wait on a task already named (a newer plan) is a new item.
    store.set_task_status(conn, blocked, "in_progress")
    _plan(conn, blocked, minutes_ago=12)
    again = _stop()
    assert again["decision"] == "block"
    assert "1 item has waited on you" in again["reason"]
    assert f"`mm review plan {blocked}`" in again["reason"]
    assert f"t{planned} " not in again["reason"]


def test_stop_does_not_block_when_nothing_is_unseen(home) -> None:
    conn = home
    _task(conn, "fresh", "worker_done", minutes_ago=3)
    old = _task(conn, "an old wait", "blocked", minutes_ago=3 * 24 * 60)  # past a day
    board.add("follow the team", conn=conn)
    assert old
    assert "decision" not in _stop()


def test_stop_respects_stop_hook_active(home) -> None:
    _unseen_team(home)
    assert "decision" not in _stop({"stop_hook_active": True})
    # Not marked said: the next real stop still names them.
    assert _stop()["decision"] == "block"


def test_stop_fails_open_when_it_cannot_read_state(home, monkeypatch) -> None:
    _unseen_team(home)

    def broken(conn):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(watch, "needs_me_statuses", broken)
    assert "decision" not in _stop()


def test_stop_says_nothing_when_it_cannot_keep_what_it_said(home, monkeypatch) -> None:
    """Saying an item it cannot record would say it on every turn: it says nothing."""
    _unseen_team(home)
    unseen.said_path().parent.mkdir(parents=True, exist_ok=True)
    unseen.said_path().write_text("[not, a record", encoding="utf-8")  # unreadable: empty
    blocker = unseen.said_path().with_name(unseen.said_path().name + ".tmp")
    blocker.mkdir()  # the write goes through this name, so it fails
    assert "decision" not in _stop()

    blocker.rmdir()
    assert _stop()["decision"] == "block"
    unseen.said_path().write_text("[]", encoding="utf-8")  # not a record: empty
    assert _stop()["decision"] == "block"
    assert "decision" not in _stop()


def test_stop_is_skipped_in_framework_development(home, monkeypatch) -> None:
    _unseen_team(home)
    monkeypatch.setenv("MM_DEV", "1")
    assert "decision" not in _stop()


# --------------------------------------------------------------------------- #
# Every doc that says how to arm the listener names a line-by-line monitor
# --------------------------------------------------------------------------- #

_ARMING = re.compile(
    r"\b(?:re-)?arm `(?:\./bin/)?mm watch --follow`|`mm watch --follow` armed",
)


def _docs() -> list[Path]:
    return [
        ROOT / "README.md",
        *sorted((ROOT / "docs").rglob("*.md")),
        *sorted((ROOT / ".agents" / "skills").rglob("*.md")),
    ]


def test_every_doc_that_arms_the_listener_says_monitor_not_a_background_command() -> None:
    found = 0
    for path in _docs():
        text = " ".join(path.read_text(encoding="utf-8").split())
        for match in _ARMING.finditer(text):
            found += 1
            after = text[match.start() : match.start() + 900]
            where = f"{path.relative_to(ROOT)}: {text[match.start() : match.start() + 80]!r}"
            assert "Monitor tool" in after, f"names no Monitor tool: {where}"
            assert "only when" in after and "exits" in after, (
                f"does not warn that a background command reports only on exit: {where}"
            )
        assert "background monitor" not in text, f"{path.relative_to(ROOT)} says background"
    assert found >= 5, "the arming instructions moved; this test no longer reads them"


def test_the_pickup_prompt_and_the_heartbeat_line_say_monitor() -> None:
    prompt = handoff.render_pickup_prompt(
        {"generated_at": "now", "open_runs": [], "next": [], "waiting": [], "assessment": None},
        [],
        Path("handoff.md"),
    )
    assert "Monitor tool" in prompt and "only when it exits" in prompt
    line = watch.heartbeat_line(owed=watch.Owed(in_flight=True))
    assert "arm `mm watch --follow`" in line and "Monitor tool" in line
