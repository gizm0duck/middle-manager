"""A proved git write lands in the folder's own repository, whatever surrounds it.

The second round of the git door (``middle_manager.git_door``): which git
directory a folder writes into, git's own environment variables, a sync
interrupted halfway, a home path typed in another letter case, a folder that is
gone, what health tells the user to run, and a resume into a slot that lost its
``.git``. Every repository a test writes to is one it made under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from middle_manager import git_door, health, lifecycle, process_group, repos, stacks
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer
from middle_manager.worktree import LeaseManager
from middle_manager.worktree import lease as lease_mod

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _clean_env() -> dict[str, str]:
    """This process's environment with no ceiling and none of git's repository variables."""
    drop = {"GIT_CEILING_DIRECTORIES", "GIT_OPTIONAL_LOCKS", *git_door.GIT_LOCAL_ENV}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def git(path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    """A test's own git: no ceiling, none of git's repository variables."""
    return subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, check=check, env=_clean_env()
    )


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
    ):
        git(path, *args, check=True)
    (path / "notes.txt").write_text("original\n")
    (path / "keep.txt").write_text("kept\n")
    git(path, "add", ".", check=True)
    git(path, "commit", "-qm", "init", check=True)
    return path


def make_dirty_outer(path: Path) -> Path:
    """A scratch repository with a modified, a staged and an untracked file."""
    make_repo(path)
    (path / "notes.txt").write_text("the user's uncommitted edit\n")
    (path / "staged.txt").write_text("staged, not committed\n")
    git(path, "add", "staged.txt", check=True)
    (path / "untracked.txt").write_text("never added\n")
    return path


def snapshot(repo: Path, *, skip: tuple[str, ...] = ()) -> dict:
    """HEAD, branch, every ref, the index, the status, the config and every file's bytes."""
    files = {}
    for root, dirs, names in os.walk(repo):
        rel_root = os.path.relpath(root, repo)
        dirs[:] = sorted(
            d
            for d in dirs
            if d != ".git" and os.path.normpath(os.path.join(rel_root, d)) not in skip
        )
        for name in sorted(names):
            rel = os.path.normpath(os.path.join(rel_root, name))
            if rel in skip or name == ".git":
                continue
            with open(os.path.join(root, name), "rb") as handle:
                files[rel] = hashlib.sha256(handle.read()).hexdigest()
    excludes = [f":(exclude){p}" for p in skip]
    return {
        "HEAD": git(repo, "rev-parse", "HEAD").stdout.strip(),
        "branch": git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
        "refs": git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout,
        "index": git(repo, "ls-files", "-s").stdout,
        "status": git(
            repo, "status", "--porcelain", "--untracked-files=all", "--", ".", *excludes
        ).stdout,
        "config": (repo / ".git" / "config").read_text(),
        "files": files,
    }


def slot_without_git(outer: Path) -> Path:
    slot = outer / "pool" / "5" / "repo"
    (slot / "docker").mkdir(parents=True)
    (slot / "docker" / "left.txt").write_text("left behind\n")
    return slot


@pytest.fixture
def outer(tmp_path, monkeypatch):
    """A dirty scratch repository with nothing outside stopping a walk up into it."""
    repo = make_dirty_outer(tmp_path / "outer")
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    return repo


@pytest.fixture
def checkout(tmp_path, mm_home, monkeypatch):
    """The manager's checkout is tmp_path: dirty three ways, `.mm` inside it, no outside ceiling."""
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
    ):
        git(tmp_path, *args, check=True)
    (tmp_path / ".gitignore").write_text(".mm/\nsource/\ngates/\n")
    (tmp_path / "settings.json").write_text("{}\n")
    git(tmp_path, "add", ".", check=True)
    git(tmp_path, "commit", "-qm", "init", check=True)
    (tmp_path / "settings.json").write_text('{"the user": "an uncommitted edit"}\n')
    (tmp_path / "staged.txt").write_text("staged, not committed\n")
    git(tmp_path, "add", "staged.txt", check=True)
    (tmp_path / "untracked.txt").write_text("never added\n")
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    monkeypatch.setenv("MM_CHECKOUT", str(tmp_path))
    return tmp_path


def _snap(checkout: Path) -> dict:
    return snapshot(checkout, skip=(".mm", "source", "gates"))


@pytest.fixture
def server(mm_home):
    srv = SupervisorServer()
    srv.start_background()
    client = SupervisorClient(srv.socket_path)
    for _ in range(50):
        try:
            if client.ping().get("ok"):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    yield srv, client
    srv.stop()


def _events(task_id, kind):
    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


def _wait_status(client, task_id, wanted, timeout=30.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.task_status(task_id)["task"]["status"]
        if last in wanted:
            return last
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached {wanted} (last {last})")


def _worktree(task_id) -> Path:
    return Path(store.get_task(init_db(), task_id)["worktree_path"])


def _finished(client, source_repo) -> int:
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="ship")["task_id"]
    _wait_status(client, task_id, ("worker_done",))
    return task_id


def _slot_naming_the_checkouts_git(checkout: Path) -> Path:
    slot = checkout / ".mm" / "worktree-pools" / "abc123abc123"
    slot.mkdir(parents=True)
    (slot / "work.txt").write_text("left by a worker\n")
    (slot / ".git").write_text(f"gitdir: {checkout}/.git\n")
    return slot


# --------------------------------------------------------------------------- #
# Whose git directory a folder writes into
# --------------------------------------------------------------------------- #


def test_a_slot_whose_gitfile_names_the_manager_checkouts_git_is_refused(checkout):
    """Its top level is itself, but its writes would land in the checkout's repository."""
    slot = _slot_naming_the_checkouts_git(checkout)
    with pytest.raises(git_door.GitWriteRefused, match="another repository's"):
        git_door.prove(slot, ["add", "-A"])


def test_release_and_end_of_turn_in_such_a_slot_leave_the_checkout_alone(checkout):
    from types import SimpleNamespace

    from middle_manager.supervisor import runner as runner_mod

    slot = _slot_naming_the_checkouts_git(checkout)
    before = _snap(checkout)
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle._save_uncommitted(str(slot), 1, "worker died")
    spec = SimpleNamespace(
        worktree_path=str(slot), secret_names=(), evidence_dir=None, task_id=1, title="t"
    )
    assert runner_mod._finalize_worktree(spec, "work").refusal
    assert _snap(checkout) == before


def test_a_linked_worktree_of_the_manager_checkouts_repository_is_refused(checkout, tmp_path):
    linked = tmp_path.parent / f"{tmp_path.name}-linked"
    git(checkout, "worktree", "add", "-q", "--detach", str(linked), check=True)
    with pytest.raises(git_door.GitWriteRefused, match="Middle Manager checkout's own"):
        git_door.prove(linked, ["commit"])


def test_a_plain_repository_and_a_linked_worktree_of_one_still_pass(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert git_door.prove(repo, ["commit"]).toplevel == git_door.on_disk(repo)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(linked), check=True)
    assert git_door.prove(linked, ["commit"]).toplevel == git_door.on_disk(linked)


# --------------------------------------------------------------------------- #
# git's own environment variables
# --------------------------------------------------------------------------- #


def test_git_dir_in_the_environment_does_not_pass_the_proof_or_land_a_commit(
    outer, mm_home, monkeypatch
):
    slot = slot_without_git(outer)
    before = snapshot(outer)
    monkeypatch.setenv("GIT_DIR", str(outer / ".git"))
    with pytest.raises(git_door.GitWriteRefused):
        git_door.prove(slot, ["add", "-A"])
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle._save_uncommitted(str(slot), 1, "worker died")
    monkeypatch.delenv("GIT_DIR")
    assert snapshot(outer) == before


def test_git_index_file_in_the_environment_never_reaches_another_index(
    outer, mm_home, tmp_path, monkeypatch
):
    source = make_repo(tmp_path / "source")
    lease = LeaseManager("git").acquire(repo_path=str(source), task_id=None)
    Path(lease.worktree_path, "work.txt").write_text("a worker's uncommitted file\n")
    before = snapshot(outer)
    monkeypatch.setenv("GIT_INDEX_FILE", str(outer / ".git" / "index"))
    lifecycle._save_uncommitted(lease.worktree_path, 1, "worker died")
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert snapshot(outer) == before
    assert "work.txt" in git(lease.worktree_path, "show", "--stat", "HEAD").stdout


def test_a_worker_never_gets_gits_own_variables(mm_home, monkeypatch):
    from middle_manager.supervisor.runner import worker_env

    base = {name: "/somewhere/else" for name in git_door.GIT_LOCAL_ENV}
    base["PATH"] = "/usr/bin"
    env = worker_env(base)
    # Every one is dropped; replace refs then stay off, whatever came in.
    assert git_door.GIT_LOCAL_ENV.intersection(env) == {"GIT_NO_REPLACE_OBJECTS"}
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["PATH"].endswith("/usr/bin")


def test_hygiene_reads_keep_the_index_a_commit_hook_names(tmp_path, monkeypatch):
    """The one exception: a read that asks for git's environment, as a hook's check does."""
    repo = make_repo(tmp_path / "repo")
    (repo / "notes.txt").write_text("staged in another index\n")
    other_index = tmp_path / "other-index"
    other_index.write_bytes((repo / ".git" / "index").read_bytes())
    env = {**_clean_env(), "GIT_INDEX_FILE": str(other_index)}
    subprocess.run(["git", "add", "notes.txt"], cwd=repo, env=env, check=True)
    monkeypatch.setenv("GIT_INDEX_FILE", str(other_index))
    kept = git_door.run(["diff", "--cached", "--name-only"], cwd=repo, keep_git_env=True)
    dropped = git_door.run(["diff", "--cached", "--name-only"], cwd=repo)
    assert kept.stdout.split() == ["notes.txt"]
    assert dropped.stdout.split() == []
    # A write never keeps them, whatever it asks.
    assert git_door.run(["add", "-A"], cwd=repo, keep_git_env=True).returncode == 0
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert git(repo, "diff", "--cached", "--name-only").stdout.split() == ["notes.txt"]


@pytest.mark.integration
def test_a_test_run_started_with_git_dir_set_leaves_that_repository_alone(tmp_path):
    """The suite drops git's variables as it starts, so a run from a hook writes nothing there."""
    outer_repo = make_dirty_outer(tmp_path / "outer")
    before = snapshot(outer_repo)
    env = {k: v for k, v in _clean_env().items() if not k.startswith("PYTEST_")}
    env["GIT_DIR"] = str(outer_repo / ".git")
    tests = Path(__file__).resolve().parent
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={tmp_path / 'bt'}",
            str(tests / "test_git_door.py") + "::test_a_clone_with_its_own_git_is_not_refused",
        ],
        cwd=str(tests.parent),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert snapshot(outer_repo) == before


# --------------------------------------------------------------------------- #
# A shallow sync interrupted between moving the files and moving the branch
# --------------------------------------------------------------------------- #


def _deep_repo(tmp_path) -> Path:
    path = tmp_path / "deep"
    path.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "t"),
        ("config", "user.email", "t@t"),
    ):
        git(path, *args, check=True)
    for n in range(3):
        for name in ("a", "b"):
            (path / name).mkdir(exist_ok=True)
            (path / name / "f.txt").write_text(f"{name}{n}\n")
        (path / "gone.txt").write_text("deleted upstream later\n")
        git(path, "add", ".", check=True)
        git(path, "commit", "-qm", f"commit {n}", check=True)
    return path


def _shallow(tmp_path, monkeypatch):
    deep = _deep_repo(tmp_path)
    url = f"file://{deep}"
    monkeypatch.setattr(repos, "_resolve_source", lambda source: source)
    added = repos.add_repo(url, name="deep", forge_url=url, depth=1)
    assert git(added.local_path, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    return deep, added


def _upstream_change(deep: Path) -> str:
    """Upstream modifies a file, deletes one and adds one; the new tip."""
    (deep / "a" / "f.txt").write_text("changed upstream\n")
    (deep / "gone.txt").unlink()
    (deep / "new.txt").write_text("new upstream\n")
    git(deep, "add", "-A", check=True)
    git(deep, "commit", "-qm", "upstream change", check=True)
    return git(deep, "rev-parse", "HEAD").stdout.strip()


class _Killed(BaseException):
    """Stands in for the process dying between two git commands."""


def _interrupt_before_update_ref(monkeypatch):
    real = repos._git

    def killed(args, cwd=None, **kw):
        if args and args[0] == "update-ref":
            raise _Killed
        return real(args, cwd=cwd, **kw)

    monkeypatch.setattr(repos, "_git", killed)
    with pytest.raises(_Killed):
        repos.sync_repo("deep")
    monkeypatch.setattr(repos, "_git", real)


def test_an_interrupted_shallow_sync_is_finished_by_the_next_one(mm_home, tmp_path, monkeypatch):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    tip = _upstream_change(deep)
    _interrupt_before_update_ref(monkeypatch)
    assert (clone / "new.txt").exists() and not (clone / "gone.txt").exists()
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == added.base_sha
    assert (clone / ".git" / repos.SHALLOW_MOVE_MARKER).exists()

    result = repos.sync_repo("deep")

    assert result.base_sha == tip and result.fast_forwarded
    assert any("interrupted" in note and tip[:12] in note for note in result.notes)
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == tip
    assert git(clone, "status", "--porcelain").stdout == ""
    assert not (clone / ".git" / repos.SHALLOW_MOVE_MARKER).exists()


def test_an_interrupted_sync_in_neither_state_is_refused_naming_both_commits(
    mm_home, tmp_path, monkeypatch
):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    tip = _upstream_change(deep)
    _interrupt_before_update_ref(monkeypatch)
    (clone / "b" / "f.txt").write_text("edited by hand after the interruption\n")

    with pytest.raises(repos.RepoError) as exc:
        repos.sync_repo("deep")

    assert added.base_sha in str(exc.value) and tip in str(exc.value)
    assert "interrupted" in str(exc.value)
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == added.base_sha


def test_a_hand_staged_file_with_no_marker_is_never_read_as_half_a_sync(
    mm_home, tmp_path, monkeypatch
):
    _deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    (clone / "b" / "f.txt").write_text("staged by hand\n")
    git(clone, "add", "b/f.txt", check=True)
    with pytest.raises(repos.RepoError, match="uncommitted changes"):
        repos.sync_repo("deep")
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == added.base_sha


def test_the_shallow_move_itself_finishes_a_half_applied_state(mm_home, tmp_path, monkeypatch):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    tip = _upstream_change(deep)
    row = store.get_repo(init_db(), "deep")
    remote, branch, _forge = repos.fetch_default_branch(row)
    assert git_door.run(["read-tree", "-m", "-u", added.base_sha, tip], cwd=clone).returncode == 0
    after, moved = repos._fast_forward(str(clone), branch, remote, recorded=added.base_sha)
    assert (after, moved) == (tip, True)
    assert git(clone, "status", "--porcelain").stdout == ""


def test_shallow_sync_moves_changed_deleted_and_new_files(mm_home, tmp_path, monkeypatch):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    tip = _upstream_change(deep)
    result = repos.sync_repo("deep")
    assert result.base_sha == tip and result.fast_forwarded
    assert (clone / "a" / "f.txt").read_text() == "changed upstream\n"
    assert not (clone / "gone.txt").exists()
    assert (clone / "new.txt").read_text() == "new upstream\n"
    assert git(clone, "status", "--porcelain").stdout == ""
    assert git(clone, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"


def test_shallow_move_refuses_a_hand_edit_and_moves_nothing(mm_home, tmp_path, monkeypatch):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    _upstream_change(deep)
    row = store.get_repo(init_db(), "deep")
    remote, branch, _forge = repos.fetch_default_branch(row)
    (clone / "a" / "f.txt").write_text("edited by hand\n")
    before = snapshot(clone)
    with pytest.raises(repos.RepoError):
        repos._fast_forward(str(clone), branch, remote, recorded=added.base_sha)
    assert snapshot(clone) == before
    assert not (clone / ".git" / repos.SHALLOW_MOVE_MARKER).exists()


def test_shallow_move_refuses_an_untracked_file_the_remote_now_tracks(
    mm_home, tmp_path, monkeypatch
):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    _upstream_change(deep)
    row = store.get_repo(init_db(), "deep")
    remote, branch, _forge = repos.fetch_default_branch(row)
    (clone / "new.txt").write_text("mine, never added\n")
    before = snapshot(clone)
    with pytest.raises(repos.RepoError):
        repos._fast_forward(str(clone), branch, remote, recorded=added.base_sha)
    assert snapshot(clone) == before
    assert (clone / "new.txt").read_text() == "mine, never added\n"


def test_shallow_move_keeps_a_hand_edit_to_a_file_the_remote_did_not_change(
    mm_home, tmp_path, monkeypatch
):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    tip = _upstream_change(deep)
    row = store.get_repo(init_db(), "deep")
    remote, branch, _forge = repos.fetch_default_branch(row)
    (clone / "b" / "f.txt").write_text("edited by hand\n")
    after, moved = repos._fast_forward(str(clone), branch, remote, recorded=added.base_sha)
    assert (after, moved) == (tip, True)
    assert (clone / "b" / "f.txt").read_text() == "edited by hand\n"
    assert git(clone, "status", "--porcelain").stdout == " M b/f.txt\n"


def test_sync_refuses_a_dirty_shallow_base_clone_before_anything_moves(
    mm_home, tmp_path, monkeypatch
):
    deep, added = _shallow(tmp_path, monkeypatch)
    clone = Path(added.local_path)
    _upstream_change(deep)
    (clone / "b" / "f.txt").write_text("edited by hand\n")
    before = snapshot(clone)
    with pytest.raises(repos.RepoError, match="uncommitted changes"):
        repos.sync_repo("deep")
    assert snapshot(clone) == before


# --------------------------------------------------------------------------- #
# A path spelled in another letter case (case-insensitive file systems)
# --------------------------------------------------------------------------- #


def _other_case(tmp_path) -> tuple[Path, Path]:
    """(the folder as the disk spells it, the same folder spelled in another case)."""
    true = tmp_path / "Home"
    true.mkdir()
    other = tmp_path / "HOME"
    if not other.exists():
        pytest.skip("this filesystem is case-sensitive")
    return true, other


def test_a_home_spelled_in_another_case_still_leases_and_syncs(tmp_path, monkeypatch):
    _true, other = _other_case(tmp_path)
    monkeypatch.setenv("MM_HOME", str(other / ".mm"))
    source = make_repo(tmp_path / "source")
    added = repos.add_repo(str(source), name="acme")
    lease = LeaseManager("git").acquire(repo_path=added.local_path, task_id=None)
    commit = ["commit", "--allow-empty", "-qm", "x"]
    assert git_door.run(commit, cwd=lease.worktree_path).returncode == 0
    repos.sync_repo("acme")
    assert git_door.is_base_clone(added.local_path)


def test_a_read_through_another_spelling_is_stopped_by_the_ceiling(tmp_path, monkeypatch):
    from middle_manager import environment

    true, other = _other_case(tmp_path)
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    outer_repo = make_dirty_outer(true / "outer")
    slot_without_git(outer_repo)
    spelled = other / "outer" / "pool" / "5" / "repo"
    before = snapshot(outer_repo)
    read = git_door.run(["rev-parse", "--show-toplevel"], cwd=spelled)
    assert read.returncode != 0, read.stdout
    assert environment.ensure_excluded(spelled, ".mm-evidence") is False
    for args in (["add", "-A"], ["commit", "-qam", "x"], ["reset", "--hard"]):
        assert git_door.run(args, cwd=spelled).returncode == git_door.REFUSED_EXIT
    assert snapshot(outer_repo) == before


def test_on_disk_gives_the_disks_spelling_and_keeps_a_missing_tail(tmp_path):
    true = tmp_path / "Home"
    (true / "inner").mkdir(parents=True)
    assert git_door.on_disk(true / "inner" / "not-yet") == os.path.join(
        git_door.on_disk(true / "inner"), "not-yet"
    )
    other = tmp_path / "HOME"
    if other.exists():
        assert git_door.on_disk(other / "inner") == git_door.on_disk(true / "inner")
        assert git_door.same_folder(other, true)


# --------------------------------------------------------------------------- #
# A folder that is gone fails the way `git -C` did
# --------------------------------------------------------------------------- #


def _raises(kind, call) -> bool:
    try:
        call()
    except kind:
        return True
    return False


@pytest.mark.parametrize(
    "call",
    [
        lambda gone: stacks._git(gone, "rev-parse", "HEAD")[0] != 0,
        lambda gone: _raises(stacks.StackError, lambda: stacks.branch_state(gone, "b")),
        lambda gone: (
            __import__("middle_manager.stack_merge").stack_merge._worktree_head(gone) is None
        ),
        lambda gone: __import__("middle_manager.forge").forge.slug_from_checkout(gone) is None,
        lambda gone: repos.is_shallow(gone) is False,
        lambda gone: _raises(repos.RepoError, lambda: repos.dirty_paths(gone)),
        lambda gone: health._treehouse_max_trees(gone) is None,
        lambda gone: (
            __import__("middle_manager.final_report").final_report._git(gone, "rev-parse", "HEAD")
            is None
        ),
    ],
    ids=[
        "stacks._git",
        "stacks.branch_state",
        "stack_merge._worktree_head",
        "forge.slug_from_checkout",
        "repos.is_shallow",
        "repos.dirty_paths",
        "health._treehouse_max_trees",
        "final_report._git",
    ],
)
def test_a_read_in_a_folder_that_is_gone_fails_like_git(call, tmp_path):
    assert call(str(tmp_path / "pruned-slot")) is True


def test_the_door_never_raises_for_a_folder_that_is_gone(tmp_path):
    gone = tmp_path / "gone"
    read = git_door.run(["rev-parse", "HEAD"], cwd=gone)
    assert read.returncode == 128 and str(gone) in read.stderr
    write = git_door.run(["commit", "-qm", "x"], cwd=gone)
    assert write.returncode == git_door.REFUSED_EXIT and str(gone) in write.stderr
    with pytest.raises(subprocess.CalledProcessError):
        git_door.run(["rev-parse", "HEAD"], cwd=gone, check=True)
    proc = git_door.popen(["rev-parse", "HEAD"], cwd=gone, stderr=subprocess.PIPE)
    assert proc.wait() == 128


@pytest.mark.integration
def test_the_turn_judgement_survives_a_worktree_that_is_gone(mm_home, server, source_repo):
    import shutil

    from middle_manager import turn_end

    task_id = _finished(server[1], source_repo)
    worktree = _worktree(task_id)
    shutil.move(str(worktree), str(worktree) + ".moved")
    verdict = turn_end.why_stopped(init_db(), task_id)
    assert verdict.unpushed == 0


# --------------------------------------------------------------------------- #
# What health and doctor tell the user to run
# --------------------------------------------------------------------------- #


def test_the_rebuild_command_for_a_git_slot_is_quoted(tmp_path, monkeypatch):
    """A home whose path has a space: the command, pasted, removes the slot and nothing else."""
    home = tmp_path / "My Projects" / ".mm"
    monkeypatch.setenv("MM_HOME", str(home))
    leftover = home / "worktree-pools" / "0123456789ab"
    (leftover / "node_modules").mkdir(parents=True)
    slots = health.unusable_slots()
    assert len(slots) == 1
    assert shlex.split(slots[0]["rebuild"]) == ["rm", "-rf", str(leftover)]
    subprocess.run(slots[0]["rebuild"], shell=True, check=True)  # noqa: S602 - the line's own command
    assert not leftover.exists() and (home / "worktree-pools").is_dir()


def _treehouse_pool(tmp_path, base_clone: str, name: str) -> Path:
    pool = tmp_path / "treehouse-home" / f"{name}-1a2b3c"
    good = pool / "11" / name
    good.parent.mkdir(parents=True)
    git(base_clone, "worktree", "add", "-q", "--detach", str(good), check=True)
    bad = pool / "5" / name
    (bad / "docker").mkdir(parents=True)
    return bad


def test_a_treehouse_slot_without_git_gets_the_command_that_was_run_against_one(
    mm_home, source_repo, tmp_path
):
    """`treehouse destroy` skips such a slot; removing the folder and pruning the base
    clone's record of it is what lets treehouse build it again (checked on a scratch pool)."""
    added = repos.add_repo(source_repo, name="acme-app")
    bad = _treehouse_pool(tmp_path, added.local_path, "acme-app")
    slots = health.unusable_slots()
    assert [s["path"] for s in slots] == [str(bad)]
    argv = shlex.split(slots[0]["rebuild"])
    assert argv == [
        "rm",
        "-rf",
        str(bad.parent),
        "&&",
        "git",
        "-C",
        added.local_path,
        "worktree",
        "prune",
    ]
    line = health.describe_unusable_slot(slots[0])
    assert "worktree slot 5" in line and "no .git; contains docker/" in line
    assert "nothing removes it unasked" in line and f"`{slots[0]['rebuild']}`" in line
    assert bad.exists()


def test_a_pool_middle_manager_did_not_make_is_not_scanned(mm_home, source_repo, tmp_path):
    """The user's own pool for the same repository name: no slot of it serves a base clone."""
    repos.add_repo(source_repo, name="acme-app")
    users_clone = make_repo(tmp_path / "users-own" / "acme-app")
    bad = _treehouse_pool(tmp_path, str(users_clone), "acme-app")
    assert bad.exists()
    assert health.unusable_slots() == []


@pytest.mark.integration
def test_a_slot_a_live_task_holds_is_named_with_its_task_and_no_command(
    mm_home, server, source_repo, gates
):
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(
        repo=added.name, title="live", instructions=f"NOCOMMIT NOPUSH {gates.hold('turn')}"
    )["task_id"]
    _wait_status(client, task_id, ("in_progress",))
    worktree = _worktree(task_id)
    deadline = time.monotonic() + 20
    while not (worktree / ".git").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    (worktree / ".git").rename(worktree / "git-link-moved")
    try:
        slots = health.unusable_slots()
        assert [s["path"] for s in slots] == [str(worktree)]
        assert slots[0]["held_by"] == task_id and slots[0]["rebuild"] == ""
        line = health.describe_unusable_slot(slots[0])
        assert f"task {task_id} holds it" in line and "rm -rf" not in line
        assert f"`mm task show {task_id}` shows the task." in line
    finally:
        (worktree / "git-link-moved").rename(worktree / ".git")
        gates.release("turn")
        _wait_status(client, task_id, ("worker_done", "worker_stopped", "failed"))


# --------------------------------------------------------------------------- #
# The lease-time proof: its time limit, and handing a skipped slot back
# --------------------------------------------------------------------------- #


def test_the_lease_time_proof_starts_no_git_without_a_time_limit(tmp_path, mm_home, monkeypatch):
    base = make_repo(tmp_path / "base")
    slot = tmp_path / "pool" / "1" / "base"
    slot.parent.mkdir(parents=True)
    git(base, "worktree", "add", "-q", "--detach", str(slot), check=True)
    real = subprocess.run
    timeouts = []

    def spy(argv, *a, **kw):
        timeouts.append((argv[1:4], kw.get("timeout")))
        return real(argv, *a, **kw)

    monkeypatch.setattr(git_door.subprocess, "run", spy)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", spy)
    assert git_door.slot_problem(slot, base) is None
    assert timeouts and [t for t in timeouts if t[1] is None] == []


def _fake_pool(tmp_path, base: Path, monkeypatch, *, bad: int):
    pool = tmp_path / "treehouse-home" / "base-1a2b3c"
    slots = []
    for n in range(bad):
        path = pool / str(n + 1) / "base"
        (path / "docker").mkdir(parents=True)
        slots.append(path)
    good = pool / str(bad + 1) / "base"
    good.parent.mkdir(parents=True)
    git(base, "worktree", "add", "-q", "--detach", str(good), check=True)
    slots.append(good)
    held: dict[str, str] = {}
    counter = iter(range(1, 10_000))

    def fake(argv, cwd, **_kw):
        if argv[1] == "get":
            for path in slots:
                if str(path) not in held:
                    held[str(path)] = f"lease-{next(counter)}"
                    return json.dumps({"path": str(path), "lease_id": held[str(path)]})
            raise lease_mod.LeaseError("treehouse get failed: no free worktree in the pool")
        if argv[1] == "return" and held.get(argv[2]) == argv[argv.index("--if-lease-id") + 1]:
            del held[argv[2]]
        return ""

    monkeypatch.setattr(lease_mod, "_run_treehouse", fake)
    return slots, held


def test_a_slot_whose_skip_cannot_be_recorded_still_goes_back_to_the_pool(
    tmp_path, mm_home, monkeypatch
):
    base = make_repo(tmp_path / "base")
    _slots, held = _fake_pool(tmp_path, base, monkeypatch, bad=1)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(lease_mod, "_record_skipped_slot", locked)
    with pytest.raises(sqlite3.OperationalError):
        LeaseManager("treehouse").acquire(repo_path=str(base), task_id=None)
    assert held == {}


# --------------------------------------------------------------------------- #
# A resume into a live lease whose slot lost its .git
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_resume_into_a_slot_that_lost_its_git_starts_nothing(checkout, server, source_repo):
    _srv, client = server
    task_id = _finished(client, source_repo)
    worktree = _worktree(task_id)
    runners_before = (
        init_db()
        .execute("SELECT COUNT(*) FROM runners WHERE task_id = ?", (task_id,))
        .fetchone()[0]
    )
    before = _snap(checkout)
    (worktree / ".git").rename(worktree / "git-link-moved")

    for _ in range(2):
        refused = client.resume_task(task_id, "once more")
        assert refused.get("ok") is False, refused
        assert str(worktree) in refused["error"] and "nothing was started" in refused["error"]

    conn = init_db()
    count = conn.execute("SELECT COUNT(*) FROM runners WHERE task_id = ?", (task_id,)).fetchone()
    assert count[0] == runners_before, "no worker was started"
    refused = [e for e in _events(task_id, git_door.REFUSED_EVENT) if e["command"] == "resume"]
    assert len(refused) == 1 and refused[0]["path"] == str(worktree)
    lease_id = store.get_task(conn, task_id)["lease_id"]
    row = conn.execute("SELECT status FROM leases WHERE id = ?", (lease_id,)).fetchone()
    assert row["status"] == "active"
    assert store.get_task(conn, task_id)["status"] == "worker_done"
    assert _snap(checkout) == before
