"""A real worker asks a question by filing a `blocked` note, and the loop works.

Claude and Codex report only completed or failed results, so before this the
question loop (`blocked`, `mm answer`, stored-decision answers) was reachable only
with the fake provider's own blocked result. A real worker that filed
`--phase blocked` and stopped landed `worker_stopped`, `mm answer` said there was
no question, and a bare resume told it to finish and push.
"""

from __future__ import annotations

import html
import json
import time

import pytest

from middle_manager import decisions, memory, plan_review, repos
from middle_manager.providers.base import TaskSpec
from middle_manager.state import init_db, store
from middle_manager.supervisor import core
from middle_manager.supervisor.core import Supervisor, SupervisorError

QUESTION = (
    "Which endpoint should the client call? Options: /v1/users (works today, deprecated) "
    "or /v2/users (needs the new auth header). With /v1 I finish today; with /v2 I add "
    "the header first."
)


def _wait_for(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("timed out waiting")


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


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
def team(mm_home, source_repo):
    added = repos.add_repo(source_repo)
    return Supervisor(), added


def _settled(task_id: int) -> bool:
    return _status(task_id) in ("blocked", "worker_stopped", "worker_done", "failed")


def _blocked_task(supervisor, added) -> int:
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions=f"BLOCKNOTE:{QUESTION}", provider="fake"
    )["task_id"]
    _wait_for(lambda: _settled(task_id))
    return task_id


def test_a_blocked_note_lands_the_task_blocked_with_the_note_as_its_question(team) -> None:
    supervisor, added = team
    task_id = _blocked_task(supervisor, added)

    assert _status(task_id) == "blocked"
    [question] = _events(task_id, "question")
    assert question["question"] == QUESTION, "the note is the question, word for word"
    assert not _events(task_id, "worker_stopped")


def test_mm_answer_answers_a_blocked_note_and_records_the_decision(team) -> None:
    supervisor, added = team
    task_id = _blocked_task(supervisor, added)

    answered = supervisor.answer_question(task_id, "use /v2/users", scope="run")
    assert answered["decision_id"]
    resumed = _events(task_id, "resumed")[-1]
    assert resumed["message"].startswith("use /v2/users")
    _wait_for(lambda: _status(task_id) == "worker_done")


def test_a_bare_resume_of_a_blocked_task_is_refused_and_points_at_mm_answer(team) -> None:
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions=f"ASK:{QUESTION}", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "blocked")

    with pytest.raises(SupervisorError) as refused:
        supervisor.resume_task(task_id)
    assert f"mm answer {task_id}" in str(refused.value)
    assert "Which endpoint" in str(refused.value)
    assert _status(task_id) == "blocked" and not _events(task_id, "resumed")

    supervisor.resume_task(task_id, "drop the endpoint change; do the rest")
    _wait_for(lambda: _status(task_id) == "worker_done")


def test_a_statement_style_blocked_note_is_shown_as_blocked_not_as_a_question(team) -> None:
    """A scope conflict is a statement; every surface labels it "Blocked: <note>"."""
    from middle_manager import handoff
    from middle_manager.command_center import history, tasks

    supervisor, added = team
    note = "The brief's migration is out of scope, and the change cannot ship without it."
    task_id = supervisor.dispatch_task(
        repo=added.name, title="conflict", instructions=f"BLOCKNOTE:{note}", provider="fake"
    )["task_id"]
    _wait_for(lambda: _settled(task_id))
    assert _status(task_id) == "blocked"
    assert _events(task_id, "question")[-1]["question"] == note

    with pytest.raises(SupervisorError) as refused:
        supervisor.resume_task(task_id)
    assert f"Blocked: {note}" in str(refused.value)
    assert "question" not in str(refused.value)

    conn = init_db()
    shown = html.escape(note, quote=True)
    entries = [e for e in history.timeline(conn, task_id) if e.label == "Worker is blocked"]
    assert entries and f"Blocked: {shown}" in entries[0].body
    said = [i for i in tasks.conversation(conn, task_id) if i.speaker == "Worker"]
    blocked = [i for i in said if i.label == "Blocked"]
    assert len(blocked) == 1, "the note and its question event are said once"
    assert shown in blocked[0].body
    assert "Question" not in [i.label for i in said]

    data = handoff.collect(conn)
    warnings = handoff.warnings_for(data)
    assert any(f'Blocked: "{note}"' in w for w in warnings)
    assert f'Blocked: "{note}"' in handoff.render_snapshot(data, warnings)


def test_the_preamble_says_what_a_question_note_holds() -> None:
    text = memory.worker_context("widgets", task_id=7, ends_at="done")
    assert "--phase blocked" in text
    assert "the question, the options you see, and what you will do with each answer" in text


def test_a_resume_after_a_plan_note_carries_only_the_plan_review(team) -> None:
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="plans first", instructions="PLANNOTE", provider="fake"
    )["task_id"]
    _wait_for(lambda: _settled(task_id))
    assert _status(task_id) == "worker_stopped"
    plan_review.record(
        task_id,
        checked=["the flag exists => read the config module"],
        verdict="approved",
        message="Approved: go ahead with the flag.",
    )

    supervisor.resume_task(task_id)
    message = _events(task_id, "resumed")[-1]["message"]
    assert "Approved: go ahead with the flag." in message
    assert "Your turn ended before the work was finished" not in message
    assert "push your branch" not in message


def test_the_auto_answer_repeat_guard_survives_a_supervisor_restart(team) -> None:
    """The guard is read from `auto_answered` events, not a supervisor's memory."""
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions="ASK:which endpoint?", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "blocked")
    conn = init_db()
    decision_id = decisions.record_decision(
        conn, question="which endpoint?", answer="use /v2/users", scope="global"
    )
    task = store.get_task(conn, task_id)
    store.append_event(
        conn,
        kind="auto_answered",
        payload={"task_id": task_id, "question": "which endpoint?", "decision_id": decision_id},
        run_id=task["run_id"],
        task_id=task_id,
    )

    restarted = Supervisor()
    spec = TaskSpec(
        task_id=task_id,
        title="asks",
        instructions="",
        worktree_path=task["worktree_path"],
        base_sha=task["base_sha"] or "",
        provider="fake",
        run_id=task["run_id"],
    )
    restarted._maybe_auto_answer(spec, "which endpoint?")

    assert not _events(task_id, "resumed"), "the same stored answer is not sent again"
    escalated = _events(task_id, "blocked")[-1]
    assert "recurring question" in escalated["summary"]
    assert core._auto_answered_before(conn, task_id, "which endpoint?")


def test_an_auto_answer_records_the_decision_it_used(team) -> None:
    supervisor, added = team
    decision_id = decisions.record_decision(
        init_db(), question="which endpoint?", answer="use /v2/users", scope="global"
    )
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions="ASK:which endpoint?", provider="fake"
    )["task_id"]
    _wait_for(lambda: bool(_events(task_id, "auto_answered")))
    assert _events(task_id, "auto_answered")[0]["decision_id"] == decision_id
