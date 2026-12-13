"""Stacks are first-class: a chain of tasks, a view of it, and cascade awareness.

Tasks 88-100 on the backend monorepo (2026-09-03) were each dispatched from
``main`` and merged serially, costing a rebase and a CI rerun per merge, because
the only stack mechanics `mm` had were "remember the previous branch name and
pass it as --base". These tests pin the four things that replace that.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conftest import approve_pinned, fake_delivery_push, make_git_repo
from middle_manager import delivery, file_gate, gh_stack, repos, stack_merge, stacks
from middle_manager.config import MMConfig, save_config
from middle_manager.review import record_review
from middle_manager.stacks import StackError
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer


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


def _git(path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(path, name: str, message: str) -> str:
    with open(f"{path}/{name}", "w", encoding="utf-8") as fh:
        fh.write(message + "\n")
    _git(path, "add", "-A")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return _git(path, "rev-parse", "HEAD")


def _wait_terminal(client, task_id, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        if status in {"worker_done", "blocked", "failed"}:
            return status
        time.sleep(0.1)
    raise AssertionError(f"task {task_id} never finished")


# --------------------------------------------------------------------------- #
# 1. `mm dispatch --stack-on <task>` derives the base and records the chain
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_stack_on_starts_from_the_parent_task_s_branch_and_records_the_chain(
    server, source_repo
) -> None:
    srv, client = server
    added = repos.add_repo(source_repo)

    first = client.dispatch_task(repo=added.name, title="bottom layer")
    _wait_terminal(client, first["task_id"])
    bottom = client.task_status(first["task_id"])["task"]
    # The bottom layer's work has to be on the remote before anything can build on it.
    subprocess.run(
        ["git", "-C", bottom["worktree_path"], "push", "-q", "origin", f"HEAD:{bottom['branch']}"],
        check=True,
    )
    bottom_tip = _git(bottom["worktree_path"], "rev-parse", "HEAD")

    second = client.dispatch_task(
        repo=added.name, title="next layer", run_id=first["run_id"], stack_on=first["task_id"]
    )
    assert second["ok"], second
    _wait_terminal(client, second["task_id"])
    task = client.task_status(second["task_id"])["task"]

    assert task["stacked_on"] == bottom["branch"], "the base came from the parent's lease branch"
    assert task["stacked_on_task"] == first["task_id"]
    assert task["base_sha"] == bottom_tip
    subprocess.run(
        ["git", "-C", task["worktree_path"], "merge-base", "--is-ancestor", bottom_tip, "HEAD"],
        check=True,
    )


@pytest.mark.integration
def test_stack_on_accepts_a_parent_whose_branch_has_not_been_pushed_yet(
    server, source_repo
) -> None:
    """The next layer is briefed with the previous one; it must not wait for a push.

    On 2026-09-05 (issue #57) ``--stack-on 127`` was refused two minutes after
    task 127 was dispatched: its lease branch existed only in its worktree, and
    the child's start did ``git fetch <forge> <branch>`` and nothing else. The
    branch is a local ref in the shared base clone the whole time.
    """
    from middle_manager.worktree import LeaseManager

    srv, client = server
    added = repos.add_repo(source_repo)

    # A parent still in progress: a real lease worktree on the registered clone
    # with one commit of its own and no push. (A finished worker no longer models
    # this — the harness pushes a done-but-unpushed lease branch for it.)
    conn = init_db()
    repo_row = store.get_repo(conn, added.name)
    run_id = store.create_run(conn, "stack")
    parent_id = store.add_task(conn, run_id=run_id, title="bottom layer", repo_id=repo_row["id"])
    lease = LeaseManager().acquire(
        repo_path=repo_row["local_path"], repo_id=repo_row["id"], task_id=parent_id
    )
    store.update_task_fields(
        conn,
        parent_id,
        branch=lease.branch,
        worktree_path=lease.worktree_path,
        base_sha=lease.base_sha,
        lease_id=lease.id,
    )
    store.set_task_status(conn, parent_id, "in_progress")
    bottom_tip = _commit(lease.worktree_path, "bottom.txt", "work the forge has not seen")
    on_remote = _git(source_repo, "ls-remote", "--heads", ".", lease.branch)
    assert on_remote == "", "the premise: the parent's branch is not on the forge"

    second = client.dispatch_task(
        repo=added.name, title="next layer", run_id=run_id, stack_on=parent_id
    )
    assert second["ok"], second
    task = client.task_status(second["task_id"])["task"]
    assert task["stacked_on"] == lease.branch
    assert task["stacked_on_task"] == parent_id
    assert task["base_sha"] == bottom_tip, "the child starts from the parent's local tip"
    subprocess.run(
        ["git", "-C", task["worktree_path"], "merge-base", "--is-ancestor", bottom_tip, "HEAD"],
        check=True,
    )
    # Naming the lease branch directly, instead of the task, is accepted the same way.
    third = client.dispatch_task(
        repo=added.name, title="by branch", run_id=run_id, base=lease.branch
    )
    assert third["ok"], third
    assert client.task_status(third["task_id"])["task"]["base_sha"] == bottom_tip


@pytest.mark.integration
def test_stacking_on_a_task_with_no_branch_is_refused_plainly(server, source_repo) -> None:
    srv, client = server
    added = repos.add_repo(source_repo)
    conn = init_db()
    run_id = store.create_run(conn, "stack")
    orphan = store.add_task(conn, run_id=run_id, title="never leased")

    resp = client.dispatch_task(repo=added.name, title="on nothing", stack_on=orphan)
    assert not resp.get("ok")
    assert "has no branch yet" in resp["error"]

    resp = client.dispatch_task(repo=added.name, title="on nobody", stack_on=99999)
    assert not resp.get("ok")
    assert "no such task" in resp["error"]


# --------------------------------------------------------------------------- #
# 2. `mm stack` renders the stack bottom-up
# --------------------------------------------------------------------------- #


def _two_layer_stack(conn) -> tuple[int, int, int]:
    run_id = store.create_run(conn, "stack")
    bottom = store.add_task(conn, run_id=run_id, title="bottom layer")
    store.update_task_fields(conn, bottom, branch="mm/task-1-aaa")
    top = store.add_task(conn, run_id=run_id, title="top layer")
    store.update_task_fields(
        conn, top, branch="mm/task-2-bbb", stacked_on="mm/task-1-aaa", stacked_on_task=bottom
    )
    return run_id, bottom, top


def test_stack_renders_bottom_up_with_pr_base_and_cascade_state(mm_home, monkeypatch) -> None:
    conn = init_db()
    run_id, bottom, top = _two_layer_stack(conn)
    prs = {
        "mm/task-1-aaa": {"number": 11, "baseRefName": "main", "state": "OPEN", "mergedAt": None},
        # The top layer still targets the branch below it: the cascade has not run.
        "mm/task-2-bbb": {
            "number": 12,
            "baseRefName": "mm/task-1-aaa",
            "state": "OPEN",
            "mergedAt": None,
        },
    }
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: prs.get(branch))

    # Naming either layer renders the same stack, bottom-up.
    for identifier in (bottom, top):
        layers = stacks.stack_layers(identifier)
        assert [layer.task_id for layer in layers] == [bottom, top]
    layers = stacks.stack_layers(top)
    assert layers[0].pr_number == 11
    assert layers[1].pr_number == 12
    assert layers[1].parent_task_id == bottom
    assert layers[1].pr_base == "mm/task-1-aaa"
    assert layers[1].cascade_pending is False, "the base still matches the layer below"
    assert layers[1].review == "not reviewed"

    rendered = stacks.render_stack(layers)
    assert rendered.index("bottom layer") < rendered.index("top layer")
    assert "PR #12 (OPEN) -> base mm/task-1-aaa" in rendered

    # After the cascade the top layer's pull request targets main instead.
    prs["mm/task-2-bbb"]["baseRefName"] = "main"
    layers = stacks.stack_layers(top)
    assert layers[1].cascade_pending is True
    assert any("cascade" in note for note in layers[1].notes)

    # A run id renders the run's tasks; a missing gh is tolerated, not fatal.
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)
    layers = stacks.stack_layers(run_id)
    assert [layer.task_id for layer in layers] == [bottom, top]
    assert layers[0].pr_number is None
    assert any("no pull request" in note for note in layers[0].notes)


def test_stack_cli_renders_and_refuses_an_unknown_id(mm_home, monkeypatch, capsys) -> None:
    from middle_manager.cli import main

    conn = init_db()
    _run_id, _bottom, top = _two_layer_stack(conn)
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)

    assert main(["stack", str(top)]) == 0
    out = capsys.readouterr().out
    assert "bottom layer" in out
    assert out.index("bottom layer") < out.index("top layer")

    assert main(["stack", "424242"]) == 1
    assert "no task or run" in capsys.readouterr().err


def test_layer_by_layer_stack_merge_retargets_then_stops_on_the_next_red_check(
    mm_home, source_repo, monkeypatch
) -> None:
    cfg = MMConfig()
    cfg.authority.merge = True
    save_config(cfg)
    added = repos.add_repo(source_repo)
    conn = init_db()
    repo = store.get_repo(conn, added.name)
    run_id = store.create_run(conn, "three layers")
    bottom = store.add_task(conn, run_id=run_id, title="bottom", repo_id=repo["id"])
    middle = store.add_task(conn, run_id=run_id, title="middle", repo_id=repo["id"])
    top = store.add_task(conn, run_id=run_id, title="top", repo_id=repo["id"])
    store.update_task_fields(
        conn, bottom, branch="stack/bottom", worktree_path=source_repo, base_sha="1" * 40
    )
    store.update_task_fields(
        conn,
        middle,
        branch="stack/middle",
        worktree_path=source_repo,
        base_sha="2" * 40,
        stacked_on="stack/bottom",
        stacked_on_task=bottom,
    )
    store.update_task_fields(
        conn,
        top,
        branch="stack/top",
        worktree_path=source_repo,
        base_sha="3" * 40,
        stacked_on="stack/middle",
        stacked_on_task=middle,
    )
    for number, layer in enumerate((bottom, middle, top), start=11):
        # Delivered layers: no worker is running, and each head was approved, pinned.
        store.set_task_status(conn, layer, "delivered")
        approve_pinned(conn, layer, f"{number:040x}")
    # The heads and bases are in no repository; where each range starts is not asked.
    monkeypatch.setattr(stack_merge, "_contains", lambda *_args: True, raising=False)
    prs = {
        "stack/bottom": {
            "number": 11,
            "headRefOid": f"{11:040x}",
            "baseRefName": "main",
            "state": "OPEN",
            "mergedAt": None,
            "mergeCommit": None,
        },
        "stack/middle": {
            "number": 12,
            "headRefOid": f"{12:040x}",
            "baseRefName": "stack/bottom",
            "state": "OPEN",
            "mergedAt": None,
            "mergeCommit": None,
        },
        "stack/top": {
            "number": 13,
            "headRefOid": f"{13:040x}",
            "baseRefName": "stack/middle",
            "state": "OPEN",
            "mergedAt": None,
            "mergeCommit": None,
        },
    }
    by_number = {pr["number"]: branch for branch, pr in prs.items()}

    def fake_forge(argv, *, cwd=None):
        if argv[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(prs[argv[3]]), "")
        if argv[1:3] == ["pr", "checks"]:
            number = int(argv[3])
            checks = (
                [{"name": "Integration", "bucket": "fail"}]
                if number == 12
                else [{"name": "Unit", "bucket": "pass"}]
            )
            return subprocess.CompletedProcess(
                argv, 1 if number == 12 else 0, json.dumps(checks), ""
            )
        if argv[1:3] == ["pr", "merge"]:
            number = int(argv[3])
            pr = prs[by_number[number]]
            pr.update(
                state="MERGED",
                mergedAt="2026-09-11T18:00:00Z",
                mergeCommit={"oid": "a" * 40},
            )
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1:3] == ["pr", "edit"]:
            number = int(argv[3])
            prs[by_number[number]]["baseRefName"] = argv[5]
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    monkeypatch.setattr(stacks, "_pr_tool", lambda: "gh")
    monkeypatch.setattr(stacks, "_run_forge", fake_forge)
    result = stack_merge.merge_stack(
        bottom, all_layers=True, layer_by_layer=True, sleep=lambda _seconds: None
    )

    assert [item["task_id"] for item in result.merged] == [bottom]
    assert prs["stack/middle"]["baseRefName"] == "main"
    assert prs["stack/top"]["baseRefName"] == "stack/middle"
    assert result.stopped and "Integration" in result.stopped
    assert store.get_task(conn, bottom)["merged_sha"] == "a" * 40


@pytest.mark.integration
def test_deliver_refuses_composed_open_task_commits_but_not_a_merged_sibling(
    server, source_repo
) -> None:
    _srv, client = server
    added = repos.add_repo(source_repo)
    bottom_resp = client.dispatch_task(repo=added.name, title="bottom")
    _wait_terminal(client, bottom_resp["task_id"])
    top_resp = client.dispatch_task(
        repo=added.name,
        title="top",
        run_id=bottom_resp["run_id"],
        stack_on=bottom_resp["task_id"],
    )
    _wait_terminal(client, top_resp["task_id"])
    record_review(top_resp["task_id"], "approved")

    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(top_resp["task_id"], push=False, open_pr=False, base="main")
    message = str(refused.value)
    assert f"task {top_resp['task_id']}" in message
    assert f"task {bottom_resp['task_id']}" in message

    conn = init_db()
    store.update_task_fields(
        conn,
        bottom_resp["task_id"],
        merged_sha="b" * 40,
        merged_at=datetime.now(UTC).isoformat(),
    )
    assert (
        delivery.deliver(top_resp["task_id"], push=False, open_pr=False, base="main").task_id
        == top_resp["task_id"]
    )


# --------------------------------------------------------------------------- #
# 3. Cascade awareness before resume and deliver
# --------------------------------------------------------------------------- #


def _task_on_a_pushed_branch(client, source_repo, title="layer") -> dict:
    added = repos.add_repo(source_repo)
    resp = client.dispatch_task(repo=added.name, title=title)
    _wait_terminal(client, resp["task_id"])
    task = client.task_status(resp["task_id"])["task"]
    subprocess.run(
        ["git", "-C", task["worktree_path"], "push", "-q", "origin", f"HEAD:{task['branch']}"],
        check=True,
    )
    return task


def _cascade_remote_branch(source_repo, branch: str) -> str:
    """Stand in for GitHub's cascade: the branch is rebased onto a moved default.

    This is the shape that matters — every commit on the branch is *replayed*
    under a new SHA. A check that counts SHAs sees that as unpushed work and
    refuses; the branch is not diverged, it is exactly one rebase ahead.
    """
    with open(f"{source_repo}/moved.txt", "w", encoding="utf-8") as fh:
        fh.write("the layer below merged\n")
    _git(source_repo, "add", "-A")
    _git(source_repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main moved")
    worktree = f"{source_repo}-cascade"
    _git(source_repo, "worktree", "add", "-q", worktree, branch)
    _git(worktree, "-c", "user.name=t", "-c", "user.email=t@t", "rebase", "-q", "main")
    rewritten = _git(worktree, "rev-parse", "HEAD")
    _git(source_repo, "worktree", "remove", "--force", worktree)
    return rewritten


@pytest.mark.integration
def test_a_rebased_remote_branch_moves_the_worktree_and_records_an_event(
    server, source_repo
) -> None:
    srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    rewritten = _cascade_remote_branch(source_repo, task["branch"])

    result = stacks.sync_worktree_with_remote(task["id"])
    assert result["action"] == "reset"
    assert _git(task["worktree_path"], "rev-parse", "HEAD") == rewritten
    conn = init_db()
    events = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'worktree_cascaded'",
        (task["id"],),
    ).fetchall()
    assert len(events) == 1
    assert rewritten in events[0]["payload"]

    # Second call: nothing left to do.
    assert stacks.sync_worktree_with_remote(task["id"])["action"] == "none"


@pytest.mark.integration
def test_a_cascade_never_resets_over_uncommitted_work(server, source_repo) -> None:
    """Moving onto a rewritten remote is a hard reset; uncommitted edits stop it.

    A refused auto-commit leaves the worker's edits uncommitted on purpose, and a
    resume used to reset them away without a word.
    """
    srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    head = _git(task["worktree_path"], "rev-parse", "HEAD")
    _cascade_remote_branch(source_repo, task["branch"])
    tracked = f"mm-fake-{task['id']}.txt"
    edited = Path(task["worktree_path"]) / tracked
    edited.write_text("work a refused auto-commit left behind\n", encoding="utf-8")
    _git(task["worktree_path"], "add", tracked)

    with pytest.raises(stacks.StackError) as exc:
        stacks.sync_worktree_with_remote(task["id"])
    assert tracked in str(exc.value)
    assert "nothing was moved" in str(exc.value)
    assert _git(task["worktree_path"], "rev-parse", "HEAD") == head
    assert edited.read_text(encoding="utf-8") == "work a refused auto-commit left behind\n"

    # The named remedy works: commit, rebase onto the remote, and the sync goes
    # through rather than hitting "both moved".
    rebase = f"git -C {task['worktree_path']} rebase origin/{task['branch']}"
    assert rebase in str(exc.value)
    wt = task["worktree_path"]
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "kept")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@example.com", *rebase.split()[3:])
    assert stacks.sync_worktree_with_remote(task["id"])["action"] == "none"
    assert edited.read_text(encoding="utf-8") == "work a refused auto-commit left behind\n"


@pytest.mark.integration
def test_a_cascade_never_overwrites_an_untracked_file_the_remote_now_tracks(
    server, source_repo
) -> None:
    """A hard reset overwrites an untracked file whose path the incoming commit tracks."""
    srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    mine = Path(task["worktree_path"]) / "moved.txt"
    mine.write_text("the worker's own untracked notes\n", encoding="utf-8")
    _cascade_remote_branch(source_repo, task["branch"])  # the remote now tracks moved.txt

    with pytest.raises(stacks.StackError) as exc:
        stacks.sync_worktree_with_remote(task["id"])
    assert "untracked files the remote now tracks: moved.txt" in str(exc.value)
    assert mine.read_text(encoding="utf-8") == "the worker's own untracked notes\n"


@pytest.mark.integration
def test_a_diverged_worktree_is_refused_with_both_commits_named(server, source_repo) -> None:
    srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    rewritten = _cascade_remote_branch(source_repo, task["branch"])
    local = _commit(task["worktree_path"], "local.txt", "work the remote never saw")

    with pytest.raises(stacks.StackError) as exc:
        stacks.sync_worktree_with_remote(task["id"])
    message = str(exc.value)
    assert local[:8] in message
    assert rewritten[:8] in message
    assert "force-push" in message
    # Nothing was moved or destroyed.
    assert _git(task["worktree_path"], "rev-parse", "HEAD") == local


@pytest.mark.integration
def test_resume_and_deliver_refuse_a_diverged_worktree(server, source_repo) -> None:
    from middle_manager.review import record_review

    srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    _cascade_remote_branch(source_repo, task["branch"])
    _commit(task["worktree_path"], "local.txt", "work the remote never saw")
    record_review(task["id"], "approved")

    resp = client.resume_task(task["id"], "carry on")
    assert not resp.get("ok")
    assert "have both moved" in resp["error"]

    with pytest.raises(delivery.DeliveryError) as exc:
        delivery.deliver(task["id"], open_pr=False)
    assert "have both moved" in str(exc.value)


@pytest.mark.integration
def test_deliver_cascades_a_stale_worktree_and_then_wants_the_new_head_reviewed(
    server, source_repo
) -> None:
    """The cascade lands first; the exact-HEAD gate then does its job on the new commit."""
    from middle_manager.review import record_review

    srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    stale_head = _git(task["worktree_path"], "rev-parse", "HEAD")
    record_review(task["id"], "approved")
    rewritten = _cascade_remote_branch(source_repo, task["branch"])
    assert rewritten != stale_head

    with pytest.raises(delivery.DeliveryError) as exc:
        delivery.deliver(task["id"], open_pr=False)
    assert "re-review" in str(exc.value)
    # The worktree moved onto the cascade before the gate spoke.
    assert _git(task["worktree_path"], "rev-parse", "HEAD") == rewritten

    record_review(task["id"], "approved")
    result = delivery.deliver(task["id"], open_pr=False)
    assert result.head_sha == rewritten
    assert _git(source_repo, "rev-parse", task["branch"]) == rewritten


# --------------------------------------------------------------------------- #
# 4. A layer whose parent has merged targets the default branch
# --------------------------------------------------------------------------- #


def test_deliver_targets_main_when_the_layer_below_has_already_merged(mm_home, monkeypatch) -> None:
    from types import SimpleNamespace

    conn = init_db()
    run_id, bottom, top = _two_layer_stack(conn)
    store.update_task_fields(conn, top, worktree_path=str(mm_home))
    calls: list[list[str]] = []

    monkeypatch.setattr(
        delivery,
        "_run",
        lambda argv, cwd=None: (
            calls.append(argv)
            or SimpleNamespace(returncode=0, stdout="https://example/pr/12\n", stderr="")
        ),
    )
    fake_delivery_push(monkeypatch, calls, stand_in=True)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    monkeypatch.setattr(delivery, "head_sha", lambda wt: "f" * 40)
    monkeypatch.setattr(delivery, "_pr_tool", lambda: "gh")
    # The worktree is a stand-in, not a git repository, so the secret-file gate has
    # nothing to read; tests/test_file_gate.py covers it.
    monkeypatch.setattr(
        file_gate, "check_task_push", lambda *a, **kw: file_gate.PushCheck({}, {}, None)
    )

    # The layer below is still open: the pull request targets it, as before.
    monkeypatch.setattr(
        stacks,
        "pull_request_for",
        lambda branch, **kw: {"number": 11, "baseRefName": "main", "mergedAt": None},
    )
    res = delivery.deliver(top)
    pr_argv = next(a for a in calls if a[:3] == ["gh", "pr", "create"])
    assert pr_argv[pr_argv.index("--base") + 1] == "mm/task-1-aaa"

    # Once it has merged, its branch is no base for a new pull request.
    calls.clear()
    monkeypatch.setattr(
        stacks,
        "pull_request_for",
        lambda branch, **kw: {
            "number": 11,
            "baseRefName": "main",
            "mergedAt": "2026-09-03T00:00:00Z",
        },
    )
    res = delivery.deliver(top)
    pr_argv = next(a for a in calls if a[:3] == ["gh", "pr", "create"])
    assert pr_argv[pr_argv.index("--base") + 1] == "main"
    assert "has merged" in res.note
    assert "cascade has not retargeted it" in res.note


# --------------------------------------------------------------------------- #
# 5. An upper layer is not opened past an unmerged parent (issue #61)
# --------------------------------------------------------------------------- #


def _deliverable(monkeypatch, calls: list[list[str]]) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        delivery,
        "_run",
        lambda argv, cwd=None: (
            calls.append(argv)
            or SimpleNamespace(returncode=0, stdout="https://example/pr/12\n", stderr="")
        ),
    )
    fake_delivery_push(monkeypatch, calls, stand_in=True)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    monkeypatch.setattr(delivery, "head_sha", lambda wt: "f" * 40)
    # The worktree is a stand-in, not a git repository, so the secret-file gate has
    # nothing to read; tests/test_file_gate.py covers it.
    monkeypatch.setattr(
        file_gate, "check_task_push", lambda *a, **kw: file_gate.PushCheck({}, {}, None)
    )
    monkeypatch.setattr(delivery, "_pr_tool", lambda: "gh")


def test_deliver_refuses_an_upper_layer_against_main_while_its_parent_is_unmerged(
    mm_home, monkeypatch
) -> None:
    conn = init_db()
    _run_id, bottom, top = _two_layer_stack(conn)
    # The recorded starting branch is main — the shape a hand-repaired row takes —
    # while the chain still says this layer sits on the bottom one.
    store.update_task_fields(conn, top, worktree_path=str(mm_home), stacked_on="main")
    calls: list[list[str]] = []
    _deliverable(monkeypatch, calls)
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)

    with pytest.raises(delivery.DeliveryError) as exc:
        delivery.deliver(top)
    message = str(exc.value)
    assert f'task {bottom} "bottom layer" (branch mm/task-1-aaa)' in message
    assert "has not merged" in message
    assert "--base main" in message
    assert not any(a[:3] == ["gh", "pr", "create"] for a in calls), "nothing was opened"

    # --base is the override: the manager said main and meant it.
    delivery.deliver(top, base="main")
    pr_argv = next(a for a in calls if a[:3] == ["gh", "pr", "create"])
    assert pr_argv[pr_argv.index("--base") + 1] == "main"

    # A parent recorded as merged is no longer in the way.
    calls.clear()
    store.set_task_status(conn, top, "worker_done")
    store.update_task_fields(conn, bottom, merged_at="2026-09-06T00:00:00+00:00")
    delivery.deliver(top)
    assert any(a[:3] == ["gh", "pr", "create"] for a in calls)


def test_deliver_refuses_an_upper_layer_whose_parent_branch_is_not_on_the_forge(
    mm_home, monkeypatch
) -> None:
    """The case #57 makes common: layer 2 finishes before layer 1 has pushed."""
    conn = init_db()
    _run_id, bottom, top = _two_layer_stack(conn)
    store.update_task_fields(conn, top, worktree_path=str(mm_home))
    calls: list[list[str]] = []
    _deliverable(monkeypatch, calls)
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)
    monkeypatch.setattr(stacks, "_branch_on_remote", lambda wt, remote, branch: False)

    with pytest.raises(delivery.DeliveryError) as exc:
        delivery.deliver(top)
    message = str(exc.value)
    assert f'task {bottom} "bottom layer" (branch mm/task-1-aaa)' in message
    assert "has not been pushed to the forge" in message
    assert f"mm task push {bottom}" in message
    assert not any(a[:3] == ["gh", "pr", "create"] for a in calls)

    # Once the parent's branch is on the forge, the layer opens against it as before.
    monkeypatch.setattr(stacks, "_branch_on_remote", lambda wt, remote, branch: True)
    store.set_task_status(conn, top, "worker_done")
    delivery.deliver(top)
    pr_argv = next(a for a in calls if a[:3] == ["gh", "pr", "create"])
    assert pr_argv[pr_argv.index("--base") + 1] == "mm/task-1-aaa"


# --------------------------------------------------------------------------- #
# A finished layer whose worktree was pruned
# --------------------------------------------------------------------------- #


def test_stack_view_and_merge_context_use_the_base_clone_once_a_worktree_is_gone(
    mm_home, source_repo, monkeypatch
) -> None:
    """`mm worktree prune` takes a merged layer's slot; the stack must still render."""
    added = repos.add_repo(source_repo)
    conn = init_db()
    repo = store.get_repo(conn, added.name)
    run_id, bottom, top = _two_layer_stack(conn)
    gone = str(mm_home / "pruned-slot")
    for task_id in (bottom, top):
        store.update_task_fields(conn, task_id, repo_id=repo["id"], worktree_path=gone)
    cwds: list[str | None] = []

    def fake_pr(branch, *, cwd=None, slug=None):
        cwds.append(cwd)
        return None

    monkeypatch.setattr(stacks, "pull_request_for", fake_pr)

    stacks.stack_layers(top)
    _slug, _default, cwd = stacks._repo_context(conn, store.get_task(conn, top))

    assert cwds == [repo["local_path"], repo["local_path"]]
    assert cwd == repo["local_path"]


def test_review_and_deliver_name_a_missing_worktree_instead_of_crashing(mm_home) -> None:
    from middle_manager import review

    conn = init_db()
    _run_id, _bottom, top = _two_layer_stack(conn)
    gone = str(mm_home / "pruned-slot")
    store.update_task_fields(conn, top, worktree_path=gone, base_sha="1" * 40)

    with pytest.raises(review.ReviewError, match="is gone"):
        review.head_sha(gone)
    with pytest.raises(delivery.DeliveryError, match=f"mm resume {top}"):
        delivery.deliver(top)


# The stack walk follows the layers that are still part of the stack
# --------------------------------------------------------------------------- #


def test_a_retried_layer_replaces_the_closed_one_in_its_stack(mm_home, monkeypatch) -> None:
    conn = init_db()
    run_id, bottom, closed = _two_layer_stack(conn)
    store.set_task_status(conn, closed, "closed")
    retry = store.add_task(conn, run_id=run_id, title="top layer, again")
    store.update_task_fields(
        conn, retry, branch="mm/task-3-ccc", stacked_on="mm/task-1-aaa", stacked_on_task=bottom
    )
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)

    assert [layer.task_id for layer in stacks.stack_layers(retry)] == [bottom, retry]
    assert [layer.task_id for layer in stacks.stack_layers(bottom)] == [bottom, retry]
    # Naming the closed layer still shows the stack it was part of.
    assert [layer.task_id for layer in stacks.stack_layers(closed)] == [bottom, closed]


def _merged_parent_stack(source_repo, monkeypatch, *, closed_first: bool = False):
    """A parent merged on the forge by hand, and the layer above still targeting it.

    With ``closed_first`` the first layer on the parent was closed (its worktree is
    gone) and the live one is its retry.
    """
    cfg = MMConfig()
    cfg.authority.merge = True
    save_config(cfg)
    added = repos.add_repo(source_repo)
    conn = init_db()
    repo = store.get_repo(conn, added.name)
    # Runs and tasks are numbered separately. Keep this run's id clear of every
    # task's, so naming the run takes the run path and not a task's.
    for n in range(9):
        store.create_run(conn, f"earlier run {n}")
    run_id = store.create_run(conn, "two layers")
    bottom = store.add_task(conn, run_id=run_id, title="bottom", repo_id=repo["id"])
    store.update_task_fields(
        conn,
        bottom,
        branch="stack/bottom",
        worktree_path=source_repo,
        merged_sha="b" * 40,
        merged_at="2026-12-01T00:00:00+00:00",
    )
    store.set_task_status(conn, bottom, "delivered")
    prs = {
        "stack/bottom": {"number": 11, "baseRefName": "main", "state": "MERGED"},
        "stack/top": {
            "number": 12,
            "baseRefName": "stack/bottom",
            "state": "OPEN",
            "headRefOid": "e" * 40,
        },
    }
    if closed_first:
        closed = store.add_task(conn, run_id=run_id, title="top, closed", repo_id=repo["id"])
        store.update_task_fields(
            conn,
            closed,
            branch="stack/top-closed",
            worktree_path=str(source_repo) + "-removed-slot",
            stacked_on="stack/bottom",
            stacked_on_task=bottom,
        )
        store.set_task_status(conn, closed, "closed")
        prs["stack/top-closed"] = {"number": 10, "baseRefName": "stack/bottom", "state": "OPEN"}
    top = store.add_task(conn, run_id=run_id, title="top", repo_id=repo["id"])
    store.update_task_fields(
        conn,
        top,
        branch="stack/top",
        worktree_path=source_repo,
        stacked_on="stack/bottom",
        stacked_on_task=bottom,
    )
    store.set_task_status(conn, top, "delivered")
    approve_pinned(conn, top, "e" * 40)  # the head on the forge is the one reviewed
    # Its heads are in no repository, so where the reviewed range starts is not asked.
    monkeypatch.setattr(stack_merge, "_contains", lambda *_args: True, raising=False)
    by_number = {pr["number"]: branch for branch, pr in prs.items()}
    calls: list[list[str]] = []

    def fake_forge(argv, *, cwd=None):
        calls.append(argv)
        assert cwd is None or Path(cwd).is_dir(), f"gh ran in a missing directory: {cwd}"
        if argv[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(prs[argv[3]]), "")
        if argv[1:3] == ["pr", "edit"]:
            prs[by_number[int(argv[3])]]["baseRefName"] = argv[5]
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1:3] == ["pr", "checks"]:
            checks = [{"name": "Unit", "bucket": "pass"}]
            return subprocess.CompletedProcess(argv, 0, json.dumps(checks), "")
        if argv[1:3] == ["pr", "merge"]:
            prs[by_number[int(argv[3])]].update(
                state="MERGED", mergedAt="2026-12-02T00:00:00Z", mergeCommit={"oid": "c" * 40}
            )
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    monkeypatch.setattr(stacks, "_pr_tool", lambda: "gh")
    monkeypatch.setattr(stacks, "_run_forge", fake_forge)
    return conn, top, prs, calls


def test_layer_merge_retargets_instead_of_merging_into_a_parent_merged_on_the_forge(
    mm_home, source_repo, monkeypatch
) -> None:
    conn, top, prs, calls = _merged_parent_stack(source_repo, monkeypatch)

    result = stack_merge.merge_stack(
        top, all_layers=True, layer_by_layer=True, sleep=lambda _seconds: None
    )

    assert result.merged == []
    assert not any(argv[1:3] == ["pr", "merge"] for argv in calls)
    assert prs["stack/top"]["baseRefName"] == "main"
    assert "now targets main" in result.stopped
    assert store.get_task(conn, top)["merged_sha"] is None

    # Run again once its checks have run against main: now it merges.
    result = stack_merge.merge_stack(
        top, all_layers=True, layer_by_layer=True, sleep=lambda _seconds: None
    )
    assert [item["task_id"] for item in result.merged] == [top], result.stopped
    assert store.get_task(conn, top)["merged_sha"] == "c" * 40


def test_retargeting_skips_a_closed_layer_whose_worktree_is_gone(
    mm_home, source_repo, monkeypatch
) -> None:
    """The headline case: a closed layer, its retry, and a parent merged on the forge."""
    conn, top, prs, calls = _merged_parent_stack(source_repo, monkeypatch, closed_first=True)

    result = stack_merge.merge_stack(
        top, all_layers=True, layer_by_layer=True, sleep=lambda _seconds: None
    )

    assert [item["task_id"] for item in result.retargeted] == [top]
    assert prs["stack/top"]["baseRefName"] == "main"
    assert prs["stack/top-closed"]["baseRefName"] == "stack/bottom", "not ours to move"
    assert "now targets main" in result.stopped


def test_the_stop_line_says_so_when_nothing_could_be_retargeted(
    mm_home, source_repo, monkeypatch
) -> None:
    conn, top, prs, calls = _merged_parent_stack(source_repo, monkeypatch)
    monkeypatch.setattr(stack_merge, "_retarget_children", lambda conn, task, *, new_base: [])

    result = stack_merge.merge_stack(
        top, all_layers=True, layer_by_layer=True, sleep=lambda _seconds: None
    )

    assert "did not let `mm` move it" in result.stopped
    assert "now targets" not in result.stopped


@pytest.mark.parametrize("status", ["closed", "cancelled"])
@pytest.mark.parametrize("by_run", [False, True])
@pytest.mark.parametrize("layer_by_layer", [True, False])
def test_nothing_merges_through_a_closed_layer(
    mm_home, source_repo, monkeypatch, layer_by_layer, by_run, status
) -> None:
    """Merging it would also flip the closed task to `delivered`, named by task or run."""
    conn, top, prs, calls = _merged_parent_stack(source_repo, monkeypatch)
    run_id = store.get_task(conn, top)["run_id"]
    assert store.get_task(conn, run_id) is None, "the run id must not also be a task id"
    bottom = store.get_task(conn, top)["stacked_on_task"]
    store.update_task_fields(conn, bottom, merged_sha=None, merged_at=None)
    store.set_task_status(conn, bottom, status)
    prs["stack/bottom"]["state"] = "OPEN"
    monkeypatch.setattr(gh_stack, "available", lambda: True)

    with pytest.raises(StackError, match=f"layer task {bottom} is {status}") as refused:
        stack_merge.merge_stack(
            run_id if by_run else top,
            all_layers=True,
            layer_by_layer=layer_by_layer,
            sleep=lambda _seconds: None,
        )

    assert f"mm deliver {bottom} --merged" in str(refused.value)
    assert not any(argv[1:3] in (["pr", "merge"], ["pr", "edit"]) for argv in calls)
    assert store.get_task(conn, bottom)["status"] == status
    assert store.get_task(conn, top)["merged_sha"] is None


@pytest.mark.parametrize("by_run", [False, True])
def test_a_closed_layer_the_forge_cannot_answer_about_refuses(
    mm_home, source_repo, monkeypatch, by_run
) -> None:
    """Merged on the forge, but the forge does not answer now: nothing is recorded or merged."""
    conn, top, prs, calls = _merged_parent_stack(source_repo, monkeypatch)
    run_id = store.get_task(conn, top)["run_id"]
    bottom = store.get_task(conn, top)["stacked_on_task"]
    store.update_task_fields(conn, bottom, merged_sha=None, merged_at=None)
    store.set_task_status(conn, bottom, "closed")
    prs["stack/bottom"].update(
        state="MERGED", mergedAt="2026-12-01T00:00:00Z", mergeCommit={"oid": "d" * 40}
    )

    def silent(argv, *, cwd=None):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 401: Bad credentials")

    monkeypatch.setattr(stacks, "_run_forge", silent)
    with pytest.raises(StackError, match=f"layer task {bottom} is closed"):
        stack_merge.merge_stack(
            run_id if by_run else top,
            all_layers=True,
            layer_by_layer=True,
            sleep=lambda _seconds: None,
        )
    assert store.get_task(conn, bottom)["merged_sha"] is None
    assert store.get_task(conn, bottom)["status"] == "closed"
    assert not any(argv[1:3] == ["pr", "merge"] for argv in calls)


@pytest.mark.parametrize("by_run", [False, True], ids=["by-task", "by-run"])
@pytest.mark.parametrize("layer_by_layer", [True, False], ids=["layer-by-layer", "atomic"])
def test_a_closed_layer_that_merged_on_the_forge_is_recorded_and_the_stack_goes_on(
    mm_home, source_repo, monkeypatch, by_run, layer_by_layer
) -> None:
    conn, top, prs, calls = _merged_parent_stack(source_repo, monkeypatch)
    run_id = store.get_task(conn, top)["run_id"]
    bottom = store.get_task(conn, top)["stacked_on_task"]
    store.update_task_fields(conn, bottom, merged_sha=None, merged_at=None)
    store.set_task_status(conn, bottom, "closed")
    prs["stack/bottom"].update(
        state="MERGED", mergedAt="2026-12-01T00:00:00Z", mergeCommit={"oid": "d" * 40}
    )
    monkeypatch.setattr(gh_stack, "available", lambda: True)
    identifier = run_id if by_run else top

    result = stack_merge.merge_stack(
        identifier, all_layers=True, layer_by_layer=layer_by_layer, sleep=lambda _seconds: None
    )

    row = store.get_task(conn, bottom)
    assert row["merged_sha"] == "d" * 40 and row["merged_at"]
    # A forge read records the merge but does not reopen a closed task.
    assert row["status"] == "closed"
    event = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'delivered' "
        "ORDER BY id DESC LIMIT 1",
        (bottom,),
    ).fetchone()
    assert json.loads(event["payload"])["merged_outside_mm"] is True
    # Recorded, so the layer above is now the one to move: retargeted, not refused.
    assert "now targets main" in result.stopped
    assert prs["stack/top"]["baseRefName"] == "main"

    stack_merge.merge_stack(
        identifier, all_layers=True, layer_by_layer=layer_by_layer, sleep=lambda _seconds: None
    )
    assert store.get_task(conn, top)["merged_sha"] == "c" * 40
    assert store.get_task(conn, bottom)["status"] == "closed"


def test_a_fork_names_the_live_sibling_the_view_left_out(mm_home, monkeypatch) -> None:
    conn = init_db()
    run_id, bottom, top = _two_layer_stack(conn)
    sibling = store.add_task(conn, run_id=run_id, title="another layer on the bottom")
    store.update_task_fields(
        conn, sibling, branch="mm/task-3-ccc", stacked_on="mm/task-1-aaa", stacked_on_task=bottom
    )
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)

    layers = stacks.stack_layers(top)

    assert [layer.task_id for layer in layers] == [bottom, top]
    assert any(f"task {sibling} is also stacked on this layer" in n for n in layers[0].notes)
    assert [layer.task_id for layer in stacks.stack_layers(sibling)] == [bottom, sibling]


def test_a_run_shown_as_a_stack_leaves_closed_tasks_out(mm_home, monkeypatch) -> None:
    conn = init_db()
    for n in range(9):  # keep the run's id clear of the task ids
        store.create_run(conn, f"earlier run {n}")
    run_id, bottom, top = _two_layer_stack(conn)
    assert store.get_task(conn, run_id) is None
    store.set_task_status(conn, top, "closed")
    monkeypatch.setattr(stacks, "pull_request_for", lambda branch, **kw: None)

    assert [layer.task_id for layer in stacks.stack_layers(run_id)] == [bottom]


def _push_from_elsewhere(source_repo, branch: str) -> str:
    """Someone with push access adds one commit on top of the delivered head."""
    other = f"{source_repo}-other"
    _git(source_repo, "worktree", "add", "-q", other, branch)
    with open(f"{other}/unreviewed.txt", "w", encoding="utf-8") as fh:
        fh.write("never reviewed\n")
    _git(other, "add", "-A")
    _git(other, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "unreviewed")
    sha = _git(other, "rev-parse", "HEAD")
    _git(source_repo, "worktree", "remove", "--force", other)
    return sha


@pytest.mark.integration
@pytest.mark.parametrize("via", ["deliver", "rebuild"])
def test_a_plain_push_after_review_is_never_laundered_as_a_cascade(
    server, source_repo, monkeypatch, via
) -> None:
    """Review 7, item 1 (reproduced): a fast-forward push after review was synced into
    the worktree as a "cascade" by `mm deliver` (even when it then refused) or `mm stack
    rebuild`, and the next `mm stack merge` merged it. A cascade needs a fresh review."""
    from test_gh_stack import FakeGh, _install, _no_sleep

    _srv, client = server
    cfg = MMConfig()
    cfg.authority.merge = True
    save_config(cfg)
    task = _task_on_a_pushed_branch(client, source_repo)
    reviewed = _git(task["worktree_path"], "rev-parse", "HEAD")
    record_review(task["id"], "approved", head=reviewed, pinned=True)
    delivery.deliver(task["id"], open_pr=False)

    pushed = _push_from_elsewhere(source_repo, task["branch"])
    fake = FakeGh([task["branch"]])
    fake.prs[task["branch"]]["headRefOid"] = pushed
    _install(monkeypatch, fake)

    first = stack_merge.merge_stack(task["id"], sleep=_no_sleep)
    assert "landed after review" in (first.stopped or "")

    if via == "deliver":
        with pytest.raises(delivery.DeliveryError):
            delivery.deliver(task["id"], open_pr=False)
    else:
        stacks.rebuild_layer(task["id"])

    second = stack_merge.merge_stack(task["id"], sleep=_no_sleep)
    assert "landed after review" in (second.stopped or "")
    assert fake.prs[task["branch"]]["state"] == "OPEN"


@pytest.mark.integration
def test_a_branch_that_diverged_from_the_forge_needs_a_look_by_hand(
    server, source_repo, monkeypatch
) -> None:
    """Ruling 4: when a fast-forward pull would fail, the refusal says the worker's
    branch and the forge disagree and need a look by hand, and suggests no reset."""
    from test_gh_stack import FakeGh, _install, _no_sleep

    _srv, client = server
    cfg = MMConfig()
    cfg.authority.merge = True
    save_config(cfg)
    task = _task_on_a_pushed_branch(client, source_repo)
    reviewed = _git(task["worktree_path"], "rev-parse", "HEAD")
    record_review(task["id"], "approved", head=reviewed, pinned=True)
    delivery.deliver(task["id"], open_pr=False)

    pushed = _push_from_elsewhere(source_repo, task["branch"])
    worktree = task["worktree_path"]
    with open(f"{worktree}/local.txt", "w", encoding="utf-8") as fh:
        fh.write("the worker's own\n")
    _git(worktree, "add", "-A")
    _git(worktree, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "local")

    fake = FakeGh([task["branch"]])
    fake.prs[task["branch"]]["headRefOid"] = pushed
    _install(monkeypatch, fake)

    stopped = stack_merge.merge_stack(task["id"], sleep=_no_sleep).stopped or ""
    assert "disagree" in stopped and "need a look by hand" in stopped
    assert "reset" not in stopped and "--head" not in stopped
    assert fake.prs[task["branch"]]["state"] == "OPEN"


def test_only_the_clean_merge_mm_computes_is_taken_as_its_update(tmp_path) -> None:
    """Ruling 3: parents are not proof. mm computes the clean merge of the two heads it
    accepted with `git merge-tree --write-tree` and takes the forge's commit only when
    its tree is that tree; a hand-made merge with the same parents is refused."""
    repo = str(tmp_path / "repo")
    make_git_repo(tmp_path / "repo")
    base = _git(repo, "rev-parse", "HEAD")

    def commit(name: str, parent: str) -> str:
        _git(repo, "checkout", "-q", "--detach", parent)
        with open(f"{repo}/{name}.txt", "w", encoding="utf-8") as fh:
            fh.write(name + "\n")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", name)
        return _git(repo, "rev-parse", "HEAD")

    reviewed = commit("upper", base)
    lower = commit("lower", base)
    _git(repo, "checkout", "-q", "--detach", reviewed)
    _git(repo, "-c", "user.name=x", "-c", "user.email=x@x", "merge", "-q", "--no-edit", lower)
    honest = _git(repo, "rev-parse", "HEAD")

    evil_tree = _git(repo, "rev-parse", f"{commit('evil', honest)}^{{tree}}")
    evil = _git(
        repo,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@x",
        "commit-tree",
        evil_tree,
        "-p",
        reviewed,
        "-p",
        lower,
        "-m",
        "Merge",
    )

    def check(made: str, before: str = reviewed, tip: str = lower) -> bool:
        return stack_merge._clean_merge(
            made, before, tip, cwd=repo, remote="nowhere", branches=["b"]
        )

    assert check(honest)
    assert not check(evil)  # same two parents, another tree
    assert not check(honest, tip=base)  # not a merge of the heads mm accepted
    assert not check("d" * 40)  # a commit mm can't read


@pytest.mark.integration
def test_a_delivery_refused_for_want_of_review_resets_nothing(server, source_repo) -> None:
    """A delivery whose worktree head isn't approved is refused before the remote sync,
    so the worktree stays where it is and no cascade is recorded."""
    _srv, client = server
    task = _task_on_a_pushed_branch(client, source_repo)
    before = _git(task["worktree_path"], "rev-parse", "HEAD")
    _cascade_remote_branch(source_repo, task["branch"])

    with pytest.raises(delivery.DeliveryError) as exc:
        delivery.deliver(task["id"], open_pr=False)
    assert "refusing to deliver" in str(exc.value)
    assert _git(task["worktree_path"], "rev-parse", "HEAD") == before
    rows = (
        init_db()
        .execute(
            "SELECT 1 FROM events WHERE task_id = ? AND kind = 'worktree_cascaded'", (task["id"],)
        )
        .fetchall()
    )
    assert rows == []
