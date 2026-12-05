"""The heartbeat says a standing fact once, and names a repository it cannot ask.

On 2026-12-05 the live heartbeat repeated every usage advisory on every tick (about
900 characters every five minutes, for tasks long finished), and asked the forge
every tick about a repository whose clone's origin is a path on this machine, then
said "the forge did not answer" for it: the wrong cause. An advisory is now said when
a task first crosses its ceiling and again only at the next whole multiple while a
worker runs; the rest are one count line at most once a day. A repository with no
forge is never asked; its cause and fix are said once, then at most once a day, and
`mm health` names it.
"""

from __future__ import annotations

import io
import subprocess

import pytest

from conftest import make_git_repo
from middle_manager import cli, health, watch
from middle_manager.config import MMConfig, save_config
from middle_manager.state import init_db, store

CEILING = 100


@pytest.fixture(autouse=True)
def no_real_forge(monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    conn = init_db()
    cfg = MMConfig()
    cfg.usage.input_ceiling_per_task = CEILING
    save_config(cfg)
    return conn


def _task(conn, title: str = "expensive") -> int:
    run_id = store.create_run(conn, "usage")
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, "closed")  # finished: nothing else holds the watch
    return task_id


def _use(conn, task_id: int, tokens: int) -> None:
    store.record_usage(
        conn,
        run_id=None,
        task_id=task_id,
        provider="codex",
        model="m",
        reasoning="low",
        input_tokens=tokens,
        output_tokens=1,
    )


def _paced(conn, pacing, said, now, *, running=()):
    """One heartbeat tick's snapshot, paced as the heartbeat paces it."""
    snap = watch.tick(conn, announce=False)
    snap["in_flight"] = [{"task_id": t} for t in running]
    watch._pace_usage(snap, pacing, said, now)
    return snap


def _named(snap) -> list[int]:
    return [item["task_id"] for item in snap["usage_advisories"]]


# --------------------------------------------------------------------------- #
# Usage advisories
# --------------------------------------------------------------------------- #


def test_an_advisory_is_said_when_a_task_crosses_its_ceiling_and_not_again(home) -> None:
    conn = home
    task = _task(conn)
    pacing, said = watch.UsagePacing(), {}
    assert _named(_paced(conn, pacing, said, 0.0)) == []
    _use(conn, task, CEILING + 1)  # crossed after the heartbeat started
    assert _named(_paced(conn, pacing, said, 300.0)) == [task]
    for n in range(2, 20):
        snap = _paced(conn, pacing, said, 300.0 * n)
        assert _named(snap) == [], "a task with no worker never repeats"
    assert "usage advisory" not in watch.render(snap)


def test_a_running_task_is_said_again_only_at_the_next_whole_multiple(home) -> None:
    conn = home
    task = _task(conn)
    pacing, said = watch.UsagePacing(), {}
    _use(conn, task, CEILING + 1)
    assert _named(_paced(conn, pacing, said, 0.0, running=[task])) == [task]
    _use(conn, task, CEILING // 2)  # 1.5x: same multiple
    assert _named(_paced(conn, pacing, said, 300.0, running=[task])) == []
    _use(conn, task, CEILING // 2)  # 2x
    assert _named(_paced(conn, pacing, said, 600.0, running=[task])) == [task]
    assert _named(_paced(conn, pacing, said, 900.0, running=[task])) == []
    _use(conn, task, CEILING)  # 3x, but the worker has finished
    assert _named(_paced(conn, pacing, said, 1200.0)) == [], "no worker, no repeat"


def test_tasks_over_their_ceiling_at_start_are_one_count_line_a_day(home) -> None:
    conn = home
    old = [_task(conn, f"old {n}") for n in range(3)]
    for task in old:
        _use(conn, task, CEILING * 5)
    pacing, said = watch.UsagePacing(), {}
    first = _paced(conn, pacing, said, 0.0)
    assert _named(first) == [], "an earlier heartbeat said them"
    line = watch.render(first)
    assert "usage: 3 tasks are over the input ceiling (`mm status` lists them)" in line
    assert first["idle"] is False, "the count line is due, so the tick speaks"
    for n in range(1, 10):
        later = _paced(conn, pacing, said, 3600.0 * n)
        assert later["usage_count"] == 0 and "usage:" not in watch.render(later)
    assert _paced(conn, pacing, said, 86400.0)["usage_count"] == 3, "again after a day"


def test_a_running_task_over_its_ceiling_at_start_is_named(home) -> None:
    conn = home
    task = _task(conn)
    _use(conn, task, CEILING * 2)
    snap = _paced(conn, watch.UsagePacing(), {}, 0.0, running=[task])
    assert _named(snap) == [task]
    assert snap["usage_count"] == 0


def test_the_heartbeat_says_an_old_advisory_once_and_goes_quiet(home) -> None:
    conn = home
    _use(conn, _task(conn), CEILING * 3)
    out = io.StringIO()
    naps: list[float] = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) > 10:
            raise AssertionError("the advisory kept the watch talking")

    watch.run(interval=300, out=out, sleep=sleep, exit_when_idle=True)
    lines = out.getvalue().splitlines()
    assert sum("1 task is over the input ceiling" in line for line in lines) == 1
    assert not any("usage advisory" in line for line in lines)
    assert lines[-1].endswith("watch exiting (--exit-when-idle)")


def test_a_look_still_says_every_advisory(home) -> None:
    conn = home
    tasks = [_task(conn, f"t {n}") for n in range(2)]
    for task in tasks:
        _use(conn, task, CEILING * 2)
    out = io.StringIO()
    assert watch.run(interval=1, once=True, out=out, sleep=lambda s: None) == 0
    assert out.getvalue().count("usage advisory") == 2


def test_mm_status_and_health_list_every_advisory(home, capsys) -> None:
    conn = home
    tasks = [_task(conn, f"t {n}") for n in range(2)]
    for task in tasks:
        _use(conn, task, CEILING * 2)
    cli.main(["status"])
    assert capsys.readouterr().out.count("usage advisory") == 2
    cli.main(["health"])
    assert capsys.readouterr().out.count("usage advisory") == 2


# --------------------------------------------------------------------------- #
# A repository with no forge to ask
# --------------------------------------------------------------------------- #


def _forgeless(conn, tmp_path) -> int:
    """A registration from before forge URLs: no forge URL, origin a local path."""
    checkout = make_git_repo(tmp_path / "checkout")
    clone = tmp_path / "clones" / "widgets"
    subprocess.run(["git", "clone", "-q", checkout, str(clone)], check=True, capture_output=True)
    return store.add_repo(
        conn,
        name="widgets",
        origin=checkout,
        local_path=str(clone),
        default_branch="main",
        base_sha=None,
    )


def _delivered(conn, tmp_path, branch: str, repo_id: int) -> int:
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title=f"work on {branch}", repo_id=repo_id)
    worktree = tmp_path / "wt" / branch.replace("/", "-")
    worktree.mkdir(parents=True)
    store.update_task_fields(conn, task_id, branch=branch, worktree_path=str(worktree))
    store.set_task_status(conn, task_id, "delivered")
    return task_id


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


NO_FORGE = (
    "widgets: origin is a local path, its pull requests cannot be read; register it from "
    "its forge URL (`mm repo add https://github.com/<owner>/<repo> --name <new name>`)"
)


def test_a_repository_with_no_forge_is_never_asked_and_said_once_a_day(
    home, tmp_path, monkeypatch
) -> None:
    conn = home
    repo = _forgeless(conn, tmp_path)
    _delivered(conn, tmp_path, "feature/w-1", repo)
    _delivered(conn, tmp_path, "feature/w-2", repo)
    calls: list[list[str]] = []
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (calls.append(args), (1, ""))[1])
    clock = Clock()
    looks = watch.ForgeLooks(recheck=0.0, clock=clock)

    first = watch.tick(conn, looks=looks)
    assert calls == [], "a repository with no forge is never asked"
    assert first["forge"] == [NO_FORGE]
    assert "did not answer" not in watch.render(first)
    for _ in range(20):
        clock.now += 300
        assert watch.tick(conn, looks=looks)["forge"] == []
    clock.now = 1000.0 + 86400
    assert watch.tick(conn, looks=looks)["forge"] == [NO_FORGE], "again after a day"
    assert calls == []


def test_a_look_names_a_repository_with_no_forge_each_time(home, tmp_path) -> None:
    conn = home
    _delivered(conn, tmp_path, "feature/w-1", _forgeless(conn, tmp_path))
    for _ in range(2):
        assert watch.tick(conn, announce=False)["forge"] == [NO_FORGE]


def test_a_failed_call_for_a_real_forge_still_says_it_did_not_answer(
    home, tmp_path, monkeypatch
) -> None:
    conn = home
    clone = tmp_path / "clones" / "gadgets"
    clone.mkdir(parents=True)
    repo = store.add_repo(
        conn,
        name="gadgets",
        origin="https://example.com/acme/gadgets.git",
        local_path=str(clone),
        default_branch="main",
        base_sha=None,
        forge_url="https://example.com/acme/gadgets",
    )
    _delivered(conn, tmp_path, "feature/g-1", repo)
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (1, ""))
    news = watch.tick(conn, announce=False)["forge"]
    assert len(news) == 1 and "the forge did not answer for gadgets" in news[0]


def test_health_names_a_repository_with_no_forge(home, tmp_path, capsys) -> None:
    conn = home
    _forgeless(conn, tmp_path)
    assert health.repos_without_forge(conn) == [
        {"name": "widgets", "origin": str(tmp_path / "checkout")}
    ]
    cli.main(["health"])
    assert f"forge: {NO_FORGE}" in capsys.readouterr().out
