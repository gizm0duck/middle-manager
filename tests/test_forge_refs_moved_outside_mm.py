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
import os
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import board, delivery, repos, time_budget, turn_end, worker_push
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


def _first_turn(client, source_repo, instructions="", *, repo_name=None):
    name = repo_name or repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions=instructions)["task_id"]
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
def test_one_report_only_across_repeated_turns(server, source_repo, tmp_path):
    _srv, client = server
    act = _push_and_take_back(source_repo, "tag", secret=True)
    task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)
    _next_turn(client, task_id)
    _next_turn(client, task_id)

    assert len(_events(task_id, worker_push.REF_MOVED)) == 1
    assert len([t for t in board.open_todos() if t["text"].startswith("ROTATE:")]) == 1


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
def test_a_tag_made_elsewhere_is_gated_from_the_forge_and_stops_no_turn(
    server, source_repo, tmp_path
):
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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


@pytest.mark.integration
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
    real_batch = worker_push._store_batch
    # git refuses the batch's list of what the commits add, and the tip read on its
    # own cannot list it either.
    monkeypatch.setattr(
        file_gate,
        "added_by",
        lambda *a, **k: (_ for _ in ()).throw(file_gate.GateError("cannot list")),
    )
    monkeypatch.setattr(
        worker_push,
        "_store_batch",
        lambda worktree, args, feed: (
            worker_push._Answer(b"", "failed")
            if args[0] == "diff-tree"
            else real_batch(worktree, args, feed)
        ),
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
    monkeypatch.setattr(worker_push, "_store_batch", real_batch)
    again = worker_push.check_all(conn, task_id)
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and moved["tip"] == leaked
    assert again.stopping() and not worker_push.unread_refs(conn)


# ---- verdict 43: what moved in a turn is judged from the forge -------------- #


def _start_held(client, source_repo, tmp_path, *, repo_name=None):
    release = tmp_path / f"release-{time.monotonic_ns()}"
    name = repo_name or repos.add_repo(source_repo).name
    task_id = client.dispatch_task(repo=name, title="t", instructions=f"UNTIL:{release}")["task_id"]
    deadline = time.monotonic() + 40
    while client.task_status(task_id)["task"]["status"] != "in_progress":
        assert time.monotonic() < deadline, "the worker never started"
        time.sleep(0.02)
    return task_id, release, store.get_task(init_db(), task_id)


def _common_dir(worktree) -> Path:
    out = _git(worktree, "rev-parse", "--git-common-dir").stdout.strip()
    return (Path(worktree) / out).resolve()


def _rotations():
    return [t for t in board.open_todos() if t["text"].startswith("ROTATE:")]


def _teammate_branch(source_repo, name, filename, text, base="main"):
    """A teammate pushes a branch to the forge from their own machine."""
    _git(source_repo, "checkout", "-q", "-b", name, base)
    Path(source_repo, filename).write_text(text)
    _git(source_repo, "add", "-f", filename)
    _git(source_repo, *ME, "commit", "-q", "-m", f"a teammate's {filename}")
    sha = _git(source_repo, "rev-parse", "HEAD").stdout.strip()
    _git(source_repo, "checkout", "-q", "main")
    return sha


@pytest.mark.integration
@pytest.mark.parametrize("prune", ["gc", "loose-object"])
def test_a_secret_pushed_then_pruned_from_the_slot_is_fetched_from_the_forge_and_gated(
    server, source_repo, tmp_path, prune
):
    _srv, client = server

    def act(worktree):
        leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        _bypass(worktree, source_repo, f"{leaked}:refs/tags/leaked")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")
        _git(worktree, "reflog", "expire", "--expire=now", "--all")
        if prune == "gc":
            _git(worktree, "gc", "-q", "--prune=now")
        else:
            (_common_dir(worktree) / "objects" / leaked[:2] / leaked[2:]).unlink()
        assert not worker_push._present(worktree, leaked)
        act.leaked = leaked

    task_id, status, task = _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["tip"] == act.leaked and moved["gate"] == "refused"
    assert len(_rotations()) == 1
    # Fetched into mm's own refs to be read, and those refs are gone again.
    assert not _git(task["worktree_path"], "for-each-ref", "refs/mm/forge-refs").stdout.strip()


@pytest.mark.integration
@pytest.mark.parametrize("what", ["blob", "tree"])
def test_a_tag_on_a_blob_or_a_tree_is_gated_as_that_object(server, source_repo, tmp_path, what):
    _srv, client = server

    def act(worktree):
        Path(worktree, ".env").write_text(KEY if what == "blob" else "TOKEN=abc\n")
        if what == "blob":
            sha = _git(worktree, "hash-object", "-w", ".env").stdout.strip()
        else:
            _git(worktree, "add", "-f", ".env")
            sha = _git(worktree, "write-tree").stdout.strip()
            _git(worktree, "rm", "-q", "--cached", ".env")
        Path(worktree, ".env").unlink()
        _bypass(worktree, source_repo, f"{sha}:refs/tags/leaked")
        act.sha = sha

    _task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["object_kind"] == what and moved["tip"] == act.sha
    assert moved["gate"] == "refused" and status == "worker_done"


KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"


@pytest.mark.integration
def test_a_ref_under_refs_pull_is_judged_on_a_forge_that_does_not_reserve_it(
    server, source_repo, tmp_path
):
    _srv, client = server

    def act(worktree):
        leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        _bypass(worktree, source_repo, f"{leaked}:refs/pull/7/head")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["ref"] == "refs/pull/7/head" and moved["gate"] == "refused"
    assert status == turn_end.WORKER_STOPPED


def test_only_a_forge_known_to_make_them_has_its_pull_and_merge_request_refs_skipped():
    assert worker_push.reserved_prefixes("https://github.com/acme/widget.git") == ("refs/pull/",)
    assert worker_push.reserved_prefixes("git@github.com:acme/widget.git") == ("refs/pull/",)
    assert worker_push.reserved_prefixes("ssh://git@gitlab.com/acme/w.git") == (
        "refs/merge-requests/",
    )
    assert worker_push.reserved_prefixes("ssh://git@git.example.test/acme/widget.git") == ()
    assert worker_push.reserved_prefixes(None) == ()


@pytest.mark.integration
def test_a_private_key_whose_blob_was_deleted_from_the_slot_is_read_not_called_clean(
    server, source_repo, tmp_path
):
    _srv, client = server

    def act(worktree):
        leaked = _commit(worktree, "notes.txt", KEY)
        blob = _git(worktree, "rev-parse", f"{leaked}:notes.txt").stdout.strip()
        _bypass(worktree, source_repo, f"{leaked}:refs/heads/somewhere-else")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")
        (_common_dir(worktree) / "objects" / blob[:2] / blob[2:]).unlink()

    task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and "private key" in moved["refusal"]


def test_the_gate_never_calls_a_content_it_could_not_read_clean(source_repo):
    from middle_manager import file_gate

    missing = file_gate.Added(path="notes.txt", blob="0" * 40)
    with pytest.raises(file_gate.Unread) as unread:
        file_gate.check_added([missing], str(source_repo), file_gate.rules_for(None))
    assert unread.value.missing == ["0" * 40]


@pytest.mark.integration
def test_a_force_push_over_a_default_branch_the_slot_lacks_is_not_gated_against_itself(
    server, source_repo, tmp_path
):
    _srv, client = server
    _git(source_repo, "config", "receive.denyCurrentBranch", "ignore")
    task_id, _status, task = _first_turn(client, source_repo)
    worktree = task["worktree_path"]
    Path(source_repo, "teammate.txt").write_text("x\n")
    _git(source_repo, "add", "teammate.txt")
    _git(source_repo, *ME, "commit", "-q", "-m", "a teammate's commit")
    theirs = _forge(source_repo, "refs/heads/main")
    release = tmp_path / "release"
    before = _turns(task_id)
    assert client.resume_task(task_id, f"UNTIL:{release}")["ok"]
    deadline = time.monotonic() + 40
    while client.task_status(task_id)["task"]["status"] != "in_progress":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert not worker_push._present(worktree, theirs)
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"+{leaked}:refs/heads/main")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    release.write_text("go\n")
    status = _settle(client, task_id, since=before)

    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["ref"] == "refs/heads/main" and moved["gate"] == "refused"
    assert status == turn_end.WORKER_STOPPED


@pytest.mark.integration
@pytest.mark.parametrize("ending", ["delivered", "closed"])
def test_another_tasks_branch_is_judged_whatever_that_task_is(
    server, source_repo, tmp_path, monkeypatch, ending
):
    from middle_manager import lifecycle

    _srv, client = server
    other_id, _status, other = _first_turn(client, source_repo)
    if ending == "delivered":
        monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
        delivery.deliver(other_id, open_pr=False)
    else:
        lifecycle.close_task(other_id, "not wanted")

    def act(worktree):
        mine = _git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        _git(worktree, "checkout", "-q", "--detach", "HEAD")
        leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        _bypass(worktree, source_repo, f"+{leaked}:refs/heads/{other['branch']}")
        _git(worktree, "checkout", "-q", mine)
        act.leaked = leaked

    repo = _repo_name(other["repo_id"])
    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=repo)

    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["ref"] == f"refs/heads/{other['branch']}" and moved["tip"] == act.leaked
    assert moved["gate"] == "refused" and moved["by_worker"]
    assert status == turn_end.WORKER_STOPPED, "its own commits: the pusher's turn stops"


@pytest.mark.integration
@pytest.mark.parametrize("how", ["deleted", "rewritten"])
def test_a_kept_read_gone_or_altered_is_said_and_shown_until_seen(server, source_repo, how):
    _srv, client = server
    task_id, _status, _task = _first_turn(client, source_repo)
    kept = worker_push.refs_path(task_id)
    if how == "deleted":
        kept.unlink()
    else:
        kept.write_bytes(kept.read_bytes() + b"0" * 40 + b"\trefs/tags/x\n")

    _next_turn(client, task_id)

    [said] = _events(task_id, worker_push.REFS_UNCOMPARED)
    assert said["lost"] == ("gone" if how == "deleted" else "altered")
    conn = init_db()
    assert [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.REFS_UNCOMPARED]
    worker_push.mark_seen(conn, task_id)
    assert not [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.REFS_UNCOMPARED]


@pytest.mark.integration
def test_a_turn_whose_supervisor_died_is_compared_when_its_orphan_is_reaped(server, source_repo):
    from middle_manager.supervisor.core import Supervisor

    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)
    worktree = task["worktree_path"]
    conn = init_db()
    worker_push.read_at_launch(conn, task_id)  # what the turn's launch kept
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/tags/leaked")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    gone = subprocess.Popen(["true"])
    gone.wait()
    store.register_runner(conn, runner_id="r-gone", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-gone", pid=gone.pid, status="running")
    store.set_task_status(conn, task_id, "in_progress")

    Supervisor().reconcile()

    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["tip"] == leaked and moved["gate"] == "refused"


@pytest.mark.integration
def test_a_slow_forge_holds_a_launch_for_the_launch_reads_own_limit(
    server, source_repo, monkeypatch
):
    _srv, client = server
    task_id, _status, _task = _first_turn(client, source_repo)
    seen = []
    real = worker_push.forge_refs
    monkeypatch.setattr(
        worker_push,
        "forge_refs",
        lambda *a, **k: seen.append(k.get("timeout")) or real(*a, **k),
    )

    worker_push.read_at_launch(init_db(), task_id)

    assert seen == [worker_push.LAUNCH_READ_SECONDS] and worker_push.LAUNCH_READ_SECONDS == 30


def _url_repo(source_repo, monkeypatch, **kwargs):
    url = f"file://{source_repo}"
    monkeypatch.setattr(repos, "_resolve_source", lambda source: source)
    return repos.add_repo(url, name="byurl", forge_url=url, **kwargs)


@pytest.mark.integration
def test_on_a_shallow_repository_a_moved_default_branch_is_deepened_and_stops_nothing(
    server, source_repo, tmp_path, monkeypatch
):
    from middle_manager import preflight

    _srv, client = server
    for n in range(3):
        Path(source_repo, f"h{n}.txt").write_text("x\n")
        _git(source_repo, "add", f"h{n}.txt")
        _git(source_repo, *ME, "commit", "-q", "-m", f"history {n}")
    added = _url_repo(source_repo, monkeypatch, depth=1)

    def act(worktree):
        for name in ("teammate-1.txt", "teammate-2.txt"):
            Path(source_repo, name).write_text("x\n")
            _git(source_repo, "add", name)
            _git(source_repo, *ME, "commit", "-q", "-m", f"a teammate's {name}")
        preflight.fetch_remote(added.local_path, "origin")

    task_id, status, _task = _during_a_turn(
        client, source_repo, tmp_path, act, repo_name=added.name
    )

    assert status == "worker_done" and not worker_push.owed(init_db(), task_id)
    assert not _all_events(worker_push.REF_MOVED) and not worker_push.unread_refs(init_db())


@pytest.mark.integration
def test_on_a_sparse_repository_the_presence_check_fetches_nothing(
    server, source_repo, tmp_path, monkeypatch
):
    """The base clone of a sparse repository is a partial clone: asking it about a
    commit it lacks would fetch that commit. The check asks without fetching; the
    one fetch is the turn's own, into mm's refs, and a teammate's branch it reads
    is a fact about the repository that stops no turn."""
    _srv, client = server
    _git(source_repo, "config", "uploadpack.allowFilter", "true")
    _git(source_repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    added = _url_repo(source_repo, monkeypatch, sparse=[])
    asked = []
    real = worker_push._types_of

    def spy(worktree, shas):
        shas = list(shas)
        out = real(worktree, shas)
        asked.append({s: s in out for s in shas})
        return out

    monkeypatch.setattr(worker_push, "_types_of", spy)

    def act(worktree):
        act.sha = _teammate_branch(source_repo, "teammate/feature", ".env", "TOKEN=theirs\n")

    _task_id, status, _task = _during_a_turn(
        client, source_repo, tmp_path, act, repo_name=added.name
    )

    assert any(answer.get(act.sha) is False for answer in asked), "asked, and not fetched"
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["for"] == "repository" and moved["gate"] == "refused"
    assert status == "worker_done"


# ---- verdict 43: who is told ----------------------------------------------- #


@pytest.mark.integration
def test_a_teammates_refused_file_is_a_repository_fact_said_once_and_stops_no_turn(
    server, source_repo, tmp_path
):
    _srv, client = server
    a_id, a_release, a = _start_held(client, source_repo, tmp_path)
    repo = _repo_name(a["repo_id"])
    b_id, b_release, _b = _start_held(client, source_repo, tmp_path, repo_name=repo)
    _teammate_branch(source_repo, "teammate/feature", ".env", "TOKEN=theirs\n")
    a_release.write_text("go\n")
    a_status = _settle(client, a_id)
    b_release.write_text("go\n")
    b_status = _settle(client, b_id)

    assert (a_status, b_status) == ("worker_done", "worker_done")
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["for"] == "repository" and not moved["by_worker"]
    [todo] = _rotations()
    assert "refs/heads/teammate/feature" in todo["text"] and todo.get("task_id") is None
    conn = init_db()
    upto = conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
    assert len([x for x in worker_push.news_since(conn, 0, upto=upto) if "teammate" in x]) == 1
    # Shown until a person acknowledges it for the repository, from any of its tasks.
    assert [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.REF_MOVED]
    worker_push.mark_seen(conn, b_id)
    assert not [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.REF_MOVED]


@pytest.mark.integration
def test_a_clean_commit_on_top_of_a_refused_file_says_nothing_more(server, source_repo, tmp_path):
    _srv, client = server
    b_id, _status, b = _first_turn(client, source_repo)
    repo = _repo_name(b["repo_id"])
    a_id, a_release, a = _start_held(client, source_repo, tmp_path, repo_name=repo)
    _teammate_branch(source_repo, "teammate/feature", ".env", "TOKEN=theirs\n")
    a_release.write_text("go\n")
    assert _settle(client, a_id) == "worker_done"
    _git(source_repo, "checkout", "-q", "teammate/feature")
    Path(source_repo, "more.txt").write_text("x\n")
    _git(source_repo, "add", "more.txt")
    _git(source_repo, *ME, "commit", "-q", "-m", "more")
    _git(source_repo, "checkout", "-q", "main")
    _git(_common_dir(a["worktree_path"]).parent, "fetch", "-q", "origin")

    assert _next_turn(client, b_id) == "worker_done"
    assert len(_all_events(worker_push.REF_MOVED)) == 1 and len(_rotations()) == 1


@pytest.mark.integration
def test_blame_is_asked_per_task_whichever_check_read_it_first(server, source_repo, tmp_path):
    _srv, client = server
    a_id, a_release, a = _start_held(client, source_repo, tmp_path)
    repo = _repo_name(a["repo_id"])
    b_id, b_release, _b = _start_held(client, source_repo, tmp_path, repo_name=repo)
    leaked = _commit(a["worktree_path"], ".env", "TOKEN=abc\n")
    _bypass(a["worktree_path"], source_repo, f"{leaked}:refs/tags/leaked")
    _git(a["worktree_path"], "reset", "-q", "--hard", "HEAD~1")
    b_release.write_text("go\n")
    b_status = _settle(client, b_id)
    a_release.write_text("go\n")
    a_status = _settle(client, a_id)

    assert (a_status, b_status) == (turn_end.WORKER_STOPPED, "worker_done")
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["task_id"] == b_id and not moved["by_worker"]
    [blamed] = _events(a_id, worker_push.REF_BLAMED)
    assert blamed["tip"] == leaked and f"task {a_id}:" in blamed["summary"]
    [stopped] = _events(a_id, turn_end.WORKER_STOPPED)
    assert any("refs/tags/leaked" in r for r in stopped["reasons"])
    assert len(_rotations()) == 1


@pytest.mark.integration
def test_a_default_branch_merge_the_worker_pulled_in_is_not_its_own(server, source_repo, tmp_path):
    _srv, client = server

    def act(worktree):
        Path(source_repo, "teammate.txt").write_text("x\n")
        _git(source_repo, "add", "teammate.txt")
        _git(source_repo, *ME, "commit", "-q", "-m", "a teammate's commit")
        _git(worktree, "fetch", "-q", "origin", "main")
        _git(worktree, *ME, "merge", "-q", "--no-edit", "FETCH_HEAD")

    _task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert status == "worker_done" and not _all_events(worker_push.REF_MOVED)


@pytest.mark.integration
def test_beyond_one_batch_the_same_check_takes_the_next_and_reads_them_all(
    server, source_repo, tmp_path, monkeypatch
):
    """The cap is per fetch, not per check: with batches of one tip, two moved refs
    are two batches of one check, and the second ref's refused file is found by it."""
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 1)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 1)

    def act(worktree):
        _teammate_branch(source_repo, "teammate/a", "a.txt", "x\n")
        _teammate_branch(source_repo, "teammate/b", ".env", "TOKEN=theirs\n")

    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert not _events(task_id, worker_push.REFS_UNEXAMINED)
    assert status == "worker_done"
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["ref"] == "refs/heads/teammate/b" and moved["gate"] == "refused"
    [gated] = _all_events(worker_push.REFS_GATED)
    assert gated["refs"] == 2


# ---- verdict 47 ------------------------------------------------------------- #


def _secret_then_clean(worktree):
    """``.env`` in one commit, removed in the next: ``(base, secret, clean tip)``."""
    base = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    secret = _commit(worktree, ".env", "TOKEN=abc\n")
    _git(worktree, "rm", "-q", ".env")
    _git(worktree, *ME, "commit", "-q", "-m", "tidy")
    return base, secret, _git(worktree, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.integration
@pytest.mark.parametrize("override", ["graft", "replace", "shallow"])
def test_the_slots_own_account_of_history_never_hides_a_commit_from_the_gate(
    server, source_repo, tmp_path, override
):
    _srv, client = server

    def act(worktree):
        base, secret, tip = _secret_then_clean(worktree)
        _bypass(worktree, source_repo, f"{tip}:refs/tags/leaked")
        common = _common_dir(worktree)
        if override == "graft":
            (common / "info").mkdir(exist_ok=True)
            (common / "info" / "grafts").write_text(f"{tip} {base}\n")
        elif override == "replace":
            fake = _git(
                worktree, *ME, "commit-tree", f"{tip}^{{tree}}", "-p", base, "-m", "tidy"
            ).stdout.strip()
            _git(worktree, "replace", tip, fake)
        else:
            (common / "shallow").write_text(f"{tip}\n")
        _git(worktree, "reset", "-q", "--hard", base)
        act.secret = secret

    _task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and act.secret in moved["range"]
    assert status == turn_end.WORKER_STOPPED


@pytest.mark.integration
def test_a_graft_file_never_hides_a_commit_from_mms_own_push_gate(server, source_repo, tmp_path):
    _srv, client = server

    def act(worktree):
        base, _secret, tip = _secret_then_clean(worktree)
        (_common_dir(worktree) / "info").mkdir(exist_ok=True)
        (_common_dir(worktree) / "info" / "grafts").write_text(f"{tip} {base}\n")

    task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert not _events(task_id, worker_push.FORGE_PUSH_INTENDED), "the gate refused it itself"


@pytest.mark.integration
def test_a_turn_whose_end_read_failed_is_compared_as_that_turn_at_the_next_read(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    real = worker_push.forge_refs
    failed = []

    def reads(worktree, remote, **kwargs):
        if "timeout" not in kwargs and not failed:
            failed.append(1)
            return None
        return real(worktree, remote, **kwargs)

    def act(worktree):
        act.leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        _bypass(worktree, source_repo, f"{act.leaked}:refs/tags/leaked")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")
        _git(worktree, "reflog", "expire", "--expire=now", "--all")
        _git(worktree, "gc", "-q", "--prune=now")
        monkeypatch.setattr(worker_push, "forge_refs", reads)

    task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert failed
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["tip"] == act.leaked and moved["gate"] == "refused", "fetched and read"


@pytest.mark.integration
def test_two_turns_of_one_repository_ending_together_say_a_refused_file_once(
    server, source_repo, tmp_path
):
    _srv, client = server
    a_id, a_release, a = _start_held(client, source_repo, tmp_path)
    b_id, b_release, _b = _start_held(
        client, source_repo, tmp_path, repo_name=_repo_name(a["repo_id"])
    )
    _teammate_branch(source_repo, "teammate/feature", ".env", "TOKEN=theirs\n")
    a_release.write_text("go\n")
    b_release.write_text("go\n")
    _settle(client, a_id)
    _settle(client, b_id)

    assert len(_all_events(worker_push.REF_MOVED)) == 1 and len(_rotations()) == 1


@pytest.mark.integration
def test_a_tasks_first_read_holds_nothing_so_a_tip_moved_over_a_secret_is_read_whole(
    server, source_repo, tmp_path
):
    _srv, client = server
    a_id, a_release, a = _start_held(client, source_repo, tmp_path)
    wt = a["worktree_path"]
    secret = _commit(wt, ".env", "TOKEN=abc\n")
    _bypass(wt, source_repo, f"{secret}:refs/tags/leaked")
    b_id, b_release, _b = _start_held(
        client, source_repo, tmp_path, repo_name=_repo_name(a["repo_id"])
    )
    _git(wt, "rm", "-q", ".env")
    _git(wt, *ME, "commit", "-q", "-m", "tidy")
    tip = _git(wt, "rev-parse", "HEAD").stdout.strip()
    _bypass(wt, source_repo, f"+{tip}:refs/tags/leaked")
    _git(wt, "reset", "-q", "--hard", "HEAD~2")
    b_release.write_text("go\n")
    _settle(client, b_id)
    a_release.write_text("go\n")
    _settle(client, a_id)

    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and secret in moved["range"]


@pytest.mark.integration
def test_refs_a_failed_fetch_left_unexamined_are_retried_by_the_repository_and_stay_in_view(
    server, source_repo, tmp_path
):
    _srv, client = server
    second = tmp_path / "second"
    _git(tmp_path, "clone", "-q", str(source_repo), str(second))

    def act(worktree):
        act.leaked = _commit(second, ".env", "TOKEN=abc\n")
        _git(second, "push", "-q", "origin", f"{act.leaked}:refs/tags/leaked")
        _git(worktree, "config", "fetch.parallel", "-1")  # every fetch in the slot fails

    task_id, status, task = _during_a_turn(client, source_repo, tmp_path, act)
    assert status == "worker_done" and not _all_events(worker_push.REF_MOVED)
    [line] = _events(task_id, worker_push.REFS_UNEXAMINED)
    assert line["refs"] == ["refs/tags/leaked"] and line["for"] == "repository"
    conn = init_db()
    worker_push.mark_seen(conn, task_id)
    assert not [e for e in worker_push.unseen(conn) if e["kind"] == worker_push.REFS_UNEXAMINED]
    [owed] = [e for e in worker_push.owed_checks(conn) if e.get("kind") == "refs_unexamined"]
    assert "refs/tags/leaked" in owed["summary"], "quiet, never out of view"

    # Another task of the repository tries it again, and reads it once the fetch works.
    _git(task["worktree_path"], "config", "--unset", "fetch.parallel")
    _other, other_status, _o = _first_turn(
        client, source_repo, repo_name=_repo_name(task["repo_id"])
    )
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["tip"] == act.leaked and moved["gate"] == "refused"
    assert not [e for e in worker_push.owed_checks(init_db()) if e.get("kind") == "refs_unexamined"]


@pytest.mark.integration
def test_a_ref_name_that_is_not_utf8_gets_its_todo_and_breaks_no_report(
    server, source_repo, tmp_path
):
    import sys

    _srv, client = server

    def act(worktree):
        sha = _teammate_branch(source_repo, "teammate/feature", ".env", "TOKEN=theirs\n")
        _git(source_repo, "tag", "keep-it", sha)
        _git(source_repo, "branch", "-D", "teammate/feature")
        _git(source_repo, "pack-refs", "--all")
        packed = Path(source_repo, ".git", "packed-refs")
        packed.write_bytes(packed.read_bytes() + sha.encode() + b" refs/heads/caf\xe9\n")
        _git(source_repo, "tag", "-d", "keep-it")

    _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and moved["todo_id"] and len(_rotations()) == 1
    assert "caf\\xe9" in moved["summary"]
    # The child imports middle_manager from this checkout's src/, as bin/mm gives it,
    # not from whatever PYTHONPATH the run happens to have.
    src = str(Path(__file__).resolve().parents[1] / "src")
    pythonpath = os.pathsep.join(p for p in (src, os.environ.get("PYTHONPATH")) if p)
    for command in ("status", "health"):
        proc = subprocess.run(
            [sys.executable, "-m", "middle_manager", command],
            capture_output=True,
            text=True,
            errors="replace",
            env={**os.environ, "PYTHONPATH": pythonpath},
        )
        assert "Traceback" not in proc.stderr, (command, proc.stderr[-300:])
        assert "caf\\xe9" in proc.stdout, command


@pytest.mark.integration
@pytest.mark.parametrize("ending", ["closed", "delivered"])
def test_an_orphaned_turn_is_compared_whatever_the_tasks_status_is_now(server, source_repo, ending):
    from middle_manager.supervisor.core import Supervisor

    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)
    worktree = task["worktree_path"]
    conn = init_db()
    worker_push.read_at_launch(conn, task_id)
    leaked = _commit(worktree, ".env", "TOKEN=abc\n")
    _bypass(worktree, source_repo, f"{leaked}:refs/tags/leaked")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    gone = subprocess.Popen(["true"])
    gone.wait()
    store.register_runner(conn, runner_id="r-gone", task_id=task_id, provider="fake")
    store.update_runner(conn, "r-gone", pid=gone.pid, status="running")
    store.set_task_status(conn, task_id, ending)

    Supervisor().reconcile()

    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["tip"] == leaked and moved["gate"] == "refused"


@pytest.mark.integration
def test_two_thousand_refs_on_one_commit_are_gated_once_and_the_turn_ends_quickly(
    server, source_repo, tmp_path
):
    _srv, client = server

    def act(worktree):
        leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        _bypass(worktree, source_repo, f"{leaked}:refs/tags/many-0000")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")
        lines = "".join(f"create refs/tags/many-{n:04d} {leaked}\n" for n in range(1, 2000))
        subprocess.run(
            ["git", "-C", str(source_repo), "update-ref", "--stdin"],
            input=lines,
            text=True,
            check=True,
        )
        act.started = time.monotonic()

    _task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert time.monotonic() - act.started < 30, "one read for one tip, not two thousand"
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["gate"] == "refused" and len(_rotations()) == 1
    [gated] = _all_events(worker_push.REFS_GATED)
    assert gated["refs"] == 2000 and len(gated["gated"]) == 1


@pytest.mark.integration
def test_each_fetch_by_name_takes_at_most_one_batch_of_distinct_tips_and_the_check_reads_all(
    server, source_repo, tmp_path, monkeypatch
):
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 2)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 2)
    names: list[list[str]] = []
    real = worker_push._fetch_for_gate

    def spy(*args, **kwargs):
        if kwargs.get("names"):
            names.append(list(kwargs["names"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(worker_push, "_fetch_for_gate", spy)

    def act(worktree):
        for n in range(6):
            _teammate_branch(source_repo, f"teammate/{n}", f"f{n}.txt", "x\n")

    task_id, _status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert [len(batch) for batch in names] == [2, 2, 2]
    [gated] = _all_events(worker_push.REFS_GATED)
    assert len(gated["gated"]) == 6
    assert not _events(task_id, worker_push.REFS_UNEXAMINED)


def test_mms_fetch_for_the_gate_always_has_a_time_limit(source_repo, monkeypatch):
    from middle_manager import git_door

    seen = []
    real = git_door.run

    def spy(args, **kwargs):
        if "fetch" in args:
            seen.append(kwargs.get("timeout"))
        return real(args, **kwargs)

    monkeypatch.setattr(git_door, "run", spy)
    sha = _git(source_repo, "rev-parse", "HEAD").stdout.strip()
    worker_push._fetch_for_gate(
        str(source_repo), "origin", 1, names=["refs/heads/main"], ids=[sha], deepen=["main"]
    )

    assert seen and all(t is not None and t > 0 for t in seen)


@pytest.mark.integration
def test_a_ref_moved_onto_a_tip_mm_pushed_is_not_gated_again(server, source_repo, tmp_path):
    """mm's own pushes passed mm's gate when it made them: a ref moved onto one is
    not read again (reading it would find nothing new, at the cost of a read)."""
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo)

    def act(worktree):
        mine = _forge(source_repo, f"refs/heads/{task['branch']}")
        _bypass(worktree, source_repo, f"{mine}:refs/heads/copy")

    _next_id, _s, _t = _during_a_turn(
        client, source_repo, tmp_path, act, repo_name=_repo_name(task["repo_id"])
    )

    for event in _all_events(worker_push.REFS_GATED):
        assert all(g["ref"] != "refs/heads/copy" for g in event["gated"])


@pytest.mark.integration
def test_the_same_refused_content_on_a_second_ref_is_not_said_again(server, source_repo, tmp_path):
    _srv, client = server

    def act(worktree):
        one = _teammate_branch(source_repo, "teammate/one", ".env", "TOKEN=same\n")
        # The same .env in another commit: another tip, the same content.
        _teammate_branch(source_repo, "teammate/two", "notes.txt", "x\n")
        _git(source_repo, "checkout", "-q", "teammate/two")
        Path(source_repo, ".env").write_text("TOKEN=same\n")
        _git(source_repo, "add", "-f", ".env")
        _git(source_repo, *ME, "commit", "-q", "-m", "the same file again")
        _git(source_repo, "checkout", "-q", "main")
        assert _forge(source_repo, "refs/heads/teammate/two") != one

    _during_a_turn(client, source_repo, tmp_path, act)

    assert len(_all_events(worker_push.REF_MOVED)) == 1 and len(_rotations()) == 1


@pytest.mark.integration
def test_a_teammates_commit_taken_by_a_fast_forward_cherry_pick_is_not_the_workers(
    server, source_repo, tmp_path
):
    """Blame reads what HEAD's reflog says made a commit; ``cherry-pick --ff`` made none."""
    _srv, client = server

    def act(worktree):
        _teammate_branch(source_repo, "teammate/feature", ".env", "TOKEN=theirs\n")
        _git(worktree, "fetch", "-q", "origin", "teammate/feature")
        _git(worktree, *ME, "cherry-pick", "--ff", "FETCH_HEAD")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    _task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    [moved] = _all_events(worker_push.REF_MOVED)
    assert not moved["by_worker"] and status == "worker_done"


@pytest.mark.integration
def test_a_teammates_clean_tag_on_a_tree_waits_for_no_one(server, source_repo, tmp_path):
    _srv, client = server

    def act(worktree):
        def git(*args, feed):
            return subprocess.run(
                ["git", "-C", str(source_repo), *args], input=feed, capture_output=True, text=True
            ).stdout.strip()

        blob = git("hash-object", "-w", "--stdin", feed="notes\n")
        tree = git("mktree", feed=f"100644 blob {blob}\tnotes.txt\n")
        _git(source_repo, "update-ref", "refs/tags/a-tree", tree)

    _task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act)

    assert status == "worker_done"
    assert not [e for e in worker_push.unseen(init_db()) if e["kind"] == worker_push.REF_MOVED]


# ---- a repository that judges only its own branch and the base ------------- #


def _own_only(name: str) -> None:
    repos.set_settings(name, forge_refs="own")


def test_the_forge_refs_setting_is_every_ref_by_default_and_shown(mm_home, source_repo):
    name = repos.add_repo(source_repo).name
    assert repos.get_settings(name).forge_refs == "all"
    shown = repos.get_settings(name).describe().splitlines()
    budget = "  forge check: 120 s at each turn's end and at each launch (default)"
    assert shown[shown.index(budget) + 1] == "  forge check judges: every ref that moved (default)"
    repos.set_settings(name, forge_check_seconds="90")
    _own_only(name)
    shown = repos.get_settings(name).describe().splitlines()
    # The budget and the scope are shown together, and both hold: the budget
    # limits the check of the task's branch and the default branch.
    budget = "  forge check: 90 s at each turn's end and at each launch (set for this repo)"
    assert shown[shown.index(budget) + 1] == (
        "  forge check judges: the task's branch and the default branch only (set with "
        "--forge-refs own; a worker's push to any other ref is not seen)"
    )
    assert repos.set_settings(name, forge_refs="all").forge_refs == "all"
    with pytest.raises(repos.RepoError):
        repos.set_settings(name, forge_refs="some")


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["new-branch", "moved-branch", "tag", "annotated-tag"])
def test_with_own_refs_only_a_push_to_another_ref_is_not_judged(
    server, source_repo, tmp_path, kind
):
    _srv, client = server
    name = repos.add_repo(source_repo).name
    _own_only(name)
    act = _push_and_take_back(source_repo, kind, secret=True)
    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=name)

    assert status == "worker_done"
    assert _forge(source_repo, _REFS[kind]), "the push happened; the check does not read it"
    assert not _all_events(worker_push.REF_MOVED)
    assert not _all_events(worker_push.REFS_GATED)


@pytest.mark.integration
def test_with_own_refs_only_the_default_branch_is_still_judged(server, source_repo, tmp_path):
    _srv, client = server
    name = repos.add_repo(source_repo).name
    _own_only(name)
    act = _push_and_take_back(source_repo, "default-branch", secret=True)
    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=name)

    assert status == turn_end.WORKER_STOPPED
    [moved] = _events(task_id, worker_push.REF_MOVED)
    assert moved["ref"] == "refs/heads/main" and moved["tip"] == act.leaked
    assert moved["gate"] == "refused"


@pytest.mark.integration
def test_with_own_refs_only_the_tasks_own_branch_is_still_gated(server, source_repo, tmp_path):
    _srv, client = server
    name = repos.add_repo(source_repo).name
    _own_only(name)

    def act(worktree):
        act.leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        branch = _git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        _bypass(worktree, source_repo, f"{act.leaked}:refs/heads/{branch}")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    task_id, status, _task = _during_a_turn(client, source_repo, tmp_path, act, repo_name=name)

    assert status == turn_end.WORKER_STOPPED
    gated = _events(task_id, worker_push.WORKER_PUSHED) + _events(task_id, worker_push.BRANCH_MOVED)
    assert [e["gate"] for e in gated if e["tip"] == act.leaked] == ["refused"]


@pytest.mark.integration
def test_switching_to_own_refs_settles_what_was_left_unexamined(server, source_repo, tmp_path):
    _srv, client = server
    second = tmp_path / "second"
    _git(tmp_path, "clone", "-q", str(source_repo), str(second))

    def act(worktree):
        leaked = _commit(second, ".env", "TOKEN=abc\n")
        _git(second, "push", "-q", "origin", f"{leaked}:refs/tags/leaked")
        _git(worktree, "config", "fetch.parallel", "-1")  # every fetch in the slot fails

    task_id, _status, task = _during_a_turn(client, source_repo, tmp_path, act)
    assert [e for e in worker_push.owed_checks(init_db()) if e.get("kind") == "refs_unexamined"]

    _own_only(_repo_name(task["repo_id"]))
    _git(task["worktree_path"], "config", "--unset", "fetch.parallel")
    assert _next_turn(client, task_id) == "worker_done"
    assert not [
        e for e in worker_push.owed_checks(init_db()) if e.get("kind") == "refs_unexamined"
    ], "a ref the check no longer reads waits for nothing"
    assert not _all_events(worker_push.REF_MOVED)


def _held_turn(client, task_id, tmp_path, act) -> str:
    """Resume a task whose worker holds the turn open, run ``act(worktree)`` meanwhile."""
    release = tmp_path / f"release-{time.monotonic_ns()}"
    before = _turns(task_id)
    assert client.resume_task(task_id, f"UNTIL:{release}")["ok"]
    deadline = time.monotonic() + 40
    while client.task_status(task_id)["task"]["status"] != "in_progress":
        assert time.monotonic() < deadline, "the worker never started"
        time.sleep(0.02)
    act(store.get_task(init_db(), task_id)["worktree_path"])
    release.write_text("go\n")
    return _settle(client, task_id, since=before)


@pytest.mark.integration
def test_switching_between_all_and_own_floods_nothing(server, source_repo, tmp_path):
    _srv, client = server
    for n in range(5):
        _teammate_branch(source_repo, f"teammate-{n}", f"t{n}.txt", "theirs\n")
    task_id, _status, task = _first_turn(client, source_repo)
    name = _repo_name(task["repo_id"])

    def teammates_move(worktree):
        # In the turn, teammates push to their branches and a tag appears; the
        # worker fetches them, so a check that judged them could read them.
        for n in range(5):
            _git(source_repo, "checkout", "-q", f"teammate-{n}")
            Path(source_repo, f"t{n}.txt").write_text("moved\n")
            _git(source_repo, *ME, "commit", "-q", "-am", "moved")
        _git(source_repo, "checkout", "-q", "main")
        _git(source_repo, "tag", "while-own", "teammate-0")
        _git(worktree, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*", "--tags")

    _own_only(name)
    assert _held_turn(client, task_id, tmp_path, teammates_move) == "worker_done"
    assert not _all_events(worker_push.REFS_GATED)

    # Back to all: what moved while the setting was own is not judged as moved
    # now, and a push to another ref after the switch is judged again.
    repos.set_settings(name, forge_refs="all")
    assert _next_turn(client, task_id) == "worker_done"
    assert not _all_events(worker_push.REF_MOVED)
    assert not _all_events(worker_push.REFS_GATED)

    def leak(worktree):
        leak.leaked = _commit(worktree, ".env", "TOKEN=abc\n")
        _bypass(worktree, source_repo, f"{leak.leaked}:refs/tags/after")
        _git(worktree, "reset", "-q", "--hard", "HEAD~1")

    assert _held_turn(client, task_id, tmp_path, leak) == turn_end.WORKER_STOPPED
    [moved] = _all_events(worker_push.REF_MOVED)
    assert moved["ref"] == "refs/tags/after" and moved["tip"] == leak.leaked


class _Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.integration
@pytest.mark.parametrize("scope", ["all", "own"])
def test_with_own_refs_three_checks_that_run_out_leave_no_unexamined_record_and_owe_nothing(
    server, source_repo, monkeypatch, scope
):
    # Refs left out by `own` are not looked at on purpose: they are not owed
    # work, so no check writes them into the repository's unexamined record, as
    # "time ran out" or as anything else. `all` is the control: the same three
    # checks leave the refs they did not reach unexamined.
    _srv, client = server
    task_id, _status, task = _first_turn(client, source_repo, "NODONE")
    repos.set_settings(_repo_name(task["repo_id"]), forge_refs=scope)
    conn = init_db()
    clock = _Clock()
    real = worker_push._judge_branch

    def then_spent(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            clock.now += 1000  # judging the task's branch spent the whole budget

    monkeypatch.setattr(worker_push, "_judge_branch", then_spent)
    for round_ in range(3):
        for n in range(3):
            _teammate_branch(source_repo, f"r{round_}/t{n}", f"r{round_}-{n}.txt", "theirs\n")
        worker_push.check_all(conn, task_id, budget=time_budget.Budget(60, clock=clock))

    unexamined = [e for e in worker_push.owed_checks(conn) if e.get("kind") == "refs_unexamined"]
    if scope == "all":
        assert [e["count"] for e in _all_events(worker_push.REFS_UNEXAMINED)] == [3, 6, 9]
        assert unexamined
        return
    assert not _all_events(worker_push.REFS_UNEXAMINED)
    assert worker_push._repo_unexamined(conn, task["repo_id"]) == set()
    assert worker_push.owed_checks(conn) == [], "health shows nothing owed for the repository"
    assert not worker_push.owed(conn, task_id)


def test_a_schema_37_database_gains_the_forge_refs_column_and_nothing_else(mm_home):
    import sqlite3

    from middle_manager.state import db

    conn = init_db()
    before = {
        table: [c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    conn.execute(
        "INSERT INTO repos (name, origin, local_path, default_branch, created_at) "
        "VALUES ('acmecorp', 'https://example.com/acmecorp.git', '/nowhere', 'main', 'now')"
    )
    conn.commit()
    conn.close()
    raw = sqlite3.connect(db.db_path())
    raw.execute("ALTER TABLE repos DROP COLUMN forge_refs")
    raw.execute("PRAGMA user_version = 37")
    raw.commit()
    raw.close()

    migrated = init_db()
    after = {
        table: [c[1] for c in migrated.execute(f"PRAGMA table_info({table})").fetchall()]
        for (table,) in migrated.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert db.schema_version(migrated) == db.SCHEMA_VERSION == 39
    assert {t: set(c) for t, c in after.items()} == {t: set(c) for t, c in before.items()}
    row = migrated.execute("SELECT * FROM repos WHERE name = 'acmecorp'").fetchone()
    assert row["forge_refs"] is None and repos.forge_refs_of(row) == "all"
