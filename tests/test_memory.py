"""Hermetic tests for durable instance memory under .mm/memory/."""

from __future__ import annotations

import subprocess

import pytest

from middle_manager import memory, repos
from middle_manager.cli import main


@pytest.fixture
def mm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    return tmp_path / ".mm"


def _make_source_repo(path) -> str:
    path.mkdir(parents=True)
    run = lambda *a: subprocess.run(  # noqa: E731
        ["git", *a], cwd=path, check=True, capture_output=True
    )
    run("init", "-q", "-b", "main")
    run("config", "user.name", "t")
    run("config", "user.email", "t@t")
    (path / "file.txt").write_text("hello\n")
    run("add", ".")
    run("commit", "-qm", "init")
    return str(path)


def test_ensure_layout_seeds_instance_tier(mm_home) -> None:
    memory.ensure_memory_layout()
    assert memory.index_path().exists()
    assert memory.board_path().exists()
    assert memory.repos_root().is_dir()
    assert "# Work board" in memory.board_path().read_text()
    # Nothing loads the old rule files, so a new installation is not invited to fill them.
    assert not memory.preferences_path().exists()
    assert not memory.relationships_path().exists()
    index = memory.index_path().read_text()
    assert "mm learn" in index and "mm note" in index and "mm memory triage" in index


def test_memory_show_works_without_the_old_rule_files(mm_home, capsys) -> None:
    from middle_manager.cli import main

    assert main(["memory", "show"]) == 0
    out = capsys.readouterr().out
    assert "preferences.md" not in out and "mm learn list" in out


def test_worker_context_points_at_absolute_repo_memory(mm_home) -> None:
    memory.seed_repo_memory("widgets")
    ctx = memory.worker_context("widgets")
    # Absolute paths so a worker (cwd = its worktree) can reach them.
    assert str(memory.repo_notes_path("widgets")) in ctx
    assert str(memory.repo_tasks_path("widgets")) in ctx
    assert memory.repo_notes_path("widgets").is_absolute()
    assert "progress" in ctx.lower()
    # Workers post their plan first so the manager can review/steer early.
    assert "plan" in ctx.lower()


def test_worker_context_carries_the_protocol_briefs_no_longer_restate(mm_home) -> None:
    """Issue #149: the how lives in the preamble and the repo's rules, once for every task."""
    flat = " ".join(memory.worker_context("widgets", task_id=7).split())
    # The repo's own rules come first, and the plan says how the work is verified.
    assert "Before you plan, read the repo's rule files" in flat
    assert "Say how you will verify the work, citing the repo rule or command" in flat
    assert flat.index("rule files") < flat.index("--phase plan")
    # A wrong brief or out-of-scope work stops the worker; scope never widens quietly.
    assert "If the brief turns out wrong" in flat
    assert '"Flagged, not done"' in flat and "Never widen scope silently" in flat
    assert '"Outside scope, required to build"' in flat
    # A gate that fails twice is the user's call, and no gate is loosened.
    assert "fails twice with a fix in between" in flat and "the user's call" in flat
    assert "Never loosen or skip a gate" in flat


def test_ensure_layout_is_idempotent_and_preserves_edits(mm_home) -> None:
    memory.ensure_memory_layout()
    memory.preferences_path().write_text("# Preferences\n\n- likes terse updates\n")
    memory.ensure_memory_layout()  # must not clobber
    assert "likes terse updates" in memory.preferences_path().read_text()


def test_seed_repo_memory_creates_dir_with_notes_and_tasks(mm_home) -> None:
    repo_dir = memory.seed_repo_memory("widgets", origin="https://x/widgets", default_branch="main")
    assert repo_dir.is_dir()
    notes = memory.repo_notes_path("widgets").read_text()
    assert "# widgets — notes" in notes
    assert "https://x/widgets" in notes
    assert "main" in notes
    assert memory.repo_tasks_path("widgets").exists()
    assert "# widgets — follow-ups" in memory.repo_tasks_path("widgets").read_text()


def test_seed_repo_memory_preserves_existing_learnings(mm_home) -> None:
    memory.seed_repo_memory("widgets", origin="https://x/widgets", default_branch="main")
    notes = memory.repo_notes_path("widgets")
    notes.write_text(notes.read_text() + "\n- learned: run `make check`\n")
    memory.seed_repo_memory("widgets", origin="https://x/widgets", default_branch="main")
    assert "learned: run `make check`" in notes.read_text()  # existing note preserved


def test_add_repo_seeds_per_repo_memory(tmp_path, mm_home) -> None:
    source = _make_source_repo(tmp_path / "source")
    repos.add_repo(source)
    assert memory.repo_dir("source").is_dir()
    assert "# source — notes" in memory.repo_notes_path("source").read_text()
    assert memory.repo_tasks_path("source").exists()


def test_cli_memory_path_instance_and_repo(tmp_path, mm_home, capsys) -> None:
    assert main(["memory", "path"]) == 0
    assert str(memory.memory_dir()) in capsys.readouterr().out

    assert main(["memory", "path", "--repo", "svc"]) == 0
    assert str(memory.repo_dir("svc")) in capsys.readouterr().out


def test_cli_memory_show_instance_tier(tmp_path, mm_home, capsys) -> None:
    assert main(["memory", "show"]) == 0
    out = capsys.readouterr().out
    assert "tasks.md" in out  # the manager's work board
    assert "improvements.md" in out
    # An older installation's rule files are still shown while they exist.
    memory.preferences_path().write_text("# Preferences\n\n- likes terse updates\n")
    assert main(["memory", "show"]) == 0
    assert "likes terse updates" in capsys.readouterr().out


def test_cli_memory_init_seeds_registered_repos(tmp_path, mm_home, capsys) -> None:
    source = _make_source_repo(tmp_path / "svc")
    repos.add_repo(source)
    memory.repo_notes_path("svc").unlink()  # simulate a note that went missing
    assert main(["memory", "init"]) == 0
    assert "seeded" in capsys.readouterr().out
    assert memory.repo_notes_path("svc").exists()
