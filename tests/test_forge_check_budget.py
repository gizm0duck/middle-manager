"""The forge check has one time budget, and a turn's end never waits past it.

On a forge with tens of thousands of refs and a default branch that moves every
minute, the end-of-turn check once ran for over an hour: 100 refs, each with
several fetches with limits of their own, and nothing limiting the whole. Now the check
at a turn's end and the read at a launch each run inside one budget (120 s by
default, ``mm repo set --forge-check-seconds``), counted only while a check runs;
every git command in it gets the smaller of its own limit and what is left.
The task's branch is judged first, then the default branch, then the tips the
worker's HEAD reflog names, then the rest. A branch the budget did not reach
leaves the check owed (holding mm's push and delivery of it); other refs it did not
reach are left unexamined ("time ran out"), hold nothing, and the next check goes
on from there. Reads never fetch a missing object on their own: what the gate
lacks is fetched in one request. The forge is a local repository: nothing here
reaches a network.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import repos, stacks, time_budget, turn_end, worker_push
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer

ME = ["-c", "user.name=T", "-c", "user.email=t@example.com"]
KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"


def _git(path, *args, check=True, input=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=check, input=input
    )


def _events(task_id, kind):
    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


def _all_events(kind):
    rows = init_db().execute("SELECT payload FROM events WHERE kind = ? ORDER BY id", (kind,))
    return [json.loads(r["payload"]) for r in rows.fetchall()]


class _Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


# ---- the budget itself ------------------------------------------------------ #


def test_the_budget_counts_only_while_a_check_runs():
    clock = _Clock()
    budget = time_budget.Budget(120, clock=clock)
    clock.now = 500  # a commit, a push with its own limit, a hook: none of it counts
    assert budget.left() == 120 and time_budget.current() is None
    with budget.running():
        assert time_budget.current() is budget
        clock.now += 100
        with budget.running():  # a check inside a check counts once
            clock.now += 10
        assert budget.left() == 10
        assert time_budget.limit(300) == 10, "what is left, under the command's own limit"
    clock.now += 1000
    assert budget.left() == 10 and time_budget.current() is None
    assert time_budget.limit(300) == 300, "outside a check, a command keeps its own limit"


def test_a_command_gets_its_own_limit_or_what_is_left_and_is_not_started_once_it_is_spent():
    clock = _Clock()
    budget = time_budget.Budget(120, clock=clock)
    with budget.running():
        assert time_budget.limit(45) == 45, "its own limit when more is left"
        assert time_budget.limit(300) == 120, "what is left when that is less"
        clock.now += 100
        assert time_budget.limit(45) == 20
        clock.now += 20
        assert budget.out()
        with pytest.raises(time_budget.OutOfTime) as cut:
            time_budget.limit(300)
    assert isinstance(cut.value, subprocess.TimeoutExpired), "callers already take a cut as unread"
    assert "time ran out" in str(cut.value)
    assert time_budget.Budget(-5).seconds == 0 and time_budget.Budget(0).out()


def test_a_forge_read_longer_than_30_seconds_but_inside_what_is_left_is_not_cut(
    monkeypatch, tmp_path
):
    """No flat cap per command: a slow forge's ls-remote keeps its own limit while the
    budget has room, so a larger budget is the way out for a slow forge."""
    clock = _Clock()
    limits: list[float] = []

    def slow_ls_remote(args, *, cwd, timeout, **_):
        limits.append(timeout)
        if timeout < 45:
            raise subprocess.TimeoutExpired(args, timeout)
        clock.now += 45  # longer than 30 s, shorter than what is left
        return subprocess.CompletedProcess(args, 0, "abc123\trefs/heads/main\n", "")

    monkeypatch.setattr(worker_push.git_door, "run", slow_ls_remote)
    budget = time_budget.Budget(300, clock=clock)
    with budget.running():
        assert worker_push.forge_refs(str(tmp_path), "origin") == {"refs/heads/main": "abc123"}
        assert limits == [stacks.GIT_TIMEOUT_SECONDS], "its own 300 s, all of it left"
        clock.now += 230
        assert worker_push.forge_refs(str(tmp_path), "origin") is None
        assert limits[-1] == 25, "what is left, once that is less than its own"


# ---- the setting ------------------------------------------------------------ #


def test_the_repository_setting_is_null_until_chosen_and_refuses_under_30_seconds(
    mm_home, source_repo
):
    added = repos.add_repo(source_repo)
    shown = repos.get_settings(added.name)
    assert shown.forge_check_seconds is None
    assert "forge check: 120 s at each turn's end and at each launch (default)" in shown.describe()

    with pytest.raises(repos.RepoError) as small:
        repos.set_settings(added.name, forge_check_seconds="29")
    assert "under 30" in str(small.value) and "could be pushed or delivered" in str(small.value)
    with pytest.raises(repos.RepoError, match="over 3600"):
        repos.set_settings(added.name, forge_check_seconds="3601")
    with pytest.raises(repos.RepoError, match="whole seconds"):
        repos.set_settings(added.name, forge_check_seconds="two minutes")

    chosen = repos.set_settings(added.name, forge_check_seconds="45")
    assert chosen.forge_check_seconds == 45 and "45 s" in chosen.describe()
    row = init_db().execute("SELECT * FROM repos WHERE name = ?", (added.name,)).fetchone()
    assert repos.forge_check_budget(row) == 45

    cleared = repos.set_settings(added.name, forge_check_seconds="default")
    row = init_db().execute("SELECT * FROM repos WHERE name = ?", (added.name,)).fetchone()
    assert cleared.forge_check_seconds is None and row["forge_check_seconds"] is None
    assert repos.forge_check_budget(row) == repos.DEFAULT_FORGE_CHECK_SECONDS == 120
    repos.set_settings(added.name, forge_check_seconds="60")
    repos.set_settings(added.name, forge_check_seconds="")
    assert repos.get_settings(added.name).forge_check_seconds is None


def test_mm_repo_set_takes_the_budget_and_says_why_it_refuses(mm_home, source_repo, capsys):
    from middle_manager.cli import main

    added = repos.add_repo(source_repo)
    assert main(["repo", "set", added.name, "--forge-check-seconds", "90"]) == 0
    assert "forge check: 90 s" in capsys.readouterr().out
    assert main(["repo", "set", added.name, "--forge-check-seconds", "10"]) != 0
    said = capsys.readouterr()
    assert "under 30" in said.out + said.err
    assert repos.get_settings(added.name).forge_check_seconds == 90


def test_a_schema_36_database_gains_the_column_and_nothing_else(mm_home):
    import sqlite3

    from middle_manager.state import db

    conn = init_db()
    before = {
        table: [c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    conn.close()
    raw = sqlite3.connect(db.db_path())
    raw.execute("ALTER TABLE repos DROP COLUMN forge_check_seconds")
    raw.execute("PRAGMA user_version = 36")
    raw.commit()
    raw.close()

    migrated = init_db()
    after = {
        table: [c[1] for c in migrated.execute(f"PRAGMA table_info({table})").fetchall()]
        for (table,) in migrated.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert db.schema_version(migrated) == db.SCHEMA_VERSION == 39
    assert set(after["repos"]) == set(before["repos"]) and "forge_check_seconds" in after["repos"]
    assert {t: set(c) for t, c in after.items()} == {t: set(c) for t, c in before.items()}


def test_doctor_names_a_git_too_old_to_switch_lazy_fetching_off():
    from middle_manager.setup import doctor

    assert doctor.git_lazy_fetch_note("git version 2.50.1 (Apple Git-155)") is None
    assert doctor.git_lazy_fetch_note("git version 2.45.0") is None
    old = doctor.git_lazy_fetch_note("git version 2.44.2")
    assert old and "2.45.0" in old and "inside its time budget" in old
    assert doctor.git_lazy_fetch_note(None) is None and doctor.git_lazy_fetch_note("?") is None


# ---- a real forge ----------------------------------------------------------- #


@pytest.fixture
def server(mm_home):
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


def _turns(task_id: int) -> int:
    return sum(
        len(_events(task_id, kind))
        for kind in ("worker_done", turn_end.WORKER_STOPPED, "worker_failed", "question")
    )


def _settle(client, task_id: int, since: int = 0) -> str:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        if status in {"worker_done", turn_end.WORKER_STOPPED, "failed", "blocked"} and (
            _turns(task_id) > since
        ):
            return status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never settled ({status})")


def _first_turn(client, source_repo, instructions="", *, repo_name=None):
    name = repo_name or repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions=instructions)["task_id"]
    _settle(client, task_id)
    return task_id, store.get_task(init_db(), task_id)


def _during_a_turn(client, source_repo, tmp_path, act, *, repo_name=None):
    """Dispatch a task whose worker holds its turn open; run ``act(worktree)`` meanwhile."""
    release = tmp_path / f"release-{time.monotonic_ns()}"
    name = repo_name or repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions=f"UNTIL:{release}")["task_id"]
    deadline = time.monotonic() + 40
    while client.task_status(task_id)["task"]["status"] != "in_progress":
        assert time.monotonic() < deadline, "the worker never started"
        time.sleep(0.02)
    task = store.get_task(init_db(), task_id)
    act(task["worktree_path"])
    release.write_text("go\n")
    return task_id, _settle(client, task_id), task


def _set_budget(name: str, seconds) -> None:
    """The stored budget as is: under the setting's floor, which `mm repo set` refuses."""
    conn = init_db()
    conn.execute("UPDATE repos SET forge_check_seconds = ? WHERE name = ?", (seconds, name))
    conn.commit()


def _many_branches(source_repo, count, prefix="teammate/n", files=1, text=None) -> list[str]:
    """``count`` branches on the forge, each one commit of its own on main (fast-import)."""
    main = _git(source_repo, "rev-parse", "main").stdout.strip()
    out = []
    for i in range(count):
        msg = f"teammate {i}\n"
        out.append(f"commit refs/heads/{prefix}{i}\ncommitter T <t@example.com> 1700000000 +0000")
        out.append(f"data {len(msg)}\n{msg}from {main}")
        for f in range(files):
            body = text if text is not None and f == 0 else f"{prefix}{i} file {f}\n"
            out.append(f"M 100644 inline n{i}-{f}.txt\ndata {len(body.encode())}\n{body}")
        out.append("")
    _git(source_repo, "fast-import", "--quiet", input="\n".join(out) + "\n")
    return [f"refs/heads/{prefix}{i}" for i in range(count)]


def _slow_forge(clone, tmp_path, seconds: float, *, log: Path | None = None) -> None:
    """Every request ``clone`` makes of the forge (ls-remote, a fetch, a lazy fetch) waits
    ``seconds`` first, and is logged when ``log`` is given."""
    script = tmp_path / f"upload-pack-{time.monotonic_ns()}"
    logged = f'echo "$$" >> "{log}"\n' if log is not None else ""
    script.write_text(f'#!/bin/sh\n{logged}sleep {seconds}\nexec git upload-pack "$@"\n')
    script.chmod(0o755)
    for remote in ("origin", repos.FORGE_REMOTE):
        _git(clone, "config", f"remote.{remote}.uploadpack", str(script))


def _timed_checks(monkeypatch) -> list[tuple[float, float]]:
    """``(seconds the check took, its budget)`` for every check made from now on."""
    seen: list[tuple[float, float]] = []
    real = worker_push.check_all

    def timed(conn, task_id, **kwargs):
        budget = kwargs.get("budget")
        start = time.monotonic()
        try:
            return real(conn, task_id, **kwargs)
        finally:
            seconds = budget.seconds if budget is not None else float("nan")
            seen.append((time.monotonic() - start, seconds))

    monkeypatch.setattr(worker_push, "check_all", timed)
    return seen


@pytest.mark.integration
def test_500_moved_refs_on_a_slow_forge_end_the_turn_inside_the_budget_and_the_next_check_finishes(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    added = repos.add_repo(source_repo)
    _set_budget(added.name, 4)
    seen = _timed_checks(monkeypatch)

    def act(worktree):
        act.refs = _many_branches(source_repo, 500)
        _slow_forge(worktree, tmp_path, 1)

    task_id, status, task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=added.name)

    assert status == "worker_done", "nothing the budget left holds the turn"
    [(took, budget)] = seen
    assert budget == 4 and took < 4 + 3, f"the turn's check took {took:.1f} s on a 4 s budget"
    line = _events(task_id, worker_push.REFS_UNEXAMINED)[-1]
    assert line["reasons"] == [worker_push.TIME_RAN_OUT]
    # Fewer than four batches of 100 fit in 4 s when each fetch takes 1 s (reading a
    # batch takes a few git processes, not a few a ref, so more than one may).
    assert 200 <= line["count"] <= 500 and len(line["refs"]) == 100, "a count and 100 names"
    assert "time ran out" in line["summary"] and "still owed" in line["summary"]
    conn = init_db()
    assert not worker_push.owed(conn, task_id), "the task's branch was judged first"
    shown = [worker_push.describe_owed(e) for e in worker_push.owed_checks(conn)]
    assert any("forge refs unexamined" in s and "still owed" in s for s in shown)

    # The next check goes on from there and finishes, batch after batch inside its
    # own budget, the default.
    _set_budget(added.name, None)
    worker_push.check_all(conn, task_id)

    gated = sum(e["refs"] for e in _all_events(worker_push.REFS_GATED))
    assert gated == 500, "every moved ref read, across the two checks"
    assert worker_push._repo_unexamined(conn, task["repo_id"]) == set()
    assert not [e for e in worker_push.owed_checks(conn) if e.get("kind") == "refs_unexamined"]


@pytest.mark.integration
def test_a_budget_of_zero_judges_nothing_owes_everything_and_ends(server, source_repo, tmp_path):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    _many_branches(source_repo, 3)

    start = time.monotonic()
    checked = worker_push.check_all(
        conn, task_id, launch_refs=launch, during_turn=True, budget=time_budget.Budget(0)
    )

    assert time.monotonic() - start < 2 and checked.refs == [] and checked.branch is None
    assert worker_push.owed(conn, task_id)
    [owed] = _events(task_id, worker_push.FORGE_CHECK_OWED)
    assert "time ran out" in owed["summary"] and f"mm deliver {task_id}" in owed["summary"]
    assert not _all_events(worker_push.REFS_GATED) and not _all_events(worker_push.REF_MOVED)
    # The turn keeps its launch read: the next check compares against it, as that turn.
    assert worker_push.kept_refs(conn, task_id).turn


@pytest.mark.integration
def test_with_a_budget_for_one_ref_the_tasks_branch_is_the_one_judged(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    worktree = task["worktree_path"]
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    _many_branches(source_repo, 3)
    Path(worktree, "mine.txt").write_text("mine\n")
    _git(worktree, "add", "mine.txt")
    _git(worktree, *ME, "commit", "-q", "-m", "the worker's")
    tip = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    _git(worktree, "-c", f"remote.origin.pushurl={source_repo}", "push", "-q", "origin", "HEAD")
    clock = _Clock()
    budget = time_budget.Budget(60, clock=clock)
    real = worker_push._judge_branch

    def then_spent(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            clock.now += 60  # judging the branch spent all of it

    monkeypatch.setattr(worker_push, "_judge_branch", then_spent)

    checked = worker_push.check_all(conn, task_id, launch_refs=launch, budget=budget)

    assert checked.branch is not None and checked.branch.tip == tip
    [pushed] = _events(task_id, worker_push.WORKER_PUSHED)
    assert pushed["tip"] == tip and pushed["gate"] == "clean"
    assert not worker_push.owed(conn, task_id)
    line = _events(task_id, worker_push.REFS_UNEXAMINED)[-1]
    assert line["count"] == 3 and line["reasons"] == [worker_push.TIME_RAN_OUT]
    assert not _all_events(worker_push.REFS_GATED)


@pytest.mark.integration
def test_a_check_that_runs_out_right_after_its_fetch_by_name_leaves_none_of_mms_fetch_refs(
    server, source_repo, monkeypatch
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    worktree = task["worktree_path"]
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    _many_branches(source_repo, 5)  # moved during the turn, to tips the store lacks
    space = worker_push._refs_space(task_id)
    clock = _Clock()
    real = worker_push._fetch_for_gate
    brought: list[list[str]] = []

    def then_spent(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            if kwargs.get("names"):
                listed = _git(worktree, "for-each-ref", "--format=%(refname)", space)
                brought.append(listed.stdout.split())
                clock.now += 1000  # the fetch by name spent the rest of the budget

    monkeypatch.setattr(worker_push, "_fetch_for_gate", then_spent)

    worker_push.check_all(
        conn, task_id, launch_refs=launch, budget=time_budget.Budget(60, clock=clock)
    )

    assert brought and len(brought[0]) == 5, "the fetch by name filled mm's own refs"
    assert _git(worktree, "for-each-ref", space).stdout == "", "and the spent check emptied them"
    line = _events(task_id, worker_push.REFS_UNEXAMINED)[-1]
    assert line["reasons"] == [worker_push.TIME_RAN_OUT]
    assert not worker_push.owed(conn, task_id)


@pytest.mark.integration
def test_other_refs_are_judged_default_branch_first_then_the_workers_reflog_then_the_rest(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    worktree = task["worktree_path"]
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    _many_branches(source_repo, 2, prefix="aaa/")
    Path(worktree, "own.txt").write_text("own\n")
    _git(worktree, "add", "own.txt")
    _git(worktree, *ME, "commit", "-q", "-m", "the worker's, pushed elsewhere")
    _git(worktree, "-c", f"remote.origin.pushurl={source_repo}", "push", "-q", "origin", "HEAD:zzz")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    Path(source_repo, "teammate.txt").write_text("x\n")
    _git(source_repo, "add", "teammate.txt")
    _git(source_repo, *ME, "commit", "-q", "-m", "a teammate's merge to main")
    order: list[str] = []
    real = worker_push._read_tips

    def spy(worktree, wanted, *rest):
        order.extend(ref for _tip, _kind, ref in wanted)
        return real(worktree, wanted, *rest)

    monkeypatch.setattr(worker_push, "_read_tips", spy)

    worker_push.check_all(conn, task_id, launch_refs=launch)

    first = list(dict.fromkeys(order))
    assert first == ["refs/heads/main", "refs/heads/zzz", "refs/heads/aaa/0", "refs/heads/aaa/1"]


@pytest.mark.integration
def test_three_checks_that_run_out_in_a_row_leave_a_bounded_record_and_hold_no_delivery(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    conn = init_db()
    clock = _Clock()
    real = worker_push._judge_branch

    def then_spent(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            clock.now += 1000

    monkeypatch.setattr(worker_push, "_judge_branch", then_spent)
    for round_ in range(3):
        # A forge whose refs move faster than one budget can judge them.
        _many_branches(source_repo, 50 + round_, prefix=f"r{round_}/")
        worker_push.check_all(conn, task_id, budget=time_budget.Budget(60, clock=clock))

    said = _events(task_id, worker_push.REFS_UNEXAMINED)
    assert [e["count"] for e in said] == [50, 101, 153]
    assert all(len(e["refs"]) <= 100 and e["reasons"] == [worker_push.TIME_RAN_OUT] for e in said)
    assert [bool(e["summary"]) for e in said] == [True, False, False], "said once, then quiet"
    kept = worker_push._unexamined_path(task["repo_id"]).read_text().split("\n")
    assert len(kept) == 153, "the names file is replaced each check, never added to"
    assert not worker_push.owed(conn, task_id)
    assert worker_push.before_push(conn, store.get_task(conn, task_id)) is None
    Path(task["worktree_path"], "more.txt").write_text("more\n")
    _git(task["worktree_path"], "add", "more.txt")
    _git(task["worktree_path"], *ME, "commit", "-q", "-m", "more")
    pushed = turn_end.push_lease_branch(conn, task_id)
    assert pushed.pushed, pushed.stderr


@pytest.mark.integration
def test_a_spent_turn_budget_holds_mms_push_and_a_later_push_gets_a_fresh_one(
    server, source_repo, tmp_path
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    conn = init_db()
    spent = time_budget.Budget(0)
    worker_push.check_all(conn, task_id, budget=spent)
    assert worker_push.owed(conn, task_id)

    held = turn_end.push_lease_branch(conn, task_id, budget=spent)
    assert not held.pushed and "time ran out" in held.stderr
    assert worker_push.owed(conn, task_id)

    later = turn_end.push_lease_branch(conn, task_id)
    assert later.pushed, later.stderr
    assert not worker_push.owed(conn, task_id)


# ---- no object is fetched one at a time --------------------------------------- #


def _blobless(source_repo, monkeypatch):
    _git(source_repo, "config", "uploadpack.allowFilter", "true")
    _git(source_repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    url = f"file://{source_repo}"
    monkeypatch.setattr(repos, "_resolve_source", lambda source: source)
    return repos.add_repo(url, name="blobless", forge_url=url, sparse=[])


def _someone_else_moves(source_repo, branch, files: int, *, key: bool = False) -> str:
    """A push to the task's branch from another clone: the slot holds none of its blobs."""
    _git(source_repo, "checkout", "-q", branch)
    for n in range(files):
        Path(source_repo, f"moved-{n}.txt").write_text(KEY if key and n == 0 else f"{n}\n")
    _git(source_repo, "add", ".")
    _git(source_repo, *ME, "commit", "-q", "-m", "someone else's")
    sha = _git(source_repo, "rev-parse", "HEAD").stdout.strip()
    _git(source_repo, "checkout", "-q", "main")
    return sha


def _requests(log: Path) -> int:
    return len(log.read_text().split()) if log.exists() else 0


@pytest.mark.integration
@pytest.mark.parametrize("key", [False, True], ids=["clean", "a-key-among-them"])
def test_a_branch_needing_200_blobs_in_a_blobless_clone_takes_one_fetch_not_200(
    server, source_repo, tmp_path, monkeypatch, key
):
    """With lazy fetching on, the gate's read of each missing blob fetched it alone.
    Now the read says what it lacks, one request fetches all of it, and a file the
    gate refuses is still refused once its content is fetched."""
    _srv, client = server
    added = _blobless(source_repo, monkeypatch)
    task_id, task = _first_turn(client, source_repo, repo_name=added.name)
    tip = _someone_else_moves(source_repo, task["branch"], 200, key=key)
    log = tmp_path / "requests.log"
    _slow_forge(task["worktree_path"], tmp_path, 0, log=log)
    conn = init_db()

    worker_push.check_all(conn, task_id)

    [moved] = _events(task_id, worker_push.BRANCH_MOVED)
    assert moved["tip"] == tip
    assert moved["gate"] == ("refused" if key else "clean")
    # ls-remote twice (the refs, the gate's tips), the branch's fetch, the blobs' one.
    assert _requests(log) <= 5, f"{_requests(log)} requests of the forge"


@pytest.mark.integration
def test_when_the_one_fetch_fails_the_branch_is_owed_and_nothing_is_called_clean(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    added = _blobless(source_repo, monkeypatch)
    task_id, task = _first_turn(client, source_repo, repo_name=added.name)
    _someone_else_moves(source_repo, task["branch"], 20, key=True)
    monkeypatch.setattr(worker_push, "_fetch_for_gate", lambda *a, **k: False)
    conn = init_db()

    checked = worker_push.check_all(conn, task_id)

    assert checked.branch is not None and checked.branch.gate == "unchecked"
    assert worker_push.owed(conn, task_id)
    assert not _events(task_id, worker_push.BRANCH_MOVED)
    assert not _events(task_id, worker_push.WORKER_PUSHED)


# ---- a task whose check ran out ---------------------------------------------- #


@pytest.mark.integration
def test_answer_resume_and_close_work_on_a_task_whose_check_ran_out(server, source_repo, tmp_path):
    from middle_manager import lifecycle

    _srv, client = server
    added = repos.add_repo(source_repo)
    _set_budget(added.name, 0)
    task_id = client.dispatch_task(
        repo=added.name, title="t", instructions="BLOCKNOTE:which endpoint?"
    )["task_id"]
    assert _settle(client, task_id) == "blocked"
    conn = init_db()
    assert worker_push.owed(conn, task_id), "the check ran out at the turn's end"
    [owed] = _events(task_id, worker_push.FORGE_CHECK_OWED)[-1:]
    assert "time ran out" in owed["summary"]

    before = _turns(task_id)
    assert client.answer_question(task_id, "use /v2", scope="task")["ok"]
    _settle(client, task_id, since=before)
    before = _turns(task_id)
    assert client.resume_task(task_id, "carry on")["ok"]
    _settle(client, task_id, since=before)
    assert worker_push.owed(init_db(), task_id)

    closed = lifecycle.close_task(task_id, "done with it")
    assert closed["previous_status"] != "closed"
    assert store.get_task(init_db(), task_id)["status"] == "closed"


# ---- the cut push ------------------------------------------------------------- #


@pytest.mark.integration
def test_a_cut_push_whose_hook_left_a_child_holding_its_output_ends_and_says_so(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    worktree = task["worktree_path"]
    pid_file = tmp_path / "held.pid"
    hooks = Path(_git(worktree, "rev-parse", "--git-path", "hooks").stdout.strip())
    if not hooks.is_absolute():
        hooks = Path(worktree) / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-push"
    holder = (
        "import os,sys,time; os.setsid(); "
        f"open({str(pid_file)!r},'w').write(str(os.getpid())); time.sleep(60)"
    )
    hook.write_text(f'#!/bin/sh\npython3 -c "{holder}" &\nsleep 30\n')
    hook.chmod(0o755)
    Path(worktree, "more.txt").write_text("more\n")
    _git(worktree, "add", "more.txt")
    _git(worktree, *ME, "commit", "-q", "--no-verify", "-m", "more")
    monkeypatch.setattr(turn_end, "push_time_limit", lambda conn, task: 1)
    conn = init_db()
    try:
        start = time.monotonic()
        pushed = turn_end.push_lease_branch(conn, task_id)
        took = time.monotonic() - start
    finally:
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)

    assert took < 1 + turn_end.PUSH_OUTPUT_SECONDS * 2 + 5, f"the cut push held {took:.1f} s"
    assert not pushed.pushed and pushed.timed_out
    assert "outside its process group still held its output" in pushed.stderr
    [cut] = _events(task_id, turn_end.PUSH_CUT)
    assert cut["held_output"] is True and "still held its output" in cut["summary"]
