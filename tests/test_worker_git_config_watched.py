"""A worker's git configuration is watched, and only a worker runs under it.

The file lives under the Middle Manager home, which a worker can write. Each
launch rewrites it and keeps its digest beside it; the end of the turn compares,
and `mm health` and `mm doctor` say "in force" only while every task's file is as
written. Middle Manager's own git, and this repository's suite, never run under
a worker's file they inherited.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from middle_manager import git_door, repos, turn_end, worker_push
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


# ---- the file is watched ----------------------------------------------------- #


def test_a_launch_writes_the_digest_and_health_names_a_task_whose_file_is_gone(mm_home):
    env = worker_env({"HOME": str(mm_home.parent), "PATH": os.environ["PATH"]}, task_id=7)
    path = Path(env["GIT_CONFIG_GLOBAL"])
    assert worker_push.digest_path(path).is_file()
    assert worker_push.file_problem(7) is None
    assert worker_push.describe_guard(worker_push.guard_status()).startswith(
        "worker push guard: in force —"
    )

    path.write_text(path.read_text() + '[url "https://example.test/"]\n\tpushInsteadOf = x\n')
    said = worker_push.describe_guard(worker_push.guard_status())
    assert "NOT in force for 1 task(s)" in said and "task-7" in said
    assert "changed after its launch" in said

    path.unlink()
    status = worker_push.guard_status()
    assert not status["in_force"]
    assert "task-7's file" in worker_push.describe_guard(status) and "is gone" in str(status)

    worker_env({"HOME": str(mm_home.parent), "PATH": os.environ["PATH"]}, task_id=7)
    assert worker_push.guard_status()["in_force"], "the next launch rewrites it"


def test_a_file_changed_during_the_turn_is_an_event_health_shows(
    server, source_repo, gates, capsys
):
    from middle_manager.cli import main

    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions=gates.hold("turn"))[
        "task_id"
    ]
    _wait(lambda: store.live_runners_for_task(init_db(), task_id), "a live worker")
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


# ---- only a worker runs under it --------------------------------------------- #


def test_mms_own_git_never_runs_under_a_workers_file_it_inherited(mm_home, monkeypatch):
    path = worker_push.write_config(dict(os.environ), 5, None)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(path))
    inherited = git_door.run(["config", "--global", "--get-all", worker_push.RULE_KEY], cwd=None)
    assert inherited.returncode != 0, "mm's own git read the worker's file"
    given = git_door.run(
        ["config", "--global", "--get-all", worker_push.RULE_KEY], cwd=None, env=dict(os.environ)
    )
    assert given.returncode == 0, "an environment the caller passes is left as it is"


def test_the_suite_drops_what_makes_a_process_a_worker():
    assert set(WORKER_ENV_KEYS) == {"MM_WORKER", "MM_TASK_ID", "GIT_CONFIG_GLOBAL"}
    assert not set(WORKER_ENV_KEYS) & set(os.environ)
    assert os.environ["GIT_ALLOW_PROTOCOL"] == f"file:{worker_push.HELPER}"
    assert os.environ["GIT_SSH_COMMAND"] == "false"


def test_this_suite_run_by_a_worker_can_still_push_to_its_own_local_forges(mm_home, tmp_path):
    """A test of this suite whose fixtures push with plain git, run under a worker's env.

    Its pushes (a person's clone pushing to the local forge) are plain ``git push``
    in the test's own process, which only the suite's conftest frees of the
    worker's file; the supervisor's own push is freed by ``git_door`` as well.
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
