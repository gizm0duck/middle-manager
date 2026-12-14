"""`mm worktree list` / `mm worktree prune`: see the slots, and get them back.

The dispatch disk floor refused work on 2026-09-02 while 20 GB sat in the
worktrees of tasks that were already delivered, with no command to reclaim them.
Reclamation has to be conservative: a full disk must never cost work that only
exists in a leased checkout.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import make_git_repo
from middle_manager import preflight, process_group, repos
from middle_manager.cli import main
from middle_manager.paths import worktree_pools_dir
from middle_manager.state import init_db, store
from middle_manager.worktree.lease import LeaseError, LeaseManager
from middle_manager.worktree.reclaim import (
    human_bytes,
    list_worktrees,
    managed_base_clones,
    orphan_slots,
    pool_roots,
    prune,
    reclaimable_bytes,
    remove_orphan_slot,
)


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(mm_home, source_repo):
    return repos.add_repo(source_repo)


def _lease_a_task(repo, *, status: str, title="work", merged: bool = True):
    """Create a task in ``status`` holding a real leased worktree.

    A ``delivered`` task is recorded as merged unless ``merged`` is False: prune
    treats a delivered task as finished only once its pull request is.
    """
    conn = init_db()
    run_id = store.create_run(conn, title)
    repo_row = store.get_repo(conn, repo.name)
    task_id = store.add_task(conn, run_id=run_id, title=title, repo_id=repo_row["id"])
    lease = LeaseManager("git").acquire(
        repo_path=repo_row["local_path"], repo_id=repo_row["id"], task_id=task_id
    )
    store.update_task_fields(
        conn,
        task_id,
        branch=lease.branch,
        worktree_path=lease.worktree_path,
        lease_id=lease.id,
        base_sha=lease.base_sha,
    )
    store.set_task_status(conn, task_id, status)
    if status == "delivered" and merged:
        store.update_task_fields(
            conn, task_id, merged_sha="a" * 40, merged_at="2026-12-01T00:00:00+00:00"
        )
    return task_id, lease


def _commit_in(worktree, name="local-only.txt"):
    Path(worktree, name).write_text("work that exists nowhere else\n")
    _git(worktree, "add", "-A")
    _git(worktree, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "local work")


def _events(task_id, kind):
    conn = init_db()
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


# --------------------------------------------------------------------------- #
# mm worktree list
# --------------------------------------------------------------------------- #


def test_list_reports_slot_task_status_branch_state_and_size(repo):
    delivered_id, delivered = _lease_a_task(repo, status="delivered")
    working_id, working = _lease_a_task(repo, status="in_progress")
    Path(working.worktree_path, "scratch.txt").write_text("uncommitted\n")

    entries = {e.task_id: e for e in list_worktrees()}
    assert set(entries) == {delivered_id, working_id}

    done = entries[delivered_id]
    assert done.slot == Path(delivered.worktree_path).name
    assert done.task_status == "delivered"
    assert done.branch == delivered.branch
    assert done.dirty is False
    assert done.size_bytes > 0
    assert done.reclaimable is True

    live = entries[working_id]
    assert live.dirty is True
    assert live.reclaimable is False
    assert "in_progress" in live.reason


def test_list_filters_by_repo(mm_home, tmp_path):
    first = repos.add_repo(make_git_repo(tmp_path / "one"))
    second = repos.add_repo(make_git_repo(tmp_path / "two"))
    _lease_a_task(first, status="delivered")
    _lease_a_task(second, status="delivered")

    assert [e.repo for e in list_worktrees("one")] == ["one"]
    assert len(list_worktrees()) == 2


def test_list_prints_a_table(repo, capsys):
    _lease_a_task(repo, status="delivered")
    assert main(["worktree", "list"]) == 0
    out = capsys.readouterr().out
    assert "SLOT" in out and "prunable" in out


# --------------------------------------------------------------------------- #
# mm worktree prune
# --------------------------------------------------------------------------- #


def test_prune_removes_a_finished_clean_worktree_and_releases_its_lease(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")

    res = prune()

    assert [r["task_id"] for r in res["removed"]] == [task_id]
    assert res["reclaimed_bytes"] > 0
    assert not Path(lease.worktree_path).exists()
    conn = init_db()
    assert conn.execute("SELECT status FROM leases WHERE id = ?", (lease.id,)).fetchone()[0] == (
        "released"
    )
    assert _events(task_id, "worktree_pruned")


def test_prune_keeps_the_branch_it_removed_the_worktree_for(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    repo_path = store.get_repo(init_db(), repo.name)["local_path"]
    prune()
    assert lease.branch in _git(repo_path, "branch", "--list", lease.branch)


def test_prune_skips_a_dirty_worktree_and_says_why(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    Path(lease.worktree_path, "unsaved.txt").write_text("not committed anywhere\n")

    res = prune()

    assert res["removed"] == []
    assert res["skipped"][0]["task_id"] == task_id
    assert res["skipped"][0]["dirty"] is True
    assert "uncommitted" in res["skipped"][0]["reason"]
    assert Path(lease.worktree_path).exists()


@pytest.mark.parametrize("evidence_dir", [None, "qa/receipts"])
def test_held_back_receipts_do_not_keep_a_finished_slot(repo, evidence_dir):
    """Finding A9: the auto-commit leaves mm's receipts untracked in the slot, and
    prune read them as uncommitted work, so the slot was never reclaimed."""
    if evidence_dir:
        repos.set_settings(repo.name, evidence_dir=evidence_dir)
    receipts = Path(evidence_dir or ".mm-evidence")
    task_id, lease = _lease_a_task(repo, status="delivered")
    Path(lease.worktree_path, receipts).mkdir(parents=True)
    Path(lease.worktree_path, receipts, "after.png").write_text("screenshot\n")
    Path(lease.worktree_path, receipts, "gate.txt").write_text("ok\n")

    entry = {e.task_id: e for e in list_worktrees()}[task_id]
    assert entry.dirty is False and entry.reclaimable is True
    assert f"2 receipt file(s) in {receipts}/" in entry.reason

    res = prune()

    assert [r["task_id"] for r in res["removed"]] == [task_id]
    assert not Path(lease.worktree_path).exists()


def test_a_file_a_user_rule_held_back_keeps_the_slot(repo, monkeypatch):
    """Only the evidence directory is ignored: a user who excludes `notes/` has the
    only copy of those files in the worktree."""
    monkeypatch.setenv("MM_AUTOCOMMIT_EXCLUDE", "notes/,*.log")
    task_id, lease = _lease_a_task(repo, status="delivered")
    Path(lease.worktree_path, "notes").mkdir()
    Path(lease.worktree_path, "notes", "todo.md").write_text("only copy\n")
    Path(lease.worktree_path, "run.log").write_text("only copy\n")

    res = prune()

    assert res["removed"] == []
    assert res["skipped"][0]["task_id"] == task_id
    assert res["skipped"][0]["dirty"] is True
    assert Path(lease.worktree_path, "notes", "todo.md").exists()
    assert Path(lease.worktree_path, "run.log").exists()


def test_prune_ignores_the_evidence_dir_the_task_was_dispatched_with(repo):
    """The repository's setting can change after dispatch; the auto-commit used the
    task's value, so prune must too."""
    from middle_manager import environment

    task_id, lease = _lease_a_task(repo, status="delivered")
    store.set_task_env(
        init_db(), task_id, environment.EVIDENCE_DIR_KEY, "qa/receipts", source="dispatch"
    )
    repos.set_settings(repo.name, evidence_dir="later")
    Path(lease.worktree_path, "qa", "receipts").mkdir(parents=True)
    Path(lease.worktree_path, "qa", "receipts", "gate.txt").write_text("ok\n")
    Path(lease.worktree_path, "later").mkdir()
    Path(lease.worktree_path, "later", "unsaved.md").write_text("only copy\n")

    entry = {e.task_id: e for e in list_worktrees()}[task_id]

    assert entry.evidence_dir == "qa/receipts"
    assert entry.dirty is True and entry.held_back == 1


def test_an_evidence_dir_stored_before_it_was_checked_is_not_trusted(mm_home, source_repo):
    """With `src` already in the repository row, prune removed a worktree holding
    an untracked `src/new_module.py`: the stored value was never checked again."""
    from middle_manager import environment

    Path(source_repo, "src").mkdir()
    Path(source_repo, "src", "app.py").write_text("tracked\n")
    _git(source_repo, "add", "src/app.py")
    _git(source_repo, "commit", "-qm", "src")
    repo = repos.add_repo(source_repo)
    store.update_repo_fields(init_db(), repo.name, evidence_dir="src")
    task_id, lease = _lease_a_task(repo, status="delivered")
    assert Path(lease.worktree_path, "src", "app.py").exists()
    Path(lease.worktree_path, "src", "new_module.py").write_text("only copy\n")

    entry = {e.task_id: e for e in list_worktrees()}[task_id]
    assert entry.evidence_dir == environment.DEFAULT_EVIDENCE_DIR

    res = prune()

    assert res["removed"] == []
    assert Path(lease.worktree_path, "src", "new_module.py").exists()


@pytest.mark.parametrize("value", ["/", ".", "./", "..", "../x", "/abs", "a//b"])
def test_an_unusable_recorded_evidence_dir_reads_as_the_default(repo, value):
    from middle_manager import environment

    task_id, lease = _lease_a_task(repo, status="delivered")
    store.set_task_env(init_db(), task_id, environment.EVIDENCE_DIR_KEY, value, source="dispatch")
    Path(lease.worktree_path, "top.txt").write_text("only copy\n")

    entry = {e.task_id: e for e in list_worktrees()}[task_id]

    assert entry.evidence_dir == environment.DEFAULT_EVIDENCE_DIR
    assert entry.dirty is True


def test_a_link_into_scratch_that_keeps_a_slot_is_named(repo, tmp_path):
    task_id, lease = _lease_a_task(repo, status="delivered")
    outside = tmp_path / "outside"
    outside.mkdir()
    Path(lease.worktree_path, "scratchlink").symlink_to(outside)

    res = prune()

    assert res["removed"] == []
    reason = res["skipped"][0]["reason"]
    assert "uncommitted changes" in reason and "scratchlink" in reason
    assert "link(s) into scratch space" in reason


def test_a_user_file_named_like_evidence_still_keeps_the_slot(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    Path(lease.worktree_path, "src", "receipts").mkdir(parents=True)
    Path(lease.worktree_path, "src", "receipts", "model.py").write_text("work\n")

    res = prune()

    assert res["removed"] == []
    assert res["skipped"][0]["dirty"] is True
    assert Path(lease.worktree_path).exists()


def test_prune_skips_a_worktree_holding_commits_no_remote_has(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path)

    res = prune()

    assert res["removed"] == []
    skipped = res["skipped"][0]
    assert skipped["unpushed_commits"] == 1
    assert "exist only here" in skipped["reason"]
    assert Path(lease.worktree_path).exists()


def test_prune_reclaims_a_worktree_once_its_commits_are_pushed(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path)
    _git(lease.worktree_path, "push", "--quiet", "origin", f"HEAD:{lease.branch}")

    res = prune()

    assert [r["task_id"] for r in res["removed"]] == [task_id]
    assert not Path(lease.worktree_path).exists()


def test_prune_leaves_unfinished_tasks_alone(repo):
    for status in ("in_progress", "worker_done", "blocked", "failed", "needs_recovery"):
        _lease_a_task(repo, status=status, title=status)

    res = prune()

    assert res["removed"] == []
    assert len(res["skipped"]) == 5
    assert all("not finished with" in s["reason"] for s in res["skipped"])


def test_prune_takes_every_terminal_status(repo):
    ids = [_lease_a_task(repo, status=s, title=s)[0] for s in ("delivered", "closed", "cancelled")]
    res = prune()
    assert sorted(r["task_id"] for r in res["removed"]) == sorted(ids)


def test_dry_run_changes_nothing_but_reports_the_bytes(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")

    res = prune(dry_run=True)

    assert res["dry_run"] is True
    assert [r["task_id"] for r in res["removed"]] == [task_id]
    assert res["reclaimed_bytes"] > 0
    assert Path(lease.worktree_path).exists(), "a dry run must not touch the disk"
    conn = init_db()
    assert conn.execute("SELECT status FROM leases WHERE id = ?", (lease.id,)).fetchone()[0] == (
        "active"
    )
    assert not _events(task_id, "worktree_pruned")


def test_prune_filters_by_repo(mm_home, tmp_path):
    first = repos.add_repo(make_git_repo(tmp_path / "one"))
    second = repos.add_repo(make_git_repo(tmp_path / "two"))
    _kept_id, kept = _lease_a_task(second, status="delivered")
    _lease_a_task(first, status="delivered")

    res = prune("one")

    assert [r["repo"] for r in res["removed"]] == ["one"]
    assert Path(kept.worktree_path).exists()


def test_prune_clears_a_lease_whose_worktree_is_already_gone(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    repo_path = store.get_repo(init_db(), repo.name)["local_path"]
    subprocess.run(
        ["git", "-C", repo_path, "worktree", "remove", "--force", lease.worktree_path],
        check=True,
        capture_output=True,
    )

    res = prune()

    assert [r["task_id"] for r in res["removed"]] == [task_id]
    conn = init_db()
    assert conn.execute("SELECT status FROM leases WHERE id = ?", (lease.id,)).fetchone()[0] == (
        "released"
    )


def test_cli_prune_dry_run_reports_and_leaves_the_slot(repo, capsys):
    _task_id, lease = _lease_a_task(repo, status="delivered")
    assert main(["worktree", "prune", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would remove" in out
    assert Path(lease.worktree_path).exists()


# --------------------------------------------------------------------------- #
# Orphans: slot directories on disk that no active lease owns
#
# The first real prune reclaimed nine backend slots while thirteen frontend slot
# directories — clean, delivered, about 10 GB — were invisible, because their
# leases had been released or were created by an earlier mm instance.
# --------------------------------------------------------------------------- #


def _base_clone(repo) -> str:
    return store.get_repo(init_db(), repo.name)["local_path"]


def _orphan_slot(repo, name: str, *, root: Path | None = None, nested: bool = False):
    """A pool slot on disk holding a real checkout that no lease ever recorded."""
    pool = root or worktree_pools_dir()
    pool.mkdir(parents=True, exist_ok=True)
    slot = pool / name
    checkout = slot / "repo" if nested else slot
    _git(_base_clone(repo), "worktree", "add", "-q", "-b", f"orphan/{name}", str(checkout), "HEAD")
    return slot, checkout


def _orphans(repo_filter=None):
    return {e.slot: e for e in orphan_slots(repo_filter)}


def test_orphaned_slots_are_found_with_branch_state_and_size(repo):
    slot, _checkout = _orphan_slot(repo, "clean-slot")

    entry = _orphans()["clean-slot"]

    assert entry.orphaned is True
    assert entry.task_id is None
    assert entry.repo == repo.name
    assert entry.branch == "orphan/clean-slot"
    assert entry.dirty is False
    assert entry.unpushed_commits == 0
    assert entry.size_bytes > 0
    assert entry.reclaimable is True
    assert "no active lease" in entry.reason
    assert slot.exists()


def test_a_dirty_orphan_is_reported_but_never_reclaimable(repo):
    _slot, checkout = _orphan_slot(repo, "dirty-slot")
    Path(checkout, "unsaved.txt").write_text("not committed anywhere\n")

    entry = _orphans()["dirty-slot"]

    assert entry.dirty is True
    assert entry.reclaimable is False
    assert "uncommitted" in entry.reason


def test_an_orphan_holding_an_unpushed_commit_is_never_reclaimable(repo):
    _slot, checkout = _orphan_slot(repo, "unpushed-slot")
    _commit_in(checkout)

    entry = _orphans()["unpushed-slot"]

    assert entry.unpushed_commits == 1
    assert entry.reclaimable is False
    assert "exist only here" in entry.reason


def test_a_leased_slot_is_never_also_reported_as_an_orphan(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")

    entries = list_worktrees()

    assert [e.task_id for e in entries if not e.orphaned] == [task_id]
    assert [e for e in entries if e.orphaned] == []
    assert Path(lease.worktree_path).exists()


def test_list_shows_leases_and_orphans_together(repo):
    _lease_a_task(repo, status="in_progress")
    _orphan_slot(repo, "clean-slot")

    entries = list_worktrees()

    assert len(entries) == 2
    assert sorted(e.orphaned for e in entries) == [False, True]


def test_treehouse_pool_roots_are_walked_for_every_registered_repo(repo, tmp_path, monkeypatch):
    """Treehouse names its pool root ``<repo>-<hash>`` and nests the checkout inside."""
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    root = home / f"{repo.name}-bbcd55"
    _orphan_slot(repo, "1", root=root, nested=True)

    assert root in pool_roots()
    entry = _orphans()["1"]
    assert entry.orphaned is True
    assert entry.checkout.endswith("/1/repo")
    assert entry.path == str(root / "1")
    assert entry.reclaimable is True


def test_orphans_filter_by_repo(mm_home, tmp_path):
    first = repos.add_repo(make_git_repo(tmp_path / "one"))
    second = repos.add_repo(make_git_repo(tmp_path / "two"))
    _orphan_slot(first, "from-one")
    _orphan_slot(second, "from-two")

    assert sorted(_orphans("one")) == ["from-one"]
    assert sorted(_orphans()) == ["from-one", "from-two"]


def test_prune_reclaims_a_clean_orphan_and_keeps_the_rest(repo):
    clean, _ = _orphan_slot(repo, "clean-slot")
    dirty, dirty_checkout = _orphan_slot(repo, "dirty-slot")
    Path(dirty_checkout, "unsaved.txt").write_text("not committed anywhere\n")
    held, held_checkout = _orphan_slot(repo, "unpushed-slot")
    _commit_in(held_checkout)

    res = prune()

    assert [r["path"] for r in res["removed"]] == [str(clean)]
    assert res["removed"][0]["orphaned"] is True
    assert res["removed"][0]["task_status"] == "orphaned"
    assert not clean.exists()
    assert dirty.exists() and held.exists()
    assert {Path(r["path"]).name for r in res["skipped"]} == {"dirty-slot", "unpushed-slot"}


def test_prune_removes_the_whole_treehouse_slot_not_just_the_checkout(repo, tmp_path, monkeypatch):
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    slot, checkout = _orphan_slot(repo, "1", root=home / f"{repo.name}-bbcd55", nested=True)

    prune()

    assert not checkout.exists()
    assert not slot.exists(), "the numbered slot directory is the space; it must go too"


def test_dry_run_leaves_an_orphan_on_disk(repo):
    slot, _ = _orphan_slot(repo, "clean-slot")

    res = prune(dry_run=True)

    assert [r["path"] for r in res["removed"]] == [str(slot)]
    assert slot.exists()


def test_prune_records_an_event_for_a_reclaimed_orphan(repo):
    _orphan_slot(repo, "clean-slot")
    prune()
    conn = init_db()
    payloads = [
        json.loads(r["payload"])
        for r in conn.execute(
            "SELECT payload FROM events WHERE kind = 'worktree_pruned'"
        ).fetchall()
    ]
    assert [p["orphaned"] for p in payloads] == [True]


def test_a_pool_directory_that_is_not_a_checkout_is_left_alone(repo):
    pool = worktree_pools_dir()
    pool.mkdir(parents=True, exist_ok=True)
    (pool / "not-a-worktree").mkdir()
    (pool / "not-a-worktree" / "notes.txt").write_text("someone's scratch dir\n")

    assert _orphans() == {}
    res = prune()
    assert res["removed"] == [] and res["skipped"] == []
    assert (pool / "not-a-worktree").exists()


# --------------------------------------------------------------------------- #
# Sitting in a pool root is not proof of ownership
#
# One treehouse home holds this instance's pools next to the user's own for the
# same repositories — acme-backend-58a49b is ours, -e5cc8b is theirs —
# and both match the same name glob. A clean, fully pushed personal worktree is
# the most reclaimable-looking thing on the disk and the least ours to take.
# --------------------------------------------------------------------------- #


def _their_pool_slot(source_repo, tmp_path, home, repo_name):
    """A pool root matching our name glob, holding a slot from someone else's clone."""
    theirs = tmp_path / "their-clone"
    subprocess.run(["git", "clone", "-q", source_repo, str(theirs)], check=True)
    root = home / f"{repo_name}-e5cc8b"  # same glob as ours, different hash
    root.mkdir(parents=True)
    slot = root / "1"
    _git(theirs, "worktree", "add", "-q", "-b", "their/work", str(slot / "repo"), "HEAD")
    return slot


def test_a_slot_from_a_clone_we_do_not_manage_is_never_reclaimable(
    repo, source_repo, tmp_path, monkeypatch
):
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    _orphan_slot(repo, "1", root=home / f"{repo.name}-58a49b", nested=True)
    theirs = _their_pool_slot(source_repo, tmp_path, home, repo.name)

    found = {e.path: e for e in orphan_slots()}
    mine = found[str(home / f"{repo.name}-58a49b" / "1")]
    yours = found[str(theirs)]

    assert mine.managed is True and mine.reclaimable is True
    # Clean, and every commit is on a remote — reclaimable by every rule but ownership.
    assert yours.managed is False
    assert yours.reclaimable is False
    assert "not managed by this instance" in yours.reason


def test_prune_removes_our_slot_and_does_not_touch_theirs(repo, source_repo, tmp_path, monkeypatch):
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    ours, _ = _orphan_slot(repo, "1", root=home / f"{repo.name}-58a49b", nested=True)
    theirs = _their_pool_slot(source_repo, tmp_path, home, repo.name)

    res = prune()

    assert [r["path"] for r in res["removed"]] == [str(ours)]
    assert not ours.exists()
    assert (theirs / "repo" / "README.md").exists(), "that is the user's own worktree"
    assert any("not managed by this instance" in r["reason"] for r in res["skipped"])


def test_removing_an_unmanaged_slot_is_refused_even_if_something_asks_directly(
    repo, source_repo, tmp_path, monkeypatch
):
    """The delete itself re-checks ownership; being reached at all is a bug, not a licence."""
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    theirs = _their_pool_slot(source_repo, tmp_path, home, repo.name)
    entry = next(e for e in orphan_slots() if e.path == str(theirs))

    with pytest.raises(LeaseError):
        remove_orphan_slot(entry)
    assert (theirs / "repo").exists()


def test_a_slot_whose_base_clone_is_gone_is_unmanaged(repo, tmp_path, monkeypatch):
    """No answer to "whose is it" is never treated as "ours"."""
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    slot, checkout = _orphan_slot(repo, "1", root=home / f"{repo.name}-58a49b", nested=True)
    shutil.rmtree(_base_clone(repo))

    entry = next(e for e in orphan_slots() if e.path == str(slot))

    assert entry.managed is False
    assert entry.reclaimable is False
    assert checkout.exists()


def test_a_repo_registered_outside_the_mm_home_owns_nothing(repo, tmp_path):
    """Ownership means a base clone under `.mm/repos/`, not any path in the table."""
    conn = init_db()
    conn.execute(
        "UPDATE repos SET local_path = ? WHERE name = ?", (str(tmp_path / "elsewhere"), repo.name)
    )
    conn.commit()
    assert managed_base_clones(conn) == {}


def test_cli_list_labels_unmanaged_slots_separately(
    repo, source_repo, tmp_path, monkeypatch, capsys
):
    home = tmp_path / "th"
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(home))
    _their_pool_slot(source_repo, tmp_path, home, repo.name)

    assert main(["worktree", "list"]) == 0
    out = capsys.readouterr().out

    assert "unmanaged" in out
    assert "never pruned" in out
    assert "0 B prunable" in out


def test_cli_list_labels_orphans(repo, capsys):
    _orphan_slot(repo, "clean-slot")
    assert main(["worktree", "list"]) == 0
    out = capsys.readouterr().out
    assert "orphaned" in out


# --------------------------------------------------------------------------- #
# The dispatch disk floor names the command and the space it would give back
# --------------------------------------------------------------------------- #


def test_disk_refusal_names_worktree_prune_and_what_it_would_reclaim(repo):
    _lease_a_task(repo, status="delivered")
    freeable = reclaimable_bytes()
    assert freeable > 0

    with pytest.raises(preflight.PreflightError) as exc:
        preflight.check_disk(floor_gb=10**9)

    message = str(exc.value)
    assert "mm worktree prune" in message
    assert human_bytes(freeable) in message
    assert "mm worktree list" in message


def test_disk_refusal_says_so_when_there_is_nothing_to_reclaim(repo):
    _lease_a_task(repo, status="in_progress")
    with pytest.raises(preflight.PreflightError) as exc:
        preflight.check_disk(floor_gb=10**9)
    assert "nothing to reclaim right now" in str(exc.value)


def test_a_du_cut_at_its_limit_is_an_unknown_size_and_walks_nothing(repo, monkeypatch, capsys):
    """A cut ``du`` never falls back to a walk with no limit: the size is unknown."""
    from middle_manager.worktree import reclaim

    _lease_a_task(repo, status="delivered")
    real_run = process_group.run
    walked: list[str] = []

    def du_cut(argv, **kwargs):
        if argv[0] == "du":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return real_run(argv, **kwargs)

    monkeypatch.setattr(process_group, "run", du_cut)
    monkeypatch.setattr(reclaim.os, "walk", lambda path, **kw: walked.append(path) or iter(()))

    [entry] = list_worktrees()
    assert entry.size_bytes is None and entry.reclaimable is True
    assert walked == []
    assert human_bytes(entry.size_bytes) == "unknown"

    # Every caller handles unknown: the list, the refusal hint and prune's totals.
    assert main(["worktree", "list"]) == 0
    listed = capsys.readouterr().out
    assert "unknown" in listed and "at least 0 B (1 size unknown) prunable" in listed
    with pytest.raises(preflight.PreflightError) as exc:
        preflight.check_disk(floor_gb=10**9)
    assert "would reclaim at least 0 B (1 size unknown)" in str(exc.value)
    res = prune(dry_run=True)
    assert res["reclaimed_bytes"] == 0 and res["reclaimed_unknown"] == 1
    assert walked == []


def test_prune_never_takes_a_slot_a_resumable_task_still_names(repo):
    """Task 158 (issue #58): lease released on failure, slot still on disk, task
    still resumable — prune called it an orphan and removed it."""
    task_id, lease = _lease_a_task(repo, status="failed")
    # The lease is handed back but the checkout stays on disk (a pooled slot).
    store.release_lease(init_db(), lease.id)

    res = prune()

    assert res["removed"] == []
    [skipped] = res["skipped"]
    assert skipped["task_id"] == task_id
    assert skipped["orphaned"] is True
    assert f"task {task_id} (failed)" in skipped["reason"]
    assert "can be resumed into it" in skipped["reason"]
    assert Path(lease.worktree_path).exists()

    # Once the task is over, the same slot is an ordinary clean orphan again.
    store.set_task_status(init_db(), task_id, "closed")
    res = prune()
    assert [r["path"] for r in res["removed"]] == [lease.worktree_path]


# --------------------------------------------------------------------------- #
# A release that leaves the slot on disk (issue #110)
# --------------------------------------------------------------------------- #


def _release_keeping_the_directory(monkeypatch):
    """Release the way `treehouse return` does: the lease ends, the pool keeps the slot."""

    def release(self, lease, *, repo_path, remove_branch=True):
        store.release_lease(init_db(), lease.id)

    monkeypatch.setattr(LeaseManager, "release", release)


def test_one_prune_deletes_a_slot_its_release_left_behind(repo, monkeypatch, capsys):
    task_id, lease = _lease_a_task(repo, status="delivered")
    _release_keeping_the_directory(monkeypatch)

    res = prune()

    assert [r["task_id"] for r in res["removed"]] == [task_id]
    assert not Path(lease.worktree_path).exists(), "a second prune must not be needed"
    assert res["reclaimed_bytes"] > 0
    assert prune()["removed"] == []


def test_a_slot_that_stays_on_disk_is_not_counted_as_reclaimed(repo, monkeypatch, capsys):
    task_id, lease = _lease_a_task(repo, status="delivered")
    _release_keeping_the_directory(monkeypatch)
    monkeypatch.setattr(
        "middle_manager.worktree.reclaim.remove_orphan_slot",
        lambda entry: (_ for _ in ()).throw(OSError("busy")),
    )

    assert main(["worktree", "prune"]) == 0
    out = capsys.readouterr().out
    assert Path(lease.worktree_path).exists()
    assert "not reclaimed" in out and "busy" in out
    assert "0 B reclaimed" in out


# --------------------------------------------------------------------------- #
# Delivered work whose pull request is still open
# --------------------------------------------------------------------------- #


def test_prune_keeps_a_delivered_slot_until_its_pull_request_merges(repo):
    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)

    res = prune()

    assert res["removed"] == []
    reason = res["skipped"][0]["reason"]
    assert "has not merged or closed" in reason and f"mm task close {task_id}" in reason
    assert f"mm deliver {task_id} --merged" in reason and "heartbeat" in reason
    assert Path(lease.worktree_path).exists()

    store.update_task_fields(
        init_db(), task_id, merged_sha="b" * 40, merged_at="2026-12-02T00:00:00+00:00"
    )
    assert [r["task_id"] for r in prune()["removed"]] == [task_id]


def test_prune_takes_a_delivered_slot_whose_pull_request_was_closed(repo, monkeypatch):
    from middle_manager import merge_card, stacks

    monkeypatch.setattr(
        stacks, "pull_request_for", lambda branch, **kw: {"number": 7, "state": "CLOSED"}
    )

    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    merge_card.record_observation(init_db(), task_id, {"pr": 7, "state": "CLOSED"})

    assert [r["task_id"] for r in prune()["removed"]] == [task_id]


def test_an_orphaned_slot_of_an_open_delivery_is_kept(repo):
    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    conn = init_db()
    conn.execute("UPDATE leases SET status = 'released' WHERE id = ?", (lease.id,))
    conn.commit()

    entry = _orphans()[Path(lease.worktree_path).name]

    assert entry.task_id == task_id
    assert entry.reclaimable is False
    assert "has not merged or closed" in entry.reason


def test_a_squash_merged_slot_is_reclaimed_once_the_merge_is_recorded(repo):
    """The branch's commits are on no remote after a squash and a branch delete."""
    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    _commit_in(lease.worktree_path)
    head = _git(lease.worktree_path, "rev-parse", "HEAD")
    store.append_event(
        init_db(), kind="delivered", payload={"head_sha": head, "pushed": True}, task_id=task_id
    )

    held = prune(dry_run=True)["skipped"][0]
    assert "has not merged or closed" in held["reason"]

    store.update_task_fields(
        init_db(), task_id, merged_sha="c" * 40, merged_at="2026-12-02T00:00:00+00:00"
    )
    assert [r["task_id"] for r in prune()["removed"]] == [task_id]


def test_a_commit_after_the_delivered_head_still_holds_a_merged_slot(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path, "delivered.txt")
    head = _git(lease.worktree_path, "rev-parse", "HEAD")
    store.append_event(
        init_db(), kind="delivered", payload={"head_sha": head, "pushed": True}, task_id=task_id
    )
    _commit_in(lease.worktree_path, "after-delivery.txt")

    res = prune()

    assert res["removed"] == []
    assert res["skipped"][0]["unpushed_commits"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"pushed": False, "pr_exists": True},  # `mm deliver --no-push`
        {"merged_outside_mm": True, "pr_url": None},  # a SHA typed into `--merged`
    ],
)
def test_a_head_that_was_never_pushed_is_not_held_by_the_merge(repo, payload):
    """Before 171 such a slot was kept; a typed SHA must not make prune drop it."""
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path)
    head = _git(lease.worktree_path, "rev-parse", "HEAD")
    store.append_event(
        init_db(), kind="delivered", payload={"head_sha": head, **payload}, task_id=task_id
    )

    res = prune()

    assert res["removed"] == []
    assert res["skipped"][0]["unpushed_commits"] == 1
    assert Path(lease.worktree_path).exists()


def test_a_delivery_without_a_pull_request_says_how_it_is_freed(repo):
    task_id, _lease = _lease_a_task(repo, status="delivered", merged=False)
    store.append_event(
        init_db(),
        kind="delivered",
        payload={"head_sha": "f" * 40, "pushed": True, "pr_exists": False},
        task_id=task_id,
    )

    reason = prune(dry_run=True)["skipped"][0]["reason"]

    assert "without a pull request" in reason
    assert f"mm deliver {task_id} --merged" in reason and f"mm task close {task_id}" in reason


def test_prune_asks_the_forge_again_before_taking_a_slot_whose_pull_request_closed(
    repo, monkeypatch
):
    """The heartbeat stops looking once it saw CLOSED; a reopened pull request is live."""
    from middle_manager import merge_card, stacks

    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    conn = init_db()
    merge_card.record_observation(conn, task_id, {"pr": 7, "state": "CLOSED"})
    forge = {"number": 7, "state": "OPEN"}
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: dict(forge))

    dry = prune(dry_run=True)
    assert dry["removed"] == [] and "open on the forge again" in dry["skipped"][0]["reason"]
    assert merge_card.observed(conn, task_id)["state"] == "CLOSED", "a dry run records nothing"

    res = prune()
    assert res["removed"] == [] and Path(lease.worktree_path).exists()
    assert merge_card.observed(conn, task_id)["state"] == "OPEN"

    forge["state"] = "CLOSED"
    merge_card.record_observation(conn, task_id, {"pr": 7, "state": "CLOSED"})
    assert [r["task_id"] for r in prune()["removed"]] == [task_id]


def test_a_returned_slot_of_a_squash_merged_task_goes_in_the_same_pass(repo):
    """A slot no lease owns any more still has its delivered heads held by the merge."""
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path)
    head = _git(lease.worktree_path, "rev-parse", "HEAD")
    store.append_event(
        init_db(), kind="delivered", payload={"head_sha": head, "pushed": True}, task_id=task_id
    )
    conn = init_db()
    conn.execute("UPDATE leases SET status = 'released' WHERE id = ?", (lease.id,))
    conn.commit()

    entry = _orphans()[Path(lease.worktree_path).name]
    assert entry.reclaimable is True, entry.reason

    prune()
    assert not Path(lease.worktree_path).exists()


def test_no_answer_from_the_forge_keeps_a_slot_whose_pull_request_was_closed(repo, monkeypatch):
    """Offline or signed out, a reopened pull request cannot be told from a closed one."""
    from middle_manager import merge_card, stacks

    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    merge_card.record_observation(init_db(), task_id, {"pr": 7, "state": "CLOSED"})
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)

    res = prune()

    assert res["removed"] == [] and Path(lease.worktree_path).exists()
    assert "did not answer" in res["skipped"][0]["reason"]


def test_a_hung_forge_call_times_out_as_a_failed_call(monkeypatch):
    from middle_manager import stacks

    # raising=False: on code with no timeout the call simply runs to the end and
    # the assertion below, not a missing attribute, is what fails.
    monkeypatch.setattr(stacks, "FORGE_TIMEOUT_SECONDS", 0.2, raising=False)
    proc = stacks._run_forge(["sleep", "2"])
    assert proc.returncode != 0 and "did not answer" in proc.stderr


def test_an_orphaned_slot_whose_pull_request_was_closed_is_asked_about_again(repo, monkeypatch):
    from middle_manager import merge_card, stacks

    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    conn = init_db()
    merge_card.record_observation(conn, task_id, {"pr": 7, "state": "CLOSED"})
    conn.execute("UPDATE leases SET status = 'released' WHERE id = ?", (lease.id,))
    conn.commit()
    monkeypatch.setattr(
        stacks, "pull_request_for", lambda branch, **kw: {"number": 7, "state": "OPEN"}
    )

    res = prune()

    assert res["removed"] == [] and Path(lease.worktree_path).exists()
    assert "open on the forge again" in res["skipped"][0]["reason"]


def test_a_delivery_recorded_before_the_pushed_field_counts_when_it_opened_a_pull_request(
    repo,
):
    """Old events carry no `pushed`; a pull request cannot exist without a push."""
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path)
    head = _git(lease.worktree_path, "rev-parse", "HEAD")
    store.append_event(
        init_db(),
        kind="delivered",
        payload={"head_sha": head, "pr_url": "https://example.com/acme/app/pull/7"},
        task_id=task_id,
    )

    assert [r["task_id"] for r in prune()["removed"]] == [task_id]


def test_an_old_delivery_with_no_pull_request_proves_no_push(repo):
    task_id, lease = _lease_a_task(repo, status="delivered")
    _commit_in(lease.worktree_path)
    head = _git(lease.worktree_path, "rev-parse", "HEAD")
    store.append_event(
        init_db(), kind="delivered", payload={"head_sha": head, "pr_url": None}, task_id=task_id
    )

    assert prune()["removed"] == []


def test_every_delivery_naming_an_orphaned_slot_is_asked_about(repo, monkeypatch):
    """A reused slot: an older delivery whose pull request closed, a newer one in review."""
    from middle_manager import merge_card, stacks

    older, lease = _lease_a_task(repo, status="delivered", merged=False)
    conn = init_db()
    merge_card.record_observation(conn, older, {"pr": 7, "state": "CLOSED"})
    run_id = store.create_run(conn, "retry")
    repo_row = store.get_repo(conn, repo.name)
    newer = store.add_task(conn, run_id=run_id, title="retry", repo_id=repo_row["id"])
    store.update_task_fields(conn, newer, branch="mm/retry", worktree_path=lease.worktree_path)
    store.set_task_status(conn, newer, "delivered")
    conn.execute("UPDATE leases SET status = 'released' WHERE id = ?", (lease.id,))
    conn.commit()

    def pr_for(branch, **kw):
        if branch == lease.branch:
            return {"number": 7, "state": "CLOSED"}
        return {"number": 8, "state": "OPEN"}

    monkeypatch.setattr(stacks, "pull_request_for", pr_for)

    # The newer delivery has never been seen closed: it holds the slot outright.
    res = prune()
    assert res["removed"] == [] and Path(lease.worktree_path).exists()

    # Seen closed once, but open on the forge again: still held.
    merge_card.record_observation(conn, newer, {"pr": 8, "state": "CLOSED"})
    res = prune()
    assert res["removed"] == [] and Path(lease.worktree_path).exists()
    assert f"task {newer}'s pull request #8 is open" in res["skipped"][0]["reason"]


def test_a_silent_forge_names_the_way_through(repo, monkeypatch):
    from middle_manager import merge_card, stacks

    task_id, lease = _lease_a_task(repo, status="delivered", merged=False)
    merge_card.record_observation(init_db(), task_id, {"pr": 7, "state": "CLOSED"})
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)
    reason = prune()["skipped"][0]["reason"]
    assert f"mm task close {task_id}" in reason
    assert "next prune asks again" in reason
