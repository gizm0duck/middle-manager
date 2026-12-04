"""A worker runs only the mm commands its protocol names, and only for its own task.

Review finding C1 (2026-12-04): the worker check guarded two commands, while a worker's
default tool profile allows ``Bash(mm:*)``, so a worker could approve its own review,
deliver, turn merge authority on or set any task's status.
"""

from __future__ import annotations

import re

import pytest

from middle_manager import cli, environment, memory, worker_process
from middle_manager.providers.command_rules import command_rules
from middle_manager.supervisor.runner import worker_env
from middle_manager.turn_end import StopVerdict

_MM_COMMAND = re.compile(r"`(?:\./bin/)?mm ([a-z][a-z-]*)")


@pytest.fixture
def mm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    monkeypatch.delenv(worker_process.ENV, raising=False)
    monkeypatch.delenv(worker_process.TASK_ENV, raising=False)
    return tmp_path / ".mm"


@pytest.fixture
def as_worker(mm_home, monkeypatch):
    monkeypatch.setenv(worker_process.ENV, "1")
    monkeypatch.setenv(worker_process.TASK_ENV, "12")
    return mm_home


def _worker_facing_text() -> str:
    """Every block of text a worker is handed, in its widest variant."""
    blocks = [
        memory.worker_context("backend", task_id=12, ends_at="done"),
        memory.worker_context("backend", task_id=12, ends_at="review"),
        memory._repo_tasks_template("backend"),
        command_rules("claude", branch="mm/task-12"),
        command_rules("codex", branch="mm/task-12"),
    ]
    for ends_at in ("done", "review"):
        for hook in (False, True):
            blocks.append(
                environment.render(
                    environment.RepoEnvironment(
                        repo="backend",
                        compose_stack="yes",
                        db_port_base=55000,
                        push_hook_runs_full_suite=hook,
                        local_gate="make test",
                        db_url_template="postgresql://localhost:{port}/{name}",
                        test_db_url_template="postgresql://localhost:{port}/{name}_test",
                        source_line_ceiling=800,
                        needs_elevated_localhost=True,
                    ),
                    task_id=12,
                    evidence_path="/wt/12/.mm-evidence",
                    compose_project="mm-task-12",
                    db_port=55012,
                    branch="mm/task-12",
                    ends_at=ends_at,
                )
            )
    for phase in ("done", "review"):
        blocks.append(
            StopVerdict(stopped=True, reasons=["x"], expected_phase=phase).resume_message()
        )
    return "\n".join(blocks)


def test_every_mm_command_worker_text_names_is_one_a_worker_may_run(mm_home) -> None:
    """C1: the allowlist is derived from the worker-facing text and cannot drift from it."""
    named = set(_MM_COMMAND.findall(_worker_facing_text()))
    assert named, "the scan found no mm command at all; the pattern is wrong"
    assert named <= worker_process.WORKER_COMMANDS, sorted(named - worker_process.WORKER_COMMANDS)


@pytest.mark.parametrize(
    "argv",
    [
        ["review", "approve", "12"],
        ["deliver", "12"],
        ["config", "authority", "--allow-merge"],
        ["task", "set-status", "12", "delivered", "--note", "x"],
        ["task", "12"],
        ["stack", "merge", "12"],
        ["deck", "answer", "k", "yes"],
        ["dispatch", "--repo", "backend", "--title", "t"],
    ],
)
def test_a_worker_is_refused_every_command_outside_its_protocol(as_worker, capsys, argv) -> None:
    """C1: a worker could approve its own review, deliver, merge or change config."""
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert f"`mm {argv[0]}` is not a worker command" in err
    assert "`mm progress`" in err


def test_a_worker_may_still_ask_for_help(as_worker) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["review", "--help"])
    assert exc.value.code == 0


def test_a_worker_reports_progress_on_its_own_task_only(as_worker, capsys) -> None:
    """C1: a worker could write another task's progress, reflection or report."""
    assert cli.main(["progress", "13", "--phase", "implement", "--note", "x"]) == 2
    assert "serves task 12, not task 13" in capsys.readouterr().err
    assert cli.main(["reflect", "13", "--self", "a", "--manager", "b"]) == 2
    assert cli.main(["report", "13"]) == 2
    capsys.readouterr()

    cli.main(["progress", "12", "--phase", "implement", "--note", "x"])
    assert "serves task" not in capsys.readouterr().err


def test_a_hook_in_a_worker_does_nothing_and_succeeds(as_worker, capsys, monkeypatch) -> None:
    """C1: a worktree carrying the harness hooks must neither fail nor load the manager."""

    def loaded(*_args):
        raise AssertionError("a worker's hook loaded the manager's hook handler")

    monkeypatch.setattr("middle_manager.hooks.handle_hook_stdin", loaded)
    assert cli.main(["hook", "session-start"]) == 0
    assert cli.main(["hook", "stop"]) == 0
    assert capsys.readouterr() == ("", "")


def test_the_manager_is_not_restricted(mm_home, capsys) -> None:
    assert worker_process.command_refusal(["review", "approve", "12"]) is None
    assert worker_process.task_refusal(13) is None


def test_the_runner_binds_each_worker_to_its_task(mm_home) -> None:
    """C1: the worker's environment names the task it serves; a stale value never leaks."""
    env = worker_env({"PATH": "/usr/bin", worker_process.TASK_ENV: "99"}, task_id=12)
    assert env[worker_process.ENV] == "1"
    assert env[worker_process.TASK_ENV] == "12"
    assert worker_process.TASK_ENV not in worker_env({worker_process.TASK_ENV: "99"})
