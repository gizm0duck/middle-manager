"""Every git write the runtime makes lands in the folder it names, or nowhere.

On 2026-12-04 a test run released a lease whose worktree had lost its ``.git``;
git walked up into the Middle Manager checkout that held the test's temp folder
and committed the user's uncommitted edit onto its main. These tests hold the
one door all runtime git goes through (``git_door``): a ceiling on every call, a
proof before every write, base clones that take no commit, reset, switch or
clean, slots that are never leased unless they are linked worktrees of their
base clone, and a suite that cannot write to the checkout it runs in.
"""

from __future__ import annotations

import ast
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from middle_manager import git_door, process_group
from middle_manager.state import init_db, store
from middle_manager.worktree import LeaseManager

SRC = Path(git_door.__file__).resolve().parent


def git(path, *args: str, env=None) -> subprocess.CompletedProcess:
    """A test's own git, under the suite's ceiling."""
    return subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, check=False, env=env
    )


def make_repo(path: Path, *, dirty: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
    ):
        git(path, *args)
    (path / "notes.txt").write_text("original\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    if dirty:
        (path / "notes.txt").write_text("the user's uncommitted edit\n")
    return path


def state(path: Path) -> tuple[str, str, str]:
    """HEAD, branch and porcelain status, read without any ceiling."""
    env = {k: v for k, v in os.environ.items() if k != "GIT_CEILING_DIRECTORIES"}
    return (
        git(path, "rev-parse", "HEAD", env=env).stdout.strip(),
        git(path, "symbolic-ref", "--short", "HEAD", env=env).stdout.strip(),
        git(path, "status", "--porcelain", env=env).stdout,
    )


@pytest.fixture
def outer(tmp_path, monkeypatch):
    """A scratch checkout with an uncommitted edit, and no ceiling between it and its folders.

    The incident's shape: the folder a write runs in sits inside a repository
    that is not its own, and nothing outside stops the walk up.
    """
    repo = make_repo(tmp_path / "outer", dirty=True)
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    return repo


# --------------------------------------------------------------------------- #
# One door: nothing in src/ starts git anywhere else
# --------------------------------------------------------------------------- #

#: Files that may hold a git argv, and why.
EXEMPT = {
    SRC / "git_door.py": "the door itself",
}
#: Literals that start with "git" but start no git: a version probe, and the
#: lease backends' names.
_NOT_A_WRITE = [["git", "--version"], ["git", "treehouse"]]


def _git_argv_literals(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(), filename=str(path))
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
            continue
        first = node.elts[0]
        if not (isinstance(first, ast.Constant) and first.value == "git"):
            continue
        values = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
        if values in _NOT_A_WRITE:
            continue
        lines.append(node.lineno)
    return lines


def test_no_runtime_module_starts_git_outside_the_door():
    """A git argv anywhere in ``src/`` but the door is a write site that skips the proof."""
    found = {}
    for path in sorted(SRC.rglob("*.py")):
        if path in EXEMPT:
            continue
        lines = _git_argv_literals(path)
        if lines:
            found[str(path.relative_to(SRC))] = lines
    assert found == {}, f"git started outside git_door (use git_door.run): {found}"


def test_the_scan_catches_a_new_site(tmp_path):
    site = tmp_path / "new_site.py"
    site.write_text(
        "import subprocess\n"
        "def save(path):\n"
        "    cmd = ['git', 'commit', '-qm', 'x']\n"
        "    subprocess.run(cmd, cwd=path)\n"
    )
    assert _git_argv_literals(site) == [3]


def test_a_git_write_started_from_runtime_code_outside_the_door_fails_the_test(tmp_path):
    """The suite-wide guard: runtime code that starts a git write itself is stopped."""
    import conftest

    repo = make_repo(tmp_path / "repo")
    snippet = compile(
        "import subprocess\n"
        f"subprocess.run(['git', 'commit', '--allow-empty', '-qm', 'x'], cwd={str(repo)!r})\n",
        str(SRC / "a_new_write_site.py"),
        "exec",
    )
    head = state(repo)[0]
    try:
        with pytest.raises(AssertionError, match="git commit started at .*a_new_write_site.py"):
            exec(snippet, {})
    finally:
        conftest._DOOR_VIOLATIONS.clear()
    assert state(repo)[0] == head
    # The same write through the door is allowed.
    assert git_door.run(["commit", "--allow-empty", "-qm", "x"], cwd=repo).returncode == 0


@pytest.mark.parametrize(
    ("args", "kind"),
    [
        (["status", "--porcelain"], None),
        (["rev-parse", "HEAD"], None),
        (["config", "--get", "core.sparseCheckout"], None),
        (["remote", "get-url", "origin"], None),
        (["worktree", "list"], None),
        (["branch", "--show-current"], None),
        (["-c", "user.name=x", "commit", "-qm", "m"], "commit"),
        (["add", "-A"], "add"),
        (["reset", "--hard", "abc"], "reset"),
        (["switch", "-c", "b"], "switch"),
        (["clean", "-fd"], "clean"),
        (["push", "origin", "HEAD:refs/heads/b"], "push"),
        (["fetch", "origin"], "fetch"),
        (["worktree", "add", "p"], "worktree add"),
        (["worktree", "remove", "--force", "p"], "worktree remove"),
        (["branch", "-D", "b"], "branch delete"),
        (["remote", "add", "forge", "u"], "remote add"),
        (["config", "remote.forge.promisor", "true"], "config"),
        (["stash", "push"], "stash push"),
        (["merge", "--ff-only", "origin/main"], "merge --ff-only"),
        (["merge", "origin/main"], "merge"),
        (["--literal-pathspecs", "restore", "--staged", "--", "x"], "restore"),
        (["some-new-command"], "some-new-command"),
    ],
)
def test_write_kind(args, kind):
    assert git_door.write_kind(args) == kind


# --------------------------------------------------------------------------- #
# The proof matches real slots
# --------------------------------------------------------------------------- #


def test_a_git_backend_slot_is_proved(mm_home, source_repo):
    lease = LeaseManager("git").acquire(repo_path=source_repo, task_id=None)
    proof = git_door.prove(lease.worktree_path, ["commit"])
    assert proof.path == os.path.realpath(lease.worktree_path)
    assert not proof.base_clone
    assert git_door.slot_problem(lease.worktree_path, source_repo) is None


def test_a_clone_with_its_own_git_is_not_refused(tmp_path):
    """No backend is refused wholesale: a clone whose top level is its folder passes."""
    source = make_repo(tmp_path / "source")
    clone = tmp_path / "pool" / "slot-1"
    git(tmp_path, "clone", "-q", str(source), str(clone))
    assert git_door.prove(clone, ["commit"]).toplevel == os.path.realpath(clone)


def test_a_proof_whose_probe_hangs_refuses_or_times_out_like_its_command(tmp_path, monkeypatch):
    """The proof never hangs a caller: no timeout means a refusal, a timeout is honored."""
    calls = []

    def hung(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    monkeypatch.setattr(git_door.subprocess, "run", hung)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", hung)
    with pytest.raises(git_door.GitWriteRefused) as exc:
        git_door.prove(tmp_path, ["commit"])
    assert "did not answer" in exc.value.found
    with pytest.raises(subprocess.TimeoutExpired):
        git_door.run(["fetch"], cwd=tmp_path, timeout=7)
    assert calls == [git_door.PROOF_TIMEOUT_SECONDS, 7]


def test_a_folder_without_git_inside_a_repository_is_refused(outer):
    slot = outer / "pool" / "5" / "repo"
    (slot / "docker").mkdir(parents=True)
    with pytest.raises(git_door.GitWriteRefused) as exc:
        git_door.prove(slot, ["add", "-A"])
    assert exc.value.path == str(slot)
    assert "no .git; contains docker/" in exc.value.found
    proc = git_door.run(["commit", "-qam", "x"], cwd=slot)
    assert proc.returncode == git_door.REFUSED_EXIT
    assert str(slot) in proc.stderr
    assert state(outer)[2] == " M notes.txt\n"


def test_the_manager_checkout_is_refused(tmp_path, monkeypatch):
    checkout = make_repo(tmp_path / "manager-checkout", dirty=True)
    monkeypatch.setenv("MM_CHECKOUT", str(checkout))
    with pytest.raises(git_door.GitWriteRefused, match="Middle Manager checkout itself"):
        git_door.prove(checkout, ["commit"])


def test_the_repository_the_code_lives_in_is_refused():
    code = git_door._code_repository()
    if code is None:
        pytest.skip("this code is not running from a git checkout")
    assert os.path.realpath(code) in git_door.protected_paths()


# --------------------------------------------------------------------------- #
# Ceiling on every runtime git call, reads included
# --------------------------------------------------------------------------- #


def test_reads_run_under_the_ceiling_of_their_folder(outer):
    slot = outer / "slot"
    slot.mkdir()
    proc = git_door.run(["rev-parse", "--show-toplevel"], cwd=slot)
    assert proc.returncode != 0
    assert "not a git repository" in proc.stderr
    # The ceiling is the folder's parent, so the folder's own .git is still found.
    assert git_door.run(["rev-parse", "--show-toplevel"], cwd=outer).stdout.strip() == str(
        Path(os.path.realpath(outer))
    )


def test_a_task_read_never_reports_the_repository_above(outer):
    """Runtime reads of a task's worktree (here the cascade sync's) see no repository above."""
    from middle_manager import stacks

    slot = outer / "slot"
    slot.mkdir()
    rc, out = stacks._git(str(slot), "rev-parse", "HEAD")
    assert rc != 0 and out == ""


def test_ceiling_env_puts_the_parent_first_and_keeps_the_rest(tmp_path):
    env = git_door.ceiling_env(tmp_path / "slot", {"GIT_CEILING_DIRECTORIES": "/elsewhere"})
    assert env["GIT_CEILING_DIRECTORIES"].split(os.pathsep) == [
        os.path.realpath(tmp_path),
        "/elsewhere",
    ]


# --------------------------------------------------------------------------- #
# Base clones are primary checkouts
# --------------------------------------------------------------------------- #


@pytest.fixture
def base_clone(mm_home, tmp_path):
    source = make_repo(tmp_path / "source")
    clone = mm_home / "repos" / "acme-app"
    clone.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(source), str(clone))
    return clone


@pytest.mark.parametrize(
    "args",
    [
        ["commit", "--allow-empty", "-qm", "x"],
        ["reset", "--hard", "HEAD"],
        ["switch", "-c", "elsewhere"],
        ["clean", "-fd"],
        ["checkout", "-b", "elsewhere"],
        ["merge", "origin/main"],
        ["add", "-A"],
    ],
)
def test_a_base_clone_takes_no_commit_reset_switch_or_clean(base_clone, args):
    before = state(base_clone)
    with pytest.raises(git_door.GitWriteRefused, match="base clone"):
        git_door.prove(base_clone, args)
    assert git_door.run(args, cwd=base_clone).returncode == git_door.REFUSED_EXIT
    assert state(base_clone) == before


@pytest.mark.parametrize(
    "args",
    [
        ["fetch", "--quiet", "origin"],
        ["worktree", "prune"],
        ["remote", "add", "forge", "https://example.com/acme/app.git"],
        ["config", "core.sparseCheckout", "false"],
        ["merge", "--ff-only", "--quiet", "origin/main"],
        ["merge-tree", "--write-tree", "HEAD", "HEAD"],
    ],
)
def test_a_base_clone_takes_fetch_worktrees_and_its_own_settings(base_clone, args):
    assert git_door.prove(base_clone, args).base_clone
    assert git_door.run(args, cwd=base_clone).returncode == 0


def test_a_base_clone_still_hands_out_worktrees(base_clone, mm_home):
    lease = LeaseManager("git").acquire(repo_path=str(base_clone), task_id=None)
    assert Path(lease.worktree_path, "notes.txt").exists()
    LeaseManager("git").release(lease, repo_path=str(base_clone))
    assert not Path(lease.worktree_path).exists()


# --------------------------------------------------------------------------- #
# Lease-time proof: a slot that is not a linked worktree is never leased
# --------------------------------------------------------------------------- #


def _slot_events():
    import json

    rows = (
        init_db()
        .execute("SELECT payload FROM events WHERE kind = 'lease_slot_skipped' ORDER BY id")
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


def test_a_treehouse_slot_without_git_is_skipped_and_never_leased(
    mm_home, source_repo, tmp_path, monkeypatch
):
    from middle_manager.worktree import lease as lease_mod

    bad = tmp_path / "treehouse-home" / "acme-app-1a2b3c" / "5" / "acme-app"
    (bad / "docker").mkdir(parents=True)
    good = tmp_path / "treehouse-home" / "acme-app-1a2b3c" / "6" / "acme-app"
    good.parent.mkdir(parents=True)
    git(source_repo, "worktree", "add", "-q", "--detach", str(good))
    handed = [(bad, "lease-bad"), (good, "lease-good")]
    calls = []

    def fake_treehouse(argv, cwd, **_kw):
        calls.append(argv)
        if argv[1] == "get":
            path, lease_id = handed.pop(0)
            return f'{{"path": "{path}", "lease_id": "{lease_id}"}}'
        return ""

    monkeypatch.setattr(lease_mod, "_run_treehouse", fake_treehouse)
    lease = LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=None)

    assert lease.worktree_path == str(good)
    assert not (bad / ".git").exists()
    assert sorted(bad.iterdir()) == [bad / "docker"]  # never repaired or deleted
    skipped = _slot_events()
    assert len(skipped) == 1
    assert skipped[0]["path"] == str(bad)
    assert "no .git; contains docker/" in skipped[0]["found"]
    # Held while the next slot was asked for, then handed back untouched.
    assert ["treehouse", "return", str(bad), "--force", "--if-lease-id", "lease-bad"] in calls
    assert [c for c in calls if c[1] == "return" and c[2] == str(good)] == []


def test_a_treehouse_slot_of_another_repository_is_skipped(
    mm_home, source_repo, tmp_path, monkeypatch
):
    from middle_manager.worktree import lease as lease_mod

    other = make_repo(tmp_path / "other")
    stray = tmp_path / "treehouse-home" / "acme-app-1a2b3c" / "1" / "acme-app"
    stray.parent.mkdir(parents=True)
    git(other, "worktree", "add", "-q", "--detach", str(stray))
    monkeypatch.setattr(lease_mod, "MAX_SLOT_ATTEMPTS", 2)
    monkeypatch.setattr(
        lease_mod,
        "_run_treehouse",
        lambda argv, cwd, **_kw: (
            f'{{"path": "{stray}", "lease_id": "x"}}' if argv[1] == "get" else ""
        ),
    )
    with pytest.raises(lease_mod.LeaseError, match="no usable worktree after 2 slots"):
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=None)
    assert "a linked worktree of" in _slot_events()[0]["found"]
    assert store.active_leases(init_db()) == []


def test_a_git_backend_slot_is_proved_before_it_is_leased(mm_home, source_repo, monkeypatch):
    """A freshly built slot that fails the proof is skipped and another is built."""
    from middle_manager.worktree import lease as lease_mod

    real = git_door.slot_problem
    answers = iter(["no .git; contains docker/"])

    def first_fails(path, base):
        return next(answers, None) or real(path, base)

    monkeypatch.setattr(lease_mod.git_door, "slot_problem", first_fails)
    lease = LeaseManager("git").acquire(repo_path=source_repo, task_id=None)
    assert real(lease.worktree_path, source_repo) is None
    assert len(_slot_events()) == 1
    assert [row["id"] for row in store.active_leases(init_db())] == [lease.id]


# --------------------------------------------------------------------------- #
# Such a slot is reported, never repaired by itself
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_doctor_and_health_name_a_slot_without_git(mm_home, source_repo, tmp_path):
    from middle_manager import health, repos
    from middle_manager.setup import doctor

    added = repos.add_repo(source_repo, name="acme-app")
    pool = tmp_path / "treehouse-home" / "acme-app-1a2b3c"
    bad = pool / "5" / "acme-app"
    (bad / "docker").mkdir(parents=True)
    good = pool / "6" / "acme-app"
    good.parent.mkdir(parents=True)
    git(added.local_path, "worktree", "add", "-q", "--detach", str(good))

    slots = health.unusable_slots()
    assert [(s["slot"], s["path"], s["backend"]) for s in slots] == [("5", str(bad), "treehouse")]
    line = health.describe_unusable_slot(slots[0])
    assert "worktree slot 5" in line and "no .git; contains docker/" in line
    assert f"`rm -rf {bad.parent} && git -C {added.local_path} worktree prune`" in line

    text = doctor.render_text(doctor.collect())
    assert "Worktree slots that are never leased:" in text
    assert "no .git; contains docker/" in text
    assert sorted(bad.iterdir()) == [bad / "docker"]  # reported, not removed


def test_health_names_a_git_pool_slot_without_git(mm_home, source_repo):
    from middle_manager import health

    leftover = mm_home / "worktree-pools" / "0123456789ab"
    (leftover / "node_modules").mkdir(parents=True)
    slots = health.unusable_slots()
    assert [(s["slot"], s["backend"], shlex.split(s["rebuild"])) for s in slots] == [
        ("0123456789ab", "git", ["rm", "-rf", str(leftover)])
    ]


# --------------------------------------------------------------------------- #
# Workers get a ceiling at the manager's checkout
# --------------------------------------------------------------------------- #


def test_every_worker_gets_the_manager_checkout_as_a_git_ceiling(mm_home, tmp_path, monkeypatch):
    from middle_manager.supervisor.runner import worker_env

    monkeypatch.setenv("MM_CHECKOUT", str(tmp_path / "checkout"))
    env = worker_env({"GIT_CEILING_DIRECTORIES": "/somewhere", "PATH": "/usr/bin"})
    assert env["GIT_CEILING_DIRECTORIES"].split(os.pathsep) == [
        "/somewhere",
        os.path.realpath(tmp_path / "checkout"),
    ]
    # A task value cannot take it away.
    env = worker_env({"PATH": "/usr/bin"}, task_values={"GIT_CEILING_DIRECTORIES": ""})
    assert os.path.realpath(tmp_path / "checkout") in env["GIT_CEILING_DIRECTORIES"]


def test_a_git_backend_slot_inside_the_manager_checkout_still_works_for_a_worker(
    tmp_path, monkeypatch
):
    """Pools under <checkout>/.mm/worktree-pools have their own .git; the ceiling never bites."""
    from middle_manager.supervisor.runner import worker_env

    checkout = make_repo(tmp_path / "checkout", dirty=True)
    monkeypatch.setenv("MM_CHECKOUT", str(checkout))
    monkeypatch.setenv("MM_HOME", str(checkout / ".mm"))
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    source = make_repo(tmp_path / "source")
    lease = LeaseManager("git").acquire(repo_path=str(source), task_id=None)
    assert Path(lease.worktree_path).is_relative_to(checkout / ".mm" / "worktree-pools")
    before = state(checkout)

    env = worker_env(dict(os.environ))
    Path(lease.worktree_path, "work.txt").write_text("a worker's change\n")
    for args in (("add", "work.txt"), ("commit", "-qm", "worker commit")):
        assert git(lease.worktree_path, *args, env=env).returncode == 0
    assert git(lease.worktree_path, "log", "-1", "--format=%s", env=env).stdout.strip() == (
        "worker commit"
    )
    # A folder inside the checkout with no .git is "not a git repository" to a worker.
    scratch = checkout / ".mm" / "cache" / "tmp"
    scratch.mkdir(parents=True)
    walked = git(scratch, "rev-parse", "--show-toplevel", env=env)
    assert walked.returncode != 0 and "not a git repository" in walked.stderr
    assert state(checkout) == before


# --------------------------------------------------------------------------- #
# The suite cannot write to the checkout it runs in (the incident, as a test)
# --------------------------------------------------------------------------- #


def test_the_suite_sets_a_ceiling_at_its_basetemp(tmp_path_factory):
    ceiling = os.environ["GIT_CEILING_DIRECTORIES"].split(os.pathsep)
    assert os.path.realpath(tmp_path_factory.getbasetemp()) in ceiling


def test_the_suite_guards_both_checkouts(tmp_path):
    import conftest

    primary = make_repo(tmp_path / "primary")
    linked = tmp_path / "linked"
    git(primary, "worktree", "add", "-q", "-b", "side", str(linked))
    assert conftest.guarded_checkouts(str(linked)) == [
        os.path.realpath(linked),
        os.path.realpath(primary),
    ]
    was = conftest.checkout_state(str(primary))
    (primary / "notes.txt").write_text("changed\n")
    assert conftest.checkout_state(str(primary))["status"] != was["status"]


def test_the_guard_leaves_out_only_the_runs_own_temp_folder(tmp_path):
    """A run told to keep its temp files inside the checkout is not a change to it."""
    import conftest

    repo = make_repo(tmp_path / "repo")
    temp = repo / ".tmp-runs" / "run-1"
    was = conftest.checkout_state(str(repo), (str(temp),))
    (temp / "pytest-0").mkdir(parents=True)
    (temp / "pytest-0" / "made.txt").write_text("x\n")
    assert conftest.checkout_state(str(repo), (str(temp),)) == was
    (repo / ".tmp-runs" / "stray.txt").write_text("x\n")
    assert conftest.checkout_state(str(repo), (str(temp),))["status"] != was["status"]


@pytest.mark.integration
def test_the_incident_a_release_test_run_inside_a_dirty_checkout_leaves_it_untouched(
    tmp_path,
):
    """A scratch outer repo with an uncommitted edit, basetemp inside it, no outside ceiling.

    The release test that renames a slot's .git ran exactly like this on
    2026-12-04 and committed the outer repo's edit onto its main.
    """
    outer = make_repo(tmp_path / "outer", dirty=True)
    # The basetemp is ignored by the outer repo, as the incident's was (info/exclude).
    (outer / ".git" / "info").mkdir(exist_ok=True)
    (outer / ".git" / "info" / "exclude").write_text("bt/\n")
    before = state(outer)
    env = {k: v for k, v in os.environ.items() if k != "GIT_CEILING_DIRECTORIES"}
    env = {k: v for k, v in env.items() if not k.startswith("PYTEST_")}
    tests = Path(__file__).resolve().parent
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={outer / 'bt'}",
            str(
                tests / "test_lifecycle_commands.py"
                "::test_lease_release_refuses_when_it_cannot_tell_what_is_uncommitted"
            ),
        ],
        cwd=str(tests.parent),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
    assert state(outer) == before
    assert (outer / "notes.txt").read_text() == "the user's uncommitted edit\n"
