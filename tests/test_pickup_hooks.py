"""Hermetic tests for the lifecycle hooks' pickup context and the stop gate."""

from __future__ import annotations

import json

import pytest

from middle_manager import board, handoff, hooks
from middle_manager.state import init_db, store


@pytest.fixture
def mm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    monkeypatch.delenv("MM_DEV", raising=False)
    monkeypatch.setattr(
        handoff, "supervisor_status", lambda: {"reachable": False, "socket": "/nowhere"}
    )
    return tmp_path / ".mm"


def _open_task(conn, status="worker_done"):
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="build")
    store.set_task_status(conn, task_id, status)
    return run_id, task_id


def test_session_start_injects_pickup_context(mm_home) -> None:
    conn = init_db()
    run_id, task_id = _open_task(conn)
    board.add("review task's diff and deliver", run_id=run_id, conn=conn)

    response = hooks.handle_hook_stdin("SessionStart", json.dumps({"source": "compact"}))

    context = response["hookSpecificOutput"]["additionalContext"]
    assert "Middle Manager pickup context" in context
    assert (
        "- Next (todo ledger, most recent first):\n  - #1 review task's diff and deliver" in context
    )
    assert f'Run {run_id} "ship it": task {task_id} "build" — worker_done' in context
    assert "finished and waiting on review" in context
    assert response["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_session_start_is_quiet_when_nothing_is_open(mm_home) -> None:
    init_db()
    response = hooks.handle_hook_stdin("SessionStart", "{}")
    assert response == {}


def test_stop_blocks_once_when_work_is_open_and_no_next_step(mm_home) -> None:
    conn = init_db()
    _open_task(conn)

    first = hooks.handle_hook_stdin("Stop", "{}")
    assert first["decision"] == "block"
    assert "mm todo add" in first["reason"]

    # The harness marks the continuation; we never loop.
    again = hooks.handle_hook_stdin("Stop", json.dumps({"stop_hook_active": True}))
    assert "decision" not in again

    # Once a next step is recorded, stopping is fine.
    board.add("deliver task 1", conn=conn)
    assert "decision" not in hooks.handle_hook_stdin("Stop", "{}")


def test_stop_does_not_block_without_open_work_or_in_dev(mm_home, monkeypatch) -> None:
    conn = init_db()
    assert "decision" not in hooks.handle_hook_stdin("Stop", "{}")

    _open_task(conn)
    monkeypatch.setenv("MM_DEV", "1")
    assert "decision" not in hooks.handle_hook_stdin("Stop", "{}")


# --------------------------------------------------------------------------- #
# A bounded session start: hundreds of to-dos, most from work that has ended
# --------------------------------------------------------------------------- #


def _crowded_ledger(conn) -> dict:
    """A long-running installation's state: live work plus hundreds of to-dos."""
    live_run, live_task = _open_task(conn)

    closed_run = store.create_run(conn, "old migration")
    closed_task = store.add_task(conn, run_id=closed_run, title="migrate")
    store.set_task_status(conn, closed_task, "closed")
    merged_run = store.create_run(conn, "old feature")
    merged_task = store.add_task(conn, run_id=merged_run, title="feature")
    store.set_task_status(conn, merged_task, "delivered")
    store.update_task_fields(
        conn, merged_task, merged_sha="abc123", merged_at="2026-09-01T00:00:00+00:00"
    )
    unmerged_run = store.create_run(conn, "pull request still open")
    unmerged_task = store.add_task(conn, run_id=unmerged_run, title="awaiting merge")
    store.set_task_status(conn, unmerged_task, "delivered")
    finished_run = store.create_run(conn, "old program")
    for status in ("closed", "cancelled", "delivered"):
        task = store.add_task(conn, run_id=finished_run, title=f"part {status}")
        store.set_task_status(conn, task, status)
        if status == "delivered":
            store.update_task_fields(conn, task, merged_at="2026-09-02T00:00:00+00:00")

    for n in range(100):
        store.add_todo(conn, f"ENDED closed task step {n}", task_id=closed_task)
        store.add_todo(conn, f"ENDED merged task step {n}", task_id=merged_task)
    for n in range(50):
        store.add_todo(conn, f"ENDED program step {n}", run_id=finished_run)
    for n in range(12):
        store.add_todo(conn, f"ask the user about choice {n}", blocked_on="user")
    for n in range(5):
        store.add_todo(conn, f"waiting on review {n}", blocked_on="review")
    unmerged_todo = store.add_todo(conn, "watch the open pull request", task_id=unmerged_task)
    for n in range(200):
        store.add_todo(conn, f"backlog item {n} " + "x" * 500)
    return {"live_run": live_run, "live_task": live_task, "unmerged_todo": unmerged_todo}


def test_session_start_is_bounded_and_leaves_out_ended_work(mm_home) -> None:
    conn = init_db()
    ids = _crowded_ledger(conn)
    open_before = store.open_todo_count(conn)
    # An edit counts as recent: the oldest live to-do moves to the top of "Next".
    board.edit(ids["unmerged_todo"], "watch the open pull request until it merges", conn=conn)

    context = hooks.session_start_context(conn)

    assert context is not None
    assert len(context) <= handoff.SESSION_CONTEXT_BUDGET
    assert "ENDED" not in context
    assert f'Run {ids["live_run"]} "ship it": task {ids["live_task"]} "build"' in context
    lines = context.splitlines()
    user_at = lines.index("- Waiting on the user (todo ledger):")
    next_at = lines.index("- Next (todo ledger, most recent first):")
    assert user_at < next_at
    user_items = lines[user_at + 1 : next_at]
    assert len(user_items) == handoff.SESSION_TODOS_ON_USER
    assert all("(waiting on user)" in line for line in user_items)
    recent = [line for line in lines[next_at + 1 :] if line.startswith("  - ")]
    assert len(recent) == handoff.SESSION_TODOS_RECENT
    assert recent[0].endswith("watch the open pull request until it merges")
    assert "backlog item 199 " in recent[1]
    assert all(len(line) <= len("  - ") + handoff.SESSION_ITEM_CHARS for line in recent)
    # 218 live to-dos (12 on the user, 5 on review, 1 for an unmerged delivery, 200
    # backlog), 25 shown; 250 tied to ended work.
    assert (
        "- and 193 more open to-dos (`mm todo list`); 250 open to-dos tied to tasks or "
        "runs that have ended are not loaded." in lines
    )
    assert "Left out to stay under" not in context
    # Only what loads changed: every to-do is still open.
    assert store.open_todo_count(conn) == open_before


def test_trimming_keeps_live_state_and_names_what_was_left_out(mm_home, monkeypatch) -> None:
    conn = init_db()
    ids = _crowded_ledger(conn)
    second_run, second_task = _open_task(conn, status="blocked")
    for n in range(12):
        store.add_todo(conn, f"long question for the user {n} " + "y" * 400, blocked_on="user")
    # The crowded state also makes a performance assessment due (the first session
    # start records it): live state that outranks the whole to-do backlog.
    hooks.session_start_context(conn)
    full = hooks.session_start_context(conn)
    assert full is not None
    assert "Periodic performance assessment" in full

    monkeypatch.setattr(handoff, "SESSION_CONTEXT_BUDGET", 3_200)
    context = hooks.session_start_context(conn)

    assert context is not None
    assert len(context) <= 3_200
    assert f'Run {ids["live_run"]} "ship it"' in context
    assert f'Run {second_run} "ship it": task {second_task} "build"' in context
    assert "Periodic performance assessment" in context
    assert "Attention:" in context
    assert "more open to-dos (`mm todo list`)" in context
    assert "- Next (todo ledger" not in context
    last = context.splitlines()[-1]
    assert last.startswith("Left out to stay under the 3,200-character session-start budget: ")
    assert f"{handoff.SESSION_TODOS_RECENT} lines of recent to-dos (`mm todo list`)" in last
    assert "lines of to-dos waiting on the user (`mm todo list`)" in last
    # Whole lines only: everything kept is a line of the untrimmed context.
    full_lines = set(full.splitlines())
    assert all(line in full_lines for line in context.splitlines()[:-1])


def test_a_due_assessment_points_at_long_evidence_instead_of_inlining_it(mm_home) -> None:
    from middle_manager import assessments

    conn = init_db()
    _open_task(conn)
    cycle = assessments.ensure_due(conn, force=True)
    huge = {"window": {"start": "a", "end": "b"}, "notes": ["z" * 1_000 for _ in range(100)]}
    conn.execute(
        "UPDATE assessment_cycles SET evidence = ? WHERE id = ?",
        (json.dumps(huge), cycle["id"]),
    )
    conn.commit()

    context = hooks.session_start_context(conn)

    assert context is not None
    assert len(context) <= handoff.SESSION_CONTEXT_BUDGET
    assert f"Periodic performance assessment {cycle['id']} is due" in context
    assert f"`./bin/mm assessment show {cycle['id']} --json`" in context
    assert "z" * 1_000 not in context
    # Outside the session start, the prompt still carries the evidence itself.
    assert "z" * 1_000 in assessments.assessment_prompt(assessments.cycle_dict(conn, cycle["id"]))


def test_fit_to_budget_drops_lowest_priority_lines_first() -> None:
    backlog = ["Backlog:", "- a" * 20, "- b" * 20]
    parts = [
        handoff.ContextPart(["live"], handoff.PRIORITY_LIVE, "live", "mm status"),
        handoff.ContextPart(
            backlog, handoff.PRIORITY_TODOS_RECENT, "backlog items", "mm todo list", header=1
        ),
        handoff.ContextPart(["- count"], handoff.PRIORITY_TODO_COUNT, "count", "mm todo list"),
    ]
    assert handoff.fit_to_budget(parts, 10_000) == "\n".join(["live", *backlog, "- count"])

    # Too long for 125: both backlog items go, then the header that introduced them;
    # the higher-priority count line stays.
    trimmed = handoff.fit_to_budget(parts, 125)
    assert trimmed is not None and len(trimmed) <= 125
    assert trimmed.splitlines()[:2] == ["live", "- count"]
    assert trimmed.endswith(": 2 lines of backlog items (`mm todo list`).")
    # The caller's parts are not changed by trimming.
    assert parts[1].lines == backlog and parts[1].dropped == 0
    assert handoff.fit_to_budget([], 100) is None
