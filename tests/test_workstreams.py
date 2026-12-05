"""Workstreams: the manager's sync, active vs inactive, Unsorted, the pages and messages."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import cli, deck, hooks, watch
from middle_manager.command_center import docs, inbox, maps, routines, wake, web, workstreams
from middle_manager.state import db, store
from test_command_center import DOC, HOSTILE, _get, _post, app, conn  # noqa: F401 - fixtures
from test_maps import _spec as _map_spec
from test_routines import _make, _manifest

LATER = datetime.now(UTC) + timedelta(days=workstreams.RECENT_DAYS + 7)


def _sync(conn, *entries, retire_missing=False):  # noqa: F811
    specs, retire = workstreams.parse_sync(
        {"workstreams": list(entries), "retire_missing": retire_missing}
    )
    return workstreams.sync(conn, specs, retire_missing=retire)


def _ws(key="search", title="Make search faster", items=(), links=(), **more) -> dict:
    return {
        "key": key,
        "title": title,
        "summary": "Two tasks in flight.",
        "items": list(items),
        "links": list(links),
        **more,
    }


def _state(conn, key="search", now=None) -> workstreams.Workstream:  # noqa: F811
    return workstreams.get(workstreams.Context(conn, now), key)


def _task(conn, title="Index saved searches", status="in_progress") -> tuple[int, int]:  # noqa: F811
    run_id = store.create_run(conn, title)
    task_id = store.add_task(conn, run_id=run_id, title=title)
    store.set_task_status(conn, task_id, status)
    return run_id, task_id


# --------------------------------------------------------------------------- the schema


def test_an_older_database_gains_the_workstream_tables(conn) -> None:  # noqa: F811
    conn.execute("DROP TABLE workstream_links")
    conn.execute("DROP TABLE workstreams")
    conn.execute("PRAGMA user_version = 34")
    conn.commit()
    migrated = db.init_db()
    assert db.schema_version(migrated) == db.SCHEMA_VERSION == 35
    assert _sync(migrated, _ws())["added"] == 1


# --------------------------------------------------------------------------- the sync


def test_a_sync_is_idempotent_and_replaces_items_and_links_in_order(conn) -> None:  # noqa: F811
    _, task_id = _task(conn)
    entry = _ws(
        items=[{"kind": "task", "ref": task_id}, {"kind": "doc", "ref": "plan"}],
        links=[{"url": "https://forge.example.com/acme/web-app/pull/7", "label": "Index PR"}],
    )
    first = _sync(conn, entry)
    assert first["added"] == 1 and first["missing"] == ["doc plan"]
    stamp = conn.execute("SELECT updated_at FROM workstreams").fetchone()[0]
    again = _sync(conn, entry)
    assert again["unchanged"] == 1 and again["added"] == again["updated"] == 0
    assert conn.execute("SELECT updated_at FROM workstreams").fetchone()[0] == stamp
    assert conn.execute("SELECT COUNT(*) FROM workstream_links").fetchone()[0] == 3

    entry["items"] = [{"kind": "doc", "ref": "plan"}]
    entry["summary"] = "One task left."
    assert _sync(conn, entry)["updated"] == 1
    ws = _state(conn)
    assert ws.summary == "One task left." and ws.tasks == []
    assert [(i.kind, i.ref) for i in ws.items] == [("doc", "plan")]
    assert ws.links == [("https://forge.example.com/acme/web-app/pull/7", "Index PR")]


def test_keys_left_out_are_kept_unless_retired(conn) -> None:  # noqa: F811
    _sync(conn, _ws("a", "A"), _ws("b", "B"), _ws("c", "C"))
    _sync(conn, _ws("a", "A"))
    assert {r[0] for r in conn.execute("SELECT key FROM workstreams WHERE retired_at IS NULL")} == {
        "a",
        "b",
        "c",
    }
    counts = _sync(conn, _ws("a", "A"), _ws("b", "B", retired=True))
    assert counts["retired"] == 1 and _state(conn, "b").retired
    assert _sync(conn, _ws("a", "A"), retire_missing=True)["retired"] == 1  # c; b already is
    assert _state(conn, "c").retired and not _state(conn, "a").retired
    _sync(conn, _ws("c", "C"))  # back in a later sync: no longer retired
    assert not _state(conn, "c").retired


@pytest.mark.parametrize(
    "bad",
    [
        {"workstreams": "no"},
        [{"key": "has space", "title": "T"}],
        [{"key": "k"}],
        [{"key": "k", "title": "T"}, {"key": "k", "title": "Again"}],
        [{"key": "k", "title": "T", "items": [{"kind": "spaceship", "ref": "1"}]}],
        [{"key": "k", "title": "T", "items": [{"kind": "task", "ref": "twelve"}]}],
        [{"key": "k", "title": "T", "links": [{"url": "javascript:alert(1)"}]}],
        [{"key": "k", "title": "T", "links": [{"url": "ftp://example.com/x"}]}],
    ],
)
def test_a_bad_sync_file_is_refused_whole(conn, bad) -> None:  # noqa: F811
    with pytest.raises(workstreams.WorkstreamError):
        specs, _ = workstreams.parse_sync(bad)
        workstreams.sync(conn, specs)
    assert conn.execute("SELECT COUNT(*) FROM workstreams").fetchone()[0] == 0


def test_mm_workstream_sync_list_and_show(conn, tmp_path, capsys) -> None:  # noqa: F811
    _, task_id = _task(conn)
    f = tmp_path / "ws.json"
    f.write_text(json.dumps({"workstreams": [_ws(items=[{"kind": "task", "ref": task_id}])]}))
    assert cli.main(["workstream", "sync", "--file", str(f)]) == 0
    assert "1 new" in capsys.readouterr().out
    assert cli.main(["workstream", "sync", "--file", str(f)]) == 0
    assert "1 unchanged" in capsys.readouterr().out
    assert cli.main(["workstream", "list"]) == 0
    assert "search [active] Make search faster" in capsys.readouterr().out
    assert cli.main(["workstream", "show", "search", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["active"] and shown["tasks"][0]["id"] == task_id
    assert cli.main(["workstream", "show", "nope"]) == 1
    f.write_text("{not json")
    assert cli.main(["workstream", "sync", "--file", str(f)]) == 1


# --------------------------------------------------------------------------- active or not


def test_an_open_task_keeps_a_workstream_active_and_a_closed_one_does_not(conn) -> None:  # noqa: F811
    _, task_id = _task(conn)
    _sync(conn, _ws(items=[{"kind": "task", "ref": task_id}]))
    assert _state(conn, now=LATER).active
    store.set_task_status(conn, task_id, "closed")
    assert not _state(conn, now=LATER).active


def test_an_open_run_keeps_it_active_and_brings_its_tasks(conn) -> None:  # noqa: F811
    run_id, task_id = _task(conn)
    _sync(conn, _ws(items=[{"kind": "run", "ref": run_id}]))
    ws = _state(conn, now=LATER)
    assert [t.id for t in ws.tasks] == [task_id] and ws.active
    store.set_task_status(conn, task_id, "closed")
    store.set_run_status(conn, run_id, "running")  # the run alone still open
    assert _state(conn, now=LATER).active
    store.set_run_status(conn, run_id, "closed")
    assert not _state(conn, now=LATER).active


def test_an_open_todo_keeps_it_active(conn) -> None:  # noqa: F811
    todo = store.add_todo(conn, "Ask about the rollout date")
    _sync(conn, _ws(items=[{"kind": "todo", "ref": todo}]))
    assert _state(conn, now=LATER).active
    store.update_todo(conn, todo, status="done")
    assert not _state(conn, now=LATER).active


def test_a_card_on_the_deck_keeps_it_active(conn) -> None:  # noqa: F811
    deck.add_card(
        conn,
        key="limit",
        title="Cap saved searches?",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
    )
    _sync(conn, _ws(items=[{"kind": "card", "ref": "limit"}]))
    ws = _state(conn, now=LATER)
    assert ws.active and ws.items[0].href == "/#card=limit"
    conn.execute("UPDATE cards SET status = 'answered'")
    conn.commit()
    assert not _state(conn, now=LATER).active


def test_a_comment_waiting_on_a_reply_keeps_it_active(conn) -> None:  # noqa: F811
    docs.add(conn, key="next", title="Next", text=DOC, fmt="markdown")
    maps.add(conn, _map_spec())
    _sync(conn, _ws(items=[{"kind": "doc", "ref": "next"}, {"kind": "map", "ref": "launch"}]))
    assert not _state(conn, now=LATER).active
    doc_comment = docs.add_comment(conn, "next", "where-we-are", "Why?")
    assert _state(conn, now=LATER).active
    docs.resolve(conn, "next", doc_comment, "Because.")
    assert not _state(conn, now=LATER).active
    map_comment = maps.add_comment(conn, "launch", "check", "Who owns it?")
    ws = _state(conn, now=LATER)
    assert ws.active and {i.href for i in ws.items} == {"/proposals/next", "/maps/launch"}
    maps.resolve(conn, "launch", map_comment, "Ana.")
    assert not _state(conn, now=LATER).active


def test_a_routine_counts_while_scheduled_and_not_paused_or_while_a_run_is_open(
    conn,  # noqa: F811
) -> None:
    routine = _make(_manifest(schedule={"every": "1h"}))
    _sync(conn, _ws(items=[{"kind": "routine", "ref": "check"}]))
    assert _state(conn, now=LATER).active
    routines.set_paused(routine, True)
    assert not _state(conn, now=LATER).active
    conn.execute(
        "INSERT INTO routine_runs (routine, run_id, started_at, updated_at, status, run_dir) "
        "VALUES ('check', '20261204-000000-abcd', ?, ?, 'waiting', '/x')",
        (wake.now_iso(), wake.now_iso()),
    )
    conn.commit()
    assert _state(conn, now=LATER).active


def test_a_mention_waiting_on_a_reply_keeps_it_active(conn) -> None:  # noqa: F811
    inbox.sync(conn, [{"id": "m1", "sender": "Ana", "text": "can you look?", "ts": "1"}])
    _sync(conn, _ws(items=[{"kind": "inbox", "ref": "m1"}]))
    ws = _state(conn, now=LATER)
    assert ws.active and ws.items[0].href == "/replies/m1"
    inbox.sync(conn, [], complete=True)
    assert not _state(conn, now=LATER).active


def test_recent_activity_alone_keeps_it_active_for_the_window(conn) -> None:  # noqa: F811
    _sync(conn, _ws())
    now = datetime.now(UTC)
    assert _state(conn, now=now).active
    edge = now + timedelta(days=workstreams.RECENT_DAYS) - timedelta(minutes=1)
    assert _state(conn, now=edge).active
    assert not _state(conn, now=now + timedelta(days=workstreams.RECENT_DAYS, minutes=1)).active


def test_a_retired_workstream_is_neither_active_nor_inactive(conn) -> None:  # noqa: F811
    _, task_id = _task(conn)
    _sync(conn, _ws(items=[{"kind": "task", "ref": task_id}], retired=True))
    assert not _state(conn).active and _state(conn).retired


# --------------------------------------------------------------------------- unsorted


def test_open_work_no_workstream_covers_shows_as_unsorted(conn) -> None:  # noqa: F811
    run_a, task_a = _task(conn, "Covered by its run")
    _, task_b = _task(conn, "Nobody filed this")
    _, done = _task(conn, "Finished", status="closed")
    todo_free = store.add_todo(conn, "A loose end")
    todo_via_run = store.add_todo(conn, "Part of run A", run_id=run_a)
    _make(_manifest(schedule={"every": "1h"}))
    ctx = workstreams.Context(conn)
    left = workstreams.unsorted(ctx)
    assert {t.id for t in left.tasks} == {task_a, task_b}
    assert ("routine", "check") in {(i.kind, i.ref) for i in left.items}

    _sync(conn, _ws(items=[{"kind": "run", "ref": run_a}, {"kind": "routine", "ref": "check"}]))
    left = workstreams.unsorted(workstreams.Context(conn))
    assert [t.id for t in left.tasks] == [task_b]
    refs = {(i.kind, i.ref) for i in left.items}
    assert ("todo", str(todo_free)) in refs and ("todo", str(todo_via_run)) not in refs
    assert ("routine", "check") not in refs and done not in {t.id for t in left.tasks}

    _sync(conn, _ws(items=[{"kind": "run", "ref": run_a}], retired=True))  # retired covers nothing
    assert task_a in {t.id for t in workstreams.unsorted(workstreams.Context(conn)).tasks}


# --------------------------------------------------------------------------- the pages


def test_the_list_shows_unsorted_then_active_then_inactive_collapsed(app, conn) -> None:  # noqa: F811
    _, task_id = _task(conn, "Loose task")
    _sync(conn, _ws("live", "Live work"), _ws("quiet", "Quiet work"))
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat(timespec="seconds")
    conn.execute("UPDATE workstreams SET updated_at = ? WHERE key = 'quiet'", (old,))
    conn.commit()
    body = _get(app, "/workstreams").body
    unsorted_at = body.index('data-group="unsorted"')
    active_at = body.index('data-group="active"')
    inactive_at = body.index('<details class="ws-group" data-group="inactive"')
    assert unsorted_at < active_at < inactive_at
    assert body.index("Live work") < inactive_at < body.index("Quiet work")
    assert f'href="/tasks/{task_id}"' in body
    assert 'href="/workstreams"' in body and "data-ws-message" in body  # nav and message box
    assert any(n.key == "workstreams" and n.path == "/workstreams" for n in web.NAV)


def test_the_detail_page_links_every_item_and_escapes_what_it_shows(app, conn) -> None:  # noqa: F811
    _, task_id = _task(conn, HOSTILE)
    docs.add(conn, key="next", title=HOSTILE, text=DOC, fmt="markdown")
    _sync(
        conn,
        {
            "key": "search",
            "title": HOSTILE,
            "summary": HOSTILE,
            "items": [
                {"kind": "task", "ref": task_id},
                {"kind": "doc", "ref": "next"},
                {"kind": "map", "ref": "gone"},
            ],
            "links": [{"url": "https://example.com/t/1?a=1&b=2", "label": HOSTILE}],
        },
    )
    workstreams.send_message(conn, HOSTILE, "search")
    response = _get(app, "/workstreams/search")
    assert response.status == 200
    body = response.body
    assert HOSTILE not in body and "&lt;script&gt;" in body
    assert f'href="/tasks/{task_id}"' in body and 'href="/proposals/next"' in body
    assert 'href="https://example.com/t/1?a=1&amp;b=2" target="_blank"' in body
    assert "not found" in body  # a map that is not in state
    assert 'data-workstream="search"' in body
    assert _get(app, "/workstreams/nope").status == 404
    list_body = _get(app, "/workstreams").body
    assert HOSTILE not in list_body


def test_a_message_post_records_a_request_and_raises_the_event(app, conn) -> None:  # noqa: F811
    _sync(conn, _ws())
    response = _post(app, "/api/workstreams/message", {"text": "Ship it?", "workstream": "search"})
    assert response.status == 200
    request_id = json.loads(response.body)["request"]
    (req,) = wake.pending(conn)
    assert req["id"] == request_id and req["kind"] == wake.APP_MESSAGE
    assert (
        "Ship it?" in req["subject"]
        and req["ack"] == f'mm app reply {request_id} --text "<your reply>"'
    )
    event = conn.execute("SELECT * FROM events WHERE id = ?", (req["event_id"],)).fetchone()
    assert event["kind"] == "app_message" and "app_message" in store.ACTIONABLE_KINDS
    assert json.loads(event["payload"])["workstream"] == "search"

    general = _post(app, "/api/workstreams/message", {"text": "Anything for me today?"})
    assert general.status == 200
    assert [m.text for m in workstreams.messages(conn, None)] == ["Anything for me today?"]
    for data in ({"text": "   "}, {"text": "hi", "workstream": "nope"}):
        assert _post(app, "/api/workstreams/message", data).status == 409
    assert _post(app, "/api/workstreams/message", {"text": "x"}, token=None).status == 403
    assert (
        _post(app, "/api/workstreams/message", {"text": "x"}, origin="http://evil.test").status
        == 403
    )
    assert len(wake.pending(conn)) == 2


def test_mm_app_reply_stores_the_reply_and_the_thread_shows_each_state(app, conn, capsys) -> None:  # noqa: F811
    _sync(conn, _ws())
    request_id = workstreams.send_message(conn, "Is the index done?", "search")
    assert 'data-state="sent"' in _get(app, "/workstreams/search").body
    assert cli.main(["app", "pending"]) == 0  # the manager picks it up
    assert 'data-state="seen"' in _get(app, "/workstreams/search").body
    assert cli.main(["app", "ack", str(request_id)]) == 1  # only a reply closes it
    assert "is a message" in capsys.readouterr().err
    assert (
        cli.main(["app", "reply", str(request_id), "--text", "  Yes, merged this morning. "]) == 0
    )
    row = conn.execute("SELECT * FROM app_requests WHERE id = ?", (request_id,)).fetchone()
    assert row["handled_note"] == "Yes, merged this morning." and row["handled_at"]
    assert wake.pending(conn) == []
    body = _get(app, "/workstreams/search").body
    assert 'data-state="replied"' in body and "Yes, merged this morning." in body
    assert cli.main(["app", "reply", str(request_id), "--text", "again"]) == 1  # already handled
    assert cli.main(["app", "reply", "999", "--text", "x"]) == 1
    deck.add_card(
        conn,
        key="limit",
        title="Cap?",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
    )
    from middle_manager.command_center import pages

    *_, card_request = pages.answer_card(conn, "limit", action="answer", value="a")
    capsys.readouterr()
    assert cli.main(["app", "reply", str(card_request), "--text", "x"]) == 1
    assert "mm app ack" in capsys.readouterr().err


def test_a_message_reaches_the_hooks_and_the_heartbeat(conn, monkeypatch) -> None:  # noqa: F811
    monkeypatch.delenv("MM_DEV", raising=False)
    _sync(conn, _ws())
    workstreams.send_message(conn, "Please pause the cache work", "search")
    reason = hooks.stop_block_reason(conn, {})
    assert reason and "The user did 1 thing(s) in the Command Center" in reason
    assert "Please pause the cache work" in reason and "Make search faster" in reason
    start = hooks.session_start_context(conn) or ""
    assert "Please pause the cache work" in start and "mm app reply" in start
    snapshot = watch.tick(conn, since_event_id=0)
    assert snapshot["new_events"].get("app_message") == 1


def test_a_reply_reaches_open_pages_through_the_changes_feed(app, conn) -> None:  # noqa: F811
    _sync(conn, _ws())
    cursor = json.loads(_get(app, "/api/changes").body)["cursor"]
    request_id = workstreams.send_message(conn, "Status?", "search")
    wake.reply(conn, request_id, "On track.")
    feed = json.loads(_get(app, f"/api/changes?since={cursor}").body)
    replies = [i for i in feed["items"] if i["kind"] == "reply"]
    assert replies and replies[0]["link"] == "/workstreams/search#messages"
    assert "On track." in replies[0]["title"]
