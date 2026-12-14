"""The heartbeat and the status surfaces tell the truth.

Findings from reading main where two merged changes meet, and from two end-to-end
runs of it in isolation (2026-12-04), each a test here that fails without its fix:

- a resumed task that ended `worker_stopped` or `blocked` dropped off the heartbeat,
  so its pull request's merge was never recorded;
- a look (`mm watch --once`) wrote what it saw, and `mm status` then stopped naming
  a merge that was on the forge and not in mm;
- a merge was recorded without comparing the head that merged with the one that was
  reviewed, and a merge killed between its call and its own comparison left nothing
  to compare with; a merge call that timed out read "forge refused";
- with no supervisor running, nothing said so, and the hint named the blocking
  `mm supervisor serve`;
- after `mm watch --stop` with a listener alive, status told you to arm a listener
  that then refused; `mm wait` on a run that does not exist waited out its timeout
  and exited 0; status printed an app URL nothing answered on; `mm run` kept saying
  a task stopped after it finished;
- a worker no supervisor watched stayed `in_progress` after it died, and a
  `finishing` row whose recorder was gone woke no `mm wait`;
- `mm wait` said "all terminal" just before a queued steer restarted the task;
- a worktree removed under a task was said by nothing.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime

import pytest

from conftest import approve_pinned, graphql_prs
from middle_manager import cli, daemon, gh_stack, merge_card, stack_merge, stacks, watch
from middle_manager.state import init_db, store
from middle_manager.supervisor import procs
from middle_manager.supervisor.core import Supervisor
from middle_manager.supervisor.server import SupervisorServer
from test_gh_stack import FakeGh, _events, _install, _no_sleep, _stack

REVIEWED = "1" * 40
OTHER = "f" * 40
MERGE = "a" * 40


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    return init_db()


def _task(conn, tmp_path, branch: str, status: str, *, pr: bool = True) -> int:
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title=f"work on {branch}")
    worktree = tmp_path / f"wt-{branch.replace('/', '-')}"
    worktree.mkdir(parents=True, exist_ok=True)
    store.update_task_fields(conn, task_id, branch=branch, worktree_path=str(worktree))
    if pr:
        store.append_event(
            conn,
            kind="delivered",
            payload={
                "task_id": task_id,
                "head_sha": REVIEWED,
                "pr_url": "https://example.com/acme/widgets/pull/779",
            },
            run_id=run_id,
            task_id=task_id,
        )
    store.set_task_status(conn, task_id, status)
    return task_id


def _forge(monkeypatch, *, state: str = "MERGED", head: str | None = REVIEWED) -> list:
    calls: list[list[str]] = []
    row = {
        "number": 779,
        "state": state,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "baseRefName": "main",
    }
    if state == "MERGED":
        row.update(mergedAt="2026-12-04T18:00:00Z", mergeCommit={"oid": MERGE})
    if head is not None:
        row["headRefOid"] = head

    def run_gh(args, cwd=None):
        calls.append(list(args))
        if args[1] == "graphql":
            return (0, graphql_prs(args, [row], [{"name": "Unit", "bucket": "pass"}]))
        if args[1] == "list":
            return (0, json.dumps([row]))
        return (0, json.dumps([{"name": "Unit", "bucket": "pass"}]))

    monkeypatch.setattr(watch, "_run_gh", run_gh)
    return calls


# --------------------------------------------------------------------------- #
# I3: every recorded pull request is watched until its merge is recorded
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("status", ["worker_stopped", "blocked", "in_progress"])
def test_a_resumed_task_keeps_its_pull_request_on_the_heartbeat(
    home, tmp_path, monkeypatch, status
) -> None:
    """Delivered, resumed for a follow-up, and the turn ended stopped or blocked (or is
    still running): the pull request merges on the forge, and the heartbeat records it."""
    conn = home
    task_id = _task(conn, tmp_path, "harness/follow-up", status)
    approve_pinned(conn, task_id, REVIEWED)
    _forge(monkeypatch)

    snap = watch.tick(conn)
    assert [e["task_id"] for e in snap["prs"]] == [task_id]
    assert store.get_task(conn, task_id)["merged_sha"] == MERGE
    assert "recorded merged" in watch.render(snap)


@pytest.mark.parametrize("status", ["closed", "cancelled"])
def test_a_closed_or_cancelled_task_is_not_asked_about(home, tmp_path, monkeypatch, status):
    conn = home
    _task(conn, tmp_path, "harness/abandoned", status)
    calls = _forge(monkeypatch)
    assert watch.tick(conn)["prs"] == []
    assert calls == []
    assert watch.duties(conn) == []


# --------------------------------------------------------------------------- #
# I6: a look writes nothing, and an unrecorded merge is a duty until recorded
# --------------------------------------------------------------------------- #


def test_a_look_writes_nothing_and_names_the_unrecorded_merge(home, tmp_path, monkeypatch):
    conn = home
    task_id = _task(conn, tmp_path, "harness/landed", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    _forge(monkeypatch)
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)

    out = io.StringIO()
    assert watch.run(interval=1, once=True, out=out) == 0
    line = out.getvalue()
    assert merge_card.observed(conn, task_id) == {}, "a look recorded what it saw"
    assert not store.get_task(conn, task_id)["merged_sha"]
    assert f"merged on the forge, not recorded in mm: task {task_id}" in line


def test_a_merge_last_seen_on_the_forge_stays_a_duty_until_it_is_recorded(
    home, tmp_path, monkeypatch
) -> None:
    from middle_manager import delivery

    conn = home
    task_id = _task(conn, tmp_path, "harness/landed", "delivered")
    merge_card.record_observation(conn, task_id, {"pr": 779, "state": "MERGED", "ci": "none"})
    assert f"merged on the forge, not recorded in mm: task {task_id}" in watch.duties(conn)

    delivery.record_merged(task_id, MERGE)
    assert watch.duties(conn) == []


# --------------------------------------------------------------------------- #
# 920 / 925: a merge is compared with the reviewed head before it is recorded
# --------------------------------------------------------------------------- #


def _unchecked_events(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ?",
        (task_id, stack_merge.UNCHECKED_MERGE_EVENT),
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


@pytest.mark.parametrize("head", [OTHER, None], ids=["another-head", "no-head-reported"])
def test_a_merge_at_a_head_nobody_reviewed_is_said_once_and_not_recorded(
    home, tmp_path, monkeypatch, head
) -> None:
    """A merge queue or Bitbucket window: the pull request merged at a head the review
    never saw. The heartbeat does not mark the task delivered; it says so loudly, once,
    as an event that wakes `mm wait`, and names it until a person records it."""
    conn = home
    task_id = _task(conn, tmp_path, "harness/queued", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    _forge(monkeypatch, head=head)
    run_id = store.get_task(conn, task_id)["run_id"]

    first = watch.tick(conn)
    second = watch.tick(conn)
    assert not store.get_task(conn, task_id)["merged_sha"], "an unchecked merge was recorded"
    assert first["recorded_merges"] == [] and second["recorded_merges"] == []
    assert len(_unchecked_events(conn, task_id)) == 1, "said more than once"
    assert stack_merge.UNCHECKED_MERGE_EVENT in [
        e["kind"] for e in store.actionable_events(conn, run_id)
    ]
    line = watch.render(second)
    assert f"NOT RECORDED: task {task_id} PR #779" in line
    assert f"`mm deliver {task_id} --merged {MERGE}`" in line
    assert watch.is_idle(second) is False
    # Said, it waits on a person, not on a tick: no longer a duty, and `mm status` and
    # `mm health` say it on every look until it is recorded.
    assert not any(f"task {task_id}" in duty for duty in watch.duties(conn))
    assert any(f"task {task_id}" in said for said in watch.standing_unchecked_merges(conn))


def test_a_merge_at_a_head_mms_own_update_made_is_recorded(home, tmp_path, monkeypatch):
    conn = home
    task_id = _task(conn, tmp_path, "harness/updated", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    store.append_event(
        conn,
        kind="pr_branch_updated",
        payload={"task_id": task_id, "pr": 779, "from": REVIEWED, "to": "2" * 40},
        task_id=task_id,
    )
    _forge(monkeypatch, head="2" * 40)
    watch.tick(conn)
    assert store.get_task(conn, task_id)["merged_sha"] == MERGE


def test_a_merge_killed_before_its_own_comparison_is_compared_by_the_heartbeat(
    mm_home, source_repo, monkeypatch
) -> None:
    """The merge call ran and the process died before it compared and recorded. The
    intent written before the call carries the checked head, and the heartbeat compares
    what merged with it: the same head is recorded, another is not."""
    ids, branches = _stack(source_repo, 2)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    forge = fake.forge

    def killed_after_merging(argv, *, cwd=None):
        reply = forge(argv, cwd=cwd)
        if argv[1:3] == ["pr", "merge"]:
            raise KeyboardInterrupt  # the process is killed once the forge merged
        return reply

    monkeypatch.setattr(stacks, "_run_forge", killed_after_merging)
    with pytest.raises(KeyboardInterrupt):
        stack_merge.merge_stack(ids[0], layer_by_layer=True, sleep=_no_sleep)
    conn = init_db()
    intent = _events(stack_merge.MERGE_INTENT_EVENT, ids[0])
    assert intent and intent[-1]["checked_head"] == f"{101:040x}"
    assert not store.get_task(conn, ids[0])["merged_sha"]

    def heartbeat_sees(head: str) -> None:
        entry = {
            "known": True,
            "pr": 101,
            "state": "MERGED",
            "merged": True,
            "merge_commit": MERGE,
            "head": head,
            "ci": "none",
            "failing": [],
        }
        monkeypatch.setattr(
            watch,
            "_lookup_prs",
            lambda branches, cwd: {
                "entries": {b: dict(entry) for b in branches},
                "trouble": None,
                "rate": {},
            },
        )
        watch.tick(conn)

    heartbeat_sees(OTHER)
    assert not store.get_task(conn, ids[0])["merged_sha"]
    assert _unchecked_events(conn, ids[0])[-1]["checked"] == f"{101:040x}"
    heartbeat_sees(f"{101:040x}")
    assert store.get_task(conn, ids[0])["merged_sha"] == MERGE


def test_a_stack_merge_that_lands_an_unchecked_head_records_nothing(
    mm_home, source_repo, monkeypatch
) -> None:
    ids, branches = _stack(source_repo, 2)
    fake = FakeGh(branches)
    _install(monkeypatch, fake)
    stack = fake.stack

    def racing_stack(argv, *, cwd=None, slug=None):
        if argv[2] == "merge":
            fake.prs[branches[1]]["headRefOid"] = OTHER
        return stack(argv, cwd=cwd, slug=slug)

    monkeypatch.setattr(gh_stack, "_run", racing_stack)
    result = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    conn = init_db()
    assert "ALREADY MERGED AT AN UNCHECKED HEAD" in (result.stopped or "")
    assert not store.get_task(conn, ids[1])["merged_sha"], "the unchecked layer was recorded"
    assert store.get_task(conn, ids[0])["merged_sha"], "the checked layer is recorded"
    for task_id in ids:
        assert _events(stack_merge.MERGE_INTENT_EVENT, task_id), "no intent before the call"


def test_a_layer_merged_at_an_unchecked_head_is_not_recorded(mm_home, source_repo, monkeypatch):
    ids, branches = _stack(source_repo, 1)
    fake = FakeGh(branches)
    _install(monkeypatch, fake, with_stack=False)
    forge = fake.forge

    def queued(argv, *, cwd=None):
        reply = forge(argv, cwd=cwd)
        if argv[1:3] == ["pr", "merge"]:
            fake.prs[branches[0]]["headRefOid"] = OTHER  # a queue merged a later head
        return reply

    monkeypatch.setattr(stacks, "_run_forge", queued)
    result = stack_merge.merge_stack(ids[0], layer_by_layer=True, sleep=_no_sleep)
    assert "ALREADY MERGED AT AN UNCHECKED HEAD" in (result.stopped or "")
    assert result.merged == []
    assert not store.get_task(init_db(), ids[0])["merged_sha"]


# --------------------------------------------------------------------------- #
# 918: a merge call that timed out is read back before anything is said
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("landed", [True, False], ids=["merged-anyway", "still-open"])
def test_a_merge_call_that_timed_out_reads_the_pull_request_again(
    mm_home, source_repo, monkeypatch, landed
) -> None:
    ids, branches = _stack(source_repo, 1)
    fake = FakeGh(branches)
    _install(monkeypatch, fake, with_stack=False)
    forge = fake.forge

    def slow(argv, *, cwd=None):
        if argv[1:3] == ["pr", "merge"]:
            if landed:
                forge(argv, cwd=cwd)
            return subprocess.CompletedProcess(
                argv, stacks.FORGE_TIMEOUT_CODE, "", "gh did not answer within 120s"
            )
        return forge(argv, cwd=cwd)

    monkeypatch.setattr(stacks, "_run_forge", slow)
    result = stack_merge.merge_stack(ids[0], layer_by_layer=True, sleep=_no_sleep)
    said = result.stopped or ""
    assert "forge refused" not in said
    if landed:
        assert [m["task_id"] for m in result.merged] == [ids[0]]
        assert store.get_task(init_db(), ids[0])["merged_sha"]
    else:
        assert "did not answer within 120s" in said and "still open" in said
        assert not store.get_task(init_db(), ids[0])["merged_sha"]


# --------------------------------------------------------------------------- #
# 925: the tree proof over a real remote, the whole chain
# --------------------------------------------------------------------------- #


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout.strip()


def _commit(repo: str, parent: str, name: str) -> str:
    _git(repo, "checkout", "-q", "--detach", parent)
    with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
        fh.write(name + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def test_an_update_and_the_merge_after_it_hold_over_a_real_remote(
    mm_home, source_repo, monkeypatch, tmp_path
) -> None:
    """No faked proof: `gh pr update-branch` makes a real merge commit on a local bare
    repository standing in for the forge; mm fetches it, computes the clean merge itself,
    records it as its own update, and the next `mm stack merge` merges that head."""
    from conftest import make_git_repo

    bare = str(tmp_path / "forge.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
    author = make_git_repo(tmp_path / "author")
    main0 = _git(author, "rev-parse", "HEAD")
    lower = _commit(author, main0, "lower.txt")
    upper = _commit(author, lower, "upper.txt")
    lower2 = _commit(author, lower, "lower2.txt")  # the layer below moved on, reviewed
    _git(
        author,
        "push",
        "-q",
        bare,
        f"{main0}:refs/heads/main",
        f"{lower2}:refs/heads/stack/l1",
        f"{upper}:refs/heads/stack/l2",
    )

    ids, branches = _stack(source_repo, 2)
    conn = init_db()
    approve_pinned(conn, ids[0], lower2)
    approve_pinned(conn, ids[1], upper)
    store.update_task_fields(conn, ids[1], base_sha=lower)
    fake = FakeGh(branches)
    fake.prs[branches[0]]["headRefOid"] = lower2
    fake.prs[branches[1]]["headRefOid"] = upper
    fake.prs[branches[1]]["mergeStateStatus"] = "BEHIND"
    _install(monkeypatch, fake)
    monkeypatch.setattr(stack_merge, "_clean_merge", REAL_CLEAN_MERGE)
    monkeypatch.setattr(stack_merge, "_forge_remote", lambda task: "realforge")
    base = gh_stack.repo_context(conn, store.get_task(conn, ids[1])).cwd
    subprocess.run(["git", "-C", base, "remote", "add", "realforge", bare], check=True)
    forge = fake.forge

    def update_branch_for_real(argv, *, cwd=None):
        if argv[1:3] == ["pr", "update-branch"]:
            fake.calls.append(argv[1:])
            _git(author, "checkout", "-q", "--detach", upper)
            _git(author, "merge", "-q", "--no-ff", "--no-edit", lower2)
            made = _git(author, "rev-parse", "HEAD")
            _git(author, "push", "-q", "-f", bare, f"{made}:refs/heads/stack/l2")
            fake.prs[branches[1]]["headRefOid"] = made
            fake.prs[branches[1]]["mergeStateStatus"] = "CLEAN"
            return subprocess.CompletedProcess(argv, 0, "", "")
        return forge(argv, cwd=cwd)

    monkeypatch.setattr(stacks, "_run_forge", update_branch_for_real)
    first = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    assert "Nothing was merged" in (first.stopped or ""), first.stopped
    made = fake.prs[branches[1]]["headRefOid"]
    assert _events("pr_branch_updated", ids[1])[-1]["to"] == made, "the real proof refused"

    second = stack_merge.merge_stack(ids[1], sleep=_no_sleep)
    assert second.stopped is None, second.stopped
    assert [m["task_id"] for m in second.merged] == ids
    assert store.get_task(init_db(), ids[1])["merged_sha"]


REAL_CLEAN_MERGE = stack_merge._clean_merge


# --------------------------------------------------------------------------- #
# 925: approving with uncommitted changes says so
# --------------------------------------------------------------------------- #


def test_approving_with_uncommitted_changes_says_the_approval_does_not_cover_them(
    mm_home, source_repo, capsys
) -> None:
    from middle_manager.review import head_sha

    conn = init_db()
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="dirty")
    base = head_sha(source_repo)
    head = _commit(source_repo, base, "work.txt")
    store.update_task_fields(conn, task_id, worktree_path=source_repo, branch="main", base_sha=base)
    store.set_task_status(conn, task_id, "worker_done")
    assert cli.main(["review", "approve", str(task_id), "--head", head]) == 0
    assert "uncommitted" not in capsys.readouterr().out

    with open(os.path.join(source_repo, "README.md"), "a", encoding="utf-8") as fh:
        fh.write("an edit nobody committed\n")
    assert cli.main(["review", "approve", str(task_id), "--head", head]) == 0
    out = capsys.readouterr().out
    assert "1 file(s) with uncommitted changes that this approval does not cover" in out


# --------------------------------------------------------------------------- #
# E1 / U5: a supervisor that is not running is said first, with the one command
# --------------------------------------------------------------------------- #

NOT_RUNNING = "supervisor: not running — start it with `mm supervisor start`"


@pytest.mark.integration
def test_every_status_surface_says_first_that_no_supervisor_runs(mm_home, capsys) -> None:
    init_db()
    for argv in (["status"], ["health"], ["doctor"]):
        code = cli.main(argv)
        out = capsys.readouterr().out
        assert out.splitlines()[0] == NOT_RUNNING, (argv, out)
        if argv == ["doctor"]:
            assert code == 1, "a supervisor that is not running is a failed doctor check"
            assert "supervisor: [FAILED] not running" in out


@pytest.mark.integration
def test_a_running_supervisor_is_not_said_and_doctor_passes_that_check(mm_home, capsys):
    server = SupervisorServer()
    server.start_background()
    try:
        for argv in (["status"], ["health"]):
            cli.main(argv)
            assert NOT_RUNNING not in capsys.readouterr().out
        cli.main(["doctor"])
        out = capsys.readouterr().out
        assert NOT_RUNNING not in out and "supervisor: [ok] answering" in out
    finally:
        server.stop()


def test_the_unavailable_hint_names_start_not_the_blocking_serve(mm_home) -> None:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    with pytest.raises(SupervisorUnavailable) as raised:
        SupervisorClient().ping(timeout=1)
    assert "`mm supervisor start`" in str(raised.value)
    assert "serve" not in str(raised.value)


def test_the_heartbeat_says_once_that_the_supervisor_is_not_running(home, monkeypatch):
    monkeypatch.setattr(watch, "supervisor_down", lambda: NOT_RUNNING)
    out = io.StringIO()
    naps: list[float] = []

    def sleep(_seconds: float) -> None:
        naps.append(_seconds)
        if len(naps) == 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=300, out=out, sleep=sleep)
    assert out.getvalue().count(NOT_RUNNING) == 1, out.getvalue()

    for _ in range(2):  # a look says it every time
        look = io.StringIO()
        watch.run(interval=1, once=True, out=look)
        assert NOT_RUNNING in look.getvalue()


# --------------------------------------------------------------------------- #
# E2: the heartbeat hint matches the state, and --stop ends the listener
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_with_a_listener_and_no_heartbeat_status_names_detach_and_stop_ends_it(
    mm_home, capsys
) -> None:
    init_db()
    listener = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        time.sleep(0.1)
        daemon.write_pid_file(watch.FOLLOWER, listener.pid)
        line = watch.heartbeat_line(owed=watch.Owed(in_flight=True))
        assert "`mm watch --detach` starts it" in line, line
        assert "--follow" not in line

        assert cli.main(["watch", "--stop"]) == 0
        out = capsys.readouterr().out
        assert f"listener stopped (pid {listener.pid})" in out
        listener.wait(timeout=10)
        assert daemon.running_pid(watch.FOLLOWER) is None
        assert "arm `mm watch --follow`" in watch.heartbeat_line(owed=watch.Owed(in_flight=True))
    finally:
        if listener.poll() is None:
            listener.kill()


# --------------------------------------------------------------------------- #
# E3: wait refuses a run that does not exist; no URL nothing answers on; mm run
# --------------------------------------------------------------------------- #


@pytest.fixture
def server(mm_home):
    srv = SupervisorServer()
    srv.start_background()
    yield srv
    srv.stop()


@pytest.mark.serial
@pytest.mark.integration
def test_waiting_on_a_run_that_does_not_exist_is_refused_at_once(server, capsys) -> None:
    started = time.monotonic()
    code = cli.main(["wait", "999", "--timeout", "5"])
    elapsed = time.monotonic() - started
    printed = capsys.readouterr()
    assert code == 1, printed
    assert elapsed < 3, printed
    assert "run 999 not found" in printed.err, printed


def test_status_prints_no_app_url_when_the_app_is_off_or_not_running(mm_home, monkeypatch):
    from middle_manager import config

    init_db()
    monkeypatch.delenv(config.APP_SWITCH_ENV, raising=False)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    cli.main(["status"])  # no supervisor: the app runs inside it
    assert "app:     not running" in out.getvalue()
    assert "http://" not in out.getvalue()

    monkeypatch.setenv(config.APP_SWITCH_ENV, "off")
    out.truncate(0)
    out.seek(0)
    cli.main(["status"])
    assert "app:     off (turned off by" in out.getvalue()
    assert "http://" not in out.getvalue()


@pytest.mark.integration
def test_mm_run_says_a_stop_only_while_the_task_is_still_stopped(server, capsys) -> None:
    conn = init_db()
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="stopped then finished")
    stopped = {"task_id": task_id, "summary": "worker stopped before done: tests not run"}
    store.append_event(conn, kind="worker_stopped", payload=stopped, run_id=run_id, task_id=task_id)
    store.set_task_status(conn, task_id, "worker_stopped")
    assert cli.main(["run", str(run_id)]) == 0
    assert "worker stopped before done" in capsys.readouterr().out

    store.append_event(
        conn, kind="worker_done", payload={"task_id": task_id}, run_id=run_id, task_id=task_id
    )
    store.set_task_status(conn, task_id, "worker_done")
    assert cli.main(["run", str(run_id)]) == 0
    assert "worker stopped before done" not in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# U4: a dead worker no supervisor watches is marked needs_recovery by the tick
# --------------------------------------------------------------------------- #


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    return proc.pid


def _live(request) -> subprocess.Popen:
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    request.addfinalizer(proc.kill)
    threading.Thread(target=proc.wait, daemon=True).start()
    time.sleep(0.1)
    return proc


def _orphan(conn, pid: int | None, *, started: str | None = None, **row) -> tuple[int, int]:
    """A task `in_progress` whose runner row an earlier supervisor left."""
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="left behind")
    store.set_task_status(conn, task_id, "in_progress")
    runner = f"old-{task_id}"
    store.register_runner(conn, runner_id=runner, task_id=task_id, provider="fake")
    store.update_runner(conn, runner, pid=pid, pid_started=started, status="running", **row)
    return run_id, task_id


def _errors(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'error'", (task_id,)
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


def _tick(server: SupervisorServer) -> None:
    server._tick_health()


def test_the_tick_marks_a_dead_unwatched_worker_and_wakes_wait(mm_home) -> None:
    conn = init_db()
    run_id, task_id = _orphan(conn, _dead_pid(), started="Thu Dec  3 00:00:00 2026")
    server = SupervisorServer()
    _tick(server)
    assert store.get_task(conn, task_id)["status"] == "needs_recovery"
    assert len(_errors(conn, task_id)) == 1
    woke = server.supervisor.wait_actionable(run_id, timeout=1)
    assert [e["kind"] for e in woke["actionable"]] == ["error"], woke
    snap = watch.tick(conn)
    assert (task_id, "needs_recovery") in [(r["id"], r["status"]) for r in snap["needs_me"]]


def test_the_tick_marks_a_finishing_row_whose_recorder_is_gone(mm_home) -> None:
    conn = init_db()
    run_id, task_id = _orphan(
        conn,
        _dead_pid(),
        started="Thu Dec  3 00:00:00 2026",
        phase=store.FINISHING,
        phase_at=datetime.now(UTC).isoformat(),
        phase_owner_pid=_dead_pid(),
        phase_owner_started="Thu Dec  3 00:00:00 2026",
    )
    server = SupervisorServer()
    _tick(server)
    assert store.get_task(conn, task_id)["status"] == "needs_recovery"
    (said,) = _errors(conn, task_id)
    assert "being recorded by a supervisor that is gone" in said["summary"]
    woke = server.supervisor.wait_actionable(run_id, timeout=1)
    assert woke["actionable"] and not woke.get("timed_out"), woke


def test_the_tick_never_relaunches_and_leaves_a_queued_steer_queued(mm_home) -> None:
    conn = init_db()
    _run_id, task_id = _orphan(conn, _dead_pid(), started="Thu Dec  3 00:00:00 2026")
    store.append_event(
        conn,
        kind="steer",
        payload={"task_id": task_id, "mode": "checkpoint_pending", "message": "also this"},
        task_id=task_id,
    )
    server = SupervisorServer()
    _tick(server)
    _tick(server)
    assert store.get_task(conn, task_id)["status"] == "needs_recovery"
    kinds = [
        r["kind"]
        for r in conn.execute("SELECT kind FROM events WHERE task_id = ?", (task_id,)).fetchall()
    ]
    assert "resumed" not in kinds and "steer_applied" not in kinds
    assert server.supervisor._pending_checkpoint_steers(conn, task_id)


def test_two_ticks_at_once_write_one_status_and_one_event(mm_home) -> None:
    conn = init_db()
    _run_id, task_id = _orphan(conn, _dead_pid(), started="Thu Dec  3 00:00:00 2026")
    sup = Supervisor()
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def mark() -> None:
        try:
            barrier.wait()
            sup.mark_orphans()
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=mark) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    assert store.get_task(conn, task_id)["status"] == "needs_recovery"
    assert len(_errors(conn, task_id)) == 1


def test_a_tick_during_a_drain_marks_nothing(mm_home) -> None:
    conn = init_db()
    _run_id, task_id = _orphan(conn, _dead_pid(), started="Thu Dec  3 00:00:00 2026")
    server = SupervisorServer()
    server.supervisor._stopping.set()
    _tick(server)
    assert store.get_task(conn, task_id)["status"] == "in_progress"
    assert _errors(conn, task_id) == []


def test_rows_from_older_code_are_marked_only_when_provably_gone(mm_home, request) -> None:
    """A row an older supervisor wrote has no start time. A live process on it cannot be
    proven either way, so it is left for a person (`mm health` names it); a pid that is
    gone is gone whatever wrote the row. A live worker proven by its start time is left."""
    conn = init_db()
    alive = _live(request)
    _r, unproven = _orphan(conn, alive.pid)
    _r, gone = _orphan(conn, _dead_pid())
    proven_proc = _live(request)
    _r, proven = _orphan(conn, proven_proc.pid, started=procs.process_started(proven_proc.pid))
    _tick(SupervisorServer())
    assert store.get_task(conn, unproven)["status"] == "in_progress"
    assert store.get_task(conn, proven)["status"] == "in_progress"
    assert store.get_task(conn, gone)["status"] == "needs_recovery"
    assert alive.poll() is None and proven_proc.poll() is None, "a live process was signalled"


def test_the_heartbeat_itself_never_marks_a_runner_row(home) -> None:
    """The CLI's heartbeat cannot see a supervisor's threads (an older supervisor's least
    of all), so it never decides a worker is gone: only the supervisor's tick does."""
    conn = home
    _run_id, task_id = _orphan(conn, _dead_pid(), started="Thu Dec  3 00:00:00 2026")
    watch.tick(conn)
    assert store.get_task(conn, task_id)["status"] == "in_progress"
    assert store.live_runners_for_task(conn, task_id)


def test_a_steer_on_a_worker_no_runner_here_watches_says_when_it_travels(mm_home, request) -> None:
    conn = init_db()
    alive = _live(request)
    _r, task_id = _orphan(conn, alive.pid)
    store.update_task_fields(conn, task_id, provider="fake")
    reply = Supervisor().steer_task(task_id, "one more thing")
    assert reply["mode"] == "checkpoint_pending"
    assert "travels when the task is next resumed" in reply["note"]
    assert "delivered when the current turn ends" not in reply["note"]


# --------------------------------------------------------------------------- #
# U6: wait is not "all terminal" while a queued steer is about to restart a task
# --------------------------------------------------------------------------- #


def test_a_task_about_to_restart_by_itself_is_not_terminal(mm_home) -> None:
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="finishing a turn")
    store.set_task_status(conn, task_id, "worker_done")
    sup = Supervisor()
    assert sup._all_terminal(run_id) is True

    store.append_event(
        conn,
        kind="steer",
        payload={"task_id": task_id, "mode": "checkpoint_pending", "message": "second pass"},
        run_id=run_id,
        task_id=task_id,
    )
    # The turn just ended; its runner thread is about to resume with the steer.
    release = threading.Event()
    thread = threading.Thread(target=release.wait, daemon=True)
    thread.start()
    sup._threads[task_id] = thread
    try:
        assert sup._all_terminal(run_id) is False
        woke = sup.wait_actionable(run_id, timeout=0.3)
        assert woke.get("all_terminal") is not True, woke
    finally:
        release.set()
        thread.join(timeout=5)
    # No thread here will send it: it travels with the next resume, and the run is settled.
    assert sup._all_terminal(run_id) is True

    # A continuation a refusal deferred is retried every minute: not settled either.
    store.append_event(
        conn,
        kind="continuation_deferred",
        payload={"task_id": task_id, "kind": "answer", "reason": "pool full"},
        run_id=run_id,
        task_id=task_id,
    )
    assert sup._all_terminal(run_id) is False


# --------------------------------------------------------------------------- #
# A worktree removed under a task is said once, with what to run
# --------------------------------------------------------------------------- #


def test_a_worktree_removed_under_a_task_is_said_once_with_what_to_run(home, tmp_path):
    conn = home
    task_id = _task(conn, tmp_path, "harness/vanished", "worker_done", pr=False)
    path = store.get_task(conn, task_id)["worktree_path"]
    store.add_lease(
        conn,
        lease_id="lease-1",
        repo_id=None,
        task_id=task_id,
        branch="harness/vanished",
        worktree_path=path,
        base_sha=None,
        backend="git",
    )
    store.update_task_fields(conn, task_id, lease_id="lease-1")
    assert watch.render(watch.tick(conn)).count("is gone") == 0

    os.rmdir(path)
    first = watch.render(watch.tick(conn, since_event_id=watch.max_event_id(conn)))
    cursor = watch.max_event_id(conn)
    assert f"task {task_id}'s worktree {path} is gone" in first
    assert f"`mm resume {task_id}` rebuilds it" in first
    second = watch.tick(conn, since_event_id=cursor)
    assert "is gone" not in watch.render(second), "said twice"
    rows = conn.execute(
        "SELECT COUNT(*) FROM events WHERE task_id = ? AND kind = ?",
        (task_id, watch.WORKTREE_MISSING_EVENT),
    ).fetchone()[0]
    assert rows == 1
    assert watch.WORKTREE_MISSING_EVENT in store.ACTIONABLE_KINDS

    out = io.StringIO()  # a look says the one that stands, and writes nothing
    watch.run(interval=1, once=True, out=out)
    assert f"task {task_id}'s worktree {path} is gone" in out.getvalue()


# --------------------------------------------------------------------------- #
# Verdict 30: nothing starts a task the tick marked; a person's resume carries the queue
# --------------------------------------------------------------------------- #


def _until(predicate, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("timed out waiting")


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def _typed(conn, task_id: int, kind: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


def _finished_task(source_repo) -> tuple[Supervisor, int]:
    from middle_manager import repos

    added = repos.add_repo(source_repo)
    sup = Supervisor()
    task_id = sup.dispatch_task(
        repo=added.name, title="real task", instructions="do it", provider="fake"
    )["task_id"]
    _until(lambda: _status(task_id) == "worker_done")
    _until(lambda: not store.live_runners_for_task(init_db(), task_id))
    return sup, task_id


def _settle(task_id: int) -> None:
    _until(lambda: _status(task_id) != "in_progress", timeout=30)
    _until(lambda: not store.live_runners_for_task(init_db(), task_id), timeout=30)
    time.sleep(0.3)
    _until(lambda: not store.live_runners_for_task(init_db(), task_id), timeout=30)


@pytest.mark.integration
def test_the_tick_that_marks_an_orphan_never_relaunches_it_through_a_deferred_steer(
    mm_home, source_repo
) -> None:
    """A steer queued under an earlier supervisor whose delivery was refused (deferred,
    retried every minute), then that supervisor and its worker died. The tick marks the
    task needs_recovery and does not resume it; the person's `mm resume` carries the steer."""
    first, task_id = _finished_task(source_repo)
    first.STOP_DRAIN_SECONDS = 0.0
    first.shutdown()
    conn = init_db()
    run_id = store.get_task(conn, task_id)["run_id"]
    store.set_task_status(conn, task_id, "in_progress")
    runner = f"old-{task_id}"
    store.register_runner(conn, runner_id=runner, task_id=task_id, provider="fake")
    store.update_runner(
        conn, runner, pid=_dead_pid(), pid_started="Thu Dec  3 00:00:00 2026", status="running"
    )
    steer = store.append_event(
        conn,
        kind="steer",
        payload={"task_id": task_id, "mode": "checkpoint_pending", "message": "also this"},
        run_id=run_id,
        task_id=task_id,
    )
    store.append_event(
        conn,
        kind="continuation_deferred",
        payload={
            "task_id": task_id,
            "kind": "steer",
            "reason": "worker capacity is full",
            "reason_code": "capacity",
            "steer_events": [steer],
        },
        run_id=run_id,
        task_id=task_id,
    )
    resumed_before = len(_typed(conn, task_id, "resumed"))
    server = SupervisorServer()
    _tick(server)
    _tick(server)
    assert _status(task_id) == "needs_recovery"
    assert _typed(conn, task_id, "resumed")[resumed_before:] == [], "the tick relaunched it"
    assert server.supervisor._all_terminal(run_id) is True, "nothing restarts it by itself"

    server.supervisor.resume_task(task_id)  # what `mm resume N` runs
    try:
        carried = _typed(conn, task_id, "resumed")[-1]
        assert steer in (carried.get("steer_events") or []), carried
        assert "also this" in (carried.get("message") or "")
    finally:
        _settle(task_id)


def test_an_automatic_launch_never_starts_a_task_that_needs_recovery(mm_home) -> None:
    from middle_manager.supervisor.core import LaunchRefused

    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="needs a person")
    store.set_task_status(conn, task_id, "needs_recovery")
    sup = Supervisor()
    with pytest.raises(LaunchRefused) as refused:
        sup.resume_task(task_id, "go", continuation={"steer_events": []}, plan_gate=False)
    assert refused.value.code == "needs_recovery"
    sup._defer_continuation(
        conn, task_id=task_id, run_id=run_id, kind="steer", reason="x", reason_code="worktree"
    )
    assert _typed(conn, task_id, "continuation_deferred") == [], "a deferral a tick retries"


# --------------------------------------------------------------------------- #
# Verdict 30 M2: the command the worktree line names works after `rm -rf`
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_resume_after_rm_rf_clears_the_stale_registration_and_says_so(mm_home, source_repo) -> None:
    import shutil

    sup, task_id = _finished_task(source_repo)
    conn = init_db()
    path = store.get_task(conn, task_id)["worktree_path"]
    shutil.rmtree(path)  # removed outside mm; git still lists it
    line = watch.render(watch.tick(conn, announce=False))
    assert f"`mm resume {task_id}` rebuilds it from its branch" in line
    reply = sup.resume_task(task_id, "carry on")
    try:
        rebuilt = reply["worktree_rebuilt"]
        assert rebuilt["stale_registration_cleared"] is True
        assert "stale registration was cleared" in rebuilt["summary"]
    finally:
        _settle(task_id)


def test_the_worktree_line_names_mm_answer_for_a_blocked_task() -> None:
    said = watch.describe_missing_worktree({"task_id": 7, "status": "blocked", "path": "/x"})
    assert "`mm answer 7 --answer" in said and "`mm resume 7`" not in said


def test_a_worktree_gone_again_at_the_same_path_is_said_again(home, tmp_path) -> None:
    conn = home
    task_id = _task(conn, tmp_path, "harness/twice", "worker_done", pr=False)
    path = store.get_task(conn, task_id)["worktree_path"]
    store.add_lease(
        conn,
        lease_id="lease-2",
        repo_id=None,
        task_id=task_id,
        branch="harness/twice",
        worktree_path=path,
        base_sha=None,
        backend="git",
    )
    store.update_task_fields(conn, task_id, lease_id="lease-2")
    os.rmdir(path)
    watch.tick(conn)
    watch.tick(conn)
    assert len(_typed(conn, task_id, watch.WORKTREE_MISSING_EVENT)) == 1
    os.mkdir(path)
    watch.tick(conn)
    os.rmdir(path)
    watch.tick(conn)
    assert len(_typed(conn, task_id, watch.WORKTREE_MISSING_EVENT)) == 2


# --------------------------------------------------------------------------- #
# Verdict 30 M3: a half-reported merge is read again, not cached
# --------------------------------------------------------------------------- #


def test_a_merge_reported_without_its_merge_commit_is_read_again(home, tmp_path, monkeypatch):
    conn = home
    task_id = _task(conn, tmp_path, "harness/half", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    row = {
        "number": 779,
        "state": "MERGED",
        "mergedAt": "2026-12-04T18:00:00Z",
        "mergeCommit": None,
        "headRefOid": REVIEWED,
        "baseRefName": "main",
    }
    monkeypatch.setattr(
        watch,
        "_run_gh",
        lambda args, cwd=None: (0, graphql_prs(args, [row])),
    )
    settled: dict = {}
    snap = watch.tick(conn, settled_prs=settled)
    settled = watch.settled_index(settled, snap["prs"])
    assert not store.get_task(conn, task_id)["merged_sha"]
    assert settled == {}, "a half answer was cached"
    row["mergeCommit"] = {"oid": MERGE}
    watch.tick(conn, settled_prs=settled)
    assert store.get_task(conn, task_id)["merged_sha"] == MERGE


# --------------------------------------------------------------------------- #
# Verdict 30 M4: the accepted heads follow the review history, newest word last
# --------------------------------------------------------------------------- #


def _review(conn, task_id: int, verdict: str, head: str) -> None:
    conn.execute(
        "INSERT INTO reviews (task_id, base_sha, head_sha, verdict, findings, note, created_at)"
        " VALUES (?, ?, ?, ?, '', '', '2026-12-04T03:00:00+00:00')",
        (task_id, "1" * 40, head, verdict),
    )
    conn.commit()
    store.append_event(
        conn,
        kind="review_requested" if verdict == "changes_requested" else "reviewed",
        payload={"task_id": task_id, "verdict": verdict, "head_sha": head, "pinned": True},
        task_id=task_id,
    )


def test_an_old_merge_intent_does_not_outlive_a_later_review(home, tmp_path) -> None:
    conn = home
    task_id = _task(conn, tmp_path, "harness/second-thoughts", "worker_done")
    approve_pinned(conn, task_id, REVIEWED)
    store.append_event(
        conn,
        kind=stack_merge.MERGE_INTENT_EVENT,
        payload={"task_id": task_id, "pr": 779, "checked_head": REVIEWED, "how": "merge"},
        task_id=task_id,
    )
    assert stack_merge.accepted_heads(conn, task_id) == {REVIEWED}
    _review(conn, task_id, "changes_requested", REVIEWED)
    assert stack_merge.accepted_heads(conn, task_id) == set()
    _review(conn, task_id, "approved", "2" * 40)  # a different head approved later
    assert stack_merge.accepted_heads(conn, task_id) == {"2" * 40}, "the old intent counted"


# --------------------------------------------------------------------------- #
# Verdict 30 ruling: NOT RECORDED is said when first seen, then at most hourly
# --------------------------------------------------------------------------- #


def test_the_heartbeat_says_an_unrecorded_merge_once_then_hourly_and_looks_always(
    home, tmp_path, monkeypatch, capsys
) -> None:
    conn = home
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)
    task_id = _task(conn, tmp_path, "harness/loud", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    _forge(monkeypatch, head=OTHER)
    out = io.StringIO()
    naps: list[float] = []

    def sleep(_seconds: float) -> None:
        naps.append(_seconds)
        if len(naps) == 12:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=300, out=out, sleep=sleep)
    assert out.getvalue().count("NOT RECORDED") == 1, out.getvalue()
    assert len(_unchecked_events(conn, task_id)) == 1

    # An hour on, it is said again, with how long it has stood.
    item = {
        "task_id": task_id,
        "pr": 779,
        "unchecked": True,
        "merged_head": OTHER,
        "since": "2026-12-04T00:00:00+00:00",
    }
    base = {"in_flight": [], "needs_me": [], "new_events": {}, "pr_changes": [], "prs": []}
    said: dict = {}
    first = {**base, "unrecorded_merges": [item]}
    watch._pace_unrecorded(first, said, 100.0)
    soon = {**base, "unrecorded_merges": [item]}
    watch._pace_unrecorded(soon, said, 200.0)
    later = {**base, "unrecorded_merges": [item]}
    watch._pace_unrecorded(later, said, 100.0 + watch.UNRECORDED_REMINDER_SECONDS)
    assert [len(s["unrecorded_merges"]) for s in (first, soon, later)] == [1, 0, 1]
    assert soon["idle"] is True
    assert "NOT RECORDED (standing" in watch._describe_unchecked(later["unrecorded_merges"][0])

    for _ in range(2):  # a look, status and health say it every time
        look = io.StringIO()
        watch.run(interval=1, once=True, out=look)
        assert "NOT RECORDED" in look.getvalue()
        assert "records it)" not in look.getvalue()
        cli.main(["status"])
        assert "NOT RECORDED" in capsys.readouterr().out
        cli.main(["health"])
        assert "NOT RECORDED" in capsys.readouterr().out


def test_recording_the_merge_by_hand_closes_its_to_do(home, tmp_path, monkeypatch) -> None:
    from middle_manager import board, delivery

    conn = home
    task_id = _task(conn, tmp_path, "harness/by-hand", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    _forge(monkeypatch, head=OTHER)
    watch.tick(conn)
    assert any("UNCHECKED HEAD" in t["text"] for t in board.open_todos(conn))
    delivery.record_merged(task_id, MERGE)
    assert not any("UNCHECKED HEAD" in t["text"] for t in board.open_todos(conn))
    assert watch.standing_unchecked_merges(conn) == []


# --------------------------------------------------------------------------- #
# Verdict 30 low items
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_doctor_calls_a_busy_supervisor_busy_not_stopped(mm_home, capsys) -> None:
    import socket

    from middle_manager.supervisor.server import default_socket_path

    init_db()
    path = default_socket_path()
    if os.path.exists(path):
        os.unlink(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen(8)  # accepts, never answers
    try:
        assert cli.main(["doctor"]) == 1
        out = capsys.readouterr().out
        assert "did not answer" in out.splitlines()[0]
        assert "supervisor: [FAILED] did not answer" in out
        assert "not running — `mm supervisor start`" not in out
    finally:
        sock.close()
        os.unlink(path)


def test_a_dead_row_beside_a_live_worker_of_the_same_task_marks_nothing(mm_home, request):
    conn = init_db()
    _run_id, task_id = _orphan(conn, _dead_pid(), started="Thu Dec  3 00:00:00 2026")
    alive = _live(request)
    store.register_runner(conn, runner_id="old-live", task_id=task_id, provider="fake")
    store.update_runner(
        conn,
        "old-live",
        pid=alive.pid,
        pid_started=procs.process_started(alive.pid),
        status="running",
    )
    _tick(SupervisorServer())
    assert _status(task_id) == "in_progress"
    assert _errors(conn, task_id) == []
    assert [r["id"] for r in store.live_runners_for_task(conn, task_id)] == ["old-live"]


@pytest.mark.integration
def test_a_blocked_task_its_thread_is_about_to_answer_is_not_all_terminal(
    mm_home, source_repo, monkeypatch
) -> None:
    from middle_manager import decisions, repos

    added = repos.add_repo(source_repo)
    sup = Supervisor()
    conn = init_db()
    decisions.record_decision(conn, question="which database?", answer="postgres", scope="global")
    seen: list[bool] = []
    real = sup._maybe_auto_answer

    def look_then_answer(spec, question):
        seen.append(sup._all_terminal(spec.run_id))
        return real(spec, question)

    monkeypatch.setattr(sup, "_maybe_auto_answer", look_then_answer)
    task_id = sup.dispatch_task(
        repo=added.name, title="asks", instructions="ASK:which database?", provider="fake"
    )["task_id"]
    _until(lambda: bool(seen))
    _until(lambda: bool(_typed(init_db(), task_id, "resumed")))
    try:
        assert seen[0] is False
    finally:
        _settle(task_id)


def test_the_quiet_line_names_a_merge_that_stands_not_recorded_and_a_script_exits_naming_it(
    home, tmp_path, monkeypatch
) -> None:
    """Verdict 31: the hourly pacing makes a tick with no reminder due idle, but the line
    that says so must not claim plain "idle" while one stands. A merge the tick has said
    it will not record waits on a person, not a tick (verdict 70), so `--exit-when-idle`
    exits, and its exit line still names it."""
    conn = home
    monkeypatch.setattr(watch, "supervisor_down", lambda: None)
    task_id = _task(conn, tmp_path, "harness/standing", "delivered")
    approve_pinned(conn, task_id, REVIEWED)
    _forge(monkeypatch, head=OTHER)
    out = io.StringIO()
    naps: list[float] = []

    def sleep(_seconds: float) -> None:
        naps.append(_seconds)
        if len(naps) == 6:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=300, out=out, sleep=sleep)
    quiet = [line for line in out.getvalue().splitlines() if "watch quiet" in line]
    assert quiet, out.getvalue()
    assert "idle; 1 merge stands not recorded, see `mm status`" in quiet[0], quiet[0]

    # Said once as NOT RECORDED, it is no duty (watch.ticks_owed): a script's heartbeat
    # exits, and its exit line still names it.
    assert not watch.ticks_owed(conn)
    out = io.StringIO()
    naps.clear()
    assert watch.run(interval=300, out=out, sleep=sleep, exit_when_idle=True) == 0
    last = out.getvalue().splitlines()[-1]
    assert "idle; 1 merge stands not recorded, see `mm status`; watch exiting" in last, last
