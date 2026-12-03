"""What a question carries beyond its choices, and what is new since the last visit."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from middle_manager import cli, deck
from middle_manager.command_center import home, wake
from middle_manager.state import db, store
from test_command_center import HOSTILE, _get, app, conn  # noqa: F401 - the fixtures

ADD = ["card", "add", "--key", "guides", "--title", "Require a sign-in?", "--recommend", "yes"]
ADD += ["--option", "yes|Yes|Two apps change", "--option", "no|No|Nothing changes"]


def _add(*extra: str) -> int:
    return cli.main([*ADD, *extra])


def test_a_card_says_why_what_waits_and_what_it_rests_on(app, conn, capsys) -> None:  # noqa: F811
    assert (
        _add(
            "--why-now",
            "Open to anyone today",
            "--holds-up",
            "A change to two apps",
            "--after",
            "I plan both",
            "--evidence",
            "verified|The pages ask for no sign-in|https://forge.example.com/acmecorp/web-app",
            "--evidence",
            "unchecked|Whether anyone uses them",
            "--undo",
            "yes=easy",
            "--undo",
            "no=hard",
        )
        == 0
    )
    card = deck.find(conn, "guides")
    assert card.details.evidence[0].at and not card.details.evidence[1].at
    body = _get(app, "/").body
    page, side = body.split('data-side="right"', 1)
    assert "Open to anyone today" in page, "the reason is in the list"
    for text in ("Waiting on this", "A change to two apps", "After you answer", "I plan both"):
        assert text in side
    assert 'data-evidence="verified"><span>Verified</span>' in side
    assert 'data-evidence="unchecked"><span>Not checked</span>' in side
    assert 'href="https://forge.example.com/acmecorp/web-app"' in side
    assert "Easy to undo" in side and "deck-undo--hard" in side


def test_a_question_marked_first_leads_the_list(app, conn, capsys) -> None:  # noqa: F811
    deck.add_card(
        conn,
        key="older",
        title="Older?",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
    )
    assert _add("--first") == 0
    body = _get(app, "/").body
    assert body.index(">Decide first<") < body.index('data-card-row="guides"')
    assert body.index('data-card-row="guides"') < body.index('data-card-row="older"')


def test_a_revision_replaces_what_the_question_rested_on(conn, capsys) -> None:  # noqa: F811
    _add("--why-now", "Soon", "--first")
    _add()
    assert deck.find(conn, "guides").details == deck.Details()


@pytest.mark.parametrize(
    "extra",
    [
        ("--evidence", "sure|It is fine"),
        ("--evidence", "verified|Fine|http://forge.example.com"),
        ("--evidence", "verified|Fine|javascript:alert(1)"),
        ("--undo", "yes=maybe"),
        ("--undo", "other=easy"),
        ("--why-now", "x" * 41),
    ],
)
def test_details_that_do_not_read_are_refused(conn, capsys, extra) -> None:  # noqa: F811
    assert _add(*extra) == 1
    assert deck.find(conn, "guides") is None


def test_details_are_escaped_and_bad_stored_ones_are_dropped(app, conn) -> None:  # noqa: F811
    evidence = (deck.Evidence("verified", HOSTILE, "javascript:alert(1)"),)
    deck.add_card(
        conn,
        key="k",
        title="Title?",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
        details=deck.Details(holds_up=HOSTILE, after=HOSTILE, evidence=evidence),
    )
    body = _get(app, "/").body
    assert HOSTILE not in body and "javascript:alert" not in body
    for raw in (None, "", "nonsense", "[]", '{"evidence": [1, {"kind": "sure", "text": "x"}]}'):
        assert deck.details_from(raw) == deck.Details()
    assert deck.details_from(json.dumps({"first": "yes"})).first is False


def test_an_older_database_gains_the_column_and_keeps_its_cards(conn) -> None:  # noqa: F811
    deck.add_card(
        conn,
        key="k",
        title="Title?",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
    )
    conn.execute("ALTER TABLE cards DROP COLUMN details")
    conn.execute("PRAGMA user_version = 29")
    conn.commit()
    migrated = db.init_db()
    assert db.schema_version(migrated) == db.SCHEMA_VERSION
    assert deck.find(migrated, "k").details == deck.Details()


def test_a_visit_ends_after_a_while_and_says_what_changed_since(conn) -> None:  # noqa: F811
    start = wake.parse_time(wake.now_iso()) - timedelta(days=1)
    assert home.since_html(conn, start) == "", "a first visit has nothing to compare with"
    soon = start + timedelta(minutes=5)
    assert home.since_html(conn, soon) == "", "a reload is the same visit"
    run_id = store.create_run(conn, "Ship it")
    repo_id = store.get_repo(conn, "web-app")["id"]
    task_id = store.add_task(conn, run_id=run_id, title="Ship it", repo_id=repo_id)
    store.append_event(conn, kind="delivered", payload={}, run_id=run_id, task_id=task_id)
    later = start + timedelta(days=1, minutes=1)
    assert "1 task finished" in home.since_html(conn, later)
    assert "1 task finished" in home.since_html(conn, later + timedelta(minutes=2))
    assert "nothing new" in home.since_html(conn, later + timedelta(hours=2))
