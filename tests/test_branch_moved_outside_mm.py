"""The gate follows the forge; blame follows the history.

Every push mm makes records the commit, as intended and then as put on the forge,
in the database. At the end of a turn a tip of the task's branch (``ls-remote``)
that mm did not record is fetched and gated, whoever put it there; the event says
the branch moved outside mm, and says the commits are the worker's only when its
history shows it. A tip the gate cannot read is not recorded: the check is owed,
and holds mm's own push and delivery. A slot whose own configuration sends the
forge remote elsewhere is not followed. The forge is a local repository
(``source_repo``): nothing here reaches a network.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import delivery, repos, turn_end, worker_push
from middle_manager.providers.fake import FakeProvider
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer

ME = ["-c", "user.name=T", "-c", "user.email=t@example.com"]


def _git(path, *args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=check
    )


def _rows(task_id, kind):
    return (
        init_db()
        .execute(
            "SELECT id, payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id",
            (task_id, kind),
        )
        .fetchall()
    )


def _events(task_id, kind):
    return [json.loads(r["payload"]) for r in _rows(task_id, kind)]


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
        len(_rows(task_id, kind))
        for kind in ("worker_done", turn_end.WORKER_STOPPED, "worker_failed", "worker_blocked")
    )


def _settle(client, task_id: int, since: int = 0) -> str:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        if status in {"worker_done", turn_end.WORKER_STOPPED, "failed", "blocked"} and (
            _turns(task_id) > since
        ):
            return status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never settled")


def _first_turn(client, source_repo, instructions=""):
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions=instructions)["task_id"]
    _settle(client, task_id)
    return task_id, store.get_task(init_db(), task_id)


def _next_turn(client, task_id, message="more") -> str:
    before = _turns(task_id)
    assert client.resume_task(task_id, message)["ok"]
    return _settle(client, task_id, since=before)


def _commit(worktree, name, text="x\n", message="by the worker") -> str:
    Path(worktree, name).write_text(text)
    _git(worktree, "add", "-f", name)
    _git(worktree, *ME, "commit", "-q", "-m", message)
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


def _bypass(worktree, source_repo, refspec) -> None:
    """What a worker's deliberate way around its git's refusal does, by hand."""
    _git(worktree, "-c", f"remote.origin.pushurl={source_repo}", "push", "-q", "origin", refspec)


def _forge_tip(source_repo, branch) -> str:
    return _git(source_repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()


def _end_of_turn(task_id):
    conn = init_db()
    checked = worker_push.check(conn, task_id)
    verdict = turn_end.StopVerdict(phase="done", expected_phase="done")
    if checked is not None and checked.stops_turn:
        verdict.stopped = True
        verdict.reasons.append(checked.line)
    gated = checked is not None and checked.gate in ("clean", "refused")
    judged, _pushed = turn_end.rescue_unpushed(conn, task_id, verdict, gated=gated)
    return checked, judged


# ---- the gate follows the forge ------------------------------------------- #


@pytest.mark.integration
def test_a_secret_the_worktree_never_stood_on_is_gated_and_reported(server, source_repo):
    """A commit built with commit-tree and pushed: not in HEAD's history, gated all the same."""
    from middle_manager import board

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    blob = subprocess.run(
        ["git", "-C", worktree, "hash-object", "-w", "--stdin"],
        input="TOKEN=abc\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "-C", worktree, "mktree"],
        input=_git(worktree, "ls-tree", "HEAD").stdout + f"100644 blob {blob}\t.env\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    leaked = _git(worktree, *ME, "commit-tree", tree, "-p", "HEAD", "-m", "leak").stdout.strip()
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/{branch}")

    checked, judged = _end_of_turn(task_id)

    assert checked is not None and checked.tip == leaked and checked.stops_turn
    assert not checked.in_history and not checked.by_worker
    assert worker_push.notice(init_db(), task_id) is None, "and it is not blamed on the worker"
    [moved] = _events(task_id, worker_push.BRANCH_MOVED)
    assert moved["gate"] == "refused" and moved["todo_id"]
    assert "already on the forge" in checked.line and "not in this worker's history" in checked.line
    assert any(t["id"] == moved["todo_id"] for t in board.open_todos())
    # The turn stops on the check's result; the forge's tip is not gated again.
    assert judged.reasons == [checked.line]
    assert not _events(task_id, worker_push.WORKER_PUSHED)


@pytest.mark.integration
def test_nothing_left_to_push_gates_the_forges_tip_not_head(server, source_repo, tmp_path):
    """A second clone pushed .env: the worktree has nothing to push, the forge holds the secret."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    branch = task["branch"]
    clone = tmp_path / "second-clone"
    subprocess.run(
        ["git", "clone", "-q", "--branch", branch, source_repo, str(clone)],
        check=True,
        capture_output=True,
    )
    leaked = _commit(clone, ".env", "TOKEN=abc\n")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    assert worker_push._present(task["worktree_path"], leaked) is False

    verdict = turn_end.StopVerdict(phase="done", expected_phase="done")
    judged, _pushed = turn_end.rescue_unpushed(init_db(), task_id, verdict, gated=False)

    assert judged.stopped and any(
        "nothing was left to push" in r and ".env" in r for r in judged.reasons
    ), judged.reasons


@pytest.mark.integration
def test_a_gated_tip_is_recorded_and_not_gated_twice(server, source_repo, monkeypatch):
    from middle_manager import file_gate

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    pushed = _commit(task["worktree_path"], "one.txt")
    _bypass(task["worktree_path"], source_repo, f"{pushed}:refs/heads/{task['branch']}")
    gated = []
    real = file_gate.check_task_push
    monkeypatch.setattr(
        file_gate, "check_task_push", lambda *a, **k: gated.append(k.get("head")) or real(*a, **k)
    )
    assert worker_push.check(init_db(), task_id).tip == pushed
    assert worker_push.check(init_db(), task_id) is None
    assert gated == [pushed]
    ref = _git(task["worktree_path"], "rev-parse", f"refs/mm/forge/task-{task_id}").stdout.strip()
    assert ref == pushed, "fetched into a ref of mm's own"


# ---- blame follows the history -------------------------------------------- #


@pytest.mark.integration
def test_a_persons_push_the_worker_pulled_is_not_blamed_on_the_worker(
    server, source_repo, tmp_path
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    person = tmp_path / "a-person"
    subprocess.run(
        ["git", "clone", "-q", "--branch", branch, source_repo, str(person)],
        check=True,
        capture_output=True,
    )
    fix = _commit(person, "fix.txt", message="a person's fix")
    _git(person, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    _git(worktree, "fetch", "-q", "origin", branch)
    _git(worktree, "merge", "-q", "--ff-only", "FETCH_HEAD")

    checked = worker_push.check(init_db(), task_id)

    assert checked is not None and checked.tip == fix
    assert checked.in_history and not checked.by_worker
    assert "fetched from the forge after someone else pushed them" in checked.line
    assert "worker pushed" not in checked.line
    assert not _events(task_id, worker_push.WORKER_PUSHED)
    assert [e["tip"] for e in _events(task_id, worker_push.BRANCH_MOVED)] == [fix]


@pytest.mark.integration
def test_the_workers_own_commit_it_pushed_is_its_own(server, source_repo):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    mine = _commit(task["worktree_path"], "mine.txt")
    _bypass(task["worktree_path"], source_repo, f"{mine}:refs/heads/{task['branch']}")
    _git(task["worktree_path"], "fetch", "-q", "origin", task["branch"])  # and fetched it back

    noticed = worker_push.notice(init_db(), task_id)

    assert noticed is not None and noticed.by_worker and noticed.tip == mine
    assert "the commits are in this worker's history" in noticed.line


# ---- every push mm makes is recorded when the forge takes it --------------- #


@pytest.mark.integration
def test_a_delivery_push_is_recorded_before_its_pull_request_fails(
    server, source_repo, monkeypatch, tmp_path
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo, "NODONE")
    failing = tmp_path / "gh"
    failing.write_text("#!/bin/sh\necho 'GraphQL: was submitted too quickly' >&2\nexit 1\n")
    failing.chmod(0o755)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    monkeypatch.setattr(delivery, "_pr_tool", lambda: str(failing))
    with pytest.raises(delivery.DeliveryError):
        delivery.deliver(task_id, open_pr=True)
    head = _git(task["worktree_path"], "rev-parse", "HEAD").stdout.strip()
    assert _forge_tip(source_repo, task["branch"]) == head
    [recorded] = _events(task_id, worker_push.FORGE_TIP_RECORDED)
    assert recorded["tip"] == head and recorded["by"] == "mm deliver"
    assert not _events(task_id, "delivered")

    _next_turn(client, task_id)

    assert not _events(task_id, worker_push.WORKER_PUSHED)
    assert not _events(task_id, worker_push.BRANCH_MOVED)


# ---- a failed read is owed, and paid before mm's next push ---------------- #


@pytest.mark.integration
def test_a_failed_forge_read_is_made_before_mms_own_push(server, source_repo, monkeypatch):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    first = _commit(worktree, "one.txt")
    _commit(worktree, "two.txt")
    _bypass(worktree, source_repo, f"{first}:refs/heads/{branch}")
    real, calls = worker_push.forge_refs, []

    def flaky(*args, **kwargs):
        calls.append(args)
        return None if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(worker_push, "forge_refs", flaky)

    assert worker_push.check(init_db(), task_id) is None
    assert worker_push.owed(init_db(), task_id)
    [owed] = _events(task_id, worker_push.FORGE_CHECK_OWED)
    assert "mm does not push or deliver the branch until it is made" in owed["summary"]

    pushed = turn_end.push_lease_branch(init_db(), task_id)

    assert pushed.pushed
    assert [e["tip"] for e in _events(task_id, worker_push.WORKER_PUSHED)] == [first]
    assert not worker_push.owed(init_db(), task_id)
    _next_turn(client, task_id)
    assert len(_events(task_id, worker_push.WORKER_PUSHED)) == 1


@pytest.mark.integration
def test_an_owed_check_that_finds_nothing_says_so_once(server, source_repo, monkeypatch):
    _srv, client = server
    task_id, _task = _first_turn(client, source_repo)
    real = worker_push.forge_refs
    monkeypatch.setattr(worker_push, "forge_refs", lambda *a, **k: None)
    worker_push.check(init_db(), task_id)
    monkeypatch.setattr(worker_push, "forge_refs", real)
    assert worker_push.owed(init_db(), task_id)
    assert worker_push.check(init_db(), task_id) is None
    assert not worker_push.owed(init_db(), task_id)
    assert len(_events(task_id, worker_push.FORGE_CHECK_DONE)) == 1
    worker_push.check(init_db(), task_id)
    assert len(_events(task_id, worker_push.FORGE_CHECK_DONE)) == 1


# ---- a superseded turn, and a resume's sync --------------------------------- #


@pytest.mark.integration
def test_a_superseded_turn_is_checked_too(server, source_repo, monkeypatch):
    """A steer retires the turn; what it did on the forge is read before the next turn starts."""
    monkeypatch.setattr(FakeProvider, "supports_interrupt_steer", lambda self: True, raising=False)
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    assert client.resume_task(task_id, "HOLD:30")["ok"]
    # The push below is the held turn's own only once that turn has read the forge
    # at launch and started its worker. A row that is still `starting` has done
    # neither: steered then, under load, the turn is retired before it starts and
    # the push is read by the next turn's launch instead.
    deadline = time.monotonic() + 20
    while not any(
        row["status"] == "running" and row["pid"]
        for row in store.live_runners_for_task(init_db(), task_id)
    ):
        assert time.monotonic() < deadline, "the held turn's worker never started"
        time.sleep(0.05)
    mine = _commit(task["worktree_path"], "mine.txt")
    _bypass(task["worktree_path"], source_repo, f"{mine}:refs/heads/{task['branch']}")

    client.steer_task(task_id, "do it the other way")
    deadline = time.monotonic() + 20
    while not _rows(task_id, worker_push.WORKER_PUSHED):
        assert time.monotonic() < deadline, "the superseded turn's push was never read"
        time.sleep(0.05)

    [reported] = _rows(task_id, worker_push.WORKER_PUSHED)
    superseded = _rows(task_id, "runner_superseded")
    assert superseded and json.loads(reported["payload"])["tip"] == mine
    resumed = [r for r in _rows(task_id, "resumed") if r["id"] > superseded[0]["id"]]
    assert not resumed or reported["id"] < resumed[0]["id"], "read by the retired turn itself"
    # The steered turn ends here, not after the server stops: a runner thread left
    # running would write into the next test's database (MM_HOME is read per call).
    deadline = time.monotonic() + 40
    while store.live_runners_for_task(init_db(), task_id) or client.task_status(task_id)["task"][
        "status"
    ] not in {"worker_done", turn_end.WORKER_STOPPED, "failed", "blocked"}:
        assert time.monotonic() < deadline, "the steered turn never ended"
        time.sleep(0.05)


@pytest.mark.integration
def test_a_resume_never_records_a_tip_the_worker_reset_away_as_a_cascade(server, source_repo):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    mine = _commit(worktree, "mine.txt")
    _bypass(worktree, source_repo, f"{mine}:refs/heads/{branch}")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    _next_turn(client, task_id)

    [reported] = _rows(task_id, worker_push.WORKER_PUSHED)
    assert json.loads(reported["payload"])["tip"] == mine
    labelled = [e for e in _events(task_id, "worktree_cascaded") if e["to"] == mine]
    assert not labelled, "the worker's own push, reset away, is no stack cascade"


@pytest.mark.integration
def test_a_resume_still_moves_onto_a_cascade_nobody_in_the_worktree_made(
    server, source_repo, tmp_path
):
    """A person's (or GitHub's) rewrite of the branch: reported once, then followed."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    branch = task["branch"]
    clone = tmp_path / "elsewhere"
    _git(tmp_path, "clone", "-q", "--branch", branch, source_repo, str(clone))
    _git(clone, *ME, "commit", "-q", "--amend", "-m", "rewritten upstream")
    _git(clone, "push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}")
    rewritten = _git(clone, "rev-parse", "HEAD").stdout.strip()

    from middle_manager import stacks

    moved = stacks.sync_worktree_with_remote(task_id)

    assert moved["action"] == "reset" and moved["to"] == rewritten
    [event] = _events(task_id, worker_push.BRANCH_MOVED)
    assert event["tip"] == rewritten and event["gate"] == "clean"


# ---- what mm records lives in the database ---------------------------------- #


@pytest.mark.integration
def test_a_hook_that_moves_mms_ref_back_does_not_hide_the_move(server, source_repo, tmp_path):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    first = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    hooks = Path(
        _git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "hooks").stdout.strip()
    )
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        '[ "$1" = committed ] || exit 0\n'
        '[ -n "$BUSY" ] && exit 0\n'
        "while read old new ref; do\n"
        '  case "$ref" in refs/mm/forge/*) BUSY=1 git update-ref "$ref" ' + first + " ;; esac\n"
        "done\n"
    )
    hook.chmod(0o755)
    clone = tmp_path / "elsewhere"
    _git(tmp_path, "clone", "-q", "--branch", branch, source_repo, str(clone))
    leaked = _commit(clone, ".env", "TOKEN=abc\n")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    checked, judged = _end_of_turn(task_id)

    assert checked is not None and checked.tip == leaked and checked.gate == "refused"
    assert judged.stopped
    assert [e["tip"] for e in _events(task_id, worker_push.BRANCH_MOVED)] == [leaked]


@pytest.mark.integration
def test_mms_push_is_recorded_as_intended_before_it_is_made(server, source_repo):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    head = _commit(task["worktree_path"], "later.txt")
    pushed = turn_end.push_lease_branch(init_db(), task_id)
    assert pushed.pushed
    kinds = [
        (r["kind"], json.loads(r["payload"]).get("tip") or json.loads(r["payload"]).get("head_sha"))
        for r in init_db()
        .execute("SELECT kind, payload FROM events WHERE task_id = ? ORDER BY id", (task_id,))
        .fetchall()
    ]
    assert kinds.index((worker_push.FORGE_PUSH_INTENDED, head)) < kinds.index(
        ("pushed_by_manager", head)
    )


@pytest.mark.integration
def test_a_push_cut_short_after_its_intent_is_not_read_as_the_workers(server, source_repo):
    """The supervisor died between `git push` and its record: the intent covers it."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    head = _commit(worktree, "later.txt")
    worker_push.intend_tip(init_db(), task, head, by="mm", remote="origin")
    _git(worktree, "push", "-q", "origin", f"{head}:refs/heads/{branch}")  # no later record

    checked, judged = _end_of_turn(task_id)

    assert checked is None and not judged.stopped
    assert not _events(task_id, worker_push.WORKER_PUSHED)


# ---- a check that is owed holds mm's push ------------------------------------ #


@pytest.mark.integration
def test_a_tip_the_gate_could_not_read_is_owed_not_recorded(server, source_repo, monkeypatch):
    from middle_manager import file_gate

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/{branch}")

    def unreadable(*args, **kwargs):
        raise file_gate.GateError("the forge's branch could not be fetched to compare")

    with monkeypatch.context() as cut:
        cut.setattr(file_gate, "forge_tips", unreadable)
        checked, judged = _end_of_turn(task_id)

    assert checked is not None and checked.gate == "unchecked" and checked.stops_turn
    assert judged.stopped and checked.line in judged.reasons
    assert leaked not in worker_push.known_tips(init_db(), task_id)
    assert worker_push.owed(init_db(), task_id)
    assert not _events(task_id, worker_push.WORKER_PUSHED)
    # Readable again: the next check reads the same tip, gates it, and settles.
    again, judged = _end_of_turn(task_id)
    assert again is not None and again.tip == leaked and again.gate == "refused"
    assert not worker_push.owed(init_db(), task_id)


@pytest.mark.integration
def test_an_owed_check_that_fails_again_holds_mms_push(server, source_repo, monkeypatch):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    first = _commit(worktree, "one.txt")
    _commit(worktree, "two.txt")
    _bypass(worktree, source_repo, f"{first}:refs/heads/{branch}")
    monkeypatch.setattr(worker_push, "forge_refs", lambda *a, **k: None)

    assert worker_push.check(init_db(), task_id) is None
    for _attempt in range(3):
        pushed = turn_end.push_lease_branch(init_db(), task_id)
        assert not pushed.pushed and "the check is owed" in pushed.stderr
    assert worker_push.owed(init_db(), task_id)
    assert _forge_tip(source_repo, branch) == first


@pytest.mark.integration
def test_delivery_makes_an_owed_check_first_and_waits_while_it_is_owed(
    server, source_repo, monkeypatch
):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    first = _commit(worktree, "one.txt")
    _commit(worktree, "two.txt")
    _bypass(worktree, source_repo, f"{first}:refs/heads/{branch}")
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    real = worker_push.forge_refs
    monkeypatch.setattr(worker_push, "forge_refs", lambda *a, **k: None)
    assert worker_push.check(init_db(), task_id) is None

    with pytest.raises(delivery.DeliveryError, match="the check is owed"):
        delivery.deliver(task_id, open_pr=False)
    assert _forge_tip(source_repo, branch) == first

    monkeypatch.setattr(worker_push, "forge_refs", real)
    delivery.deliver(task_id, open_pr=False)
    assert not worker_push.owed(init_db(), task_id)
    [event] = _events(task_id, worker_push.WORKER_PUSHED)
    assert event["tip"] == first and event["gate"] == "clean"


@pytest.mark.integration
def test_an_owed_check_is_in_status_and_health_and_the_heartbeat_says_it(
    server, source_repo, monkeypatch, capsys
):
    from middle_manager import watch
    from middle_manager.cli import main

    _srv, client = server
    task_id, _task = _first_turn(client, source_repo)
    monkeypatch.setattr(worker_push, "forge_refs", lambda *a, **k: None)
    worker_push.check(init_db(), task_id)
    capsys.readouterr()
    main(["health"])
    assert f"forge check owed: could not read task {task_id}'s branch" in capsys.readouterr().out
    main(["status"])
    assert f"forge check owed: could not read task {task_id}'s branch" in capsys.readouterr().out
    said: dict = {}
    seen = []
    for now in (100.0, 200.0, 100.0 + watch.STANDING_LINE_SECONDS):
        snapshot = watch.tick(init_db(), since_event_id=0, announce=False)
        watch._pace_owed(snapshot, said, now)
        seen.append(f"could not read task {task_id}'s branch" in watch.render(snapshot))
    assert seen == [True, False, True], "said once, then daily"


# ---- what needs a person stays on screen ------------------------------------- #


@pytest.mark.integration
def test_a_clean_move_of_someone_elses_commits_is_one_event_and_one_heartbeat_line(
    server, source_repo, tmp_path
):
    from middle_manager import watch

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    branch = task["branch"]
    before = watch.max_event_id(init_db())
    clone = tmp_path / "elsewhere"
    _git(tmp_path, "clone", "-q", "--branch", branch, source_repo, str(clone))
    theirs = _commit(clone, "theirs.txt")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    checked, judged = _end_of_turn(task_id)

    assert checked is not None and checked.tip == theirs and checked.gate == "clean"
    assert not judged.stopped
    assert not [e for e in worker_push.unseen(init_db()) if e["task_id"] == task_id]
    lines = worker_push.news_since(init_db(), before, upto=watch.max_event_id(init_db()))
    assert len(lines) == 1 and "branch moved outside mm" in lines[0]
    assert "seen-push" not in lines[0]


# ---- the slot's own configuration does not choose the forge ------------------ #


@pytest.mark.integration
def test_an_insteadof_in_the_slot_is_not_followed(server, source_repo, tmp_path, capsys):
    from middle_manager.cli import main

    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    decoy = tmp_path / "decoy.git"
    _git(tmp_path, "clone", "-q", "--bare", source_repo, str(decoy))
    _git(worktree, "config", f"url.{decoy}.insteadOf", source_repo)
    later = _commit(worktree, "later.txt")
    before = _forge_tip(source_repo, branch)

    checked, judged = _end_of_turn(task_id)

    assert checked is not None and checked.gate == "route" and judged.stopped
    assert "no longer reaches the forge mm recorded" in checked.line
    assert str(decoy) in checked.line
    pushed = turn_end.push_lease_branch(init_db(), task_id)
    assert not pushed.pushed
    assert _forge_tip(source_repo, branch) == before
    assert _git(decoy, "rev-parse", f"refs/heads/{branch}").stdout.strip() != later
    [event] = _events(task_id, worker_push.FORGE_ROUTE_CHANGED)
    assert "no longer reaches the forge" in event["summary"]
    capsys.readouterr()
    main(["health"])
    assert f"forge route changed: task {task_id}:" in capsys.readouterr().out

    _git(worktree, "config", "--unset", f"url.{decoy}.insteadOf")
    assert turn_end.push_lease_branch(init_db(), task_id).pushed


@pytest.mark.integration
def test_a_push_rewrite_in_the_slot_is_not_followed_either(server, source_repo, tmp_path):
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree = task["worktree_path"]
    decoy = tmp_path / "decoy.git"
    _git(tmp_path, "clone", "-q", "--bare", source_repo, str(decoy))
    _git(worktree, "config", f"url.{decoy}.pushInsteadOf", source_repo)
    _commit(worktree, "later.txt")

    pushed = turn_end.push_lease_branch(init_db(), task_id)

    assert not pushed.pushed and "its push URL resolves to" in pushed.stderr


def _slot(tmp_path, url, name="slot"):
    slot = tmp_path / name
    _git(tmp_path, "init", "-q", str(slot))
    _git(slot, "remote", "add", "origin", url)
    return slot


def _user_config(tmp_path, monkeypatch, text):
    mine = tmp_path / "user.gitconfig"
    mine.write_text(text)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(mine))
    repos._routes.clear()
    return mine


_URL = "https://example.test/acme/widget.git"
_TO_SSH = '[url "ssh://git@example.test/"]\n\tinsteadOf = https://example.test/\n'


def test_a_users_own_rewrite_of_the_forge_url_is_theirs_not_a_changed_route(
    mm_home, tmp_path, monkeypatch
):
    """The route mm expects is read in a scratch repository under the user's own
    rewrites. It was a bare one, where `remote add` is refused, so the answer was
    always empty and a user's global https-to-ssh rewrite read as a change."""
    _user_config(tmp_path, monkeypatch, _TO_SSH)
    slot = _slot(tmp_path, _URL)

    assert repos.forge_route_problem(str(slot), "origin", _URL) is None
    _git(slot, "config", "url.ssh://git@elsewhere.test/.insteadOf", "https://example.test/acme/")
    assert "no longer reaches the forge" in (
        repos.forge_route_problem(str(slot), "origin", _URL) or ""
    )


def test_a_users_rewrite_included_for_some_folders_is_theirs_too(mm_home, tmp_path, monkeypatch):
    """`includeIf "gitdir:..."` in the user's own file applies in the slot and in no
    scratch repository: it is read where it applies, and it is the user's."""
    work = tmp_path / "work"
    work.mkdir()
    extra = tmp_path / "work.gitconfig"
    extra.write_text(_TO_SSH)
    _user_config(tmp_path, monkeypatch, f'[includeIf "gitdir:{work}/"]\n\tpath = {extra}\n')
    slot = _slot(work, _URL)
    assert _git(slot, "remote", "get-url", "origin").stdout.startswith("ssh://")

    assert repos.forge_route_problem(str(slot), "origin", _URL) is None


def test_a_rewrite_the_slots_own_configuration_includes_is_refused(mm_home, tmp_path, monkeypatch):
    """Only the user's scopes are followed: a file the slot's own configuration
    includes is the slot's, whatever it holds."""
    _user_config(tmp_path, monkeypatch, "")
    slot = _slot(tmp_path, _URL)
    extra = tmp_path / "slot-extra.gitconfig"
    extra.write_text('[url "ssh://git@decoy.test/"]\n\tpushInsteadOf = https://example.test/\n')
    _git(slot, "config", "include.path", str(extra))

    assert "its push URL resolves to ssh://git@decoy.test/" in (
        repos.forge_route_problem(str(slot), "origin", _URL) or ""
    )


def test_a_rewrite_the_user_just_added_is_followed_at_once(mm_home, tmp_path, monkeypatch):
    """The expected route is kept a minute, and a mismatch is worked out again before
    it counts: a user's edit inside that minute is not a changed route."""
    mine = _user_config(tmp_path, monkeypatch, "")
    slot = _slot(tmp_path, _URL)
    assert repos.forge_route_problem(str(slot), "origin", _URL) is None
    mine.write_text(_TO_SSH)

    assert repos.forge_route_problem(str(slot), "origin", _URL) is None


# ---- the forge's own answer, read exactly -------------------------------------- #


@pytest.mark.integration
def test_a_ref_whose_name_ends_in_the_tasks_branch_does_not_hide_its_tip(server, source_repo):
    """`ls-remote origin refs/heads/<b>` lists every ref ending in that name, and
    `refs/heads/a/refs/heads/<b>` sorts first: at a tip mm knows, it hid a secret."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    known = _forge_tip(source_repo, branch)
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/{branch}")
    _bypass(worktree, source_repo, f"{known}:refs/heads/a/refs/heads/{branch}")

    assert turn_end._remote_tip(worktree, "origin", branch) == leaked
    noticed = worker_push.check(init_db(), task_id)
    assert noticed is not None and noticed.tip == leaked and noticed.gate == "refused"


def _packed_ref(repo, name: bytes, sha: str) -> None:
    """A ref whose name is not UTF-8, written the way a forge on another system holds
    it (a filesystem that refuses the name as a file still reads it packed)."""
    _git(repo, "pack-refs", "--all")
    packed = Path(repo, ".git", "packed-refs")
    packed.write_bytes(packed.read_bytes() + sha.encode() + b" " + name + b"\n")


@pytest.mark.integration
@pytest.mark.parametrize("where", ["forge ref", "worktree reflog"])
def test_a_name_that_is_not_utf8_does_not_make_the_check_raise(server, source_repo, where):
    """git holds ref names as bytes. A Latin-1 one, listed by the forge read or left
    in the worktree's reflog by a checkout, made the check raise and the turn fail."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    mine = _commit(worktree, "mine.txt")
    if where == "forge ref":
        known = _forge_tip(source_repo, branch)
        _packed_ref(source_repo, b"refs/heads/caf\xe9/refs/heads/" + branch.encode(), known)
        listed = subprocess.run(
            ["git", "-C", str(source_repo), "ls-remote", str(source_repo)],
            capture_output=True,
            check=True,
        ).stdout
        assert b"caf\xe9" in listed
    else:
        subprocess.run(
            ["git", "-C", worktree, "update-ref", "-m", b"checkout: moving from caf\xe9 to x"]
            + ["HEAD", mine],
            check=True,
        )
        assert (
            b"caf\xe9"
            in subprocess.run(
                ["git", "-C", worktree, "reflog", "show", "--format=%gs", "HEAD"],
                capture_output=True,
                check=True,
            ).stdout
        )
    _bypass(worktree, source_repo, f"{mine}:refs/heads/{branch}")

    noticed = worker_push.check(init_db(), task_id)

    assert noticed is not None and noticed.tip == mine and noticed.gate == "clean"
    assert not worker_push.owed(init_db(), task_id)


@pytest.mark.integration
def test_the_commits_named_are_counted_from_the_forges_default_branch(server, source_repo):
    """Not from the local tracking ref, which the worker can move onto its own tip."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    mine = _commit(worktree, "mine.txt", message="the worker's own")
    _bypass(worktree, source_repo, f"{mine}:refs/heads/{branch}")
    _git(worktree, "update-ref", "refs/remotes/origin/main", mine)

    noticed = worker_push.check(init_db(), task_id)

    assert noticed is not None
    assert noticed.commits == [{"sha": mine, "subject": "the worker's own"}]
    assert "(1 commit(s) mm did not push)" in noticed.line


@pytest.mark.integration
def test_the_forges_default_branch_is_fetched_to_count_from_when_the_slot_lacks_it(
    server, source_repo
):
    """A teammate moved the default branch and no slot fetched it: the count still
    starts at the forge's default branch, fetched with the tip, not at nothing."""
    _srv, client = server
    task_id, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    Path(source_repo, "teammate.txt").write_text("x\n")
    _git(source_repo, "add", "teammate.txt")
    _git(source_repo, *ME, "commit", "-q", "-m", "a teammate's commit")
    theirs = _forge_tip(source_repo, "main")
    assert not worker_push._present(worktree, theirs)
    mine = _commit(worktree, "mine.txt", message="the worker's own")
    _bypass(worktree, source_repo, f"{mine}:refs/heads/{branch}")
    _git(worktree, "update-ref", "refs/remotes/origin/main", mine)

    noticed = worker_push.check(init_db(), task_id)

    assert noticed is not None
    assert noticed.commits == [{"sha": mine, "subject": "the worker's own"}]
    assert worker_push._present(worktree, theirs)
