"""The deck's pull requests are looked up on the forge, so a finished one leaves the deck."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import deck, merge_card, pr_check
from middle_manager.command_center import home, wake
from middle_manager.state import db, store
from test_command_center import _get, app, conn  # noqa: F401 - the fixtures

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
URL = "https://forge.example.com/acmecorp/web-app/pull/3"


def _delivered(conn, title: str = "Saved searches") -> int:  # noqa: F811
    run_id = store.create_run(conn, title)
    repo_id = store.get_repo(conn, "web-app")["id"]
    task_id = store.add_task(conn, run_id=run_id, title=title, repo_id=repo_id)
    store.update_task_fields(conn, task_id, branch=f"mm/task-{task_id}")
    store.set_task_status(conn, task_id, "delivered")
    store.append_event(
        conn, kind="delivered", payload={"pr_url": URL}, run_id=run_id, task_id=task_id
    )
    return task_id


def _says(**entry):
    return lambda branch, cwd: {"known": True, "pr": 3, "ci": "pass", **entry}


def _merge_keys(conn) -> list[str]:  # noqa: F811
    return [c.key for c in deck.open_cards(conn) if c.kind == "merge"]


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_pull_request_that_is_over_leaves_the_deck(conn, state) -> None:  # noqa: F811
    task_id = _delivered(conn)
    assert _merge_keys(conn) == [f"merge:{task_id}"]
    assert pr_check.check(conn, lookup=_says(state=state), now=NOW) == 1
    assert _merge_keys(conn) == []


def test_a_closed_one_is_not_counted_as_shipped(conn) -> None:  # noqa: F811
    _delivered(conn)
    pr_check.check(conn, lookup=_says(state="CLOSED"), now=NOW)
    lanes = home.plan_lanes(conn)
    assert lanes["Ship"] == [] and lanes["Verify"] == []


def test_an_open_one_stays_and_says_when_it_was_last_checked(conn) -> None:  # noqa: F811
    _delivered(conn)
    card = next(c for c in deck.open_cards(conn) if c.kind == "merge")
    assert "not checked since it was delivered" in deck.kind_of(card).body_html(card)
    pr_check.check(conn, lookup=_says(state="OPEN"), now=NOW)
    card = next(c for c in deck.open_cards(conn) if c.kind == "merge")
    assert "last checked 2026-12-03 12:00 UTC" in deck.kind_of(card).body_html(card)


@pytest.mark.parametrize(
    "entry", [{"known": False, "pr": None}, {"known": True, "pr": None, "state": None}]
)
def test_a_forge_that_cannot_be_read_changes_nothing(conn, entry) -> None:  # noqa: F811
    task_id = _delivered(conn)
    assert pr_check.check(conn, lookup=lambda b, c: entry, now=NOW) == 0
    assert _merge_keys(conn) == [f"merge:{task_id}"]
    assert merge_card.observed(conn, task_id) == {}


def test_a_look_is_taken_at_most_once_in_a_while(conn) -> None:  # noqa: F811
    assert pr_check.due(conn, now=NOW)
    wake.set_meta(conn, pr_check.META, NOW.isoformat())
    assert not pr_check.due(conn, now=NOW + timedelta(seconds=pr_check.MAX_AGE - 1))
    assert pr_check.due(conn, now=NOW + timedelta(seconds=pr_check.MAX_AGE))


def test_the_background_look_runs_once_and_survives_a_broken_forge(conn, monkeypatch) -> None:  # noqa: F811
    assert pr_check.kick(db.connect) is None, "nothing to look up, nothing started"
    _delivered(conn)
    asked = []

    def broken(branch, cwd):
        asked.append(branch)
        raise RuntimeError("signed out")

    monkeypatch.setattr(pr_check, "check", lambda c: broken("b", None))
    thread = pr_check.kick(db.connect)
    thread.join(5)
    assert asked == ["b"] and not thread.is_alive()
    assert pr_check.kick(db.connect) is None, "too soon to look again"
    wake.set_meta(conn, pr_check.META, None)
    again = pr_check.kick(db.connect)
    assert again is not None, "a look that failed does not block the next one"
    again.join(5)


def test_only_opening_the_desk_looks(app) -> None:  # noqa: F811 - the fixture
    asked = []
    app.check_pulls = asked.append
    _get(app, "/history")
    assert asked == []
    _get(app, "/")
    assert asked == [app.connect]
