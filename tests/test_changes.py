"""The changes feed every Command Center page polls: the cursor, each kind, and who may read it."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest

from middle_manager import deck
from middle_manager.command_center import changes, docs, inbox, maps, routines, server, web
from middle_manager.state import init_db
from test_command_center import TOKEN, Headers, _card, _get, _post
from test_maps import _spec
from test_routines import _make

PAGES = (
    "/",
    "/answered",
    "/replies",
    "/proposals",
    "/history",
    "/history/decisions",
    "/maps",
    "/routines",
)


@pytest.fixture
def conn(mm_home):
    return init_db()


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


def _changes(app, since=None, *, mine=None, cookie=TOKEN, host="127.0.0.1:7717"):
    path = "/api/changes"
    query = []
    if since is not None:
        query.append("since=" + quote(since))
    if mine:
        query.append("mine=" + quote(",".join(mine)))
    if query:
        path += "?" + "&".join(query)
    headers = Headers(Host=host)
    if cookie is not None:
        headers["Cookie"] = f"{server.COOKIE}={cookie}"
    return app.handle("GET", path, headers, b"")


def _poll(app, since, **kw) -> dict:
    r = _changes(app, since, **kw)
    assert r.status == 200, r.body
    return json.loads(r.body)


def _page_cursor(app, path="/") -> str:
    body = _get(app, path).body
    match = re.search(r'<meta name="mm-cursor" content="([^"]+)">', body)
    assert match, "every page carries the cursor it was rendered with"
    return match.group(1)


def _mention(item_id="m1", **extra):
    return {"id": item_id, "sender": "Ana", "channel_name": "general", "text": "hi", **extra}


def _run_row(conn, run_id, *, status, at, routine="check"):
    conn.execute(
        "INSERT INTO routine_runs (routine, run_id, started_at, finished_at, updated_at, status, "
        "run_dir) VALUES (?, ?, ?, ?, ?, ?, '/r')",
        (routine, run_id, at, at if status != "waiting" else None, at, status),
    )
    conn.commit()


# --------------------------------------------------------------------------- who may read it


def test_the_feed_needs_the_loopback_host_and_the_session_cookie(app) -> None:
    assert _changes(app).status == 200
    assert _changes(app, cookie=None).status == 403
    assert _changes(app, cookie="wrong" * 9).status == 403
    assert _changes(app, host="evil.test:7717").status == 421
    assert _changes(app, host="127.0.0.1:9999").status == 421
    route, _, _ = web.find_route("GET", "/api/changes")
    assert route is not None and not route.public


def test_the_content_security_policy_allows_only_the_pages_own_scripts() -> None:
    # Polling uses fetch to this server (connect-src 'self') and the page's own inline
    # scripts, which carry the nonce; desktop notifications need no source at all.
    assert "script-src 'none';" in server.csp(None)
    assert server.csp("n1") == (
        "default-src 'none'; script-src 'nonce-n1'; style-src 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-src 'self'; "
        "base-uri 'self'; frame-ancestors 'none'"
    )


# --------------------------------------------------------------------------- the pages


@pytest.mark.parametrize("path", PAGES)
def test_every_page_carries_its_cursor_the_banner_and_the_poller(app, path) -> None:
    body = _get(app, path).body
    cursor = _page_cursor(app, path)
    assert changes.decode(cursor) is not None
    assert "/api/changes?since=" in body and "visibilitychange" in body
    assert 'data-notify role="region"' in body and 'aria-live="polite"' in body
    assert "data-desktop-toggle" in body and "Can't reach mm" in body
    assert "data-notify-refresh" in body and "data-notify-show" in body
    for item in web.NAV:
        assert f'data-nav="{item.key}"' in body


def test_the_page_never_reloads_itself_on_news() -> None:
    script = web._NOTIFY_SCRIPT
    assert "setTimeout(poll" in script and "15000" in script
    # The only reload is the Refresh button's, and it asks first when a form is dirty.
    assert script.count("location.reload()") == 1
    assert "dirty()" in script and "defaultValue" in script


def test_an_empty_installation_has_nothing_new(app) -> None:
    cursor = _page_cursor(app)
    data = _poll(app, cursor)
    assert data["items"] == [] and data["count"] == 0 and data["kinds"] == {}
    assert data["cursor"] == cursor and not data["reset"]
    first = _poll(app, None)
    assert first["items"] == [] and changes.decode(first["cursor"]) is not None


# --------------------------------------------------------------------------- the cursor


def test_items_in_the_same_second_as_the_cursor_still_count_once(app, conn) -> None:
    _card(conn, key="a", title="First")
    cursor = _page_cursor(app)
    assert _poll(app, cursor)["items"] == [], "what the page showed is not new"
    _card(conn, key="b", title="Second")  # very likely the same second as the cursor
    data = _poll(app, cursor)
    assert [i["title"] for i in data["items"]] == ["New card: Second"]
    again = _poll(app, data["cursor"])
    assert again["items"] == [], "the next cursor does not count it again"


def test_only_items_after_the_cursor_are_new(app, conn) -> None:
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    _run_row(conn, "20260101-000000-aaaa", status="succeeded", at=past)
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    cursor = changes.Cursor(at, frozenset())
    assert _poll(app, cursor.encode())["items"] == []
    future = (datetime.now(UTC) + timedelta(seconds=2)).isoformat(timespec="seconds")
    _run_row(conn, "20260101-000000-bbbb", status="failed", at=future)
    data = _poll(app, cursor.encode())
    assert [i["kind"] for i in data["items"]] == ["routine"]
    after = changes.decode(data["cursor"])
    assert after.at.isoformat() == future and after.keys == {"run:20260101-000000-bbbb:failed"}


def test_a_cursor_this_server_did_not_make_resets_quietly(app) -> None:
    data = _poll(app, "not-a-cursor")
    assert data["ok"] and data["reset"] and data["items"] == []
    assert changes.decode(data["cursor"]) is not None


def test_the_cursor_is_opaque_and_round_trips() -> None:
    at = datetime(2026, 12, 1, 14, 5, 7, tzinfo=UTC)
    text = changes.Cursor(at, frozenset({"card:x:1:t"})).encode()
    assert "2026" not in text and "card" not in text
    back = changes.decode(text)
    assert back.at == at and back.keys == {"card:x:1:t"}


def test_second_and_microsecond_stamps_compare_by_the_second() -> None:
    a = changes.second("2026-12-01T10:00:00+00:00")
    b = changes.second("2026-12-01T10:00:00.900000+00:00")
    assert a == b
    assert changes.floor_text(a) <= "2026-12-01T10:00:00+00:00"
    assert changes.floor_text(a) <= "2026-12-01T10:00:00.900000+00:00"


# --------------------------------------------------------------------------- every kind


def test_every_kind_arrives_with_a_title_and_a_link(app, conn) -> None:
    cursor = _page_cursor(app)
    _card(conn, key="cap", title="Cap saved searches?")
    inbox.sync(conn, [_mention("m1"), _mention("m2", sender="Ben")])
    inbox.write_draft(conn, "m1", "Sounds good")
    docs.add(conn, key="plan", title="The plan", text="## One\nbody", fmt="markdown")
    maps.add(conn, _spec())
    doc_comment = docs.add_comment(conn, "plan", "one", "Why?")
    docs.resolve(conn, "plan", doc_comment, "Because.")
    map_comment = maps.add_comment(conn, "launch", "ui", "Who owns it?")
    maps.resolve(conn, "launch", map_comment, "Ana does.")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    _run_row(conn, "20261201-000000-aaaa", status="succeeded", at=now)
    _run_row(conn, "20261201-000000-bbbb", status="waiting", at=now, routine="triage")

    data = _poll(app, cursor)
    by_kind: dict[str, list[dict]] = {}
    for item in data["items"]:
        by_kind.setdefault(item["kind"], []).append(item)
    assert data["kinds"] == {k: len(v) for k, v in by_kind.items()}
    assert data["count"] == len(data["items"])
    assert set(by_kind) == {"card", "mention", "draft", "proposal", "map", "reply", "routine"}
    assert by_kind["card"][0]["link"] == "/#card=cap"
    assert {i["link"] for i in by_kind["mention"]} == {"/replies/m1", "/replies/m2"}
    assert by_kind["draft"][0]["title"] == "Draft written: your reply to Ana"
    assert by_kind["proposal"][0]["title"] == "New proposal: The plan"
    assert by_kind["map"][0]["link"] == "/maps/launch"
    assert {i["link"] for i in by_kind["reply"]} == {"/proposals/plan", "/maps/launch"}
    titles = {i["title"] for i in by_kind["routine"]}
    assert titles == {"Routine check finished", "Routine triage is waiting on the manager"}
    for item in data["items"]:
        assert item["link"].startswith("/") and item["title"] and item["at"]


def test_revisions_count_as_new_and_the_users_own_view_does_not(app, conn) -> None:
    _card(conn, key="cap", title="Cap?")
    docs.add(conn, key="plan", title="The plan", text="## One\nbody", fmt="markdown")
    maps.add(conn, _spec())
    cursor = _page_cursor(app)
    _get(app, "/proposals/plan")  # opening it marks it viewed
    _get(app, "/maps/launch")
    assert _poll(app, cursor)["items"] == []
    deck.add_card(
        conn,
        key="cap",
        title="Cap at fifty?",
        options=[deck.Option("y", "Yes"), deck.Option("n", "No")],
        recommend="y",
    )
    docs.add(conn, key="plan", title="The plan", text="## One\nchanged", fmt="markdown")
    maps.add(conn, _spec(title="The launch waits on two checks"))
    titles = sorted(i["title"] for i in _poll(app, cursor)["items"])
    assert titles == [
        "Card revised: Cap at fifty?",
        "Map revised: The launch waits on two checks",
        "Proposal revised: The plan",
    ]


def test_closed_items_are_not_news(app, conn) -> None:
    cursor = _page_cursor(app)
    inbox.sync(conn, [_mention("m1", replied=True)])
    deck.add_card(
        conn,
        key="gone",
        title="Gone",
        options=[deck.Option("y", "Yes"), deck.Option("n", "No")],
        recommend="y",
    )
    deck.withdraw(conn, "gone")
    assert _poll(app, cursor)["items"] == []


# --------------------------------------------------------------------------- badges


def test_the_badges_match_the_nav(app, conn) -> None:
    _card(conn, key="a")
    _card(conn, key="b", title="Another")
    inbox.sync(conn, [_mention("m1")])
    maps.add(conn, _spec())
    body = _get(app, "/history").body
    data = _poll(app, _page_cursor(app))
    assert data["badges"] == web.nav_counts(conn)
    assert data["badges"]["deck"] == 2 and data["badges"]["replies"] == 1
    assert data["badges"]["maps"] == 1 and set(data["badges"]) == {n.key for n in web.NAV}
    for key, count in data["badges"].items():
        link = re.search(rf'<a href="[^"]*" data-nav="{key}"[^>]*>(.*?)</a>', body).group(1)
        assert (f">{count}</span>" in link) == bool(count)


# --------------------------------------------------------------------------- self-caused


def test_what_the_user_did_in_the_tab_is_not_news(app, conn) -> None:
    _card(conn, key="cap")
    docs.add(conn, key="plan", title="The plan", text="## One\nbody", fmt="markdown")
    cursor = _page_cursor(app)
    assert _post(app, "/api/deck/answer", {"key": "cap", "value": "fifty"}).status == 200
    assert _post(app, "/api/proposals/plan/comment", {"section": "one", "body": "Hm"}).status == 200
    data = _poll(app, cursor)
    assert data["items"] == [], "the user's own answer and comment are not new"
    assert data["badges"]["deck"] == 0, "but the badge moves"


def test_a_routine_run_this_tab_started_is_left_out(app, conn) -> None:
    _make()
    cursor = _page_cursor(app, "/routines")
    started = json.loads(_post(app, "/api/routines/check/run", {"input.who": "ben"}).body)
    assert started["mine"] == f"run:{started['run']}"
    routines.wait_for_background()
    mine = _poll(app, cursor, mine=[started["mine"]])
    assert mine["items"] == [], "the tab that started it is not told it arrived"
    other_tab = _poll(app, cursor)
    assert [i["kind"] for i in other_tab["items"]] == ["routine"]
    assert changes.decode(mine["cursor"]) == changes.decode(other_tab["cursor"])


def test_the_frame_remembers_what_this_tab_started() -> None:
    script = web._FRAME_SCRIPT
    assert "mm.remember(j.mine)" in script and "sessionStorage" in script


# --------------------------------------------------------------------------- performance


def test_the_feed_stays_fast_with_thousands_of_rows(app, conn) -> None:
    old = (datetime.now(UTC) - timedelta(days=3)).isoformat(timespec="seconds")
    conn.executemany(
        "INSERT INTO cards (key, kind, title, status, created_at, updated_at) "
        "VALUES (?, 'decision', ?, ?, ?, ?)",
        [(f"c{i}", f"Card {i}", "answered" if i % 10 else "open", old, old) for i in range(3000)],
    )
    conn.executemany(
        "INSERT INTO inbox_items (id, text, state, first_seen_at, updated_at, draft, draft_at) "
        "VALUES (?, 'x', ?, ?, ?, ?, ?)",
        [
            (f"m{i}", "sent" if i % 10 else "open", old, old, "d" if i % 3 == 0 else None, old)
            for i in range(5000)
        ],
    )
    conn.executemany(
        "INSERT INTO routine_runs (routine, run_id, started_at, finished_at, updated_at, status, "
        "run_dir) VALUES ('check', ?, ?, ?, ?, 'succeeded', '/r')",
        [(f"20260101-{i:06d}-aaaa", old, old, old) for i in range(5000)],
    )
    conn.executemany(
        "INSERT INTO docs (key, title, format, sections, created_at, updated_at) "
        "VALUES (?, ?, 'markdown', '[]', ?, ?)",
        [(f"d{i}", f"Doc {i}", old, old) for i in range(2000)],
    )
    conn.commit()
    cursor = _page_cursor(app)
    _card(conn, key="fresh", title="Fresh")
    started = time.perf_counter()
    for _ in range(5):
        data = _poll(app, cursor)
    took = (time.perf_counter() - started) / 5
    assert [i["title"] for i in data["items"]] == ["New card: Fresh"]
    assert data["badges"]["deck"] == 301
    assert took < 0.5, f"one poll took {took:.3f}s"


def test_a_big_batch_in_one_second_moves_the_cursor_past_it(app, conn) -> None:
    inbox.sync(conn, [_mention(f"m{i}") for i in range(changes.MAX_CURSOR_KEYS + 5)])
    cursor = changes.decode(_page_cursor(app, "/replies"))
    assert cursor.keys == frozenset(), "the cursor stays small"
    assert _poll(app, cursor.encode())["items"] == [], "and the batch the page showed is not new"
