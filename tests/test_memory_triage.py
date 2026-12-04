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
        (9, "learning", "correction"),  # quotes the user
        (10, "learning", "correction"),  # dated attribution
        (13, "learning", "rule"),  # a standing approval is a rule, not a one-off
        (14, "retire", "approval"),  # a one-off approval
        (15, "learning", "problem"),  # cites the incident behind it
        (17, "retire", "timer"),
        (18, "retire", "timer"),
        (21, "retire", "handoff"),
        (25, "retire", "work-over"),
        (26, "note", "dated"),
        (27, "learning", "fact"),  # a lasting fact, quoted as written
    ]
    by_line = {s.line: s for s in found}
    assert by_line[9].quote == "no em dashes in anything you write for me"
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
    # Every triaged entry left the file, word for word into the archive.
    for line in PREFERENCES.splitlines():
        if line.startswith("- ") and "How updates should read" not in line:
            assert line not in prefs
            assert line in kept
    assert "  twice because the base moved under them." in kept
    assert "Their original text is in preferences.archive.md." in prefs
    assert prefs.startswith("# Preferences (per-instance, all repos)\n\n> On ")
    # The template stays, and the files are all still there.
    assert "- How updates should read" in prefs
    assert {p.name for p in memory.memory_dir().iterdir()} >= {
        "preferences.md",
        "preferences.archive.md",
        "relationships.md",
        "improvements.md",
    }
    learnings = memory_items.list_items(conn, "learning")
    notes = memory_items.list_items(conn, "note")
    assert len(learnings) == 5 and len(notes) == 2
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


def test_an_entry_that_cannot_be_recorded_stays_in_place(mm_home) -> None:
    memory.ensure_memory_layout()
    notes = memory.repo_notes_path("ghost-repo")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("# ghost\n\n- Never deploy on Fridays.\n- Run a 5-minute poll loop.\n")
    conn = init_db()
    result = memory_triage.apply(conn, today=TODAY)
    text = notes.read_text()
    # ghost-repo isn't registered, so its rule becomes an installation learning.
    assert len(result.learnings) == 1 and result.retired == 1
    assert "Never deploy on Fridays" not in text and "notes.archive.md" in text
    assert notes.with_name("notes.archive.md").exists()


def test_nothing_to_triage(mm_home) -> None:
    memory.ensure_memory_layout()
    conn = init_db()
    result = memory_triage.triage(conn, today=TODAY)
    assert result.suggestions == [] and result.card == "" and "nothing to triage" in result.note
    assert deck.open_cards(conn) == []
