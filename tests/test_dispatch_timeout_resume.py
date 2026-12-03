"""A dispatch whose reply never comes still leaves a task that resumes whole.

On 2026-12-02 `mm dispatch` on a large sparse monorepo timed out while the
supervisor was leasing a worktree, and the supervisor never finished the
dispatch. The task row existed with no worktree, no base commit and no archived
brief (the CLI archived it only after a reply). `mm resume` rebuilt a worktree
and started a worker that had nothing but the title, and `mm review approve`
then crashed on the reviews table's NOT NULL base_sha.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections import namedtuple
from pathlib import Path

import pytest

from middle_manager import cli, repos, review
from middle_manager.providers.fake import FakeProvider
from middle_manager.state import init_db, store
from middle_manager.supervisor import core
from middle_manager.supervisor.core import Supervisor, SupervisorError
from middle_manager.worktree.lease import LeaseManager

BRIEF = "# Add the widget\n\n## Goals\n\nWrite the widget behind the flag.\n"


def _wait_for(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def _newest_task_id() -> int:
    return int(init_db().execute("SELECT MAX(id) AS id FROM tasks").fetchone()["id"])


@pytest.fixture
def launched(monkeypatch) -> list:
    """Every TaskSpec handed to a worker, in order."""
    specs: list = []

    class Recording(FakeProvider):
        def start(self, spec):
            specs.append(spec)
            return super().start(spec)

        def resume(self, spec):
            specs.append(spec)
            return super().resume(spec)

    monkeypatch.setattr(core, "_adapter_for", lambda _provider: Recording())
    return specs


def test_a_dispatch_that_died_while_leasing_resumes_with_its_brief_and_can_be_approved(
    mm_home, source_repo, monkeypatch, launched
) -> None:
    added = repos.add_repo(source_repo)
    real_acquire = LeaseManager.acquire
    calls = {"n": 0}

    def dies_the_first_time(self, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # The supervisor went away mid-lease: no LeaseError, no cleanup.
            raise RuntimeError("supervisor stopped while leasing")
        return real_acquire(self, **kwargs)

    monkeypatch.setattr(LeaseManager, "acquire", dies_the_first_time)
    with pytest.raises(RuntimeError):
        Supervisor().dispatch_task(
            repo=added.name, title="Add the widget", instructions=BRIEF, provider="fake"
        )
    task_id = _newest_task_id()
    row = store.get_task(init_db(), task_id)
    assert row["status"] == "requested"
    assert row["worktree_path"] is None and row["base_sha"] is None
    archived = mm_home / "briefs" / added.name / f"task-{task_id}.md"
    assert archived.read_text() == BRIEF  # archived before the lease, not after a reply

    resumed = Supervisor().resume_task(task_id)  # a fresh supervisor, as after a restart
    assert resumed["worktree_rebuilt"] is not None
    _wait_for(lambda: launched)
    spec = launched[-1]
    assert spec.resume_session_id is None
    assert "Write the widget behind the flag." in spec.instructions
    assert spec.memory_preamble  # the repo memory a dispatch would have given it
    assert spec.environment  # and the environment block
    _wait_for(lambda: _status(task_id) == "worker_done")

    after = store.get_task(init_db(), task_id)
    assert after["base_sha"]  # recorded when the worktree was leased
    review.record_review(task_id, "approved")
    stored = review.latest_review(task_id)
    assert stored["verdict"] == "approved"
    assert stored["base_sha"] == after["base_sha"]


def test_a_resume_while_the_lease_is_still_being_cut_is_refused(
    mm_home, source_repo, monkeypatch, launched
) -> None:
    added = repos.add_repo(source_repo)
    real_acquire = LeaseManager.acquire
    entered, go = threading.Event(), threading.Event()

    def slow(self, **kwargs):
        entered.set()
        assert go.wait(15)
        return real_acquire(self, **kwargs)

    monkeypatch.setattr(LeaseManager, "acquire", slow)
    supervisor = Supervisor()
    result: dict = {}
    worker = threading.Thread(
        target=lambda: result.update(
            supervisor.dispatch_task(
                repo=added.name, title="Add the widget", instructions=BRIEF, provider="fake"
            )
        )
    )
    worker.start()
    try:
        assert entered.wait(15)
        task_id = _newest_task_id()
        assert (mm_home / "briefs" / added.name / f"task-{task_id}.md").exists()
        with pytest.raises(SupervisorError, match="pending or live execution"):
            supervisor.resume_task(task_id)
    finally:
        go.set()
        worker.join(15)
    assert result["task_id"] == task_id
    assert result["brief_archived"].endswith(f"task-{task_id}.md")
    _wait_for(lambda: _status(task_id) == "worker_done")
    assert len(launched) == 1 and "Write the widget" in launched[0].instructions


def test_review_without_a_base_commit_says_so_instead_of_crashing(mm_home, source_repo) -> None:
    added = repos.add_repo(source_repo)
    conn = init_db()
    run_id = store.create_run(conn, "never leased")
    task_id = store.add_task(
        conn,
        run_id=run_id,
        title="never leased",
        repo_id=store.get_repo(conn, added.name)["id"],
        provider="fake",
    )
    with pytest.raises(review.ReviewError, match="no base commit on record"):
        review.record_review(task_id, "approved", head="0" * 40)


def test_cli_dispatch_says_what_a_timeout_means(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100e9, 20e9, 80e9))

    class SlowClient:
        def __init__(self, *a, **k):
            pass

        def dispatch_task(self, **kwargs):
            raise TimeoutError("timed out")

    import middle_manager.supervisor.client as client_mod

    monkeypatch.setattr(client_mod, "SupervisorClient", SlowClient)
    brief = Path(tmp_path, "brief.md")
    brief.write_text(BRIEF)
    rc = cli.main(["dispatch", "--repo", "papaya", "--brief", str(brief)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "did not answer in time" in err and "mm status" in err
