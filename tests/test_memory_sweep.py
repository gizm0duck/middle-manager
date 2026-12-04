"""Hermetic tests for the memory sweep: stale notes, conflicting learnings, and their cards."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import assessments, deck, memory_items, memory_sweep, watch
from middle_manager.cli import main
from middle_manager.memory_sweep import Facts, Item
from middle_manager.state import init_db, store

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _at(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


def _item(item_id: int, text: str, *, kind: str = "note", days_ago: float = 1, **kw) -> Item:
    when = _at(days_ago)
    kw.setdefault("loaded_count", 1)
    return Item(id=item_id, kind=kind, text=text, created_at=when, updated_at=when, **kw)


def _facts(work: dict[tuple[str, str], tuple[str, str]] | None = None, **kw) -> Facts:
    table = work or {}
    return Facts(work=lambda kind, ref: table.get((kind, ref), ("unknown", "")), now=NOW, **kw)


# --------------------------------------------------------------------------- stale notes


def test_a_note_about_work_that_ended_is_stale() -> None:
    note = _item(1, "Watch CI on task 12 until it lands, then tell the user")
    over = _facts({("task", "12"): ("over", "task 12 merged")})
    [finding] = memory_sweep.stale_notes([note], over)
    assert finding.code == memory_sweep.WORK_OVER
    assert finding.evidence == ["task 12 merged"]
    assert "ended" in finding.reason

    assert memory_sweep.stale_notes([note], _facts({("task", "12"): ("live", "")})) == []
    # A number mm knows nothing about (another system's ticket) is never a finding.
    assert memory_sweep.stale_notes([note], _facts()) == []


def test_every_piece_of_work_a_note_names_must_be_over() -> None:
    note = _item(1, "Hold new work until tasks 4-6 land")
    facts = _facts(
        {
            ("task", "4"): ("over", "task 4 merged"),
            ("task", "5"): ("live", ""),
            ("task", "6"): ("over", "task 6 merged"),
        }
    )
    assert memory_sweep.stale_notes([note], facts) == []


def test_the_retire_condition_and_pr_urls_count_as_named_work() -> None:
    url = "https://example.com/acme/web/pull/7"
    by_condition = _item(1, "Ping the reviewer daily", retire_when=f"pr:{url}")
    by_text = _item(2, f"Keep an eye on {url} while it is open")
    facts = _facts({("pr", url): ("over", f"pull request {url} merged")})
    found = memory_sweep.stale_notes([by_condition, by_text], facts)
    assert [(f.item.id, f.code) for f in found] == [(1, "work-over"), (2, "work-over")]


def test_plan_names_are_read_only_for_plans_mm_knows() -> None:
    note = _item(1, "Finish the plan search-revamp first, then the plan to refactor")
    facts = _facts(
        {("plan", "search-revamp"): ("over", "plan search-revamp finished")},
        plan_keys=frozenset({"search-revamp"}),
    )
    [finding] = memory_sweep.stale_notes([note], facts)
    assert finding.evidence == ["plan search-revamp finished"]


def test_a_note_naming_a_file_or_command_that_is_gone_is_stale() -> None:
    note = _item(1, "Run `mm frobnicate` after editing `src/app/legacy_auth.py`")
    gone = {("path", "src/app/legacy_auth.py"): False, ("command", "mm frobnicate"): False}
    facts = _facts(exists=lambda kind, value, scope: gone.get((kind, value)))
    [finding] = memory_sweep.stale_notes([note], facts)
    assert finding.code == memory_sweep.MISSING
    assert finding.evidence == [
        "the file src/app/legacy_auth.py no longer exists",
        "the command `mm frobnicate` no longer exists",
    ]
    unknown = _facts(exists=lambda kind, value, scope: None)
    assert memory_sweep.stale_notes([note], unknown) == []


def test_a_newer_item_in_the_same_scope_covering_the_same_ground_makes_a_note_stale() -> None:
    old = _item(
        1, "Deploy previews need the staging token refreshed before each release", days_ago=9
    )
    newer = _item(
        2,
        "Refresh the staging token before each release so deploy previews work",
        kind="learning",
        days_ago=2,
    )
    elsewhere = _item(
        3,
        "Refresh the staging token before each release so deploy previews work",
        days_ago=1,
        scope="repo:web-app",
    )
    [finding] = memory_sweep.stale_notes([old, newer, elsewhere], _facts())
    assert finding.code == memory_sweep.COVERED and finding.item.id == 1
    assert finding.evidence[0].startswith("learning #2")
    # An older item never makes a newer one stale, and other scopes don't count.
    assert all(f.item.id == 1 for f in memory_sweep.stale_notes([old, newer], _facts()))
    assert memory_sweep.stale_notes([old, elsewhere], _facts()) == []


def test_unrelated_items_sharing_a_few_words_do_not_cover_each_other() -> None:
    a = _item(1, "Ask before merging the release branch", days_ago=5)
    b = _item(2, "The release notes go in the docs folder", days_ago=1)
    assert memory_sweep.stale_notes([a, b], _facts()) == []


def test_a_note_nobody_loaded_since_it_was_made_long_ago_is_stale() -> None:
    old = _item(1, "Remember the sandbox quirk", days_ago=memory_sweep.STALE_DAYS + 5)
    old.loaded_count = 0
    [finding] = memory_sweep.stale_notes([old], _facts())
    assert finding.code == memory_sweep.UNTOUCHED
    assert "never loaded since" in finding.evidence[0]

    used = _item(2, "Remember the sandbox quirk", days_ago=memory_sweep.STALE_DAYS + 5)
    young = _item(3, "Remember the sandbox quirk", days_ago=3, loaded_count=0)
    assert memory_sweep.stale_notes([used, young], _facts()) == []
    learning = _item(4, "x", kind="learning", days_ago=90, loaded_count=0)
    assert memory_sweep.stale_notes([learning], _facts()) == []


# --------------------------------------------------------------------------- conflicts


def _learning(item_id: int, text: str, *, days_ago: float = 1, **kw) -> Item:
    return _item(item_id, text, kind="learning", days_ago=days_ago, **kw)


def test_never_against_always_on_the_same_subject_is_a_conflict() -> None:
    old = _learning(1, "Never merge stacked pull requests layer by layer", days_ago=40)
    new = _learning(2, "Always merge stacked pull requests layer by layer", days_ago=2)
    [c] = memory_sweep.conflicting_learnings([new, old])
    assert (c.kind, c.first.item_id, c.second.item_id) == ("learnings", 1, 2)
    assert c.key == "memory-conflict:1-2"
    assert "never" in c.reason and c.recommend == "keep_second"
    assert c.first.date == _at(40)[:10]


def test_different_numbers_for_the_same_setting_are_a_conflict() -> None:
    a = _learning(1, "Poll the workers' CI status every 5 minutes", days_ago=9)
    b = _learning(2, "Poll the workers' CI status every 30 minutes", days_ago=1)
    same = _learning(3, "Poll the workers' CI status every 5-10 minutes", days_ago=0.5)
    pairs = memory_sweep.conflicting_learnings([a, b, same])
    found = {(c.first.item_id, c.second.item_id) for c in pairs}
    assert found == {(1, 2), (2, 3)}  # 5 minutes sits inside 5-10 minutes: no conflict


def test_learnings_about_different_things_do_not_conflict() -> None:
    a = _learning(1, "Never force-push a branch another worker shares")
    b = _learning(2, "Always write a test for every behavior change")
    c = _learning(3, "Reviews take about 10 minutes")
    d = _learning(4, "Deploys take about 40 minutes")
    assert memory_sweep.conflicting_learnings([a, b, c, d]) == []


def test_scope_decides_whether_two_learnings_meet() -> None:
    web = _learning(1, "Never squash merge pull requests here", scope="repo:web-app", days_ago=5)
    api = _learning(2, "Always squash merge pull requests here", scope="repo:billing-api")
    every = _learning(3, "Always squash merge pull requests here", days_ago=1)
    found = memory_sweep.conflicting_learnings([web, api, every])
    assert [(c.first.item_id, c.second.item_id) for c in found] == [(1, 3)]
    assert found[0].recommend == "narrow"


def test_a_learning_that_disagrees_with_the_runtime_contract() -> None:
    runtime = (
        "# Runtime\n\n- Always open pull requests after the review passes, without asking.\n"
        "- Workers own how to verify their work.\n"
    )
    told = _learning(
        1,
        "Never open pull requests without asking first",
        source="correction",
        quote="ask me before every pull request",
    )
    guessed = _learning(2, "Never open pull requests after review without asking", days_ago=3)
    found = memory_sweep.conflicting_learnings([told, guessed], runtime)
    by_id = {c.first.item_id: c for c in found if c.kind == "runtime"}
    assert set(by_id) == {1, 2}
    assert by_id[1].second.label == "The runtime contract"
    assert "Always open pull requests" in by_id[1].second.text
    assert by_id[1].recommend == "keep_first"  # the user's own words
    assert by_id[2].recommend == "keep_second"
    assert by_id[1].key.startswith("memory-conflict:1-runtime-")


def test_a_sentence_that_only_describes_is_not_a_rule_to_contradict() -> None:
    runtime = (
        "Once a branch backs an open pull request after review, it doesn't push without asking.\n"
    )
    learning = _learning(1, "Always open pull requests after review without asking")
    assert memory_sweep.conflicting_learnings([learning], runtime) == []


def test_rules_are_compared_clause_by_clause() -> None:
    a = _learning(1, "Never merge pull requests layer by layer; merge the whole stack at once")
    b = _learning(2, "Always use stacked pull requests, one stack per repository")
    assert memory_sweep.conflicting_learnings([a, b]) == []
    wrapped = (
        "- Put every decision on the deck,\n  never a list of questions for the user in chat.\n"
    )
    asks = _learning(3, "Always send the user a list of questions in chat")
    [c] = memory_sweep.conflicting_learnings([asks], wrapped)
    assert c.second.text.startswith("Put every decision on the deck")


def test_a_repo_learning_that_disagrees_with_that_repos_rules() -> None:
    rules = {"web-app": "## Merging\n\nAlways rebase feature branches before merging them."}
    mine = _learning(1, "Never rebase feature branches before merging them", scope="repo:web-app")
    other = _learning(2, "Never rebase feature branches before merging them", scope="repo:docs")
    [c] = memory_sweep.conflicting_learnings([mine, other], "", rules)
    assert (c.kind, c.first.item_id, c.second.label) == ("repo", 1, "web-app's own rules")


# --------------------------------------------------------------------------- wiring


def _add(conn, kind: str, text: str, *, days_ago: float = 1, loaded: int = 0, **kw) -> int:
    if kind == "note":
        item_id = memory_items.add_note(conn, text, until=kw.pop("until", "manual"), **kw)
    else:
        kw.setdefault("source", "correction")
        kw.setdefault("why", "the user said so")
        kw.setdefault("quote", text)
        item_id = memory_items.add_learning(conn, text, scope=kw.pop("scope", "installation"), **kw)
    when = _at(days_ago)
    conn.execute(
        "UPDATE memory_items SET created_at = ?, updated_at = ?, loaded_count = ? WHERE id = ?",
        (when, when, loaded, item_id),
    )
    conn.commit()
    return item_id


def _status(conn, item_id: int) -> str:
    return conn.execute("SELECT status FROM memory_items WHERE id = ?", (item_id,)).fetchone()[0]


def _closed_task(conn) -> int:
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="ship it")
    store.set_task_status(conn, task_id, "closed")
    return task_id


def _seed(conn) -> dict[str, int]:
    task_id = _closed_task(conn)
    return {
        "note": _add(conn, "note", f"Check on task {task_id} every morning", loaded=1),
        "old": _add(
            conn, "learning", "Never merge stacked pull requests layer by layer", days_ago=20
        ),
        "new": _add(conn, "learning", "Always merge stacked pull requests layer by layer"),
    }


def _sweep(conn, **kw):
    return memory_sweep.sweep(conn, now=NOW, runtime_rules="", repo_rules={}, **kw)


def test_the_sweep_puts_one_batch_card_and_one_card_per_conflict_on_the_deck(mm_home) -> None:
    conn = init_db()
    ids = _seed(conn)
    result = _sweep(conn)
    stale_key = "memory-sweep:stale:2026-11-20"
    conflict_key = f"memory-conflict:{ids['old']}-{ids['new']}"
    assert result.cards == [stale_key, conflict_key]
    cards = {c.key: c for c in deck.open_cards(conn)}
    stale = cards[stale_key]
    assert [o.value for o in stale.options] == ["retire", "keep", "later"]
    assert stale.option("retire").recommended
    assert f"Note #{ids['note']}" in stale.body
    conflict = cards[conflict_key]
    assert [o.value for o in conflict.options] == ["keep_first", "keep_second", "merge", "narrow"]
    assert conflict.option("keep_second").recommended
    assert "Never merge stacked" in conflict.body and "Always merge stacked" in conflict.body
    # Nothing is retired by the sweep itself.
    assert {_status(conn, i) for i in ids.values()} == {"active"}


def test_an_answered_conflict_is_settled_and_never_raised_again(mm_home) -> None:
    conn = init_db()
    ids = _seed(conn)
    _sweep(conn)
    key = f"memory-conflict:{ids['old']}-{ids['new']}"
    _, _, next_step = deck.answer(conn, key, action="answer", value="keep_second")
    assert f"Retired learning #{ids['old']}" in next_step
    assert _status(conn, ids["old"]) == "retired" and _status(conn, ids["new"]) == "active"

    # Even with the old learning brought back, the settled pair is not asked again.
    conn.execute("UPDATE memory_items SET status = 'active' WHERE id = ?", (ids["old"],))
    conn.commit()
    again = memory_sweep.sweep(conn, now=NOW + timedelta(days=8), runtime_rules="", repo_rules={})
    assert again.conflicts == [] and key not in again.cards


def test_retire_all_archives_every_listed_note(mm_home) -> None:
    conn = init_db()
    ids = _seed(conn)
    _sweep(conn)
    key = "memory-sweep:stale:2026-11-20"
    _, _, next_step = deck.answer(conn, key, action="answer", value="retire")
    assert "Retired 1 note(s)" in next_step
    assert _status(conn, ids["note"]) == "retired"


def test_kept_notes_are_not_flagged_again_for_the_same_reason(mm_home) -> None:
    conn = init_db()
    ids = _seed(conn)
    _sweep(conn)
    deck.answer(conn, "memory-sweep:stale:2026-11-20", action="answer", value="keep")
    later = memory_sweep.sweep(conn, now=NOW + timedelta(days=8), runtime_rules="", repo_rules={})
    assert [f.item.id for f in later.findings] == []
    assert _status(conn, ids["note"]) == "active"


def test_a_new_stale_card_replaces_last_weeks_open_one(mm_home) -> None:
    conn = init_db()
    _seed(conn)
    _sweep(conn)
    memory_sweep.sweep(conn, now=NOW + timedelta(days=7), runtime_rules="", repo_rules={})
    stale = [c.key for c in deck.open_cards(conn) if c.key.startswith("memory-sweep:stale:")]
    assert stale == ["memory-sweep:stale:2026-11-27"]


def test_a_dry_run_changes_nothing(mm_home) -> None:
    conn = init_db()
    _seed(conn)
    result = _sweep(conn, dry_run=True)
    assert result.findings and result.conflicts and result.cards == []
    assert deck.open_cards(conn) == []
    assert memory_sweep.due(conn, now=NOW)


def test_the_heartbeat_sweeps_at_most_once_every_sweep_days(mm_home, monkeypatch) -> None:
    conn = init_db()
    _seed(conn)
    monkeypatch.setattr(memory_sweep, "runtime_rules_text", lambda: "")
    [line] = memory_sweep.maybe_sweep(conn, now=NOW)
    assert "1 note(s) look stale" in line and "1 conflicting learning(s)" in line
    assert memory_sweep.maybe_sweep(conn, now=NOW + timedelta(days=6)) == []
    assert not memory_sweep.due(conn, now=NOW + timedelta(days=6))
    assert memory_sweep.due(conn, now=NOW + timedelta(days=memory_sweep.SWEEP_DAYS))


def test_a_watch_tick_runs_the_sweep_and_says_so(mm_home, monkeypatch) -> None:
    conn = init_db()
    _seed(conn)
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(memory_sweep, "runtime_rules_text", lambda: "")
    snapshot = watch.tick(conn, now=NOW)
    assert snapshot["memory"] and not snapshot["idle"]
    assert "memory sweep: 1 note(s) look stale" in watch.render(snapshot)
    assert watch.tick(conn, now=NOW)["memory"] == []


def test_preparing_a_performance_review_sweeps_memory(mm_home, monkeypatch) -> None:
    conn = init_db()
    _seed(conn)
    monkeypatch.setattr(memory_sweep, "runtime_rules_text", lambda: "")
    assessments.ensure_due(conn, force=True, now=NOW)
    keys = {c.key for c in deck.open_cards(conn)}
    assert any(k.startswith("memory-sweep:stale:") for k in keys)
    assert any(k.startswith("memory-conflict:") for k in keys)


def test_a_sweep_with_no_memory_items_is_empty(mm_home) -> None:
    conn = init_db()
    result = memory_sweep.sweep(conn, now=NOW)
    assert (result.findings, result.conflicts, result.cards) == ([], [], [])


def test_facts_come_from_mm_state(mm_home) -> None:
    conn = init_db()
    closed = _closed_task(conn)
    run_id = store.create_run(conn, "live")
    live = store.add_task(conn, run_id=run_id, title="live")
    store.set_task_status(conn, live, "in_progress")
    facts = memory_sweep.facts_from_state(conn, now=NOW)
    assert facts.work("task", str(closed)) == ("over", f"task {closed} was closed")
    assert facts.work("task", str(live)) == ("live", "")
    assert facts.work("task", "999") == ("unknown", "")
    assert facts.work("run", str(run_id)) == ("live", "")
    assert facts.exists("command", "mm memory sweep", "installation") is True
    assert facts.exists("command", "mm memory frobnicate", "installation") is False
    assert facts.exists("command", "mm frobnicate", "installation") is False
    assert facts.exists("path", "src/middle_manager/deck.py", "installation") is True
    assert facts.exists("path", "src/middle_manager/gone_module.py", "installation") is False
    assert facts.exists("path", "nowhere-known/thing.py", "installation") is None


def test_cli_sweep_json(mm_home, capsys, monkeypatch) -> None:
    conn = init_db()
    _seed(conn)
    monkeypatch.setattr(memory_sweep, "runtime_rules_text", lambda: "")
    assert main(["memory", "sweep", "--dry-run", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cards"] == [] and len(out["stale"]) == 1 and len(out["conflicts"]) == 1
    assert main(["memory", "sweep"]) == 0
    text = capsys.readouterr().out
    assert "probably stale notes:" in text and "on the deck: memory-conflict:" in text


@pytest.mark.parametrize(
    ("text", "refs"),
    [
        ("after tasks 165-167 land", [("task", "165"), ("task", "166"), ("task", "167")]),
        ("tasks 4, 7 and 9", [("task", "4"), ("task", "7"), ("task", "9")]),
        ("run 3 is done", [("run", "3")]),
        ("task 1 to 900", [("task", "1"), ("task", "900")]),
    ],
)
def test_work_refs(text, refs) -> None:
    assert memory_sweep.work_refs(text) == refs
