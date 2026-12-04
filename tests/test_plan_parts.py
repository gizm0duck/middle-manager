"""A plan in parts: what is refused, what the card says, and how parts start themselves."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from middle_manager import cli, deck, deck_page, plan_parts, repos, watch
from middle_manager.state import init_db, store

GOOD_BRIEF = """# {title}

## Goals
Ship the {title} layer with tests.

## Intent
Users want to keep a search and run it again later.

## In scope
The {title} layer only.
Pre-authorised adjacent changes: none.

## Out of scope
Every other layer.
"""


@pytest.fixture
def conn(mm_home):
    c = init_db()
    for name in ("web-app", "billing-api"):
        store.add_repo(
            c, name=name, origin="/o", local_path="/l", default_branch="main", base_sha="0" * 40
        )
    return c


def _brief(tmp_path: Path, name: str, text: str | None = None) -> str:
    path = tmp_path / "briefs" / f"{name}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text if text is not None else GOOD_BRIEF.format(title=name))
    return f"briefs/{name}.md"


def _part(tmp_path: Path, pid: str, **extra) -> dict:
    part = {
        "id": pid,
        "title": f"Part {pid} title",
        "goal": f"Goal of {pid}.",
        "repo": "web-app",
        "brief": _brief(tmp_path, pid.lower()),
    }
    part.update(extra)
    return part


def _sample(tmp_path: Path) -> dict:
    """Two stacked parts, one waiting on a merge and a step only the user can do."""
    return {
        "summary": "Three pull requests.",
        "parts": [
            _part(tmp_path, "A", review="careful"),
            _part(tmp_path, "B", stack_on="A"),
            _part(tmp_path, "C", needs=[{"part": "A", "when": "merged"}, {"step": "creds"}]),
        ],
        "user_steps": [
            {
                "id": "creds",
                "title": "Add the staging credential",
                "why": "The end-to-end test signs in to staging.",
                "after": "A",
            }
        ],
    }


def _write(tmp_path: Path, raw: dict, name: str = "plan.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(raw))
    return path


def _add(conn, tmp_path, raw, key="saved-searches", **kw):
    return plan_parts.add_plan(
        conn, key=key, title="Add saved searches", file=_write(tmp_path, raw), **kw
    )


def _refusal(conn, tmp_path, raw) -> str:
    with pytest.raises(plan_parts.PlanError) as err:
        _add(conn, tmp_path, raw)
    return str(err.value)


class FakeDispatch:
    """Stands in for the worker launch: records the call and makes a task with a branch."""

    def __init__(self, refuse: set[str] | None = None):
        self.calls: list[tuple[str, int | None, int | None]] = []
        self.refuse = refuse or set()

    def __call__(self, plan, part, *, stack_on_task, run_id):
        self.calls.append((part.id, stack_on_task, run_id))
        if part.id in self.refuse:
            return False, None, f"dispatch refused: no capacity for part {part.id}"
        c = init_db()
        run = run_id or store.create_run(c, plan.title)
        repo = store.get_repo(c, part.repo)
        tid = store.add_task(c, run_id=run, title=part.title, repo_id=repo["id"])
        store.update_task_fields(
            c, tid, branch=f"mm/task-{tid}", stacked_on_task=stack_on_task, status="in_progress"
        )
        return True, tid, f"dispatched task {tid}"


@pytest.fixture
def fake(monkeypatch):
    dispatcher = FakeDispatch()
    monkeypatch.setattr(plan_parts, "dispatch_part", dispatcher)
    return dispatcher


def _approve_plan_review(conn, task_id: int) -> None:
    conn.execute(
        "INSERT INTO plan_reviews (task_id, progress_event_id, verdict, checked, created_at) "
        "VALUES (?, 0, 'approved', '[]', ?)",
        (task_id, datetime.now(UTC).isoformat()),
    )
    conn.commit()


def _pass_review(conn, task_id: int, verdict: str = "approved") -> None:
    """The worker finished and the manager reviewed what it made."""
    store.set_task_status(conn, task_id, "worker_done")
    conn.execute(
        "INSERT INTO reviews (task_id, base_sha, head_sha, verdict, created_at) "
        "VALUES (?, 'b', 'h', ?, ?)",
        (task_id, verdict, datetime.now(UTC).isoformat()),
    )
    conn.commit()


def _part_row(conn, part: str, key: str = "saved-searches"):
    return conn.execute(
        "SELECT pp.* FROM plan_parts pp JOIN plans p ON p.id = pp.plan_id "
        "WHERE p.key = ? AND pp.part = ?",
        (key, part),
    ).fetchone()


def _events(conn, kind: str) -> list[dict]:
    rows = conn.execute("SELECT payload FROM events WHERE kind = ? ORDER BY id", (kind,))
    return [json.loads(r["payload"]) for r in rows]


# --------------------------------------------------------------------------- #
# Validation: every refusal says what to fix
# --------------------------------------------------------------------------- #


def test_a_valid_plan_is_stored_with_its_briefs_copied_and_shows_on_the_deck(conn, tmp_path):
    plan, revised = _add(conn, tmp_path, _sample(tmp_path))
    assert not revised
    assert [p.id for p in plan.parts] == ["A", "B", "C"]
    for part in plan.parts:
        assert Path(part.brief).is_file()
        assert "plans/saved-searches" in part.brief
    # An edit to the source brief after `mm plan add` changes nothing that was stored.
    (tmp_path / "briefs" / "a.md").write_text("# rewritten\n")
    assert "Goals" in Path(plan.parts[0].brief).read_text()
    card = deck.find(conn, "plan:saved-searches")
    assert card is not None and card.kind == "plan"
    assert [o.value for o in card.options] == ["approve", "later", "abandon"]
    assert card.option("approve").recommended


def test_duplicate_part_and_step_ids_are_refused(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"].append(_part(tmp_path, "A"))
    raw["user_steps"].append(dict(raw["user_steps"][0]))
    text = _refusal(conn, tmp_path, raw)
    assert "two parts have the id 'A'" in text
    assert "two user steps have the id 'creds'" in text


def test_needs_that_point_at_nothing_are_refused_naming_what_exists(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"][2]["needs"] = [{"part": "Z", "when": "merged"}, {"step": "nope"}]
    raw["parts"][1]["stack_on"] = "Q"
    raw["user_steps"][0]["after"] = "Y"
    text = _refusal(conn, tmp_path, raw)
    assert "part C needs part 'Z', which is not in the plan (parts: A, B, C)" in text
    assert "part C needs step 'nope', which is not in 'user_steps' (steps: creds)" in text
    assert "part B is stacked on part 'Q', which is not in the plan" in text
    assert "user step creds comes after part 'Y', which is not in the plan" in text


def test_a_need_with_an_unknown_condition_is_refused(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"][2]["needs"] = [{"part": "A", "when": "someday"}]
    assert "needs 'when' of started, plan_approved, reviewed or merged, got 'someday'" in _refusal(
        conn, tmp_path, raw
    )


def test_a_cycle_between_parts_is_refused_with_the_loop_spelled_out(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"][0]["needs"] = [{"part": "C", "when": "started"}]
    text = _refusal(conn, tmp_path, raw)
    assert "the plan waits on itself" in text
    assert re.search(r"part A → part C → part A", text)


def test_a_cycle_through_a_user_step_is_refused(conn, tmp_path):
    raw = _sample(tmp_path)
    # A needs the step, but the step is only asked after A's plan is approved.
    raw["parts"][0]["needs"] = [{"step": "creds"}]
    text = _refusal(conn, tmp_path, raw)
    assert "part A → step creds → part A" in text


def test_stacking_across_repositories_is_refused_with_the_need_to_use_instead(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"][1]["repo"] = "billing-api"
    text = _refusal(conn, tmp_path, raw)
    assert "part B (billing-api) is stacked on part A (web-app)" in text
    assert "'when': 'merged'" in text


def test_a_brief_that_fails_the_lint_is_refused_with_its_findings(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"][1]["brief"] = _brief(tmp_path, "thin", "# Thin\n\nJust do it.\n")
    text = _refusal(conn, tmp_path, raw)
    assert "part B: brief briefs/thin.md fails the brief lint" in text
    assert "no Goals section" in text


def test_a_missing_brief_and_an_unregistered_repo_are_refused(conn, tmp_path):
    raw = _sample(tmp_path)
    raw["parts"][0]["brief"] = "briefs/missing.md"
    raw["parts"][2]["repo"] = "nowhere"
    text = _refusal(conn, tmp_path, raw)
    assert "part A: brief briefs/missing.md does not exist" in text
    assert "part C: repo 'nowhere' is not registered" in text


def test_an_approved_plan_is_not_edited_and_a_new_one_supersedes_it(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    with pytest.raises(plan_parts.PlanError, match="--supersedes saved-searches"):
        _add(conn, tmp_path, _sample(tmp_path))
    _add(conn, tmp_path, _sample(tmp_path), key="saved-searches-2", supersedes="saved-searches")
    assert conn.execute("SELECT status FROM plans WHERE key = 'saved-searches'").fetchone()[0] == (
        "approved"
    )
    deck.answer(conn, "plan:saved-searches-2", action="answer", value="approve")
    old = conn.execute("SELECT status FROM plans WHERE key = 'saved-searches'").fetchone()[0]
    assert old == "superseded"


# --------------------------------------------------------------------------- #
# The card body
# --------------------------------------------------------------------------- #


def _plan(tmp_path, raw) -> plan_parts.Plan:
    return plan_parts.parse(
        raw, key="k", title="Add saved searches", base_dir=tmp_path, repo_exists=lambda _n: True
    )


def test_the_strip_says_when_each_part_starts_in_plain_words(tmp_path):
    raw = _sample(tmp_path)
    raw["parts"].append(_part(tmp_path, "D", needs=[{"part": "B", "when": "plan_approved"}]))
    raw["parts"].append(_part(tmp_path, "E", needs=[{"part": "A", "when": "started"}]))
    plan = _plan(tmp_path, raw)
    words = {p.id: plan_parts.starts_when(plan, p) for p in plan.parts}
    assert words["A"] == "Starts when you approve this plan."
    assert words["B"] == "Starts after part A passes review; built on part A."
    assert words["C"] == (
        "Starts after part A merges. Also waits for you to add the staging credential."
    )
    assert words["D"] == "Starts after part B's plan is approved."
    assert words["E"] == "Starts as soon as part A has started."
    body = plan_parts.plan_body(plan)
    for sentence in words.values():
        assert html.escape(sentence) in body
    assert "I ask you for this after part A&#x27;s plan is approved. Part C waits for it." in body
    assert "careful review" in body and "normal review" in body


def test_the_steps_only_you_can_do_box_comes_first_and_only_when_there_are_steps(tmp_path):
    raw = _sample(tmp_path)
    body = plan_parts.plan_body(_plan(tmp_path, raw))
    assert "Steps only you can do" in body
    assert body.index("Steps only you can do") < body.index("<svg")
    raw["parts"][2]["needs"] = [{"part": "A", "when": "merged"}]
    raw["user_steps"] = []
    assert "Steps only you can do" not in plan_parts.plan_body(_plan(tmp_path, raw))


def test_the_diagram_has_a_titled_node_per_part_and_labeled_edges_in_both_layouts(tmp_path):
    plan = _plan(tmp_path, _sample(tmp_path))
    for orientation in ("wide", "tall"):
        svg = plan_parts.flow_svg(plan, orientation)
        assert re.search(r'viewBox="0 0 [\d.]+ [\d.]+"', svg)
        for pid in ("A", "B", "C"):
            assert f'data-part="{pid}"' in svg
        assert 'data-step="creds"' in svg
        assert svg.count("<title>") == 4 + 3  # four nodes, three edges
        assert 'data-from="A" data-to="B"' in svg and "stacked, after review" in svg
        assert 'data-from="A" data-to="C"' in svg and "after it merges" in svg
        assert 'class="plan-flow__edge plan-flow__edge--step" data-from="step:creds"' in svg
    body = plan_parts.plan_body(plan)
    assert "plan-flow__svg--wide" in body and "plan-flow__svg--tall" in body


def test_parts_are_laid_out_left_to_right_in_dependency_order(tmp_path):
    raw = _sample(tmp_path)
    raw["parts"] = [raw["parts"][2], raw["parts"][1], raw["parts"][0]]  # declared backwards
    plan = _plan(tmp_path, raw)
    ordered, levels = plan_parts.order(plan)
    assert ordered[0].id == "A" and levels == {"A": 0, "B": 1, "C": 1}
    svg = plan_parts.flow_svg(plan, "wide")
    xs = {
        m.group(1): float(m.group(2))
        for m in re.finditer(r'data-part="(\w)"><title>.*?</title><rect x="([\d.]+)"', svg)
    }
    assert xs["A"] < xs["B"] == xs["C"]


def test_every_manager_or_worker_string_is_escaped(conn, tmp_path):
    store.add_repo(
        conn, name="web<b>", origin="/o", local_path="/l", default_branch="main", base_sha="0"
    )
    raw = _sample(tmp_path)
    raw["summary"] = "<script>alert('summary')</script>"
    raw["parts"][0]["title"] = '<img src=x onerror="t">'
    raw["parts"][0]["goal"] = "<script>goal</script>"
    raw["parts"][1]["repo"] = raw["parts"][0]["repo"] = "web<b>"
    raw["user_steps"][0]["title"] = "<b>step</b>"
    raw["user_steps"][0]["why"] = "<script>why</script>"
    _add(conn, tmp_path, raw, key="esc")
    card = deck.find(conn, "plan:esc")
    body = deck.kind_of(card).body_html(card)
    for raw_tag in ("<script>", "<img", "<b>"):
        assert raw_tag not in body
    assert "&lt;script&gt;alert(&#x27;summary&#x27;)&lt;/script&gt;" in body
    assert "&lt;img src=x onerror=&quot;t&quot;&gt;" in body
    assert "web&lt;b&gt;" in body
    page = deck_page.render(deck.open_cards(conn))
    assert "<script>alert" not in page


# --------------------------------------------------------------------------- #
# Approval records the chain
# --------------------------------------------------------------------------- #


def test_approving_records_the_chain_and_starts_the_first_parts(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    _card, outcome, next_step = deck.answer(
        conn, "plan:saved-searches", action="answer", value="approve"
    )
    row = conn.execute("SELECT * FROM plans WHERE key = 'saved-searches'").fetchone()
    assert row["status"] == "approved" and row["decision_id"] == outcome.decision_id
    states = {
        r["part"]: r["state"]
        for r in conn.execute("SELECT part, state FROM plan_parts WHERE plan_id = ?", (row["id"],))
    }
    # A starts on approval; B, stacked on it, waits until A has passed review.
    assert states == {"A": "dispatched", "B": "waiting", "C": "waiting"}
    steps = conn.execute("SELECT step, state FROM plan_steps WHERE plan_id = ?", (row["id"],))
    assert [tuple(s) for s in steps] == [("creds", "waiting")]
    a = _part_row(conn, "A")["task_id"]
    assert fake.calls == [("A", None, None)]
    assert "started part A" in next_step and "started part B" not in next_step
    _pass_review(conn, a)
    assert any("started part B" in s for s in plan_parts.advance(conn))
    row = conn.execute("SELECT * FROM plans WHERE key = 'saved-searches'").fetchone()
    b = _part_row(conn, "B")["task_id"]
    assert fake.calls == [("A", None, None), ("B", a, row["run_id"])]
    assert store.get_task(conn, b)["stacked_on_task"] == a
    assert store.dependencies_of(conn, b) == [a]
    assert row["run_id"] == store.get_task(conn, a)["run_id"]
    assert [e["part"] for e in _events(conn, "plan_part_started")] == ["A", "B"]
    assert deck.find(conn, "plan:saved-searches") is None


def test_save_for_later_starts_nothing_and_adding_again_puts_it_back(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    _c, _o, next_step = deck.answer(conn, "plan:saved-searches", action="answer", value="later")
    assert "saved for later" in next_step
    assert conn.execute("SELECT status FROM plans").fetchone()[0] == "saved"
    assert deck.find(conn, "plan:saved-searches") is None
    assert fake.calls == []
    _plan_row, revised = _add(conn, tmp_path, _sample(tmp_path))
    assert revised
    assert deck.find(conn, "plan:saved-searches") is not None


def test_abandoning_or_declining_starts_nothing(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    deck.answer(conn, "plan:saved-searches", action="answer", value="abandon")
    _add(conn, tmp_path, _sample(tmp_path), key="other")
    deck.answer(conn, "plan:other", action="decline")
    statuses = [r[0] for r in conn.execute("SELECT status FROM plans ORDER BY id")]
    assert statuses == ["abandoned", "abandoned"]
    assert plan_parts.advance(conn) == [] and fake.calls == []


# --------------------------------------------------------------------------- #
# Readiness and the heartbeat
# --------------------------------------------------------------------------- #


def test_each_condition_holds_a_part_until_it_is_met(conn, tmp_path, fake):
    raw = _sample(tmp_path)
    raw["parts"].append(_part(tmp_path, "D", needs=[{"part": "A", "when": "plan_approved"}]))
    _add(conn, tmp_path, raw)
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    assert {c[0] for c in fake.calls} == {"A"}
    a = _part_row(conn, "A")["task_id"]

    # plan_approved: D waits for A's plan review; the step is asked at the same moment.
    assert deck.find(conn, "plan-step:saved-searches:creds") is None
    assert plan_parts.advance(conn) == []
    _approve_plan_review(conn, a)
    said = plan_parts.advance(conn)
    assert any("started part D" in s for s in said)
    assert any("asked you on the deck: Add the staging credential" in s for s in said)
    step_card = deck.find(conn, "plan-step:saved-searches:creds")
    assert step_card is not None and step_card.kind == "decision"
    assert _part_row(conn, "C")["state"] == "waiting"

    # merged + step: C needs both.
    _c, _o, next_step = deck.answer(
        conn, "plan-step:saved-searches:creds", action="answer", value="done"
    )
    assert "Step creds of plan saved-searches is done" in next_step
    assert _part_row(conn, "C")["state"] == "waiting"
    store.update_task_fields(conn, a, merged_sha="abc1234")
    said = plan_parts.advance(conn)
    assert "plan saved-searches: part A merged" in said
    assert any("started part C" in s for s in said)
    assert _part_row(conn, "A")["state"] == "done"
    c_task = _part_row(conn, "C")["task_id"]
    assert store.get_task(conn, c_task)["stacked_on_task"] is None
    assert [c for c in fake.calls if c[0] == "C"][0][1] is None  # not stacked


def test_a_block_waits_until_the_one_below_passes_review(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    a = _part_row(conn, "A")["task_id"]
    for held in ("in_progress", "worker_done"):
        store.set_task_status(conn, a, held)
        assert plan_parts.advance(conn) == [], f"{held} is not a passed review"
    assert "waits for part A to pass review" in plan_parts.describe(conn, "saved-searches")
    _pass_review(conn, a, "changes_requested")
    assert plan_parts.advance(conn) == [], "findings hold the next block"
    _pass_review(conn, a)
    store.set_task_status(conn, a, "in_progress")
    assert plan_parts.advance(conn) == [], "its worker is back on it"
    store.set_task_status(conn, a, "delivered")
    assert any("started part B" in s for s in plan_parts.advance(conn)), "no merge is needed"


def test_a_merge_counts_as_a_passed_review(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    store.update_task_fields(conn, _part_row(conn, "A")["task_id"], merged_sha="abc1234")
    assert any("started part B" in s for s in plan_parts.advance(conn))


def test_starting_alongside_the_part_below_is_still_possible_when_asked_for(conn, tmp_path, fake):
    raw = _sample(tmp_path)
    raw["parts"][1]["needs"] = [{"part": "A", "when": "started"}]
    _add(conn, tmp_path, raw)
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    assert [c[0] for c in fake.calls] == ["A", "B"]


def test_a_later_block_can_be_an_outline_until_its_turn(conn, tmp_path, fake, capsys):
    raw = _sample(tmp_path)
    del raw["parts"][1]["brief"]
    plan, _ = _add(conn, tmp_path, raw)
    assert "Outlined for now; its full brief is written when its turn comes." in (
        plan_parts.plan_body(plan)
    )
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    assert plan_parts.advance(conn) == [], "nothing is asked for before its turn"
    _pass_review(conn, _part_row(conn, "A")["task_id"])
    said = plan_parts.advance(conn)
    # Work that passed review is past its plan, so the step after A is asked too.
    assert len(said) == 2 and "mm plan brief saved-searches B --file" in said[1]
    assert "asked you on the deck: Add the staging credential" in said[0]
    assert plan_parts.advance(conn) == [] and len(_events(conn, "plan_part_needs_brief")) == 1
    assert "part B can start once it has its brief" in plan_parts.describe(conn, "saved-searches")
    thin = tmp_path / _brief(tmp_path, "thin", "# Thin\n\nJust do it.\n")
    assert cli.main(["plan", "brief", "saved-searches", "B", "--file", str(thin)]) == 1
    assert "fails the brief lint" in capsys.readouterr().err
    good = tmp_path / _brief(tmp_path, "written-later")
    assert cli.main(["plan", "brief", "saved-searches", "B", "--file", str(good)]) == 0
    assert "started part B" in capsys.readouterr().out
    assert [c[0] for c in fake.calls] == ["A", "B"]
    assert deck.find(conn, "plan:saved-searches") is None, "the approved outline is unchanged"
    with pytest.raises(plan_parts.PlanError, match="already started"):
        plan_parts.set_brief(conn, "saved-searches", "B", good)


def test_the_first_block_always_needs_its_brief(conn, tmp_path):
    raw = _sample(tmp_path)
    del raw["parts"][0]["brief"]
    assert "part A needs a non-empty 'brief'" in _refusal(conn, tmp_path, raw)


def test_a_brief_is_refused_for_a_part_or_plan_that_cannot_take_one(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    good = tmp_path / _brief(tmp_path, "good")
    with pytest.raises(plan_parts.PlanError, match="has no part 'Z'"):
        plan_parts.set_brief(conn, "saved-searches", "Z", good)
    deck.answer(conn, "plan:saved-searches", action="answer", value="abandon")
    with pytest.raises(plan_parts.PlanError, match="take no more briefs"):
        plan_parts.set_brief(conn, "saved-searches", "B", good)


def test_a_step_the_user_cannot_do_keeps_its_parts_waiting(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    a = _part_row(conn, "A")["task_id"]
    _approve_plan_review(conn, a)
    store.update_task_fields(conn, a, merged_sha="abc1234")
    plan_parts.advance(conn)
    _c, _o, next_step = deck.answer(
        conn, "plan-step:saved-searches:creds", action="answer", value="cannot"
    )
    assert "keep waiting" in next_step
    assert plan_parts.advance(conn) == []
    assert _part_row(conn, "C")["state"] == "waiting"
    assert "you said you can't yet" in plan_parts.describe(conn, "saved-searches")
    assert cli.main(["plan", "step-done", "saved-searches", "creds"]) == 0
    assert _part_row(conn, "C")["state"] == "dispatched"


def test_a_refused_start_leaves_the_part_ready_and_is_logged_once(conn, tmp_path, monkeypatch):
    dispatcher = FakeDispatch(refuse={"B"})
    monkeypatch.setattr(plan_parts, "dispatch_part", dispatcher)
    raw = _sample(tmp_path)
    raw["parts"][1]["needs"] = [{"part": "A", "when": "started"}]
    _add(conn, tmp_path, raw)
    _c, _o, next_step = deck.answer(conn, "plan:saved-searches", action="answer", value="approve")
    assert "part B is ready but its start was refused" in next_step
    row = _part_row(conn, "B")
    assert row["state"] == "ready" and "no capacity" in row["last_error"]
    assert plan_parts.advance(conn) == []  # same refusal: retried, not repeated
    assert len(_events(conn, "plan_part_refused")) == 1
    assert [c[0] for c in dispatcher.calls] == ["A", "B", "B"]
    text = plan_parts.describe(conn, "saved-searches")
    assert "ready, but the last start was refused: dispatch refused: no capacity" in text
    dispatcher.refuse.clear()
    assert any("started part B" in s for s in plan_parts.advance(conn))


def test_a_part_another_dispatcher_is_starting_is_not_started_twice(conn, tmp_path, fake):
    raw = _sample(tmp_path)
    _add(conn, tmp_path, raw)
    plan_parts.approve(conn, "saved-searches")
    now = datetime.now(UTC)
    conn.execute(
        "UPDATE plan_parts SET state = 'starting', claimed_at = ? WHERE part = 'A'",
        (now.isoformat(),),
    )
    conn.commit()
    plan_parts.advance(conn, now=now)
    assert fake.calls == []
    text = plan_parts.describe(conn, "saved-searches")
    assert "part A “Part A title” (web-app, careful review): starting now." in text
    assert "waiting; it waits for part A, which has not started yet." in text
    # A claim left by a dispatcher that died is taken over once it is stale.
    plan_parts.advance(conn, now=now + plan_parts.STALE_CLAIM + timedelta(seconds=1))
    assert [c[0] for c in fake.calls][:1] == ["A"]


class SlowDispatch(FakeDispatch):
    """The supervisor did not answer in time; ``makes`` says whether it made the task."""

    def __init__(self, makes: bool):
        super().__init__()
        self.makes = makes

    def __call__(self, plan, part, *, stack_on_task, run_id):
        if self.makes:
            super().__call__(plan, part, stack_on_task=stack_on_task, run_id=run_id)
        else:
            self.calls.append((part.id, stack_on_task, run_id))
        return True, None, "dispatch: the supervisor did not answer in time"


def _one_part_plan(conn, tmp_path, dispatcher, monkeypatch):
    monkeypatch.setattr(plan_parts, "dispatch_part", dispatcher)
    _add(conn, tmp_path, {"parts": [_part(tmp_path, "A")]})
    plan_parts.approve(conn, "saved-searches")


def test_a_start_the_supervisor_did_not_answer_is_linked_to_its_task_not_restarted(
    conn, tmp_path, monkeypatch
):
    slow = SlowDispatch(makes=True)
    _one_part_plan(conn, tmp_path, slow, monkeypatch)
    now = datetime.now(UTC)
    said = plan_parts.advance(conn, now=now)
    assert any("part A's start was not confirmed;" in s for s in said)
    row = _part_row(conn, "A")
    assert row["state"] == "starting" and row["task_id"] is None
    assert "has not confirmed it yet" in plan_parts.describe(conn, "saved-searches")
    said = plan_parts.advance(conn, now=now + timedelta(minutes=1))
    made = conn.execute("SELECT id FROM tasks").fetchone()["id"]
    assert any(f"started part A (Part A title) as task {made}" in s for s in said)
    assert _part_row(conn, "A")["state"] == "dispatched"
    assert _part_row(conn, "A")["task_id"] == made
    assert [c[0] for c in slow.calls] == ["A"]  # never dispatched a second time
    assert len(_events(conn, "plan_part_refused")) == 0


def test_an_unanswered_start_that_made_no_task_is_released_once_after_the_stale_window(
    conn, tmp_path, monkeypatch
):
    slow = SlowDispatch(makes=False)
    _one_part_plan(conn, tmp_path, slow, monkeypatch)
    now = datetime.now(UTC)
    plan_parts.advance(conn, now=now)
    assert plan_parts.advance(conn, now=now + timedelta(minutes=5)) == []
    assert [c[0] for c in slow.calls] == ["A"]
    later = now + plan_parts.STALE_CLAIM + timedelta(seconds=1)
    said = plan_parts.advance(conn, now=later)
    assert said == [
        "plan saved-searches: part A's start was never confirmed and no task appeared "
        "within 15 minutes; it is ready again"
    ]
    assert _part_row(conn, "A")["state"] == "ready"
    assert [c[0] for c in slow.calls] == ["A"]
    slow.makes = True  # the next tick tries again, and this time it starts
    plan_parts.advance(conn, now=later + timedelta(minutes=1))
    assert [c[0] for c in slow.calls] == ["A", "A"]


def test_a_dispatch_timeout_is_reported_as_unknown_not_refused(conn, tmp_path, monkeypatch):
    def timed_out(args, *, out, err):
        print("dispatch: the supervisor did not answer in time", file=err)
        return 1, {"ok": False, "unknown": True}

    monkeypatch.setattr(cli, "run_dispatch", timed_out)
    plan, _ = _add(conn, tmp_path, {"parts": [_part(tmp_path, "A")]})
    ok, task_id, text = plan_parts.dispatch_part(
        plan, plan.parts[0], stack_on_task=None, run_id=None
    )
    assert (ok, task_id) == (True, None)
    assert "did not answer in time" in text


def test_the_heartbeat_relays_plan_news_the_supervisor_said_first(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    plan_parts.approve(conn, "saved-searches")
    before = watch.max_event_id(conn)
    plan_parts.advance(conn)  # the supervisor's own tick gets there first
    snapshot = watch.tick(conn, since_event_id=before)
    assert any("started part A" in s for s in snapshot["plans"])
    assert not snapshot["idle"]
    quiet = watch.tick(conn, since_event_id=snapshot["last_event_id"])
    assert quiet["plans"] == []


def test_two_dispatchers_linking_the_same_part_announce_it_once(conn, tmp_path, monkeypatch):
    slow = SlowDispatch(makes=True)
    _one_part_plan(conn, tmp_path, slow, monkeypatch)
    now = datetime.now(UTC)
    plan_parts.advance(conn, now=now)
    stale = _part_row(conn, "A")  # what the second dispatcher read before the first linked
    plan_parts.advance(conn, now=now)
    made = _part_row(conn, "A")["task_id"]
    plan = plan_parts.load(conn, "saved-searches")[1]
    plan_id = conn.execute("SELECT id FROM plans").fetchone()["id"]
    said: list[str] = []
    plan_parts._record_start(conn, said, plan, plan_id, plan.parts[0], stale, made, None, None, now)
    assert said == []
    assert len(_events(conn, "plan_part_started")) == 1


def _make_task(conn, title: str, *, status: str, brief: str | None = None) -> int:
    from middle_manager import prior_attempts

    run = store.create_run(conn, title)
    tid = store.add_task(
        conn, run_id=run, title=title, repo_id=store.get_repo(conn, "web-app")["id"]
    )
    store.update_task_fields(conn, tid, status=status)
    if brief:
        prior_attempts.record_brief_path(conn, tid, brief)
    return tid


def test_a_ready_part_links_a_task_an_earlier_unanswered_start_left_failed(conn, tmp_path, fake):
    _add(conn, tmp_path, {"parts": [_part(tmp_path, "A")]})
    conn.execute("UPDATE plans SET status = 'approved', approved_at = ?", (plan_parts._now(),))
    conn.commit()
    plan_id = conn.execute("SELECT id FROM plans").fetchone()["id"]
    conn.execute(
        "INSERT INTO plan_parts (plan_id, part, position, state, last_error, updated_at) "
        "VALUES (?, 'A', 0, 'ready', 'dispatch failed: None', ?)",
        (plan_id, plan_parts._now()),
    )
    conn.commit()
    brief = plan_parts.load(conn, "saved-searches")[1].parts[0].brief
    tid = _make_task(conn, "Part A title", status="failed", brief=brief)
    said = plan_parts.advance(conn)
    assert said == [
        f"plan saved-searches: started part A (Part A title) as task {tid}, which is failed: "
        f"`mm resume {tid}` continues it"
    ]
    assert fake.calls == []
    assert _part_row(conn, "A")["task_id"] == tid


def test_a_part_being_dispatched_is_left_to_its_claimer_who_reports_the_failure(
    conn, tmp_path, monkeypatch
):
    inner_said: list[list[str]] = []

    def never(*_a, **_k):
        raise AssertionError("a live claim must not be dispatched by another caller")

    def refused_after_making_the_task(plan, part, *, stack_on_task, run_id):
        c = init_db()
        tid = store.add_task(
            c,
            run_id=store.create_run(c, part.title),
            title=part.title,
            repo_id=store.get_repo(c, part.repo)["id"],
        )
        # Another caller ticks while this one is still inside `mm dispatch`.
        inner_said.append(plan_parts.advance(init_db(), dispatcher=never))
        store.update_task_fields(c, tid, status="failed")
        return False, None, f"task {tid}: dispatch refused: the base moved"

    _one_part_plan(conn, tmp_path, refused_after_making_the_task, monkeypatch)
    said = plan_parts.advance(conn)
    tid = conn.execute("SELECT id FROM tasks").fetchone()["id"]
    assert inner_said == [[]]  # the other caller neither linked nor announced it
    assert said == [
        f"plan saved-searches: part A is ready but its start was refused: task {tid}: "
        "dispatch refused: the base moved"
    ]
    said = plan_parts.advance(conn, dispatcher=never)
    assert said == [
        f"plan saved-searches: started part A (Part A title) as task {tid}, which is failed: "
        f"`mm resume {tid}` continues it"
    ]


def test_a_merged_part_is_announced_once_when_two_callers_see_it(conn, tmp_path, fake, monkeypatch):
    _add(conn, tmp_path, {"parts": [_part(tmp_path, "A")]})
    plan_parts.approve(conn, "saved-searches")
    plan_parts.advance(conn)
    plan_id = conn.execute("SELECT id FROM plans").fetchone()["id"]
    store.update_task_fields(conn, _part_row(conn, "A")["task_id"], merged_sha="abc1234")
    stale = plan_parts._parts(conn, plan_id)  # read by a second caller before the first wrote
    assert plan_parts.advance(conn) == ["plan saved-searches: part A merged"]
    monkeypatch.setattr(plan_parts, "_parts", lambda _c, _pid: stale)
    assert plan_parts.advance(conn) == []
    assert len(_events(conn, "plan_part_done")) == 1


def test_a_step_is_asked_once_when_two_callers_find_it_due(conn, tmp_path, fake, monkeypatch):
    _add(conn, tmp_path, _sample(tmp_path))
    plan_parts.approve(conn, "saved-searches")
    plan_parts.advance(conn)
    plan_id = conn.execute("SELECT id FROM plans").fetchone()["id"]
    stale = plan_parts._steps(conn, plan_id)
    _approve_plan_review(conn, _part_row(conn, "A")["task_id"])
    assert any("asked you on the deck" in s for s in plan_parts.advance(conn))
    monkeypatch.setattr(plan_parts, "_steps", lambda _c, _pid: stale)
    assert not any("asked you on the deck" in s for s in plan_parts.advance(conn))
    assert len(_events(conn, "plan_step_asked")) == 1


def test_a_task_with_the_same_title_but_another_brief_is_not_taken_for_the_part(
    conn, tmp_path, fake
):
    _add(conn, tmp_path, {"parts": [_part(tmp_path, "A")]})
    plan_parts.approve(conn, "saved-searches")
    other = _brief(tmp_path, "someone-elses")
    _make_task(conn, "Part A title", status="in_progress", brief=str(tmp_path / other))
    plan_parts.advance(conn)
    assert [c[0] for c in fake.calls] == ["A"]  # dispatched, not adopted
    hand = _make_task(conn, "Part A title", status="in_progress")
    assert _part_row(conn, "A")["task_id"] != hand


@pytest.mark.parametrize("reply", ["empty", "reset", "timeout", "truncated"])
def test_a_real_dispatch_with_no_answer_is_linked_not_dispatched_again(
    mm_home, source_repo, tmp_path, monkeypatch, reply
):
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100e9, 20e9, 80e9))
    added = repos.add_repo(source_repo)
    conn = init_db()
    sent: list[dict] = []

    class NoAnswer:
        def __init__(self, *a, **k):
            pass

        def dispatch_task(self, **kwargs):
            sent.append(kwargs)
            c = init_db()
            run = store.create_run(c, kwargs["title"])
            repo = store.get_repo(c, kwargs["repo"])
            store.add_task(c, run_id=run, title=kwargs["title"], repo_id=repo["id"])
            if reply == "reset":
                raise ConnectionResetError("peer went away")
            if reply == "timeout":
                raise TimeoutError
            if reply == "truncated":
                raise json.JSONDecodeError("Unterminated string", '{"ok": tr', 9)
            return {}

    import middle_manager.supervisor.client as client_mod

    monkeypatch.setattr(client_mod, "SupervisorClient", NoAnswer)
    _add(conn, tmp_path, {"parts": [{**_part(tmp_path, "A"), "repo": added.name}]})
    plan_parts.approve(conn, "saved-searches")
    plan_parts.advance(conn)
    assert _part_row(conn, "A")["state"] == "starting"
    said = plan_parts.advance(conn)
    made = conn.execute("SELECT MAX(id) AS id FROM tasks").fetchone()["id"]
    assert any(f"started part A (Part A title) as task {made}" in s for s in said)
    assert len(sent) == 1


def _verdict(conn, task_id: int, kind: str, at: str) -> None:
    if kind == "forced":
        eid = store.append_event(
            conn, kind="plan_review_forced", payload={"task_id": task_id}, task_id=task_id
        )
        conn.execute("UPDATE events SET created_at = ? WHERE id = ?", (at, eid))
    else:
        conn.execute(
            "INSERT INTO plan_reviews (task_id, progress_event_id, verdict, checked, "
            "findings, created_at) VALUES (?, 0, ?, '[]', 'x', ?)",
            (task_id, kind, at),
        )
    conn.commit()


@pytest.mark.parametrize(
    ("history", "settled"),
    [
        (["forced"], True),
        (["forced", "approved"], True),
        (["forced", "changes_requested"], False),
        (["forced", "changes_requested", "approved"], True),
        (["approved", "changes_requested"], False),
        (["changes_requested", "forced"], True),
    ],
)
def test_the_newest_verdict_on_a_plan_decides_what_waits_on_it(
    conn, tmp_path, fake, history, settled
):
    _add(conn, tmp_path, _sample(tmp_path))
    plan_parts.approve(conn, "saved-searches")
    plan_parts.advance(conn)
    a = _part_row(conn, "A")["task_id"]
    assert plan_parts.advance(conn) == []  # the step waits for A's plan
    for i, kind in enumerate(history):
        _verdict(conn, a, kind, f"2026-01-01T00:00:0{i}+00:00")
    said = plan_parts.advance(conn)
    asked = any("asked you on the deck: Add the staging credential" in s for s in said)
    assert asked is settled


def test_a_part_whose_worker_never_posted_a_plan_waits_for_its_review_and_says_so(
    conn, tmp_path, fake
):
    raw = _sample(tmp_path)
    raw["parts"][2]["needs"] = [{"part": "A", "when": "plan_approved"}]
    _add(conn, tmp_path, raw)
    plan_parts.approve(conn, "saved-searches")
    plan_parts.advance(conn)
    a = _part_row(conn, "A")["task_id"]
    text = plan_parts.describe(conn, "saved-searches")
    assert "no plan was posted; this waits for the work to pass review" in text
    _pass_review(conn, a)
    assert any("started part C" in s for s in plan_parts.advance(conn))


def test_the_heartbeat_starts_ready_parts_and_says_so(conn, tmp_path, fake):
    _add(conn, tmp_path, _sample(tmp_path))
    plan_parts.approve(conn, "saved-searches")  # recorded, nothing started yet
    snapshot = watch.tick(conn)
    assert any("started part A" in s for s in snapshot["plans"])
    assert not snapshot["idle"]
    assert "| plans: plan saved-searches: started part A" in watch.render(snapshot)
    quiet = watch.tick(conn, since_event_id=snapshot["last_event_id"])
    assert quiet["plans"] == []


# --------------------------------------------------------------------------- #
# The real dispatch path, with the worker launch stubbed
# --------------------------------------------------------------------------- #

Usage = namedtuple("Usage", "total used free")


def _git(path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_the_tick_dispatches_through_mm_dispatch_stacked_on_the_part_below(
    mm_home, source_repo, tmp_path, monkeypatch
):
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100e9, 20e9, 80e9))
    added = repos.add_repo(source_repo)
    conn = init_db()
    local = store.get_repo(conn, added.name)["local_path"]
    sent: list[dict] = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def dispatch_task(self, **kwargs):
            sent.append(kwargs)
            c = init_db()
            run = kwargs.get("run_id") or store.create_run(c, kwargs["title"])
            repo = store.get_repo(c, kwargs["repo"])
            tid = store.add_task(c, run_id=run, title=kwargs["title"], repo_id=repo["id"])
            branch = f"mm/task-{tid}"
            _git(local, "branch", branch, "main")
            store.update_task_fields(
                c, tid, branch=branch, stacked_on_task=kwargs.get("stack_on"), base_sha=None
            )
            return {"ok": True, "task_id": tid, "run_id": run, "branch": branch}

    import middle_manager.supervisor.client as client_mod

    monkeypatch.setattr(client_mod, "SupervisorClient", FakeClient)
    raw = _sample(tmp_path)
    for part in raw["parts"]:
        part["repo"] = added.name
    _add(conn, tmp_path, raw)
    plan_parts.approve(conn, "saved-searches")
    watch.tick(conn)
    assert [s["title"] for s in sent] == ["Part A title"]
    a_task = _part_row(conn, "A")["task_id"]
    _pass_review(conn, a_task)
    snapshot = watch.tick(conn)
    assert [s["title"] for s in sent] == ["Part A title", "Part B title"]
    assert sent[0]["stack_on"] is None and sent[1]["stack_on"] == a_task
    assert sent[1]["run_id"] == store.get_task(conn, a_task)["run_id"]
    assert sent[0]["brief_path"].endswith("plans/saved-searches/A.md")
    assert "Goals" in sent[0]["instructions"]
    assert any("started part B" in s and f"built on task {a_task}" in s for s in snapshot["plans"])


def test_the_real_dispatch_refuses_a_part_whose_brief_lint_now_fails(
    mm_home, source_repo, tmp_path, monkeypatch
):
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100e9, 20e9, 80e9))
    added = repos.add_repo(source_repo)
    conn = init_db()

    class Untouchable:
        def __init__(self, *a, **k):
            raise AssertionError("a refused start must not reach the supervisor")

    import middle_manager.supervisor.client as client_mod

    monkeypatch.setattr(client_mod, "SupervisorClient", Untouchable)
    raw = {"parts": [{**_part(tmp_path, "A"), "repo": added.name}]}
    plan, _ = _add(conn, tmp_path, raw)
    Path(plan.parts[0].brief).write_text("# A\n\nno sections\n")
    plan_parts.approve(conn, "saved-searches")
    said = plan_parts.advance(conn)
    assert any("part A is ready but its start was refused: brief lint" in s for s in said)


# --------------------------------------------------------------------------- #
# mm plan
# --------------------------------------------------------------------------- #


def test_mm_plan_show_says_where_each_part_stands(conn, tmp_path, fake, capsys):
    path = _write(tmp_path, _sample(tmp_path))
    assert (
        cli.main(
            ["plan", "add", "--key", "ss", "--title", "Add saved searches", "--file", str(path)]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "plan ss added: 3 parts, 1 step only the user can do" in out
    assert "card plan:ss is on the deck" in out
    assert cli.main(["plan", "show", "ss"]) == 0
    out = capsys.readouterr().out
    assert "plan ss: Add saved searches (on the deck, waiting for your approval)" in out
    assert (
        "part B “Part B title” (web-app, normal review): Starts after part A passes review" in out
    )
    deck.answer(conn, "plan:ss", action="answer", value="approve")
    assert cli.main(["plan", "show", "ss"]) == 0
    out = capsys.readouterr().out
    a = _part_row(conn, "A", "ss")["task_id"]
    assert f"part A “Part A title” (web-app, careful review): started (task {a}, in_progress" in out
    assert (
        f"part C “Part C title” (web-app, normal review): waiting; it waits for part A to merge "
        f"(task {a}, in_progress); it waits for you to add the staging credential (not asked "
        "yet; I ask after part A's plan is approved)."
    ) in out
    assert "step creds “Add the staging credential” (only you): I ask you for this after" in out
    _approve_plan_review(conn, a)
    assert cli.main(["plan", "start-ready", "ss"]) == 0
    out = capsys.readouterr().out
    assert "asked you on the deck: Add the staging credential" in out
    assert "asked; it is on the deck as plan-step:ss:creds" in out
    assert cli.main(["plan", "show", "ss", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [p["state"] for p in data["parts"]] == ["dispatched", "waiting", "waiting"]


def test_mm_plan_add_prints_the_refusal_and_exits_nonzero(conn, tmp_path, capsys):
    raw = _sample(tmp_path)
    raw["parts"][1]["stack_on"] = "B"
    path = _write(tmp_path, raw)
    assert cli.main(["plan", "add", "--key", "x", "--title", "T", "--file", str(path)]) == 1
    assert "part B is stacked on itself" in capsys.readouterr().err


def test_mm_plan_with_a_run_id_still_prints_the_rollout_order(conn, capsys):
    run = store.create_run(conn, "r")
    first = store.add_task(conn, run_id=run, title="one")
    second = store.add_task(conn, run_id=run, title="two")
    store.add_dependency(conn, second, first)
    assert cli.main(["plan", str(run)]) == 0
    assert f"rollout order: {first} -> {second}" in capsys.readouterr().out


def test_the_supervisor_heartbeat_starts_ready_parts_off_its_accept_loop(conn, tmp_path, fake):
    from middle_manager.supervisor.server import SupervisorServer

    _add(conn, tmp_path, _sample(tmp_path))
    plan_parts.approve(conn, "saved-searches")
    srv = SupervisorServer()
    srv._tick_plans()
    assert srv._plan_thread is not None
    srv._plan_thread.join(timeout=10)
    assert [c[0] for c in fake.calls] == ["A"]
    _pass_review(conn, _part_row(conn, "A")["task_id"])
    srv._tick_plans()  # within the minute: no second pass
    assert [c[0] for c in fake.calls] == ["A"]
