"""Shared fixtures for hermetic tests."""

from __future__ import annotations

import subprocess

import pytest

from middle_manager.providers import capability


@pytest.fixture(autouse=True)
def _not_a_worker_process(monkeypatch):
    """Run every test as the manager, even when the suite itself runs inside a worker.

    A worker's environment carries ``MM_WORKER=1`` and ``MM_TASK_ID``, and under them
    ``mm`` refuses every manager command. A worker running this suite (or a test that
    shells out to ``mm``) would inherit both, so manager commands would fail with
    exit 2. Tests that exercise the worker path set them explicitly.
    """
    from middle_manager import worker_process

    monkeypatch.delenv(worker_process.ENV, raising=False)
    monkeypatch.delenv(worker_process.TASK_ENV, raising=False)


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
    """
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
