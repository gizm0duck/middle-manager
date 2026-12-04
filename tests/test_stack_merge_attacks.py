"""Reviewer reproductions for PR 178, second round: ways to merge an unreviewed commit.

Each test asserts the safe behaviour; six of them failed at 34b4c7c.
"""

from __future__ import annotations

import subprocess

import pytest

from middle_manager import stack_merge, stacks
from middle_manager.state import init_db, store
from test_gh_stack import FakeGh, _events, _install, _no_sleep, _stack


def _git_head(path: str) -> str:
    return subprocess.run(
        ["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    ).stdout.strip()


def _delivered_with_pr(task_id: int, head: str) -> None:
    store.append_event(
        init_db(),
        kind="delivered",
        payload={"task_id": task_id, "head_sha": head, "pr_url": "https://x/pull/101"},
        task_id=task_id,
    )


# --------------------------------------------------------------------------- #
# A. update-branch exception
# --------------------------------------------------------------------------- #


def test_A1_evil_merge_commit_with_the_right_parents_is_not_trusted(
    mm_home, source_repo, monkeypatch
) -> None:
    """Attacker pushes their OWN merge commit [reviewed head, tip of layer below] with an
    arbitrary tree, between mm's read of the heads and GitHub acting on update-branch.
    `gh pr update-branch` then finds the branch up to date and exits 0; mm reads the new
    head, sees the right parents, records it, and the next `mm stack merge` merges it."""
    ids, branches = _stack(source_repo, 2)
    fake = FakeGh(branches)
    fake.behind.add(102)
    _install(monkeypatch, fake)
    reviewed = fake.prs[branches[1]]["headRefOid"]
    below = fake.prs[branches[0]]["headRefOid"]
    evil = "d" * 40
    forge = fake.forge

    def racing(argv, *, cwd=None):
        if argv[1:3] == ["pr", "update-branch"] and argv[3] == "102":
            fake.calls.append(argv[1:])
            fake.prs[branches[1]]["headRefOid"] = evil  # evil merge: right parents, any tree
            fake.parents[evil] = [reviewed, below]
            fake.behind.discard(102)
            return subprocess.CompletedProcess(argv, 0, "PR branch already up-to-date", "")
        return forge(argv, cwd=cwd)

    monkeypatch.setattr(stacks, "_run_forge", racing)
    first = stack_merge.merge_stack(ids[0], sleep=_no_sleep)
    print("first:", first.stopped)
    event = _events("pr_branch_updated", ids[1])[-1]
    print("event:", event)
    monkeypatch.setattr(stacks, "_run_forge", forge)
    second = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    print("second:", second.stopped, second.merged)
    assert event["to"] != evil, "EVIL MERGE COMMIT RECORDED AS mm's OWN UPDATE"
    assert fake.prs[branches[1]]["state"] == "OPEN", "EVIL MERGE COMMIT WAS MERGED"


def test_A3_base_of_an_upper_update_is_trusted_even_when_the_lower_update_was_not_confirmed(
    mm_home, source_repo, monkeypatch
) -> None:
    """Layer 2's update is not mm's (a push raced it), yet layer 3's update is confirmed
    against that unconfirmed head: layer 3 now carries layer 2's unreviewed commit and is
    accepted without a review of its own."""
    ids, branches = _stack(source_repo, 3)
    fake = FakeGh(branches)
    fake.behind.update({102, 103})
    _install(monkeypatch, fake)
    forge = fake.forge
    evil = "d" * 40

    def racing(argv, *, cwd=None):
        if argv[1:3] == ["pr", "update-branch"] and argv[3] == "102":
            fake.calls.append(argv[1:])
            fake.prs[branches[1]]["headRefOid"] = evil
            fake.parents[evil] = ["9" * 40]  # a plain unreviewed commit, not a base merge
            fake.behind.discard(102)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return forge(argv, cwd=cwd)

    monkeypatch.setattr(stacks, "_run_forge", racing)
    first = stack_merge.merge_stack(ids[0], sleep=_no_sleep)
    print("first:", first.stopped)
    two = _events("pr_branch_updated", ids[1])[-1]
    three = _events("pr_branch_updated", ids[2])[-1]
    print("layer2:", two, "\nlayer3:", three)
    assert two["to"] is None
    assert three["to"] is None, "LAYER 3 ACCEPTED ON TOP OF AN UNREVIEWED LAYER-2 HEAD"


# --------------------------------------------------------------------------- #
# B / delta: approving the forge head
# --------------------------------------------------------------------------- #


def test_B1_the_refusal_command_approves_a_forge_head_the_worktree_never_held(
    mm_home, source_repo, monkeypatch, capsys
) -> None:
    """Worktree at A (reviewed). B is pushed to the forge. The refusal prints `mm review
    approve N --head <B>`; pasting it, without the pull and `mm review show` steps before
    it, approves B pinned, and the next `mm stack merge` merges B. Nothing mm showed the
    manager contained B's diff."""
    from middle_manager.cli import main

    ids, branches = _stack(source_repo, 1)
    _delivered_with_pr(ids[0], f"{101:040x}")
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    pushed = "b" * 40
    fake.prs[branches[0]]["headRefOid"] = pushed
    stopped = stack_merge.merge_stack(ids[0], sleep=_no_sleep).stopped or ""
    print("refusal:", stopped)
    assert f"mm review approve {ids[0]} --head {pushed}" in stopped
    assert (
        stopped.index("pull --ff-only")
        < stopped.index("mm review show")
        < stopped.index("mm review approve")
    )
    capsys.readouterr()
    rc = main(["review", "approve", str(ids[0]), "--head", pushed])
    said = capsys.readouterr()
    print("approve rc:", rc, said.out, said.err)
    assert _git_head(source_repo) != pushed  # the worktree never held B
    result = stack_merge.merge_stack(ids[0], sleep=_no_sleep)
    print("merge:", result.stopped, result.merged)
    assert rc == 1, "APPROVED A FORGE HEAD THE WORKTREE IS NOT AT"
    assert fake.prs[branches[0]]["state"] == "OPEN", "UNSEEN FORGE HEAD WAS MERGED"


def test_B2_head_is_matched_in_full_not_by_a_seven_character_prefix(
    mm_home, source_repo, monkeypatch, capsys
) -> None:
    from middle_manager.cli import main

    ids, branches = _stack(source_repo, 1)
    _delivered_with_pr(ids[0], f"{101:040x}")
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    pushed = "b" * 40
    fake.prs[branches[0]]["headRefOid"] = pushed
    rc_forge = main(["review", "approve", str(ids[0]), "--head", pushed[:7]])
    rc_tree = main(["review", "approve", str(ids[0]), "--head", _git_head(source_repo)[:7]])
    print("forge prefix rc:", rc_forge, "worktree prefix rc:", rc_tree)
    event = _events("reviewed", ids[0])[-1]
    print("last reviewed event:", event)
    assert rc_forge == 1, "7-CHARACTER PREFIX OF THE FORGE HEAD RECORDED AS A PINNED APPROVAL"
    assert rc_tree == 1, "7-CHARACTER PREFIX OF THE WORKTREE HEAD RECORDED AS A PINNED APPROVAL"


def test_B3_approve_refuses_when_the_forge_cannot_be_read(
    mm_home, source_repo, monkeypatch, capsys
) -> None:
    from middle_manager.cli import main

    ids, branches = _stack(source_repo, 1)
    _delivered_with_pr(ids[0], f"{101:040x}")
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    monkeypatch.setattr(
        stacks,
        "_run_forge",
        lambda argv, cwd=None: subprocess.CompletedProcess(argv, 1, "", "HTTP 502"),
    )
    before = init_db().execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
    assert main(["review", "approve", str(ids[0]), "--head", "b" * 40]) == 1
    assert init_db().execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == before


def test_B4_approval_then_changes_requested_then_approval_merges_only_the_last(
    mm_home, source_repo, monkeypatch
) -> None:
    from conftest import approve_pinned

    ids, branches = _stack(source_repo, 1)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    conn = init_db()
    first = fake.prs[branches[0]]["headRefOid"]
    conn.execute(
        "INSERT INTO reviews (task_id, base_sha, head_sha, verdict, findings, note, created_at)"
        " VALUES (?, ?, ?, 'changes_requested', '', '', '2026-12-04T01:00:00+00:00')",
        (ids[0], "1" * 40, first),
    )
    conn.commit()
    approve_pinned(conn, ids[0], "b" * 40)
    still_a = stack_merge.merge_stack(ids[0], sleep=_no_sleep)
    assert "landed after review" in (still_a.stopped or ""), still_a.stopped
    assert fake.prs[branches[0]]["state"] == "OPEN"
    fake.prs[branches[0]]["headRefOid"] = "b" * 40
    assert stack_merge.merge_stack(ids[0], sleep=_no_sleep).stopped is None


# --------------------------------------------------------------------------- #
# C. pinning
# --------------------------------------------------------------------------- #


def test_C1_every_gh_pr_merge_carries_its_own_layers_full_head(
    mm_home, source_repo, monkeypatch
) -> None:
    ids, branches = _stack(source_repo, 3)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    result = stack_merge.merge_stack(ids[0], layer_by_layer=True, all_layers=True, sleep=_no_sleep)
    merges = [call for call in fake.calls if call[:2] == ["pr", "merge"]]
    print("layer-by-layer --all merged:", [m["task_id"] for m in result.merged], result.stopped)
    assert len(merges) == 3
    for number, call in zip((101, 102, 103), merges, strict=True):
        assert call[call.index("--match-head-commit") + 1] == f"{number:040x}"


def test_C2_atomic_three_layers_merge_in_one_command(mm_home, source_repo, monkeypatch) -> None:
    ids, branches = _stack(source_repo, 3)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    result = stack_merge.merge_stack(ids[2], sleep=_no_sleep)
    print("atomic merged:", [m["task_id"] for m in result.merged], result.stopped)
    assert [m["task_id"] for m in result.merged] == ids


def test_C3_an_unchecked_merge_leaves_a_record_not_only_a_line(
    mm_home, source_repo, monkeypatch
) -> None:
    ids, branches = _stack(source_repo, 2)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    from middle_manager import gh_stack

    stack = fake.stack

    def racing_stack(argv, *, cwd=None, slug=None):
        if argv[2] == "merge":
            fake.prs[branches[1]]["headRefOid"] = "f" * 40
        return stack(argv, cwd=cwd, slug=slug)

    monkeypatch.setattr(gh_stack, "_run", racing_stack)
    result = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    assert "ALREADY MERGED AT AN UNCHECKED HEAD" in (result.stopped or "")
    rows = (
        init_db()
        .execute("SELECT kind, payload FROM events WHERE task_id = ? ORDER BY id", (ids[1],))
        .fetchall()
    )
    kinds = [(row["kind"], row["payload"]) for row in rows]
    print(kinds[-2:])
    assert any("f" * 12 in payload for _kind, payload in kinds), (
        "NO EVENT RECORDS THAT THE LAYER MERGED AT AN UNCHECKED HEAD"
    )


def test_C4_bitbucket_push_between_the_reread_and_the_merge(
    mm_home, source_repo, monkeypatch
) -> None:
    """Bitbucket cannot pin. A push between the last re-read and `twg` merging lands;
    it must be reported loudly, stop `--all`, and (ideally) be recorded."""
    from middle_manager import forge

    ids, branches = _stack(source_repo, 2)
    full = {branches[0]: f"{101:040x}", branches[1]: f"{102:040x}"}
    state = {
        branch: {
            "number": 101 + i,
            "baseRefName": branches[i - 1] if i else "main",
            "state": "OPEN",
            "mergedAt": None,
            "headRefOid": full[branch][:12],
            "merged": False,
            "merge_commit": None,
            "url": "u",
        }
        for i, branch in enumerate(branches)
    }
    monkeypatch.setattr(forge, "is_bitbucket", lambda: True)
    monkeypatch.setattr(forge, "pull_request_for", lambda b, cwd=None, slug=None: dict(state[b]))
    monkeypatch.setattr(
        forge, "checks", lambda n, cwd=None, slug=None: [{"name": "build", "bucket": "pass"}]
    )
    monkeypatch.setattr(forge, "retarget", lambda *a, **k: None)
    merged: list[int] = []

    def merge(number, *, cwd=None, slug=None):
        pr = next(p for p in state.values() if p["number"] == number)
        if number == 101:
            pr["headRefOid"] = "f" * 12  # pushed after the re-read; Bitbucket merges it
        pr.update(state="MERGED", mergedAt="t", merged=True, merge_commit="a" * 40)
        merged.append(number)
        return None

    monkeypatch.setattr(forge, "merge", merge)
    real_run = subprocess.run

    def run(argv, **kwargs):
        if "ls-remote" in argv:
            branch = argv[-1].removeprefix("refs/heads/")
            return subprocess.CompletedProcess(argv, 0, f"{full[branch]}\t{argv[-1]}\n", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(stack_merge.subprocess, "run", run)
    result = stack_merge.merge_stack(ids[0], all_layers=True, sleep=_no_sleep)
    print("bitbucket:", result.stopped, merged)
    assert "ALREADY MERGED AT AN UNCHECKED HEAD" in (result.stopped or "")
    assert merged == [101]  # the layer above was not merged after the detection
    # And it is recorded, not only said, on this path too.
    recorded = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE kind = ? AND task_id = ?",
            (stack_merge.UNCHECKED_MERGE_EVENT, ids[0]),
        )
        .fetchall()
    )
    assert len(recorded) == 1 and '"pr": 101' in recorded[0]["payload"]


# --------------------------------------------------------------------------- #
# E / F. the recipe and old data
# --------------------------------------------------------------------------- #


def test_F1_an_approval_from_before_pinning_was_recorded_refuses_with_the_remedy(
    mm_home, source_repo, monkeypatch
) -> None:
    ids, branches = _stack(source_repo, 1)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    head = fake.prs[branches[0]]["headRefOid"]
    store.append_event(
        init_db(),
        kind="reviewed",
        payload={"task_id": ids[0], "verdict": "approved", "head_sha": head, "note": ""},
        task_id=ids[0],
    )
    stopped = stack_merge.merge_stack(ids[0], sleep=_no_sleep).stopped or ""
    print(stopped)
    assert f"mm review approve {ids[0]} --head {head}" in stopped
    assert fake.prs[branches[0]]["state"] == "OPEN"


@pytest.mark.parametrize("gone", ["removed", "none"])
def test_E1_a_layer_whose_worktree_is_gone_refuses_without_a_traceback(
    mm_home, source_repo, monkeypatch, capsys, tmp_path, gone
) -> None:
    from middle_manager.cli import main

    ids, branches = _stack(source_repo, 1)
    _delivered_with_pr(ids[0], f"{101:040x}")
    fake = FakeGh(branches)
    fake.prs[branches[0]]["headRefOid"] = "b" * 40
    _install(monkeypatch, fake)
    store.update_task_fields(
        init_db(), ids[0], worktree_path=str(tmp_path / "pruned") if gone == "removed" else None
    )
    result = stack_merge.merge_stack(ids[0], sleep=_no_sleep)
    print("merge refusal:", result.stopped)
    assert fake.prs[branches[0]]["state"] == "OPEN"
    for argv in (
        ["review", "show", str(ids[0])],
        ["review", "approve", str(ids[0]), "--head", "b" * 40],
    ):
        rc = main(argv)
        said = capsys.readouterr()
        print(argv[1], "rc:", rc, (said.err or said.out).strip()[:200])
