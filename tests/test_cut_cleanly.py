"""A git command cut at its limit stops cleanly: no lock left, no helper left running.

``subprocess.run(timeout=...)`` ended a cut command with SIGKILL, which git cannot
clean up after: a fetch cut while it held a ref lock left ``refs/.../main.lock``,
and a ``git status`` cut while it held the index left ``index.lock``, and every
later git command there failed until a person removed the file. Helpers git had
started (the forge's ``upload-pack``, a hook) were never signalled at all.

Every limited call now runs in a process group of its own, which gets SIGTERM at
the limit, then SIGKILL a few seconds later for whatever is left. These tests run
real git against stand-ins that hang, with limits of a second or two.
"""

from __future__ import annotations

import contextlib
import functools
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from middle_manager import git_door, health, process_group, repos

ME = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(cwd, *args) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env={**os.environ, **ME},
    )
    return done.stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("a\n")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-qm", "init")
    return path


def _stand_in(path: Path, body: str) -> Path:
    """An executable shell script that records its pid and group, then runs ``body``."""
    record = path.with_suffix(".pid")
    path.write_text(
        f"#!/bin/sh\necho \"$$ $(ps -o pgid= -p $$ | tr -d ' ')\" >> {record}\n{body}\n"
    )
    path.chmod(0o755)
    return record


def _recorded(record: Path) -> list[tuple[int, int]]:
    deadline = time.monotonic() + 5
    while not record.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    lines = record.read_text().split("\n") if record.exists() else []
    return [tuple(int(n) for n in line.split()) for line in lines if line.strip()]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie no one has reaped yet is not running.
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _locks(git_dir: Path) -> list[Path]:
    return sorted(git_dir.rglob("*.lock"))


@pytest.fixture
def cleanup_pids():
    """Pids a test's stand-ins recorded: anything still alive at the end is killed."""
    records: list[Path] = []
    yield records
    for record in records:
        if record.exists():
            for line in record.read_text().split("\n"):
                if line.strip():
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(int(line.split()[0]), signal.SIGKILL)


def _gone(pids: list[tuple[int, int]]) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(_alive(pid) for pid, _ in pids):
        time.sleep(0.05)
    for pid, group in pids:
        assert not _alive(pid), f"stand-in {pid} still running after the cut"
        assert group != os.getpgid(0), "the stand-in ran in mm's own process group"
        assert not process_group.group_alive(group), f"group {group} still has a process"


# --------------------------------------------------------------------------- #
# Cut git: fetch and status
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_fetch_cut_while_the_forge_hangs_leaves_no_lock_and_no_helper(tmp_path, cleanup_pids):
    forge = _repo(tmp_path / "forge")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(forge), str(clone))
    (forge / "b.txt").write_text("b\n")
    _git(forge, "add", "b.txt")
    _git(forge, "commit", "-qm", "b")
    record = _stand_in(tmp_path / "upload-pack", "exec sleep 30")
    cleanup_pids.append(record)
    _git(clone, "config", "remote.origin.uploadpack", str(tmp_path / "upload-pack"))

    started = time.monotonic()
    with git_door.forge_reads_within(1):
        proc = git_door.run(["fetch", "origin"], cwd=clone)
    took = time.monotonic() - started

    assert proc.returncode == git_door.CUT_EXIT
    assert "git fetch did not answer within 1 seconds" in proc.stderr
    assert "left" not in proc.stderr
    assert _locks(clone / ".git") == []
    _gone(_recorded(record))
    assert took < 1 + process_group.TERM_GRACE_SECONDS + 2


@pytest.mark.integration
def test_a_fetch_cut_while_it_holds_a_ref_lock_removes_the_lock(tmp_path, cleanup_pids):
    """SIGKILL here left ``refs/remotes/origin/main.lock``; SIGTERM lets git remove it."""
    forge = _repo(tmp_path / "forge")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(forge), str(clone))
    (forge / "b.txt").write_text("b\n")
    _git(forge, "add", "b.txt")
    _git(forge, "commit", "-qm", "b")
    held = tmp_path / "held.txt"
    lock = clone / ".git" / "refs" / "remotes" / "origin" / "main.lock"
    hook = clone / ".git" / "hooks" / "reference-transaction"
    record = _stand_in(
        hook,
        f'[ "$1" = prepared ] || exit 0\n[ -e {lock} ] && echo held > {held}\nexec sleep 30',
    )
    cleanup_pids.append(record)

    with git_door.forge_reads_within(3):
        proc = git_door.run(["fetch", "origin"], cwd=clone)

    assert proc.returncode == git_door.CUT_EXIT
    assert held.read_text().strip() == "held", "the fetch was cut while it held the lock"
    assert _locks(clone / ".git") == []
    _gone(_recorded(record)[-1:])


def _status_that_hangs_holding_the_index(tmp_path: Path, record_to: list[Path]) -> tuple:
    """A linked worktree whose ``git status`` hangs while it holds ``index.lock``.

    The status of an embedded repository (a gitlink) is read by a child git after
    the parent took the index lock; that child's fsmonitor hook never answers.
    """
    base = _repo(tmp_path / "base")
    sub = base / "sub"
    _repo(sub)
    _git(base, "add", "sub")
    _git(base, "commit", "-qm", "sub")
    worktree = tmp_path / "wt"
    _git(base, "worktree", "add", "-q", str(worktree))
    inner = worktree / "sub"
    inner.mkdir(exist_ok=True)
    _git(inner, "init", "-q")
    (inner / "s.txt").write_text("s\n")
    git_dir = base / ".git" / "worktrees" / "wt"
    held = tmp_path / "held.txt"
    record = _stand_in(
        tmp_path / "fsmonitor",
        f"[ -e {git_dir / 'index.lock'} ] && echo held > {held}\nexec sleep 30",
    )
    record_to.append(record)
    _git(inner, "config", "core.fsmonitor", str(tmp_path / "fsmonitor"))
    return worktree, git_dir, held, record


@pytest.mark.integration
def test_a_status_cut_in_a_worktree_leaves_no_index_lock(tmp_path, cleanup_pids, monkeypatch):
    worktree, git_dir, held, record = _status_that_hangs_holding_the_index(tmp_path, cleanup_pids)
    monkeypatch.setattr(git_door, "DEFAULT_TIMEOUT_SECONDS", 3)

    proc = git_door.run(["status"], cwd=worktree)

    assert proc.returncode == git_door.CUT_EXIT
    assert "git status did not answer within 3 seconds" in proc.stderr
    assert held.read_text().strip() == "held", "the status was cut while it held the index"
    assert _locks(git_dir) == [] and _locks(tmp_path / "base" / ".git") == []
    _gone(_recorded(record))


@pytest.mark.integration
def test_an_interrupted_wait_stops_the_group_and_re_raises(tmp_path, cleanup_pids):
    """In a group of its own git no longer gets the terminal's Ctrl-C, so the door ends it."""
    worktree, git_dir, held, record = _status_that_hangs_holding_the_index(tmp_path, cleanup_pids)

    def interrupt(_signum, _frame):
        if held.exists():  # once git holds the index, as Ctrl-C would come
            raise KeyboardInterrupt

    previous = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.2, 0.2)
        with pytest.raises(KeyboardInterrupt):
            git_door.run(["status"], cwd=worktree)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

    assert held.read_text().strip() == "held"
    assert _locks(git_dir) == []
    _gone(_recorded(record))


@pytest.mark.integration
def test_a_lock_left_despite_sigterm_is_named_in_the_cut_line(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    real = subprocess.run(["which", "git"], capture_output=True, text=True, timeout=10)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "git"
    fake.write_text(
        f'#!/bin/sh\n[ "$1" = status ] || exec {real.stdout.strip()} "$@"\n'
        "trap '' TERM\ntouch .git/index.lock\nexec sleep 30\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(git_door, "DEFAULT_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(process_group, "TERM_GRACE_SECONDS", 0.3)

    proc = git_door.run(["status"], cwd=repo)

    lock = repo / ".git" / "index.lock"
    assert proc.returncode == git_door.CUT_EXIT
    assert "git status did not answer within 1 seconds" in proc.stderr
    assert f"it left {lock} behind" in proc.stderr
    assert f"`rm {lock}`" in proc.stderr and "once no git is running there" in proc.stderr
    assert lock.exists(), "mm never removes a lock itself"


@pytest.mark.integration
def test_a_named_limit_still_raises_timeout_expired_after_the_group_stopped(tmp_path, cleanup_pids):
    worktree, git_dir, _held, record = _status_that_hangs_holding_the_index(tmp_path, cleanup_pids)
    with pytest.raises(subprocess.TimeoutExpired):
        git_door.run(["status"], cwd=worktree, timeout=3)
    assert _locks(git_dir) == []
    _gone(_recorded(record))


# --------------------------------------------------------------------------- #
# The group itself
# --------------------------------------------------------------------------- #


def _signals_sent(monkeypatch) -> list[int]:
    sent: list[int] = []
    real = os.killpg

    def spy(pgid, sig):
        if sig:
            sent.append(sig)
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", spy)
    return sent


@pytest.mark.integration
def test_sigterm_comes_first_and_a_command_that_exits_on_it_is_not_killed(tmp_path, monkeypatch):
    marker = tmp_path / "terminated"
    script = (
        "import signal, sys, time\n"
        "def done(*_):\n"
        f"    open({str(marker)!r}, 'w').write('term')\n"
        "    sys.exit(42)\n"
        "signal.signal(signal.SIGTERM, done)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    sent = _signals_sent(monkeypatch)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as cut:
        process_group.run([sys.executable, "-c", script], timeout=3)
    assert sent == [signal.SIGTERM], "SIGKILL was sent to a group that had ended"
    assert marker.read_text() == "term"
    assert "ready" in (cut.value.output or "")
    assert time.monotonic() - started < 3 + process_group.TERM_GRACE_SECONDS


@pytest.mark.integration
def test_a_command_that_ignores_sigterm_is_killed_after_the_grace(tmp_path, monkeypatch):
    record = _stand_in(tmp_path / "stubborn", "trap '' TERM\nsleep 30")
    monkeypatch.setattr(process_group, "TERM_GRACE_SECONDS", 0.5)
    sent = _signals_sent(monkeypatch)
    with pytest.raises(subprocess.TimeoutExpired):
        process_group.run([str(tmp_path / "stubborn")], timeout=2)
    assert sent == [signal.SIGTERM, signal.SIGKILL]
    _gone(_recorded(record))


@pytest.mark.integration
def test_a_helper_that_outlives_its_leader_gets_the_rest_of_the_grace_then_sigkill(
    tmp_path, monkeypatch
):
    """The leader ends on SIGTERM; a helper in its group that ignores it is killed."""
    record = _stand_in(tmp_path / "helper", "trap '' TERM\nexec sleep 30")
    monkeypatch.setattr(process_group, "TERM_GRACE_SECONDS", 0.5)
    sent = _signals_sent(monkeypatch)
    with pytest.raises(subprocess.TimeoutExpired):
        process_group.run(
            ["sh", "-c", f"{tmp_path / 'helper'} >/dev/null 2>&1 & exec sleep 30"], timeout=2
        )
    assert sent == [signal.SIGTERM, signal.SIGKILL]
    _gone(_recorded(record))


@pytest.mark.integration
def test_stop_running_ends_every_group_still_running_and_names_it(tmp_path, monkeypatch):
    """What a stopping supervisor calls: no command it started outlives it."""
    import threading

    polite = _stand_in(tmp_path / "polite", "exec sleep 30")
    stubborn = _stand_in(tmp_path / "stubborn", "trap '' TERM\nsleep 30")
    monkeypatch.setattr(process_group, "TERM_GRACE_SECONDS", 0.5)
    results: dict[str, subprocess.CompletedProcess] = {}

    def run(name):
        results[name] = process_group.run([str(tmp_path / name)], cwd=tmp_path, timeout=120)

    threads = [threading.Thread(target=run, args=(n,)) for n in ("polite", "stubborn")]
    for thread in threads:
        thread.start()
    _recorded(polite), _recorded(stubborn)

    stopped = process_group.stop_running()

    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    named = {Path(str(s["command"])).name: s for s in stopped}
    assert set(named) == {"polite", "stubborn"}
    assert named["polite"]["killed"] is False and named["stubborn"]["killed"] is True
    assert named["polite"]["cwd"] == str(tmp_path)
    assert results["polite"].returncode == -signal.SIGTERM
    assert results["stubborn"].returncode == -signal.SIGKILL
    _gone(_recorded(polite) + _recorded(stubborn))
    # Finished, they are no longer counted: a second stop finds nothing.
    assert process_group.stop_running() == []


def test_a_treehouse_stopped_by_a_signal_is_a_cut_not_a_failure(monkeypatch):
    from middle_manager.worktree import lease as lease_mod

    monkeypatch.setattr(lease_mod, "companion_bin", lambda _name: None)
    monkeypatch.setattr(
        process_group,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, -signal.SIGTERM, "", ""),
    )
    with pytest.raises(lease_mod.TreehouseCut, match="was stopped by signal 15"):
        lease_mod._run_treehouse(["treehouse", "get"], cwd="/", timeout=5)


def test_a_group_that_cannot_be_signalled_falls_back_to_its_leader(monkeypatch):
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:

        def refused(_pgid, _sig):
            raise PermissionError

        monkeypatch.setattr(os, "killpg", refused)
        assert process_group.group_alive(proc.pid)
        process_group._signal_group(proc, signal.SIGTERM)
        assert proc.wait(timeout=10) == -signal.SIGTERM

        def gone(_pgid, _sig):
            raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", gone)
        process_group._signal_group(proc, signal.SIGKILL)  # a group already gone: nothing
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        proc.wait(timeout=10)


def test_pipes_that_cannot_be_read_end_the_stop_without_an_error():
    proc = subprocess.Popen(
        ["sleep", "30"], start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )

    def unreadable(*_a, **_k):
        raise ValueError("I/O operation on closed file")

    proc.communicate = unreadable
    assert process_group.stop(proc) == (None, None, False)
    assert proc.wait(timeout=10) == -signal.SIGTERM


class _FakeProc:
    """A process whose pipes and group answer from a script: no real process, no real wait."""

    def __init__(self, answers, *, alive):
        self.pid = 999_999
        self.args = ["fake"]
        self.returncode = None
        self.stdin = None
        self.stdout = _Stream()
        self.stderr = _Stream()
        self._answers = list(answers)
        self._alive = list(alive)
        self.waited = []

    def communicate(self, input=None, timeout=None):
        answer = self._answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waited.append(timeout)
        raise subprocess.TimeoutExpired(self.args, timeout)


class _Stream:
    closed = False

    def close(self):
        self.closed = True


def _scripted_group(monkeypatch, proc: _FakeProc) -> list[int]:
    sent: list[int] = []
    monkeypatch.setattr(process_group, "_signal_group", lambda _p, sig: sent.append(sig))
    monkeypatch.setattr(process_group, "group_alive", lambda _pgid: proc._alive.pop(0))
    monkeypatch.setattr(process_group, "_POLL_SECONDS", 0)
    return sent


def test_a_group_that_outlasts_the_grace_is_killed_and_held_output_is_let_go(monkeypatch):
    cut = subprocess.TimeoutExpired(["fake"], 0)
    proc = _FakeProc([cut, cut], alive=[True])
    sent = _scripted_group(monkeypatch, proc)
    monkeypatch.setattr(process_group, "TERM_GRACE_SECONDS", 0)

    assert process_group.stop(proc) == (None, None, True)
    assert sent == [signal.SIGTERM, signal.SIGKILL]
    assert proc.stdout.closed and proc.stderr.closed
    assert proc.waited == [process_group.OUTPUT_SECONDS]


def test_a_helper_left_after_the_output_closed_is_waited_for_until_it_ends(monkeypatch):
    proc = _FakeProc([("out", "err")], alive=[True, True, False])
    sent = _scripted_group(monkeypatch, proc)

    assert process_group.stop(proc) == ("out", "err", False)
    assert sent == [signal.SIGTERM]


def test_output_still_coming_after_the_group_ended_is_read(monkeypatch):
    cut = subprocess.TimeoutExpired(["fake"], 0)
    proc = _FakeProc([cut, ("late out", "late err")], alive=[False])
    sent = _scripted_group(monkeypatch, proc)

    assert process_group.stop(proc) == ("late out", "late err", False)
    assert sent == [signal.SIGTERM]


def test_a_group_is_alive_while_any_process_is_in_it():
    assert process_group.group_alive(os.getpgid(0))
    gone = subprocess.Popen(["true"], start_new_session=True)
    gone.wait(timeout=10)
    assert not process_group.group_alive(gone.pid)


def test_run_stops_the_group_at_its_limit_and_on_an_interrupt(monkeypatch):
    stopped: list[object] = []
    monkeypatch.setattr(process_group, "stop", lambda p: stopped.append(p) or ("o", "e", False))
    answers: list[BaseException] = [
        subprocess.TimeoutExpired(["fake"], 4),
        KeyboardInterrupt(),
    ]

    class Popen:
        def __init__(self, argv, **kwargs):
            self.args = argv
            self.kwargs = kwargs

        def communicate(self, input=None, timeout=None):
            raise answers.pop(0)

    monkeypatch.setattr(process_group.subprocess, "Popen", Popen)
    with pytest.raises(subprocess.TimeoutExpired) as cut:
        process_group.run(["fake"], timeout=4)
    assert (cut.value.timeout, cut.value.output, cut.value.stderr) == (4, "o", "e")
    with pytest.raises(KeyboardInterrupt):
        process_group.run(["fake"], timeout=4, input="x")
    assert len(stopped) == 2
    assert stopped[1].kwargs["stdin"] == subprocess.PIPE
    assert stopped[0].kwargs["stdin"] == subprocess.DEVNULL
    assert stopped[0].kwargs["start_new_session"] is True


def test_a_failed_command_raises_with_check():
    with pytest.raises(subprocess.CalledProcessError):
        process_group.run(["sh", "-c", "exit 3"], timeout=10, check=True)
    assert process_group.run(["sh", "-c", "exit 3"], timeout=10).returncode == 3


@pytest.mark.integration
def test_output_held_outside_the_group_is_waited_for_a_bounded_time(tmp_path):
    escaped = tmp_path / "escaped.pid"
    holder = (
        "import os, time; os.setsid(); "
        f"open({str(escaped)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    )
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process_group.run(
                ["sh", "-c", f'{sys.executable} -c "{holder}" & sleep 30'], timeout=0.5
            )
        took = time.monotonic() - started
    finally:
        deadline = time.monotonic() + 5
        while not escaped.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(escaped.read_text()), signal.SIGKILL)
    assert took < 0.5 + process_group.OUTPUT_SECONDS + 2, f"held the caller {took:.1f} s"


def test_a_limited_command_runs_in_its_own_session_with_no_terminal_to_prompt_on(tmp_path):
    probe = (
        "import os, sys; "
        "print(os.getsid(0), os.environ.get('GIT_TERMINAL_PROMPT'), sys.stdin.isatty(), "
        "repr(sys.stdin.read()))"
    )
    env = {k: v for k, v in os.environ.items() if k != "GIT_TERMINAL_PROMPT"}
    done = process_group.run([sys.executable, "-c", probe], timeout=10, env=env)
    session, prompt, tty, read = done.stdout.split()
    assert int(session) != os.getsid(0)
    assert (prompt, tty, read) == ("0", "False", "''")
    kept = process_group.run(
        [sys.executable, "-c", probe], timeout=10, env={**env, "GIT_TERMINAL_PROMPT": "1"}
    )
    assert kept.stdout.split()[1] == "1", "a caller's own setting is kept"


def test_a_door_call_with_no_limit_stays_in_the_callers_group(monkeypatch):
    def grouped(*_a, **_k):
        raise AssertionError("a NO_LIMIT call must not leave the caller's process group")

    monkeypatch.setattr(process_group, "run", grouped)
    assert git_door.run(["--version"], cwd=None, timeout=git_door.NO_LIMIT).returncode == 0
    with pytest.raises(AssertionError, match="must not leave"):
        git_door.run(["--version"], cwd=None)


# --------------------------------------------------------------------------- #
# The other limited paths: gh, treehouse, mm's push
# --------------------------------------------------------------------------- #


def _tool_on_path(tmp_path, monkeypatch, name: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    record = _stand_in(bin_dir / name, "exec sleep 30")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return record


@pytest.mark.integration
def test_a_cut_gh_call_stops_its_group(tmp_path, monkeypatch, cleanup_pids):
    from middle_manager import delivery, gh_stack

    record = _tool_on_path(tmp_path, monkeypatch, "gh")
    cleanup_pids.append(record)
    monkeypatch.setattr(delivery, "FORGE_TOOL_SECONDS", 0.5)
    monkeypatch.setattr(gh_stack, "GH_SECONDS", 0.5)
    proc = delivery._run(["gh", "pr", "create"])
    assert proc.returncode == 124 and "gh did not answer within 0.5 seconds" in proc.stderr
    proc = gh_stack._run(["gh", "stack", "merge"], cwd=None, slug=None)
    assert proc.returncode == 124 and "did not answer" in proc.stderr
    _gone(_recorded(record))


@pytest.mark.integration
def test_a_cut_treehouse_call_stops_its_group(tmp_path, monkeypatch, cleanup_pids):
    from middle_manager.worktree import lease as lease_mod

    record = _tool_on_path(tmp_path, monkeypatch, "treehouse")
    cleanup_pids.append(record)
    monkeypatch.setattr(lease_mod, "companion_bin", lambda _name: None)
    with pytest.raises(lease_mod.TreehouseCut, match="did not answer within 0.5 seconds"):
        lease_mod._run_treehouse(["treehouse", "get"], cwd=str(tmp_path), timeout=0.5)
    _gone(_recorded(record))


@pytest.mark.integration
def test_a_cut_push_gets_sigterm_before_sigkill(tmp_path, cleanup_pids):
    from middle_manager import turn_end

    forge = _repo(tmp_path / "forge")
    _git(forge, "config", "receive.denyCurrentBranch", "ignore")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(forge), str(clone))
    marker = tmp_path / "terminated"
    record = _stand_in(
        clone / ".git" / "hooks" / "pre-push",
        f"trap 'echo term > {marker}; exit 1' TERM\nsleep 30 &\nwait",
    )
    cleanup_pids.append(record)
    (clone / "b.txt").write_text("b\n")
    _git(clone, "add", "b.txt")
    _git(clone, "commit", "-qm", "b")

    cut = turn_end._run_push(str(clone), ["push", "origin", "HEAD:refs/heads/x"], 3)

    assert isinstance(cut, turn_end.PushCut) and not cut.held_output
    assert marker.read_text().strip() == "term"
    assert _locks(clone / ".git") == []
    _gone(_recorded(record))


# --------------------------------------------------------------------------- #
# Every tool mm cuts at a limit leaves nothing it started running
# --------------------------------------------------------------------------- #

#: What each stand-in runs: a child that keeps the tool's output open and sleeps,
#: recorded with its group, then a wait for it. ``subprocess.run`` cut such a tool by
#: killing the tool alone, and returned at the limit with the child still running.
_LEAVES_A_CHILD = "sleep 30 &\necho \"$! $(ps -o pgid= -p $! | tr -d ' ')\" >> {record}\nwait"


def _tool_that_leaves_a_child(path: Path) -> Path:
    """A stand-in tool at ``path`` whose child outlives it unless its group is stopped."""
    return _stand_in(path, _LEAVES_A_CHILD.format(record=path.with_suffix(".pid")))


def _gh(tmp_path, monkeypatch):
    from middle_manager import companions, watch

    tool = tmp_path / "gh"
    record = _tool_that_leaves_a_child(tool)
    monkeypatch.setattr(companions, "companion_bin", lambda _name: str(tool))
    monkeypatch.setattr(watch, "GH_TIMEOUT_SECONDS", 1)
    return record, lambda: watch._run_gh(["api", "graphql"]), (watch.TIMED_OUT, "")


def _twg(tmp_path, monkeypatch, *, doctor: bool):
    from middle_manager import forge

    tool = tmp_path / "twg"
    record = _tool_that_leaves_a_child(tool)
    monkeypatch.setattr(forge, "twg_bin", lambda: str(tool))
    monkeypatch.setattr(forge, "TWG_TIMEOUT_SECONDS", 1)
    if doctor:
        return record, lambda: forge.doctor_status()["bitbucket_status"], "unknown"

    def call():
        proc = forge.run_twg(["repo", "get"], slug="acmecorp/widgets")
        return proc.returncode, forge.error_detail(proc)

    return record, call, (127, "`twg` could not run (TimeoutExpired)")


def _forge_cli(tmp_path, monkeypatch):
    from middle_manager import stacks

    tool = tmp_path / "gh"
    record = _tool_that_leaves_a_child(tool)
    monkeypatch.setattr(stacks, "FORGE_TIMEOUT_SECONDS", 1)

    def call():
        proc = stacks._run_forge([str(tool), "pr", "view"])
        return proc.returncode, proc.stderr

    return record, call, (124, f"{tool} did not answer within 1s")


def _compose(tmp_path, monkeypatch):
    from middle_manager import compose

    tool = tmp_path / "docker"
    record = _tool_that_leaves_a_child(tool)
    monkeypatch.setattr(compose, "docker_bin", lambda: str(tool))
    monkeypatch.setattr(compose, "COMPOSE_TIMEOUT", 1)

    def call():
        result = compose.down("task_7")
        return result["ran"], result["ok"], "timed out after 1 seconds" in result["detail"]

    # Not torn down: the caller records it so, and the next prune tries again.
    return record, call, (False, False, True)


def _hook(tmp_path, monkeypatch):
    from middle_manager.worktree import provision

    record = tmp_path / "hook.pid"
    hook = f"echo \"$$ $(ps -o pgid= -p $$ | tr -d ' ')\" >> {record}\n"
    hook += _LEAVES_A_CHILD.format(record=record)
    monkeypatch.setenv(provision.TIMEOUT_ENV, "1")

    def call():
        result = provision.run_hook(hook, str(tmp_path))
        return result["ran"], result["detail"]

    return record, call, (False, "provision hook timed out after 1s")


def _treehouse_status(tmp_path, monkeypatch):
    from middle_manager import health

    tool = tmp_path / "treehouse"
    record = _tool_that_leaves_a_child(tool)
    monkeypatch.setattr(health, "companion_bin", lambda _name: str(tool))
    monkeypatch.setattr(health, "TREEHOUSE_STATUS_SECONDS", 1)
    return record, lambda: health._run_treehouse_status(str(tmp_path)), (127, "")


def _npm(tmp_path, monkeypatch):
    from middle_manager.setup import provision

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = _tool_that_leaves_a_child(bin_dir / "npm")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(provision, "NPM_INSTALL_SECONDS", 1)

    def call():
        with pytest.raises(provision.ProvisionError) as cut:
            provision._npm_install("acme-tool", "1.0.0", tmp_path / "prefix")
        return str(cut.value)

    package, version = "acme-tool", "1.0.0"
    said = f"npm install {package}@{version} did not finish within 1 seconds"
    return record, call, said


def _du(tmp_path, monkeypatch):
    from middle_manager.worktree import reclaim

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = _tool_that_leaves_a_child(bin_dir / "du")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(reclaim, "DU_SECONDS", 1)
    return record, lambda: reclaim.directory_size(str(tmp_path)), None


@pytest.mark.integration
@pytest.mark.parametrize(
    "wrapper",
    [
        _gh,
        functools.partial(_twg, doctor=False),
        functools.partial(_twg, doctor=True),
        _forge_cli,
        _compose,
        _hook,
        _treehouse_status,
        _npm,
        _du,
    ],
    ids=[
        "watch._run_gh",
        "forge.run_twg",
        "forge.doctor_status",
        "stacks._run_forge",
        "compose._run",
        "provision hook",
        "health._run_treehouse_status",
        "setup npm install",
        "reclaim du",
    ],
)
def test_a_tool_cut_at_its_limit_leaves_no_child_running(
    wrapper, tmp_path, monkeypatch, cleanup_pids
):
    """At a 1 s limit each call returns within the limit and the grace, with the answer
    it gave before for a cut, and the child its tool started is gone with it."""
    record, call, cut_answer = wrapper(tmp_path, monkeypatch)
    cleanup_pids.append(record)
    start = time.monotonic()
    answer = call()
    took = time.monotonic() - start
    assert answer == cut_answer
    assert took < 1 + process_group.TERM_GRACE_SECONDS, f"held the caller {took:.1f} s"
    recorded = _recorded(record)
    assert len(recorded) == 2, "the tool and its child"
    _gone(recorded)


@pytest.mark.integration
def test_ctrl_c_during_mm_setups_npm_install_stops_npm_and_its_child(
    tmp_path, monkeypatch, cleanup_pids
):
    """In a session of its own npm no longer gets the terminal's Ctrl-C; the interrupted
    wait stops its whole group, then the interrupt goes on to the person."""
    import threading

    from middle_manager.setup import provision

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = _tool_that_leaves_a_child(bin_dir / "npm")
    cleanup_pids.append(record)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def press_ctrl_c():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            not record.exists() or len(record.read_text().split()) < 4
        ):
            time.sleep(0.05)
        # What the terminal's Ctrl-C does to mm: a signal whose handler raises
        # KeyboardInterrupt in the waiting thread (SIGUSR1 here, so no other handler
        # of the test process's SIGINT is in the way).
        os.kill(os.getpid(), signal.SIGUSR1)

    def ctrl_c(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGUSR1, ctrl_c)
    try:
        threading.Thread(target=press_ctrl_c, daemon=True).start()
        start = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            provision._npm_install("acme-tool", "1.0.0", tmp_path / "prefix")
        assert time.monotonic() - start < 10 + process_group.TERM_GRACE_SECONDS
    finally:
        signal.signal(signal.SIGUSR1, previous)
    _gone(_recorded(record))


# --------------------------------------------------------------------------- #
# The supervisor's stop: a command it ended, and one asked for after it
# --------------------------------------------------------------------------- #


def _hanging_fetch(tmp_path, monkeypatch) -> Path:
    """A ``git`` first on PATH whose fetch records its pid and hangs; the rest is real git."""
    real = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
    bin_dir = tmp_path / "gitbin"
    bin_dir.mkdir()
    record = tmp_path / "fetch.pid"
    script = bin_dir / "git"
    script.write_text(
        f'#!/bin/sh\n[ "$1" = "fetch" ] || exec "{real}" "$@"\n'
        f"echo \"$$ $(ps -o pgid= -p $$ | tr -d ' ')\" >> {record}\nexec sleep 30\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return record


def _stopped_while_running(record: Path, calls: dict) -> dict:
    """Run each of ``calls`` (name -> callable) in a thread until its fetch hangs, then
    stop every group as the supervisor's drain does; what each returned or raised."""
    import threading

    results: dict = {}

    def run(name, call):
        try:
            results[name] = call()
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            results[name] = exc

    threads = [threading.Thread(target=run, args=item) for item in calls.items()]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and (
        not record.exists() or len(record.read_text().split()) < 2 * len(calls)
    ):
        time.sleep(0.05)
    stopped = process_group.stop_running()
    for thread in threads:
        thread.join(timeout=10)
    assert len(stopped) == len(calls)
    return results


@pytest.mark.integration
def test_a_git_command_the_stop_ended_comes_back_from_the_door_as_a_cut(
    tmp_path, monkeypatch, cleanup_pids
):
    """Exit 124 and one line saying the supervisor stopped it, never a bare negative exit,
    whatever limit its caller gave; with ``check=True``, what a failed command raises."""
    record = _hanging_fetch(tmp_path, monkeypatch)
    cleanup_pids.append(record)
    repo = _repo(tmp_path / "repo")
    said = "git fetch was stopped by the supervisor's stop before it finished"
    results = _stopped_while_running(
        record,
        {
            "default": lambda: git_door.run(["fetch", "origin"], cwd=repo),
            "named": lambda: git_door.run(["fetch", "origin"], cwd=repo, timeout=120),
            "checked": lambda: git_door.run(["fetch", "origin"], cwd=repo, check=True),
        },
    )
    for name in ("default", "named"):
        assert results[name].returncode == git_door.CUT_EXIT, name
        assert results[name].stderr.strip() == said
    raised = results["checked"]
    assert isinstance(raised, subprocess.CalledProcessError)
    assert raised.returncode == git_door.CUT_EXIT and raised.stderr.strip() == said
    _gone(_recorded(record))


def test_after_the_last_sweep_nothing_starts_and_each_call_answers_as_a_cut(
    mm_home, tmp_path, monkeypatch
):
    from middle_manager import turn_end
    from middle_manager.supervisor.core import Supervisor

    repo = _repo(tmp_path / "repo")
    started: list[object] = []
    real = subprocess.Popen.__init__

    def counted(self, args, *a, **kw):
        started.append(args)
        real(self, args, *a, **kw)

    # The supervisor's stop ends with the last sweep, which closes the door.
    stopping = Supervisor()
    stopping.STOP_DRAIN_SECONDS = 0.0
    stopping.shutdown()
    assert process_group.closed()
    monkeypatch.setattr(subprocess.Popen, "__init__", counted)
    try:
        with pytest.raises(process_group.NotStarted) as cut:
            process_group.run(["true"], timeout=5)
        assert isinstance(cut.value, subprocess.TimeoutExpired)
        # The door's own limit: a cut, exit 124, saying why.
        proc = git_door.run(["status"], cwd=repo)
        assert proc.returncode == git_door.CUT_EXIT
        assert proc.stderr.strip() == "git status was not started: the supervisor has stopped"
        # A write, whose proof cannot run either: a cut, saying why, never a refusal.
        proc = git_door.run(["commit", "--allow-empty", "-qm", "x"], cwd=repo)
        assert proc.returncode == git_door.CUT_EXIT
        assert "git rev-parse was not started: the supervisor has stopped" in proc.stderr
        # A named limit raises as a cut does.
        with pytest.raises(subprocess.TimeoutExpired):
            git_door.run(["status"], cwd=repo, timeout=30)
        # The turn's-end push answers as a cut push, not run.
        pushed = turn_end._run_push(str(repo), ["push", "origin", "HEAD:refs/heads/x"], 30)
        assert pushed == turn_end.PushCut(not_started=True)
        assert started == []
    finally:
        process_group.reopen()
    # A supervisor that starts opens it again.
    process_group.stop_running(last=True)
    Supervisor()
    assert not process_group.closed()
    assert process_group.run(["true"], timeout=5).returncode == 0


@pytest.mark.integration
def test_a_command_started_as_the_last_sweep_runs_is_stopped_at_once(tmp_path, cleanup_pids):
    """Started before the door closed and counted after it: never left running."""
    record = _stand_in(tmp_path / "late", "exec sleep 30")
    cleanup_pids.append(record)
    proc = subprocess.Popen(
        [str(tmp_path / "late")],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _recorded(record)
    process_group.stop_running(last=True)
    try:
        with (
            pytest.raises(process_group.NotStarted),
            process_group.tracked(proc, proc.args, tmp_path),
        ):
            raise AssertionError("never reached: the command started too late")
    finally:
        process_group.reopen()
    _gone(_recorded(record))


# --------------------------------------------------------------------------- #
# mm health names a stale lock
# --------------------------------------------------------------------------- #


@pytest.fixture
def registered(mm_home, source_repo, tmp_path):
    """A registered repository's base clone and a live linked worktree of it."""
    base = Path(repos.add_repo(source_repo).local_path)
    worktree = tmp_path / "task-wt"
    _git(base, "worktree", "add", "-q", "-b", "task", str(worktree))
    return base, worktree, base / ".git" / "worktrees" / worktree.name


def _aged(path: Path, seconds: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    then = time.time() - seconds
    os.utime(path, (then, then))
    return path


def test_health_names_an_hour_old_index_lock_in_a_worktree(registered, monkeypatch):
    _base, _worktree, git_dir = registered
    lock = _aged(git_dir / "index.lock", 3600)
    monkeypatch.setattr(health, "git_folders_in_use", lambda: [])

    [entry] = health.stale_git_locks()

    assert entry["lock"] == str(lock) and entry["age_minutes"] == 60
    line = health.describe_stale_git_lock(entry)
    assert f"`rm {lock}`" in line
    assert "Check first that no git is running there" in line
    assert "nothing removes it unasked" in line
    assert lock.exists()


def test_health_names_ref_and_base_clone_locks_but_not_a_fresh_one(registered, monkeypatch):
    base, _worktree, git_dir = registered
    ref_lock = _aged(base / ".git" / "refs" / "heads" / "task.lock", 3600)
    _aged(base / ".git" / "shallow.lock", 60)  # fresh: a git may be about to finish
    _aged(git_dir / "index.lock", 60)
    monkeypatch.setattr(health, "git_folders_in_use", lambda: [])

    assert [e["lock"] for e in health.stale_git_locks()] == [str(ref_lock)]
    assert health.STALE_LOCK_MINUTES * 60 > 60


def test_health_leaves_a_lock_alone_while_git_runs_in_that_repository(registered, monkeypatch):
    _base, worktree, git_dir = registered
    _aged(git_dir / "index.lock", 3600)
    monkeypatch.setattr(health, "git_folders_in_use", lambda: [str(worktree / "src")])
    assert health.stale_git_locks() == []
    monkeypatch.setattr(health, "git_folders_in_use", lambda: None)
    [entry] = health.stale_git_locks()
    assert "could not read which git processes are running" in health.describe_stale_git_lock(entry)


def test_health_reads_the_process_list_only_when_an_old_lock_exists(registered, monkeypatch):
    """Files first: with no old lock, ``ps`` (and ``lsof`` on a Mac) are never run."""
    _base, _worktree, git_dir = registered
    asked: list[str] = []

    def listed():
        asked.append("ps")
        return []

    monkeypatch.setattr(health, "git_folders_in_use", listed)
    _aged(git_dir / "index.lock", 60)  # fresh: not old enough to name
    assert health.stale_git_locks() == []
    assert asked == []
    lock = _aged(git_dir / "index.lock", 3600)
    assert [e["lock"] for e in health.stale_git_locks()] == [str(lock)]
    assert asked == ["ps"]


def test_a_running_git_is_found_in_its_folder(tmp_path):
    repo = _repo(tmp_path / "busy")
    reader = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        found: list[str] | None = []
        while time.monotonic() < deadline:
            found = health.git_folders_in_use()
            if found is None or any(os.path.realpath(f) == os.path.realpath(repo) for f in found):
                break
            time.sleep(0.1)
    finally:
        reader.stdin.close()
        reader.wait(timeout=10)
    if found is None:
        pytest.skip("this machine cannot list processes' working folders")
    assert os.path.realpath(repo) in [os.path.realpath(f) for f in found]


def test_mm_health_prints_the_stale_lock(registered, monkeypatch, capsys):
    from middle_manager.cli import main

    _base, _worktree, git_dir = registered
    lock = _aged(git_dir / "index.lock", 3600)
    monkeypatch.setattr(health, "git_folders_in_use", lambda: [])
    main(["health"])
    assert f"`rm {lock}`" in capsys.readouterr().out


def _listed(monkeypatch, ps_out: str, *, lsof_out: str = "", ps_rc: int = 0):
    """``ps`` and ``lsof`` as health reads them, answered from fixed text."""
    real = subprocess.run

    def fake(argv, **kwargs):
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, ps_rc, ps_out, "")
        if os.path.basename(argv[0]) == "lsof":
            return subprocess.CompletedProcess(argv, 0, lsof_out, "")
        return real(argv, **kwargs)

    monkeypatch.setattr(health.subprocess, "run", fake)


def test_the_git_process_list_reads_proc_or_lsof_and_says_when_it_cannot(monkeypatch):
    ps = (
        "  11 /usr/bin/git status\n  12 git fsmonitor--daemon run\n"
        "  13 git-remote-https origin https://forge.example.com/acme/app\n  14 vim notes\n"
    )
    _listed(monkeypatch, ps, ps_rc=1)
    assert health.git_folders_in_use() is None
    _listed(monkeypatch, "  14 vim notes\n")
    assert health.git_folders_in_use() == []

    _listed(monkeypatch, ps, lsof_out="p11\nfcwd\nn/work/a\np13\nfcwd\nn/work/b\n")
    monkeypatch.setattr(health.os.path, "isdir", lambda p: p != "/proc/self")
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/sbin/lsof")
    assert health.git_folders_in_use() == ["/work/a", "/work/b"]
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert health.git_folders_in_use() is None

    monkeypatch.setattr(health.os.path, "isdir", lambda p: True)
    links = {"/proc/11/cwd": "/work/a"}

    def readlink(path):
        if path in links:
            return links[path]
        raise FileNotFoundError(path)  # it ended since ps listed it

    monkeypatch.setattr(health.os, "readlink", readlink)
    assert health.git_folders_in_use() == ["/work/a"]

    def unreadable(path):
        raise PermissionError(path)

    monkeypatch.setattr(health.os, "readlink", unreadable)
    assert health.git_folders_in_use() is None


def test_the_process_list_that_cannot_run_is_unknown(monkeypatch):
    def broken(argv, **_kwargs):
        raise OSError("no ps here")

    monkeypatch.setattr(health.subprocess, "run", broken)
    assert health.git_folders_in_use() is None


def test_a_lease_of_its_own_clone_is_scanned_and_a_gone_worktree_is_not(
    registered, tmp_path, monkeypatch
):
    from middle_manager.state import init_db, store

    base, worktree, git_dir = registered
    own = tmp_path / "own-clone"
    _git(tmp_path, "clone", "-q", str(base), str(own))
    lock = _aged(own / ".git" / "HEAD.lock", 3600)
    conn = init_db()
    repo_id = store.list_repos(conn)[0]["id"]
    for lease_id, path in (("l1", own), ("l2", tmp_path / "gone")):
        conn.execute(
            "INSERT INTO leases (id, repo_id, branch, worktree_path, created_at) "
            "VALUES (?, ?, 'task', ?, '2026-12-13T00:00:00+00:00')",
            (lease_id, repo_id, str(path)),
        )
    conn.commit()
    _aged(git_dir / "index.lock", 3600)
    (git_dir / "gitdir").write_text(str(tmp_path / "moved" / ".git") + "\n")
    monkeypatch.setattr(health, "git_folders_in_use", lambda: [])

    found = health.stale_git_locks(conn)

    assert [e["lock"] for e in found] == [str(lock)]
    assert found[0]["where"] == f"its worktree {own}"
