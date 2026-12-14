"""Every git, gh and treehouse call the runtime makes has a time limit, and a call cut
at its limit never reads as "nothing there".

On a forge that stalled, a turn sat at "finishing" with no end, and a dispatch held
its admission slot, because about 60 calls had no limit: ``git_door.run`` with no
``timeout`` waited for good, and so did the plain ``subprocess.run`` of ``gh`` and
``treehouse``. Some of those calls also read a failure as an answer: a ``git status``
that failed was "no new files", so the secret-file gate checked nothing.

The door now gives every call with no limit of its own a default, and the source
scan below keeps the class closed: a plain subprocess call, a wait, a ``communicate``,
a ``join``, a ``flock`` or a ``urllib.request.urlopen`` with no limit fails it, and so
do "no limit" (``git_door.NO_LIMIT``) and a ``timeout=None`` written out, anywhere its
allowlist gives no reason. The module helpers that pass no limit (``repos._git``,
``preflight._git``, ...) are covered by the door's default, so their call sites need
no annotation.

What the scan does not see, on purpose: a read from a socket (its limit is set on the
socket, ``settimeout``, not at the read, and the supervisor's own socket sets one) and
``os.waitpid`` (called with ``WNOHANG`` to reap, or on a process already signalled).
Neither can be told apart from a bounded one by its call alone.

A second scan keeps every limited tool in a process group of its own: a process
started in ``src/`` anywhere but ``process_group.py`` fails it unless
:data:`DIRECT_ALLOWED` says why. ``subprocess.run`` cut a tool by killing it alone,
so what it had started (gh's helpers, docker's compose plugin, a hook's install)
ran on with nobody enforcing its limit.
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

from middle_manager import (
    git_door,
    health,
    process_group,
    repos,
    stacks,
    time_budget,
    turn_end,
)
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
    ("git_door.py", "run"): (
        "the door's own branch for `git_door.NO_LIMIT`, which runs git with `timeout=None`: "
        "the caller passed NO_LIMIT on purpose, and the scan names that caller instead"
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
            unlimited = any(
                k.arg == "timeout" and isinstance(k.value, ast.Constant) and k.value.value is None
                for k in node.keywords
            )
            if unlimited:
                self._say(node, f"{name}(timeout=None)")
            elif base == "subprocess" and name in _RUNNERS and not limited:
                self._say(node, f"subprocess.{name} with no timeout")
            elif name == "urlopen" and len(node.args) < 3 and not limited:
                self._say(node, "urlopen with no timeout")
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
        "import fcntl, subprocess, urllib.request\n"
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
        "def f(url):\n"
        "    urllib.request.urlopen(url)\n"
        "def g(cmd, proc):\n"
        "    subprocess.run(cmd, timeout=None)\n"
        "    proc.wait(timeout=None)\n"
        "def fine(cmd, proc, thread, fd, path, url):\n"
        "    subprocess.run(cmd, timeout=5)\n"
        "    urllib.request.urlopen(url, timeout=30)\n"
        "    urllib.request.urlopen(url, None, 30)\n"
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
        (15, "f"),
        (17, "g"),
        (18, "g"),
    ]


# --------------------------------------------------------------------------- #
# The scan: every command with a limit runs in a process group of its own
# --------------------------------------------------------------------------- #

#: Sites that may start a process directly instead of through ``process_group``, as
#: ``(file, function)``, and why. A command cut by ``subprocess.run`` loses only its
#: direct child: what it started (gh's helpers, docker's compose plugin, a hook's
#: install) runs on with nobody enforcing its limit. Nothing else may.
DIRECT_ALLOWED = {
    ("git_door.py", "run"): (
        "the door's own `NO_LIMIT` path: a command with no limit stays in the caller's "
        "process group, where a person can answer its prompt and press Ctrl-C"
    ),
    ("git_door.py", "popen"): (
        "the door for a git its caller waits on itself (mm's push at a turn's end), "
        "which starts it in a session of its own and counts it with process_group.tracked"
    ),
    ("receipt.py", "run"): (
        "`mm receipt -- <command>` runs the caller's own command in the foreground, in "
        "the caller's group, with no limit, where Ctrl-C ends it as a shell's would"
    ),
    ("supervisor/runner.py", "run"): (
        "the worker launch: the runner owns the worker's session and its signals "
        "(interrupt, kill, the proof a group is still the turn's) for the whole turn"
    ),
    ("command_center/routines.py", "_run_script"): (
        "the routine step runner: it starts each step in a session of its own and "
        "kills that whole group at the step's own limit"
    ),
    ("routine_templates/weekly-brief/scripts/render.py", "_mm"): (
        "a routine's own script, run as a step: the step runner holds it and the mm it "
        "starts in one group and stops that group at the step's limit"
    ),
    ("probes/process.py", "run_streaming"): (
        "the provider probes' harness: it starts the provider in a session of its own "
        "and escalates its own signals to that group (interrupt, grace, SIGKILL)"
    ),
    ("probes/process.py", "capture"): (
        "the probes' short local read of a version or a status, run by a person "
        "with `make probe`; nothing it runs starts a child"
    ),
    ("probes/scenarios.py", "_pgrep"): (
        "a probe's `pgrep` of the processes running now: a short local read that starts no child"
    ),
    ("daemon.py", "command_of"): (
        "`ps` for one pid's command line, to prove a recorded pid is still the "
        "heartbeat: a short local read that starts no child"
    ),
    ("health.py", "git_folders_in_use"): (
        "`ps` and `lsof` for the folders git runs in, read only when an old lock "
        "exists: short local reads that start no child"
    ),
    ("supervisor/procs.py", "process_started"): (
        "`ps` for one pid's start time, to prove a pid is still the worker it was: "
        "a short local read that starts no child"
    ),
    ("supervisor/runner.py", "entries"): (
        "`lsof` for who holds a worker's output open: a short local read that starts no child"
    ),
    ("supervisor/runner.py", "_leader_exited"): (
        "`ps` for whether a worker's leader is a zombie, without reaping it: a short "
        "local read that starts no child"
    ),
    ("providers/capability.py", "_read_installed_version"): (
        "`claude --version` or `codex --version`: a short local read of the installed "
        "version, which starts no child"
    ),
    ("setup/discovery.py", "_run"): (
        "`--version` and the auth status of the provider CLIs at setup and doctor: "
        "short local reads, each under its own limit"
    ),
}

_STARTERS = {"run", "Popen", "call", "check_call", "check_output"}


def _direct_starts(path: Path, rel: str) -> list[tuple[str, int, str, str]]:
    """``(file, line, function, what)`` for each process started without process_group."""
    tree = ast.parse(path.read_text(), filename=str(path))
    modules = {"subprocess"}  # the names the subprocess module goes by in this file
    starters: dict[str, str] = {}  # a starter imported by name, and what it is
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "subprocess"}
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            starters |= {a.asname or a.name: a.name for a in node.names if a.name in _STARTERS}
    found: list[tuple[str, int, str, str]] = []
    stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            func = node.func
            what = None
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _STARTERS
                and isinstance(func.value, ast.Name)
                and func.value.id in modules
            ):
                what = f"subprocess.{func.attr}"
            elif isinstance(func, ast.Name) and func.id in starters:
                what = f"subprocess.{starters[func.id]}"
            if what:
                found.append((rel, node.lineno, _function_at(stack), what))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _scan_direct() -> list[tuple[str, int, str, str]]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        rel = str(path.relative_to(SRC))
        if rel != "process_group.py":
            found += _direct_starts(path, rel)
    return found


def test_every_process_src_starts_goes_through_process_group_unless_the_list_says_why():
    unexplained = [site for site in _scan_direct() if (site[0], site[2]) not in DIRECT_ALLOWED]
    assert unexplained == [], (
        "a process started outside process_group (route it through process_group.run, "
        "or add it to DIRECT_ALLOWED with the reason): "
        + "; ".join(f"{f}:{line} {fn}: {what}" for f, line, fn, what in unexplained)
    )


def test_every_direct_start_entry_is_still_used_and_gives_a_reason():
    used = {(site[0], site[2]) for site in _scan_direct()}
    assert set(DIRECT_ALLOWED) <= used, f"stale entries: {set(DIRECT_ALLOWED) - used}"
    assert all(len(reason) > 40 for reason in DIRECT_ALLOWED.values())


def test_the_direct_start_scan_catches_each_way_of_starting_a_process(tmp_path):
    site = tmp_path / "new_site.py"
    site.write_text(
        "import subprocess\n"
        "import subprocess as sp\n"
        "from subprocess import Popen, check_output as co\n"
        "from middle_manager import process_group\n"
        "def a(cmd):\n"
        "    subprocess.run(cmd, timeout=5)\n"
        "    subprocess.Popen(cmd)\n"
        "def b(cmd):\n"
        "    subprocess.call(cmd, timeout=5)\n"
        "    subprocess.check_call(cmd, timeout=5)\n"
        "    subprocess.check_output(cmd, timeout=5)\n"
        "def c(cmd):\n"
        "    sp.run(cmd, timeout=5)\n"
        "    Popen(cmd)\n"
        "    co(cmd, timeout=5)\n"
        "def fine(cmd, routine, data):\n"
        "    process_group.run(cmd, timeout=5)\n"
        "    subprocess.CompletedProcess(cmd, 0)\n"
        "    check_output(routine, data)\n"
    )
    assert [(line, fn) for _f, line, fn, _what in _direct_starts(site, "new_site.py")] == [
        (6, "a"),
        (7, "a"),
        (9, "b"),
        (10, "b"),
        (11, "b"),
        (13, "c"),
        (14, "c"),
        (15, "c"),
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


def test_a_shallow_check_git_cannot_answer_is_unknown_never_a_full_clone(
    tmp_path, source_repo, monkeypatch
):
    clone = str(tmp_path / "clone")
    subprocess.run(["git", "clone", "-q", source_repo, clone], check=True)
    assert repos.is_shallow(clone) is False
    real = git_door.run

    def cut(args, **kwargs):
        if list(args) == ["rev-parse", "--is-shallow-repository"]:
            return subprocess.CompletedProcess(args, git_door.CUT_EXIT, "", "did not answer")
        return real(args, **kwargs)

    monkeypatch.setattr(git_door, "run", cut)
    assert repos.is_shallow(clone) is None


def test_each_caller_of_an_unknown_shallow_check_does_the_safe_thing(
    tmp_path, source_repo, monkeypatch
):
    from middle_manager import file_gate

    clone = str(tmp_path / "clone")
    subprocess.run(["git", "clone", "-q", source_repo, clone], check=True)
    subprocess.run(
        ["git", "-C", source_repo, "commit", "-q", "--allow-empty", "-m", "on the forge"],
        check=True,
    )
    monkeypatch.setattr(repos, "is_shallow", lambda path: None)
    # A plain fetch, right for either kind; a depth would make a full clone shallow.
    assert repos.shallow_fetch_args(clone) == []
    # Pushes as it would without the pre-fetch.
    assert repos.prepare_shallow_push(clone, "origin", ["main"]) == []
    # The shallow file is still read: there is none in a full clone.
    assert repos.shallow_roots(clone) == set()
    # The branch is unread, never read the wrong way.
    got = repos.read_forge_branch(clone, "origin", "main")
    assert got.unread and "shallow clone could not be read" in got.why
    # Nothing is changed or moved, and it says why.
    with pytest.raises(repos.RepoError, match="shallow clone could not be read"):
        repos.align_shallow_remote(clone, "origin", "main")
    subprocess.run(["git", "-C", clone, "fetch", "-q", "origin"], check=True)
    before = subprocess.run(
        ["git", "-C", clone, "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout
    with pytest.raises(repos.RepoError, match="nothing was moved"):
        repos._fast_forward(clone, "main", "origin")
    after = subprocess.run(
        ["git", "-C", clone, "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout
    assert after == before
    # The secret-file gate refuses rather than fetch the forge's tip the wrong way.
    subprocess.run(
        ["git", "-C", source_repo, "commit", "-q", "--allow-empty", "-m", "newer"], check=True
    )
    with pytest.raises(file_gate.GateError, match="shallow clone could not be read"):
        file_gate.forge_tips(clone, "origin", ["main"])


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


def _done_turn_on_an_unread_forge(source_repo, monkeypatch):
    """A leased task whose done turn's read of its forge branch was cut."""
    from middle_manager.worktree.lease import LeaseManager

    cut = "git fetch did not answer within 300 seconds"
    monkeypatch.setattr(
        stacks, "read_forge_branch", lambda path, remote, branch: repos.ForgeBranch(None, cut)
    )
    conn = init_db()
    repo_row = store.get_repo(conn, repos.add_repo(source_repo).name)
    task_id = store.add_task(
        conn, run_id=store.create_run(conn, "t"), title="t", repo_id=repo_row["id"]
    )
    lease = LeaseManager("git").acquire(
        repo_path=repo_row["local_path"], repo_id=repo_row["id"], task_id=task_id
    )
    store.update_task_fields(
        conn,
        task_id,
        branch=lease.branch,
        worktree_path=lease.worktree_path,
        lease_id=lease.id,
        base_sha=lease.base_sha,
    )
    verdict = turn_end.StopVerdict(
        stopped=True,
        reasons=[turn_end.unread_reason(cut)],
        expected_phase="done",
        phase="done",
        unread=cut,
    )
    return conn, task_id, lease, verdict


def _forge_has(source_repo, branch: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", source_repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def test_a_turn_with_no_commits_pushes_no_empty_branch_when_the_forge_is_unread(
    mm_home, source_repo, monkeypatch
):
    """HEAD is the recorded base: nothing of its own to put on the forge, so no push."""
    conn, task_id, lease, verdict = _done_turn_on_an_unread_forge(source_repo, monkeypatch)
    verdict, pushed = turn_end.rescue_unpushed(conn, task_id, verdict, gated=True)
    assert pushed is None
    assert not _forge_has(source_repo, lease.branch)
    assert _events(task_id, turn_end.PUSHED_BY_MANAGER) == []
    [skipped] = _events(task_id, turn_end.PUSH_SKIPPED_NO_COMMITS)
    assert skipped["base_sha"] == lease.base_sha
    # Nothing is left to push, so the turn stands on everything else.
    assert verdict.stopped is False and verdict.reasons == [] and verdict.unread == ""


def test_a_turn_with_one_commit_still_pushes_when_the_forge_is_unread(
    mm_home, source_repo, monkeypatch
):
    conn, task_id, lease, verdict = _done_turn_on_an_unread_forge(source_repo, monkeypatch)
    Path(lease.worktree_path, "work.txt").write_text("work\n")
    subprocess.run(["git", "-C", lease.worktree_path, "add", "work.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            lease.worktree_path,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "work",
        ],
        check=True,
    )
    _verdict, pushed = turn_end.rescue_unpushed(conn, task_id, verdict, gated=True)
    assert pushed is not None and pushed.pushed, pushed and pushed.stderr
    assert _forge_has(source_repo, lease.branch)
    assert len(_events(task_id, turn_end.PUSHED_BY_MANAGER)) == 1
    assert _events(task_id, turn_end.PUSH_SKIPPED_NO_COMMITS) == []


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
    task_id = _a_task()
    with pytest.raises(lease_mod.LeaseError, match="did not answer within 300 seconds") as cut:
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=task_id)
    assert f"may still be leased to mm-task-{task_id}" in str(cut.value)
    monkeypatch.setattr(lease_mod, "TREEHOUSE_LEASE_SECONDS", 0)
    with pytest.raises(lease_mod.LeaseError, match="no usable worktree within 0 s"):
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=task_id)


def _treehouse_after_a_cut(monkeypatch, *, status):
    """``treehouse get`` is cut; ``status`` answers ``status --json`` (an exception is
    raised); every ``return`` is recorded and succeeds."""
    from middle_manager.worktree import lease as lease_mod

    returned: list[list[str]] = []
    real = process_group.run

    def fake(argv, **kwargs):
        if Path(argv[0]).name != "treehouse":
            return real(argv, **kwargs)
        if argv[1] == "get":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if argv[1] == "status":
            if isinstance(status, BaseException):
                raise status
            return subprocess.CompletedProcess(argv, 0, json.dumps(status), "")
        returned.append(list(argv[1:]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(process_group, "run", fake)
    monkeypatch.setattr(lease_mod, "companion_bin", lambda name: None)
    return returned


def _a_task() -> int:
    conn = init_db()
    return store.add_task(conn, run_id=store.create_run(conn, "t"), title="t")


def _slot(path, lease_id, holder):
    return {"path": path, "status": "leased", "lease_id": lease_id, "lease_holder": holder}


def test_a_cut_treehouse_get_hands_back_only_the_slot_it_left_unrecorded(
    mm_home, source_repo, monkeypatch
):
    from middle_manager.worktree import LeaseManager
    from middle_manager.worktree import lease as lease_mod

    task_id = _a_task()
    holder = f"mm-task-{task_id}"
    conn = init_db()
    store.add_lease(
        conn,
        lease_id="recorded",
        repo_id=None,
        task_id=None,
        branch="mm/task-7-earlier",
        worktree_path="/pool/2/repo",
        base_sha=None,
        backend="treehouse",
    )
    returned = _treehouse_after_a_cut(
        monkeypatch,
        status=[
            _slot("/pool/1/repo", "left-by-the-cut", holder),
            _slot("/pool/2/repo", "recorded", holder),
            _slot("/pool/3/repo", "someone-elses", f"mm-task-{task_id + 1}"),
            {"path": "/pool/4/repo", "status": "idle"},
        ],
    )
    with pytest.raises(lease_mod.LeaseError, match="did not answer within 300 seconds") as cut:
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=task_id)
    assert returned == [["return", "/pool/1/repo", "--force", "--if-lease-id", "left-by-the-cut"]]
    assert f"/pool/1/repo to {holder}; handed back" in str(cut.value)
    rows = init_db().execute(
        "SELECT payload FROM events WHERE kind = ?", (lease_mod.SLOT_RETURNED_AFTER_CUT_EVENT,)
    )
    assert [json.loads(r["payload"])["path"] for r in rows] == ["/pool/1/repo"]
    assert lease_mod.SLOT_MAYBE_HELD_EVENT not in {
        r["kind"] for r in init_db().execute("SELECT kind FROM events")
    }


def test_a_cut_treehouse_get_that_cannot_be_checked_returns_nothing_and_health_names_it(
    mm_home, source_repo, monkeypatch
):
    from middle_manager.worktree import LeaseManager
    from middle_manager.worktree import lease as lease_mod

    task_id = _a_task()
    holder = f"mm-task-{task_id}"
    returned = _treehouse_after_a_cut(
        monkeypatch, status=subprocess.TimeoutExpired(["treehouse", "status"], 60)
    )
    with pytest.raises(lease_mod.LeaseError) as cut:
        LeaseManager("treehouse").acquire(repo_path=source_repo, task_id=task_id)
    assert f"may still be leased to {holder}" in str(cut.value)
    assert "`mm health` names it" in str(cut.value)
    assert returned == []

    # Health asks again, and still cannot tell: it names the holder and how to look.
    [entry] = health.slots_maybe_held()
    line = health.describe_slot_maybe_held(entry)
    assert holder in line and "treehouse status" in line and source_repo in line

    # Treehouse answers now: health names the slot and the command, and returns nothing.
    returned = _treehouse_after_a_cut(monkeypatch, status=[_slot("/pool/1/repo", "left", holder)])
    [entry] = health.slots_maybe_held()
    assert entry["path"] == "/pool/1/repo"
    assert "treehouse return /pool/1/repo --force --if-lease-id left" in (
        health.describe_slot_maybe_held(entry)
    )
    assert returned == []

    # Handed back (by a person), it is no longer named.
    _treehouse_after_a_cut(monkeypatch, status=[])
    assert health.slots_maybe_held() == []


def _a_cut_get_left_for(task_id: int, repo_path: str) -> str:
    """Record what a cut ``treehouse get`` that could not be checked leaves: its holder."""
    from middle_manager.worktree import lease as lease_mod

    holder = f"mm-task-{task_id}"
    store.append_event(
        init_db(),
        kind=lease_mod.SLOT_MAYBE_HELD_EVENT,
        payload={"task_id": task_id, "holder": holder, "repo_path": repo_path},
        task_id=task_id,
    )
    return holder


def test_health_asks_treehouse_under_its_own_short_limit_and_says_when_it_could_not(
    mm_home, source_repo, monkeypatch
):
    """A quick look: 10 s for each ``treehouse status``, not the 60 s a return gets."""
    from middle_manager.worktree import lease as lease_mod

    holder = _a_cut_get_left_for(_a_task(), source_repo)
    limits: list[float] = []

    def hung(argv, **kwargs):
        limits.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(process_group, "run", hung)
    monkeypatch.setattr(lease_mod, "companion_bin", lambda name: None)
    [entry] = health.slots_maybe_held(launching=set())
    assert limits == [health.MAYBE_HELD_ASK_SECONDS] == [10]
    line = health.describe_slot_maybe_held(entry)
    assert "mm could not ask treehouse within 10 s" in line
    assert holder in line and "treehouse status" in line


def test_health_names_no_slot_of_a_task_whose_launch_is_in_progress(
    mm_home, source_repo, monkeypatch
):
    """Between ``treehouse get`` answering and its lease row, the slot is the launch's:
    no return command for it. When the supervisor could not say, the line says to check."""
    task_id = _a_task()
    holder = _a_cut_get_left_for(task_id, source_repo)
    _treehouse_after_a_cut(monkeypatch, status=[_slot("/pool/1/repo", "fresh", holder)])

    assert health.slots_maybe_held(launching={task_id}) == []

    [entry] = health.slots_maybe_held(launching=set())
    line = health.describe_slot_maybe_held(entry)
    assert "treehouse return /pool/1/repo --force --if-lease-id fresh" in line
    assert "being launched" not in line

    [entry] = health.slots_maybe_held(launching=None)
    line = health.describe_slot_maybe_held(entry)
    assert "treehouse return /pool/1/repo --force --if-lease-id fresh" in line
    assert f"first check that task {task_id} is not being launched or resumed now" in line


def test_mm_health_learns_the_launches_in_progress_from_the_supervisors_ping(
    mm_home, monkeypatch, capsys
):
    from middle_manager.cli import main
    from middle_manager.supervisor import core, version
    from middle_manager.supervisor.server import SupervisorServer

    srv = SupervisorServer(socket_path=str(mm_home / "unused.sock"))
    srv.supervisor._executions["leasing"] = core._Execution(token="leasing", task_id=7)
    srv.supervisor._executions["running"] = core._Execution(token="running", task_id=8, bound=True)
    # The ping reads a copy republished on every change, never the dict under the lock.
    with srv.supervisor._lock:
        srv.supervisor._publish_launching_locked()
    ping = srv._dispatch({"cmd": "ping"})
    assert ping["launching"] == [7]

    asked: list = []
    monkeypatch.setattr(
        health, "slots_maybe_held", lambda **kw: asked.append(kw["launching"]) or []
    )
    for probed in (
        (ping, None),
        (None, version.NOT_RUNNING),
        (None, "supervisor: did not answer within 2s"),
        ({k: v for k, v in ping.items() if k != "launching"}, None),  # an older supervisor
    ):
        monkeypatch.setattr(version, "probe", lambda probed=probed: probed)
        main(["health"])
    capsys.readouterr()
    assert asked == [{7}, set(), None, None]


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
