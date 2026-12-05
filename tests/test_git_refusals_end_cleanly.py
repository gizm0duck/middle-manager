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


def test_slots_sit_inside_the_manager_checkout_here(checkout, server, source_repo):
    tmp_path, _ = checkout
    task_id = _finished(server[1], source_repo)
    worktree = Path(store.get_task(init_db(), task_id)["worktree_path"])
    assert worktree.is_relative_to(tmp_path / ".mm" / "worktree-pools")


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
    )
    monkeypatch.setattr(stacks, "task_branch_state", lambda conn, task: rewritten)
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
