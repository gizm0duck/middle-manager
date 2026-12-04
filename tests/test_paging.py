"""Every page stays fast as the record grows: indexed lookups, no raw stream, short lists."""

from __future__ import annotations

import pytest

from middle_manager import decisions, deck, turn_end
from middle_manager.command_center import docs, history, paging, routines, server, tasks
from middle_manager.command_center.web import Request
from middle_manager.state import db, init_db, store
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


def _task(conn, title: str, status: str = "in_progress") -> int:
    run_id = store.create_run(conn, title)
    repo_id = store.get_repo(conn, "web-app")["id"]
    task_id = store.add_task(conn, run_id=run_id, title=title, repo_id=repo_id)
    store.set_task_status(conn, task_id, status)
    return task_id


def _event(conn, task_id: int, kind: str, **payload) -> int:
    run_id = store.get_task(conn, task_id)["run_id"]
    return store.append_event(
        conn, kind=kind, payload={"task_id": task_id, **payload}, run_id=run_id, task_id=task_id
    )


def _req(conn, query: dict[str, str] | None = None, path: str = "/list") -> Request:
    return Request("GET", path, query or {}, conn, TOKEN, 10)


def _main(body: str) -> str:
    return body.split("<main", 1)[1].split("</main>", 1)[0]


def _scans_of_events(conn, work) -> list[str]:
    """The statements ``work`` runs on ``events`` that read the whole table."""
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        work()
    finally:
        conn.set_trace_callback(None)
    asked = [q for q in seen if "FROM events" in q and q.lstrip().startswith("SELECT")]
    assert asked, "nothing asked about events"
    return [
        q
        for q in asked
        if any(
            row["detail"].startswith(("SCAN events", "SCAN e"))
            for row in conn.execute("EXPLAIN QUERY PLAN " + q).fetchall()
        )
    ]


def test_looking_up_a_tasks_events_never_reads_the_whole_table(conn) -> None:
    for n in range(3):
        task_id = _task(conn, f"Task {n}", "delivered" if n else "in_progress")
        _event(conn, task_id, "delivered", pr_url="https://forge.example.com/a/b/pull/7")
    assert _scans_of_events(conn, lambda: tasks.active(conn)) == []
    assert _scans_of_events(conn, lambda: history.timeline(conn, task_id)) == []
    assert _scans_of_events(conn, lambda: tasks.conversation(conn, task_id)) == []
    assert _scans_of_events(conn, lambda: history.pull_request_url(conn, task_id)) == []
    row = store.get_task(conn, task_id)
    assert _scans_of_events(conn, lambda: turn_end.open_pull_request(conn, row)) == []
    assert _scans_of_events(conn, lambda: deck.open_cards(conn)) == []


def test_a_database_from_before_the_index_gets_it(conn) -> None:
    conn.execute("DROP INDEX idx_events_task_kind")
    # A database from before the index also says it is from an older schema;
    # init_db() leaves a database already at the current version alone.
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    conn.commit()
    names = {r["name"] for r in init_db().execute("PRAGMA index_list(events)").fetchall()}
    assert "idx_events_task_kind" in names
    assert db.schema_version(conn) == db.SCHEMA_VERSION


def test_a_tasks_history_leaves_out_the_workers_raw_stream(app, conn) -> None:
    task_id = _task(conn, "Saved searches")
    for kind in ("worker_user", "worker_assistant", "worker_system", "worker_item.completed"):
        _event(conn, task_id, kind, text="raw stream")
    _event(conn, task_id, "hook_stop", text="raw stream")
    _event(conn, task_id, "worker_progress", phase="plan", note="Add an endpoint.")
    _event(conn, task_id, "worker_stopped", reason="timeout")
    _event(conn, task_id, "worktree_rebuilt", reason="clean")
    body = _get(app, f"/history/task/{task_id}").body
    assert "raw stream" not in body
    labels = [e.label for e in history.timeline(conn, task_id)]
    assert labels == ["Progress note", "Worker stopped before finishing", "Worktree rebuilt"]


@pytest.mark.parametrize(
    ("asked", "page"),
    [(None, 1), ("2", 2), ("3", 3), ("99", 3), ("0", 1), ("-1", 1), ("x", 1), ("²", 1)],
)
def test_a_page_number_always_lands_on_a_page_there_is(conn, asked, page) -> None:
    cut = paging.paged(_req(conn, {"page": asked} if asked else {}), list(range(25)), size=10)
    assert cut.page == page and cut.pages == 3
    assert list(cut.items) == list(range(25))[(page - 1) * 10 : page * 10]


def test_paging_edges(conn) -> None:
    empty = paging.paged(_req(conn), [])
    assert (list(empty.items), empty.first, empty.last) == ([], 0, 0)
    assert paging.nav(_req(conn), empty) == ""
    assert paging.nav(_req(conn), paging.paged(_req(conn), [1] * paging.PAGE_SIZE)) == ""
    assert paging.paged(_req(conn), list(range(25)), size=10, at=14).page == 2
    asked = _req(conn, {"page": "1"})
    assert paging.paged(asked, list(range(25)), size=10, at=14).page == 1, "the address wins"
    both = _req(conn, {"page": "2", "side": "1"})
    assert paging.rail(both, list(range(90))).page == 1, "a sidebar pages on its own"


def test_the_pager_keeps_the_filters_and_escapes_them(conn) -> None:
    req = _req(conn, {"q": HOSTILE, "status": "closed", "page": "2"})
    out = paging.nav(req, paging.paged(req, list(range(25)), size=10))
    assert "11 to 20 of 25" in out and HOSTILE not in out
    assert "status=closed&amp;page=1" in out and "status=closed&amp;page=3" in out


def test_history_shows_a_page_at_a_time_and_search_still_reaches_everything(app, conn) -> None:
    for n in range(paging.PAGE_SIZE + 5):
        _task(conn, f"Job number {n:03d}", "closed")
    first, second = (_main(_get(app, f"/history{q}").body) for q in ("", "?page=2"))
    assert first.count('class="cc-result"') == paging.PAGE_SIZE
    assert second.count('class="cc-result"') == 5
    assert "Job number 054" in first and "Job number 000" in second
    assert f"1 to {paging.PAGE_SIZE} of {paging.PAGE_SIZE + 5}" in first
    assert "Job number 000" in _main(_get(app, "/history?q=000").body)


def test_decisions_tasks_and_documents_show_a_page_at_a_time(app, conn) -> None:
    more = paging.PAGE_SIZE + 1
    for n in range(more):
        decisions.record_decision(conn, question=f"Question {n:03d}?", answer="yes")
        docs.add(
            conn, key=f"brief-{n}", title="Brief", text="## A\nB", fmt="markdown", kind="document"
        )
        last = _task(conn, f"Job {n:03d}")
        if n == 0:
            oldest = last
            conn.execute("UPDATE tasks SET updated_at = '2026-01-01T00:00:00+00:00'")
    conn.commit()
    for path in ("/history/decisions", "/tasks", "/documents"):
        body = _main(_get(app, path).body)
        assert f"1 to {paging.PAGE_SIZE} of {more}" in body, path
    opened = _main(_get(app, f"/tasks/{oldest}").body)
    assert 'aria-current="true"' in opened, "an opened task's own page of the list is shown"
    rail = _get(app, "/documents/brief-0").body.split('cc-side cc-side--left"', 1)[1]
    assert 'href="/documents/brief-0" aria-current=page' in rail.split("</aside>", 1)[0]


def test_a_link_to_an_old_answer_opens_the_page_that_holds_it(app, conn) -> None:
    for n in range(paging.PAGE_SIZE + 1):
        deck.add_card(
            conn,
            key=f"c{n}",
            title=f"Question {n}?",
            options=[deck.Option("yes", "Yes"), deck.Option("no", "No")],
            recommend="yes",
        )
        deck.answer(conn, f"c{n}", action="answer", value="yes")
        conn.execute(
            "UPDATE cards SET answered_at = ? WHERE key = ?",
            (f"2026-01-01T{n // 60:02d}:{n % 60:02d}:00+00:00", f"c{n}"),
        )
    conn.commit()
    assert 'id="answered-c0"' not in _get(app, "/answered").body
    assert 'id="answered-c0"' in _get(app, "/answered?card=c0").body


def test_a_routines_older_runs_are_on_later_pages(conn) -> None:
    for n in range(paging.PAGE_SIZE + 2):
        conn.execute(
            "INSERT INTO routine_runs (routine, run_id, started_by, started_at, updated_at, "
            "status, steps, current_step, inputs, run_dir) "
            "VALUES ('digest', ?, 'user', ?, '', 'succeeded', '[]', 0, '{}', '')",
            (f"run-{n:03d}", f"2026-01-01T00:{n:02d}:00+00:00"),
        )
    conn.commit()
    from middle_manager.command_center import routines_page

    assert routines.run_count(conn, "digest") == paging.PAGE_SIZE + 2
    latest = routines_page._history(_req(conn), "digest")
    assert "run-051" in latest and "run-001" not in latest
    older = routines_page._history(_req(conn, {"page": "2"}), "digest")
    assert "run-001" in older and "run-051" not in older
