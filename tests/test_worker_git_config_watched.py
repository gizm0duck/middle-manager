"""A worker's git configuration is watched, and only a launch writes it.

The file lives under the Middle Manager home, which a worker can write, and so
does the digest kept beside it. The runner holds what its launch wrote (digest,
inode, change time) in memory for the turn and compares at its end; `mm health`
and `mm doctor` ask the supervisor for it, and only without a supervisor that
holds it do they compare with the launch's event and the digest beside the file.
mm's own git run under a worker's file is refused like the worker's.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from middle_manager import repos, turn_end, worker_push
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.runner import WORKER_ENV_KEYS, worker_env
from middle_manager.supervisor.server import SupervisorServer

ROOT = Path(__file__).resolve().parent.parent


def _events(task_id, kind):
    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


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


def _wait(predicate, what: str, seconds: float = 30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = predicate()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _settled(client, task_id):
    return client.task_status(task_id)["task"]["status"] in {
        "worker_done",
        turn_end.WORKER_STOPPED,
        "failed",
    }


def _live_worker(client, source_repo, gates) -> int:
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions=gates.hold("turn"))[
        "task_id"
    ]
    _wait(
        lambda: (
            store.live_runners_for_task(init_db(), task_id)
            and worker_push.config_path(task_id).exists()
            and _events(task_id, worker_push.CONFIG_WRITTEN)
        ),
        "a live worker with its file",
    )
    return task_id


def _rewrite_file_and_digest(task_id: int) -> None:
    """The worker takes the rule out and makes the digest beside the file agree."""
    import hashlib

    path = worker_push.config_path(task_id)
    subprocess.run(
        ["git", "config", "--file", str(path), "--unset-all", worker_push.RULE_KEY], check=True
    )
    worker_push.digest_path(path).write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")


# ---- the file is watched ----------------------------------------------------- #


def _ended_task(client, source_repo) -> int:
    """A real task whose turn has ended: no worker runs, so a worker env writes its file."""
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions="")["task_id"]
    _wait(lambda: _settled(client, task_id), "the turn to end")
    _wait(lambda: not store.live_runners_for_task(init_db(), task_id), "the runner to retire")
    return task_id


def _rewritten(task_id: int) -> Path:
    env = worker_env(dict(os.environ), task_id=task_id)
    return Path(env["GIT_CONFIG_GLOBAL"])


@pytest.mark.integration
def test_a_launch_records_what_it_wrote_and_health_names_a_task_whose_file_is_gone(
    server, source_repo
):
    _srv, client = server
    task_id = _ended_task(client, source_repo)
    path = _rewritten(task_id)
    assert path == worker_push.config_path(task_id)
    assert worker_push.digest_path(path).is_file()
    written = _events(task_id, worker_push.CONFIG_WRITTEN)[-1]
    stamp = worker_push.recorded_stamp(init_db(), task_id)
    assert stamp is not None and written["digest"] == stamp.digest
    assert worker_push.file_problem(task_id, stamp, beside=True) is None
    assert worker_push.describe_guard(worker_push.guard_status()).startswith(
        "worker push guard: in force —"
    )

    path.write_text(path.read_text() + '[url "https://example.test/"]\n\tpushInsteadOf = x\n')
    said = worker_push.describe_guard(worker_push.guard_status())
    assert "NOT in force for 1 task(s)" in said and f"task-{task_id}" in said
    assert "changed after its launch" in said

    path.unlink()
    status = worker_push.guard_status()
    assert not status["in_force"]
    assert f"task-{task_id}'s file" in worker_push.describe_guard(status)
    assert "is gone" in str(status)

    _rewritten(task_id)
    assert worker_push.guard_status()["in_force"], "the next launch rewrites it"


@pytest.mark.integration
def test_with_no_supervisor_the_digest_beside_the_file_and_the_event_must_agree(
    server, source_repo
):
    _srv, client = server
    task_id = _ended_task(client, source_repo)
    path = _rewritten(task_id)
    _rewrite_file_and_digest(task_id)
    said = worker_push.describe_guard(worker_push.guard_status())
    assert "NOT in force for 1 task(s)" in said and "the push rule is gone" in said

    _rewritten(task_id)
    worker_push.digest_path(path).unlink()
    said = worker_push.describe_guard(worker_push.guard_status())
    assert "the digest kept beside it is gone or changed" in said

    _rewritten(task_id)
    text = path.read_bytes()
    path.unlink()
    path.write_bytes(text)  # the same text, in a file the launch did not write
    said = worker_push.describe_guard(worker_push.guard_status())
    assert "was written again after its launch" in said


def test_a_live_worker_with_no_record_of_its_launch_counts_as_changed():
    assert "counts as changed" in str(worker_push.file_problem(9, None))


@pytest.mark.integration
def test_a_worker_that_rewrites_its_file_and_the_digest_is_still_caught(
    server, source_repo, gates, capsys
):
    from middle_manager.cli import main

    _srv, client = server
    task_id = _live_worker(client, source_repo, gates)
    _rewrite_file_and_digest(task_id)
    capsys.readouterr()
    main(["health"])
    during = capsys.readouterr().out
    assert f"NOT in force for 1 task(s) — task-{task_id}'s file" in during
    assert "the push rule is gone" in during
    gates.release("turn")
    _wait(lambda: _settled(client, task_id), "the turn to end")
    [changed] = _events(task_id, worker_push.CONFIG_CHANGED)
    assert "changed after its launch, and the push rule is gone" in changed["summary"]


@pytest.mark.integration
def test_a_file_put_back_as_it_was_is_still_a_change(server, source_repo, gates):
    _srv, client = server
    task_id = _live_worker(client, source_repo, gates)
    path = worker_push.config_path(task_id)
    as_written = path.read_bytes()
    path.write_text("")
    path.unlink()
    path.write_bytes(as_written)
    gates.release("turn")
    _wait(lambda: _settled(client, task_id), "the turn to end")
    [changed] = _events(task_id, worker_push.CONFIG_CHANGED)
    assert "was written again after its launch" in changed["summary"]


@pytest.mark.integration
def test_a_receipt_during_a_turn_never_rewrites_the_workers_file(server, source_repo, gates):
    from middle_manager import receipt

    _srv, client = server
    task_id = _live_worker(client, source_repo, gates)
    path = worker_push.config_path(task_id)
    path.write_text("")
    receipt.run(task_id, ["true"])
    assert path.read_text() == "", "only a launch writes a live task's file"
    assert worker_push.holds_rule(worker_push.side_path(task_id)), "the receipt's own file"
    gates.release("turn")
    _wait(lambda: _settled(client, task_id), "the turn to end")
    assert _events(task_id, worker_push.CONFIG_CHANGED)


@pytest.mark.integration
def test_a_file_changed_during_the_turn_is_an_event_health_shows(
    server, source_repo, gates, capsys
):
    from middle_manager.cli import main

    _srv, client = server
    task_id = _live_worker(client, source_repo, gates)
    path = worker_push.config_path(task_id)
    subprocess.run(
        ["git", "config", "--file", str(path), "--unset-all", worker_push.RULE_KEY], check=True
    )
    gates.release("turn")
    _wait(lambda: _settled(client, task_id), "the turn to end")

    [changed] = _events(task_id, worker_push.CONFIG_CHANGED)
    assert "the push rule is gone" in changed["summary"]
    capsys.readouterr()
    main(["health"])
    out = capsys.readouterr().out
    assert f"worker git configuration: task {task_id}'s git configuration" in out
    assert f"NOT in force for 1 task(s) — task-{task_id}'s file" in out


def test_doctors_fallback_for_a_failed_guard_check_prints(monkeypatch):
    from middle_manager.setup import doctor

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_push, "guard_status", boom)
    fallback = doctor._worker_push_guard()
    said = worker_push.describe_guard(fallback)
    assert said.startswith("worker push guard: NOT in force — the check itself failed: boom")


@pytest.mark.integration
def test_a_launch_whose_configuration_cannot_be_written_says_so_plainly(server, source_repo):
    _srv, client = server
    blocker = worker_push.config_dir()
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a folder")
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions="")["task_id"]
    _wait(lambda: client.task_status(task_id)["task"]["status"] == "failed", "the launch to fail")
    [error] = _events(task_id, "error")
    assert error["summary"].startswith("the worker was not launched: its git configuration")
    assert "runner crashed" not in error["summary"]
    assert worker_push.describe_guard(worker_push.guard_status()).startswith(
        "worker push guard: NOT in force — "
    )
    assert "no worker is launched until it can be written" in worker_push.describe_guard(
        worker_push.guard_status()
    )


@pytest.mark.integration
def test_a_closed_or_merged_tasks_file_is_removed(server, source_repo):
    from middle_manager import delivery, lifecycle

    _srv, client = server
    added = repos.add_repo(source_repo)
    closed = client.dispatch_task(repo=added.name, title="a", instructions="")["task_id"]
    merged = client.dispatch_task(repo=added.name, title="b", instructions="")["task_id"]
    for task_id in (closed, merged):
        _wait(lambda task_id=task_id: _settled(client, task_id), "the turn to end")
        assert worker_push.config_path(task_id).exists()

    lifecycle.close_task(closed, "done with it")
    delivery.record_merged(merged, "a" * 40)

    for task_id in (closed, merged):
        path = worker_push.config_path(task_id)
        assert not path.exists() and not worker_push.digest_path(path).exists()
    assert worker_push.guard_status()["in_force"]


def test_a_system_level_push_rewrite_is_named(mm_home, tmp_path, monkeypatch):
    system = tmp_path / "system.gitconfig"
    system.write_text(
        '[url "ssh://elsewhere.invalid/"]\n\tpushInsteadOf = https://forge.invalid/\n'
    )
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    status = worker_push.guard_status()
    assert status["system_rewrites"] == ["https://forge.invalid/ -> ssh://elsewhere.invalid/"]
    said = worker_push.describe_guard(status)
    assert said.startswith("worker push guard: in force, with a problem — the system git")
    assert "https://forge.invalid/" in said


# ---- only a worker runs under it, and anything under it is refused ------------ #


@pytest.mark.integration
def test_mms_own_push_under_a_workers_file_is_refused_too(server, source_repo):
    """`env -u MM_WORKER -u MM_TASK_ID mm task push <id>` from a worker's shell.

    mm's own git reads the GIT_CONFIG_GLOBAL it inherits, as it reads a user's own:
    under a worker's file its push is refused like the worker's.
    """
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions="")["task_id"]
    _wait(lambda: _settled(client, task_id), "the turn to end")
    task = store.get_task(init_db(), task_id)
    worktree, branch = task["worktree_path"], task["branch"]
    Path(worktree, "later.txt").write_text("x\n")
    subprocess.run(["git", "-C", worktree, "add", "later.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            worktree,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            "later",
        ],
        check=True,
    )
    head = subprocess.run(
        ["git", "-C", worktree, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    env = worker_env(dict(os.environ), task_id=task_id, worktree=worktree)
    for key in ("MM_WORKER", "MM_TASK_ID"):
        env.pop(key)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")])
    proc = subprocess.run(
        [sys.executable, "-m", "middle_manager", "task", "push", str(task_id)],
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    on_forge = subprocess.run(
        ["git", "-C", source_repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert on_forge != head, proc.stdout + proc.stderr
    assert proc.returncode != 0


def test_the_suite_drops_what_makes_a_process_a_worker():
    assert set(WORKER_ENV_KEYS) == {"MM_WORKER", "MM_TASK_ID", "GIT_CONFIG_GLOBAL"}
    assert not set(WORKER_ENV_KEYS) & set(os.environ)
    assert os.environ["GIT_ALLOW_PROTOCOL"] == f"file:{worker_push.HELPER}"
    assert os.environ["GIT_SSH_COMMAND"] == "false"


def test_a_git_the_suite_starts_from_an_environment_built_from_nothing_is_local_only(tmp_path):
    """The suite's limit is a wall: it is written into every git's own environment."""
    bare = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    said = subprocess.run(
        ["git", "-c", "alias.e=!env", "e"], env=bare, cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert f"GIT_ALLOW_PROTOCOL=file:{worker_push.HELPER}" in said
    assert "GIT_SSH_COMMAND=false" in said
    proc = subprocess.run(
        ["git", "ls-remote", "https://example.invalid/a/b.git"],
        env=bare,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0 and "not allowed" in proc.stderr


@pytest.mark.integration
def test_this_suite_run_by_a_worker_can_still_push_to_its_own_local_forges(mm_home, tmp_path):
    """A test of this suite whose fixtures push with plain git, run under a worker's env.

    Its pushes (a person's clone pushing to the local forge, the supervisor's own)
    are freed of the worker's file by the suite's conftest alone: mm's own git
    reads whatever ``GIT_CONFIG_GLOBAL`` it is given.
    """
    env = worker_env(dict(os.environ), task_id=5)
    assert worker_push.holds_rule(Path(env["GIT_CONFIG_GLOBAL"]))
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")])
    target = (
        "tests/test_branch_moved_outside_mm.py::"
        "test_a_persons_push_the_worker_pulled_is_not_blamed_on_the_worker"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={tmp_path / 'inner'}",
            target,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert "1 passed" in proc.stdout
