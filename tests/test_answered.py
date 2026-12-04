"""The Answered view of Waiting on you: what the user said, and whether the manager picked it up."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import cli, deck
from middle_manager.command_center import (
    answered,
    changes,
    deck_drafts,
    maps,
    server,
    wake,
    web,
)
from middle_manager.state import init_db, store
from test_changes import _page_cursor, _poll
from test_command_center import HOSTILE, TOKEN, _card, _get, _post
from test_maps import _decision_node, _spec


@pytest.fixture
def conn(mm_home):
    c = init_db()
    store.add_repo(
        c, name="web-app", origin="/o", local_path="/l", default_branch="main", base_sha="0" * 40
    )
    return c


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


def _answer(app, key="limit", **data):
    data = {"key": key, "action": "answer", "value": "fifty", **data}
    response = _post(app, "/api/deck/answer", data)
    assert response.status == 200, response.body
    return json.loads(response.body)["request"]


def _item(body: str, key: str) -> str:
    start = body.index(f'id="answered-{key}"')
    return body[start : body.index("</li>", start)]


# --------------------------------------------------------------------------- the view


def test_each_pickup_state_shows_what_the_manager_did(app, conn, capsys) -> None:
    _card(conn)
    request_id = _answer(app, note="Keep it per site")
    item = _item(_get(app, "/answered").body, "limit")
    assert "Cap saved searches?" in item
    assert "You picked" in item and "<strong>Fifty</strong>" in item and ">fifty<" not in item
    assert "Your note" in item and "Keep it per site" in item
    assert 'data-pickup="waiting"' in item and "Waiting for the manager to pick it up" in item

    assert cli.main(["app", "pending"]) == 0
    item = _item(_get(app, "/answered").body, "limit")
    assert 'data-pickup="seen"' in item and "Seen by the manager at" in item

    note = "Revised the units plan: enablement stays per site"
    assert cli.main(["app", "ack", str(request_id), "--note", note]) == 0
    assert f"the user sees: {note}" in capsys.readouterr().out
    item = _item(_get(app, "/answered").body, "limit")
    assert 'data-pickup="handled"' in item and "Handled at" in item and note in item


def test_an_ack_without_a_note_still_counts_and_says_so(app, conn, capsys) -> None:
    _card(conn)
    request_id = _answer(app)
    assert cli.main(["app", "ack", str(request_id), "--note", "   "]) == 0
    assert "no --note" in capsys.readouterr().out
    row = conn.execute("SELECT * FROM app_requests WHERE id = ?", (request_id,)).fetchone()
    assert row["handled_note"] is None and row["seen_at"] is not None
    item = _item(_get(app, "/answered").body, "limit")
    assert "The manager didn't say what it did" in item


def test_written_declined_and_put_aside_answers_show_newest_first(app, conn) -> None:
    _card(conn, "a", "First question")
    _card(conn, "b", "Second question")
    _card(conn, "c", "Third question")
    _answer(app, "a", action="written", written="Only for admins", value="")
    _post(app, "/api/deck/answer", {"key": "b", "action": "decline"})
    _post(app, "/api/deck/answer", {"key": "c", "action": "put_aside"})
    stamps = {"a": "2026-12-01T10:00:00+00:00", "b": "2026-12-01T11:00:00+00:00"}
    for key, at in stamps.items():
        conn.execute("UPDATE cards SET answered_at = ? WHERE key = ?", (at, key))
    conn.execute("UPDATE cards SET updated_at = '2026-12-01T12:00:00+00:00' WHERE key = 'c'")
    conn.commit()
    body = _get(app, "/answered").body
    assert body.index("Third question") < body.index("Second question") < body.index("First")
    assert "Your words" in _item(body, "a") and "“Only for admins”" in _item(body, "a")
    assert "Declined" in _item(body, "b") and "You picked" not in _item(body, "b")
    assert "Put aside" in _item(body, "c")
    # The put-aside card is still on the deck, and the tabs count both views.
    deck_body = _get(app, "/").body
    assert "Waiting (0)" in deck_body and "Answered (3)" in deck_body
    assert 'data-tab="waiting" aria-current=page' in deck_body


def test_hostile_text_is_escaped_everywhere(app, conn, capsys) -> None:
    _card(conn, "h", HOSTILE)
    request_id = _answer(app, "h", action="written", written=HOSTILE, note=HOSTILE, value="")
    assert cli.main(["app", "ack", str(request_id), "--note", HOSTILE]) == 0
    body = _get(app, "/answered").body
    assert HOSTILE not in body and body.count("&lt;script&gt;alert") >= 4
    body = _get(app, "/answered?q=" + "%3Cscript%3E").body
    assert HOSTILE not in body and 'id="answered-h"' in body


def test_search_and_filters_narrow_the_list(app, conn, capsys) -> None:
    _card(conn, "a", "Cap saved searches?")
    _card(conn, "b", "Rename the button?")
    first = _answer(app, "a", note="per site")
    _answer(app, "b", value="none")
    cli.main(["app", "ack", str(first), "--note", "Revised the plan"])
    body = _get(app, "/answered?q=revised").body
    assert 'id="answered-a"' in body and 'id="answered-b"' not in body
    body = _get(app, "/answered?pickup=waiting").body
    assert 'id="answered-b"' in body and 'id="answered-a"' not in body
    body = _get(app, "/answered?status=declined").body
    assert "No answer matches" in body and 'href="/answered"' in body
    body = _get(app, "/answered?status=nonsense&pickup=nonsense").body
    assert 'id="answered-a"' in body and 'id="answered-b"' in body


def test_the_empty_state(app) -> None:
    assert "You haven't answered a card yet" in _get(app, "/answered").body


def test_each_card_links_back_to_where_it_came_from(app, conn, tmp_path) -> None:
    from middle_manager import plan_parts
    from test_merge_card import _delivered
    from test_plan_parts import _sample, _write

    spec = _spec()
    spec["nodes"].append(_decision_node())
    maps.add(conn, spec)
    plan_parts.add_plan(
        conn, key="p", title="Add saved searches", file=_write(tmp_path, _sample(tmp_path))
    )
    _delivered(conn, tmp_path)
    _card(conn)
    for key, value in (("map:launch:rollout", "ramp"), ("plan:p", "approve"), ("limit", "none")):
        _answer(app, key, value=value)
    _post(app, "/api/deck/answer", {"key": "merge:1", "action": "decline"})
    body = _get(app, "/answered").body
    rollout = _item(body, "map:launch:rollout")
    assert f'href="{maps.node_url("launch", "rollout")}"' in rollout
    assert "Map: The launch waits on one check · Rollout" in rollout
    assert "<strong>Ramp</strong>" in rollout
    assert "Plan: Add saved searches" in _item(body, "plan:p")
    assert 'href="/history/task/1"' in _item(body, "merge:1")
    assert "A card from the manager" in _item(body, "limit")


def test_an_answer_given_through_the_cli_has_nothing_to_pick_up(app, conn) -> None:
    _card(conn)
    deck.answer(conn, "limit", action="answer", value="fifty")
    assert 'data-pickup="direct"' in _item(_get(app, "/answered").body, "limit")


# --------------------------------------------------------------------------- the pickup line


def test_the_pickup_line_says_when_answers_are_read(app, conn) -> None:
    body = _get(app, "/").body
    assert 'data-pickup-line="never"' in body and "hasn't checked in yet" in body
    wake.set_meta(conn, wake.MANAGER_SEEN, (datetime.now(UTC) - timedelta(minutes=3)).isoformat())
    for path in ("/", "/answered"):
        body = _get(app, path).body
        assert 'data-pickup-line="ok"' in body, path
        assert "Answers are picked up when the manager next checks in." in body
        assert "Last check-in: 3 min ago." in body
        assert "Checks run about every 10 minutes while a session is open." in body
    wake.set_meta(conn, wake.MANAGER_SEEN, (datetime.now(UTC) - timedelta(minutes=45)).isoformat())
    body = _get(app, "/").body
    assert 'data-pickup-line="stale"' in body and "Last check-in: 45 min ago" in body
    assert "Open Claude Code or Codex in the" in body
    assert "Checks run about every" not in body


# --------------------------------------------------------------------------- the toast and the feed


def test_the_toast_after_answering_links_to_the_answer() -> None:
    script = deck_drafts.deck_script(answered.anchor_href(""), answered.PATH)
    assert "See what you answered" in script
    assert "'/answered#answered-' +" in script
    assert answered.anchor_href("map:a:b") == "/answered#answered-map:a:b"
    # The frame renders the link only to a page in this app, as text it builds itself.
    assert "f.link.href.charAt(0) === '/'" in web._FRAME_SCRIPT
    assert "a.textContent = f.link.label" in web._FRAME_SCRIPT


def test_the_feed_reports_a_handled_answer_with_its_note(app, conn) -> None:
    _card(conn)
    request_id = _answer(app)
    cursor = _page_cursor(app, "/answered")
    assert _poll(app, cursor)["items"] == []
    wake.handle(conn, request_id, "Revised the plan")
    data = _poll(app, cursor)
    assert data["kinds"] == {"handled": 1}
    (item,) = data["items"]
    assert item["title"] == "Answer handled: Cap saved searches? — Revised the plan"
    assert item["link"] == "/answered?card=limit#answered-limit"
    assert _poll(app, data["cursor"])["items"] == []
    assert "handled: ['answer handled', 'answers handled']" in web._NOTIFY_SCRIPT
    assert changes.decode(data["cursor"]) is not None
