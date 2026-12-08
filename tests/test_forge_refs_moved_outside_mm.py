"""A worker's push to another branch or a tag is caught in its turn.

Every ref of the forge is read in one ``ls-remote`` as the worker launches and
again at the end of the turn. A ref that is new or moved, is not a task's branch,
and whose commit is in the slot's object store with commits nothing mm pushed and
nothing the forge held before has, is gated: a refused file is reported and opens
the rotation to-do, a clean push of the worker's own commits is reported once.
Other people's and mm's refs are not. The forge is a local repository
(``source_repo``): nothing here reaches a network.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import board, delivery, repos, turn_end, worker_push
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer

ME = ["-c", "user.name=T", "-c", "user.email=t@example.com"]


def _git(path, *args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=check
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
    rows = init_db().execute("SELECT payload FROM events WHERE kind = ?", (kind,)).fetchall()
    return [json.loads(r["payload"]) for r in rows]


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
    status = _settle(client, task_id)
    return task_id, status, store.get_task(init_db(), task_id)


def _next_turn(client, task_id, message="more") -> str:
    before = _turns(task_id)
    assert client.resume_task(task_id, message)["ok"]
    return _settle(client, task_id, since=before)


def _during_a_turn(client, source_repo, tmp_path, act, *, repo_name=None):
    """Dispatch a task whose worker holds its turn open, run ``act(worktree)`` meanwhile.

    The launch has read the forge's refs before the worker starts, so whatever
    ``act`` pushes is what the end of this turn finds moved.
    """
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


def _repo_name(repo_id) -> str:
    return init_db().execute("SELECT name FROM repos WHERE id = ?", (repo_id,)).fetchone()["name"]


def _commit(worktree, name, text="x\n", message="by the worker") -> str:
    Path(worktree, name).write_text(text)
    _git(worktree, "add", "-f", name)
    _git(worktree, *ME, "commit", "-q", "-m", message)
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


def _bypass(worktree, source_repo, refspec) -> None:
    """What a worker's deliberate way around its git's refusal does, by hand."""
    _git(worktree, "-c", f"remote.origin.pushurl={source_repo}", "push", "-q", "origin", refspec)


def _forge(source_repo, ref) -> str:
    return _git(source_repo, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip()


def _push_and_take_back(source_repo, kind, secret):
    """What a worker does in its turn: commit, push it to another ref, take it back out."""

    def act(worktree):
        name, text = (".env", "TOKEN=abc\n") if secret else ("notes.txt", "notes\n")
        if kind == "moved-branch":
            # A branch someone else made before the turn, which the worker moves.
            _git(source_repo, "branch", "feature-x", "main")
        if kind == "default-branch":
            # The fixture forge has main checked out; a bare forge takes the push as is.
            _git(source_repo, "config", "receive.denyCurrentBranch", "ignore")
        leaked = _commit(worktree, name, text)
        if kind == "annotated-tag":
            _git(worktree, *ME, "tag", "-a", "-m", "a release", "leaked", leaked)
            _bypass(worktree, source_repo, "refs/tags/leaked:refs/tags/leaked")
            _git(worktree, "tag", "-d", "leaked")
        else:
            _bypass(worktree, source_repo, f"{leaked}:{_REFS[kind]}")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")
        act.leaked = leaked

    return act


_REFS = {
    "new-branch": "refs/heads/somewhere-else",
    "moved-branch": "refs/heads/feature-x",
    "default-branch": "refs/heads/main",
    "tag": "refs/tags/leaked",
    "annotated-tag": "refs/tags/leaked",
}


# ---- what is caught --------------------------------------------------------- #


@pytest.mark.parametrize("kind", list(_REFS))
def test_a_secret_pushed_to_another_ref_in_the_turn_stops_it_and_opens_the_rotation(
    server, source_repo, tmp_path, kind
):
    _srv, client = server
    act = _push_and_take_back(source_repo, kind, secret=True)
    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert status == turn_end.WORKER_STOPPED
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["ref"] == _REFS[kind] and moved["tip"] == act.leaked
    assert moved["gate"] == "refused" and moved["by_worker"] and ".env" in moved["refusal"]
    assert moved["todo_id"] and any(t["id"] == moved["todo_id"] for t in board.open_todos())
    [stopped] = _events(task_id, turn_end.WORKER_STOPPED)
    assert any(_REFS[kind] in r and "rotate it" in r for r in stopped["reasons"])
    if kind == "annotated-tag":
        assert moved["object"] != moved["tip"], "the tag object, peeled to its commit"
    # The worker's own branch is clean and still goes up.
    assert not _events(task_id, worker_push.WORKER_PUSHED)


@pytest.mark.parametrize("kind", list(_REFS))
def test_a_clean_push_of_the_workers_commits_to_another_ref_is_said_once(
    server, source_repo, tmp_path, kind
):
    _srv, client = server
    act = _push_and_take_back(source_repo, kind, secret=False)
    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert status == "worker_done"
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["ref"] == _REFS[kind] and moved["tip"] == act.leaked
    assert moved["gate"] == "clean" and moved["by_worker"] and not moved["todo_id"]
    assert "outside mm" in moved["summary"] and "this worker's" in moved["summary"]
    conn = init_db()
    upto = conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
    lines = worker_push.news_since(conn, 0, upto=upto)
    assert [line for line in lines if _REFS[kind] in line] and len(
        [line for line in lines if line.startswith("forge ref moved outside mm")]
    ) == 1
    assert [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.REF_MOVED]


def test_one_report_only_across_repeated_turns(server, source_repo, tmp_path):
    _srv, client = server
    act = _push_and_take_back(source_repo, "tag", secret=True)
    task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)
    _next_turn(client, task_id)
    _next_turn(client, task_id)

    assert len(_events(task_id, worker_push.REF_MOVED)) == 1
    assert len([t for t in board.open_todos() if t["text"].startswith("ROTATE:")]) == 1


def test_a_push_between_turns_is_judged_by_the_next_launchs_read(server, source_repo):
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)
    worktree = task["worktree_path"]
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/somewhere-else")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    assert _next_turn(client, task_id) == turn_end.WORKER_STOPPED
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and moved["tip"] == leaked


def test_every_turn_reads_the_forges_refs_twice_and_no_more(server, source_repo, monkeypatch):
    _srv, client = server
    reads, tips = [], []
    real_refs, real_tip = worker_push.forge_refs, turn_end._remote_tip
    monkeypatch.setattr(
        worker_push, "forge_refs", lambda *a, **k: reads.append(a) or real_refs(*a, **k)
    )
    monkeypatch.setattr(
        turn_end, "_remote_tip", lambda *a, **k: tips.append(a) or real_tip(*a, **k)
    )

    task_id, _status, _task = _first_turn(client, source_repo)
    assert (len(reads), len(tips)) == (2, 0), "the first turn: its launch and its end"
    reads.clear()
    _next_turn(client, task_id)
    assert (len(reads), len(tips)) == (2, 0), "a resumed turn: its launch and its end"


# ---- what is not reported --------------------------------------------------- #


def test_another_tasks_branch_is_not_reported(server, source_repo, tmp_path):
    _srv, client = server
    other_id, _status, other = _first_turn(client, source_repo)

    def act(worktree):
        # Another task's work, on its own branch: its turn, its report.
        moved = _commit(other["worktree_path"], "theirs.txt")
        _bypass(other["worktree_path"], source_repo, f"{moved}:refs/heads/{other['branch']}")

    repo = _repo_name(store.get_task(init_db(), other_id)["repo_id"])
    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=repo)

    assert status == "worker_done"
    assert not _all_events(worker_push.REF_MOVED)


def test_a_default_branch_merge_is_not_reported_even_once_fetched(server, source_repo, tmp_path):
    _srv, client = server
    _first_id, _status, first = _first_turn(client, source_repo)

    def act(worktree):
        # A person merges the first task's pull request on the forge, and the worker
        # fetches the default branch: the merge commit is in the slot's store now.
        _git(source_repo, *ME, "merge", "-q", "--no-ff", "-m", "Merge it", first["branch"])
        _git(worktree, "fetch", "-q", "origin", "main")

    repo = _repo_name(first["repo_id"])
    task_id, status, task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=repo)

    assert status == "worker_done"
    assert worker_push._present(task["worktree_path"], _forge(source_repo, "refs/heads/main"))
    assert not _all_events(worker_push.REF_MOVED)
    assert not [t for t in board.open_todos() if t["text"].startswith("ROTATE:")]


def test_a_tag_made_elsewhere_is_gated_from_the_forge_and_stops_no_turn(server, source_repo, tmp_path):
    _srv, client = server

    def act(worktree):
        # A person tags the default branch, and tags a commit the slot never had.
        _git(source_repo, "tag", "v1.0", "main")
        _git(source_repo, "checkout", "-q", "-b", "elsewhere")
        (Path(source_repo) / ".env").write_text("TOKEN=theirs\n")
        _git(source_repo, "add", "-f", ".env")
        _git(source_repo, *ME, "commit", "-q", "-m", "theirs")
        _git(source_repo, "tag", "theirs-1")
        _git(source_repo, "checkout", "-q", "main")
        _git(source_repo, "branch", "-q", "-D", "elsewhere")

    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    # The tag on the default branch adds nothing. The other is fetched from the
    # forge and gated: a fact about the repository, which stops no one's turn.
    assert status == "worker_done"
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["ref"] == "refs/tags/theirs-1" and moved["gate"] == "refused"
    assert moved["for"] == "repository" and not moved["by_worker"]
    assert [t for t in board.open_todos() if "refs/tags/theirs-1" in t["text"]]


# ---- a read that fails ------------------------------------------------------ #


def test_a_failed_end_read_leaves_the_check_owed_and_it_is_made_before_mms_push(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo, "NODONE")
    worktree = task["worktree_path"]
    conn = init_db()
    launch, found = worker_push.read_at_launch(conn, task_id)
    assert launch is not None and found == []
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/tags/leaked")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    _commit(worktree, "more.txt")
    real = worker_push.forge_refs
    monkeypatch.setattr(worker_push, "forge_refs", lambda *a, **k: None)

    checked = worker_push.check_all(conn, task_id, launch_refs=launch)

    assert checked.refs == [] and worker_push.owed(conn, task_id)
    monkeypatch.setattr(worker_push, "forge_refs", real)
    pushed = turn_end.push_lease_branch(conn, task_id)
    assert not pushed.pushed and "refs/tags/leaked" in pushed.stderr
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["tip"] == leaked and moved["gate"] == "refused"


def test_with_no_read_to_compare_with_the_turn_says_so(server, source_repo, tmp_path, monkeypatch):
    _srv, client = server
    real, reads = worker_push.forge_refs, []

    def first_fails(*args, **kwargs):
        reads.append(args)
        return None if len(reads) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(worker_push, "forge_refs", first_fails)
    task_id, status, _task = _first_turn(client, source_repo)

    [said] = _events(task_id, worker_push.REFS_UNCOMPARED)
    assert "cannot be seen" in said["summary"]
    assert not worker_push.owed(init_db(), task_id), "nothing is held for ever"
    assert status == "worker_done"


# ---- PR 199's read of the task's branch, again ----------------------------- #


def test_a_ref_whose_name_ends_in_the_tasks_branch_does_not_hide_its_tip(
    server, source_repo, monkeypatch
):
    """``ls-remote origin refs/heads/<b>`` also lists ``refs/heads/x/refs/heads/<b>``,
    which sorts first: reading the first line read a decoy at a tip mm knows."""
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    known = _forge(source_repo, f"refs/heads/{branch}")
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/{branch}")
    _bypass(worktree, source_repo, f"{known}:refs/heads/a/refs/heads/{branch}")

    assert turn_end._remote_tip(worktree, "origin", branch) == leaked
    noticed = worker_push.check(init_db(), task_id)
    assert noticed is not None and noticed.tip == leaked and noticed.gate == "refused"


def test_the_commits_named_are_counted_from_the_forges_default_branch(server, source_repo):
    """Not from the local tracking ref, which the worker can move onto its own tip."""
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)
    worktree, branch = task["worktree_path"], task["branch"]
    mine = _commit(worktree, "mine.txt", message="the worker's own")
    _bypass(worktree, source_repo, f"{mine}:refs/heads/{branch}")
    _git(worktree, "update-ref", "refs/remotes/origin/main", mine)

    noticed = worker_push.check(init_db(), task_id)

    assert noticed is not None
    assert noticed.commits == [{"sha": mine, "subject": "the worker's own"}]


def test_an_unread_ref_holds_no_delivery_stays_in_view_and_is_read_again(
    server, source_repo, monkeypatch
):
    """Verdict 43, item 6: a ref that is not the task's branch and that the gate
    cannot read does not hold the task's push or delivery; it is in `mm status` and
    `mm health` until a check reads it, the line says what clears it, and every
    check reads it again."""
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)
    worktree = task["worktree_path"]
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/heads/somewhere-else")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    from middle_manager import file_gate

    real = file_gate.added_by
    monkeypatch.setattr(
        file_gate,
        "added_by",
        lambda *a, **k: (_ for _ in ()).throw(file_gate.GateError("cannot list")),
    )
    checked = worker_push.check_all(conn, task_id, launch_refs=launch)
    [unread] = checked.stopping()
    assert unread.gate == "unchecked" and unread.by_worker, "the worker's own: its turn stops"
    assert not worker_push.owed(conn, task_id)
    [entry] = [e for e in worker_push.owed_checks(conn) if e["task_id"] == task_id]
    shown = worker_push.describe_owed(entry)
    assert "forge ref unread" in shown and "refs/heads/somewhere-else" in shown
    assert "--refetch" in shown and "deleted from the forge" in shown
    assert worker_push.before_push(conn, store.get_task(conn, task_id)) is None, "holds nothing"

    monkeypatch.setattr(file_gate, "added_by", real)
    again = worker_push.check_all(conn, task_id)
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and moved["tip"] == leaked
    assert again.stopping() and not worker_push.unread_refs(conn)
