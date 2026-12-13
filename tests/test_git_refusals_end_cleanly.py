"""A git write the proof refuses ends cleanly: kept, recorded, named, never retried.

The setup is the real installation's shape: the manager's checkout is a git
repository with an uncommitted edit, ``.mm`` (and the git backend's worktree
pool) sits inside it, and nothing outside sets a git ceiling. A task's slot then
loses its ``.git``. Releasing the slot, ending the turn and delivering the task
each refuse instead of writing into the checkout above.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import lifecycle, repos
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer


def _git(path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(path), capture_output=True, text=True)


def _state(path: Path) -> tuple[str, str, str]:
    return (
        _git(path, "rev-parse", "HEAD").stdout.strip(),
        _git(path, "symbolic-ref", "--short", "HEAD").stdout.strip(),
        _git(path, "status", "--porcelain", "--untracked-files=no").stdout,
    )


@pytest.fixture
def checkout(tmp_path, mm_home, monkeypatch):
    """The manager's checkout (``MM_CHECKOUT`` is ``tmp_path``), dirty, with ``.mm`` inside."""
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
    ):
        _git(tmp_path, *args)
    (tmp_path / ".gitignore").write_text(".mm/\nsource/\n")
    (tmp_path / "settings.json").write_text("{}\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    (tmp_path / "settings.json").write_text('{"the user": "an uncommitted edit"}\n')
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    before = _state(tmp_path)
    assert before[2] == " M settings.json\n"
    return tmp_path, before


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


def _wait_status(client, task_id, wanted, timeout=20.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.task_status(task_id)["task"]["status"]
        if last in wanted:
            return last
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached {wanted} (last {last})")


def _finished(client, source_repo) -> int:
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="ship")["task_id"]
    _wait_status(client, task_id, ("worker_done",))
    return task_id


def _lose_git(task_id) -> Path:
    worktree = Path(store.get_task(init_db(), task_id)["worktree_path"])
    (worktree / ".git").rename(worktree / "git-link-moved")
    return worktree


@pytest.mark.integration
def test_slots_sit_inside_the_manager_checkout_here(checkout, server, source_repo):
    tmp_path, _ = checkout
    task_id = _finished(server[1], source_repo)
    worktree = Path(store.get_task(init_db(), task_id)["worktree_path"])
    assert worktree.is_relative_to(tmp_path / ".mm" / "worktree-pools")


@pytest.mark.integration
def test_release_keeps_the_lease_records_why_and_leaves_the_checkout_alone(
    checkout, server, source_repo
):
    tmp_path, before = checkout
    task_id = _finished(server[1], source_repo)
    worktree = _lose_git(task_id)
    (worktree / "half-done.txt").write_text("uncommitted\n")

    with pytest.raises(lifecycle.LifecycleError) as exc:
        lifecycle.release_task_lease(task_id, reason="worker died")

    assert str(worktree) in str(exc.value) and "The lease is kept" in str(exc.value)
    conn = init_db()
    lease_id = store.get_task(conn, task_id)["lease_id"]
    status = conn.execute("SELECT status FROM leases WHERE id = ?", (lease_id,)).fetchone()
    assert status["status"] == "active"
    refused = _events(task_id, "git_write_refused")
    assert [(r["path"], r["command"]) for r in refused] == [(str(worktree), "add")]
    assert "no .git" in refused[0]["found"]
    assert _state(tmp_path) == before


@pytest.mark.integration
def test_the_turn_is_recorded_once_with_nothing_committed(checkout, server, source_repo, gates):
    tmp_path, before = checkout
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(
        repo=added.name,
        title="lose the slot",
        instructions=f"NOCOMMIT NOPUSH {gates.hold('turn')}",
    )["task_id"]
    _wait_status(client, task_id, ("in_progress",))
    worktree = Path(store.get_task(init_db(), task_id)["worktree_path"])
    deadline = time.monotonic() + 20
    while not (worktree / ".git").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    _lose_git(task_id)
    gates.release("turn")

    assert _wait_status(client, task_id, ("worker_stopped",)) == "worker_stopped"
    time.sleep(0.5)  # nothing retries it
    stopped = _events(task_id, "worker_stopped")
    assert len(stopped) == 1
    assert stopped[0]["committed"] is False
    assert str(worktree) in stopped[0]["commit_refused"]
    assert any("nothing was committed or pushed" in r for r in stopped[0]["reasons"])
    autocommit = _events(task_id, "autocommit")
    assert len(autocommit) == 1 and autocommit[0]["committed"] == []
    assert "no .git" in autocommit[0]["proof_refused"]
    runners = (
        init_db()
        .execute("SELECT status, result_recorded FROM runners WHERE task_id = ?", (task_id,))
        .fetchall()
    )
    assert [(r["status"], r["result_recorded"]) for r in runners] == [("exited", 1)]
    assert _state(tmp_path) == before
    assert not (tmp_path / f"mm-fake-{task_id}.txt").exists()


@pytest.mark.integration
def test_delivery_refuses_naming_the_folder_and_what_it_found(checkout, server, source_repo):
    from conftest import approve_pinned
    from middle_manager.delivery import DeliveryError, deliver

    tmp_path, before = checkout
    task_id = _finished(server[1], source_repo)
    head = _git(store.get_task(init_db(), task_id)["worktree_path"], "rev-parse", "HEAD")
    approve_pinned(init_db(), task_id, head.stdout.strip())
    worktree = _lose_git(task_id)

    with pytest.raises(DeliveryError) as exc:
        deliver(task_id, open_pr=False)

    message = str(exc.value)
    assert f"its worktree {worktree} is not a repository of its own" in message
    assert "no .git; contains" in message
    assert _state(tmp_path) == before
    assert not _events(task_id, "delivered")


@pytest.mark.integration
def test_the_cascade_reset_names_the_folder_too(checkout, server, source_repo, monkeypatch):
    """The cascade sync's hard reset (delivery, resume) is proved before it runs."""
    from types import SimpleNamespace

    from middle_manager import stacks

    tmp_path, before = checkout
    task_id = _finished(server[1], source_repo)
    worktree = _lose_git(task_id)
    rewritten = SimpleNamespace(
        on_remote=True,
        diverged=False,
        rewritten_upstream=True,
        remote="origin",
        branch="mm/task-1",
        local_sha="a" * 40,
        remote_sha="b" * 40,
        behind=1,
        replayed=1,
        unread="",
    )
    monkeypatch.setattr(stacks, "task_branch_state", lambda conn, task, **_kw: rewritten)
    # A tip mm recorded (a cascade it knows of): the move is a cascade, not a move
    # outside mm, so the reset is what runs next.
    from middle_manager import worker_push

    monkeypatch.setattr(worker_push, "known_tips", lambda conn, task_id: {"b" * 40})
    ran = []
    monkeypatch.setattr(stacks, "_git", lambda wt, *args: ran.append(args) or (0, ""))

    with pytest.raises(stacks.StackError) as exc:
        stacks.sync_worktree_with_remote(task_id)

    assert f"{worktree} is not a repository of its own" in str(exc.value)
    assert "no .git" in str(exc.value)
    assert not [args for args in ran if args[0] == "reset"]
    assert _state(tmp_path) == before


def test_a_base_clone_that_lost_its_git_is_not_a_repository_to_sync(checkout, source_repo):
    """Rows 17-22: a base clone under .mm/repos without .git never moves the manager's main."""
    tmp_path, before = checkout
    added = repos.add_repo(source_repo)
    clone = Path(added.local_path)
    assert clone.is_relative_to(tmp_path / ".mm" / "repos")
    (clone / ".git").rename(clone / "git-moved")

    with pytest.raises(repos.RepoError) as exc:
        repos.sync_repo(added.name)

    assert "not a git repository" in str(exc.value)
    assert _state(tmp_path) == before
    from middle_manager import git_door

    for args in (
        ["fetch", "--quiet", "origin"],
        ["merge", "--ff-only", "--quiet", "origin/main"],
        ["read-tree", "-m", "-u", "HEAD", "HEAD"],
        ["update-ref", "refs/heads/main", "HEAD"],
        ["branch", "-D", "mm/task-1"],
        ["remote", "add", "forge", "https://example.com/acme/app.git"],
        ["config", "remote.forge.promisor", "true"],
        ["sparse-checkout", "disable"],
    ):
        proc = git_door.run(args, cwd=clone)
        assert proc.returncode == git_door.REFUSED_EXIT, args
        assert "not a git repository" in proc.stderr, args
    assert _state(tmp_path) == before


def test_prune_refuses_in_a_base_clone_that_lost_its_git(checkout, source_repo, monkeypatch):
    """Slot prune's `worktree remove` and `prune` are proved in the base clone.

    The base clone loses its `.git` after prune has read which clone the slot belongs
    to. Unproved, both writes would walk up into the checkout, and `worktree prune`
    there drops the checkout's own registration of a worktree whose folder is away.
    """
    import shutil

    from middle_manager import git_door
    from middle_manager.worktree import reclaim

    tmp_path, before = checkout
    added = repos.add_repo(source_repo)
    clone = Path(added.local_path)
    slot = tmp_path / ".mm" / "worktree-pools" / added.name / "1"
    slot.parent.mkdir(parents=True)
    assert _git(clone, "worktree", "add", "-q", "-b", "mm/task-1", str(slot)).returncode == 0
    away = tmp_path.parent / f"{tmp_path.name}-side"
    assert _git(tmp_path, "worktree", "add", "-q", "-b", "side", str(away)).returncode == 0
    shutil.rmtree(away)
    registered = _git(tmp_path, "worktree", "list", "--porcelain").stdout
    assert "prunable" in registered

    (clone / ".git").rename(clone / "git-moved")
    monkeypatch.setattr(reclaim, "_main_repo_of", lambda checkout: str(clone))
    answers = []
    real_run = git_door.run

    def run(args, **kwargs):
        proc = real_run(args, **kwargs)
        answers.append((args[:2], proc.returncode, proc.stderr))
        return proc

    monkeypatch.setattr(git_door, "run", run)
    entry = reclaim.WorktreeEntry(
        lease_id="", path=str(slot), repo=added.name, task_id=None, task_status=None, branch=""
    )
    reclaim.remove_orphan_slot(entry)

    assert [a[:2] for a in answers] == [
        (["worktree", "remove"], git_door.REFUSED_EXIT),
        (["worktree", "prune"], git_door.REFUSED_EXIT),
    ]
    assert all(str(clone) in stderr for _a, _rc, stderr in answers)
    assert not slot.exists(), "the slot folder still goes, as before"
    assert _git(tmp_path, "worktree", "list", "--porcelain").stdout == registered
    assert _state(tmp_path) == before


def test_prune_keeps_a_slot_without_git_above_a_clean_repository(checkout, source_repo):
    """A finished slot that lost its `.git`, holding a file git never saw.

    Its reads must not be answered by the clean repository above it: that answer
    reads "clean, every commit on a remote" and prune deletes the folder. Prune's
    keep-or-delete call starts with the auto-commit's status read, already under
    the ceiling; prune's own reads (which base clone, which branch, which commits)
    must say "not a repository" too, never name the checkout above.
    """
    from middle_manager.worktree import LeaseManager, reclaim

    tmp_path, _before = checkout
    _git(tmp_path, "commit", "-qam", "the edit, committed: the repository above is clean")
    assert _git(tmp_path, "status", "--porcelain").stdout == ""
    added = repos.add_repo(source_repo)
    conn = init_db()
    repo_row = store.get_repo(conn, added.name)
    task_id = store.add_task(
        conn, run_id=store.create_run(conn, "t"), title="t", repo_id=repo_row["id"]
    )
    lease = LeaseManager("git").acquire(
        repo_path=repo_row["local_path"], repo_id=repo_row["id"], task_id=task_id
    )
    store.update_task_fields(
        conn, task_id, branch=lease.branch, worktree_path=lease.worktree_path, lease_id=lease.id
    )
    store.set_task_status(conn, task_id, "closed")
    slot = Path(lease.worktree_path)
    assert slot.is_relative_to(tmp_path)
    (slot / ".git").unlink()
    (slot / "notes.txt").write_text("written after the last commit; git never saw it\n")

    res = reclaim.prune()

    assert res["removed"] == []
    kept = [s for s in res["skipped"] if s["task_id"] == task_id]
    assert kept and "not a readable git worktree" in kept[0]["reason"], res
    assert (slot / "notes.txt").read_text().startswith("written after")
    assert reclaim._main_repo_of(str(slot)) == "", "the checkout above is not its base clone"
    assert reclaim._branch_of(str(slot)) == ""
    rc, _out = reclaim._git(["rev-list", "--count", "HEAD", "--not", "--remotes"], str(slot))
    assert rc != 0
    assert _git(tmp_path, "status", "--porcelain").stdout == ""
