"""mm knows how far behind each base clone is and which of a repo's own rules changed.

Issue #147: nothing said how stale a base clone was, so answers and plans could
rest on an old copy. Issue #148: the manager planned and briefed before reading
the repository's own rules (AGENTS.md, CONTRIBUTING, CODEOWNERS, CI, hooks), and
nothing said which of them had changed since it last read them. These tests use
real git in temp dirs and never touch the network.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from middle_manager import cli, environment, repo_rules, repos
from middle_manager.state import db, init_db, store


def _git(path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


RULE_FILES = {
    "AGENTS.md": "# Rules\nRun make test.\n",
    "services/billing/AGENTS.md": "# Billing rules\nNever log card numbers.\n",
    "CLAUDE.md": "See AGENTS.md.\n",
    "CONTRIBUTING.md": "Open an issue first.\n",
    ".github/CODEOWNERS": "* @acmecorp/core\n",
    ".github/pull_request_template.md": "## Why\n",
    ".github/workflows/ci.yml": "on: push\n",
    ".pre-commit-config.yaml": "repos: []\n",
    ".githooks/pre-commit": "#!/bin/sh\n",
    ".claude/settings.json": "{}\n",
    ".claude/commands/ship.md": "ship it\n",
    ".agents/skills/deploy/SKILL.md": "---\nname: deploy\n---\n",
    "docs/adr/0001-use-postgres.md": "# Use Postgres\n",
    ".cursorrules": "be brief\n",
}

LOOK_ALIKES = {
    "AGENTS.md.orig": "old\n",
    "docs/agents.md": "a page about agents\n",
    "src/MY_AGENTS.md": "not a rules file\n",
    "tools/CODEOWNERS": "not where GitHub reads owners\n",
    "src/adr/notes.md": "not under docs\n",
    ".github/workflows-old/ci.yml": "retired\n",
    ".claude/settings.local.json": "{}\n",
    "README.md": "# acmecorp widgets\n",
}


@pytest.fixture
def ruled_repo(tmp_path) -> Path:
    """A source repo (its own forge, per conftest) with rule files and look-alikes."""
    root = tmp_path / "widgets"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.com")
    _write(root, {**RULE_FILES, **LOOK_ALIKES})
    _commit(root, "init")
    return root


def _index(name: str) -> dict[str, dict]:
    conn = init_db()
    row = store.get_repo(conn, name)
    return {
        r["path"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM repo_rule_files WHERE repo_id = ?", (row["id"],)
        ).fetchall()
    }


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("AGENTS.md", "instructions"),
        ("a/b/c/AGENTS.md", "instructions"),
        ("web/CLAUDE.md", "instructions"),
        (".cursor/rules/style.mdc", "instructions"),
        (".github/copilot-instructions.md", "instructions"),
        (".github/instructions/api.instructions.md", "instructions"),
        (".claude/rules/testing.md", "instructions"),
        ("CONTRIBUTING", "contributing"),
        ("docs/contributing.rst", "contributing"),
        ("CODEOWNERS", "ownership"),
        ("docs/CODEOWNERS", "ownership"),
        (".github/PULL_REQUEST_TEMPLATE.md", "review"),
        (".github/PULL_REQUEST_TEMPLATE/feature.md", "review"),
        (".agents/review/checklist.md", "review"),
        (".github/workflows/deploy.yaml", "ci"),
        (".pre-commit-config.yaml", "hooks"),
        (".githooks/commit-msg", "hooks"),
        (".claude/settings.json", "harness-settings"),
        (".claude/agents/reviewer.md", "skill"),
        (".agents/skills/a/b/SKILL.md", "skill"),
        ("docs/architecture/decisions/0002-queues.md", "decision-record"),
        ("doc/adr/0001-record.md", "decision-record"),
        ("docs/ADRs/0003.md", "decision-record"),
    ],
)
def test_rule_files_are_recognised_with_their_kind(path: str, kind: str) -> None:
    assert repo_rules.classify(path) == kind
    assert kind in repo_rules.KINDS


@pytest.mark.parametrize("path", sorted(LOOK_ALIKES))
def test_look_alikes_are_not_rule_files(path: str) -> None:
    assert repo_rules.classify(path) is None


def test_registration_indexes_every_rule_file_as_new_and_no_look_alike(
    mm_home, ruled_repo, capsys
) -> None:
    assert cli.main(["repo", "add", str(ruled_repo)]) == 0
    out = capsys.readouterr().out
    assert f"rules: {len(RULE_FILES)} files indexed, none read yet" in out

    index = _index("widgets")
    assert set(index) == set(RULE_FILES)
    assert index["services/billing/AGENTS.md"]["kind"] == "instructions"
    tip = _git(ruled_repo, "rev-parse", "HEAD")
    for path, row in index.items():
        assert row["blob"] == _git(ruled_repo, "rev-parse", f"HEAD:{path}")
        assert row["scanned_commit"] == tip
        assert row["read_blob"] is None
    # A reference, never a copy: no file text is stored anywhere in the index.
    stored = json.dumps(index)
    assert "Never log card numbers" not in stored


# --------------------------------------------------------------------------- #
# What changed since it was last read
# --------------------------------------------------------------------------- #


def test_rules_report_shows_changed_unchanged_removed_and_new(mm_home, ruled_repo, capsys) -> None:
    repos.add_repo(str(ruled_repo))
    assert cli.main(["repo", "rules", "widgets", "--read-all"]) == 0
    capsys.readouterr()
    base = store.get_repo(init_db(), "widgets")["local_path"]
    head_before = _git(base, "rev-parse", "HEAD")

    _write(ruled_repo, {"AGENTS.md": "# Rules\nRun make test-fast.\nAsk before migrations.\n"})
    (ruled_repo / ".github" / "CODEOWNERS").unlink()
    _write(ruled_repo, {".github/workflows/release.yml": "on: tag\n"})
    _commit(ruled_repo, "rules moved")

    assert cli.main(["repo", "rules", "widgets", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    states = {f["path"]: f for f in report["files"]}
    assert states["AGENTS.md"]["state"] == "changed since read"
    assert "+Ask before migrations." in states["AGENTS.md"]["diff"]
    assert "-Run make test." in states["AGENTS.md"]["diff"]
    assert (states["AGENTS.md"]["lines_added"], states["AGENTS.md"]["lines_removed"]) == (2, 1)
    assert states["CONTRIBUTING.md"]["state"] == "unchanged"
    assert states["CONTRIBUTING.md"]["diff"] is None
    assert states[".github/CODEOWNERS"]["state"] == "removed"
    assert states[".github/workflows/release.yml"]["state"] == "new"
    assert report["commit"] == _git(ruled_repo, "rev-parse", "HEAD")
    assert report["behind"] == 1
    assert report["summary"].startswith("rules: 1 changed, 1 new, 1 removed since last read")

    # The scan fetched but never moved the base clone or touched its files.
    assert _git(base, "rev-parse", "HEAD") == head_before
    assert "Ask before migrations" not in (Path(base) / "AGENTS.md").read_text()
    assert _git(base, "status", "--porcelain") == ""

    assert cli.main(["repo", "rules", "widgets"]) == 0
    text = capsys.readouterr().out
    assert "changed since read" in text and "+2 -1 lines" in text
    assert "1 commit behind origin/main" in text
    assert "--read PATH" in text


def test_the_text_diff_is_capped_per_file(mm_home, ruled_repo) -> None:
    repos.add_repo(str(ruled_repo))
    repo_rules.mark_read("widgets", None)
    _write(ruled_repo, {"AGENTS.md": "".join(f"rule {i}\n" for i in range(300))})
    _commit(ruled_repo, "long rules")
    report = repo_rules.check("widgets")
    agents = next(f for f in report.files if f.path == "AGENTS.md")
    assert len(agents.diff.splitlines()) == repo_rules.DIFF_LINE_CAP + 1
    assert "more diff lines" in agents.diff.splitlines()[-1]
    assert agents.lines_added == 300


def test_read_and_note_are_recorded_against_the_listed_blob(mm_home, ruled_repo, capsys) -> None:
    repos.add_repo(str(ruled_repo))
    assert (
        cli.main(["repo", "rules", "widgets", "--note", "AGENTS.md", "how to run the tests"]) == 0
    )
    assert cli.main(["repo", "rules", "widgets", "--read", "./AGENTS.md", "CLAUDE.md"]) == 0
    out = capsys.readouterr().out
    assert "AGENTS.md: note set" in out
    blob = _git(ruled_repo, "rev-parse", "HEAD:AGENTS.md")
    assert f"AGENTS.md@{blob[:7]}: marked read" in out

    index = _index("widgets")
    assert index["AGENTS.md"]["note"] == "how to run the tests"
    assert index["AGENTS.md"]["read_blob"] == blob and index["AGENTS.md"]["read_at"]
    assert index["CLAUDE.md"]["read_blob"]
    assert index["CONTRIBUTING.md"]["read_blob"] is None

    report = repo_rules.check("widgets")
    states = {f.path: f.state for f in report.files}
    assert states["AGENTS.md"] == "unchanged" and states["CONTRIBUTING.md"] == "new"
    assert any(f.note == "how to run the tests" for f in report.files)

    # An unknown path changes nothing and says how to see what is indexed.
    assert cli.main(["repo", "rules", "widgets", "--read", "AGENTS.md", "nope.md"]) == 1
    assert "nope.md" in capsys.readouterr().err
    assert cli.main(["repo", "rules", "widgets", "--note", "AGENTS.md", ""]) == 0
    assert _index("widgets")["AGENTS.md"]["note"] is None


def test_a_removed_file_marked_read_leaves_the_index(mm_home, ruled_repo) -> None:
    repos.add_repo(str(ruled_repo))
    (ruled_repo / ".cursorrules").unlink()
    _commit(ruled_repo, "drop cursor rules")
    repo_rules.check("widgets")
    assert _index("widgets")[".cursorrules"]["removed_at"]
    assert repo_rules.mark_read("widgets", [".cursorrules"]) == [
        ".cursorrules: removed from the repository, dropped from the index"
    ]
    assert ".cursorrules" not in _index("widgets")


# --------------------------------------------------------------------------- #
# Sync and list say how fresh the clone is and what changed
# --------------------------------------------------------------------------- #


def test_sync_prints_how_far_behind_it_was_and_the_rules_summary(
    mm_home, ruled_repo, capsys
) -> None:
    repos.add_repo(str(ruled_repo))
    repo_rules.mark_read("widgets", None)
    _write(ruled_repo, {"CLAUDE.md": "See AGENTS.md first.\n"})
    _commit(ruled_repo, "one")
    _git(ruled_repo, "commit", "--allow-empty", "-qm", "two")

    assert cli.main(["repo", "sync", "widgets"]) == 0
    out = capsys.readouterr().out
    assert "before this sync: 2 commits behind origin/main" in out
    assert "rules: 1 changed since last read (see `mm repo rules widgets`)" in out

    assert cli.main(["repo", "sync", "widgets"]) == 0
    assert "before this sync: up to date with origin/main" in capsys.readouterr().out

    assert cli.main(["repo", "list"]) == 0
    listed = capsys.readouterr().out
    assert "base clone: up to date with remote main at the last fetch" in listed
    assert "rules: 1 changed since last read" in listed


def test_list_shows_the_behind_count_from_the_last_fetch(mm_home, ruled_repo, capsys) -> None:
    repos.add_repo(str(ruled_repo))
    for i in range(3):
        _git(ruled_repo, "commit", "--allow-empty", "-qm", f"c{i}")
    repo_rules.check("widgets")  # fetches without moving the clone
    assert cli.main(["repo", "list"]) == 0
    assert "base clone: 3 commits behind remote main" in capsys.readouterr().out


def test_a_repo_registered_before_the_index_says_so(mm_home, ruled_repo, capsys) -> None:
    repos.add_repo(str(ruled_repo))
    conn = init_db()
    conn.execute("DELETE FROM repo_rule_files")
    store.update_repo_fields(conn, "widgets", rules_commit=None, fetched_at=None)
    assert cli.main(["repo", "list"]) == 0
    out = capsys.readouterr().out
    assert "freshness unknown until `mm repo sync widgets`" in out
    assert "rules: not indexed yet (run `mm repo rules widgets`)" in out


# --------------------------------------------------------------------------- #
# The brief names the rules as path@blob
# --------------------------------------------------------------------------- #


def test_the_environment_block_lists_rule_files_as_path_at_blob(
    mm_home, ruled_repo, tmp_path
) -> None:
    repos.add_repo(str(ruled_repo))
    conn = init_db()
    repo_row = store.get_repo(conn, "widgets")
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="build it", repo_id=repo_row["id"])
    prepared = environment.prepare(
        conn, repo_row, task_id=task_id, worktree=str(tmp_path / "wt"), branch=None
    )
    lines = [line for line in prepared.block.splitlines() if "own rule files" in line]
    assert len(lines) == 1
    blob = _git(ruled_repo, "rev-parse", "HEAD:services/billing/AGENTS.md")
    assert f"`services/billing/AGENTS.md@{blob[:7]}`" in lines[0]
    assert "Never log card numbers" not in prepared.block
    assert "README.md@" not in lines[0]


def test_the_block_has_no_rules_line_without_an_index() -> None:
    env = environment.for_repo(None)
    block = environment.render(env, task_id=1, evidence_path="/wt/1/.mm-evidence")
    assert "own rule files" not in block


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #


def test_a_version_30_database_gains_the_index_and_freshness_columns(mm_home) -> None:
    conn = init_db()
    conn.execute("DROP TABLE repo_rule_files")
    for col in ("behind_count", "fetched_at", "rules_commit"):
        conn.execute(f"ALTER TABLE repos DROP COLUMN {col}")
    conn.execute("PRAGMA user_version = 30")
    conn.commit()

    migrated = init_db()
    assert db.schema_version(migrated) == db.SCHEMA_VERSION == 31
    assert {"repo_id", "path", "kind", "blob", "note", "read_blob", "read_at"} <= (
        db._column_names(migrated, "repo_rule_files")
    )
    assert {"behind_count", "fetched_at", "rules_commit"} <= db._column_names(migrated, "repos")
    init_db()  # running again is a no-op
