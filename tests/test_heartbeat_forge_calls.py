"""The heartbeat stays well inside the forge's rate limit.

On 2026-12-04 the heartbeat made two `gh` calls per open delivered pull request on
every tick: 26 of them cost about 1,560 calls an hour at a tick a minute, against
5,000 an hour for the whole account, and one tick took about 11 s. These tests
count the calls at the one seam every forge query goes through (``watch._run_gh``).
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime

import pytest

from conftest import graphql_prs, pr_query_branches
from middle_manager import merge_card, watch
from middle_manager.config import MMConfig, save_config
from middle_manager.paths import db_path
from middle_manager.state import init_db, store
from middle_manager.supervisor import server

OPEN = {
    "state": "OPEN",
    "mergeable": "MERGEABLE",
    "mergeStateStatus": "CLEAN",
    "baseRefName": "main",
    "headRefOid": "1" * 40,
}
#: The real seam, before any fixture replaces it.
REAL_RUN_GH = watch._run_gh

RATE_LIMITED = json.dumps(
    {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded for user ID 1."}]}
)


@pytest.fixture(autouse=True)
def no_real_forge(monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    return init_db()


def _repo(conn, tmp_path, name: str) -> int:
    clone = tmp_path / "clones" / name
    clone.mkdir(parents=True)
    return store.add_repo(
        conn,
        name=name,
        origin=f"https://example.com/acme/{name}.git",
        local_path=str(clone),
        default_branch="main",
        base_sha=None,
    )


def _delivered(conn, tmp_path, branch: str, repo_id: int | None, *, fresh: bool = False) -> int:
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title=f"work on {branch}", repo_id=repo_id)
    worktree = tmp_path / "wt" / branch.replace("/", "-")
    worktree.mkdir(parents=True)
    store.update_task_fields(conn, task_id, branch=branch, worktree_path=str(worktree))
    if fresh:  # delivered just now
        store.append_event(conn, kind="delivered", task_id=task_id, payload={"pr_exists": True})
    store.set_task_status(conn, task_id, "delivered")
    return task_id


def _numbered(branch: str) -> list[dict]:
    """Each branch's own open pull request: its number is the branch's last digits."""
    return [{**OPEN, "number": int(branch.rsplit("-", 1)[1])}]


def _forge(monkeypatch, answer=None):
    """Answer every query from ``answer(args)`` (default: each branch's own open PR)."""
    calls: list[dict] = []

    def run_gh(args, cwd=None):
        calls.append({"args": list(args), "cwd": cwd, "branches": pr_query_branches(args)})
        if answer is not None:
            return answer(args)
        return (0, graphql_prs(args, _numbered, [{"name": "unit", "bucket": "pending"}]))

    monkeypatch.setattr(watch, "_run_gh", run_gh)
    return calls


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# --------------------------------------------------------------------------- #
# Goal 1: one forge call per repository per tick
# --------------------------------------------------------------------------- #


def test_a_tick_asks_the_forge_once_per_repository_not_once_per_pull_request(
    home, tmp_path, monkeypatch
) -> None:
    conn = home
    widgets, gadgets = _repo(conn, tmp_path, "widgets"), _repo(conn, tmp_path, "gadgets")
    tasks = {_delivered(conn, tmp_path, f"feature/w-{n}", widgets): n for n in range(1, 5)} | {
        _delivered(conn, tmp_path, f"feature/g-{n}", gadgets): n for n in range(11, 14)
    }
    calls = _forge(monkeypatch)

    snap = watch.tick(conn, announce=False)

    assert len(calls) == 2, "one query per repository, whatever the number of pull requests"
    assert all(c["args"][:2] == ["api", "graphql"] for c in calls)
    assert sorted(len(c["branches"]) for c in calls) == [3, 4]
    # Each query runs from its repository's clone and reads only that repository's branches.
    by_cwd = {os.path.basename(c["cwd"]): c["branches"] for c in calls}
    assert all(b.startswith("feature/w-") for b in by_cwd["widgets"])
    assert all(b.startswith("feature/g-") for b in by_cwd["gadgets"])
    # Every pull request got its own answer back, checks included.
    assert {e["task_id"]: e["pr"] for e in snap["prs"]} == tasks
    assert {e["ci"] for e in snap["prs"]} == {"pending"}


def test_a_branch_name_is_a_query_variable_never_part_of_the_query(home, tmp_path, monkeypatch):
    conn = home
    repo = _repo(conn, tmp_path, "widgets")
    odd = 'x") { nodes { number } } evil: viewer { login } #-1'
    _delivered(conn, tmp_path, odd, repo)
    calls = _forge(monkeypatch, answer=lambda args: (0, graphql_prs(args, [])))
    watch.tick(conn, announce=False)
    [call] = calls
    assert call["branches"] == [odd]
    query = next(a for a in call["args"] if a.startswith("query="))
    assert odd not in query


def test_checks_are_read_from_the_rollup_as_gh_pr_checks_would(home, tmp_path, monkeypatch):
    conn = home
    _delivered(conn, tmp_path, "feature/r-1", _repo(conn, tmp_path, "widgets"))
    contexts = [
        {
            "__typename": "CheckRun",
            "name": "unit",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "startedAt": "2026-12-04T10:00:00Z",
        },
        # A later run of the same check supersedes the failed one.
        {
            "__typename": "CheckRun",
            "name": "unit",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": "2026-12-04T11:00:00Z",
        },
        {"__typename": "StatusContext", "context": "ci/legacy", "state": "ERROR"},
        {"__typename": "CheckRun", "name": "lint", "status": "QUEUED", "conclusion": None},
    ]

    def answer(args):
        node = {
            **OPEN,
            "number": 1,
            "commits": {
                "nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": contexts}}}}]
            },
        }
        return (0, json.dumps({"data": {"repository": {"b0": {"nodes": [node]}}}}))

    _forge(monkeypatch, answer=answer)
    [entry] = watch.tick(conn, announce=False)["prs"]
    assert (entry["ci"], entry["failing"]) == ("fail", ["ci/legacy"])


# --------------------------------------------------------------------------- #
# Goal 2: an unchanged pull request is asked about again only after its interval
# --------------------------------------------------------------------------- #


def test_a_pull_request_inside_its_recheck_interval_costs_no_call(home, tmp_path, monkeypatch):
    conn = home
    widgets, gadgets = _repo(conn, tmp_path, "widgets"), _repo(conn, tmp_path, "gadgets")
    for n in range(1, 4):
        _delivered(conn, tmp_path, f"feature/w-{n}", widgets)
    _delivered(conn, tmp_path, "feature/g-9", gadgets)
    calls = _forge(monkeypatch)
    clock = Clock()
    looks = watch.ForgeLooks(recheck=300, tick_interval=60, clock=clock)

    first = watch.tick(conn, looks=looks)
    assert len(calls) == 2
    for _minute in range(4):  # a tick a minute, inside the five-minute interval
        clock.now += 60
        calls.clear()
        snap = watch.tick(conn, looks=looks, previous_prs=watch.pr_index(first["prs"]))
        assert calls == [], "an unchanged pull request was asked about inside its interval"
        # Still on the line, from its last look, and not written as a new look.
        assert [e["pr"] for e in snap["prs"]] == [1, 2, 3, 9]
        assert all(e.get("cached") for e in snap["prs"])
        assert snap["pr_changes"] == []
    clock.now += 60
    calls.clear()
    watch.tick(conn, looks=looks)
    assert len(calls) == 2, "due again after the interval: one query per repository"


def test_a_just_delivered_pull_request_is_asked_about_sooner(home, tmp_path, monkeypatch):
    conn = home
    repo = _repo(conn, tmp_path, "widgets")
    _delivered(conn, tmp_path, "feature/w-1", repo)
    _delivered(conn, tmp_path, "feature/w-2", repo, fresh=True)
    calls = _forge(monkeypatch)
    clock = Clock()
    looks = watch.ForgeLooks(recheck=300, tick_interval=60, clock=clock)
    watch.tick(conn, looks=looks)
    clock.now += watch.FRESH_PR_RECHECK_SECONDS
    calls.clear()
    watch.tick(conn, looks=looks)
    assert [c["branches"] for c in calls] == [["feature/w-2"]]


def test_a_pull_request_whose_last_look_changed_is_asked_about_sooner(home, tmp_path, monkeypatch):
    conn = home
    _delivered(conn, tmp_path, "feature/w-1", _repo(conn, tmp_path, "widgets"))
    rounds = iter(["pending", "pass", "pass", "pass"])
    calls = _forge(
        monkeypatch,
        answer=lambda args: (
            0,
            graphql_prs(args, _numbered, [{"name": "u", "bucket": next(rounds)}]),
        ),
    )
    clock = Clock()
    looks = watch.ForgeLooks(recheck=300, tick_interval=60, clock=clock)
    watch.tick(conn, looks=looks)  # first look
    clock.now += 300
    snap = watch.tick(conn, looks=looks)  # due: pending -> pass, a change
    assert snap["prs"][0]["ci"] == "pass"
    clock.now += watch.FRESH_PR_RECHECK_SECONDS
    calls.clear()
    watch.tick(conn, looks=looks)
    assert len(calls) == 1, "a pull request that just changed is watched closely"
    clock.now += watch.FRESH_PR_RECHECK_SECONDS
    calls.clear()
    watch.tick(conn, looks=looks)
    assert calls == [], "settled again: back to the full interval"


def test_a_heartbeat_ticking_no_faster_than_the_interval_asks_every_tick(
    home, tmp_path, monkeypatch
):
    conn = home
    _delivered(conn, tmp_path, "feature/w-1", _repo(conn, tmp_path, "widgets"))
    calls = _forge(monkeypatch)
    looks = watch.ForgeLooks(recheck=300, tick_interval=300, clock=Clock())
    for _ in range(3):
        watch.tick(conn, looks=looks)
    assert len(calls) == 3


def test_the_recheck_interval_is_configurable(home) -> None:
    assert watch.pr_recheck_seconds() == watch.DEFAULT_PR_RECHECK_SECONDS == 300.0
    cfg = MMConfig()
    cfg.forge.pr_recheck_minutes = 10
    save_config(cfg)
    assert watch.pr_recheck_seconds() == 600.0
    cfg.forge.pr_recheck_minutes = 0
    with pytest.raises(Exception, match="pr_recheck_minutes"):
        cfg.validate()


# --------------------------------------------------------------------------- #
# Goal 3: a rate-limited or unreachable forge is said once, backed off, read into nothing
# --------------------------------------------------------------------------- #


def _observation_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


def test_a_rate_limited_forge_is_said_once_backed_off_and_changes_nothing(
    home, tmp_path, monkeypatch
) -> None:
    conn = home
    repo = _repo(conn, tmp_path, "widgets")
    task_id = _delivered(conn, tmp_path, "feature/w-7", repo)
    waiting = _delivered(conn, tmp_path, "feature/w-8", repo)
    store.set_task_status(conn, waiting, "blocked")
    forge = {"limited": False}

    def answer(args):
        if forge["limited"]:
            return (1, RATE_LIMITED)
        return (0, graphql_prs(args, _numbered, [{"name": "unit", "bucket": "pending"}]))

    calls = _forge(monkeypatch, answer=answer)
    clock = Clock()
    looks = watch.ForgeLooks(recheck=300, tick_interval=60, clock=clock)
    first = watch.tick(conn, looks=looks)
    seen = merge_card.observed(conn, task_id)
    assert seen["state"] == "OPEN"

    forge["limited"] = True
    clock.now += 300
    store.append_event(conn, kind="note_added", task_id=task_id, payload={})
    before = _observation_count(conn)
    snap = watch.tick(
        conn,
        looks=looks,
        since_event_id=first["last_event_id"],
        previous_prs=watch.pr_index(first["prs"]),
    )
    assert len(calls) == 2
    [line] = snap["forge"]
    assert "rate limit" in line and "held from the last look" in line
    assert "forge: GitHub's rate limit is spent" in watch.render(snap)
    # Nothing read into the failure: the last look stands, marked held, recorded nowhere.
    [entry] = [e for e in snap["prs"] if e["task_id"] == task_id]
    assert (entry["state"], entry["ci"], entry["held"], entry["cached"]) == (
        "OPEN",
        "pending",
        True,
        True,
    )
    assert snap["pr_changes"] == []
    assert _observation_count(conn) == before, "a failed lookup wrote an observation"
    assert merge_card.observed(conn, task_id) == seen
    assert watch.settled_index({}, snap["prs"]) == {}
    # Everything else the tick does still happened.
    assert snap["new_events"].get("note_added") == 1
    assert [r["id"] for r in snap["needs_me"]] == [waiting]
    # A held look does not hold the watch open on its own.
    assert watch.is_idle({**snap, "needs_me": [], "new_events": {}, "forge": []})

    # Backing off: no call until the wait is over, and nothing said again.
    for _ in range(2):
        clock.now += 20
        calls.clear()
        again = watch.tick(conn, looks=looks)
        assert calls == [] and again["forge"] == []
        assert {e["state"] for e in again["prs"]} == {"OPEN"}
    clock.now += watch.FORGE_BACKOFF_SECONDS
    calls.clear()
    again = watch.tick(conn, looks=looks)
    assert len(calls) == 1 and again["forge"] == [], "still limited: said once, not every try"
    clock.now += watch.FORGE_BACKOFF_SECONDS  # the wait doubled
    calls.clear()
    watch.tick(conn, looks=looks)
    assert calls == []

    forge["limited"] = False
    clock.now += watch.FORGE_BACKOFF_SECONDS
    recovered = watch.tick(conn, looks=looks)
    assert recovered["forge"] == ["GitHub answers again: pull request state is current"]


def test_an_unreachable_forge_names_the_repository_and_holds_only_its_branches(
    home, tmp_path, monkeypatch
) -> None:
    conn = home
    widgets, gadgets = _repo(conn, tmp_path, "widgets"), _repo(conn, tmp_path, "gadgets")
    _delivered(conn, tmp_path, "feature/w-1", widgets)
    _delivered(conn, tmp_path, "feature/g-2", gadgets)
    down = {"widgets"}

    def run_gh(args, cwd=None):
        if os.path.basename(cwd) in down:
            return (watch.TIMED_OUT, "")
        return (0, graphql_prs(args, _numbered))

    monkeypatch.setattr(watch, "_run_gh", run_gh)
    looks = watch.ForgeLooks(recheck=300, tick_interval=300, clock=Clock())
    snap = watch.tick(conn, looks=looks)
    assert snap["forge"] == [
        "the forge did not answer for widgets: pull request state held from the last look, "
        "asking again in 1 min"
    ]
    by_branch = {e["branch"]: e for e in snap["prs"]}
    assert by_branch["feature/w-1"]["known"] is False  # never seen: unknown, not invented
    assert by_branch["feature/g-2"]["pr"] == 2


def test_a_look_says_a_forge_failure_without_backing_off(home, tmp_path, monkeypatch):
    conn = home
    _delivered(conn, tmp_path, "feature/w-1", _repo(conn, tmp_path, "widgets"))
    _forge(monkeypatch, answer=lambda args: (1, ""))
    snap = watch.tick(conn, announce=False)
    assert snap["forge"] == [
        "the forge did not answer for widgets: pull request state unknown on this look"
    ]


def test_a_rate_limit_running_low_stops_the_asking_until_it_resets(home, tmp_path, monkeypatch):
    conn = home
    _delivered(conn, tmp_path, "feature/w-1", _repo(conn, tmp_path, "widgets"))
    now = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)

    def answer(args):
        body = json.loads(graphql_prs(args, _numbered))
        body["data"]["rateLimit"] = {"remaining": 40, "resetAt": "2026-12-04T18:20:00Z"}
        return (0, json.dumps(body))

    calls = _forge(monkeypatch, answer=answer)
    clock = Clock()
    looks = watch.ForgeLooks(recheck=60, tick_interval=60, clock=clock)
    snap = watch.tick(conn, looks=looks, now=now)
    assert snap["forge"] == [
        "GitHub's rate limit is nearly spent (40 left this hour): pull request state held "
        "from the last look, asking again in 20 min"
    ]
    clock.now += 19 * 60
    calls.clear()
    assert watch.tick(conn, looks=looks, now=now)["forge"] == []
    assert calls == []
    clock.now += 60
    watch.tick(conn, looks=looks, now=now)
    assert len(calls) == 1


def test_a_forge_call_that_times_out_is_unreachable_not_missing(monkeypatch) -> None:
    from middle_manager import companions

    monkeypatch.setattr(companions, "companion_bin", lambda name: "/usr/bin/true")

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(cmd="gh", timeout=watch.GH_TIMEOUT_SECONDS)

    monkeypatch.setattr(watch, "_run_gh", REAL_RUN_GH)
    monkeypatch.setattr(subprocess, "run", slow)
    assert watch._run_gh(["api", "graphql"]) == (watch.TIMED_OUT, "")


# --------------------------------------------------------------------------- #
# Goal 4: no database write lock and no supervisor lock while the forge is asked
# --------------------------------------------------------------------------- #


def test_no_lock_is_held_while_the_forge_is_asked(home, tmp_path, monkeypatch) -> None:
    conn = home
    task_id = _delivered(conn, tmp_path, "feature/w-1", _repo(conn, tmp_path, "widgets"))
    checked: list[str] = []
    os.makedirs(os.path.dirname(server.owner_lock_path()), exist_ok=True)

    def run_gh(args, cwd=None):
        assert not conn.in_transaction, "the tick's connection holds a transaction"
        other = sqlite3.connect(str(db_path()), timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")  # fails at once if anyone holds a write lock
            other.execute("ROLLBACK")
        finally:
            other.close()
        fd = os.open(server.owner_lock_path(), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the supervisor's lock is free
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        checked.append(args[1])
        return (0, graphql_prs(args, _numbered))

    monkeypatch.setattr(watch, "_run_gh", run_gh)
    out = io.StringIO()
    naps: list[float] = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=300, out=out, sleep=sleep)
    assert checked == ["graphql"] * 3
    assert merge_card.observed(conn, task_id)["state"] == "OPEN"  # the tick did write, after
    # The same on this connection, whose own transaction state the fake can see, on a
    # tick that follows one which wrote.
    watch.tick(conn)
    watch.tick(conn)
    assert checked == ["graphql"] * 5
