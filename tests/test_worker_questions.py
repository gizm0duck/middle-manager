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

from middle_manager import decisions, memory, plan_review, progress, repos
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


def _turn_recorded(supervisor, task_id: int) -> bool:
    """The turn's runner thread has finished, its tail included.

    A failed turn hands back an untouched worktree after its status is written,
    and a resume asked for meanwhile is refused (`releasing`) rather than
    launched into a worktree being removed.
    """
    thread = supervisor._threads.get(task_id)
    return thread is None or not thread.is_alive()


def _blocked_task(supervisor, added) -> int:
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions=f"BLOCKNOTE:{QUESTION}", provider="fake"
    )["task_id"]
    _wait_for(lambda: _settled(task_id))
    return task_id


@pytest.mark.integration
def test_a_blocked_note_lands_the_task_blocked_with_the_note_as_its_question(team) -> None:
    supervisor, added = team
    task_id = _blocked_task(supervisor, added)

    assert _status(task_id) == "blocked"
    [question] = _events(task_id, "question")
    assert question["question"] == QUESTION, "the note is the question, word for word"
    assert not _events(task_id, "worker_stopped")


@pytest.mark.integration
def test_mm_answer_answers_a_blocked_note_and_records_the_decision(team) -> None:
    supervisor, added = team
    task_id = _blocked_task(supervisor, added)

    answered = supervisor.answer_question(task_id, "use /v2/users", scope="run")
    assert answered["decision_id"]
    resumed = _events(task_id, "resumed")[-1]
    assert resumed["message"].startswith("use /v2/users")
    _wait_for(lambda: _status(task_id) == "worker_done")


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


# --------------------------------------------------------------------------- #
# Answering: only the newest turn's question, and the decision only after launch
# --------------------------------------------------------------------------- #


def _live(task_id: int) -> bool:
    return bool(store.live_runners_for_task(init_db(), task_id))


def _decisions() -> list[dict]:
    return decisions.list_decisions(init_db())


def _failed_after_a_blocked_note(supervisor, added, note: str = QUESTION) -> int:
    """A turn that filed a blocked note and was then killed: it ends `failed`."""
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks then dies", instructions="HOLD:5 x", provider="fake"
    )["task_id"]
    # A row is live from registration, before its process starts; kill() before
    # the process exists does nothing, and the worker then finishes its turn.
    _wait_for(lambda: supervisor._runners[task_id].is_running())
    progress.record(task_id, phase="blocked", note=note)
    supervisor._runners[task_id].kill()
    _wait_for(lambda: _settled(task_id) and _turn_recorded(supervisor, task_id))
    return task_id


@pytest.mark.integration
def test_the_decision_is_stored_only_after_the_resume_carrying_it_launched(
    team, monkeypatch
) -> None:
    supervisor, added = team
    task_id = _blocked_task(supervisor, added)

    def refused(*_a, **_k):
        raise SupervisorError("refused for the test")

    with monkeypatch.context() as m:
        m.setattr(supervisor, "resume_task", refused)
        with pytest.raises(SupervisorError, match="refused for the test"):
            supervisor.answer_question(task_id, "use /v2/users", scope="global")
    assert _decisions() == [], "a refused resume stores nothing"

    seen: list[int] = []
    record = decisions.record_decision

    def spy(conn, **kw):
        seen.append(len(_events(task_id, "resumed")))
        return record(conn, **kw)

    monkeypatch.setattr(decisions, "record_decision", spy)
    answered = supervisor.answer_question(task_id, "use /v2/users", scope="global")
    assert seen == [1], "the resume was recorded before the decision"
    assert [d["question"] for d in _decisions()] == [QUESTION]
    assert answered["decision_id"] == _decisions()[0]["id"]
    _wait_for(lambda: _status(task_id) == "worker_done")


@pytest.mark.integration
def test_an_answer_while_the_worker_has_not_ended_its_turn_is_refused_and_stores_nothing(
    team,
) -> None:
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="asks", instructions="ASK:which endpoint?", provider="fake"
    )["task_id"]
    _wait_for(lambda: _status(task_id) == "blocked")
    supervisor.answer_question(task_id, "HOLD:3 NODONE NOPUSH use /v2/users", scope="task")
    _wait_for(lambda: _live(task_id))
    progress.record(task_id, phase="blocked", note="May I drop the legacy table?")

    with pytest.raises(SupervisorError, match="has not ended its turn") as refused:
        supervisor.answer_question(task_id, "yes, drop it", scope="global")
    assert "Nothing was recorded" in str(refused.value)
    assert [d["question"] for d in _decisions()] == ["which endpoint?"], (
        "the old question is never paired with the new answer"
    )

    _wait_for(lambda: _settled(task_id) and not _live(task_id))
    assert _status(task_id) == "blocked"
    supervisor.answer_question(task_id, "yes, drop it", scope="task")
    assert _decisions()[-1]["question"] == "May I drop the legacy table?"
    _wait_for(lambda: _settled(task_id) and not _live(task_id))


@pytest.mark.integration
def test_the_newest_turn_is_the_one_turn_end_draws(team, monkeypatch) -> None:
    """An earlier turn's question is answered already; the boundary is turn_end's own."""
    from middle_manager import turn_end

    supervisor, added = team
    task_id = _blocked_task(supervisor, added)
    supervisor.resume_task(task_id, "FAIL")  # a later turn that asks nothing and fails
    _wait_for(lambda: _status(task_id) == "failed" and _turn_recorded(supervisor, task_id))

    with pytest.raises(SupervisorError, match="nothing to answer"):
        supervisor.answer_question(task_id, "use /v2/users")
    assert _decisions() == []

    # Move turn_end's boundary back to the start, and the earlier question is the
    # newest turn's again: answering reads that one helper, not a copy of it.
    monkeypatch.setattr(turn_end, "turn_boundary", lambda _conn, _task_id: 0)
    assert turn_end.pending_question(init_db(), task_id) == QUESTION
    supervisor.answer_question(task_id, "FAIL use /v2/users", scope="task")
    assert _decisions()[0]["question"] == QUESTION
    _wait_for(lambda: _settled(task_id) and not _live(task_id))


# --------------------------------------------------------------------------- #
# A blocked note then a failed or stopped turn
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_blocked_note_then_a_killed_turn_keeps_the_question_and_mm_answer_takes_it(
    team,
) -> None:
    supervisor, added = team
    task_id = _failed_after_a_blocked_note(supervisor, added)

    assert _status(task_id) == "failed", "the status says how the turn ended"
    assert _events(task_id, "question")[-1]["question"] == QUESTION
    assert f'Blocked: "{QUESTION}"' in _events(task_id, "error")[-1]["summary"]
    with pytest.raises(SupervisorError) as refused:
        supervisor.resume_task(task_id)
    assert f"Blocked: {QUESTION}" in str(refused.value)
    assert not _events(task_id, "resumed"), "a bare resume never sends nothing"

    supervisor.answer_question(task_id, "use /v2/users", scope="task")
    message = _events(task_id, "resumed")[-1]["message"]
    assert message.startswith("use /v2/users")
    assert f'"{QUESTION}"' in message, "the answer carries the question it answers"
    _wait_for(lambda: _settled(task_id) and not _live(task_id))


@pytest.mark.integration
def test_a_failed_task_whose_question_was_answered_refuses_a_second_answer(team) -> None:
    supervisor, added = team
    task_id = _failed_after_a_blocked_note(supervisor, added)
    supervisor.answer_question(task_id, "FAIL use /v2/users", scope="task")
    _wait_for(lambda: _status(task_id) == "failed" and not _live(task_id))

    with pytest.raises(SupervisorError, match="nothing to answer"):
        supervisor.answer_question(task_id, "use /v1/users", scope="task")
    assert [d["answer"] for d in _decisions()] == ["FAIL use /v2/users"]
    assert len(_events(task_id, "resumed")) == 1


@pytest.mark.integration
def test_an_answer_on_a_stopped_task_resumes_with_the_answer_and_the_question(team) -> None:
    supervisor, added = team
    task_id = _blocked_task(supervisor, added)
    # A turn stopped after its note (a refused safety commit stops a turn that way).
    store.set_task_status(init_db(), task_id, "worker_stopped")

    supervisor.answer_question(task_id, "use /v2/users", scope="task")
    message = _events(task_id, "resumed")[-1]["message"]
    assert message and message.startswith("use /v2/users") and f'"{QUESTION}"' in message
    _wait_for(lambda: _status(task_id) == "worker_done")


# --------------------------------------------------------------------------- #
# An empty note, and mm's placeholder for one
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_an_empty_blocked_note_is_refused(team) -> None:
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="t", instructions="HOLD:1 x", provider="fake"
    )["task_id"]
    with pytest.raises(progress.ProgressError, match="blocked note needs its text"):
        progress.record(task_id, phase="blocked", note="   ")
    _wait_for(lambda: _settled(task_id) and not _live(task_id))


@pytest.mark.integration
def test_the_placeholder_is_never_stored_as_a_decision_nor_answered_from_one(team) -> None:
    from middle_manager import turn_end

    supervisor, added = team
    task_id = _blocked_task(supervisor, added)
    conn = init_db()
    task = store.get_task(conn, task_id)
    # A row written some other way than `mm progress`: its question is the placeholder.
    store.append_event(
        conn,
        kind="question",
        payload={"task_id": task_id, "question": turn_end.NO_REASON},
        run_id=task["run_id"],
        task_id=task_id,
    )
    answered = supervisor.answer_question(task_id, "skip the migration", scope="global")
    assert answered["decision_id"] is None
    assert _decisions() == [], "no decision, global or not, for mm's own placeholder"
    _wait_for(lambda: _status(task_id) == "worker_done")

    decisions.record_decision(
        conn, question=turn_end.NO_REASON, answer="skip the migration", scope="global"
    )
    other = _blocked_task(supervisor, added)
    resumed = len(_events(other, "resumed"))
    supervisor._maybe_auto_answer(
        TaskSpec(
            task_id=other,
            title="asks",
            instructions="",
            worktree_path="",
            base_sha="",
            provider="fake",
            run_id=store.get_task(conn, other)["run_id"],
        ),
        turn_end.NO_REASON,
    )
    assert len(_events(other, "resumed")) == resumed
    assert not _events(other, "auto_answered")


# --------------------------------------------------------------------------- #
# What mm says about a blocked or plan-stopped task
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_plan_start_on_a_blocked_task_says_mm_answer_not_mm_resume(team) -> None:
    from middle_manager import plan_parts

    supervisor, added = team
    task_id = _blocked_task(supervisor, added)
    said = plan_parts._how_on(init_db(), task_id)
    assert f"mm answer {task_id}" in said and "mm resume" not in said


def test_stop_and_flag_says_how_to_file_the_note_and_to_end_the_turn() -> None:
    text = memory.worker_context("widgets", task_id=7, ends_at="done")
    flag = text[text.index("Stop and flag") :].split("\n")[0]
    assert "mm progress 7 --phase blocked --note" in flag
    assert "then end your turn" in flag


@pytest.mark.integration
def test_a_forced_resume_past_an_unreviewed_plan_says_go_ahead(team) -> None:
    supervisor, added = team
    task_id = supervisor.dispatch_task(
        repo=added.name, title="plans first", instructions="PLANNOTE", provider="fake"
    )["task_id"]
    _wait_for(lambda: _settled(task_id))

    supervisor.resume_task(task_id, force_unreviewed="cannot review yet")
    message = _events(task_id, "resumed")[-1]["message"]
    assert message and "not reviewed (cannot review yet)" in message
    _wait_for(lambda: _settled(task_id) and not _live(task_id))
