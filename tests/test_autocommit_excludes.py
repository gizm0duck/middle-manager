"""The end-of-task auto-commit stages the branch's work, not the review's evidence.

The supervisor commits for a worker that finished without committing, so the
manager always has a reviewable head. That used to be a blanket `git add -A`,
which on 2026-09-02 swept a task's untracked evidence directory into the commit
and forced a rebuilt clean commit before it could ship.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import process_group, repos
from middle_manager.providers.base import TaskSpec
from middle_manager.state import init_db, store
from middle_manager.supervisor import autocommit
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.runner import _finalize_worktree
from middle_manager.supervisor.server import SupervisorServer


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _write(root: Path, rel: str, text: str = "x\n"):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return target


@pytest.fixture
def worktree(tmp_path):
    """A git repo with a .gitignore, standing in for a worker's leased worktree."""
    from conftest import make_git_repo as _make

    path = Path(_make(tmp_path / "wt"))
    _write(path, ".gitignore", "node_modules/\n*.tmp\n")
    _git(path, "add", ".gitignore")
    _git(path, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "ignore rules")
    return path


def _spec(worktree):
    return TaskSpec(
        task_id=76,
        title="polish the sheet",
        instructions="",
        worktree_path=str(worktree),
        base_sha="",
        provider="fake",
        run_id=1,
    )


def _committed_paths(worktree) -> set[str]:
    return set(_git(worktree, "show", "--name-only", "--pretty=format:", "HEAD").split())


# --------------------------------------------------------------------------- #
# The exclusion rules themselves
# --------------------------------------------------------------------------- #


def _held(worktree, path, **kwargs) -> bool:
    """Write ``path`` into the worktree, then ask whether the auto-commit holds it back."""
    _write(worktree, path)
    return autocommit.is_excluded(path, worktree=str(worktree), **kwargs)


@pytest.mark.parametrize(
    ("path", "excluded"),
    [
        ("src/app.py", False),
        (".mm-evidence/after.png", True),
        (".mm-evidence/gate/output.txt", True),
        # A user's source is work whatever it is called (finding A9).
        ("src/receipts/model.py", False),
        ("app/evidence/handler.py", False),
        ("static/logo.png", False),
        ("shot.png", False),
        ("shot.jpg", False),
        ("evidence/notes.md", False),
        ("receipts/run.json", False),
        ("docs/evidence/receipt.txt", False),
        ("docs/architecture.png", False),
        # Only the receipt directory at the worktree root is mm's.
        ("pkg/.mm-evidence/x.txt", False),
        (".mm-evidence-notes.md", False),
    ],
)
def test_the_defaults_hold_back_only_what_mm_writes(path, excluded, worktree):
    assert _held(worktree, path) is excluded


def test_mm_ships_no_user_rules_and_pins_the_same_receipt_directory():
    from middle_manager import environment

    assert autocommit.DEFAULT_EVIDENCE_DIR == environment.DEFAULT_EVIDENCE_DIR
    assert autocommit.exclude_rules() == []


def test_a_repository_evidence_dir_is_held_back_at_the_root_only(worktree):
    assert _held(worktree, "qa/receipts/after.png", evidence_dir="qa/receipts") is True
    assert _held(worktree, "src/qa/receipts/model.py", evidence_dir="qa/receipts") is False
    assert _held(worktree, "qa/receipts.py", evidence_dir="qa/receipts") is False


@pytest.mark.parametrize("rule", ["!qa/", "!/qa/", "!qa/out.txt", "!*"])
def test_no_user_rule_can_un_hold_the_evidence_directory(rule, worktree, monkeypatch):
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, rule)
    assert _held(worktree, "qa/out.txt", evidence_dir="qa") is True


def test_no_user_rule_can_un_hold_the_default_evidence_directory(worktree, monkeypatch):
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "!/.mm-evidence/")
    assert _held(worktree, ".mm-evidence/after.png") is True


def test_a_tracked_file_under_the_evidence_directory_is_work(worktree):
    """The built-in holds back mm's untracked receipts, never the repository's files."""
    _write(worktree, ".mm-evidence/kept.txt", "a\n")
    _git(worktree, "add", "-f", ".mm-evidence/kept.txt")
    _git(worktree, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "base")
    _write(worktree, ".mm-evidence/kept.txt", "changed\n")
    _write(worktree, ".mm-evidence/after.png")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == [".mm-evidence/kept.txt"]
    assert finalized.excluded == [".mm-evidence/after.png"]


def test_the_scratch_roots_are_the_temp_directories():
    import os
    import tempfile

    roots = autocommit.scratch_roots()
    assert os.path.realpath("/private/tmp") in roots
    assert os.path.realpath(tempfile.gettempdir()) in roots


def test_a_link_into_scratch_space_outside_the_worktree_is_held_back(worktree, tmp_path):
    """A symlink cannot smuggle a scratch file onto the branch, and no rule un-holds it."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "receipt.json").write_text("{}")
    (worktree / "link.json").symlink_to(scratch / "receipt.json")

    assert autocommit.is_excluded("link.json", worktree=str(worktree)) is True
    assert autocommit.is_excluded("link.json", worktree=str(worktree), rules=["!link.json"])
    assert _held(worktree, "other.json") is False


def test_a_worktree_under_the_temp_directory_still_commits_its_own_files(worktree):
    """The fixture's worktree is under a scratch root; its own files are never scratch."""
    real = str(worktree.resolve())
    assert any(real.startswith(root + "/") for root in autocommit.scratch_roots())
    _write(worktree, "src/app.py")
    (worktree / "alias.py").symlink_to(worktree / "src" / "app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert sorted(finalized.committed) == ["alias.py", "src/app.py"]
    assert autocommit.work_left_behind(str(worktree)) == []


def test_a_worktree_under_private_tmp_commits_its_work_and_keeps_it_as_work(tmp_path, monkeypatch):
    """Every file of a worktree under /private/tmp used to count as held back by the
    shipped `/private/tmp/` rule, so prune deleted the slot's untracked work.

    The run's own temp folder when it is under /private/tmp; otherwise a folder of
    its own there, behind a git ceiling like the run's."""
    import os
    import shutil
    import tempfile

    from conftest import make_git_repo as _make

    if os.path.realpath(tmp_path).startswith("/private/tmp/"):
        base = Path(os.path.realpath(tmp_path))
    else:
        base = Path(tempfile.mkdtemp(prefix="mm-a9-", dir="/private/tmp"))
        ceiling = os.environ.get("GIT_CEILING_DIRECTORIES")
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES", os.pathsep.join(p for p in (str(base), ceiling) if p)
        )
    try:
        path = Path(_make(base / "wt"))
        _write(path, "src/app.py")
        _write(path, ".mm-evidence/after.png")

        finalized = _finalize_worktree(_spec(path), "s")

        assert finalized.committed == ["src/app.py"]
        assert finalized.excluded == [".mm-evidence/after.png"]
        _write(path, "notes/unsaved.md")
        assert autocommit.work_left_behind(str(path)) == ["notes/unsaved.md"]
    finally:
        if base != Path(os.path.realpath(tmp_path)):
            shutil.rmtree(base, ignore_errors=True)


@pytest.mark.parametrize(
    ("rule", "path", "excluded"),
    [
        # A bare directory name matches at any depth, as in .gitignore.
        ("notes/", "notes/a.md", True),
        ("notes/", "src/notes/a.md", True),
        ("notes/", "notes.md", False),
        ("notes/", "src/notes", False),  # a file named like the directory is not one
        # A bare name without a slash matches a file or a directory, contents included.
        ("vendor", "vendor/lib/a.js", True),
        ("vendor", "src/vendor/a.js", True),
        # A leading slash anchors the rule at the worktree root.
        ("/notes/", "notes/a.md", True),
        ("/notes/", "src/notes/a.md", False),
        # `**/` matches any number of directories.
        ("**/y/", "x/y/z.txt", True),
        ("**/y/", "y/z.txt", True),
        # A bare pattern matches a name at any depth.
        ("*.log", "run.log", True),
        ("*.log", "logs/deep/run.log", True),
        # An inner slash anchors too, and `*` does not cross a slash.
        ("docs/*.png", "docs/a.png", True),
        ("docs/*.png", "docs/img/a.png", False),
        ("docs/*.png", "src/docs/a.png", False),
        # An absolute filesystem path is no longer a rule of its own: it is a path
        # from the worktree root like any other anchored rule.
        ("/private/tmp/", "private/tmp/x.txt", True),
        ("/private/tmp/", "x.txt", False),
    ],
)
def test_user_rules_have_gitignore_meaning(rule, path, excluded, worktree):
    assert _held(worktree, path, rules=[rule]) is excluded


def test_a_later_negation_keeps_a_path_an_earlier_rule_excluded(worktree):
    rules = ["*.log", "!keep.log"]
    assert _held(worktree, "drop.log", rules=rules) is True
    assert _held(worktree, "keep.log", rules=rules) is False


def test_a_user_rule_holds_back_a_tracked_change_too(worktree):
    _write(worktree, "notes/a.md", "a\n")
    _git(worktree, "add", "notes/a.md")
    _git(worktree, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "base")
    _write(worktree, "notes/a.md", "changed\n")
    assert autocommit.is_excluded("notes/a.md", worktree=str(worktree), rules=["notes/"])


def test_the_rules_are_configurable(monkeypatch, worktree):
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "*.log, scratch/")
    assert autocommit.exclude_rules() == ["*.log", "scratch/"]
    assert _held(worktree, "run.log") is True
    assert _held(worktree, "scratch/x.txt") is True
    assert _held(worktree, "evidence/after.png") is False


# --------------------------------------------------------------------------- #
# Staging
# --------------------------------------------------------------------------- #


def test_the_commit_takes_the_work_and_leaves_the_evidence(worktree):
    _write(worktree, "src/app.py", "print('hi')\n")
    _write(worktree, "docs/diagram.png", "fake png\n")
    _write(worktree, ".mm-evidence/after.png")
    _write(worktree, ".mm-evidence/gate.json")

    finalized = _finalize_worktree(_spec(worktree), "polish the sheet")

    assert _committed_paths(worktree) == {"src/app.py", "docs/diagram.png"}
    assert sorted(finalized.excluded) == [".mm-evidence/after.png", ".mm-evidence/gate.json"]
    assert sorted(finalized.committed) == ["docs/diagram.png", "src/app.py"]
    assert finalized.head_sha


def test_user_source_named_like_evidence_is_committed(worktree):
    """Finding A9: these were held back as if they were review receipts."""
    work = ["src/receipts/model.py", "app/evidence/handler.py", "static/logo.png"]
    for path in work:
        _write(worktree, path)

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert sorted(finalized.committed) == sorted(work)
    assert finalized.excluded == []
    assert _committed_paths(worktree) == set(work)


def test_the_repository_evidence_dir_is_held_back(worktree):
    _write(worktree, "src/app.py")
    _write(worktree, "qa/receipts/after.png")
    spec = _spec(worktree)
    spec.evidence_dir = "qa/receipts"

    finalized = _finalize_worktree(spec, "s")

    assert finalized.committed == ["src/app.py"]
    assert finalized.excluded == ["qa/receipts/after.png"]


def test_what_was_excluded_is_left_in_the_worktree_not_destroyed(worktree):
    _write(worktree, "src/app.py")
    _write(worktree, ".mm-evidence/after.png")

    _finalize_worktree(_spec(worktree), "s")

    assert (worktree / ".mm-evidence/after.png").exists()
    assert ".mm-evidence/after.png" in _git(worktree, "status", "--porcelain", "-uall")


def test_held_back_receipts_are_not_work_left_behind(worktree):
    """They stay untracked in the slot, so they must not keep it dirty for ever."""
    _write(worktree, "src/app.py")
    _write(worktree, ".mm-evidence/after.png")
    _write(worktree, "qa/out.txt")
    _finalize_worktree(_spec(worktree), "s")

    assert autocommit.work_left_behind(str(worktree)) == []
    # A file the auto-commit would have committed is work, and so is any tracked
    # change, whatever the rules say.
    _write(worktree, "src/later.py")
    assert autocommit.work_left_behind(str(worktree)) == ["src/later.py"]


def test_work_left_behind_never_reads_the_user_rules(worktree, monkeypatch):
    """The rules belong to the supervisor's environment; prune runs in the CLI's."""
    _write(worktree, "notes/todo.md")
    _write(worktree, "run.log")
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "notes/,*.log")
    assert sorted(autocommit.work_left_behind(str(worktree))) == ["notes/todo.md", "run.log"]


def test_a_file_a_user_rule_held_back_is_still_work_left_behind(worktree, monkeypatch):
    """The user's rule kept it off the branch, so the worktree may hold its only copy."""
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "notes/")
    _write(worktree, "src/app.py")
    _write(worktree, "notes/plan.md")
    _write(worktree, ".mm-evidence/after.png")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == ["src/app.py"]
    assert sorted(finalized.excluded) == [".mm-evidence/after.png", "notes/plan.md"]
    assert autocommit.work_left_behind(str(worktree)) == ["notes/plan.md"]


def test_work_left_behind_is_none_when_git_cannot_read(tmp_path):
    assert autocommit.work_left_behind(str(tmp_path)) is None


def test_gitignored_paths_are_never_candidates(worktree):
    _write(worktree, "src/app.py")
    _write(worktree, "node_modules/pkg/index.js")
    _write(worktree, "build.tmp")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == ["src/app.py"]
    # Ignored paths are not "excluded" — git never offered them at all.
    assert finalized.excluded == []
    assert _committed_paths(worktree) == {"src/app.py"}


def test_a_deletion_is_still_committed(worktree):
    _write(worktree, "src/app.py")
    _finalize_worktree(_spec(worktree), "s")
    (worktree / "src/app.py").unlink()

    finalized = _finalize_worktree(_spec(worktree), "remove it")

    assert finalized.committed == ["src/app.py"]
    assert "src/app.py" not in _git(worktree, "ls-files")


def test_nothing_is_committed_when_only_excluded_paths_changed(worktree):
    before = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, ".mm-evidence/after.png")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == []
    assert finalized.excluded == [".mm-evidence/after.png"]
    assert finalized.head_sha == before, "an evidence-only worktree must not create a commit"


def test_paths_with_spaces_survive_intact(worktree):
    """Status is read with `-z`, so git's quoting never turns one path into two."""
    _write(worktree, "src/a file.py")
    finalized = _finalize_worktree(_spec(worktree), "s")
    assert finalized.committed == ["src/a file.py"]
    assert "src/a file.py" in _git(worktree, "ls-files").splitlines()


def test_a_rename_staged_with_git_mv_does_not_stop_the_rest_being_committed(worktree):
    """The rename's source is in neither the worktree nor the index; naming it to
    `git add` used to make it refuse every path, and the commit went out partial."""
    _write(worktree, "src/old.py", "a\n")
    _write(worktree, "src/kept.py", "b\n")
    _git(worktree, "add", "-A")
    _git(worktree, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "base")
    _git(worktree, "mv", "src/old.py", "src/new.py")
    _write(worktree, "src/kept.py", "changed\n")
    _write(worktree, "src/added.py", "c\n")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.refused == [] and finalized.error == ""
    assert _git(worktree, "status", "--porcelain") == "", "nothing was left behind"
    assert {"src/new.py", "src/kept.py", "src/added.py"} <= _committed_paths(worktree)
    assert "src/old.py" not in _git(worktree, "ls-files").splitlines()


def test_a_staging_git_refuses_is_reported_as_refused(worktree):
    before = _git(worktree, "rev-parse", "HEAD")
    (worktree / ".git" / "index.lock").write_text("")
    _write(worktree, "src/app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == [] and finalized.refused == ["src/app.py"]
    assert "index.lock" in finalized.error
    assert finalized.head_sha == before
    with pytest.raises(autocommit.StageError, match="index.lock"):
        autocommit.stage(str(worktree))


def _failing_rules_call(monkeypatch, *, result=None, raises=None):
    """Make only the `git ls-files --exclude-from` call fail; every other git call runs."""
    real = autocommit.subprocess.run

    def run(cmd, *args, **kwargs):
        if "ls-files" in cmd and any(str(a).startswith("--exclude-from=") for a in cmd):
            assert kwargs.get("timeout"), "the rules call must not be able to hang the turn end"
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(cmd, 128, "", result or "fatal: index broken")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(autocommit.subprocess, "run", run)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", run)


def _nothing_staged_or_committed(worktree, before):
    assert _git(worktree, "rev-parse", "HEAD") == before
    assert _git(worktree, "diff", "--cached", "--name-only") == ""


def test_a_failed_rules_call_refuses_the_commit_instead_of_committing_everything(
    worktree, monkeypatch
):
    """Treating a failed `git ls-files` as "nothing matched" committed every file
    the user's rules exist to keep off the branch, and said nothing."""
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "notes/,*.log")
    _failing_rules_call(monkeypatch)
    before = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/app.py")
    _write(worktree, "notes/secret.md")
    _write(worktree, "run.log")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == []
    assert sorted(finalized.refused) == ["notes/secret.md", "run.log", "src/app.py"]
    assert "MM_AUTOCOMMIT_EXCLUDE" in finalized.error and "index broken" in finalized.error
    _nothing_staged_or_committed(worktree, before)


def test_a_rules_call_that_hangs_is_cut_off_and_refused(worktree, monkeypatch):
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "*.log")
    _failing_rules_call(monkeypatch, raises=subprocess.TimeoutExpired(["git"], 120))
    before = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == [] and finalized.refused == ["src/app.py"]
    assert "timed out" in finalized.error
    _nothing_staged_or_committed(worktree, before)


def test_a_rules_file_that_cannot_be_written_refuses_the_commit(worktree, monkeypatch):
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "*.log")

    def no_space(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(autocommit.tempfile, "NamedTemporaryFile", no_space)
    before = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == [] and finalized.refused == ["src/app.py"]
    assert "No space left on device" in finalized.error
    _nothing_staged_or_committed(worktree, before)


def test_any_os_error_while_staging_is_a_refused_safety_commit(worktree, monkeypatch):
    def broken(*_a, **_k):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(autocommit, "stage", broken)
    _write(worktree, "src/app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == [] and finalized.refused == ["src/app.py"]
    assert "Input/output error" in finalized.error


def test_a_held_change_the_worker_already_staged_is_left_out_of_the_commit(worktree, monkeypatch):
    """The runner's plain `git commit` took whatever was in the index, so a held
    file the worker had `git add`ed was committed and reported as held back."""
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "*.log")
    _write(worktree, "src/app.py")
    _write(worktree, "src/app.log")
    _git(worktree, "add", "src/app.log")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == ["src/app.py"]
    assert finalized.excluded == ["src/app.log"]
    assert _committed_paths(worktree) == {"src/app.py"}
    assert (worktree / "src/app.log").exists()
    assert "?? src/app.log" in _git(worktree, "status", "--porcelain")


def test_a_staged_rename_into_a_held_path_is_held_whole(worktree, monkeypatch):
    """A rename is one change: committing only its deletion would drop the file."""
    _write(worktree, "src/old.py", "a\n")
    _git(worktree, "add", "-A")
    _git(worktree, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "base")
    monkeypatch.setenv(autocommit.EXCLUDE_ENV, "notes/")
    (worktree / "notes").mkdir()
    _git(worktree, "mv", "src/old.py", "notes/old.py")
    _write(worktree, "src/app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == ["src/app.py"]
    assert "src/old.py" in _git(worktree, "ls-files").splitlines()


def test_a_commit_git_refuses_is_reported_as_refused_not_committed(worktree):
    """A pre-commit hook that says no leaves the work staged, and the result says so."""
    before = _git(worktree, "rev-parse", "HEAD")
    hook = worktree / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'lint failed on src/app.py' >&2\nexit 1\n")
    hook.chmod(0o755)
    _write(worktree, "src/app.py")

    finalized = _finalize_worktree(_spec(worktree), "s")

    assert finalized.committed == []
    assert finalized.refused == ["src/app.py"]
    assert "lint failed on src/app.py" in finalized.error
    assert finalized.head_sha == before


# --------------------------------------------------------------------------- #
# End to end: the exclusion is recorded in the task's event
# --------------------------------------------------------------------------- #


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
    conn = init_db()
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


@pytest.mark.integration
def test_the_task_event_names_what_the_autocommit_left_out(server, source_repo, monkeypatch):
    """Dispatch lists the receipt directory in git's exclude file; when it cannot,
    the auto-commit's own rule is what keeps the receipts off the branch."""
    from middle_manager import environment

    monkeypatch.setattr(environment, "ensure_excluded", lambda *_a, **_k: False)
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="ship", instructions="NOCOMMIT")[
        "task_id"
    ]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not _events(task_id, "worker_done"):
        time.sleep(0.05)

    recorded = _events(task_id, "autocommit")
    assert recorded, "an auto-commit must say what it did"
    assert recorded[-1]["excluded"] == [".mm-evidence/after.png"]
    assert recorded[-1]["committed"] == [f"mm-fake-{task_id}.txt"]
    assert ".mm-evidence/after.png" in recorded[-1]["summary"]

    done = _events(task_id, "worker_done")
    assert done[-1]["excluded_from_commit"] == [".mm-evidence/after.png"]

    worktree = store.get_task(init_db(), task_id)["worktree_path"]
    assert _committed_paths(worktree) == {f"mm-fake-{task_id}.txt"}
    assert Path(worktree, ".mm-evidence/after.png").exists()


@pytest.mark.integration
def test_a_refused_safety_commit_stops_the_turn_instead_of_finishing_it(
    server, source_repo, monkeypatch
):
    """Staged-but-uncommitted work is in nobody's history, so the task is not done."""
    from middle_manager import turn_end
    from middle_manager.supervisor import runner

    def refused(spec, summary):
        return runner.Finalized(
            head_sha=None, refused=["src/app.py"], error="lint failed on src/app.py"
        )

    monkeypatch.setattr(runner, "_finalize_worktree", refused)
    rescued: list = []
    real_rescue = turn_end.rescue_unpushed

    def spy(conn, task_id, verdict):
        rescued.append(task_id)
        return real_rescue(conn, task_id, verdict)

    monkeypatch.setattr(turn_end, "rescue_unpushed", spy)
    srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="ship", instructions="NOCOMMIT")[
        "task_id"
    ]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not _events(task_id, turn_end.WORKER_STOPPED):
        time.sleep(0.05)

    recorded = _events(task_id, "autocommit")[-1]
    assert recorded["refused"] == ["src/app.py"]
    assert "was refused" in recorded["summary"] and "auto-committed" not in recorded["summary"]
    stopped = _events(task_id, turn_end.WORKER_STOPPED)
    assert stopped, "a refused safety commit must not land as worker_done"
    assert "lint failed on src/app.py" in stopped[-1]["summary"]
    assert not _events(task_id, "worker_done")
    assert rescued == [], "a branch holding part of the work is never pushed for the worker"

    from middle_manager.command_center import history

    labels = [entry.label for entry in history.timeline(init_db(), task_id)]
    assert "Saving uncommitted work was refused" in labels
    assert "Uncommitted work saved" not in labels
