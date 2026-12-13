"""The forge check catches up on a busy repository, or says once that it can't.

The end-of-turn check once gated at most 100 distinct tips, whatever its time
budget: on a made forge where 300 refs moved each turn, the unexamined count rose
302, 403, ... 706 over five checks while each check used about 10 s of its 120 s.
Now a check judges in batches (the cap is per fetch, not per check), batch after
batch until the tips or the budget run out, so the budget is the only bound. Where
even the whole budget is not enough, the unexamined count rises at every turn's
end, and after three in a row `mm health` says once, for the repository, that its
check is not keeping up, with the two ways out. The forge is a local repository:
nothing here reaches a network.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from middle_manager import repos, time_budget, turn_end, worker_push
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer


def _git(path, *args, input=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True, input=input
    )


def _all_events(kind):
    rows = init_db().execute("SELECT payload FROM events WHERE kind = ? ORDER BY id", (kind,))
    return [json.loads(r["payload"]) for r in rows.fetchall()]


class _Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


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


def _first_turn(client, source_repo):
    name = repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions="NODONE")["task_id"]
    deadline = time.monotonic() + 60
    while client.task_status(task_id)["task"]["status"] not in {
        "worker_done",
        turn_end.WORKER_STOPPED,
        "failed",
        "blocked",
    }:
        assert time.monotonic() < deadline, "the first turn never ended"
        time.sleep(0.05)
    return task_id, store.get_task(init_db(), task_id)


def _many_branches(source_repo, count, prefix) -> list[str]:
    """``count`` branches on the forge, each one commit of its own on main (fast-import)."""
    main = _git(source_repo, "rev-parse", "main").stdout.strip()
    out = []
    for i in range(count):
        msg = f"teammate {i}\n"
        out.append(f"commit refs/heads/{prefix}{i}\ncommitter T <t@example.com> 1700000000 +0000")
        out.append(f"data {len(msg)}\n{msg}from {main}")
        body = f"{prefix}{i}\n"
        out.append(f"M 100644 inline n{i}.txt\ndata {len(body)}\n{body}")
        out.append("")
    _git(source_repo, "fast-import", "--quiet", input="\n".join(out) + "\n")
    return [f"refs/heads/{prefix}{i}" for i in range(count)]


def _fetches(monkeypatch, clock: _Clock | None = None, cost: float = 0.0) -> list[int]:
    """How many names each fetch by name took; each fetch moves ``clock`` by ``cost``."""
    names: list[int] = []
    real = worker_push._fetch_for_gate

    def spy(*args, **kwargs):
        if kwargs.get("names"):
            names.append(len(kwargs["names"]))
        try:
            return real(*args, **kwargs)
        finally:
            if clock is not None:
                clock.now += cost

    monkeypatch.setattr(worker_push, "_fetch_for_gate", spy)
    return names


def _turn(conn, task_id, source_repo, moves, prefix, clock: _Clock | None = None):
    """One turn: the launch read, ``moves`` refs moved on the forge, the turn's end check.

    With ``clock``, the check gets 60 s on it, and the launch read none: a forge
    whose refs move faster than its checks can judge them, whatever reads them."""
    spent = time_budget.Budget(0) if clock is not None else None
    launch, _found = worker_push.read_at_launch(conn, task_id, budget=spent)
    _many_branches(source_repo, moves, prefix)
    budget = time_budget.Budget(60, clock=clock) if clock is not None else None
    worker_push.check_all(conn, task_id, launch_refs=launch, during_turn=True, budget=budget)


def _count(conn, repo_id) -> int:
    return len(worker_push._repo_unexamined(conn, repo_id))


@pytest.mark.integration
def test_refs_that_move_faster_than_one_batch_each_turn_are_all_judged_inside_the_budget(
    server, source_repo, monkeypatch
):
    """The made-forge case, scaled down: 30 refs a turn against batches of 10 (300
    against 100). The old cap left 21, 32, 43 ... unexamined; now each check takes
    batch after batch, each fetch by name takes at most one batch, and the record
    empties at every turn's end (N = 1)."""
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 10)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 10)
    task_id, task = _first_turn(client, source_repo)
    conn = init_db()
    names = _fetches(monkeypatch)

    for turn in range(3):
        _turn(conn, task_id, source_repo, 30, f"t{turn}/")
        assert _count(conn, task["repo_id"]) == 0, f"turn {turn}: the record emptied"

    assert sum(e["refs"] for e in _all_events(worker_push.REFS_GATED)) == 90
    assert len(names) == 9 and max(names) == 10, "three batches a check, one fetch by name each"
    assert not _all_events(worker_push.REFS_UNEXAMINED)
    assert not _all_events(worker_push.FORGE_CHECK_BEHIND)


@pytest.mark.integration
def test_a_batch_that_finishes_quickly_is_followed_by_a_larger_one_up_to_the_maximum(
    server, source_repo, monkeypatch
):
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 4)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 8)
    task_id, _task = _first_turn(client, source_repo)
    conn = init_db()
    names = _fetches(monkeypatch)

    _turn(conn, task_id, source_repo, 30, "grow/")

    assert names == [4, 8, 8, 8, 2], "doubling while there is time, never past the maximum"
    assert sum(e["refs"] for e in _all_events(worker_push.REFS_GATED)) == 30


@pytest.mark.integration
def test_a_batch_the_budget_cuts_is_left_unexamined_and_the_batches_before_it_stay_judged(
    server, source_repo, monkeypatch
):
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 5)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 5)
    task_id, task = _first_turn(client, source_repo)
    conn = init_db()
    clock = _Clock()
    # Each fetch costs 35 s of a 60 s budget: the first batch finishes; the second's
    # fetch by name spends the rest.
    names = _fetches(monkeypatch, clock, 35)
    launch, _found = worker_push.read_at_launch(conn, task_id)
    moved = _many_branches(source_repo, 12, "cut/")

    worker_push.check_all(
        conn,
        task_id,
        launch_refs=launch,
        during_turn=True,
        budget=time_budget.Budget(60, clock=clock),
    )

    assert names == [5, 5]
    [gated] = _all_events(worker_push.REFS_GATED)
    first = sorted(moved)[:5]  # ls-remote's order
    assert gated["refs"] == 5 and {g["ref"] for g in gated["gated"]} == set(first)
    [line] = _all_events(worker_push.REFS_UNEXAMINED)
    assert line["count"] == 7 and set(line["refs"]) == set(moved) - set(first)
    assert line["reasons"] == [worker_push.TIME_RAN_OUT]
    assert "time ran out" in line["summary"] and "beyond" not in line["summary"]
    assert not worker_push.owed(conn, task_id), "unexamined refs hold no push or delivery"
    space = _git(task["worktree_path"], "for-each-ref", worker_push._refs_space(task_id))
    assert space.stdout == "", "both batches' fetched refs dropped after the last one"


@pytest.mark.integration
def test_three_rising_turn_ends_say_once_the_check_is_not_keeping_up_and_a_fourth_does_not_repeat(
    server, source_repo, monkeypatch, capsys
):
    from middle_manager.cli import main

    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 5)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 5)
    task_id, task = _first_turn(client, source_repo)
    repo_id = task["repo_id"]
    name = init_db().execute("SELECT name FROM repos WHERE id = ?", (repo_id,)).fetchone()[0]
    conn = init_db()
    clock = _Clock()
    _fetches(monkeypatch, clock, 35)
    counts = []

    def behind():
        return [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.FORGE_CHECK_BEHIND]

    for turn in range(4):
        # 12 refs a turn; each turn-end check judges a batch or two of 5 before
        # its budget is spent.
        _turn(conn, task_id, source_repo, 12, f"r{turn}/", clock)
        counts.append(_count(conn, repo_id))
        assert len(_all_events(worker_push.FORGE_CHECK_BEHIND)) == (1 if turn >= 2 else 0)

    assert counts == [7, 9, 11, 13], "the record rose at every turn's end"
    [said] = _all_events(worker_push.FORGE_CHECK_BEHIND)
    assert said["repo_id"] == repo_id and said["seconds"] == 60
    line = said["summary"]
    assert "not keeping up" in line and "3 turns in a row" in line
    assert f"mm repo set {name} --forge-check-seconds" in line
    assert f"mm repo set {name} --forge-refs own" in line
    assert "any other branch or tag" in line
    main(["health"])
    shown = capsys.readouterr().out
    assert shown.count("forge check not keeping up") == 1 and "--forge-refs own" in shown

    # The acknowledgement quiets the line, never the retry.
    assert len(behind()) == 1
    worker_push.mark_seen(conn, task_id)
    assert behind() == []
    assert any(e.get("kind") == "refs_unexamined" for e in worker_push.owed_checks(conn))

    # A check with the time to judge them all empties the record.
    monkeypatch.setattr(worker_push, "BATCH_MAX", 400)
    worker_push.check_all(conn, task_id)
    assert _count(conn, repo_id) == 0
    assert not [e for e in worker_push.owed_checks(conn) if e.get("kind") == "refs_unexamined"]


@pytest.mark.integration
def test_the_line_clears_when_the_record_empties_unacknowledged(server, source_repo, monkeypatch):
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 5)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 5)
    task_id, task = _first_turn(client, source_repo)
    conn = init_db()
    clock = _Clock()
    _fetches(monkeypatch, clock, 35)
    for turn in range(3):
        _turn(conn, task_id, source_repo, 12, f"e{turn}/", clock)
    assert [e["kind"] for e in worker_push.unseen(conn)].count(worker_push.FORGE_CHECK_BEHIND) == 1

    monkeypatch.setattr(worker_push, "BATCH_MAX", 400)
    worker_push.check_all(conn, task_id)

    assert _count(conn, task["repo_id"]) == 0
    assert worker_push.FORGE_CHECK_BEHIND not in [e["kind"] for e in worker_push.unseen(conn)]
    assert not worker_push._behind_said(conn, task["repo_id"])


def test_only_a_turn_end_that_spent_its_budget_and_rose_counts_toward_the_line(
    mm_home, source_repo
):
    """The run counts turn ends only: a launch read drains the record without the
    turn's moves, so its fall neither adds to nor breaks the run; a turn end that
    did not spend its budget, or did not rise, starts it again."""
    name = repos.add_repo(source_repo).name
    conn = init_db()
    repo_id = conn.execute("SELECT id FROM repos WHERE name = ?", (name,)).fetchone()[0]
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="t", repo_id=repo_id)
    task = {"id": task_id, "repo_id": repo_id, "run_id": run_id}

    def check(n, *, timed=True, turn_end=True):
        before = worker_push._repo_unexamined(conn, repo_id)
        left = {f"refs/heads/n{i}" for i in range(n)}
        worker_push._settle_unexamined(
            conn, task, "origin", before, left, timed=timed, seconds=120, turn_end=turn_end
        )

    def said():
        return len(_all_events(worker_push.FORGE_CHECK_BEHIND))

    check(10)
    check(5, turn_end=False)  # a launch read drained some
    check(20)
    check(15, turn_end=False)
    assert said() == 0
    check(30)
    assert said() == 1, "three turn ends rose, each spending its budget"
    check(40)
    assert said() == 1, "said once"

    check(0, timed=False)  # the record empties
    check(10)
    check(20, timed=False)  # rose, but the budget was not spent: the run starts again
    check(30)
    check(40)
    assert said() == 1
    check(50)
    assert said() == 2, "a new run after the record emptied is said again"
    check(50)  # did not rise
    check(60)
    check(70)
    assert said() == 2
