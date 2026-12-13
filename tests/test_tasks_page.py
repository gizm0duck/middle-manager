"""Tasks: the active tasks the manager tracks, and each task's conversation with its worker."""

from __future__ import annotations

import re

import pytest

from middle_manager import preflight, progress
from middle_manager.command_center import server, tasks
from middle_manager.state import init_db, store
from test_command_center import HOSTILE, TOKEN, _get


@pytest.fixture
def conn(mm_home):
    c = init_db()
    store.add_repo(
        c, name="web-app", origin="/o", local_path="/l", default_branch="main", base_sha="0" * 40
    )
    return c


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


def _task(conn, title: str, status: str, **fields) -> int:
    run_id = store.create_run(conn, title)
    repo_id = store.get_repo(conn, "web-app")["id"]
    task_id = store.add_task(conn, run_id=run_id, title=title, repo_id=repo_id)
    store.set_task_status(conn, task_id, status)
    if fields:
        store.update_task_fields(conn, task_id, **fields)
    return task_id


def _event(conn, task_id: int, kind: str, **payload) -> int:
    run_id = store.get_task(conn, task_id)["run_id"]
    return store.append_event(
        conn, kind=kind, payload={"task_id": task_id, **payload}, run_id=run_id, task_id=task_id
    )


def _main(body: str) -> str:
    return body.split("<main", 1)[1].split("</main>", 1)[0]


def test_the_list_shows_active_tasks_and_hides_finished_ones(app, conn) -> None:
    moving = _task(conn, "Saved searches", "in_progress", provider="codex", model="gpt-5")
    progress.record(moving, phase="implement", note="Wiring the save button.", conn=conn)
    waiting = _task(conn, "Search cap", "worker_done", branch="mm/search-cap")
    open_pr = _task(conn, "Share link", "delivered")
    _event(conn, open_pr, "delivered", pr_url="https://forge.example.com/acmecorp/web/pull/7")
    merged = _task(conn, "Old merge", "delivered", merged_sha="a" * 40)
    _event(conn, merged, "delivered", pr_url="https://forge.example.com/acmecorp/web/pull/6")
    _task(conn, "Closed one", "closed")
    _task(conn, "Cancelled one", "cancelled")
    _task(conn, "Delivered without a pull request", "delivered")

    body = _main(_get(app, "/tasks").body)
    for title in ("Saved searches", "Search cap", "Share link"):
        assert title in body, title
    for title in ("Old merge", "Closed one", "Cancelled one", "without a pull request"):
        assert title not in body, title
    assert body.index("Share link") < body.index("Search cap") < body.index("Saved searches"), (
        "newest activity first"
    )
    assert "Wiring the save button." in body and "codex · gpt-5" in body
    assert "<code>mm/search-cap</code>" in body
    assert "waiting on the manager&#x27;s review" in body
    assert 'href="https://forge.example.com/acmecorp/web/pull/7"' in body
    assert f'href="/tasks/{waiting}"' in body

    only = _main(_get(app, "/tasks?show=manager").body)
    assert "Search cap" in only and "Saved searches" not in only


def test_a_task_opens_its_conversation_in_order_with_who_said_it(app, conn, mm_home) -> None:
    task_id = _task(conn, "Saved searches", "in_progress", provider="claude", model="opus")
    _event(conn, task_id, "dispatched", provider="claude")
    preflight.archive_brief("web-app", task_id, "# Saved searches\n\n## Goals\nShip it.\n")
    progress.record(task_id, phase="plan", note="Add a save endpoint first.", conn=conn)
    _event(conn, task_id, "worker_assistant", text="calling a tool")
    _event(conn, task_id, "worker_tool_progress", tool="Bash")
    _event(conn, task_id, "worker_system", subtype="init")
    _event(conn, task_id, "worker_user", text="tool result")
    _event(conn, task_id, "steer", mode="checkpoint_pending", message="Cap it at fifty.")
    progress.record(task_id, phase="test", note=f"312 passed {HOSTILE}", conn=conn)
    _event(conn, task_id, "reviewed", verdict="approved", head_sha="b" * 40, note="Looks right.")

    side = _get(app, f"/tasks/{task_id}").body.split('class="cc-side cc-side--right"', 1)[1]
    said = re.findall(
        r'data-speaker="(\w+)"><div class="tk-msg__head">.*?<span>([^<]+)</span>', side
    )
    assert said == [
        ("System", "Dispatched"),
        ("Manager", "Brief"),
        ("Worker", "Plan"),
        ("Manager", "Steer"),
        ("Worker", "Progress: testing"),
        ("Manager", "Code review: approved"),
    ]
    assert "## Goals" in side and '<details class="tk-fold">' in side, "the brief is folded"
    assert "Cap it at fifty." in side and "Looks right." in side
    assert "calling a tool" not in side and "tool result" not in side, "stream noise is hidden"
    assert HOSTILE not in side and "&lt;script&gt;" in side
    assert "claude · opus" in side


def test_a_steer_carried_by_a_resume_is_said_once(conn) -> None:
    task_id = _task(conn, "Saved searches", "in_progress")
    _event(conn, task_id, "question", question="Fifty or a hundred?")
    _event(conn, task_id, "resumed", message="Fifty.")
    _event(conn, task_id, "steer", mode="interrupt_resume", message="Stop and add a test.")
    _event(
        conn,
        task_id,
        "steer",
        mode="checkpoint_pending",
        message="Stop and add a test.",
        after="interrupt",
    )
    _event(conn, task_id, "resumed", message="Stop and add a test.", steer_events=[4])
    said = [(i.speaker, i.label) for i in tasks.conversation(conn, task_id)]
    assert said == [
        ("Worker", "Blocked"),
        ("Manager", "Answer"),
        ("Manager", "Steer, interrupting the worker"),
        ("System", "Resumed"),
    ]


def test_tasks_open_on_the_loopback_host_only(app, conn) -> None:
    task_id = _task(conn, "Saved searches", "in_progress")
    for path in ("/tasks", f"/tasks/{task_id}"):
        response = _get(app, path, host="evil.test:7717")
        assert response.status == 421, path
        assert "Saved searches" not in response.body
        assert "Saved searches" in _get(app, path).body, path
    ok = _get(app, "/tasks")
    assert ok.status == 200 and 'href="/tasks" data-nav="tasks" aria-current="page"' in ok.body
    assert _get(app, "/tasks/999").status == 404


@pytest.mark.integration
def test_the_demo_has_a_task_with_a_conversation(tmp_path, monkeypatch) -> None:
    from middle_manager import cli

    home = tmp_path / "demo" / ".mm"
    monkeypatch.setenv("MM_HOME", str(tmp_path / "elsewhere"))
    assert cli.main(["app", "demo", "--home", str(home)]) == 0
    monkeypatch.setenv("MM_HOME", str(home))
    conn = init_db()
    listed = tasks.active(conn)
    assert len({t.status for t in listed}) >= 3
    speakers = {
        i.speaker for t in listed for i in tasks.conversation(conn, t.id) if i.label != "Brief"
    }
    assert {"Manager", "Worker", "System"} <= speakers
    assert any(i.label == "Brief" for t in listed for i in tasks.conversation(conn, t.id))
