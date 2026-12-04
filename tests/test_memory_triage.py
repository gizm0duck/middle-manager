"""Hermetic tests for the one-time memory triage: classification, the document, applying."""

from __future__ import annotations

import json
from datetime import date

from middle_manager import deck, memory, memory_items, memory_triage
from middle_manager.cli import main
from middle_manager.memory_sweep import Facts
from middle_manager.state import init_db, store

TODAY = date(2026, 12, 3)

# An invented installation's preferences: the seeded template lines, durable rules
# with and without the user's words, timers, one-off approvals, dated handoffs and
# instructions for work that has ended.
PREFERENCES = (
    memory._PREFERENCES.split("## Communication")[0]
    + """\
## Communication
- How updates should read (tone, length, how much detail to surface).
- The user said: "no em dashes in anything you write for me".
- Speak in plain language and never use bare labels for the user (2026-09-12).

## Delivery & pull requests
- Opening pull requests after review is pre-approved, in perpetuity.
- Merging the search revamp is approved for today only (2026-09-23).
- Always merge stacked pull requests atomically; layer-by-layer merges broke CI
  twice because the base moved under them.
- Run a 10-minute audit of every open pull request.
- Check every in-flight worker every 5-10 min and relay state.

## Handoffs
- Handoff 2026-09-06: staging is at revision 323, two fixes in flight, next steps
  are QA scoring.

## Standing decisions
- Finish what is in flight, then stop: no new work until tasks 1 and 2 land.
- Hold the billing release until 2027-01-15 while the freeze lasts.
- Workers own how to verify; the manager describes the outcome.
- Pull requests merge with merge commits, never squash (Dana, 2026-09-16).
- Never stack on an empty parent: the child started from main and broke in
  https://github.com/acmecorp/web/pull/42 (2026-09-17).
"""
)


def _by_start(found):
    return {s.text.split(":")[0][:40]: s for s in found}


def _facts(states: dict[tuple[str, str], tuple[str, str]]) -> Facts:
    return Facts(work=lambda kind, ref: states.get((kind, ref), ("unknown", "")))


def test_triage_classifies_a_realistic_preferences_file() -> None:
    facts = _facts(
        {("task", "1"): ("over", "task 1 merged"), ("task", "2"): ("over", "task 2 merged")}
    )
    found = memory_triage.triage_suggestions(
        [("preferences.md", PREFERENCES)], facts=facts, today=TODAY
    )
    got = [(s.line, s.cls, s.rule) for s in found]
    assert got == [
        (9, "learning", "correction"),  # the user's own words
        (10, "ask", "unclassified"),  # a date, but nobody said it: the user's call
        (13, "ask", "unclassified"),  # a standing approval nobody is quoted on
        (14, "retire", "approval"),  # a one-off approval
        (15, "ask", "unclassified"),  # a problem, but no evidence is cited
        (17, "retire", "timer"),
        (18, "retire", "timer"),
        (21, "retire", "handoff"),
        (25, "retire", "work-over"),
        (26, "note", "dated"),
        (27, "ask", "unclassified"),  # a rule with no source: never a learning by default
        (28, "learning", "correction"),  # attributed to the user, with a date
        (29, "learning", "problem"),  # a problem with the pull request it broke
    ]
    by_line = {s.line: s for s in found}
    # A quote is only ever words the user said; without them, the learning names
    # where it was recorded.
    assert by_line[9].quote == "no em dashes in anything you write for me"
    assert by_line[28].quote == ""
    assert by_line[28].evidence == ["recorded in preferences.md line 28 (2026-09-16)"]
    assert by_line[29].evidence == [
        "pr https://github.com/acmecorp/web/pull/42",
        "recorded in preferences.md line 29 (2026-09-17)",
    ]
    assert all(not s.quote for s in found if s.cls != "learning")
    assert by_line[15].end == 16 and "layer-by-layer merges broke CI twice" in by_line[15].text
    assert by_line[17].routine and "routine" in by_line[17].reason
    assert by_line[25].reason == "it names work that is over: task 1 merged; task 2 merged"
    assert by_line[26].retire_when == "date:2027-01-15"
    # The seeded template text is never triaged.
    assert all("How updates should read" not in s.text for s in found)


def test_a_note_for_live_work_retires_with_that_work() -> None:
    facts = _facts({("task", "1"): ("over", "task 1 merged"), ("task", "2"): ("live", "")})
    [s] = memory_triage.triage_suggestions(
        [("preferences.md", "- Finish what is in flight, then stop until tasks 1 and 2 land.\n")],
        facts=facts,
        today=TODAY,
    )
    assert (s.cls, s.retire_when) == ("note", "task:2")


def test_scope_is_guessed_from_the_file_and_the_repositories_named() -> None:
    blocks = [
        (
            "repos/web-app/notes.md",
            "## Gotchas\n- Never run the e2e suite without the mock server.\n",
        ),
        ("relationships.md", "- billing-api must deploy before web-app reads the new field.\n"),
        ("preferences.md", "- Always squash merge in billing-api.\n"),
    ]
    found = memory_triage.triage_suggestions(blocks, repos=["web-app", "billing-api"], today=TODAY)
    assert [s.scope for s in found] == ["repo:web-app", "installation", "repo:billing-api"]


# --------------------------------------------------------------------------- wiring


def _install(mm_home) -> None:
    memory.ensure_memory_layout()
    memory.preferences_path().write_text(PREFERENCES, encoding="utf-8")


def test_triage_writes_the_document_and_one_card(mm_home, capsys) -> None:
    _install(mm_home)
    conn = init_db()
    store.add_todo(conn, "Run a 15-minute patrol of the deploy queue")
    store.add_todo(conn, "Ask about the logo colors")
    assert main(["memory", "triage"]) == 0
    out = capsys.readouterr().out
    assert "Retire now (" in out and "on the deck: memory-triage:apply" in out
    doc = conn.execute("SELECT * FROM docs WHERE key = 'memory-triage'").fetchone()
    assert doc["kind"] == "document" and doc["title"] == "Memory triage"
    page = json.loads(doc["sections"])[0]["body"]
    for heading in ("Lasting learnings", "Notes for work under way", "Retire now"):
        assert heading in page
    assert "to-do #1" in page
    [card] = [c for c in deck.open_cards(conn) if c.key == "memory-triage:apply"]
    assert card.option("apply").recommended
    # Running it again revises the same card; nothing else is created.
    assert main(["memory", "triage", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["card"] == "memory-triage:apply" and data["suggestions"]
    assert [c.key for c in deck.open_cards(conn)] == ["memory-triage:apply"]


def test_applying_moves_text_to_an_archive_and_never_deletes(mm_home) -> None:
    _install(mm_home)
    conn = init_db()
    timer = store.add_todo(conn, "Run a 15-minute patrol of the deploy queue")
    keep = store.add_todo(conn, "Ask about the logo colors")
    memory_triage.triage(conn, today=TODAY)
    _, _, next_step = deck.answer(conn, "memory-triage:apply", action="answer", value="apply")
    assert "Applied the memory triage" in next_step

    prefs = memory.preferences_path().read_text(encoding="utf-8")
    archive = memory.preferences_path().with_name("preferences.archive.md")
    kept = archive.read_text(encoding="utf-8")
    # Every triaged entry left the file, word for word into the archive, except
    # the ones that need the user's call: those stay exactly where they were.
    asks = ("Speak in plain", "Opening pull requests", "Always merge stacked", "Workers own")
    for line in PREFERENCES.splitlines():
        if not line.startswith("- ") or "How updates should read" in line:
            continue
        if line.startswith(tuple(f"- {a}" for a in asks)):
            assert line in prefs and line not in kept
        else:
            assert line not in prefs
            assert line in kept
    assert "  twice because the base moved under them." in prefs
    assert "Their original text is in preferences.archive.md." in prefs
    assert prefs.startswith("# Preferences (per-instance, all repos)\n\n> On ")
    # The template stays, and the files are all still there.
    assert "- How updates should read" in prefs
    assert {p.name for p in memory.memory_dir().iterdir()} >= {
        "preferences.md",
        "preferences.archive.md",
        "improvements.md",
    }
    learnings = memory_items.list_items(conn, "learning")
    notes = memory_items.list_items(conn, "note")
    assert len(learnings) == 3 and len(notes) == 2
    quoted = next(i for i in learnings if "em dashes" in i["text"])
    assert (quoted["source"], quoted["quote"]) == (
        "correction",
        "no em dashes in anything you write for me",
    )
    dated = next(i for i in notes if "billing release" in i["text"])
    assert dated["retire_when"] == "date:2027-01-15"
    # A to-do to retire is dropped, never deleted; the rest stay open.
    assert store.get_todo(conn, timer)["status"] == "dropped"
    assert store.get_todo(conn, keep)["status"] == "open"

    # A second pass finds nothing left to move, and the archive is not rewritten.
    before = kept
    result = memory_triage.apply(conn, today=TODAY)
    assert (result.learnings, result.notes, result.retired) == ([], [], 0)
    assert archive.read_text(encoding="utf-8") == before


def test_apply_suggested_from_the_cli_withdraws_the_card(mm_home, capsys) -> None:
    _install(mm_home)
    conn = init_db()
    memory_triage.triage(conn, today=TODAY)
    assert main(["memory", "triage", "--apply-suggested"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("applied: ") and "archive: preferences.archive.md" in out
    assert deck.open_cards(conn) == []


def test_repo_notes_and_review_history_are_never_triaged(mm_home) -> None:
    # A repository's notes.md is its reference sheet of facts and improvements.md is
    # the review history: triage reads neither and applying never touches them.
    memory.ensure_memory_layout()
    notes = memory.repo_notes_path("acme-web")
    notes.parent.mkdir(parents=True, exist_ok=True)
    sheet = "# acme-web\n\n- Never deploy on Fridays.\n- Run a 5-minute poll loop.\n"
    notes.write_text(sheet)
    history = memory.memory_dir() / "improvements.md"
    history.write_text("# Improvements\n\n- Run a 10-minute audit (2026-09-01).\n")
    conn = init_db()
    result = memory_triage.triage(conn, today=TODAY)
    assert result.suggestions == []
    memory_triage.apply(conn, today=TODAY)
    assert notes.read_text() == sheet and not notes.with_name("notes.archive.md").exists()
    assert "10-minute audit" in history.read_text()


def test_nothing_to_triage(mm_home) -> None:
    memory.ensure_memory_layout()
    conn = init_db()
    result = memory_triage.triage(conn, today=TODAY)
    assert result.suggestions == [] and result.card == "" and "nothing to triage" in result.note
    assert deck.open_cards(conn) == []


def test_an_old_untouched_todo_is_retired_unless_it_waits_on_the_user(mm_home) -> None:
    memory.ensure_memory_layout()
    conn = init_db()
    old = store.add_todo(conn, "Batch 3 is complete; watch the follow-ups")
    waiting = store.add_todo(conn, "Batch 4 needs your go before it starts", blocked_on="user")
    fresh = store.add_todo(conn, "Batch 5 is under way")
    conn.execute(
        "UPDATE todos SET created_at = '2026-09-01T00:00:00+00:00', "
        "updated_at = '2026-09-01T00:00:00+00:00' WHERE id IN (?, ?)",
        (old, waiting),
    )
    conn.commit()
    by_label = {s.label: s for s in memory_triage.suggestions(conn, today=TODAY)}
    assert by_label[f"todo:{old}"].cls == "retire"
    assert by_label[f"todo:{old}"].reason.startswith("an old to-do: untouched since 2026-09-01")
    assert by_label[f"todo:{waiting}"].cls != "retire"
    assert by_label[f"todo:{fresh}"].cls != "retire"
    result = memory_triage.apply(conn, today=TODAY)
    assert result.todos_dropped == [old]
    assert store.get_todo(conn, waiting)["status"] == "open"


def test_a_quote_after_a_name_in_parentheses_is_the_users_words() -> None:
    entry = memory_triage.Entry(
        "preferences.md", 3, 3, '2026-09-05 (Dana): "close out anything QA could not test".'
    )
    s = memory_triage.classify(entry, today=TODAY)
    assert (s.cls, s.quote) == ("learning", "close out anything QA could not test")


def test_a_quote_after_bold_attribution_is_the_users_words() -> None:
    entry = memory_triage.Entry(
        "preferences.md",
        3,
        3,
        '**Keep going (Dana, 2026-09-07):** "why did you stop, keep working"',
    )
    s = memory_triage.classify(entry, today=TODAY)
    assert (s.cls, s.quote) == ("learning", "why did you stop, keep working")


def test_todos_suggested_as_learnings_or_notes_are_recorded_when_applied(mm_home) -> None:
    """Review finding: the document promised them, but applying only handled retirements."""
    memory.ensure_memory_layout()
    conn = init_db()
    rule = store.add_todo(conn, 'The user said: "never squash merges" (2026-09-16).')
    dated = store.add_todo(conn, "Hold the billing release until 2027-01-15 while the freeze lasts")
    # Waiting on the user: triage never closes these, whatever their class.
    asks = store.add_todo(
        conn, 'The user said: "ask me before any release" (2026-09-20).', blocked_on="user"
    )
    done_work = store.add_todo(
        conn, "Run a 15-minute patrol of the deploy queue", blocked_on="user"
    )
    by_label = {s.label: s.cls for s in memory_triage.suggestions(conn, today=TODAY)}
    assert (by_label[f"todo:{rule}"], by_label[f"todo:{dated}"]) == ("learning", "note")
    assert (by_label[f"todo:{asks}"], by_label[f"todo:{done_work}"]) == ("learning", "retire")

    result = memory_triage.apply(conn, today=TODAY)

    assert sorted(result.todos_moved) == sorted([rule, dated])
    assert result.todos_dropped == []
    assert store.get_todo(conn, asks)["status"] == "open"
    assert store.get_todo(conn, done_work)["status"] == "open"
    # The lasting rule in the waiting to-do is still recorded.
    learnings = {i["quote"]: i for i in memory_items.list_items(conn, "learning")}
    assert set(learnings) == {"never squash merges", "ask me before any release"}
    learning = learnings["never squash merges"]
    [note] = memory_items.list_items(conn, "note")
    assert note["retire_when"] == "date:2027-01-15"
    assert (
        store.get_todo(conn, rule)["closed_reason"] == f"triage: became learning #{learning['id']}"
    )
    assert store.get_todo(conn, dated)["closed_reason"] == f"triage: became note #{note['id']}"
    assert "2 to-do(s) moved" in result.summary()

    # The waiting to-do stays open, so applying again must not record its learning twice.
    again = memory_triage.apply(conn, today=TODAY)
    assert again.learnings == []
    assert len(memory_items.list_items(conn, "learning")) == 2

    # Nor bring it back once the manager has replaced or retired it on purpose.
    from_todo = learnings["ask me before any release"]["id"]
    memory_items.add_learning(
        conn,
        "Ask the user before any release or deploy",
        scope="installation",
        source="correction",
        why="narrowed after review",
        quote="ask me before any release",
        replaces=from_todo,
    )
    assert memory_items.get(conn, from_todo)["status"] == "superseded"
    assert memory_triage.apply(conn, today=TODAY).learnings == []
    every = memory_items.list_items(conn, "learning", include_all=True)
    cited = [i for i in every if f"todo:{asks} line" in json.dumps(i["evidence"])]
    assert len(cited) == 1


def test_a_triaged_learning_keeps_the_date_its_entry_gives(mm_home) -> None:
    """Review finding: learnings were dated the triage day, so the sweep misjudged "newer"."""
    _install(mm_home)
    conn = init_db()
    memory_triage.apply(conn, today=TODAY)
    dated = {
        item["text"][:20]: item["created_at"][:10]
        for item in memory_items.list_items(conn, "learning")
    }
    assert dated["Pull requests merge "] == "2026-09-16"
    assert dated["Never stack on an em"] == "2026-09-17"
    # An entry with no date is dated when it was recorded.
    assert dated['The user said: "no e'] not in ("2026-09-16", "2026-09-17")


def test_session_start_counts_the_entries_still_stranded_in_older_memory_files(mm_home) -> None:
    """Review finding: an updated installation silently stopped loading its old rules."""
    from middle_manager import hooks

    memory.ensure_memory_layout()
    conn = init_db()
    # A fresh installation has no rule files, so nothing to say.
    assert memory_triage.untriaged_reminder(conn) is None

    memory.preferences_path().write_text(PREFERENCES, encoding="utf-8")
    reminder = memory_triage.untriaged_reminder(conn)
    assert reminder is not None
    assert reminder.startswith("13 entries in preferences.md no longer load")
    assert "`mm memory triage`" in reminder
    assert reminder in (hooks.session_start_context(conn) or "")

    # An answer that changes nothing changes nothing here either.
    memory_triage.triage(conn, today=TODAY)
    deck.answer(conn, "memory-triage:apply", action="answer", value="keep")
    assert memory_triage.untriaged_reminder(conn) == reminder

    # After applying, only the entries left for the user's call are counted, at every
    # session start, until none is left.
    memory_triage.apply(conn, today=TODAY)
    after = memory_triage.untriaged_reminder(conn)
    assert after is not None and after.startswith("4 entries in preferences.md need the user")
    # Triage cannot clear these, so the line names what does instead of triage.
    assert "mm memory triage" not in after and "`mm learn add`" in after
    memory.preferences_path().write_text("# Preferences\n", encoding="utf-8")
    assert memory_triage.untriaged_reminder(conn) is None
