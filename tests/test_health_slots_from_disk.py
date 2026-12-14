"""`mm health` finds a healthy worktree slot from the disk, and asks git only about the rest.

On 2026-12-13 `mm health` on a long-lived installation took about 0.48 s, of which
0.21 s was 24 `git rev-parse` runs, one per pool slot, each only to learn that a
healthy slot is the repository it looks like. The look now reads each slot's
`.git` from the disk the way git's own test of a git directory does
(`git_door.own_repository_on_disk`, built on `git_door.dirs_on_disk`). The disk
may only ever clear a slot: what it cannot prove still goes to
`git_door.toplevel`, so the words health prints for a broken slot are git's, as
before. The proof a lease or a write passes still runs git.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from conftest import make_git_repo
from middle_manager import git_door, health


def _git(path, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _git_says(folder: Path) -> bool:
    """What health asked before: is git's top level for the folder the folder itself?"""
    top, _why = git_door.toplevel(folder)
    return top is not None and git_door.same_folder(top, folder)


def _health_says(folder: Path) -> bool:
    """What health asks now: the disk's proof, else git's answer."""
    return git_door.own_repository_on_disk(folder) or _git_says(folder)


def _swapped_case(path: Path) -> Path:
    return path.parent / path.name.swapcase()


def _cases(tmp_path: Path) -> dict[str, tuple[Path, bool]]:
    """Each made folder, and whether the disk alone should prove it."""
    base = Path(make_git_repo(tmp_path / "base"))
    cases: dict[str, tuple[Path, bool]] = {"a healthy clone": (base, True)}

    linked = tmp_path / "linked"
    _git(base, "worktree", "add", "-q", "--detach", str(linked))
    cases["a linked worktree"] = (linked, True)

    no_git = tmp_path / "no-git"
    (no_git / "docker").mkdir(parents=True)
    cases[".git missing"] = (no_git, False)

    dangling = tmp_path / "dangling"
    _git(base, "worktree", "add", "-q", "--detach", str(dangling))
    subprocess.run(["rm", "-rf", str(base / ".git" / "worktrees" / "dangling")], check=True)
    cases["a .git file that is dangling (its worktree record pruned)"] = (dangling, False)

    empty = tmp_path / "empty-git"
    (empty / ".git").mkdir(parents=True)
    cases["an empty .git directory"] = (empty, False)

    no_head = Path(make_git_repo(tmp_path / "no-head"))
    (no_head / ".git" / "HEAD").unlink()
    cases["a missing HEAD"] = (no_head, False)

    parent = Path(make_git_repo(tmp_path / "parent"))
    nested = parent / "slot"
    (nested / "docker").mkdir(parents=True)
    cases["a slot nested under a parent repository, no .git of its own"] = (nested, False)
    nested_own = Path(make_git_repo(parent / "own"))
    cases["a slot nested under a parent repository, with its own .git"] = (nested_own, True)

    moved = Path(make_git_repo(tmp_path / "moved"))
    (tmp_path / "elsewhere").mkdir()
    _git(moved, "config", "core.worktree", str(tmp_path / "elsewhere"))
    cases["core.worktree set"] = (moved, False)

    per_worktree = tmp_path / "per-worktree"
    _git(base, "worktree", "add", "-q", "--detach", str(per_worktree))
    _git(base, "config", "extensions.worktreeConfig", "true")
    (tmp_path / "elsewhere-2").mkdir()
    _git(per_worktree, "config", "--worktree", "core.worktree", str(tmp_path / "elsewhere-2"))
    cases["a config.worktree file"] = (per_worktree, False)

    bare = Path(make_git_repo(tmp_path / "bare-flag"))
    _git(bare, "config", "core.bare", "true")
    cases["core.bare true"] = (bare, False)

    link = tmp_path / "symlinked"
    link.symlink_to(base, target_is_directory=True)
    cases["a symlinked slot"] = (link, True)

    swapped = _swapped_case(base)
    if swapped.exists():  # a file system that ignores letter case (macOS's default)
        cases["a path in different letter case"] = (swapped, True)
    return cases


def test_each_made_folder_gets_the_answer_git_gives(tmp_path):
    cases = _cases(tmp_path)
    if os.uname().sysname == "Darwin":
        assert "a path in different letter case" in cases, "macOS ignores letter case"

    for name, (folder, proven) in cases.items():
        assert _health_says(folder) == _git_says(folder), name
        assert git_door.own_repository_on_disk(folder) is proven, name
        if proven:
            assert _git_says(folder), f"{name}: the disk only ever clears what git clears"


def test_the_disk_never_calls_a_folder_unusable_so_git_still_names_what_is_wrong(
    mm_home, tmp_path, monkeypatch
):
    """The broken slots health lists, and its words for them, are what git alone gave."""
    base = Path(make_git_repo(tmp_path / "base"))
    pool = mm_home / "worktree-pools"
    pool.mkdir(parents=True)
    _git(base, "worktree", "add", "-q", "--detach", str(pool / "healthy"))
    (pool / "no-git" / "docker").mkdir(parents=True)
    (pool / "empty-git" / ".git").mkdir(parents=True)
    _git(base, "worktree", "add", "-q", "--detach", str(pool / "pruned"))
    subprocess.run(["rm", "-rf", str(base / ".git" / "worktrees" / "pruned")], check=True)
    moved = Path(make_git_repo(pool / "moved"))
    _git(moved, "config", "core.worktree", str(tmp_path))

    now = health.unusable_slots()
    monkeypatch.setattr(git_door, "own_repository_on_disk", lambda folder: False)
    before = health.unusable_slots()

    assert now == before
    assert sorted(entry["slot"] for entry in now) == ["empty-git", "moved", "no-git", "pruned"]


def _count_git(monkeypatch) -> list[list[str]]:
    """Every process started from here on, by its argv (``process_group.run`` included)."""
    started: list[list[str]] = []

    class Popen(subprocess.Popen):
        def __init__(self, argv, *args, **kwargs):
            started.append(list(argv))
            super().__init__(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    return started


def test_twenty_four_healthy_slots_start_no_git_and_a_broken_one_starts_one(
    mm_home, tmp_path, monkeypatch
):
    base = Path(make_git_repo(tmp_path / "base"))
    pool = mm_home / "worktree-pools"
    pool.mkdir(parents=True)
    for n in range(24):
        _git(base, "worktree", "add", "-q", "--detach", str(pool / f"slot-{n:02d}"))
    health.unusable_slots()  # the database and the paths, made before counting

    started = _count_git(monkeypatch)
    assert health.unusable_slots() == []
    assert started == [], "a healthy slot is proved from the disk"

    (pool / "lost-its-git" / "docker").mkdir(parents=True)
    [entry] = health.unusable_slots()
    assert entry["slot"] == "lost-its-git"
    assert [argv[:2] for argv in started] == [["git", "rev-parse"]], "git only for the suspect"


def test_the_write_proof_and_the_lease_check_still_ask_git(tmp_path, monkeypatch):
    """Health's display check only: a write and a lease are proved by git, as before."""
    base = Path(make_git_repo(tmp_path / "base"))
    slot = tmp_path / "slot"
    _git(base, "worktree", "add", "-q", "--detach", str(slot))
    assert git_door.own_repository_on_disk(slot)

    started = _count_git(monkeypatch)
    assert git_door.prove(slot, ["commit", "-qm", "x"]) is not None
    assert ["git", "rev-parse"] in [argv[:2] for argv in started]

    started.clear()
    assert git_door.slot_problem(slot, base) is None
    assert ["git", "rev-parse"] in [argv[:2] for argv in started]
