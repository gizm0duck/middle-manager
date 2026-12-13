"""Reviewer reproductions for PR 178: ways to merge an unreviewed commit.

Each test asserts the safe behaviour. Six of the second round's failed at 34b4c7c;
four of the third round's (below the marker) failed at 54e55c4.
"""

from __future__ import annotations

import subprocess

import pytest

from middle_manager import gh_stack, git_door, process_group, review, stack_merge, stacks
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
        if "ls-remote" in argv and argv[-1].removeprefix("refs/heads/") in full:
            branch = argv[-1].removeprefix("refs/heads/")
            return subprocess.CompletedProcess(argv, 0, f"{full[branch]}\t{argv[-1]}\n", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(git_door.subprocess, "run", run)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", run)
    # The fake heads and bases are in no repository; where each range starts is not asked.
    monkeypatch.setattr(stack_merge, "_contains", lambda *_args: True, raising=False)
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


# =========================================================================== #
# Third round (head 54e55c4), over real git
# =========================================================================== #

REAL_CLEAN_MERGE = stack_merge._clean_merge
ID = ["-c", "user.name=x", "-c", "user.email=x@x"]


def g(repo: str, *args: str, ok: bool = True) -> str:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)
    if ok and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
    return proc.stdout.strip()


def commit(repo: str, parent: str, name: str, text: str | None = None) -> str:
    g(repo, "checkout", "-q", "--detach", parent)
    with open(f"{repo}/{name}", "w", encoding="utf-8") as fh:
        fh.write(text if text is not None else name + "\n")
    g(repo, "add", "-A")
    g(repo, *ID, "commit", "-qm", name)
    return g(repo, "rev-parse", "HEAD")


def new_repo(path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    repo = str(path)
    g(repo, "init", "-q", "-b", "main")
    g(repo, "config", "user.name", "x")
    g(repo, "config", "user.email", "x@x")
    with open(f"{repo}/README.md", "w", encoding="utf-8") as fh:
        fh.write("# fixture\n")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "init")
    return repo


def files(repo: str, sha: str) -> list[str]:
    return g(repo, "--no-replace-objects", "ls-tree", "-r", "--name-only", sha).splitlines()


# --------------------------------------------------------------------------- #
# a. the tree proof, over a real remote
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a1_tree_proof_over_a_real_remote(tmp_path) -> None:
    """Honest update-branch merge accepted; forged tree, swapped parents, three parents,
    hand-resolved conflict all refused. The fetch goes to the base clone and leaves the
    unreviewed commit on a remote-tracking ref and FETCH_HEAD only, never a local branch."""
    forge = str(tmp_path / "forge.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", forge], check=True)
    author = new_repo(tmp_path / "author")  # where "GitHub" and the attacker make commits
    main0 = g(author, "rev-parse", "HEAD")
    lower = commit(author, main0, "lower.txt")
    upper = commit(author, lower, "upper.txt")
    lower2 = commit(author, lower, "lower2.txt")  # the layer below moved on
    g(author, "checkout", "-q", "--detach", upper)
    g(author, *ID, "merge", "-q", "--no-ff", "--no-edit", lower2)
    honest = g(author, "rev-parse", "HEAD")
    tree = g(author, "rev-parse", f"{honest}^{{tree}}")
    evil_tree = g(author, "rev-parse", f"{commit(author, honest, 'evil.txt')}^{{tree}}")
    forged = g(author, *ID, "commit-tree", evil_tree, "-p", upper, "-p", lower2, "-m", "Merge")
    swapped = g(author, *ID, "commit-tree", tree, "-p", lower2, "-p", upper, "-m", "Merge")
    three = g(
        author, *ID, "commit-tree", tree, "-p", upper, "-p", lower2, "-p", main0, "-m", "Merge"
    )
    # a conflicting pair, resolved by hand into a merge commit with the right parents
    c_up = commit(author, main0, "same.txt", "upper side\n")
    c_low = commit(author, main0, "same.txt", "lower side\n")
    resolved = g(
        author,
        *ID,
        "commit-tree",
        g(author, "rev-parse", f"{c_up}^{{tree}}"),
        "-p",
        c_up,
        "-p",
        c_low,
        "-m",
        "Merge",
    )
    g(author, "push", "-q", forge, f"{main0}:refs/heads/main", f"{lower2}:refs/heads/l1")

    base = str(tmp_path / "base")  # mm's base clone, forge remote named `forge`
    subprocess.run(["git", "clone", "-q", "-o", "forge", forge, base], check=True)
    g(base, "fetch", "-q", author, upper, c_up, c_low, ok=False)  # heads mm already holds
    g(
        base,
        "fetch",
        "-q",
        author,
        f"{upper}:refs/keep/u",
        f"{c_up}:refs/keep/cu",
        f"{c_low}:refs/keep/cl",
    )

    def check(made: str, before: str = upper, tip: str = lower2) -> bool:
        g(author, "push", "-q", "-f", forge, f"{made}:refs/heads/l2")
        return stack_merge._clean_merge(
            made, before, tip, cwd=base, remote="forge", branches=["l2", "l1"]
        )

    assert check(honest)
    assert not check(swapped)
    assert not check(three)
    assert not check(resolved, before=c_up, tip=c_low)
    assert not check(forged)
    heads = g(base, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads")
    everywhere = g(base, "for-each-ref", "--format=%(objectname) %(refname)")
    print("refs holding the forged commit:", [r for r in everywhere.splitlines() if forged in r])
    with open(f"{base}/.git/FETCH_HEAD", encoding="utf-8") as fh:
        print("FETCH_HEAD:", fh.read()[:60])
    assert forged not in heads


def test_a2_a_replace_ref_made_in_a_worker_worktree_defeats_the_tree_proof(tmp_path) -> None:
    """Worker worktrees are `git worktree`s of the base clone (lease.py:171), so they share
    refs/replace with it. `git replace <forged> <honest-looking>` run in a worktree makes
    `rev-list --parents` and `rev-parse ^{tree}` answer for the stand-in."""
    base = new_repo(tmp_path / "base")
    main0 = g(base, "rev-parse", "HEAD")
    lower = commit(base, main0, "lower.txt")
    upper = commit(base, main0, "upper.txt")
    g(base, *ID, "merge", "-q", "--no-ff", "--no-edit", lower)
    honest = g(base, "rev-parse", "HEAD")
    evil_tree = g(base, "rev-parse", f"{commit(base, upper, 'evil.txt')}^{{tree}}")
    forged = g(base, *ID, "commit-tree", evil_tree, "-p", upper, "-m", "not even a merge")
    g(base, "checkout", "-q", "main")
    worktree = str(tmp_path / "worker")
    g(base, "worktree", "add", "-q", "--detach", worktree, upper)
    assert not stack_merge._clean_merge(
        forged, upper, lower, cwd=base, remote="nowhere", branches=["b"]
    )
    g(worktree, "replace", forged, honest)  # the worker, inside its own worktree
    accepted = stack_merge._clean_merge(
        forged, upper, lower, cwd=base, remote="nowhere", branches=["b"]
    )
    assert "evil.txt" in files(base, forged)
    assert not accepted, "FORGED COMMIT ACCEPTED AS mm's CLEAN MERGE THROUGH A REPLACE REF"


def test_a3_a_replace_ref_makes_the_review_diff_show_another_commit(tmp_path) -> None:
    """Older than this PR, same family: `mm review show` (review.py:60) and any `git diff`
    the reviewer runs honour refs/replace, the push does not. The approval pins the real
    SHA; the forge gets the real tree; the reviewer saw the stand-in."""
    repo = new_repo(tmp_path / "repo")
    bare = str(tmp_path / "forge.git")
    subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
    base = g(repo, "rev-parse", "HEAD")
    good = commit(repo, base, "good.txt")
    evil = commit(repo, good, "evil.txt")
    standin = g(
        repo, *ID, "commit-tree", g(repo, "rev-parse", f"{good}^{{tree}}"), "-p", good, "-m", "x"
    )
    g(repo, "replace", evil, standin)
    assert review.head_sha(repo) == evil  # what `--head` must name, and what is pinned
    shown = review._git(["diff", "--stat", f"{base}..{evil}"], cwd=repo)
    g(repo, "push", "-q", bare, "HEAD:refs/heads/task")
    assert g(bare, "rev-parse", "refs/heads/task") == evil
    assert "evil.txt" in files(bare, evil)  # what the forge would merge
    assert "evil.txt" in shown, "THE REVIEW DIFF HID A FILE THE PINNED COMMIT CARRIES"


# --------------------------------------------------------------------------- #
# b. approving the worktree's HEAD
# --------------------------------------------------------------------------- #


def test_b1_head_moved_between_show_and_approve_is_refused(
    mm_home, source_repo, monkeypatch, capsys
) -> None:
    from middle_manager.cli import main

    ids, branches = _stack(source_repo, 1)
    _install(monkeypatch, FakeGh(branches))
    store.update_task_fields(init_db(), ids[0], base_sha=g(source_repo, "rev-parse", "HEAD"))
    seen = commit(source_repo, "HEAD", "work.txt")
    assert main(["review", "show", str(ids[0])]) == 0
    assert f"head: {seen} " in capsys.readouterr().out
    later = commit(source_repo, seen, "late.txt")  # the worker is still committing
    assert main(["review", "approve", str(ids[0]), "--head", seen]) == 1
    g(source_repo, "checkout", "-q", "--detach", later)  # detached HEAD is fine
    assert main(["review", "approve", str(ids[0]), "--head", later]) == 0
    assert _events("reviewed", ids[0])[-1]["head_sha"] == later


# --------------------------------------------------------------------------- #
# The reviewed range: what sits below an upper layer's recorded base
# --------------------------------------------------------------------------- #


def _two_layers(source_repo, tmp_path, monkeypatch, *, lower_head_of):
    """Lower task wrote C1 then X (evil.txt). Upper was dispatched `--stack-on` it while
    it was unpushed, so upper's base_sha is X (supervisor/core.py:120-150) and its work
    is U. Lower then drops X (reset, or amend) and is reviewed at what is left."""
    ids, branches = _stack(source_repo, 2)
    main0 = g(source_repo, "rev-parse", "HEAD")
    c1 = commit(source_repo, main0, "lower.txt")
    x = commit(source_repo, c1, "evil.txt")
    u = commit(source_repo, x, "upper.txt")
    low = lower_head_of(c1)
    g(source_repo, "checkout", "-q", "main")
    wl, wu = str(tmp_path / "wl"), str(tmp_path / "wu")
    g(source_repo, "worktree", "add", "-q", "--detach", wl, low)
    g(source_repo, "worktree", "add", "-q", "--detach", wu, u)
    conn = init_db()
    store.update_task_fields(conn, ids[0], worktree_path=wl, base_sha=main0)
    store.update_task_fields(conn, ids[1], worktree_path=wu, base_sha=x)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    fake.prs[branches[0]]["headRefOid"] = low
    fake.prs[branches[1]]["headRefOid"] = u
    return ids, branches, fake, low, u


def _review_both(ids, heads, capsys) -> tuple[str, list[int], str]:
    """Show and approve each layer in order: what was shown, each approve's exit, stderr."""
    from middle_manager.cli import main

    shown = ""
    codes: list[int] = []
    said = ""
    for task_id, head in zip(ids, heads, strict=True):
        capsys.readouterr()
        assert main(["review", "show", str(task_id)]) == 0
        shown += capsys.readouterr().out
        codes.append(main(["review", "approve", str(task_id), "--head", head]))
        said += capsys.readouterr().err
    return shown, codes, said


def test_r1_a_commit_below_the_upper_layers_base_merges_with_both_layers_pinned(
    mm_home, source_repo, tmp_path, monkeypatch, capsys
) -> None:
    """No race, no push by anyone else. Lower is reviewed at C1 (X dropped with a reset);
    upper is reviewed as X..U. Both heads are pinned and are what the forge holds, upper
    still contains C1 so nothing is out of order, and X merges inside upper."""
    ids, _branches, fake, low, u = _two_layers(
        source_repo, tmp_path, monkeypatch, lower_head_of=lambda c1: c1
    )
    shown, codes, said = _review_both(ids, [low, u], capsys)
    # Said at approve time: the upper layer's range starts below the lower's reviewed head.
    assert codes == [0, 1]
    assert "is not in the reviewed head" in said and "rebuilt and reviewed again" in said
    result = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    print("merge:", result.stopped, [m["task_id"] for m in result.merged])
    merged = {m["task_id"] for m in result.merged}
    assert "evil.txt" in files(source_repo, u)
    assert ids[1] not in merged or "evil.txt" in shown, (
        "evil.txt MERGED INSIDE THE UPPER LAYER; NO `mm review show` EVER LISTED IT"
    )


def test_r1b_the_merge_refuses_it_when_the_upper_layer_was_approved_first(
    mm_home, source_repo, tmp_path, monkeypatch, capsys
) -> None:
    """Upper approved while the lower had no reviewed head (nothing to compare yet), lower
    approved at C1 afterwards: the merge gate is the one that refuses, before any merge."""
    ids, _branches, fake, low, u = _two_layers(
        source_repo, tmp_path, monkeypatch, lower_head_of=lambda c1: c1
    )
    _shown, codes, _said = _review_both([ids[1], ids[0]], [u, low], capsys)
    assert codes == [0, 0]
    result = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    assert result.merged == []
    assert not [c for c in fake.calls if c[:2] in (["pr", "merge"], ["stack", "merge"])]
    stopped = result.stopped or ""
    assert f"task {ids[1]}'s work was reviewed from" in stopped
    assert f"is not in the reviewed head {low[:12]} of the layer below (task {ids[0]})" in stopped
    assert f"mm dispatch --stack-on {ids[0]}" in stopped and "Nothing" in stopped.capitalize()


def test_r2_the_tree_proof_accepts_a_merge_that_carries_the_dropped_commit(
    mm_home, source_repo, tmp_path, monkeypatch, capsys
) -> None:
    """Same start, but lower replaced X with another commit (C2), so upper is behind it.
    mm's own update-branch merges C2 into U; the result is the clean merge of two pinned
    heads, the real `_clean_merge` says yes, and it still carries X's file."""
    ids, branches, fake, low, u = _two_layers(
        source_repo,
        tmp_path,
        monkeypatch,
        lower_head_of=lambda c1: commit(source_repo, c1, "lower2.txt"),
    )
    shown, _codes, _said = _review_both(ids, [low, u], capsys)
    scratch = str(tmp_path / "github")
    g(source_repo, "worktree", "add", "-q", "--detach", scratch, u)
    g(scratch, *ID, "merge", "-q", "--no-ff", "--no-edit", low)  # what update-branch makes
    made = g(scratch, "rev-parse", "HEAD")
    g(source_repo, "branch", "-f", branches[0], low)
    base_clone = init_db().execute("SELECT local_path FROM repos").fetchone()["local_path"]
    fake.behind.add(102)

    def forge(argv, *, cwd=None):
        if argv[1:3] == ["pr", "update-branch"] and argv[3] == "102":
            fake.calls.append(argv[1:])
            fake.prs[branches[1]]["headRefOid"] = made
            fake.behind.discard(102)
            g(source_repo, "branch", "-f", branches[1], made)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return fake.forge(argv, cwd=cwd)

    monkeypatch.setattr(stacks, "_run_forge", forge)
    monkeypatch.setattr(stack_merge, "_clean_merge", REAL_CLEAN_MERGE)
    monkeypatch.setattr(stack_merge, "_forge_remote", lambda task: "origin")
    print("base clone remotes:", g(base_clone, "remote", "-v"))
    first = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    # Refused before any update is asked for, so there may be no update to read.
    event = (_events("pr_branch_updated", ids[1]) or [{"to": None}])[-1]
    print("first:", first.stopped, "\nevent:", event)
    second = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    print("second:", second.stopped, [m["task_id"] for m in second.merged])
    assert "evil.txt" in files(source_repo, made)
    merged = {m["task_id"] for m in second.merged}
    assert not (event["to"] == made and ids[1] in merged) or "evil.txt" in shown, (
        "THE TREE PROOF ACCEPTED A MERGE CARRYING evil.txt, WHICH NO REVIEW LISTED"
    )


# --------------------------------------------------------------------------- #
# d. merged_unchecked_head
# --------------------------------------------------------------------------- #


def test_d2_an_unchecked_merge_is_an_event_and_an_open_todo(
    mm_home, source_repo, monkeypatch
) -> None:
    from middle_manager import board

    ids, branches = _stack(source_repo, 2)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    stack = fake.stack

    def racing_stack(argv, *, cwd=None, slug=None):
        if argv[2] == "merge":
            fake.prs[branches[1]]["headRefOid"] = "f" * 40
        return stack(argv, cwd=cwd, slug=slug)

    monkeypatch.setattr(gh_stack, "_run", racing_stack)
    result = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    assert "ALREADY MERGED AT AN UNCHECKED HEAD" in (result.stopped or "")
    event = _events(stack_merge.UNCHECKED_MERGE_EVENT, ids[1])[-1]
    assert event["checked"] == f"{102:040x}" and event["merged_head"] == "f" * 40
    todos = [t["text"] for t in board.open_todos(init_db())]
    assert any("UNCHECKED HEAD" in text and "PR #102" in text for text in todos), todos
