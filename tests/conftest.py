"""Shared fixtures for hermetic tests."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from middle_manager.providers import capability

# --------------------------------------------------------------------------- #
# Git safety: no test writes to a repository outside its own temp folders.
#
# On 2026-12-04 a run whose basetemp sat inside the Middle Manager checkout
# released a lease whose worktree had lost its .git; git walked up into the
# checkout and committed the user's uncommitted edit onto its main. Three guards
# keep that from happening again: a git ceiling at the session's basetemp, a
# check of the checkouts the suite runs in before and after the run, and a check
# that every git write the runtime starts goes through ``git_door``.
# --------------------------------------------------------------------------- #

_SRC = Path(__file__).resolve().parents[1] / "src" / "middle_manager"

#: Runtime modules allowed to start git without the door, and why: none.
GIT_DOOR_EXEMPT: dict[Path, str] = {}


def _ceiling_with(path: str, existing: str | None) -> str:
    entries = [path, *(e for e in (existing or "").split(os.pathsep) if e and e != path)]
    return os.pathsep.join(entries)


def ceiling_roots(basetemp: str, *, worker: bool, tempdir: str, checkout: str) -> list[str]:
    """Where git's search for a repository stops, for one test process.

    The process's own basetemp; under xdist also the run's basetemp, the parent
    of every worker's own (``popen-gwN``); and the temp folder ``tempfile``
    hands out (a test's ``mkdtemp``), unless that folder holds the checkout.
    """
    roots = [basetemp]
    if worker:
        roots.append(os.path.dirname(basetemp))
    if not (checkout + os.sep).startswith(tempdir + os.sep):
        roots.append(tempdir)
    return list(dict.fromkeys(roots))


@pytest.fixture(scope="session", autouse=True)
def _git_ceiling_at_basetemp(tmp_path_factory, request):
    """Every git command a test runs stops at the session's temp folders.

    A temp folder with no ``.git`` is then "not a git repository", wherever the
    basetemp sits (inside a checkout included), instead of the checkout above it.
    Session scope runs once per xdist worker: this writes only the worker's own
    environment, never a path two workers share.
    """
    import tempfile

    basetemp = os.path.realpath(tmp_path_factory.getbasetemp())
    roots = ceiling_roots(
        basetemp,
        worker=hasattr(request.config, "workerinput"),
        tempdir=os.path.realpath(tempfile.gettempdir()),
        checkout=os.path.realpath(request.config.rootpath),
    )
    before = os.environ.get("GIT_CEILING_DIRECTORIES")
    ceiling = before
    for root in reversed(roots):
        ceiling = _ceiling_with(root, ceiling)
    os.environ["GIT_CEILING_DIRECTORIES"] = ceiling
    yield ceiling
    if before is None:
        os.environ.pop("GIT_CEILING_DIRECTORIES", None)
    else:
        os.environ["GIT_CEILING_DIRECTORIES"] = before


@pytest.fixture(autouse=True)
def _git_ceiling(_git_ceiling_at_basetemp, monkeypatch):
    """The session ceiling, put back for each test in case an earlier one cleared it."""
    ceiling = os.environ.get("GIT_CEILING_DIRECTORIES")
    for root in reversed(_git_ceiling_at_basetemp.split(os.pathsep)):
        ceiling = _ceiling_with(root, ceiling)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", ceiling)


def _guard_git(path: str, *args: str) -> str | None:
    """A read of a checkout outside the suite's temp folders: no ceiling, no index refresh."""
    env = {k: v for k, v in os.environ.items() if k != "GIT_CEILING_DIRECTORIES"}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    proc = subprocess.run(
        ["git", *args], cwd=path, capture_output=True, text=True, check=False, env=env
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def guarded_checkouts(root: str) -> list[str]:
    """The work tree the suite runs in and the primary checkout that owns it."""
    top = _guard_git(root, "rev-parse", "--show-toplevel")
    if not top:
        return []
    found = [os.path.realpath(top)]
    common = _guard_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and Path(common).name == ".git":
        primary = os.path.realpath(Path(common).parent)
        if primary not in found:
            found.append(primary)
    return found


def checkout_state(path: str, temp_roots: tuple[str, ...] = ()) -> dict[str, str | None]:
    """HEAD, branch and ``git status --porcelain`` of one checkout.

    ``temp_roots`` are the run's own temp folders; one that sits inside the
    checkout (a run told to keep its temp files there) is left out of the status.
    """
    real = os.path.realpath(path)
    excluded = [
        f":(exclude){os.path.relpath(root, real)}"
        for root in (os.path.realpath(r) for r in temp_roots)
        if root.startswith(real + os.sep)
    ]
    return {
        "HEAD": _guard_git(path, "rev-parse", "HEAD"),
        "branch": _guard_git(path, "symbolic-ref", "-q", "--short", "HEAD") or "(detached)",
        "status": _guard_git(path, "status", "--porcelain", "--", ".", *excluded),
    }


def _temp_roots(config) -> tuple[str, ...]:
    import tempfile

    roots = [tempfile.gettempdir()]
    if config.option.basetemp:
        roots.append(str(config.option.basetemp))
    return tuple(roots)


def _drop_git_env() -> list[str]:
    """Remove git's own repository variables from this process's environment.

    git sets ``GIT_INDEX_FILE`` (and, in a linked worktree, ``GIT_DIR``) for its
    hooks, so a run started from a hook has them, and with them every git a test
    starts lands in the repository they name, past any ceiling.
    """
    from middle_manager.git_door import GIT_LOCAL_ENV

    found = sorted(name for name in GIT_LOCAL_ENV if name in os.environ)
    for name in found:
        os.environ.pop(name, None)
    # Set again: Middle Manager reads objects as they are, never through a replace
    # ref (`middle_manager/__init__.py`), and so does every git a test starts.
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    return found


# Once, as the session starts: before any test, fixture or guard runs git.
_drop_git_env()


def restore_default_sigint() -> None:
    """Put SIGINT back to Python's own handler when the run was started with it ignored.

    A shell starts a background job (`( ... ) &` from a non-interactive shell) with
    SIGINT ignored, and every process the run starts inherits that: a test's stand-in
    worker then never stops on the supervisor's interrupt, and the test fails on how
    the run was launched rather than on the code. Each process of the run imports
    this file (the run's own and every xdist worker), so each puts it back here.
    """
    import signal

    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)


restore_default_sigint()


def _is_xdist_worker(config) -> bool:
    return hasattr(config, "workerinput")


def pytest_sessionstart(session):
    _drop_git_env()
    if _is_xdist_worker(session.config):
        # The run's process (the xdist controller) checks the checkouts before the
        # first worker starts and after the last one has stopped, so a change any
        # worker makes fails the run there, with the line shown; a worker has no
        # terminal to show it on.
        return
    # What already runs beside the run as it starts is not the suite's (on macOS,
    # `caffeinate -i pytest` leaves a watcher child under the pytest process).
    session.config._mm_already_running = set(_processes())
    root = str(session.config.rootpath)
    temps = _temp_roots(session.config)
    session.config._mm_checkouts = {p: checkout_state(p, temps) for p in guarded_checkouts(root)}


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if _is_xdist_worker(session.config):
        return
    _fail_the_run(session, _changed_checkouts(session) + _survivors(session))


def _fail_the_run(session, lines: list[str]) -> None:
    if not lines:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for line in lines:
        if reporter is not None:
            reporter.write_line(line, red=True, bold=True)
        else:
            print(line, file=sys.stderr)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _changed_checkouts(session) -> list[str]:
    before = getattr(session.config, "_mm_checkouts", None) or {}
    temps = _temp_roots(session.config)
    changed = []
    for path, was in before.items():
        now = checkout_state(path, temps)
        for key in ("HEAD", "branch", "status"):
            if now[key] != was[key]:
                changed.append(f"{path}: {key} was {was[key]!r}, is now {now[key]!r}")
    if not changed:
        return []
    return ["THE TEST RUN CHANGED A CHECKOUT OUTSIDE ITS TEMP FOLDERS:", *changed]


# --------------------------------------------------------------------------- #
# No process of the suite outlives the run.
#
# Under xdist a daemon one test leaves running takes time from every other
# worker. As the run ends (after the last worker has stopped) any process still
# working in the run's temp folders, or still a child of the run, fails the run;
# the folder it works in names the test that left it. It is then killed.
# --------------------------------------------------------------------------- #

#: How long a process that is already on its way out gets to finish.
SURVIVOR_GRACE_SECONDS = 10.0


_PS = ["ps", "-A", "-o", "pid=,ppid=,stat=,command="]


def _processes() -> dict[int, tuple[int, str]]:
    """Every live process but this listing itself: pid -> (parent pid, command).

    A zombie (exited, not yet reaped) runs nothing and is left out.
    """
    proc = subprocess.run(_PS, capture_output=True, text=True, check=False)
    found = {}
    for line in proc.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        command = parts[3] if len(parts) > 3 else ""
        if parts[2].startswith("Z") or command == " ".join(_PS):
            continue
        found[int(parts[0])] = (int(parts[1]), command)
    return found


def _working_dirs() -> dict[int, str]:
    """This user's processes: pid -> working directory (empty when lsof is missing)."""
    try:
        proc = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-u", str(os.getuid()), "-Fpn"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    found, pid = {}, None
    for line in proc.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            found[pid] = os.path.realpath(line[1:])
    return found


def suite_processes(root: str, me: int, already: set[int] = frozenset()) -> dict[int, str]:
    """Processes of this run still alive: pid -> where they are and what they run.

    A descendant of this process, or any process working under ``root`` (the
    run's basetemp: every worker's and every test's temp folder is in it), that
    was not already running (``already``) when the run started.
    """
    table = _processes()
    cwds = _working_dirs()
    found = {}
    for pid, (_ppid, command) in table.items():
        if pid == me or pid in already:
            continue
        ancestor, seen = table.get(pid, (0, ""))[0], set()
        while ancestor and ancestor != me and ancestor not in seen:
            seen.add(ancestor)
            ancestor = table.get(ancestor, (0, ""))[0]
        cwd = cwds.get(pid, "")
        if ancestor == me or cwd == root or cwd.startswith(root + os.sep):
            where = os.path.relpath(cwd, root) if cwd.startswith(root) else cwd or "?"
            found[pid] = f"pid {pid} in {where}: {command[:160]}"
    return found


def _survivors(session) -> list[str]:
    import time

    factory = getattr(session.config, "_tmp_path_factory", None)
    if factory is None:
        return []
    root = os.path.realpath(factory.getbasetemp())
    already = getattr(session.config, "_mm_already_running", set())
    deadline = time.monotonic() + SURVIVOR_GRACE_SECONDS
    left = suite_processes(root, os.getpid(), already)
    while left and time.monotonic() < deadline:
        time.sleep(0.2)
        left = suite_processes(root, os.getpid(), already)
    if not left:
        return []
    import signal

    for pid in left:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return [
        "THE TEST RUN LEFT PROCESSES RUNNING (each folder names the test that left it;"
        " they are now killed):",
        *left.values(),
    ]


_REAL_POPEN_INIT = subprocess.Popen.__init__
_DOOR_VIOLATIONS: list[str] = []


def git_write_outside_door(argv, frame) -> str | None:
    """Where a git write was started outside ``git_door``, or None when it was not one.

    A git process whose command writes (``git_door.write_kind``), started from
    runtime code under ``src/middle_manager`` without passing through
    ``git_door``, is the bypass a new write site would make. Tests and the git
    the tests themselves run to build fixtures are not runtime code.
    """
    from middle_manager import git_door

    if isinstance(argv, (str, bytes)) or not argv:
        return None
    argv = [os.fspath(a) if not isinstance(a, str) else a for a in argv]
    if os.path.basename(argv[0]) != "git":
        return None
    kind = git_door.write_kind(argv[1:])
    if kind is None:
        return None
    # The code that asked for the process is the first frame outside the standard
    # library and ``process_group`` (a runner, like ``subprocess``): the door,
    # runtime code, or a test (a test's own fake included).
    from middle_manager import process_group

    stdlib = os.path.dirname(os.path.realpath(subprocess.__file__))
    runner = os.path.realpath(process_group.__file__)
    while frame is not None:
        name = os.path.realpath(frame.f_code.co_filename)
        if os.path.dirname(name) != stdlib and name != runner:
            break
        frame = frame.f_back
    if frame is None or name == os.path.realpath(git_door.__file__):
        return None
    if not name.startswith(str(_SRC) + os.sep) or Path(name) in GIT_DOOR_EXEMPT:
        return None
    return f"git {kind} started at {name}:{frame.f_lineno} without git_door"


def _popen_through_the_door(self, args, *a, **kw):
    where = git_write_outside_door(args, sys._getframe(1))
    if where is not None:
        _DOOR_VIOLATIONS.append(where)
        self._child_created = False  # nothing was started; keeps Popen.__del__ quiet
        raise AssertionError(where)
    if kw.get("env") is not None and _starts_git(args):
        # The suite's network limit, written into a git's own environment however
        # it was built (see `_no_network_from_git`).
        kw["env"] = {**kw["env"], **LOCAL_ONLY}
    _REAL_POPEN_INIT(self, args, *a, **kw)


@pytest.fixture(autouse=True)
def _git_writes_go_through_the_door(monkeypatch):
    """Fail any test in which runtime code starts a git write without ``git_door``."""
    del _DOOR_VIOLATIONS[:]
    monkeypatch.setattr(subprocess.Popen, "__init__", _popen_through_the_door)
    yield
    found = list(_DOOR_VIOLATIONS)
    del _DOOR_VIOLATIONS[:]
    assert not found, "git writes outside git_door:\n" + "\n".join(found)


@pytest.fixture(autouse=True)
def _not_a_worker_process(monkeypatch):
    """Run every test as the manager, even when the suite itself runs inside a worker.

    A worker's environment carries ``MM_WORKER=1`` and ``MM_TASK_ID``, and under them
    ``mm`` refuses every manager command. A worker running this suite (or a test that
    shells out to ``mm``) would inherit both, so manager commands would fail with
    exit 2. Tests that exercise the worker path set them explicitly.

    Every variable ``worker_env`` sets that makes a process a worker goes
    (:data:`middle_manager.supervisor.runner.WORKER_ENV_KEYS`), ``GIT_CONFIG_GLOBAL``
    among them: under a worker's file every push the suite's own supervisor and
    fixtures make to a local forge is refused. ``MM_HOME`` is set again per test
    below. What else ``worker_env`` sets stays: ``bin/`` first on ``PATH``, a
    writable ``UV_CACHE_DIR``, and a git ceiling, none of which acts as a worker.
    """
    from middle_manager.supervisor.runner import WORKER_ENV_KEYS

    for key in WORKER_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_network_from_git(monkeypatch):
    """No test opens a network connection through git, even with a guard under test broken.

    git refuses every transport but a local path and the worker push helper's (a
    local script that exits 1), and ssh is ``false``: a push the worker guard
    should have refused fails on its own instead of looking up a host.

    Set in this process's environment, which every git started with no ``env`` of
    its own inherits, and written into the ``env`` of every git this process starts
    with one, however that environment was built (from nothing included), by the
    same ``Popen`` hook that keeps git writes in the door: a wall, not inheritance.
    A worker the suite's supervisor launches gets them through ``worker_env``,
    which keeps the environment it is given.
    """
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", LOCAL_ONLY["GIT_ALLOW_PROTOCOL"])
    monkeypatch.setenv("GIT_SSH_COMMAND", LOCAL_ONLY["GIT_SSH_COMMAND"])
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", LOCAL_ONLY["GIT_TERMINAL_PROMPT"])


#: What `_no_network_from_git` puts in every git's environment.
LOCAL_ONLY = {
    "GIT_ALLOW_PROTOCOL": "file:mm-worker-push-refused",
    "GIT_SSH_COMMAND": "false",
    "GIT_TERMINAL_PROMPT": "0",
}


def _starts_git(args) -> bool:
    first = args.split()[0] if isinstance(args, str) and args.split() else None
    if isinstance(args, list | tuple) and args:
        first = args[0]
    return first is not None and os.path.basename(os.fspath(first)) == "git"


class Gates:
    """Fake workers that hold their turn open until the test releases them.

    ``gates.hold(name)`` is the instruction; ``gates.release(name)`` ends the
    turn. A test that needs a worker live at a given moment (while a steer is
    queued, while a slot is contested) used a fixed ``HOLD:<seconds>``, a guess
    at how long that moment takes that ran out under load. A gate ends the turn
    when the test says so; every gate is released at teardown.
    """

    def __init__(self, root) -> None:
        self.root = root
        self.names: set[str] = set()

    def hold(self, name: str) -> str:
        self.names.add(name)
        return f"UNTIL:{self.root / name}"

    def release(self, name: str) -> None:
        (self.root / name).touch()


@pytest.fixture
def gates(tmp_path):
    root = tmp_path / "gates"
    root.mkdir()
    made = Gates(root)
    yield made
    for name in made.names:
        made.release(name)


@pytest.fixture(autouse=True)
def _no_supervisor_outlives_its_test(monkeypatch):
    """Stop every supervisor a test made before the next test's state exists.

    A supervisor finds its database through ``MM_HOME`` each time it looks. One
    a test left running (a worker still holding, a turn still being recorded)
    went on working after the next test pointed ``MM_HOME`` somewhere else, and
    acted on that test's tasks: it resumed the next test's task 1 and recorded
    "task 1 already has a live execution" there (to-do 915). Each supervisor is
    shut down with no drain while this test's ``MM_HOME`` is still set; the
    stopping flag keeps the end of any turn from starting another worker.

    A shutdown's last sweep closes ``process_group`` for the rest of its process,
    which in production then exits. The next test runs in this one, so it is
    opened again, as a supervisor that starts opens it.
    """
    from middle_manager import process_group
    from middle_manager.supervisor.core import Supervisor

    made: list[Supervisor] = []
    real_init = Supervisor.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(Supervisor, "__init__", init)
    yield
    for supervisor in made:
        supervisor.STOP_DRAIN_SECONDS = 0.0
        supervisor.shutdown()
    process_group.reopen()


@pytest.fixture(autouse=True)
def _force_git_lease_backend(monkeypatch):
    """Keep the hermetic suite on the git lease backend.

    The treehouse binary may be installed on the dev machine; without this, the
    supervisor's auto-selected backend would mutate the global ~/.treehouse pool.
    The opt-in live test constructs ``LeaseManager(backend="treehouse")``
    explicitly, which overrides this env.
    """
    monkeypatch.setenv("MM_LEASE_BACKEND", "git")


@pytest.fixture(autouse=True)
def _fixture_repos_are_their_own_forge(request, monkeypatch):
    """A hermetic fixture repo's forge is the local source repo it was cloned from.

    ``mm repo add`` refuses a path with no forge remote, because a repo with
    nowhere to open a pull request is a delivery that strands. Temp git repos on
    disk have no origin at all, so every test that registers one would have to
    invent a GitHub URL — and then delivery would try to push to github.com. So
    the fixtures register the source path as their own forge: no second remote is
    created, and push/PR resolution stays local and offline.

    Tests of the registration rule itself carry ``@pytest.mark.strict_forge`` and
    get the real function.
    """
    if "strict_forge" in request.keywords:
        return
    from middle_manager import repos

    real = repos.add_repo

    def add_repo(url_or_path, name=None, forge_url=None, **kwargs):
        return real(url_or_path, name=name, forge_url=forge_url or url_or_path, **kwargs)

    monkeypatch.setattr(repos, "add_repo", add_repo)


@pytest.fixture(autouse=True)
def _forge_default_branch_stays_offline(monkeypatch):
    """Ask a local-path forge for its HEAD; never a real GitHub URL.

    ``repo add`` and ``repo sync`` read the default branch from the forge with
    ``git ls-remote``. The fixture repos are their own (local) forge, so that stays
    offline; a test that registers a GitHub URL would otherwise reach the network.
    """
    from middle_manager import repos

    real = repos.forge_default_branch

    def forge_default_branch(local_path, remote):
        if not repos.is_local_remote(repos.remote_url(local_path, remote)):
            return None
        return real(local_path, remote)

    monkeypatch.setattr(repos, "forge_default_branch", forge_default_branch)


@pytest.fixture(autouse=True)
def _installed_cli_matches_its_record(monkeypatch):
    """The developer's installed Claude/Codex CLI must not decide steering in tests.

    Steering and the heartbeat compare the installed CLI's version with the capability
    record, and a real CLI that has updated itself would make every hermetic steer
    checkpoint-only and every heartbeat name drift. Here the installed version is the
    recorded one, and each test starts with an empty version cache; drift tests patch
    ``capability.installed_version`` themselves.
    """
    from middle_manager.providers import capability

    monkeypatch.setattr(capability, "_read_installed_version", capability.recorded_version)
    monkeypatch.setattr(capability, "_version_cache", {})


@pytest.fixture(autouse=True)
def _no_real_gh_stack(monkeypatch):
    """The developer's installed ``gh stack`` must never run from the hermetic suite.

    Without this a stacked delivery or ``mm stack merge`` would link and merge real
    pull requests. Tests of the native path patch ``gh_stack._gh``/``gh_stack._run``.
    """
    from middle_manager import gh_stack

    monkeypatch.setattr(gh_stack, "_gh", lambda: None)


@pytest.fixture(autouse=True)
def _hermetic_dispatch_defaults_to_fake(request, monkeypatch):
    """A hermetic dispatch that names no provider means the fake one.

    In production an unnamed provider resolves to the configured worker ceiling
    (``config.default_worker_provider``) and is never ``fake`` — defaulting to
    ``fake`` is what pushed a stub branch to a live remote on 2026-09-04 (issue
    #49). The hermetic suite has no config and wants the deterministic local
    worker, so the default is substituted here, in the tests, rather than left as
    a fallback in the shipped code where a real dispatch could land on it.

    Tests of the resolution rule itself carry ``@pytest.mark.real_provider_default``
    and see the real function.
    """
    if "real_provider_default" in request.keywords:
        return
    from middle_manager import config

    monkeypatch.setattr(config, "default_worker_provider", lambda: "fake")


@pytest.fixture(autouse=True)
def _isolated_treehouse_home(tmp_path, monkeypatch):
    """Keep the pool scan off the developer's real treehouse pool.

    ``mm worktree list`` walks the treehouse pool roots of every registered repo,
    and ``prune`` deletes what it finds there. A test registering a repo whose
    name happened to prefix a real pool directory would otherwise put the
    developer's own worktrees in range.
    """
    monkeypatch.setenv("MM_TREEHOUSE_HOME", str(tmp_path / "treehouse-home"))


@pytest.fixture(autouse=True)
def _isolated_claude_config(tmp_path, monkeypatch):
    """Keep `mm setup` and `mm doctor` off the developer's own Claude Code settings.

    Both read the user's status line from ``CLAUDE_CONFIG_DIR`` (``~/.claude`` when
    unset), and setup adds a line to the script it names. Setup writes hook and
    status line settings into the checkout (``MM_CHECKOUT``, else the folder this code
    runs from), so that is a scratch folder too: never this checkout's own files.
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("MM_CHECKOUT", str(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_capability_record(tmp_path, monkeypatch):
    """Keep the capability gate off the developer's machine-local probe record.

    ``.mm/provider-capabilities.json`` overrides the tracked matrix per provider,
    and ``MM_HOME`` falls back to the cwd — so on a developer machine that has run
    `make probe`, any test not requesting ``mm_home`` would read that real record
    and assert against whatever this laptop happens to prove. Point the override
    at an empty temp home so the hermetic suite sees only the tracked matrix.
    """
    monkeypatch.setenv("MM_HOME", str(tmp_path / "capability-home"))
    capability.clear_cache()
    yield
    capability.clear_cache()


@pytest.fixture(autouse=True)
def _no_command_center_in_test_homes(monkeypatch):
    """Every test home has the Command Center off, so no test supervisor binds its port.

    A test home has no config, so the app would take its defaults: on, on the
    fixed port a person's own Command Center uses. A supervisor started through
    the real CLI (`mm supervisor start`, which always asks for the app) would then
    take that port whenever the person's own Command Center is down. ``MM_APP=off``
    is inherited by every `mm` a test spawns. A test of the app opts in by deleting
    it and uses port 0, never a fixed port.
    """
    from middle_manager import config

    monkeypatch.setenv(config.APP_SWITCH_ENV, "off")


#: The longest Unix socket path macOS takes (``sun_path`` is 104 bytes, its NUL included).
SOCKET_PATH_LIMIT = 103


@pytest.fixture(autouse=True)
def _no_fixed_port_and_no_long_socket_path(monkeypatch):
    """No test binds a fixed TCP port, and no socket path is too long to bind.

    Tests run side by side in xdist workers: a fixed port (the Command Center's
    7717 above all, which a person's own app holds) collides with a neighbour or
    with the person. Port 0 lets the system choose. A worker's temp folder is
    deeper than a serial run's, so a socket made under it can pass the macOS
    limit; that fails here, by name, instead of as an obscure bind error.
    """
    import socket

    real_bind = socket.socket.bind

    def bind(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[1] != 0:
            raise AssertionError(f"a test bound the fixed port {address[1]}; bind port 0")
        if self.family == socket.AF_UNIX and isinstance(address, str | bytes):
            size = len(os.fsencode(address))
            assert size <= SOCKET_PATH_LIMIT, f"socket path of {size} bytes: {address!r}"
        return real_bind(self, address)

    monkeypatch.setattr(socket.socket, "bind", bind)


def kill_if_still(pid: int | None, started: str | None, sig=None, *, group: bool = False) -> bool:
    """Signal ``pid`` (its group, with ``group``) only while it is the process the test started.

    ``started`` is its start time, read with ``procs.process_started`` when the test
    learned the pid. A process that has exited may have its pid reused by another
    xdist worker's process; that one is never signalled. Returns whether it was.
    """
    import signal

    from middle_manager.supervisor import procs

    if not pid or not started or procs.process_started(pid) != started:
        return False
    with contextlib.suppress(ProcessLookupError, PermissionError):
        (os.killpg if group else os.kill)(pid, signal.SIGKILL if sig is None else sig)
        return True
    return False


@pytest.fixture
def mm_home(tmp_path, monkeypatch):
    """Point .mm state at an isolated temp dir for the test."""
    home = tmp_path / ".mm"
    monkeypatch.setenv("MM_HOME", str(home))
    return home


def approve_pinned(conn, task_id: int, head: str) -> None:
    """Record a pinned approval of ``head`` (`mm review approve --head`), as review does."""
    from middle_manager.state import store

    conn.execute(
        "INSERT INTO reviews (task_id, base_sha, head_sha, verdict, findings, note, created_at)"
        " VALUES (?, ?, ?, 'approved', '', '', '2026-12-04T00:00:00+00:00')",
        (task_id, "1" * 40, head),
    )
    conn.commit()
    store.append_event(
        conn,
        kind="reviewed",
        payload={"task_id": task_id, "verdict": "approved", "head_sha": head, "pinned": True},
        task_id=task_id,
    )


#: A ``gh pr checks --json bucket`` value as the check run GitHub's GraphQL reports.
_BUCKET_RUNS = {
    "pass": ("COMPLETED", "SUCCESS"),
    "fail": ("COMPLETED", "FAILURE"),
    "cancel": ("COMPLETED", "CANCELLED"),
    "skipping": ("COMPLETED", "SKIPPED"),
    "pending": ("IN_PROGRESS", None),
}


def pr_query_branches(args) -> list[str]:
    """The branches one heartbeat pull-request query (``gh api graphql``) asks about, in order."""
    found: list[tuple[int, str]] = []
    for flag, value in zip(args, args[1:], strict=False):
        name, _, branch = str(value).partition("=")
        if flag == "-f" and name[:1] == "b" and name[1:].isdigit():
            found.append((int(name[1:]), branch))
    return [branch for _i, branch in sorted(found)]


def graphql_prs(args, rows, checks=None) -> str:
    """Answer the heartbeat's one pull-request query per repository from canned rows.

    ``rows`` is what ``gh pr list --head B --json ...`` would return for each branch
    (a list for every branch, or a callable taking the branch), and ``checks`` the
    ``gh pr checks --json name,bucket`` rows of an open one. Returns the stdout of
    ``gh api graphql``, with the same fields under the same names, the checks as the
    head commit's status rollup.
    """
    runs = [
        {"__typename": "CheckRun", "name": c["name"], "status": status, "conclusion": conclusion}
        for c in checks or []
        for status, conclusion in [_BUCKET_RUNS[c["bucket"]]]
    ]
    rollup = {
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": runs}}}}]}
    }
    repository = {}
    for i, branch in enumerate(pr_query_branches(args)):
        found = rows(branch) if callable(rows) else rows
        repository[f"b{i}"] = {"nodes": [{**rollup, **row} for row in found or []]}
    return json.dumps(
        {
            "data": {
                "rateLimit": {"remaining": 4999, "resetAt": "2026-12-04T19:00:00Z"},
                "repository": repository,
            }
        }
    )


def make_git_repo(path) -> str:
    path.mkdir(parents=True, exist_ok=True)

    def run(*args: str) -> None:
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)

    run("init", "-q", "-b", "main")
    run("config", "user.name", "Tester")
    run("config", "user.email", "tester@example.com")
    (path / "README.md").write_text("# fixture\n")
    run("add", ".")
    run("commit", "-qm", "init")
    return str(path)


@pytest.fixture
def source_repo(tmp_path):
    return make_git_repo(tmp_path / "source")


@pytest.fixture(autouse=True)
def _delivery_report_gate_off_unless_strict(request, monkeypatch):
    """Most delivery tests are about pushing and opening the pull request, not the report.

    Delivery refuses without a final report bound to the approved head (see
    ``final_report.require_for_delivery``). Filing one in every delivery fixture
    would bury what those tests are about, so the gate is a no-op here; tests of
    the gate itself carry ``@pytest.mark.strict_report`` and get the real check.
    """
    if "strict_report" in request.keywords:
        return
    from middle_manager import final_report

    monkeypatch.setattr(final_report, "require_for_delivery", lambda task_id, head: None)


@pytest.fixture(autouse=True)
def _plenty_of_disk(monkeypatch):
    """Every launch passes the disk gate unless the test says how full the disk is.

    The gate reads the real volume, so on a host with less than the default
    5 GB free every hermetic dispatch was refused and the suite failed for a
    reason that had nothing to do with the code. Tests that exercise the gate
    patch ``shutil.disk_usage`` themselves, which replaces this.
    """
    import shutil
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage(1000e9, 500e9, 500e9))


def fake_delivery_push(monkeypatch, calls: list, *, stand_in: bool = False) -> None:
    """Record ``mm deliver``'s push in ``calls`` as ``["git", "push", remote, refspec]``.

    For delivery tests whose forge is faked. ``stand_in`` is for a worktree that is
    a stand-in folder, not a repository of its own: the proof that refuses such a
    folder is covered by tests/test_git_refusals_end_cleanly.py.
    """
    from types import SimpleNamespace

    from middle_manager import delivery

    def push(worktree, remote, refspec, **_kw):
        calls.append(["git", "push", remote, refspec])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(delivery, "_push", push)
    if stand_in:
        monkeypatch.setattr(delivery, "_prove_worktree", lambda task_id, worktree: None)
