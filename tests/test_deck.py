"""Hermetic tests for the deck: cards waiting on the user, their answers, and the page."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import assessments, board, decisions, deck, deck_page
from middle_manager.cli import main
from middle_manager.state import init_db, store


def _opts(*specs: str) -> list[deck.Option]:
    return [deck.parse_option(s) for s in specs]


def _add(conn, key="limit", title="How many saved searches per user?", **kw):
    kw.setdefault("options", _opts("none|No limit|As today", "fifty|Fifty|Plenty"))
    kw.setdefault("recommend", "fifty")
    return deck.add_card(conn, key=key, title=title, **kw)


def _task(conn, status="in_progress") -> int:
    repo_id = store.add_repo(
        conn, name="web-app", origin="/o", local_path="/l", default_branch="main", base_sha="a"
    )
    run_id = store.create_run(conn, "saved searches")
    task_id = store.add_task(conn, run_id=run_id, title="build", repo_id=repo_id)
    store.set_task_status(conn, task_id, status)
    return task_id


def _age(conn, key: str, days: int) -> None:
    when = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    conn.execute("UPDATE cards SET created_at = ? WHERE key = ?", (when, key))
    conn.commit()


# --------------------------------------------------------------------------- store


def test_add_revise_refuse_and_withdraw(mm_home) -> None:
    conn = init_db()
    card, revised = _add(conn, body="<p>first</p>", as_built="none", asked="can we cap them?")
    assert not revised and card.revision == 1
    assert [o.recommended for o in card.options] == [False, True]
    assert [o.as_built for o in card.options] == [True, False]

    card, revised = _add(conn, title="Cap saved searches per user?", body="<p>second</p>")
    assert revised and card.revision == 2 and card.title == "Cap saved searches per user?"
    row = conn.execute("SELECT body, prior_body FROM cards WHERE key = 'limit'").fetchone()
    assert (row["body"], row["prior_body"]) == ("<p>second</p>", "<p>first</p>")
    assert [c.key for c in deck.open_cards(conn)] == ["limit"]

    deck.answer(conn, "limit", action="answer", value="fifty")
    with pytest.raises(deck.CardError, match="already answered"):
        _add(conn)

    _add(conn, key="other")
    deck.withdraw(conn, "other")
    assert deck.open_cards(conn) == []
    with pytest.raises(deck.CardError, match="already answered"):
        deck.withdraw(conn, "limit")


def test_add_validates_options_and_reserved_keys(mm_home) -> None:
    conn = init_db()
    with pytest.raises(deck.CardError, match="2-4 options"):
        _add(conn, options=_opts("a|A"), recommend="a")
    with pytest.raises(deck.CardError, match="not one of the options"):
        _add(conn, recommend="nope")
    with pytest.raises(deck.CardError, match="derived from state"):
        _add(conn, key="todo:3")
    with pytest.raises(deck.CardError, match="short word"):
        deck.parse_option("two words|Label")
    with pytest.raises(deck.CardError, match="task 99"):
        _add(conn, task_id=99)


# --------------------------------------------------------------------------- derived


def test_todos_blocked_on_the_user_become_cards(mm_home) -> None:
    conn = init_db()
    mine = board.add("Pick the launch date", blocked_on="user:launch date", conn=conn)
    board.add("Wait for CI", blocked_on="review", conn=conn)
    board.add("Write the docs", conn=conn)
    cards = deck.open_cards(conn)
    assert [c.key for c in cards] == [f"todo:{mine}"]
    assert cards[0].kind == "todo" and cards[0].options == []

    card, outcome, nxt = deck.answer(conn, f"todo:{mine}", action="written", written="March 3")
    assert f"mm todo unblock {mine}" in nxt and "March 3" in nxt
    assert deck.open_cards(conn) == []

    # The todo changes after the answer: it is a fresh call again.
    conn.execute(
        "UPDATE todos SET updated_at = ? WHERE id = ?",
        ((datetime.now(UTC) + timedelta(seconds=5)).isoformat(), mine),
    )
    conn.commit()
    assert [c.key for c in deck.open_cards(conn)] == [f"todo:{mine}"]


def test_an_assessment_awaiting_alignment_is_a_card(mm_home) -> None:
    conn = init_db()
    cycle = assessments.ensure_due(conn, force=True)
    assessments.complete(
        cycle["id"],
        summary="Reviews were slow.",
        strengths=["Briefs were clear"],
        weaknesses=["Reviews took two days"],
        actions=[
            {
                "description": "Review within a day",
                "observation": "o",
                "likely_cause": "c",
                "baseline": "2 days",
                "target": "1 day",
                "measurement": "m",
            }
        ],
        conn=conn,
    )
    [card] = deck.open_cards(conn)
    assert card.key == f"assessment:{cycle['id']}"
    assert [o.value for o in card.options] == ["approved", "revised", "dismissed"]
    assert card.options[0].recommended
    body = deck.kind_of(card).body_html(card)
    assert "Review within a day" in body and "Reviews took two days" in body

    _, _, nxt = deck.answer(conn, card.key, action="answer", value="approved", note="go")
    assert f"mm assessment align {cycle['id']} --decision approved --notes go" in nxt


def test_order_puts_running_work_first_and_put_aside_last(mm_home) -> None:
    conn = init_db()
    running = _task(conn, "in_progress")
    _add(conn, key="oldest")
    _add(conn, key="aside")
    _add(conn, key="middle")
    _add(conn, key="blocking", task_id=running)
    for key, days in (("oldest", 5), ("aside", 6), ("middle", 3), ("blocking", 1)):
        _age(conn, key, days)
    deck.answer(conn, "aside", action="put_aside")

    cards = deck.open_cards(conn)
    assert [c.key for c in cards] == ["blocking", "oldest", "middle", "aside"]
    assert cards[0].blocks_worker and cards[0].repo == "web-app"
    assert cards[-1].status == "put_aside"
    assert deck.waiting_count(conn) == 3


# --------------------------------------------------------------------------- CLI


def test_cli_answer_records_a_durable_decision(mm_home, capsys, tmp_path) -> None:
    body = tmp_path / "body.html"
    body.write_text("<p>Context</p>")
    assert (
        main(
            [
                "card",
                "add",
                "--key",
                "limit",
                "--title",
                "Cap saved searches per user?",
                "--body-file",
                str(body),
                "--option",
                "none|No limit|As today",
                "--option",
                "fifty|Fifty|Plenty",
                "--recommend",
                "fifty",
                "--as-built",
                "none",
            ]
        )  # fmt: skip
        == 0
    )
    out = capsys.readouterr().out
    assert "card limit added" in out and str(deck_page.deck_path()) in out
    assert deck_page.deck_path().exists()

    assert main(["deck", "list"]) == 0
    assert "limit [Decision] Cap saved searches per user?" in capsys.readouterr().out

    assert main(["deck", "answer", "limit", "--answer", "fifty", "--note", "revisit later"]) == 0
    out = capsys.readouterr().out
    assert "decision #" in out and "next: Go ahead with “Fifty”" in out

    conn = init_db()
    found = decisions.find_matching(conn, "Cap saved searches per user?")
    assert found is not None and found.answer == "Fifty (fifty)"
    row = conn.execute("SELECT * FROM cards WHERE key = 'limit'").fetchone()
    assert (row["status"], row["answer"], row["note"]) == ("answered", "fifty", "revisit later")
    assert row["decision_id"] == found.id

    assert main(["deck", "answer", "limit", "--decline"]) == 1
    assert "already answered" in capsys.readouterr().err


def test_cli_decline_and_put_aside(mm_home, capsys) -> None:
    conn = init_db()
    _add(conn, key="a")
    _add(conn, key="b", title="Another question?")
    assert main(["deck", "answer", "a", "--decline"]) == 0
    assert "declined" in capsys.readouterr().out
    assert main(["deck", "answer", "b", "--put-aside"]) == 0
    assert main(["deck", "list"]) == 0
    assert "b [Decision] Another question? (put aside" in capsys.readouterr().out
    assert decisions.find_matching(conn, "Another question?") is None


def test_status_names_the_deck_only_when_cards_wait(mm_home, capsys) -> None:
    assert main(["status"]) == 0
    assert "deck:" not in capsys.readouterr().out
    _add(init_db())
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "deck:    1 card(s) wait on you" in out and str(deck_page.deck_path()) in out


# --------------------------------------------------------------------------- page


def test_page_one_form_per_card_with_the_recommendation_preselected(mm_home) -> None:
    conn = init_db()
    _add(conn, key="limit", as_built="none", asked="can we <cap> them?")
    _add(
        conn,
        key="retry",
        title="Retry failed exports?",
        options=_opts("yes|Yes|Three times", "no|No|Fail fast", "ask|Ask each time"),
        recommend="no",
    )
    board.add("Pick <b>the</b> launch date & time", blocked_on="user", conn=conn)
    page = deck_page.render(deck.open_cards(conn))

    assert page.count("<form") == 3
    for key in ("limit", "retry", "todo:1"):
        assert f'data-key="{key}"' in page
    # The queued prompt is built from these: the card key, its title, the option label.
    assert 'data-title="Retry failed exports?"' in page and 'data-label="Fifty"' in page
    assert "Deck card " in page and "Record it with: " in page
    assert "queueKey: key" in page and "window.lavish.queuePrompt" in page
    checked = re.findall(r'<input type="radio"[^>]*value="([^"]+)"[^>]*checked>', page)
    assert checked == ["fifty", "no"]  # a todo card has no options, so no radio
    assert page.count("data-written-only>") == 1
    assert page.count("Recommended</span>") == 2
    assert page.count("As built today") == 1
    assert "You asked:</strong> can we &lt;cap&gt; them?" in page
    assert "Pick &lt;b&gt;the&lt;/b&gt; launch date &amp; time" in page
    assert "<b>the</b>" not in page
    assert "1 of 3" in page and "Something else" in page and "Note (optional)" in page
    assert "Send answer" in page and "Put aside" in page and "Decline" in page
    assert "<script src" not in page
    assert not re.search(r"https?://", page)
    assert "mm deck answer" in page  # the fallback without Lavish


def test_page_empty_state(mm_home) -> None:
    page = deck_page.render([])
    assert "Nothing waits on you" in page
    assert "<form" not in page
    assert "<script src" not in page and not re.search(r"https?://", page)


def test_page_inlines_the_installation_style(mm_home) -> None:
    (mm_home / "review-surfaces").mkdir(parents=True)
    (mm_home / "review-surfaces" / "style.css").write_text(":root { --deck-test: 1; }")
    page = deck_page.render([])
    assert "--ads-color-text" in page and "--deck-test: 1" in page


# --------------------------------------------------------------------------- review fixes


def test_an_unregistered_repo_says_how_to_register_it_or_to_leave_it_out(mm_home) -> None:
    conn = init_db()
    with pytest.raises(deck.CardError) as caught:
        deck.add_card(
            conn,
            key="k",
            title="Which?",
            options=[deck.parse_option("a|A"), deck.parse_option("b|B")],
            recommend="a",
            repo="not-here",
        )
    message = str(caught.value)
    assert "`mm repo add <path-or-url>`" in message and "leave out --repo" in message


@pytest.mark.parametrize(
    ("text", "title"),
    [
        ("Cap saved searches?", "Cap saved searches?"),
        ("Fold the decisions into the next plan: " + "word " * 40, None),
        ("GATE: run the deploy of service.yml (with the flags set, " + "word " * 40, None),
        ("word " * 60, None),
    ],
)
def test_a_heading_is_the_first_clause_and_never_long(text, title) -> None:
    out = deck.heading(text)
    assert out == (title or out) and len(out) <= deck.TITLE_MAX + 1
    assert out.endswith("…") or text.startswith(out)
    if text.startswith("Fold"):
        assert out == "Fold the decisions into the next plan"
    if text.startswith("GATE"):
        assert out == "GATE: run the deploy of service.yml"
