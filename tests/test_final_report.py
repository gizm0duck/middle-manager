"""A worker's final report: its shape, its binding to a commit, and the gates on it."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from conftest import fake_delivery_push, make_git_repo
from middle_manager import delivery, file_gate, final_report, pr_body
from middle_manager.cli import main
from middle_manager.state import init_db, store

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

RATINGS = """- Blast radius: medium — touches the shared search store
- Behavior: low — nothing visible until the flag is on
- Undo: low – a revert
- Evidence: medium - tests only, no end-to-end run
- Sensitivity: low: none
- Novelty: low — same pattern as the saved filters
- Dependencies: low — none"""

GOOD = f"""# Saved searches

## Intent
Let people keep a search and run it again later.

## What changed
- A Save button on the results page.
- A saved-searches list in the sidebar.

## Verified
`make test`: 312 passed.
![Before: the results page today](shots/before.png)
![After: with the Save button](shots/after.png)

## Risk
{RATINGS}
I kept the limit at fifty, as the brief asked.

## Not done
Nothing.
"""


def _problems(text: str) -> list[str]:
    with pytest.raises(final_report.ReportError) as caught:
        final_report.parse(text)
    return caught.value.problems


# --------------------------------------------------------------------------- parsing


def test_a_good_report_parses_into_five_sections_seven_ratings_and_pictures() -> None:
    report = final_report.parse(GOOD)
    assert list(report.sections) == list(final_report.HEADINGS)
    assert report.sections["Intent"] == "Let people keep a search and run it again later."
    assert {k: r.level for k, r in report.ratings.items()} == {
        "blast_radius": "medium",
        "behavior": "low",
        "undo": "low",
        "evidence": "medium",
        "sensitivity": "low",
        "novelty": "low",
        "dependencies": "low",
    }
    # Every dash a person types works as the separator.
    assert report.ratings["undo"].reason == "a revert"
    assert report.ratings["evidence"].reason == "tests only, no end-to-end run"
    assert report.ratings["sensitivity"].reason == "none"
    assert [(f.kind, f.caption) for f in report.figures] == [
        ("before", "the results page today"),
        ("after", "with the Save button"),
    ]
    assert report.risk_notes == "I kept the limit at fifty, as the brief asked."


def test_a_missing_heading_is_named() -> None:
    problems = _problems(GOOD.replace("## Not done\nNothing.\n", ""))
    assert problems == ["missing the '## Not done' heading"]


def test_an_empty_section_is_named_with_what_to_write() -> None:
    problems = _problems(GOOD.replace("Nothing.\n", ""))
    assert problems == ["'## Not done' is empty (write 'Nothing.' if nothing is left)"]


def test_an_unknown_or_repeated_heading_is_refused() -> None:
    assert "'## Notes' is not one of the five headings" in _problems(GOOD + "\n## Notes\nx\n")[0]
    assert "appears twice" in _problems(GOOD + "\n## Intent\nagain\n")[0]


def test_a_heading_inside_a_code_fence_is_text() -> None:
    report = final_report.parse(GOOD.replace("Nothing.", "```\n## Not a heading\n```"))
    assert "## Not a heading" in report.sections["Not done"]


def test_a_missing_rating_names_the_axis_and_its_scale() -> None:
    problems = _problems(GOOD.replace("- Dependencies: low — none\n", ""))
    assert problems == [
        "Risk: no rating for Dependencies; add '- Dependencies: low|medium|high — <why>' "
        "(none / updates a package / adds a package)"
    ]


def test_a_bad_level_a_missing_reason_and_a_long_reason_are_each_named() -> None:
    text = (
        GOOD.replace("Blast radius: medium", "Blast radius: huge")
        .replace("Behavior: low — nothing visible until the flag is on", "Behavior: low")
        .replace("Novelty: low — same pattern as the saved filters", "Novelty: low — " + "x" * 101)
    )
    problems = _problems(text)
    assert "Risk: Blast radius is rated 'huge'; use low, medium or high" in problems
    assert any(p.startswith("Risk: Behavior has no reason") for p in problems)
    assert "Risk: Novelty's reason is 101 characters; shorten it to 100 or fewer" in problems
    # A rating already named as wrong is not also reported as missing.
    assert not any("no rating for Blast radius" in p for p in problems)


def test_an_unknown_axis_and_a_repeated_axis_are_refused() -> None:
    assert (
        "'Speed' is not an axis"
        in _problems(GOOD.replace(RATINGS, RATINGS + "\n- Speed: high — x"))[0]
    )
    assert _problems(GOOD.replace(RATINGS, RATINGS + "\n- Undo: high — again")) == [
        "Risk: Undo is rated twice; keep one"
    ]


def test_the_refusal_shows_the_shape_to_copy() -> None:
    with pytest.raises(final_report.ReportError) as caught:
        final_report.parse("just some prose")
    message = str(caught.value)
    assert "text before the first heading" in message
    assert "- Blast radius: low|medium|high — narrow / few areas / shared code" in message


# --------------------------------------------------------------------------- binding


def _git(path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def task(mm_home, tmp_path):
    worktree = make_git_repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    (tmp_path / "wt" / "search.py").write_text("one\ntwo\nthree\n")
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-qm", "save searches")
    shots = tmp_path / "wt" / "shots"
    shots.mkdir()
    (shots / "before.png").write_bytes(PNG)
    (shots / "after.png").write_bytes(PNG)
    conn = init_db()
    repo_id = store.add_repo(
        conn, name="web-app", origin="/o", local_path="/l", default_branch="main", base_sha=base
    )
    run_id = store.create_run(conn, "saved searches")
    task_id = store.add_task(conn, run_id=run_id, title="Saved searches", repo_id=repo_id)
    store.update_task_fields(
        conn, task_id, worktree_path=worktree, branch="mm/saved", base_sha=base
    )
    return SimpleNamespace(id=task_id, conn=conn, worktree=worktree, path=tmp_path / "wt")


def test_a_filed_report_is_bound_to_the_head_with_its_line_counts_and_pictures(
    task, mm_home
) -> None:
    filed = final_report.file_report(task.id, GOOD, conn=task.conn)
    head = _git(task.worktree, "rev-parse", "HEAD")
    assert filed["head_sha"] == head and filed["figures"] == 2
    row = final_report.for_head(task.conn, task.id, head)
    assert (row["added"], row["removed"]) == (3, 0)
    stored = final_report.figures(row)
    assert [f["kind"] for f in stored] == ["before", "after"]
    assert all((mm_home / f["file"]).read_bytes() == PNG for f in stored)

    # A commit after filing leaves the report behind on the old head.
    (task.path / "more.py").write_text("x\n")
    _git(task.worktree, "add", ".")
    _git(task.worktree, "commit", "-qm", "more")
    new_head = _git(task.worktree, "rev-parse", "HEAD")
    assert final_report.for_head(task.conn, task.id, new_head) is None
    with pytest.raises(final_report.ReportError) as caught:
        final_report.require_report_at(task.conn, task.id, new_head)
    assert f"bound to {head[:8]}, not to {new_head[:8]}" in str(caught.value)
    assert f"`mm report {task.id} --file <markdown>`" in str(caught.value)


def test_pictures_outside_the_worktree_or_not_really_pictures_are_refused(task, tmp_path) -> None:
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(PNG)
    (task.path / "shots" / "after.png").write_bytes(b"not a png at all")
    text = GOOD.replace("shots/before.png", str(outside))
    with pytest.raises(final_report.ReportError) as caught:
        final_report.file_report(task.id, text, conn=task.conn)
    problems = caught.value.problems
    assert any("is outside the task's worktree" in p for p in problems)
    assert any("is not really a .png picture" in p for p in problems)
    assert final_report.latest(task.conn, task.id) is None


def test_mm_report_files_and_refuses_with_every_fix_listed(task, tmp_path, capsys) -> None:
    bad = tmp_path / "bad.md"
    bad.write_text(GOOD.replace("## Intent", "## Purpose"))
    assert main(["report", str(task.id), "--file", str(bad)]) == 1
    err = capsys.readouterr().err
    assert "'## Purpose' is not one of the five headings" in err
    assert "missing the '## Intent' heading" in err

    good = tmp_path / "good.md"
    good.write_text(GOOD)
    assert main(["report", str(task.id), "--file", str(good)]) == 0
    assert "final report #1 filed" in capsys.readouterr().out
    assert main(["report", str(task.id)]) == 0
    assert "Blast radius: medium — touches the shared search store" in capsys.readouterr().out


# --------------------------------------------------------------------------- the manager


def test_the_managers_risk_change_is_recorded_beside_the_workers_rating(task, capsys) -> None:
    final_report.file_report(task.id, GOOD, conn=task.conn)
    assert (
        main(
            [
                "review",
                "approve",
                str(task.id),
                "--risk",
                "evidence=high: no run against a real store",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "risk adjusted: evidence medium -> high (no run against a real store)" in out
    assert "Evidence: high — no run against a real store (adjusted by the manager" in out

    row = final_report.latest(task.conn, task.id)
    adj = task.conn.execute("SELECT * FROM risk_adjustments").fetchone()
    assert (adj["axis"], adj["worker_level"], adj["level"], adj["adjusted_by"]) == (
        "evidence",
        "medium",
        "high",
        "manager",
    )
    assert adj["review_id"] is not None
    evidence = next(
        r for r in final_report.effective_ratings(task.conn, row) if r["axis"] == "evidence"
    )
    assert evidence["adjusted"] and evidence["worker_reason"] == "tests only, no end-to-end run"


def test_a_bad_risk_change_or_no_report_leaves_no_approval(task, capsys) -> None:
    assert main(["review", "approve", str(task.id), "--risk", "speed=high: x"]) == 1
    assert "--risk wants" in capsys.readouterr().err
    assert main(["review", "approve", str(task.id), "--risk", "undo=high: x"]) == 1
    assert "has no final report" in capsys.readouterr().err
    assert task.conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


# --------------------------------------------------------------------------- delivery


def _fake_forge(monkeypatch, head: str, calls: list) -> None:
    def fake_run(argv, cwd=None):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="https://example.test/pr/7\n", stderr="")

    monkeypatch.setattr(delivery, "_run", fake_run)
    fake_delivery_push(monkeypatch, calls)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    monkeypatch.setattr(delivery, "head_sha", lambda wt: head)
    monkeypatch.setattr(delivery, "_pr_tool", lambda: "gh")
    # The worktree is a standalone repository with no forge remote (the forge is
    # faked above), so the secret-file gate asks that repository (".") instead;
    # the gate itself still runs.
    real_tips = file_gate.forge_tips
    monkeypatch.setattr(
        file_gate,
        "forge_tips",
        lambda wt, _remote, branches, **kw: real_tips(wt, ".", branches, **kw),
    )


@pytest.mark.strict_report
def test_delivery_refuses_without_a_report_at_the_approved_head(task, monkeypatch) -> None:
    calls: list = []
    _fake_forge(monkeypatch, _git(task.worktree, "rev-parse", "HEAD"), calls)
    with pytest.raises(delivery.DeliveryError) as caught:
        delivery.deliver(task.id)
    message = str(caught.value)
    assert message.startswith("refusing to deliver: task")
    assert f"`mm report {task.id} --file <markdown>`" in message
    assert not any(a[:2] == ["git", "push"] for a in calls)


@pytest.mark.strict_report
def test_delivery_opens_a_pull_request_whose_body_carries_the_report(task, monkeypatch) -> None:
    final_report.file_report(task.id, GOOD, conn=task.conn)
    calls: list = []
    _fake_forge(monkeypatch, _git(task.worktree, "rev-parse", "HEAD"), calls)
    delivery.deliver(task.id)
    argv = next(a for a in calls if a[:3] == ["gh", "pr", "create"])
    body = argv[argv.index("--body") + 1]
    headings = [line for line in body.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Intent",
        "## What changed",
        "## Verified",
        "## Risk",
        "## Not done",
        "## Stack",
    ]
    assert "Let people keep a search and run it again later." in body
    assert "| Blast radius | medium | touches the shared search store |" in body
    assert "(After picture: with the Save button)" in body
    assert "shots/after.png" not in body  # a local path means nothing on the forge
    assert "I kept the limit at fifty" in body


def test_the_pr_body_marks_a_managers_adjustment(task) -> None:
    final_report.file_report(task.id, GOOD, conn=task.conn)
    head = _git(task.worktree, "rev-parse", "HEAD")
    final_report.record_overrides(
        task.conn, task.id, head, ["undo=medium: needs a cache flush"], review_id=None
    )
    body = pr_body.compose(task.id, head_sha=head, conn=task.conn)
    assert "| Undo | medium (manager; worker said low) | needs a cache flush |" in body


def test_a_pr_body_without_a_report_says_so_under_risk(task) -> None:
    body = pr_body.compose(task.id, head_sha="c" * 40, conn=task.conn)
    assert "No final report with risk ratings was filed" in body
    assert "The worker flagged nothing as not done." in body
