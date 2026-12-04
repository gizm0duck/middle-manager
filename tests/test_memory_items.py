"""Notes retire themselves once the work they serve is over (issue #153)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import board, handoff, hooks, memory, memory_items, merge_card, watch
from middle_manager.cli import main
from middle_manager.state import db, init_db, store

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(mm_home, monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(
        handoff, "supervisor_status", lambda: {"reachable": False, "socket": "/nowhere"}
    )
    return init_db()


def _task(conn, status: str = "in_progress") -> int:
    run_id = store.create_run(conn, "ship the widget")
    task_id = store.add_task(conn, run_id=run_id, title="build widget")
    store.set_task_status(conn, task_id, status)
    return task_id


def _status(conn, item_id: int) -> str:
    return memory_items.get(conn, item_id)["status"]


def _reason(conn, item_id: int) -> str:
    return memory_items.get(conn, item_id)["retired_reason"]


# --------------------------------------------------------------------------- #
# Each retire condition
# --------------------------------------------------------------------------- #


def test_a_date_note_retires_once_its_date_has_passed(conn) -> None:
    note = memory_items.add_note(conn, "freeze ends", until="date:2026-12-05", now=NOW)

    assert memory_items.retire_due(conn, now=NOW + timedelta(days=2)) == []
    assert _status(conn, note) == "active"

    retired = memory_items.retire_due(conn, now=datetime(2026, 12, 6, 0, 1, tzinfo=UTC))
    assert [r["id"] for r in retired] == [note]
    assert _status(conn, note) == "retired"
    assert _reason(conn, note) == "its date 2026-12-05 passed"


def test_a_task_note_retires_when_the_task_is_closed_or_merged_not_merely_delivered(conn):
    closed, shipped = _task(conn), _task(conn)
    on_closed = memory_items.add_note(conn, "watch closed", until=f"task:{closed}")
    on_shipped = memory_items.add_note(conn, "watch shipped", until=f"task:{shipped}")

    store.set_task_status(conn, closed, "closed")
    store.set_task_status(conn, shipped, "delivered")
    memory_items.retire_due(conn)
    assert _status(conn, on_closed) == "retired"
    assert _reason(conn, on_closed) == f"task {closed} was closed"
    assert _status(conn, on_shipped) == "active"  # delivered, but not merged yet

    store.update_task_fields(conn, shipped, merged_sha="abc1234", merged_at=NOW.isoformat())
    memory_items.retire_due(conn)
    assert _reason(conn, on_shipped) == f"task {shipped} merged"


def test_a_run_note_retires_when_every_task_in_the_run_is_over(conn) -> None:
    run_id = store.create_run(conn, "two parts")
    first = store.add_task(conn, run_id=run_id, title="one")
    second = store.add_task(conn, run_id=run_id, title="two")
    note = memory_items.add_note(conn, "check both", until=f"run:{run_id}")

    store.set_task_status(conn, first, "cancelled")
    memory_items.retire_due(conn)
    assert _status(conn, note) == "active"

    store.set_task_status(conn, second, "closed")
    memory_items.retire_due(conn)
    assert _reason(conn, note) == f"run {run_id} ended"


def _plan(conn, key: str, status: str, parts: list[str]) -> int:
    now = NOW.isoformat()
    cur = conn.execute(
        "INSERT INTO plans (key, title, status, spec, created_at, updated_at) "
        "VALUES (?, ?, ?, '{}', ?, ?)",
        (key, key, status, now, now),
    )
    for position, state in enumerate(parts):
        conn.execute(
            "INSERT INTO plan_parts (plan_id, part, position, state, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (cur.lastrowid, f"p{position}", position, state, now),
        )
    conn.commit()
    return int(cur.lastrowid)


def test_a_plan_note_retires_when_the_plan_finishes_or_is_abandoned(conn) -> None:
    _plan(conn, "rollout", "approved", ["done", "dispatched"])
    _plan(conn, "dropped", "abandoned", ["waiting"])
    running = memory_items.add_note(conn, "rollout order", until="plan:rollout")
    abandoned = memory_items.add_note(conn, "old plan", until="plan:dropped")

    memory_items.retire_due(conn)
    assert _status(conn, running) == "active"
    assert _reason(conn, abandoned) == "plan dropped was abandoned"

    conn.execute("UPDATE plan_parts SET state = 'done'")
    conn.commit()
    memory_items.retire_due(conn)
    assert _reason(conn, running) == "plan rollout finished"


def _delivered(conn, url: str) -> int:
    task_id = _task(conn, "delivered")
    store.append_event(
        conn, kind="delivered", payload={"task_id": task_id, "pr_url": url}, task_id=task_id
    )
    return task_id


def test_a_pr_note_retires_when_its_merge_is_recorded(conn) -> None:
    url = "https://github.com/acmecorp/widgets/pull/42"
    task_id = _delivered(conn, url)
    note = memory_items.add_note(conn, "check CI every ten minutes", until=f"pr:{url}/")
    other = memory_items.add_note(
        conn, "a different pull request", until="pr:https://github.com/acmecorp/widgets/pull/4"
    )

    memory_items.retire_due(conn)
    assert _status(conn, note) == "active"

    store.update_task_fields(conn, task_id, merged_sha="abc1234", merged_at=NOW.isoformat())
    memory_items.retire_due(conn)
    assert _reason(conn, note) == f"pull request {url} merged"
    assert _status(conn, other) == "active"


def test_a_pr_note_retires_when_the_watch_saw_the_pull_request_closed(conn) -> None:
    url = "https://github.com/acmecorp/widgets/pull/7"
    task_id = _delivered(conn, url)
    note = memory_items.add_note(conn, "nudge the reviewer", until=f"pr:{url}")

    merge_card.record_observation(conn, task_id, {"pr": 7, "state": "CLOSED", "ci": "none"})
    memory_items.retire_due(conn)
    assert _reason(conn, note) == f"pull request {url} closed"


def test_a_once_note_retires_after_it_has_been_loaded_into_one_session(conn) -> None:
    note = memory_items.add_note(conn, "resume the widget review", until="once")
    memory_items.retire_due(conn)
    assert _status(conn, note) == "active"  # not loaded yet

    assert "resume the widget review" in memory_items.session_context(conn)
    memory_items.retire_due(conn)
    assert _status(conn, note) == "retired"
    assert "once" in _reason(conn, note)
    assert "resume the widget review" not in memory_items.session_context(conn)


# --------------------------------------------------------------------------- #
# Expiry and renewal
# --------------------------------------------------------------------------- #


def test_every_note_expires_after_the_maximum_age_and_can_be_renewed(conn) -> None:
    note = memory_items.add_note(conn, "audit the queue", until="manual", now=NOW)
    row = memory_items.get(conn, note)
    assert row["expires_at"] == (NOW + timedelta(days=memory_items.NOTE_MAX_AGE_DAYS)).isoformat()

    almost = NOW + timedelta(days=memory_items.NOTE_MAX_AGE_DAYS) - timedelta(minutes=1)
    assert memory_items.retire_due(conn, now=almost) == []
    retired = memory_items.retire_due(conn, now=almost + timedelta(minutes=2))
    assert retired[0]["reason"] == memory_items.EXPIRED

    renewed = memory_items.renew_note(conn, note, now=almost + timedelta(days=1))
    assert renewed["status"] == "active"
    assert renewed["retired_reason"] is None
    assert (
        renewed["expires_at"]
        == (almost + timedelta(days=1 + memory_items.NOTE_MAX_AGE_DAYS)).isoformat()
    )


def test_renewing_a_note_whose_condition_is_already_met_is_refused(conn) -> None:
    """Review finding: renew reported success and the next tick retired the note again."""
    note = memory_items.add_note(conn, "freeze ends", until="date:2026-12-05", now=NOW)
    later = datetime(2026, 12, 7, tzinfo=UTC)
    memory_items.retire_due(conn, now=later)
    with pytest.raises(memory_items.MemoryItemError, match="would retire again at once"):
        memory_items.renew_note(conn, note, now=later)
    assert _status(conn, note) == "retired"

    closed = _task(conn, "closed")
    on_task = memory_items.add_note(conn, "watch it", until="manual", now=later)
    with pytest.raises(memory_items.MemoryItemError, match=f"task {closed} was closed"):
        memory_items.renew_note(conn, on_task, until=f"task:{closed}", now=later)

    renewed = memory_items.renew_note(conn, note, until="date:2026-12-20", now=later)
    assert renewed["status"] == "active"
    assert memory_items.retire_due(conn, now=later + timedelta(minutes=1)) == []


def test_a_task_note_also_expires_if_the_task_runs_past_the_maximum_age(conn) -> None:
    task_id = _task(conn)
    note = memory_items.add_note(conn, "slow task", until=f"task:{task_id}", now=NOW)
    later = NOW + timedelta(days=memory_items.NOTE_MAX_AGE_DAYS, seconds=1)
    memory_items.retire_due(conn, now=later)
    assert _reason(conn, note) == memory_items.EXPIRED


def test_the_watch_names_an_expired_note_once(conn, monkeypatch) -> None:
    note = memory_items.add_note(
        conn, "audit the queue", until="manual", now=NOW - timedelta(days=30)
    )
    first = watch.tick(conn)
    assert first["notes_expired"] == [{"id": note, "text": "audit the queue"}]
    assert not first["idle"]
    assert f'notes expired: #{note} "audit the queue"' in watch.render(first)
    assert "mm note renew" in watch.render(first)

    second = watch.tick(conn)
    assert second["notes_expired"] == []
    assert "notes expired" not in watch.render(second)


def test_the_watch_says_how_many_items_retired_with_their_work(conn) -> None:
    task_id = _task(conn)
    memory_items.add_note(conn, "for the task", until=f"task:{task_id}")
    board.add("tidy up after the task", task_id=task_id, conn=conn)
    store.set_task_status(conn, task_id, "cancelled")
    line = watch.render(watch.tick(conn))
    assert "retired with their work: 1 note(s), 1 todo(s)" in line


def test_the_supervisor_tick_retires_due_notes(conn, mm_home) -> None:
    from middle_manager.supervisor.server import SupervisorServer

    task_id = _task(conn)
    note = memory_items.add_note(conn, "for the task", until=f"task:{task_id}")
    store.set_task_status(conn, task_id, "closed")
    server = SupervisorServer(socket_path=str(mm_home / "t.sock"))
    server._tick_memory()
    assert _status(conn, note) == "retired"


# --------------------------------------------------------------------------- #
# To-dos tied to ended work
# --------------------------------------------------------------------------- #


def test_todos_linked_to_ended_work_close_with_a_reason_and_are_never_deleted(conn) -> None:
    merged, dropped, live = _task(conn, "delivered"), _task(conn), _task(conn)
    store.update_task_fields(conn, merged, merged_sha="abc1234", merged_at=NOW.isoformat())
    store.set_task_status(conn, dropped, "cancelled")
    done_todo = board.add("announce the widget", task_id=merged, conn=conn)
    dropped_todo = board.add("review the abandoned work", task_id=dropped, conn=conn)
    live_todo = board.add("check on the live task", task_id=live, conn=conn)
    waiting = board.add("start after the cancelled task", blocked_on=f"task:{dropped}", conn=conn)

    retired = memory_items.retire_due(conn)

    assert {(r["id"], r["status"]) for r in retired if r["kind"] == "todo"} == {
        (done_todo, "done"),
        (dropped_todo, "dropped"),
    }
    assert store.get_todo(conn, done_todo)["closed_reason"] == f"task {merged} merged"
    assert store.get_todo(conn, dropped_todo)["closed_reason"] == f"task {dropped} was cancelled"
    # A live task's to-do stays, and so does one that merely waits on a task.
    assert store.get_todo(conn, live_todo)["status"] == "open"
    assert store.get_todo(conn, waiting)["status"] == "open"
    assert conn.execute("SELECT COUNT(*) FROM todos").fetchone()[0] == 4
    assert "announce the widget" not in memory.board_path().read_text().split("## Done")[0]


def test_a_todo_waiting_on_someone_stays_open_when_its_task_merges(conn) -> None:
    """Review finding: a decision left for the user was closed as done by the merge."""
    task_id = _task(conn, "delivered")
    store.update_task_fields(conn, task_id, merged_sha="abc1234", merged_at=NOW.isoformat())
    asks_user = board.add("pick the rollout date", task_id=task_id, blocked_on="user", conn=conn)
    on_review = board.add("confirm with review", task_id=task_id, blocked_on="review", conn=conn)
    plain = board.add("announce it", task_id=task_id, conn=conn)

    retired = memory_items.retire_due(conn)

    assert [r["id"] for r in retired if r["kind"] == "todo"] == [plain]
    assert store.get_todo(conn, asks_user)["status"] == "open"
    assert store.get_todo(conn, on_review)["status"] == "open"
    # The user's one is still on the deck, and still loads at session start.
    from middle_manager import deck

    assert f"todo:{asks_user}" in {c.key for c in deck._todo_cards(conn)}
    assert asks_user not in board.ended_work_todo_ids(conn)
    context = hooks.session_start_context(conn) or ""
    lines = context.splitlines()
    user_at = lines.index("- Waiting on the user (todo ledger):")
    assert "pick the rollout date" in lines[user_at + 1]


def test_a_todo_on_a_run_closes_when_the_run_ends(conn) -> None:
    run_id = store.create_run(conn, "a run")
    task_id = store.add_task(conn, run_id=run_id, title="only task")
    todo = board.add("wrap the run up", run_id=run_id, conn=conn)
    store.set_task_status(conn, task_id, "closed")
    memory_items.retire_due(conn)
    row = store.get_todo(conn, todo)
    assert (row["status"], row["closed_reason"]) == ("dropped", f"run {run_id} ended")


# --------------------------------------------------------------------------- #
# Handoffs are single use
# --------------------------------------------------------------------------- #


def test_a_handoff_replaces_the_file_and_archives_what_it_held(conn) -> None:
    memory.ensure_memory_layout()
    legacy = "# Handoff snapshot\n\nan old appended snapshot\n" * 50
    memory.handoff_path().write_text(legacy)

    handoff.build_handoff(conn)
    first_text = memory.handoff_path().read_text()
    assert "an old appended snapshot" not in first_text
    assert first_text.count("# Handoff snapshot") == 1

    archived = memory_items.archive(conn, search="an old appended snapshot")
    assert len(archived) == 1 and archived[0]["body"] == legacy

    active = memory_items.list_items(conn, "note")
    assert [n["retire_when"] for n in active] == ["once"]
    first_id = active[0]["id"]
    assert active[0]["body"] == first_text
    assert "handoff.md" in active[0]["text"]

    handoff.build_handoff(conn)
    active = memory_items.list_items(conn, "note")
    assert len(active) == 1 and active[0]["id"] != first_id
    assert active[0]["supersedes_id"] == first_id
    assert _status(conn, first_id) == "superseded"
    # The second handoff found its predecessor already stored: nothing archived twice.
    assert len(memory_items.archive(conn, search="an old appended snapshot")) == 1


def test_a_handoff_is_loaded_once_at_session_start_then_retires(conn) -> None:
    handoff.build_handoff(conn)
    context = hooks.session_start_context(conn) or ""
    assert "Handoff written" in context
    memory_items.retire_due(conn)
    assert memory_items.list_items(conn, "note") == []
    assert "Handoff written" not in (hooks.session_start_context(conn) or "")
    assert memory.handoff_path().exists()  # the latest snapshot stays readable


# --------------------------------------------------------------------------- #
# Session context
# --------------------------------------------------------------------------- #


def test_session_context_is_bounded(conn) -> None:
    for i in range(memory_items.SESSION_NOTE_LIMIT + 3):
        memory_items.add_note(conn, f"note {i} " + "x" * 400, until="manual")
    context = memory_items.session_context(conn)
    lines = context.splitlines()
    assert len(lines) == 1 + memory_items.SESSION_NOTE_LIMIT + 1
    assert lines[-1] == "- and 3 more (`mm note list`)"
    assert all(len(line) < memory_items.ITEM_CHARS + 60 for line in lines[1:])


def test_session_context_is_empty_with_no_notes(conn) -> None:
    assert memory_items.session_context(conn) == ""


# --------------------------------------------------------------------------- #
# Validation, CLI and schema
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "until",
    [
        "soon",
        "date:tomorrow",
        "date:2001-01-01",
        "task:99",
        "run:x",
        "plan:none",
        "pr:42",
        "once:1",
    ],
)
def test_bad_conditions_are_refused(conn, until) -> None:
    with pytest.raises(memory_items.MemoryItemError):
        memory_items.add_note(conn, "x", until=until)


def test_a_repo_scope_must_name_a_registered_repository(conn) -> None:
    with pytest.raises(memory_items.MemoryItemError, match="registered"):
        memory_items.add_note(conn, "x", until="manual", scope="repo:widgets")
    with pytest.raises(memory_items.MemoryItemError, match="scope"):
        memory_items.add_note(conn, "x", until="manual", scope="team")
    assert memory_items.add_note(conn, "x", until="manual", scope="workflow:triage")


def test_note_cli_round_trip(conn, capsys) -> None:
    assert main(["note", "add", "check the queue", "--until", "manual"]) == 0
    assert "note #1 added" in capsys.readouterr().out

    assert main(["note", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(n["id"], n["text"], n["retire_when"]) for n in listed] == [
        (1, "check the queue", "manual")
    ]

    assert main(["note", "retire", "1", "--reason", "done with it"]) == 0
    capsys.readouterr()
    assert main(["note", "list"]) == 0
    assert "no active notes" in capsys.readouterr().out

    assert main(["memory", "archive", "--search", "queue"]) == 0
    out = capsys.readouterr().out
    assert "#1 note retired" in out and "(done with it)" in out

    assert main(["note", "renew", "1", "--until", "once"]) == 0
    assert "until once" in capsys.readouterr().out
    assert main(["note", "retire", "7"]) == 1
    assert "no note #7" in capsys.readouterr().err
    assert main(["note", "add", "x", "--until", "whenever"]) == 1


def test_todo_list_shows_why_mm_closed_a_todo(conn, capsys) -> None:
    task_id = _task(conn)
    board.add("follow up", task_id=task_id, conn=conn)
    store.set_task_status(conn, task_id, "closed")
    memory_items.retire_due(conn)
    assert main(["todo", "list", "--all"]) == 0
    assert f"(closed by mm: task {task_id} was closed)" in capsys.readouterr().out


def test_a_version_31_database_gains_memory_items_and_todo_reasons(mm_home) -> None:
    conn = init_db()
    conn.execute("DROP TABLE memory_items")
    conn.execute("ALTER TABLE todos DROP COLUMN closed_reason")
    conn.execute("PRAGMA user_version = 31")
    conn.commit()

    migrated = init_db()
    assert db.schema_version(migrated) == db.SCHEMA_VERSION == 32
    assert {"kind", "scope", "retire_when", "expires_at", "loaded_count"} <= db._column_names(
        migrated, "memory_items"
    )
    assert "closed_reason" in db._column_names(migrated, "todos")
    init_db()  # running again is a no-op
