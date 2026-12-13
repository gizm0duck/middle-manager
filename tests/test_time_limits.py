"""Every git, gh and treehouse call the runtime makes has a time limit, and a call cut
at its limit never reads as "nothing there".

On a forge that stalled, a turn sat at "finishing" with no end, and a dispatch held
its admission slot, because about 60 calls had no limit: ``git_door.run`` with no
``timeout`` waited for good, and so did the plain ``subprocess.run`` of ``gh`` and
``treehouse``. Some of those calls also read a failure as an answer: a ``git status``
that failed was "no new files", so the secret-file gate checked nothing.

The door now gives every call with no limit of its own a default, and the source
scan below keeps the class closed: a plain subprocess call, a wait, a ``communicate``,
a ``join`` or a ``flock`` with no limit fails it, and so does "no limit"
(``git_door.NO_LIMIT``) anywhere its allowlist gives no reason. The module helpers
that pass no limit (``repos._git``, ``preflight._git``, ...) are covered by the door's
default, so their call sites need no annotation.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from middle_manager import git_door, process_group, repos, stacks, time_budget, turn_end
from middle_manager.state import init_db, store

SRC = Path(git_door.__file__).resolve().parent

# --------------------------------------------------------------------------- #
# The scan
# --------------------------------------------------------------------------- #

#: Sites that may wait with no limit, as ``(file, function)``, and why. Nothing else may.
ALLOWED = {
    ("repos.py", "_clone"): (
        "the base clone `mm repo add` makes: a person runs it and watches it, a large "
        "repository's first clone can take longer than any fixed limit, and Ctrl-C ends it"
    ),
    ("receipt.py", "run"): (
        "`mm receipt -- <command>` runs the caller's own command (a test suite, say) in "
        "the foreground and ends when it ends, as the caller's shell would; Ctrl-C ends it"
    ),
}

_RUNNERS = {"run", "call", "check_call", "check_output"}


def _function_at(stack: list[str]) -> str:
    return stack[-1] if stack else "<module>"


def _no_limit_sites(path: Path, rel: str) -> list[tuple[str, int, str, str]]:
    """``(file, line, function, what)`` for each wait with no limit in one source file."""
    tree = ast.parse(path.read_text(), filename=str(path))
    found: list[tuple[str, int, str, str]] = []
    stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def _say(self, node, what):
            found.append((rel, node.lineno, _function_at(stack), what))

        def visit_Attribute(self, node):
            if node.attr == "NO_LIMIT" and rel != "git_door.py":
                self._say(node, "git_door.NO_LIMIT")
            self.generic_visit(node)

        def visit_Name(self, node):
            if node.id == "NO_LIMIT" and rel != "git_door.py":
                self._say(node, "NO_LIMIT")

        def visit_Call(self, node):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            base = ""
            if isinstance(func, ast.Attribute):
                base = getattr(func.value, "id", getattr(func.value, "attr", ""))
            keywords = {k.arg for k in node.keywords}
            spread = None in keywords
            limited = "timeout" in keywords or spread
            if base == "subprocess" and name in _RUNNERS and not limited:
                self._say(node, f"subprocess.{name} with no timeout")
            elif name in ("wait", "communicate") and not node.args and not limited:
                self._say(node, f".{name}() with no timeout")
            elif name == "join" and not node.args and not limited:
                self._say(node, ".join() with no timeout")
            elif name == "flock" and len(node.args) >= 2:
                flags = ast.dump(node.args[1])
                if "LOCK_NB" not in flags and "LOCK_UN" not in flags:
                    self._say(node, "a blocking flock")
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _scan() -> list[tuple[str, int, str, str]]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        found += _no_limit_sites(path, str(path.relative_to(SRC)))
    return found


def test_nothing_in_src_waits_with_no_limit_unless_the_allowlist_says_why():
    unexplained = [site for site in _scan() if (site[0], site[2]) not in ALLOWED]
    assert unexplained == [], (
        "a wait with no limit (give it one, or add it to ALLOWED with the reason): "
        + "; ".join(f"{f}:{line} {fn}: {what}" for f, line, fn, what in unexplained)
    )


def test_every_allowlist_entry_is_still_used_and_gives_a_reason():
    used = {(site[0], site[2]) for site in _scan()}
    assert set(ALLOWED) <= used, f"stale entries: {set(ALLOWED) - used}"
    assert all(len(reason) > 40 for reason in ALLOWED.values())


def test_the_scan_catches_each_kind_of_wait(tmp_path):
    site = tmp_path / "new_site.py"
    site.write_text(
        "import fcntl, subprocess\n"
        "from middle_manager import git_door\n"
        "def a(cmd):\n"
        "    subprocess.run(cmd)\n"
        "def b(proc):\n"
        "    proc.wait()\n"
        "    proc.communicate()\n"
        "def c(thread):\n"
        "    thread.join()\n"
        "def d(fd):\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "def e(path):\n"
        "    git_door.run(['fetch'], cwd=path, timeout=git_door.NO_LIMIT)\n"
        "def fine(cmd, proc, thread, fd, path):\n"
        "    subprocess.run(cmd, timeout=5)\n"
        "    proc.wait(timeout=5)\n"
        "    thread.join(5)\n"
        "    ', '.join(cmd)\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    git_door.run(['fetch'], cwd=path)\n"
    )
    assert [(line, fn) for _f, line, fn, _what in _no_limit_sites(site, "new_site.py")] == [
        (4, "a"),
        (6, "b"),
        (7, "b"),
        (9, "c"),
        (11, "d"),
        (13, "e"),
    ]


# --------------------------------------------------------------------------- #
# The door's default
# --------------------------------------------------------------------------- #


def _limits_given(monkeypatch) -> list[float | None]:
    given: list[float | None] = []

    def fake_run(argv, **kwargs):
        given.append(kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(git_door.subprocess, "run", fake_run)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", fake_run)
    return given


def test_the_door_maps_no_limit_to_its_default_and_keeps_a_named_one(tmp_path, monkeypatch):
    given = _limits_given(monkeypatch)
    git_door.run(["status"], cwd=tmp_path)
    git_door.run(["status"], cwd=tmp_path, timeout=None)
    git_door.run(["status"], cwd=tmp_path, timeout=7)
    git_door.run(["status"], cwd=tmp_path, timeout=git_door.NO_LIMIT)
    assert given == [git_door.DEFAULT_TIMEOUT_SECONDS, git_door.DEFAULT_TIMEOUT_SECONDS, 7, None]


def test_a_forge_read_takes_its_waiters_limit_and_what_is_left_of_a_budget(tmp_path, monkeypatch):
    given = _limits_given(monkeypatch)
    with git_door.forge_reads_within(30):
        git_door.run(["ls-remote", "origin"], cwd=tmp_path)
        git_door.run(["status"], cwd=tmp_path)  # a local read keeps the door's own
    clock = iter([0.0, 0.0, 280.0, 400.0, 400.0]).__next__
    budget = time_budget.Budget(300, clock=clock)
    with budget.running():
        git_door.run(["ls-remote", "origin"], cwd=tmp_path)  # 300 left: its own 300
        git_door.run(["ls-remote", "origin"], cwd=tmp_path)  # 20 left
        spent = git_door.run(["ls-remote", "origin"], cwd=tmp_path)  # none left: not run
    assert given == [30, git_door.DEFAULT_TIMEOUT_SECONDS, 300, 20]
    assert spent.returncode == git_door.CUT_EXIT
    assert "time ran out before git could run" in spent.stderr


def _hanging_git(tmp_path, monkeypatch, *, proof_answers: bool) -> None:
    """A ``git`` first on PATH that never answers (but for the proof's rev-parse, maybe)."""
    real = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "git"
    passthrough = f'[ "$1" = "rev-parse" ] && exec "{real}" "$@"\n' if proof_answers else ""
    script.write_text(f"#!/bin/sh\n{passthrough}exec sleep 30\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(git_door, "PROOF_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(git_door, "DEFAULT_TIMEOUT_SECONDS", 0.5)


@pytest.mark.parametrize("proof_answers", [False, True], ids=["hung-at-proof", "hung-at-command"])
def test_a_call_with_no_limit_of_its_own_comes_back_cut_never_raising(
    tmp_path, monkeypatch, source_repo, proof_answers
):
    """git hung at the proof, then at the command: 124 both times, and no exception."""
    _hanging_git(tmp_path, monkeypatch, proof_answers=proof_answers)
    start = time.monotonic()
    proc = git_door.run(["commit", "--allow-empty", "-qm", "x"], cwd=source_repo)
    assert time.monotonic() - start < 10
    assert proc.returncode == git_door.CUT_EXIT
    assert "did not answer within 0.5 seconds" in proc.stderr
    assert "None" not in proc.stderr
    with pytest.raises(subprocess.CalledProcessError) as raised:
        git_door.run(["log", "-1"], cwd=source_repo, check=True)
    assert raised.value.returncode == git_door.CUT_EXIT


def test_a_caller_that_names_its_limit_still_gets_timeout_expired(
    tmp_path, monkeypatch, source_repo
):
    _hanging_git(tmp_path, monkeypatch, proof_answers=True)
    with pytest.raises(subprocess.TimeoutExpired):
        git_door.run(["log", "-1"], cwd=source_repo, timeout=0.5)


# --------------------------------------------------------------------------- #
# A forge that hangs: the read is cut, and the branch's state is unknown
# --------------------------------------------------------------------------- #


def _hanging_forge(clone: str, tmp_path: Path) -> None:
    """Every read ``clone`` makes of its forge waits until the client gives up."""
    script = tmp_path / f"upload-pack-{time.monotonic_ns()}"
    # Reads its input until the client's end closes: when git is killed at its limit.
    script.write_text("#!/bin/sh\ncat >/dev/null\n")
    script.chmod(0o755)
    subprocess.run(
        ["git", "-C", clone, "config", "remote.origin.uploadpack", str(script)], check=True
    )


@pytest.fixture
def worktree_on_a_hanging_forge(tmp_path, source_repo, monkeypatch):
    clone = str(tmp_path / "clone")
    subprocess.run(["git", "clone", "-q", source_repo, clone], check=True)
    subprocess.run(["git", "-C", source_repo, "branch", "feature"], check=True)
    _hanging_forge(clone, tmp_path)
    monkeypatch.setattr(git_door, "DEFAULT_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(git_door, "FORGE_READ_SECONDS", 2)
    return clone


def test_a_branch_read_from_a_hanging_forge_returns_inside_the_limit_as_unread(
    worktree_on_a_hanging_forge,
):
    start = time.monotonic()
    state = stacks.branch_state(worktree_on_a_hanging_forge, "feature", "origin")
    assert time.monotonic() - start < 15
    assert state.remote_sha is None
    assert "did not answer within 2 seconds" in state.unread
    got = repos.read_forge_branch(worktree_on_a_hanging_forge, "origin", "feature")
    assert got.unread and not got.absent


def test_a_shallow_clones_one_ref_read_waits_as_long_as_its_waiter_allows(
    tmp_path, source_repo, monkeypatch
):
    """30 s only inside the heartbeat's tick; a turn's end or a dispatch waits the default."""
    clone = str(tmp_path / "shallow")
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{source_repo}", clone], check=True
    )
    _hanging_forge(clone, tmp_path)
    monkeypatch.setattr(git_door, "DEFAULT_TIMEOUT_SECONDS", 2)
    with git_door.forge_reads_within(1):
        got = repos.read_forge_branch(clone, "origin", "main")
    assert got.unread and "did not answer within 1 seconds" in got.why
    got = repos.read_forge_branch(clone, "origin", "main")
    assert got.unread and "did not answer within 2 seconds" in got.why


def test_a_branch_the_forge_does_not_have_is_absent_not_unread(tmp_path, source_repo):
    clone = str(tmp_path / "clone")
    subprocess.run(["git", "clone", "-q", source_repo, clone], check=True)
    got = repos.read_forge_branch(clone, "origin", "never-pushed")
    assert got.absent and not got.unread
    state = stacks.branch_state(clone, "never-pushed", "origin")
    assert state.remote_sha is None and state.unread == ""


def test_an_unread_branch_never_reads_as_nothing_unpushed(worktree_on_a_hanging_forge, monkeypatch):
    """Its commits are all on a remote-tracking ref, so the old fallback said 0: pushed."""
    task = {"worktree_path": worktree_on_a_hanging_forge, "branch": "main", "id": 1}
    monkeypatch.setattr(stacks, "_remote_for", lambda conn, task: "origin")
    left = stacks.unpushed(None, task)
    assert left.count == 0
    assert "did not answer within 2 seconds" in left.unread


def test_a_cut_fast_forward_says_the_forge_did_not_answer_not_that_the_clone_diverged(
    tmp_path, source_repo, monkeypatch
):
    clone = str(tmp_path / "clone")
    subprocess.run(["git", "clone", "-q", source_repo, clone], check=True)
    subprocess.run(["git", "-C", clone, "switch", "-q", "--detach"], check=True)
    newer = subprocess.run(
        ["git", "-C", clone, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "newer"],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        },
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", clone, "update-ref", "refs/remotes/origin/main", newer], check=True
    )
    real = repos._git_ok

    def cut_fetch(args, cwd=None, **kwargs):
        if args[0] == "fetch":
            return git_door.CUT_EXIT, "", "git fetch did not answer within 300 seconds"
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(repos, "_git_ok", cut_fetch)
    with pytest.raises(repos.RepoError) as refused:
        repos._fast_forward(clone, "main", "origin")
    assert "did not answer within 300 seconds" in str(refused.value)
    assert "holds commits the remote does not" not in str(refused.value)


# --------------------------------------------------------------------------- #
# The turn's end: unknown is recorded, and the branch is read once
# --------------------------------------------------------------------------- #


@pytest.fixture
def server(mm_home):
    from middle_manager.supervisor.client import SupervisorClient
    from middle_manager.supervisor.server import SupervisorServer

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


def _settle(client, task_id: int) -> str:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        if status in {"worker_done", turn_end.WORKER_STOPPED, "failed", "blocked"}:
            return status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never settled")


def _events(task_id, kind):
    rows = init_db().execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
    )
    return [json.loads(r["payload"]) for r in rows]


def _branch_reads(monkeypatch) -> list[str]:
    reads: list[str] = []
    real = stacks.read_forge_branch

    def counted(path, remote, branch):
        reads.append(branch)
        return real(path, remote, branch)

    monkeypatch.setattr(stacks, "read_forge_branch", counted)
    return reads


@pytest.mark.integration
def test_a_turns_end_reads_the_forges_copy_of_its_branch_once(server, source_repo, monkeypatch):
    """Judged, then pushed by mm, then judged again: one read, reused, and the push's own tip."""
    _srv, client = server
    reads = _branch_reads(monkeypatch)
    name = repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions="NOPUSH")["task_id"]
    assert _settle(client, task_id) == "worker_done"
    assert len(_events(task_id, turn_end.PUSHED_BY_MANAGER)) == 1
    assert reads == [store.get_task(init_db(), task_id)["branch"]]


@pytest.mark.integration
def test_a_turn_whose_worktree_head_could_not_be_read_records_it_as_unknown(
    server, source_repo, monkeypatch
):
    """A cut or failed read of the worktree's own head counts nothing: unknown, never zero."""
    _srv, client = server
    real = stacks._git

    def head_cut(worktree, *args):
        if args == ("rev-parse", "HEAD"):
            return 124, ""
        return real(worktree, *args)

    monkeypatch.setattr(stacks, "_git", head_cut)
    name = repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions="NOPUSH")["task_id"]
    assert _settle(client, task_id) == turn_end.WORKER_STOPPED
    [stopped] = _events(task_id, turn_end.WORKER_STOPPED)
    assert "the worktree's head could not be read" in stopped["unpushed_unknown"]
    assert "did not answer within" in stopped["unpushed_unknown"]


@pytest.mark.integration
def test_a_turn_whose_branch_read_was_cut_records_it_as_unknown(server, source_repo, monkeypatch):
    """Never "nothing unpushed": the push is tried, and when the forge refuses it too the
    turn stops, recording that whether the branch is pushed is unknown."""
    _srv, client = server
    cut = "git fetch did not answer within 300 seconds"
    monkeypatch.setattr(
        stacks, "read_forge_branch", lambda path, remote, branch: repos.ForgeBranch(None, cut)
    )
    hook = Path(source_repo) / ".git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'the forge refuses' >&2\nexit 1\n")
    hook.chmod(0o755)
    name = repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions="NOPUSH")["task_id"]
    assert _settle(client, task_id) == turn_end.WORKER_STOPPED
    [stopped] = _events(task_id, turn_end.WORKER_STOPPED)
    assert stopped["unpushed_unknown"] == cut
    assert any("is unknown" in reason and cut in reason for reason in stopped["reasons"])
    assert turn_end.latest_stop_verdict(init_db(), task_id).unread == cut


def test_the_push_preparation_takes_the_gates_tips_instead_of_asking_again(
    tmp_path, source_repo, monkeypatch
):
    clone = str(tmp_path / "shallow")
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{source_repo}", clone], check=True
    )
    main = subprocess.run(
        ["git", "-C", clone, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    asked: list[str] = []
    real = repos._git_ok

    def spy(args, cwd=None, **kwargs):
        asked.append(args[0])
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(repos, "_git_ok", spy)
    listed = {"main": main, "task": ""}
    assert repos.prepare_shallow_push(clone, "origin", ["main", "task"], listed=listed) == []
    assert "ls-remote" not in asked
    repos.prepare_shallow_push(clone, "origin", ["main", "other"], listed=listed)
    assert "ls-remote" in asked, "a branch the gate did not ask about is asked of the forge"


# --------------------------------------------------------------------------- #
# Reads whose failure used to mean "nothing there"
# --------------------------------------------------------------------------- #


def test_new_files_that_cannot_be_listed_are_not_no_new_files(tmp_path):
    """J: the secret-file gate would otherwise check nothing."""
    from middle_manager.supervisor import autocommit

    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    with pytest.raises(autocommit.Unreadable, match="could not list the new files"):
        autocommit.new_files(str(not_a_repo))
    with pytest.raises(autocommit.Unreadable, match="nothing was staged"):
        autocommit.stage(str(not_a_repo))


def test_an_auto_commit_that_cannot_list_new_files_commits_nothing(source_repo, monkeypatch):
    from middle_manager.supervisor import autocommit, runner

    Path(source_repo, "new.txt").write_text("work\n")

    def unreadable(_worktree):
        raise autocommit.Unreadable("git status did not answer within 300 seconds")

    monkeypatch.setattr(autocommit, "new_files", unreadable)
    spec = SimpleNamespace(worktree_path=source_repo, evidence_dir=None, secret_names=())
    finalized = runner._finalize_worktree(spec, "done")
    assert finalized.committed == []
    assert "did not answer within 300 seconds" in finalized.refusal
    assert Path(source_repo, "new.txt").exists()


def test_an_operation_git_cannot_rule_out_holds_the_worktree(source_repo, monkeypatch):
    from middle_manager.supervisor import runner

    monkeypatch.setattr(runner, "_git", lambda args, cwd: "")
    what, marker, _how = runner.operation_in_progress(source_repo)
    assert marker == "" and "could not rule out" in what


def test_a_cut_count_in_a_slot_is_unknown_and_keeps_the_slot(source_repo, monkeypatch):
    from middle_manager.worktree import reclaim

    real = reclaim._git

    def cut(args, cwd):
        return (git_door.CUT_EXIT, "") if args[0] == "rev-list" else real(args, cwd)

    monkeypatch.setattr(reclaim, "_git", cut)
    entry = reclaim.WorktreeEntry(
        lease_id="l", path=source_repo, repo=None, task_id=None, task_status=None, branch="main"
    )
    entry.orphaned = True
    entry.managed = True
    reclaim._inspect(entry)
    assert entry.unpushed_commits == -1
    assert not entry.reclaimable


def test_a_composition_read_that_fails_refuses_rather_than_finding_no_siblings(
    source_repo, monkeypatch
):
    from middle_manager import delivery

    with pytest.raises(delivery.DeliveryError, match="is unknown"):
        delivery._git_lines(source_repo, "rev-list", "no-such-ref..HEAD", needed=True)
    assert delivery._git_lines(source_repo, "rev-list", "no-such-ref..HEAD") == []
    with pytest.raises(delivery.DeliveryError, match="copies of another task's commits"):
        delivery._patch_ids(source_repo, {"0" * 40})


def test_a_hygiene_check_that_cannot_read_its_range_refuses(
    mm_home, source_repo, monkeypatch, capsys
):
    from middle_manager import hygiene
    from middle_manager.cli import main

    monkeypatch.chdir(source_repo)
    with pytest.raises(hygiene.Unreadable, match="nothing was checked"):
        hygiene.check(revision_range="no-such-ref..HEAD", cwd=source_repo)
    assert main(["hygiene", "check", "--range", "no-such-ref..HEAD"]) == 1
    assert "nothing was checked" in capsys.readouterr().err


def test_an_evidence_dir_git_cannot_vouch_for_is_refused(tmp_path):
    from middle_manager import environment

    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(environment.RepoEnvironmentError, match="could not say"):
        environment.parse_evidence_dir("receipts", repo_path=str(plain))


# --------------------------------------------------------------------------- #
# gh, treehouse, delivery's push and the locks
# --------------------------------------------------------------------------- #


def _times_out(monkeypatch, tool: str) -> None:
    """``tool`` never answers: every run of it is cut at the limit it was given."""
    real = subprocess.run

    def hung(argv, **kwargs):
        if Path(argv[0]).name != tool:
            return real(argv, **kwargs)
        assert kwargs.get("timeout"), "every call names a limit"
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hung)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", hung)


def test_gh_that_does_not_answer_is_an_ordinary_failure(monkeypatch):
    from middle_manager import delivery, gh_stack

    _times_out(monkeypatch, "gh")
    proc = delivery._run(["gh", "pr", "create"])
    assert proc.returncode == 124 and "gh did not answer within 300 seconds" in proc.stderr
    proc = gh_stack._run(["gh", "stack", "merge"], cwd=None, slug=None)
    assert proc.returncode == 124 and "did not answer" in proc.stderr


def test_a_treehouse_lease_that_does_not_answer_fails_saying_so(mm_home, source_repo, monkeypatch):
    from middle_manager.worktree import LeaseManager
    from middle_manager.worktree import lease as lease_mod

    _times_out(monkeypatch, "treehouse")
    with pytest.raises(lease_mod.LeaseError, match="did not answer within 300 seconds") as cut:
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=7)
    assert "may still be leased to mm-task-7" in str(cut.value)
    monkeypatch.setattr(lease_mod, "TREEHOUSE_LEASE_SECONDS", 0)
    with pytest.raises(lease_mod.LeaseError, match="no usable worktree within 0 s"):
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=7)


def test_deliverys_push_takes_the_push_rule_and_a_cut_push_says_so(source_repo, monkeypatch):
    from middle_manager import delivery

    limits = []

    def cut(worktree, args, limit):
        limits.append(limit)
        return turn_end.PushCut(held_output=True)

    monkeypatch.setattr(turn_end, "_run_push", cut)
    proc = delivery._push(source_repo, "origin", "HEAD:refs/heads/x", limit=3600)
    assert limits == [3600]
    assert proc.returncode == git_door.CUT_EXIT
    assert "did not finish within 3600 seconds" in proc.stderr
    assert "still held its output" in proc.stderr


def test_a_lock_held_too_long_is_waited_for_a_minute_then_gone_without_and_recorded(
    mm_home, tmp_path, monkeypatch
):
    import fcntl

    from middle_manager import worker_push

    monkeypatch.setattr(worker_push, "REPO_LOCK_SECONDS", 0.2)
    conn = init_db()
    run_id = store.create_run(conn, "locks")
    task_id = store.add_task(conn, run_id=run_id, title="t")
    task = {"id": task_id, "repo_id": 9, "run_id": run_id}
    with worker_push._repo_lock(conn, task):
        path = worker_push.config_dir().parent / "forge-refs" / "repo-9.lock"
        holder = os.open(path, os.O_RDWR)
        assert not time_budget.flock_within(holder, 0)
        os.close(holder)
    assert _events(task_id, worker_push.REPO_LOCK_NOT_TAKEN) == []
    holder = os.open(path, os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        start = time.monotonic()
        with worker_push._repo_lock(conn, task):
            pass
        assert time.monotonic() - start < 5
    finally:
        os.close(holder)
    [said] = _events(task_id, worker_push.REPO_LOCK_NOT_TAKEN)
    assert said["seconds"] == 0.2


def test_an_install_waits_for_the_routines_folder_then_gives_up(mm_home, monkeypatch):
    import fcntl

    from middle_manager.command_center import routine_templates, routines

    monkeypatch.setattr(routine_templates, "LOCK_SECONDS", 0.2)
    with routine_templates._locked():
        pass
    folder = routines.routines_dir()
    holder = os.open(folder, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with (
            pytest.raises(TimeoutError, match="held the routines folder"),
            routine_templates._locked(),
        ):
            pass
    finally:
        os.close(holder)
