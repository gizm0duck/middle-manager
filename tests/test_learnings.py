"""Learnings come from corrections and solved problems, and load only where they apply."""

from __future__ import annotations

import json

import pytest

from middle_manager import assessments, handoff, hooks, memory, memory_items
from middle_manager.cli import main
from middle_manager.state import init_db, store


@pytest.fixture
def conn(mm_home, monkeypatch):
    monkeypatch.setattr(
        handoff, "supervisor_status", lambda: {"reachable": False, "socket": "/nowhere"}
    )
    conn = init_db()
    store.add_repo(
        conn,
        name="widgets",
        origin="https://example.com/acmecorp/widgets.git",
        local_path="/nowhere/widgets",
        default_branch="main",
        base_sha="abc123",
    )
    return conn


def _correction(conn, text="Say it in plain words", **kw) -> int:
    kw.setdefault("scope", "installation")
    return memory_items.add_learning(
        conn,
        text,
        source="correction",
        why="the user asked for plain language in a review",
        quote="no jargon please",
        **kw,
    )


def _problem(conn, text="Run the migration check before review", **kw) -> int:
    kw.setdefault("scope", "repo:widgets")
    return memory_items.add_learning(
        conn,
        text,
        source="problem",
        why="a gate failed twice on a missing migration",
        evidence=["task 12", "https://example.com/acmecorp/widgets/pull/9"],
        **kw,
    )


# --------------------------------------------------------------------------- #
# Where learnings come from
# --------------------------------------------------------------------------- #


def test_a_correction_must_quote_the_user(conn) -> None:
    with pytest.raises(memory_items.MemoryItemError, match="--quote"):
        memory_items.add_learning(
            conn, "x", scope="installation", source="correction", why="because"
        )
    learning = _correction(conn)
    row = memory_items.get(conn, learning)
    assert (row["kind"], row["quote"], row["status"]) == ("learning", "no jargon please", "active")


def test_a_correction_without_the_users_words_names_where_it_was_recorded(conn) -> None:
    learning = memory_items.add_learning(
        conn,
        "Say it in plain words",
        scope="installation",
        source="correction",
        why="written down before learnings existed",
        evidence=["recorded in preferences.md line 12 (2026-09-07)"],
    )
    row = memory_items.get(conn, learning)
    assert row["quote"] is None
    assert json.loads(row["evidence"]) == ["recorded in preferences.md line 12 (2026-09-07)"]


def test_a_problem_must_cite_its_evidence(conn) -> None:
    with pytest.raises(memory_items.MemoryItemError, match="--evidence"):
        memory_items.add_learning(conn, "x", scope="installation", source="problem", why="b")
    learning = _problem(conn)
    item = memory_items.item_dict(memory_items.get(conn, learning))
    assert item["evidence"] == ["task 12", "https://example.com/acmecorp/widgets/pull/9"]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"source": "hunch"}, "--source"),
        ({"why": " "}, "--why"),
        ({"scope": "repo:unknown"}, "registered"),
        ({"scope": "everyone"}, "scope"),
    ],
)
def test_other_bad_learnings_are_refused(conn, kwargs, match) -> None:
    args = {
        "scope": "installation",
        "source": "correction",
        "why": "because",
        "quote": "do it this way",
    }
    args.update(kwargs)
    with pytest.raises(memory_items.MemoryItemError, match=match):
        memory_items.add_learning(conn, "a learning", **args)


# --------------------------------------------------------------------------- #
# Replace, retire, promote
# --------------------------------------------------------------------------- #


def test_a_replacement_supersedes_the_earlier_learning(conn) -> None:
    old = _correction(conn, "Merge with squash")
    new = _correction(conn, "Merge with the method each repository uses", replaces=old)

    assert memory_items.get(conn, old)["status"] == "superseded"
    assert memory_items.get(conn, old)["retired_reason"] == f"replaced by learning #{new}"
    assert memory_items.get(conn, new)["supersedes_id"] == old
    assert [i["id"] for i in memory_items.list_items(conn, "learning")] == [new]
    assert "Merge with squash" not in memory_items.session_context(conn)
    with pytest.raises(memory_items.MemoryItemError, match="superseded"):
        _correction(conn, "again", replaces=old)


def test_promote_and_retire_stop_a_learning_loading(conn) -> None:
    promoted = _correction(conn, "Workers own how to verify")
    retired = _correction(conn, "Batch reviews on Fridays")

    with pytest.raises(memory_items.MemoryItemError, match="URL"):
        memory_items.promote_learning(conn, promoted, ref="soon")
    memory_items.promote_learning(
        conn, promoted, ref="https://example.com/acmecorp/middle-manager/pull/1"
    )
    memory_items.retire_learning(conn, retired, reason="the team stopped doing it")

    row = memory_items.get(conn, promoted)
    assert (row["status"], row["promoted_ref"]) == (
        "promoted",
        "https://example.com/acmecorp/middle-manager/pull/1",
    )
    assert memory_items.list_items(conn, "learning") == []
    assert memory_items.session_context(conn) == ""
    archived = {i["id"]: i["status"] for i in memory_items.archive(conn)}
    assert archived == {promoted: "promoted", retired: "retired"}


# --------------------------------------------------------------------------- #
# Loading by scope
# --------------------------------------------------------------------------- #


def test_installation_learnings_load_at_session_start_and_others_do_not(conn) -> None:
    _correction(conn, "Say it in plain words")
    _problem(conn, "Run the migration check before review")
    _correction(conn, "Triage bugs first", scope="workflow:triage")
    memory_items.add_note(conn, "check the queue", until="manual")

    context = hooks.session_start_context(conn) or ""
    assert "Say it in plain words" in context
    assert '"no jargon please"' in context
    assert "Run the migration check" not in context
    assert "Triage bugs first" not in context
    assert "check the queue" in context  # notes ride along, in their own section


def test_session_learnings_are_bounded_separately_from_notes(conn) -> None:
    for i in range(memory_items.SESSION_LEARNING_LIMIT + 2):
        _correction(conn, f"rule {i} " + "y" * 400)
    memory_items.add_note(conn, "one note", until="manual")
    context = memory_items.session_context(conn)
    learnings, notes = context.split("\n\n")
    lines = learnings.splitlines()
    assert len(lines) == 1 + memory_items.SESSION_LEARNING_LIMIT + 1
    assert lines[-1] == "- and 2 more (`mm learn list`)"
    assert all(len(line) <= memory_items.ITEM_CHARS + 10 for line in lines[1:])
    assert "one note" in notes


def test_repo_learnings_go_into_that_repositorys_worker_preamble_only(conn) -> None:
    store.add_repo(
        conn,
        name="gadgets",
        origin="https://example.com/acmecorp/gadgets.git",
        local_path="/nowhere/gadgets",
        default_branch="main",
        base_sha="abc123",
    )
    for i in range(memory_items.WORKER_LEARNING_LIMIT + 1):
        _problem(conn, f"widgets rule {i}")
    _correction(conn, "Say it in plain words")

    preamble = memory.worker_context("widgets", task_id=3)
    assert "Learnings for this repository" in preamble
    assert "widgets rule 12" in preamble  # the newest first
    assert "widgets rule 0" not in preamble
    assert "- and 1 more (`mm learn list --scope repo:widgets`)" in preamble
    assert "Say it in plain words" not in preamble

    other = memory.worker_context("gadgets", task_id=4)
    assert "Learnings for this repository" not in other


def test_a_preamble_built_before_any_state_exists_creates_none(mm_home) -> None:
    preamble = memory.worker_context("widgets", task_id=1)
    assert "Learnings for this repository" not in preamble
    assert not (mm_home / "state.db").exists()


def test_the_pickup_prompt_points_at_learnings_and_notes(conn) -> None:
    prompt = handoff.build_handoff(conn)["prompt"]
    assert "mm learn list" in prompt and "mm note list" in prompt
    assert "preferences.md" not in prompt


# --------------------------------------------------------------------------- #
# Performance review
# --------------------------------------------------------------------------- #


def test_the_review_evidence_lists_active_learnings_as_promotion_candidates(conn) -> None:
    keep = _correction(conn, "Say it in plain words")
    gone = _problem(conn, "An old rule")
    memory_items.retire_learning(conn, gone, reason="obsolete")

    evidence = assessments.collect_evidence(conn)["learnings"]
    assert evidence["active"] == 1
    assert [i["id"] for i in evidence["items"]] == [keep]
    assert "every installation" in evidence["question"]
    assert "mm learn promote" in evidence["question"]

    cycle = assessments.ensure_due(conn, force=True)
    assert "would help every installation" in assessments.assessment_prompt(cycle)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_learn_cli_round_trip(conn, capsys) -> None:
    assert (
        main(
            [
                "learn",
                "add",
                "Plain words",
                "--scope",
                "installation",
                "--source",
                "correction",
                "--why",
                "asked twice",
            ]
        )
        == 1
    )
    assert "--quote" in capsys.readouterr().err

    assert (
        main(
            [
                "learn",
                "add",
                "Check migrations",
                "--scope",
                "repo:widgets",
                "--source",
                "problem",
                "--why",
                "a gate failed",
                "--evidence",
                "task 4",
                "--evidence",
                "abc1234",
            ]
        )
        == 0
    )
    assert "learning #1 added (repo:widgets)" in capsys.readouterr().out
    assert (
        main(
            [
                "learn",
                "add",
                "Check migrations and seeds",
                "--scope",
                "repo:widgets",
                "--source",
                "problem",
                "--why",
                "seeds broke too",
                "--evidence",
                "task 5",
                "--replaces",
                "1",
            ]
        )
        == 0
    )
    assert "#1 superseded" in capsys.readouterr().out

    assert main(["learn", "list", "--scope", "repo:widgets", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(i["id"], i["supersedes_id"]) for i in listed] == [(2, 1)]

    assert main(["learn", "list", "--scope", "workflow:triage"]) == 0
    assert "do not load automatically yet" in capsys.readouterr().out

    assert main(["learn", "promote", "2", "--ref", "https://example.com/acmecorp/mm/issues/3"]) == 0
    capsys.readouterr()
    assert main(["learn", "retire", "2", "--reason", "x"]) == 1
    assert "already promoted" in capsys.readouterr().err
    assert main(["learn", "list", "--all"]) == 0
    out = capsys.readouterr().out
    assert "[superseded: replaced by learning #2]" in out and "[promoted:" in out


def test_under_the_session_budget_learnings_are_trimmed_before_notes(conn, monkeypatch) -> None:
    monkeypatch.setattr(handoff, "SESSION_CONTEXT_BUDGET", 1_500)
    for i in range(memory_items.SESSION_LEARNING_LIMIT):
        _correction(conn, f"rule {i} " + "y" * 200)
    memory_items.add_note(conn, "resume the widget review", until="once")

    context = hooks.session_start_context(conn) or ""
    assert len(context) <= 1_500
    assert "resume the widget review" in context
    assert "learnings" in context.splitlines()[-1]  # the line naming what was left out
