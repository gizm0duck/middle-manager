"""The heartbeat says a standing fact once, and names a repository it cannot ask.

On 2026-12-05 the live heartbeat repeated every usage advisory on every tick (about
900 characters every five minutes, for tasks long finished), and asked the forge
every tick about a repository whose clone's only remote is a path on this machine,
then said "the forge did not answer" for it: the wrong cause.

Now each new whole multiple of an unfinished task's ceiling is named once, on the
first tick after its usage is recorded (usage is written as a turn ends); the rest
are one count line at most once a day. What has been said is kept beside the
heartbeat's cursor, so a restart neither repeats a naming nor loses one. A
repository none of whose remotes is off this machine is never asked; while a
delivered task waits on it, its cause, what it costs and the fix are said once, then
at most once a day, and `mm health` names it.
"""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from conftest import make_git_repo
from middle_manager import cli, health, repos, watch
from middle_manager.config import MMConfig, save_config
from middle_manager.state import init_db, store

CEILING = 100
DAY = 86400.0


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


def _task(conn, title: str = "expensive", status: str = "delivered") -> int:
    """A task over nothing yet; ``delivered`` with no branch is unfinished and owes no one."""
    run_id = store.create_run(conn, "usage")
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, status)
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


class Stop(Exception):
    pass


class FakeTime:
    """``watch``'s ``time`` with a monotonic clock the test moves."""

    def __init__(self) -> None:
        self.at = 50_000.0

    def monotonic(self) -> float:
        return self.at

    def __getattr__(self, name):
        import time

        return getattr(time, name)


def _heartbeat(monkeypatch, steps, *, interval: float = 300.0) -> list[str]:
    """The real heartbeat loop, one tick per step plus the first; what each tick printed.

    Each step runs between two ticks and may return the seconds that pass before the
    next one (the interval when it returns nothing).
    """
    clock = FakeTime()
    monkeypatch.setattr(watch, "time", clock)
    out = io.StringIO()
    ticks: list[str] = []
    todo = list(steps)
    seen = 0

    def sleep(_seconds: float) -> None:
        nonlocal seen
        text = out.getvalue()
        ticks.append(text[seen:])
        seen = len(text)
        if not todo:
            raise Stop
        passed = todo.pop(0)()
        clock.at += passed if passed else interval

    with pytest.raises(Stop):
        watch.run(interval=interval, out=out, sleep=sleep)
    return ticks


def nothing() -> None:
    return None


def _named(ticks: list[str], task_id: int) -> list[int]:
    return [tick.count(f"usage advisory: task {task_id} ") for tick in ticks]


# --------------------------------------------------------------------------- #
# Usage advisories
# --------------------------------------------------------------------------- #


def test_a_crossing_is_named_once_and_not_again(home, monkeypatch) -> None:
    conn = home
    task = _task(conn)
    ticks = _heartbeat(monkeypatch, [lambda: _use(conn, task, CEILING + 1)] + [nothing] * 8)
    assert _named(ticks, task) == [0, 1] + [0] * 8
    assert not any("over the input ceiling" in tick for tick in ticks), "nor counted"


def test_a_multiple_crossed_during_a_turn_is_named_when_the_turn_ends(home, monkeypatch) -> None:
    """Usage is written as a turn ends, and the task leaves `in_progress` at once."""
    conn = home
    task = _task(conn, status="in_progress")
    _use(conn, task, CEILING + 1)

    def turn_ends() -> None:
        _use(conn, task, CEILING // 2)  # 1.5x: no new multiple
        store.set_task_status(conn, task, "worker_done")

    def next_turn_ends() -> None:
        _use(conn, task, CEILING * 2)  # 3.5x
        store.set_task_status(conn, task, "worker_done")

    ticks = _heartbeat(monkeypatch, [nothing, turn_ends, nothing, next_turn_ends, nothing])
    assert _named(ticks, task) == [1, 0, 0, 0, 1, 0]


def test_the_tick_after_a_naming_does_not_count_that_task(home, monkeypatch) -> None:
    conn = home
    task = _task(conn)
    ticks = _heartbeat(monkeypatch, [lambda: _use(conn, task, CEILING + 1), nothing, nothing])
    assert _named(ticks, task)[1] == 1
    assert not any("over the input ceiling" in tick for tick in ticks)


def test_tasks_over_their_ceiling_before_the_first_record_are_one_count_line_a_day(
    home, monkeypatch
) -> None:
    """The first heartbeat of this code follows one that named every advisory on every
    tick: what already stands is counted, not named again."""
    conn = home
    for n in range(3):
        _use(conn, _task(conn, f"old {n}"), CEILING * 5)
    ticks = _heartbeat(monkeypatch, [lambda: 3600.0] * 23 + [lambda: 3600.0, nothing])
    line = "usage: 3 tasks are over the input ceiling (`mm status` lists them)"
    assert [n for n, tick in enumerate(ticks) if line in tick] == [0, 24]
    assert not any("usage advisory" in tick for tick in ticks)


def test_a_restart_neither_repeats_a_naming_nor_loses_one(home, monkeypatch) -> None:
    conn = home
    named, counted, quiet = _task(conn, "named"), _task(conn, "counted"), _task(conn, "quiet")
    _use(conn, counted, CEILING * 2)
    first = _heartbeat(monkeypatch, [lambda: _use(conn, named, CEILING + 1), nothing])
    assert _named(first, named) == [0, 1, 0]
    assert "usage: 1 task is over the input ceiling" in first[0]
    _use(conn, quiet, CEILING + 1)  # crossed while no heartbeat ran
    again = _heartbeat(monkeypatch, [nothing, nothing])
    assert sum(_named(again, named)) == 0, "named by the last heartbeat"
    assert _named(again, quiet) == [1, 0, 0], "nobody was told: named on the first tick"
    assert not any("over the input ceiling" in tick for tick in again), "said today already"
    record = json.loads(watch.said_path().read_text(encoding="utf-8"))
    assert set(record["usage"]) == {str(named), str(counted), str(quiet)}


def test_a_ceiling_changed_in_config_rebases_without_naming_again(home, monkeypatch) -> None:
    conn = home
    task = _task(conn)

    def ceiling(value: int) -> None:
        cfg = MMConfig()
        cfg.usage.input_ceiling_per_task = value
        save_config(cfg)

    steps = [lambda: _use(conn, task, CEILING + 1), lambda: ceiling(CEILING // 4), nothing]
    assert _named(_heartbeat(monkeypatch, steps), task) == [0, 1, 0, 0]


def test_a_finished_task_is_left_out_of_the_heartbeat_and_health(home, monkeypatch, capsys) -> None:
    conn = home
    closed, merged, open_ = _task(conn, "closed", "closed"), _task(conn, "merged"), _task(conn)
    store.update_task_fields(conn, merged, merged_sha="a" * 40)
    for task in (closed, merged, open_):
        _use(conn, task, CEILING * 3)
    snap = watch.tick(conn, announce=False)
    assert [item["task_id"] for item in snap["usage_advisories"]] == [open_]
    cli.main(["health"])
    out = capsys.readouterr().out
    assert "usage: 1 unfinished task is over the input ceiling" in out
    assert out.count("usage advisory") == 1 and f"task {open_} " in out
    cli.main(["status"])
    assert capsys.readouterr().out.count("usage advisory") == 3, "mm status lists every one"


def test_health_prints_a_count_and_the_five_largest(home, capsys) -> None:
    conn = home
    tasks = [_task(conn, f"t {n}") for n in range(7)]
    for n, task in enumerate(tasks):
        _use(conn, task, CEILING * (n + 2))
    cli.main(["health"])
    out = capsys.readouterr().out
    assert (
        "usage: 7 unfinished tasks are over the input ceiling; the 5 largest below "
        "(`mm status` lists them all)" in out
    )
    shown = [line for line in out.splitlines() if line.startswith("usage advisory")]
    assert [int(line.split()[3]) for line in shown] == tasks[:1:-1]
    cli.main(["health", "--json"])
    listed = json.loads(capsys.readouterr().out)["usage_advisories"]
    assert [item["task_id"] for item in listed] == tasks


def test_a_look_still_says_every_advisory(home) -> None:
    conn = home
    for n in range(2):
        _use(conn, _task(conn, f"t {n}"), CEILING * 2)
    for _ in range(2):
        out = io.StringIO()
        assert watch.run(interval=1, once=True, out=out, sleep=lambda s: None) == 0
        assert out.getvalue().count("usage advisory") == 2


# --------------------------------------------------------------------------- #
# A repository with no forge to ask
# --------------------------------------------------------------------------- #


def _registered(conn, tmp_path, name="widgets", *, origin=None, remotes=(), forge_url=None):
    """A registration whose base clone was cloned from a checkout on this machine."""
    checkout = make_git_repo(tmp_path / f"checkout-{name}")
    clone = tmp_path / "clones" / name
    clone.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", checkout, str(clone)], check=True, capture_output=True)
    if origin is not None:
        subprocess.run(
            ["git", "-C", str(clone), "remote", "set-url", "origin", origin],
            check=True,
            capture_output=True,
        )
    for remote, url in remotes:
        subprocess.run(
            ["git", "-C", str(clone), "remote", "add", remote, url], check=True, capture_output=True
        )
    return store.add_repo(
        conn,
        name=name,
        origin=origin or checkout,
        local_path=str(clone),
        default_branch="main",
        base_sha=None,
        forge_url=forge_url,
    )


def _delivered(conn, tmp_path, branch: str, repo_id: int) -> int:
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title=f"work on {branch}", repo_id=repo_id)
    worktree = tmp_path / "wt" / branch.replace("/", "-")
    worktree.mkdir(parents=True)
    store.update_task_fields(conn, task_id, branch=branch, worktree_path=str(worktree))
    store.append_event(conn, kind="delivered", task_id=task_id, payload={"pr_exists": True})
    when = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    conn.execute("UPDATE events SET created_at = ? WHERE task_id = ?", (when, task_id))
    conn.commit()
    store.set_task_status(conn, task_id, "delivered")
    return task_id


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


CAUSE = "widgets: origin is a local path, its pull requests cannot be read"
BY_HAND = "cannot have a merge recorded from the forge: `mm deliver <id> --merged <sha>`"
FIX = f"register it from its forge URL (`{repos.REGISTER_FROM_FORGE}`)"


@pytest.fixture
def calls(monkeypatch):
    asked: list[list[str]] = []
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (asked.append(args), (1, ""))[1])
    return asked


def test_a_repository_with_no_forge_is_never_asked_and_said_once_a_day(
    home, tmp_path, calls
) -> None:
    conn = home
    repo = _registered(conn, tmp_path)
    first, second = _delivered(conn, tmp_path, "w-1", repo), _delivered(conn, tmp_path, "w-2", repo)
    clock = Clock()
    looks = watch.ForgeLooks(recheck=0.0, clock=clock)
    said = watch.tick(conn, looks=looks)["forge"]
    assert calls == [], "a repository with no forge is never asked"
    assert said == [
        f"{CAUSE}; 2 delivered tasks (t{first}, t{second}) {BY_HAND} records one by hand; {FIX}"
    ]
    for _ in range(20):
        clock.now += 300
        assert watch.tick(conn, looks=looks)["forge"] == []
    clock.now = 1000.0 + DAY
    assert watch.tick(conn, looks=looks)["forge"] == said, "again after a day"
    assert calls == []


def test_a_repository_with_no_delivered_task_waiting_is_not_mentioned(
    home, tmp_path, calls
) -> None:
    conn = home
    repo = _registered(conn, tmp_path)
    task = _delivered(conn, tmp_path, "w-1", repo)
    store.update_task_fields(conn, task, merged_sha="b" * 40)  # recorded by hand
    worker_done = store.add_task(conn, run_id=store.create_run(conn, "x"), title="x", repo_id=repo)
    store.update_task_fields(conn, worker_done, branch="w-2", worktree_path=str(tmp_path))
    store.set_task_status(conn, worker_done, "worker_done")
    assert watch.tick(conn, announce=False)["forge"] == []
    assert calls == [], "still not asked"


def test_the_line_names_the_registration_that_already_has_the_forge(home, tmp_path, calls) -> None:
    conn = home
    task = _delivered(conn, tmp_path, "w-1", _registered(conn, tmp_path))
    store.add_repo(
        conn,
        name="widgets-delivery",
        origin="https://github.com/acme/widgets",
        local_path=str(tmp_path / "clones" / "widgets-delivery"),
        default_branch="main",
        base_sha=None,
        forge_url="https://github.com/acme/widgets",
    )
    said = watch.tick(conn, announce=False)["forge"]
    assert said == [
        f"{CAUSE}; 1 delivered task (t{task}) {BY_HAND} records one by hand; "
        "widgets-delivery registers the same repository from its forge"
    ]


@pytest.mark.parametrize(
    "shape",
    [
        {"remotes": [("github", "https://github.com/acme/widgets.git")]},
        {"origin": "github.com:acme/widgets.git"},
        {"origin": "git@github.com:acme/widgets.git"},
        {"origin": "ssh://git@github.com/acme/widgets.git"},
    ],
    ids=["second remote", "scp with no user", "scp", "ssh url"],
)
def test_a_remote_off_this_machine_is_asked(home, tmp_path, calls, shape) -> None:
    conn = home
    _delivered(conn, tmp_path, "w-1", _registered(conn, tmp_path, **shape))
    said = watch.tick(conn, announce=False)["forge"]
    assert len(calls) == 1
    assert len(said) == 1 and "the forge did not answer for widgets" in said[0]
    assert health.repos_without_forge(conn) == []


def test_a_file_url_is_this_machine(home, tmp_path, calls) -> None:
    conn = home
    origin = f"file://{tmp_path / 'checkout-widgets'}"
    _delivered(conn, tmp_path, "w-1", _registered(conn, tmp_path, origin=origin))
    said = watch.tick(conn, announce=False)["forge"]
    assert calls == [] and len(said) == 1 and said[0].startswith(CAUSE)


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("/srv/checkouts/widgets", True),
        ("../widgets", True),
        ("file:///srv/checkouts/widgets", True),
        ("FILE:///srv/checkouts/widgets", True),
        ("/srv/a:b/widgets", True),
        ("github.com:acme/widgets.git", False),
        ("git@github.com:acme/widgets.git", False),
        ("https://github.com/acme/widgets.git", False),
        ("ssh://git@host/acme/widgets.git", False),
        ("", False),
        (None, False),
    ],
)
def test_what_is_on_this_machine(url, local) -> None:
    assert repos.on_this_machine(url) is local


def test_a_clone_with_no_remote_or_unread_is_asked(home, tmp_path, monkeypatch) -> None:
    clone = tmp_path / "bare-clone"
    make_git_repo(clone)
    assert repos.has_no_forge(str(clone), None) is False, "no remote at all: in doubt, ask"
    assert repos.has_no_forge(str(tmp_path / "gone"), None) is False
    monkeypatch.setattr(repos, "_git_ok", lambda *a, **k: (124, "", "did not finish"))
    assert repos.has_no_forge(str(clone), None) is False, "a read that timed out: ask"


def test_the_remotes_are_read_once_per_process_then_daily(home, tmp_path, monkeypatch) -> None:
    conn = home
    _delivered(conn, tmp_path, "w-1", _registered(conn, tmp_path))
    reads: list[str] = []
    real = repos.remote_urls

    def counted(path, **kwargs):
        reads.append(path)
        assert kwargs.get("timeout", repos.REMOTE_READ_SECONDS) > 0
        return real(path, **kwargs)

    monkeypatch.setattr(repos, "remote_urls", counted)
    clock = Clock()
    looks = watch.ForgeLooks(clock=clock)
    for _ in range(12):
        watch.tick(conn, looks=looks)
        clock.now += 300
    assert len(reads) == 1
    clock.now = 1000.0 + DAY
    watch.tick(conn, looks=looks)
    assert len(reads) == 2


def test_a_restarted_heartbeat_does_not_repeat_the_line(home, tmp_path, monkeypatch, calls) -> None:
    conn = home
    _delivered(conn, tmp_path, "w-1", _registered(conn, tmp_path))
    first = _heartbeat(monkeypatch, [nothing])
    assert [CAUSE in tick for tick in first] == [True, False]
    again = _heartbeat(monkeypatch, [nothing])
    assert not any(CAUSE in tick for tick in again)
    assert calls == []


def test_health_names_a_repository_with_no_forge(home, tmp_path, capsys) -> None:
    conn = home
    _registered(conn, tmp_path)
    [entry] = health.repos_without_forge(conn)
    assert entry["name"] == "widgets" and entry["waiting"] == []
    assert entry["remotes"] == [str(tmp_path / "checkout-widgets")]
    cli.main(["health"])
    assert f"forge: {CAUSE}; {FIX}" in capsys.readouterr().out
