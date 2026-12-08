"""The merge card: which delivered changes get one, what it shows, and what an answer does."""

from __future__ import annotations

import json
import math
import re
import subprocess
from datetime import UTC, datetime

import pytest

from conftest import make_git_repo
from middle_manager import deck, deck_page, final_report, merge_card
from middle_manager.config import MERGE_OFF, MMConfig, save_config
from middle_manager.state import init_db, store
from test_final_report import GOOD, PNG


def _git(path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _delivered(conn, tmp_path, *, name="wt", title="Saved searches", report=GOOD, pr=41):
    root = tmp_path / name
    worktree = make_git_repo(root)
    base = _git(worktree, "rev-parse", "HEAD")
    (root / "search.py").write_text("one\ntwo\n")
    shots = root / "shots"
    shots.mkdir()
    (shots / "before.png").write_bytes(PNG)
    (shots / "after.png").write_bytes(PNG)
    _git(worktree, "add", "search.py")
    _git(worktree, "commit", "-qm", "work")
    head = _git(worktree, "rev-parse", "HEAD")
    repo = store.get_repo(conn, "web-app")
    repo_id = (
        repo["id"]
        if repo
        else store.add_repo(
            conn, name="web-app", origin="/o", local_path="/l", default_branch="main", base_sha=base
        )
    )
    run_id = store.create_run(conn, "saved searches")
    task_id = store.add_task(conn, run_id=run_id, title=title, repo_id=repo_id)
    store.update_task_fields(
        conn, task_id, worktree_path=worktree, branch=f"mm/{name}", base_sha=base
    )
    if report is not None:
        final_report.file_report(task_id, report, conn=conn)
    conn.execute(
        "INSERT INTO reviews (task_id, base_sha, head_sha, verdict, findings, created_at) "
        "VALUES (?, ?, ?, 'approved', '', '2026-12-01T00:00:00+00:00')",
        (task_id, base, head),
    )
    conn.commit()
    store.set_task_status(conn, task_id, "delivered")
    store.append_event(
        conn,
        kind="delivered",
        payload={
            "task_id": task_id,
            "head_sha": head,
            "pr_url": f"https://example.test/acme/web-app/pull/{pr}" if pr else None,
            "pr_exists": bool(pr),
        },
        run_id=run_id,
        task_id=task_id,
    )
    return task_id


def _allow_merge(allowed: bool = True) -> None:
    cfg = MMConfig()
    cfg.authority.merge = allowed
    save_config(cfg)


def _merge_keys(conn) -> list[str]:
    return [c.key for c in deck.open_cards(conn) if c.key.startswith("merge:")]


# --------------------------------------------------------------------------- the source


def test_only_delivered_open_unmerged_pull_requests_get_a_merge_card(mm_home, tmp_path) -> None:
    _allow_merge()
    conn = init_db()
    shown = _delivered(conn, tmp_path, name="a")
    merged = _delivered(conn, tmp_path, name="b")
    store.update_task_fields(conn, merged, merged_sha="d" * 40)
    closed = _delivered(conn, tmp_path, name="c")
    merge_card.record_observation(conn, closed, {"pr": 41, "state": "CLOSED", "ci": "pass"})
    _delivered(conn, tmp_path, name="d", pr=None)  # pushed, no pull request
    unfinished = _delivered(conn, tmp_path, name="e")
    store.set_task_status(conn, unfinished, "worker_done")

    assert _merge_keys(conn) == [f"merge:{shown}"]
    card = deck.find(conn, f"merge:{shown}")
    assert card.kind == "merge" and card.repo == "web-app" and card.title == "Saved searches"
    assert [o.value for o in card.options] == ["merge", "independent-review", "send-back"]
    assert [o.recommended for o in card.options] == [True, False, False]


def test_answering_merge_records_consent_and_names_the_merge_command(mm_home, tmp_path) -> None:
    _allow_merge()
    conn = init_db()
    task_id = _delivered(conn, tmp_path)
    card, outcome, step = deck.answer(conn, f"merge:{task_id}", action="answer", value="merge")
    assert outcome.decision_id is not None
    decision = conn.execute(
        "SELECT * FROM decisions WHERE id = ?", (outcome.decision_id,)
    ).fetchone()
    assert decision["answer"] == "Merge it (merge)" and decision["task_id"] == task_id
    assert f"`mm stack merge {task_id}`" in step
    assert "PR #41" in step
    # Nothing merged: the task is still waiting, only the card is answered.
    assert store.get_task(conn, task_id)["merged_sha"] is None
    assert _merge_keys(conn) == []


def test_with_merge_authority_off_the_card_offers_the_user_merging_on_the_forge(
    mm_home, tmp_path
) -> None:
    """C7: with merging off (the default) the card never offers "Merge it" as if the
    manager will merge; the recommended option is the user merging on the forge."""
    for config in (None, False):
        if config is not None:
            _allow_merge(config)
        conn = init_db()
        task_id = _delivered(conn, tmp_path, name=f"off-{config}")
        card = deck.find(conn, f"merge:{task_id}")
        assert [o.value for o in card.options] == [
            "merge-on-forge",
            "independent-review",
            "send-back",
        ]
        assert card.options[0].recommended
        with pytest.raises(deck.CardError):
            deck.answer(conn, f"merge:{task_id}", action="answer", value="merge")


def test_answering_merge_on_forge_tells_the_manager_not_to_merge(mm_home, tmp_path) -> None:
    """C7: the next step after the user says they will merge names no merge command,
    no `mm config authority`, and leaves the recording to the heartbeat."""
    conn = init_db()
    task_id = _delivered(conn, tmp_path)
    _, outcome, step = deck.answer(
        conn, f"merge:{task_id}", action="answer", value="merge-on-forge"
    )
    assert outcome.decision_id is not None
    assert "Do not merge" in step and "heartbeat records the merge" in step
    assert "mm stack merge" not in step and "mm config authority" not in step


def test_a_merge_the_user_promised_comes_back_a_day_later_while_still_open(
    mm_home, tmp_path
) -> None:
    """C7 review: after "I'll merge it on the forge" the card is settled; if the pull
    request is still open a day later it comes back, and stops once the forge says
    merged or closed."""
    conn = init_db()
    task_id = _delivered(conn, tmp_path)
    key = f"merge:{task_id}"
    deck.answer(conn, key, action="answer", value="merge-on-forge")
    assert _merge_keys(conn) == []  # settled for now

    conn.execute("UPDATE cards SET updated_at = '2020-01-01T00:00:00+00:00' WHERE key = ?", (key,))
    conn.commit()
    # The forge was last asked before the promise, so the card cannot claim it is open.
    before = datetime(2019, 12, 31, tzinfo=UTC)
    merge_card.record_observation(conn, task_id, {"pr": 41, "state": "OPEN"}, now=before)
    assert _merge_keys(conn) == [key]
    card = deck.find(conn, key)
    assert card.title.startswith("You said you would merge it, and I have not seen it merge")

    # Once the forge has been asked since, an open pull request is "still open".
    merge_card.record_observation(conn, task_id, {"pr": 41, "state": "OPEN", "ci": "pass"})
    card = deck.find(conn, key)
    assert card.title.startswith("Still open, and you said you would merge it")

    merge_card.record_observation(conn, task_id, {"pr": 41, "state": "MERGED", "ci": "pass"})
    assert _merge_keys(conn) == []


def test_the_merge_off_sentence_names_one_remedy() -> None:
    """C7: one sentence everywhere; the user is never asked to run a command."""
    assert "on the forge" in MERGE_OFF and "`" not in MERGE_OFF


def test_send_back_and_independent_review_hold_the_merge(mm_home, tmp_path) -> None:
    conn = init_db()
    task_id = _delivered(conn, tmp_path)
    _, _, step = deck.answer(
        conn, f"merge:{task_id}", action="answer", value="send-back", note="rename the button"
    )
    assert "Do not merge PR #41" in step
    assert f"mm review request-changes {task_id} --findings 'rename the button'" in step

    other = _delivered(conn, tmp_path, name="other", pr=42)
    _, _, step = deck.answer(conn, f"merge:{other}", action="answer", value="independent-review")
    assert "Do not merge" in step and "second reviewer" in step


# --------------------------------------------------------------------------- the radar


def _rating(axis: str, level: str, reason: str = "because") -> dict:
    a = final_report.AXIS_BY_KEY[axis]
    return {
        "axis": axis,
        "label": a.label,
        "short": a.short,
        "level": level,
        "reason": reason,
        "adjusted": False,
        "worker_level": level,
        "worker_reason": reason,
    }


def test_the_radar_has_seven_axes_clockwise_from_noon_three_rings_and_titled_dots() -> None:
    levels = ["high", "low", "medium", "low", "low", "medium", "high"]
    svg = merge_card.radar_svg(
        [_rating(a.key, lv) for a, lv in zip(final_report.AXES, levels, strict=True)]
    )
    assert re.search(r'viewBox="0 0 \d+ \d+"', svg) and "width=" not in svg.split(">")[0]
    assert svg.count('class="merge-radar__ring"') == 3
    dots = re.findall(
        r'<g class="merge-radar__dot merge-radar__dot--(\w+)" tabindex="0".*?'
        r'<title>(.*?)</title><circle cx="([\d.]+)" cy="([\d.]+)"',
        svg,
    )
    assert len(dots) == 7
    tones = [d[0] for d in dots]
    assert tones == ["danger", "success", "warning", "success", "success", "warning", "danger"]
    assert dots[0][1] == "Blast radius: high — because"
    c = merge_card.RADAR_SIZE / 2
    r = merge_card.RADAR_RADIUS
    # Blast radius is high: straight up, on the outer ring.
    assert float(dots[0][2]) == pytest.approx(c) and float(dots[0][3]) == pytest.approx(c - r)
    # Behavior is low, one seventh of a turn clockwise, on the inner ring.
    angle = -math.pi / 2 + 2 * math.pi / 7
    assert float(dots[1][2]) == pytest.approx(c + r / 3 * math.cos(angle), abs=0.1)
    assert float(dots[1][3]) == pytest.approx(c + r / 3 * math.sin(angle), abs=0.1)
    assert float(dots[1][2]) > c  # clockwise: to the right of noon
    labels = re.findall(r'class="merge-radar__label"[^>]*>([^<]+)<', svg)
    assert labels[0] == "Blast radius" and labels[-1] == "Deps"


def test_an_adjusted_dot_says_so() -> None:
    ratings = [_rating(a.key, "low") for a in final_report.AXES]
    ratings[3].update(level="high", reason="not shown", adjusted=True)
    svg = merge_card.radar_svg(ratings)
    assert "merge-radar__dot--danger merge-radar__dot--adjusted" in svg
    assert "Evidence: high — not shown (adjusted by the manager; the worker said low)" in svg


# --------------------------------------------------------------------------- the page


def test_the_card_tells_the_story_with_pictures_and_facts(mm_home, tmp_path) -> None:
    conn = init_db()
    parent = _delivered(conn, tmp_path, name="parent", pr=40)
    task_id = _delivered(conn, tmp_path)
    store.update_task_fields(conn, task_id, stacked_on_task=parent)
    merge_card.record_observation(conn, task_id, {"pr": 41, "state": "OPEN", "ci": "pass"})
    page = deck_page.render(deck.open_cards(conn))

    card = page[page.index(f'data-key="merge:{task_id}"') :]
    card = card[: card.index("</article>")]
    assert "<span>Ready to merge</span>" in card
    assert ">PR #41<" in card and ">web-app<" in card
    assert "Let people keep a search and run it again later." in card
    assert "<li>A Save button on the results page.</li>" in card
    assert merge_card.text_html("a **bold** and *quiet* `**raw**` word") == (
        "<p>a <strong>bold</strong> and <em>quiet</em> <code>**raw**</code> word</p>"
    )
    assert card.count('<figure class="merge-shot"><img src="data:image/png;base64,') == 2
    assert "<strong>After</strong>: with the Save button" in card
    for fact in (
        "checks passing",
        "review pinned to the current head commit",
        "+2 −0",
        "stacked on #40",
    ):
        assert f"<li>{fact}</li>" in card
    assert "Not done" in card and "<p>Nothing.</p>" in card
    assert ".merge-card {" in page  # the kind's stylesheet is on the page once
    assert page.count("\n.merge-card {") == 1


def test_everything_the_worker_wrote_is_escaped(mm_home, tmp_path) -> None:
    hostile = (
        GOOD.replace(
            "Let people keep a search and run it again later.",
            "<script>alert(1)</script> and `<b>code</b>`",
        )
        .replace("touches the shared search store", '"><img src=x onerror=alert(2)>')
        .replace("with the Save button", "<svg onload=alert(3)>")
        .replace("Nothing.", "<iframe src=//example.test>")
    )
    conn = init_db()
    _delivered(conn, tmp_path, title="<b>title</b>", report=hostile)
    page = deck_page.render(deck.open_cards(conn))
    for raw in ("<script>alert", "<img src=x", "<svg onload", "<iframe", "<b>"):
        assert raw not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<code>&lt;b&gt;code&lt;/b&gt;</code>" in page
    assert "&quot;&gt;&lt;img src=x onerror=alert(2)&gt;" in page


def test_report_text_renders_as_markdown_with_its_headings_under_the_cards() -> None:
    out = merge_card.text_html(
        "## Detail\n1. one\n2. two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
        "See [PR](https://example.test/pr/1) and [x](javascript:alert(1)).\n"
        "![After: shot](shots/after.png)"
    )
    assert out.startswith("<h4>Detail</h4>")
    assert "<ol><li>one</li><li>two</li></ol>" in out and "<td>1</td>" in out
    assert '<a href="https://example.test/pr/1" rel="noreferrer">PR</a>' in out
    assert 'href="javascript' not in out and "shots/after.png" not in out


def test_a_delivery_without_a_report_still_gets_a_card_that_says_so(mm_home, tmp_path) -> None:
    conn = init_db()
    _delivered(conn, tmp_path, report=None)
    page = deck_page.render(deck.open_cards(conn))
    assert "No final report was filed for the delivered commit" in page
    assert '<svg class="merge-radar__svg"' not in page


def test_watch_keeps_its_last_look_at_each_pull_request(mm_home, tmp_path, monkeypatch) -> None:
    from middle_manager import watch

    conn = init_db()
    task_id = _delivered(conn, tmp_path)
    monkeypatch.setattr(
        watch,
        "_pr_states",
        lambda conn, **kw: (
            [
                {
                    "known": True,
                    "pr": 41,
                    "state": "MERGED",
                    "ci": "pass",
                    "task_id": task_id,
                    "branch": "mm/wt",
                    "merged": False,
                }
            ],
            [],
        ),
    )
    watch.tick(conn)
    seen = json.loads(store.get_task_env(conn, task_id, merge_card.OBSERVED_KEY))
    assert seen.pop("checked_at"), "a look records when it was taken"
    assert seen == {
        "pr": 41,
        "state": "MERGED",
        "ci": "pass",
    }
    assert _merge_keys(conn) == []
