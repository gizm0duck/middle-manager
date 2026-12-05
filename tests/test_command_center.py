"""The Command Center: its security, its pages, and how the browser's answers reach the manager."""

from __future__ import annotations

import http.client
import json
import os
import re
import stat
import webbrowser
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

import pytest

from middle_manager import board, cli, deck, deck_page, hooks, watch, worker_process
from middle_manager.command_center import docs, history, inbox, server, shell, signin, wake, web
from middle_manager.config import AppPolicy
from middle_manager.state import init_db, store
from middle_manager.supervisor.runner import worker_env

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'
TOKEN = "t" * 43


class Headers(dict):
    """A header mapping with the ``get`` the handler uses, like ``http.client`` gives it."""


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


def _get(app, path, host="127.0.0.1:7717", cookie=TOKEN):
    headers = Headers(Host=host)
    if cookie is not None:
        headers["Cookie"] = f"{server.COOKIE}={cookie}"
    return app.handle("GET", path, headers, b"")


def _post(app, path, data, *, token=TOKEN, cookie=TOKEN, origin="http://127.0.0.1:7717", host=None):
    headers = Headers(Host=host or "127.0.0.1:7717")
    if origin is not None:
        headers["Origin"] = origin
    if cookie is not None:
        headers["Cookie"] = f"{server.COOKIE}={cookie}"
    if token is not None:
        headers[server.TOKEN_HEADER] = token
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    return app.handle("POST", path, headers, urlencode(data).encode())


def _card(conn, key="limit", title="Cap saved searches?"):
    return deck.add_card(
        conn,
        key=key,
        title=title,
        options=[deck.Option("none", "No limit"), deck.Option("fifty", "Fifty")],
        recommend="fifty",
    )


# --------------------------------------------------------------------------- security


def test_a_request_for_another_host_is_refused(app) -> None:
    for host in ("evil.test:7717", "127.0.0.1:9999", "", "127.0.0.1.evil.test:7717"):
        response = _get(app, "/", host=host)
        assert response.status == 421, host
        assert "Waiting on you" not in response.body
    assert _get(app, "/", host="127.0.0.1:7717").status == 200


def test_localhost_is_redirected_to_the_loopback_address_so_drafts_share_one_store(app) -> None:
    for path in ("/", "/answered?q=a%20b", "/api/changes"):
        response = _get(app, path, host="localhost:7717")
        assert response.status == 308, path
        assert response.headers["Location"] == f"http://127.0.0.1:7717{path}"
        assert "Waiting on you" not in response.body
    # A POST from an old localhost tab is not redirected: it is checked and handled.
    assert _post(app, "/api/deck/answer", {"key": "x"}, host="localhost:7717").status == 409


def test_a_post_without_the_token_or_from_another_origin_changes_nothing(app, conn) -> None:
    _card(conn)
    data = {"key": "limit", "action": "answer", "value": "fifty"}
    cases = [
        {"token": None},
        {"token": "wrong"},
        {"cookie": None},
        {"cookie": "wrong"},
        {"origin": None},
        {"origin": "http://evil.test"},
        {"origin": "http://127.0.0.1:7717.evil.test"},
        {"host": "evil.test:7717"},
    ]
    for case in cases:
        response = _post(app, "/api/deck/answer", data, **case)
        assert response.status in (403, 421), case
        assert deck.find(conn, "limit") is not None, case
    assert wake.pending(conn) == []
    assert _post(app, "/api/deck/answer", data).status == 200
    assert deck.find(conn, "limit") is None


def test_a_get_never_changes_state(app, conn) -> None:
    _card(conn)
    response = _get(app, "/api/deck/answer?key=limit&action=answer&value=fifty")
    assert response.status == 405
    assert deck.find(conn, "limit") is not None
    assert _get(app, "/nowhere").status == 404


def test_the_token_is_owner_only_and_stable(mm_home) -> None:
    first = server.load_token()
    assert len(first) >= 32
    mode = stat.S_IMODE(os.stat(server.token_path()).st_mode)
    assert mode == 0o600
    assert server.load_token() == first


def test_the_real_server_binds_loopback_and_shows_pages_only_after_sign_in(conn) -> None:
    app = server.App(port=0, token=TOKEN, supervisor_up=lambda: False)
    httpd, _thread = server.start_background(app)
    try:
        host, port = httpd.server_address
        assert host == "127.0.0.1" and port == app.port
        c = http.client.HTTPConnection(host, port, timeout=5)
        me = {"Host": f"127.0.0.1:{port}"}
        c.request("GET", "/", headers=me)
        r = c.getresponse()
        assert r.status == 401 and r.getheader("Set-Cookie") is None
        assert TOKEN not in r.read().decode()
        c.request("GET", urlsplit(signin.link(server.url(port))).path + "?code=wrong", headers=me)
        r = c.getresponse()
        assert r.status == 401 and r.getheader("Set-Cookie") is None
        r.read()
        c.request("GET", signin.link(server.url(port))[len(server.url(port)) - 1 :], headers=me)
        r = c.getresponse()
        r.read()
        cookie = r.getheader("Set-Cookie")
        assert r.status == 303 and r.getheader("Location") == "/"
        assert f"{server.COOKIE}={TOKEN}" in cookie
        assert "SameSite=Strict" in cookie and "HttpOnly" in cookie
        c.request("GET", "/", headers={**me, "Cookie": cookie.split(";")[0]})
        r = c.getresponse()
        body = r.read().decode()
        assert r.status == 200
        policy = r.getheader("Content-Security-Policy")
        nonce = re.search(r"script-src 'nonce-([^']+)'", policy).group(1)
        assert "script-src 'unsafe-inline'" not in policy
        assert body.count(f'<script nonce="{nonce}">') == body.count("<script") == 4
        assert r.getheader("X-Frame-Options") == "DENY"
        assert "frame-ancestors 'none'" in r.getheader("Content-Security-Policy")
        assert "Supervisor not running" in body
        c.request("GET", "/", headers={"Host": "evil.test"})
        assert c.getresponse().status == 421
        assert server.is_running(port)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_every_page_and_read_needs_a_signed_in_browser(app, conn) -> None:
    _card(conn)
    paths = ["/", "/answered", "/replies", "/proposals", "/documents", "/maps", "/routines"]
    for path in [*paths, "/history", "/history/decisions", "/nowhere"]:
        for cookie in (None, "wrong", "é"):
            response = _get(app, path, cookie=cookie)
            assert response.status == 401, (path, cookie)
            assert TOKEN not in response.body and "Cap saved searches?" not in response.body
            assert "Set-Cookie" not in response.headers
    for path in ("/api/changes", "/api/replies/m1", "/api/routines/r/runs/20260101-000000-abcd"):
        assert _get(app, path, cookie=None).status == 403, path
    ping = _get(app, "/api/ping", cookie=None)
    assert ping.status == 200 and TOKEN not in ping.body


def test_a_sign_in_code_works_once_and_expires(app, mm_home) -> None:
    code = signin.issue()
    stored = list((mm_home / "command-center" / "logins").iterdir())
    assert [stat.S_IMODE(f.stat().st_mode) for f in stored] == [0o600]
    assert code not in stored[0].name, "only a hash is kept"
    first = _get(app, f"/login?code={code}", cookie=None)
    assert first.status == 303 and TOKEN in first.headers["Set-Cookie"]
    again = _get(app, f"/login?code={code}", cookie=None)
    assert again.status == 401 and "already used or has expired" in again.body
    late = signin.issue()
    old = datetime.now().timestamp() - signin.LIFETIME_SECONDS - 5
    for f in (mm_home / "command-center" / "logins").iterdir():
        os.utime(f, (old, old))
    assert _get(app, f"/login?code={late}", cookie=None).status == 401
    for bad in ("", "../token", "a/b", "x" * 500):
        assert _get(app, f"/login?code={bad}", cookie=None).status == 401, bad


def test_the_sign_in_page_links_only_to_this_server(app) -> None:
    assert 'href="/maps/launch?a=1"' in _get(app, "/maps/launch?a=1", cookie=None).body
    for path in ("//evil.test/", "/\\evil.test/"):
        body = _get(app, path, cookie=None).body
        assert "evil.test" not in body and 'href="/"' in body, path
    assert '"><script>' not in _get(app, '/"><script>alert(1)</script>', cookie=None).body


def test_mm_app_opens_a_one_time_link_and_prints_no_secret(app, conn, monkeypatch, capsys) -> None:
    from middle_manager import config

    monkeypatch.delenv(config.APP_SWITCH_ENV)  # a test of the app opts in; nothing binds here
    opened: list[str] = []
    monkeypatch.setattr(server, "is_running", lambda port: True)
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    assert cli.main(["app"]) == 0
    out = capsys.readouterr().out
    assert out.strip() == server.url(7717)
    assert _get(app, opened[0][len(server.url(7717)) - 1 :], cookie=None).status == 303
    assert cli.main(["app", "link"]) == 0
    link = capsys.readouterr().out.strip().splitlines()[-1]
    assert _get(app, link[len(server.url(7717)) - 1 :], cookie=None).status == 303


def test_a_worker_can_not_sign_in_or_answer_for_the_user(app, conn, monkeypatch, capsys) -> None:
    _card(conn)
    monkeypatch.setenv(worker_process.ENV, "1")
    monkeypatch.setattr(webbrowser, "open", lambda url: pytest.fail("opened a browser"))
    for argv in (
        ["app"],
        ["app", "link"],
        ["app", "serve"],
        ["deck", "answer", "limit", "--answer", "fifty"],
    ):
        # Refused at dispatch now, before the command's own guard runs (finding C1).
        assert cli.main(argv) == 2, argv
        assert "is not a worker command" in capsys.readouterr().err
    assert deck.find(conn, "limit") is not None
    assert not (signin._folder()).exists()


def test_the_runner_marks_every_worker_process(mm_home) -> None:
    assert worker_env({}, task_values={worker_process.ENV: ""})[worker_process.ENV] == "1"


def test_a_card_body_can_not_run_anything_in_the_page(app, conn) -> None:
    deck.add_card(
        conn,
        key="hostile",
        title="Pick one",
        body=f"<p>Kept <strong>words</strong></p>{HOSTILE}</div></form><input name=value>",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
    )
    for body in (_get(app, "/").body, deck_page.render(deck.open_cards(conn))):
        assert "<p>Kept <strong>words</strong></p>" in body
        assert HOSTILE not in body and "alert(" not in body
        assert "onerror" not in body and "<input name=value>" not in body


# --------------------------------------------------------------------------- the sidebar


def test_the_sidebar_counts_open_cards_and_unanswered_mentions(app, conn) -> None:
    _card(conn, "a")
    _card(conn, "b", "Rename the button?")
    board.add("Pick a launch date", blocked_on="user", conn=conn)
    inbox.sync(conn, [{"id": "m1", "text": "hi", "ts": "1"}, {"id": "m2", "text": "yo", "ts": "2"}])
    body = _get(app, "/").body
    assert 'Your desk</span> <span class="cc-badge" aria-label="3 open">3</span>' in body
    assert 'Replies</span> <span class="cc-badge" aria-label="2 open">2</span>' in body
    assert "Supervisor running · 0 workers" in body
    for label in ("Maps", "Routines", "Documents", "Proposals", "History"):
        assert f'<span class="cc-nav__label">{label}</span></a>' in body
    nav = body.split('<nav class="cc-nav"', 1)[1].split("</nav>", 1)[0]
    assert "Waiting on you" not in nav and "The plan" not in nav
    assert 'aria-label="Middle Manager, home"' in body
    assert "<span>MIDDLE</span>" in body and 'class="cc-mark__second">MANAGER</span>' in body
    assert 'rel="icon" href="data:image/svg+xml,' in body


def test_the_nav_marks_the_current_section_with_the_accent(app, conn) -> None:
    body = _get(app, "/history").body
    assert 'href="/history" data-nav="history" aria-current="page"' in body
    assert 'data-nav="deck" aria-current' not in body
    assert "--mm-accent: #E4502B" in body, "the accent is a token in the app stylesheet"
    assert '.cc-nav a[aria-current="page"]' in body


def test_the_sidebar_marks_exactly_the_current_section(app, conn) -> None:
    order = [item.key for item in web.NAV]
    assert order[:4] == ["deck", "workstreams", "tasks", "maps"] and order[-1] == "history"
    assert len(order) <= 9, "the desktop app's Go menu takes nine sections"
    for item in web.NAV:
        body = _get(app, item.path).body
        nav = body.split('<nav class="cc-nav" aria-label="Sections">', 1)[1].split("</nav>", 1)[0]
        assert re.findall(r'data-nav="([^"]+)"', nav) == order, "the same sections, in order"
        assert nav.count('aria-current="page"') == 1, item.path
        assert f'href="{item.path}" data-nav="{item.key}" aria-current="page"' in nav
        assert nav.count("<li>") == len(order) and nav.count('class="cc-icon"') == len(order)


def test_the_sidebar_holds_what_the_title_bar_held_and_leaves_room_for_a_desktop_shell(
    app,
) -> None:
    body = _get(app, "/tasks").body
    assert '<header class="cc-bar"' not in body, "no title bar across the top any more"
    sidebar = body[body.index('<div class="cc-sidebar"') : body.index('<div class="cc-content">')]
    for part in (
        'aria-label="Middle Manager, home"',
        "data-offline",
        "data-health=",
        "data-desktop-toggle",
    ):
        assert part in sidebar, part
    assert body.index('class="cc-skip" href="#cc-main"') < body.index('<div class="cc-sidebar"')
    assert '<main class="ads-page" id="cc-main"' in body
    # Hidden until focused, in a browser and under the desktop shell's title bar alike:
    # the skip link sits at top = title bar + 8px, so it must move up past all of that,
    # not by a multiple of its own height (that left it hanging below the window buttons).
    assert "transform: translateY(calc(-100% - var(--cc-bar-h) - 16px)); }" in body
    assert ':root[data-shell="desktop"] .cc-skip { top: calc(var(--cc-bar-h) + 8px); }' in body
    # A narrow window keeps the icons; the names stay for assistive tech, and show beside
    # the icon for the pointer and the keyboard alike.
    assert f"@media (max-width: {shell.RAIL_AT}px)" in body
    assert '<span class="cc-nav__label">Tasks</span>' in sidebar
    assert ".cc-nav a:is(:hover, :focus-visible) .cc-nav__label" in body
    # The desktop shell sets data-shell="desktop" and gets a title bar and room at the top.
    assert '<div class="cc-titlebar" aria-hidden="true"><span>Tasks</span></div>' in body
    assert ':root[data-shell="desktop"] .cc-titlebar { display: flex;' in body
    assert ':root[data-shell="desktop"] .cc-sidebar__head' in body


def test_a_pages_own_breakpoints_count_the_room_beside_the_sidebar(app) -> None:
    # A page that reflowed in a 1100px window reflows when 1100px is left beside the
    # sidebar: the full sidebar's width added above the icons-only width, the icons' below.
    assert shell.window_at(1100) == 1100 + shell.NAV_WIDTH
    assert shell.window_at(720) == 720 + shell.RAIL_WIDTH
    assert shell.window_at(shell.PAGE_COLUMNS) == shell.STACK_AT
    assert shell.rooms("@media (max-width: room(980)) {}") == "@media (max-width: 1192px) {}"
    for item in web.NAV:
        body = _get(app, item.path).body
        assert not re.search(r"room\(\d", body), item.path
        assert not re.search(r"max-width: (1100|980|820)px\)", body), item.path
    assert f"@media (max-width: {shell.window_at(1100)}px)" in _get(app, "/tasks").body


def test_the_status_light_follows_the_supervisor_and_the_manager(conn) -> None:
    def status(up: bool) -> str:
        app = server.App(port=7717, token=TOKEN, supervisor_up=lambda: up)
        body = _get(app, "/").body
        return body.split('data-health="', 1)[1].split('"', 1)[0]

    assert status(False) == "red", "no supervisor, so nothing moves"
    assert status(True) == "amber", "the manager has never checked in"
    wake.touch_manager(conn)
    assert status(True) == "green"
    app = server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)
    body = _get(app, "/").body
    assert "Running, no workers active" in body and "Status: " not in body
    _task_at(conn, "One", "in_progress")
    assert "Running, 1 worker active" in _get(app, "/").body
    off = server.App(port=7717, token=TOKEN, supervisor_up=lambda: False)
    assert "Supervisor is off" in _get(off, "/").body
    # Each level has its own shape too, so the icons-only sidebar never says it in color alone.
    assert len(set(web._HEALTH_ICONS.values())) == 3
    assert f'<path d="{web._HEALTH_ICONS["red"]}"/>' in _get(off, "/").body
    assert f'<path d="{web._HEALTH_ICONS["green"]}"/>' in _get(app, "/").body


def test_the_installations_own_colors_load_last_so_they_win(app, mm_home) -> None:
    (mm_home / "review-surfaces").mkdir(parents=True, exist_ok=True)
    (mm_home / "review-surfaces" / "style.css").write_text(":root { --mine: 1; }")
    css = _get(app, "/").body.split("<style>", 1)[1].split("</style>", 1)[0]
    assert css.rstrip().endswith(":root { --mine: 1; }")


def test_no_page_shouts_or_wears_a_stripe(app, conn) -> None:
    _card(conn)
    maps_css = _get(app, "/maps").body
    for path in ("/", "/answered", "/replies", "/routines", "/proposals", "/history", "/tasks"):
        css = _get(app, path).body.split("</style>", 1)[0]
        ours = css[css.index("--mm-accent") :]
        assert "border-left: 3px" not in ours and "border-left: 4px" not in ours, path
        assert "letter-spacing: .06em" not in ours, path
    assert "border-left: 3px" not in maps_css[maps_css.index("--mm-accent") :]


def test_a_stale_manager_shows_amber_with_what_to_do(app, conn) -> None:
    body = _get(app, "/").body
    assert "Manager is away" in body
    assert "Manager hasn't checked in yet" in body
    assert "Open Claude Code or Codex in the Middle Manager folder" in body
    wake.touch_manager(conn)
    body = _get(app, "/").body
    assert "Manager last checked in just now" in body
    assert "cc-checkin cc-checkin--stale" not in body
    old = (datetime.now(UTC) - timedelta(minutes=25)).isoformat()
    wake.set_meta(conn, wake.MANAGER_SEEN, old)
    body = _get(app, "/").body
    assert "Manager last checked in 25 min ago" in body and "cc-checkin cc-checkin--stale" in body


def test_freshness_is_stale_after_two_missed_checks() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    at = lambda minutes: (now - timedelta(minutes=minutes)).isoformat()  # noqa: E731
    assert wake.freshness(at(19), 10, now=now).stale is False
    assert wake.freshness(at(21), 10, now=now).stale is True
    assert wake.freshness(at(21), 15, now=now).stale is False
    assert wake.freshness(None, 10, now=now).never
    assert wake.freshness(at(3), 10, now=now).ago == "3 min ago"


def test_manager_side_commands_count_as_checking_in(mm_home, capsys) -> None:
    assert wake.is_checkin(["status"]) and wake.is_checkin(["app", "pending"])
    assert wake.is_checkin(["inbox", "sync", "--file", "x"]) and wake.is_checkin(["deck"])
    assert wake.is_checkin(["app", "reply", "3", "--text", "Done."])
    assert wake.is_checkin(["workstream", "sync", "--file", "ws.json"])
    assert wake.is_checkin(["workstream", "list"]) and wake.is_checkin(["workstream", "show", "k"])
    assert not wake.is_checkin(["app", "serve"]) and not wake.is_checkin(["progress", "1"])
    assert not wake.is_checkin(["app"]) and not wake.is_checkin(["app", "ack", "3"])
    conn = init_db()
    assert wake.get_meta(conn, wake.MANAGER_SEEN) is None
    assert cli.main(["app", "pending"]) == 0
    assert wake.get_meta(conn, wake.MANAGER_SEEN) is not None
    wake.set_meta(conn, wake.MANAGER_SEEN, None)
    assert cli.main(["workstream", "list"]) == 0
    assert wake.get_meta(conn, wake.MANAGER_SEEN) is not None


# --------------------------------------------------------------------------- Waiting on you


def test_answering_in_the_browser_uses_deck_answer_runs_hooks_and_wakes_the_manager(
    app, conn, monkeypatch
) -> None:
    seen = []
    monkeypatch.setattr(
        deck, "ANSWER_HOOKS", [*deck.ANSWER_HOOKS, lambda c, card, o: seen.append(card.key)]
    )
    _card(conn)
    response = _post(
        app,
        "/api/deck/answer",
        {"key": "limit", "action": "answer", "value": "fifty", "note": "ok"},
    )
    data = json.loads(response.body)
    assert data["ok"] and data["decision_id"]
    assert seen == ["limit"]
    decision = conn.execute(
        "SELECT * FROM decisions WHERE id = ?", (data["decision_id"],)
    ).fetchone()
    assert decision["answer"] == "Fifty (fifty)" and decision["rationale"] == "ok"
    event = conn.execute("SELECT * FROM events WHERE kind = 'app_card_answered'").fetchone()
    assert json.loads(event["payload"])["card"] == "limit"
    assert "app_card_answered" in store.ACTIONABLE_KINDS
    (req,) = wake.pending(conn)
    assert req["ack"].startswith(f"mm app ack {req['id']} --note ")
    assert "next:" in req["summary"]
    # The answered card is gone; answering again is refused, not recorded twice.
    assert "Cap saved searches?" not in _get(app, "/").body
    again = _post(app, "/api/deck/answer", {"key": "limit", "action": "answer", "value": "fifty"})
    assert again.status == 409


def test_a_plan_approved_in_the_browser_records_its_chain(app, conn, tmp_path) -> None:
    from middle_manager import plan_parts
    from test_plan_parts import _sample, _write

    plan_parts.add_plan(
        conn, key="p", title="Add saved searches", file=_write(tmp_path, _sample(tmp_path))
    )
    response = _post(
        app, "/api/deck/answer", {"key": "plan:p", "action": "answer", "value": "approve"}
    )
    assert json.loads(response.body)["ok"]
    assert conn.execute("SELECT status FROM plans WHERE key = 'p'").fetchone()[0] == "approved"


def test_the_deck_page_shows_every_kind_and_escapes_todos(app, conn, tmp_path) -> None:
    from middle_manager import plan_parts
    from test_merge_card import _delivered
    from test_plan_parts import _sample, _write

    _card(conn)
    board.add(HOSTILE, blocked_on="user", conn=conn)
    plan_parts.add_plan(
        conn, key="p", title="Add saved searches", file=_write(tmp_path, _sample(tmp_path))
    )
    _delivered(conn, tmp_path)
    body = _get(app, "/").body
    for key in ("limit", "todo:1", "plan:p", "merge:1"):
        assert f'data-key="{key}"' in body, key
    assert HOSTILE not in body and "&lt;script&gt;alert" in body
    assert "Send to Agent" not in body and "queuePrompt" not in body


def test_the_deck_page_has_an_empty_state(app) -> None:
    body = _get(app, "/").body
    assert "Nothing on your desk.</strong> I've got it." in body
    assert ">Nothing needs you</h1>" in body and "<p>0 waiting</p>" in body
    assert 'data-side="right"' not in body, "no question, no sidebar for one"


# --------------------------------------------------------------------------- home


def _task_at(conn, title: str, status: str, *, phase: str | None = None, **fields) -> int:
    from middle_manager import progress

    run_id = store.create_run(conn, title)
    repo_id = store.get_repo(conn, "web-app")["id"]
    task_id = store.add_task(conn, run_id=run_id, title=title, repo_id=repo_id)
    if phase:
        progress.record(task_id, phase=phase, note=f"{phase} note", conn=conn)
    store.set_task_status(conn, task_id, status)
    if fields:
        store.update_task_fields(conn, task_id, **fields)
    return task_id


def test_home_puts_each_task_in_its_plan_lane(app, conn) -> None:
    from middle_manager.command_center import home

    ids = {
        "queued": _task_at(conn, "Queued", "requested"),
        "planning": _task_at(conn, "Planning", "in_progress", phase="plan"),
        "building": _task_at(conn, "Building", "in_progress", phase="implement"),
        "stopped": _task_at(conn, "Stopped", "worker_stopped", phase="test"),
        "review": _task_at(conn, "Ready", "worker_done", phase="done"),
        "pr": _task_at(conn, "In review", "delivered", phase="done"),
        "merged": _task_at(conn, "Merged", "delivered", merged_sha="b" * 40),
        "closed": _task_at(conn, "Closed", "closed"),
    }
    task = store.get_task(conn, ids["pr"])
    store.append_event(
        conn,
        kind="delivered",
        payload={"pr_url": "https://forge.example.com/acmecorp/web-app/pull/3"},
        run_id=task["run_id"],
        task_id=ids["pr"],
    )
    lanes = {k: {i.task_id for i in v} for k, v in home.plan_lanes(conn).items()}
    assert lanes == {
        "Intake": {ids["queued"]},
        "Plan": {ids["planning"]},
        "Execute": {ids["building"]},
        "Verify": {ids["review"], ids["pr"]},
        "Ship": {ids["merged"]},
        "Failed or stopped": {ids["stopped"]},
    }

    body = _get(app, "/").body
    plan, desk, ops = (
        body.index(s) for s in ('id="cc-plan-title"', 'id="cc-desk-title"', 'id="cc-ops-title"')
    )
    assert desk < plan < ops, "what waits on the user first, then the plan, then what runs"
    for lane in home.LANES:
        assert f'data-lane="{lane.lower()}"' in body
    assert "Live operations" in body
    assert f'href="/history/task/{ids["stopped"]}"' in body and "worker stopped" in body
    plan_html = body.split('id="cc-plan-title"', 1)[1].split('id="cc-ops-title"', 1)[0]
    assert "Closed" not in plan_html
    assert 'data-lane="execute"><span>Execute</span> <b>1</b>' in plan_html
    assert "cc-work__state--bad" in plan_html.split("Failed or stopped", 1)[1]


def test_a_long_group_folds_after_the_first_few(app, conn) -> None:
    for n in range(5):
        _task_at(conn, f"Broke {n}", "failed")
    body = _get(app, "/").body
    assert "Show 2 more" in body and body.count('class="cc-work"') == 5


def test_a_long_to_do_shows_a_short_title_once_and_one_answer_box(app, conn) -> None:
    note = "Pick the launch date for saved searches: " + "the details go on. " * 20
    board.add(note, blocked_on="user", conn=conn)
    body = _get(app, "/").body
    card = body[body.index("<article") : body.index("</article>")]
    assert "<h2" in card and ">Pick the launch date for saved searches</h2>" in card
    assert "Show the full note" in card and card.count("the details go on.") == 20
    assert "data-written-only" in card and card.count("<textarea") == 1
    assert 'type="radio"' not in card and "Something else" not in card


def test_cards_with_choices_come_before_cards_that_need_words(app, conn) -> None:
    board.add("Pick a launch date", blocked_on="user", conn=conn)
    _card(conn)
    assert [bool(c.options) for c in deck.open_cards(conn)] == [True, False]
    assert "2 waiting, 1 with choices ready" in _get(app, "/").body


def test_the_desk_lists_every_question_and_opens_one_beside_it(app, conn) -> None:
    board.add("Pick a launch date", blocked_on="user", conn=conn)
    _card(conn)
    body = _get(app, "/").body
    page, side = body.split('data-side="right"', 1)
    assert "Two questions need you</h1>" in page
    assert page.index(">Pick an answer<") < page.index('data-card-row="limit"')
    assert page.index('data-card-row="limit"') < page.index(">Write an answer<")
    assert page.count("data-card-row=") == 2 and "<article" not in page
    assert side.count("<article") == 2, "the cards themselves are in the sidebar"
    for at, key in enumerate(c.key for c in deck.open_cards(conn)):
        assert f'data-card-row="{key}" data-at="{at}"' in page, "a row opens its own card"


def test_a_question_a_worker_waits_on_comes_first(app, conn) -> None:
    _card(conn)
    live = _task_at(conn, "Live one", "in_progress", phase="implement")
    deck.add_card(
        conn,
        key="stuck",
        title="Which endpoint?",
        options=[deck.Option("a", "A"), deck.Option("b", "B")],
        recommend="a",
        task_id=live,
    )
    body = _get(app, "/").body
    assert body.index(">A worker is waiting<") < body.index('data-card-row="stuck"')
    assert body.index('data-card-row="stuck"') < body.index(">Pick an answer<")


def test_a_project_name_never_reaches_the_stylesheet_unless_it_is_plain(conn) -> None:
    from middle_manager.command_center import web

    conn.execute("UPDATE repos SET name = 'x\"]{}*{color:red}' WHERE name = 'web-app'")
    conn.commit()
    assert web.project_css(conn) == ""
    conn.execute("UPDATE repos SET name = 'web-app'")
    conn.commit()
    assert web.project_css(conn) == '[data-project="web-app"] { --hue: var(--mm-hue-1); }\n'


def test_replies_opens_on_the_first_conversation_with_the_others_beside_it(app, conn) -> None:
    inbox.sync(
        conn,
        [
            {"id": "m1", "sender": "Ana", "text": "first", "ts": "1", "channel_name": "web-app"},
            {"id": "m2", "sender": "Ben", "text": "second", "ts": "2"},
        ],
    )
    first = inbox.open_items(conn)[0]
    body = _get(app, "/replies").body
    rail = body[body.index('data-side="left"') : body.index("<main")]
    assert "Ana" in rail and "Ben" in rail and rail.count("aria-current=page") == 1
    assert f'data-reply="{first["id"]}"' in body and "Waiting since" in body


def test_history_finds_results_by_the_words_in_their_title(app, conn) -> None:
    _task_at(conn, "Saved searches keep their order", "delivered")
    _task_at(conn, "Billing page loads", "delivered")
    body = _get(app, "/history?q=ORDER+saved").body
    assert "Saved searches keep their order" in body and "Billing page loads" not in body
    assert "Show everything" in body
    assert "Nothing matches those filters" in _get(app, "/history?q=nowhere").body


def test_a_result_leads_with_its_outcome_and_only_links_a_safe_pull_request(app, conn) -> None:
    task_id = _task_at(conn, "Saved searches", "delivered")
    run_id = store.get_task(conn, task_id)["run_id"]

    def deliver(url: str) -> str:
        store.append_event(
            conn, kind="delivered", payload={"pr_url": url}, run_id=run_id, task_id=task_id
        )
        return _get(app, f"/history/task/{task_id}").body

    assert (
        "javascript:"
        not in deliver("javascript:alert(1)").split("<main", 1)[1].split("How it got there", 1)[0]
    )
    body = deliver("https://forge.example.com/acmecorp/web-app/pull/3")
    assert 'href="https://forge.example.com/acmecorp/web-app/pull/3"' in body
    assert body.index("<dt>Result</dt>") < body.index("How it got there")
    assert '<details class="cc-how">' in body, "a finished task's steps are folded away"


def test_live_operations_lists_only_what_runs_now(app, conn) -> None:
    live = _task_at(conn, "Live one", "in_progress", phase="implement")
    now = datetime.now(UTC).isoformat()
    for run_id, status in (("r1", "failed"), ("r2", "succeeded")):
        conn.execute(
            "INSERT INTO routine_runs (routine, run_id, started_at, updated_at, status, run_dir) "
            "VALUES ('channel-watch', ?, ?, ?, ?, '/r')",
            (run_id, now, now, status),
        )
    conn.commit()
    body = _get(app, "/").body
    ops = body.split('id="cc-ops-title"', 1)[1]
    assert f'href="/history/task/{live}"' in ops and ">Live one<" in ops and "implement" in ops
    assert "channel-watch" not in ops, "a finished run is not live"
    conn.execute("UPDATE routine_runs SET status = 'waiting' WHERE run_id = 'r2'")
    conn.commit()
    ops = _get(app, "/").body.split('id="cc-ops-title"', 1)[1]
    assert ops.count(">channel-watch<") == 1 and "waiting on the manager" in ops


def test_live_operations_says_so_when_nothing_runs(app) -> None:
    body = _get(app, "/").body
    assert "Nothing is running." in body


def test_mm_deck_still_writes_the_static_fallback(app, conn) -> None:
    from middle_manager import deck_page

    _card(conn)
    _post(app, "/api/deck/answer", {"key": "limit", "action": "decline"})
    assert deck_page.deck_path().exists()


# --------------------------------------------------------------------------- mm app pending


def test_app_pending_lists_requests_with_their_command_and_ack_handles_them(conn, capsys) -> None:
    _card(conn)
    from middle_manager.command_center import pages

    pages.answer_card(conn, "limit", action="answer", value="fifty")
    inbox.sync(conn, [{"id": "m1", "sender": "Ana", "text": "hi", "ts": "1"}])
    inbox.request_draft(conn, "m1")
    assert cli.main(["app", "pending"]) == 0
    out = capsys.readouterr().out
    assert "app_card_answered" in out and "mm app ack 1" in out
    assert "inbox_draft_requested" in out and "mm inbox draft m1 --file draft.txt" in out
    assert wake.unseen(conn) == []  # pending marks them seen
    assert cli.main(["app", "ack", "1"]) == 0
    assert cli.main(["app", "ack", "1"]) == 1
    capsys.readouterr()
    assert cli.main(["app", "pending", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["kind"] for r in rows] == ["inbox_draft_requested"]


def test_an_ack_keeps_the_managers_note_and_counts_as_seen(conn, capsys) -> None:
    _card(conn)
    from middle_manager.command_center import pages

    *_, request_id = pages.answer_card(conn, "limit", action="answer", value="fifty")
    (req,) = wake.pending(conn)
    assert '--note "' in req["ack"], "the ack line asks for a note"
    note = "Revised the units plan: enablement stays per site"
    assert cli.main(["app", "ack", str(request_id), "--note", f"  {note} "]) == 0
    assert f"the user sees: {note}" in capsys.readouterr().out
    row = conn.execute("SELECT * FROM app_requests WHERE id = ?", (request_id,)).fetchone()
    assert row["handled_note"] == note and row["seen_at"] and row["handled_at"]


def test_a_mention_answered_elsewhere_withdraws_its_send_request(conn, capsys) -> None:
    # The user approved a reply, then answered in Slack themselves before the manager
    # posted it: the next sync drops the mention, and the approved text must not still
    # wait in `mm app pending` as "send exactly this text".
    inbox.sync(conn, [_mention("m1"), _mention("m2")])
    inbox.write_draft(conn, "m1", "On it.")
    inbox.request_send(conn, "m1", "On it, <@U0ANA>.")
    inbox.request_draft(conn, "m2")
    assert {r["kind"] for r in wake.pending(conn)} == {wake.SEND_REQUESTED, wake.DRAFT_REQUESTED}
    inbox.sync(conn, [_mention("m1", replied=True)])
    assert [r["kind"] for r in wake.pending(conn)] == [wake.DRAFT_REQUESTED]
    inbox.sync(conn, [], complete=True)  # m2 is gone from a complete sync
    assert wake.pending(conn) == [] and inbox.pending(conn) == []
    assert cli.main(["app", "pending"]) == 0
    assert "nothing from the browser waits on you" in capsys.readouterr().out


def test_acking_a_send_that_was_not_posted_hands_the_reply_back(conn, capsys) -> None:
    inbox.sync(conn, [_mention("m1")])
    inbox.write_draft(conn, "m1", "First go.")
    request_id = inbox.request_send(conn, "m1", "Edited by the user.")
    assert inbox.phase(inbox.get(conn, "m1")) == "sending"
    assert cli.main(["app", "ack", str(request_id), "--note", "Slack refused the post"]) == 0
    out = capsys.readouterr().out
    assert "back to a draft" in out and "the user sees" not in out
    row = inbox.get(conn, "m1")
    assert inbox.phase(row) == "drafted" and row["draft"] == "Edited by the user."
    assert inbox.request_send(conn, "m1", "Edited by the user.")  # they can send it again


def test_acking_a_comment_is_refused_because_only_the_reply_closes_it(conn, capsys) -> None:
    docs.add(conn, key="next", title="Next", text=DOC, fmt="markdown")
    comment_id = docs.add_comment(conn, "next", "where-we-are", "Why lose them?")
    (req,) = wake.pending(conn)
    assert cli.main(["app", "ack", str(req["id"]), "--note", "answered"]) == 1
    err = capsys.readouterr().err
    assert "closes when you reply" in err and f"mm doc resolve next {comment_id}" in err
    assert len(wake.pending(conn)) == 1, "the comment still waits on the manager"
    docs.resolve(conn, "next", comment_id, "They are kept for a day.")
    assert wake.pending(conn) == []


def test_browser_requests_reach_the_hooks_and_the_heartbeat(conn, monkeypatch) -> None:
    monkeypatch.delenv("MM_DEV", raising=False)
    _card(conn)
    from middle_manager.command_center import pages

    pages.answer_card(conn, "limit", action="answer", value="fifty")
    reason = hooks.stop_block_reason(conn, {})
    assert reason and "mm app pending" in reason
    assert "mm app pending" in (hooks.session_start_context(conn) or "")
    snapshot = watch.tick(conn, since_event_id=0)
    assert snapshot["new_events"].get("app_card_answered") == 1
    assert "browser: 1 waiting" in watch.render(snapshot)
    wake.mark_seen(conn, [r["id"] for r in wake.pending(conn)])
    assert "Command Center" not in (hooks.stop_block_reason(conn, {}) or "")


def test_mm_wait_returns_once_on_a_browser_request(conn) -> None:
    from middle_manager.supervisor.core import Supervisor

    run_id = store.create_run(conn, "r")
    store.add_task(conn, run_id=run_id, title="t")
    _card(conn)
    from middle_manager.command_center import pages

    pages.answer_card(conn, "limit", action="answer", value="fifty")
    sup = Supervisor()
    first = sup.wait_actionable(run_id, timeout=0.2)
    assert [b["kind"] for b in first["browser"]] == ["app_card_answered"]
    second = sup.wait_actionable(run_id, timeout=0.2)
    assert second.get("timed_out")


# --------------------------------------------------------------------------- Proposals

DOC = """# Title line

Lead paragraph.

## Where we are
Fast, but people **lose** searches.

```
## not a heading
```

## What next
- Share by link. [the card](/#card=share)
- A weekly email.
"""


def test_markdown_is_split_on_level_two_headings(conn) -> None:
    row, changed = docs.add(conn, key="next", title="Next", text=DOC, fmt="markdown")
    heads = [s["heading"] for s in docs.sections(row)]
    assert heads == ["Overview", "Where we are", "What next"]
    assert changed == heads
    assert "## not a heading" in docs.sections(row)[1]["body"]


def test_html_is_split_on_sections_or_h2() -> None:
    with_sections = "<section><h2>One</h2><p>a</p></section><section><h2>Two</h2></section>"
    assert [h for h, _ in docs.split_html(with_sections)] == ["One", "Two"]
    with_h2 = "<h1>T</h1><p>lead</p><h2>One</h2><p>a</p><h2>Two &amp; more</h2><p>b</p>"
    assert [h for h, _ in docs.split_html(with_h2)] == ["Overview", "One", "Two & more"]


def test_a_revision_marks_only_the_sections_that_changed_since_the_user_looked(app, conn) -> None:
    docs.add(conn, key="next", title="Next", text=DOC, fmt="markdown")
    assert "Changed since you last looked" not in _get(app, "/proposals/next").body
    row, changed = docs.add(
        conn,
        key="next",
        title="Next",
        text=DOC.replace("A weekly email.", "A daily email."),
        fmt="markdown",
    )
    assert changed == ["What next"] and row["revision"] == 2
    assert docs.changed_since_viewed(row) == {"what-next"}
    body = _get(app, "/proposals").body
    assert "1 section changed" in body
    body = _get(app, "/proposals/next").body
    assert body.count("Changed since you last looked") == 1
    assert docs.changed_since_viewed(docs.get(conn, "next")) == set()


def test_comments_wake_the_manager_and_its_reply_shows_under_them(app, conn, capsys) -> None:
    docs.add(conn, key="next", title="Next", text=DOC, fmt="markdown")
    response = _post(app, "/api/proposals/next/comment", {"section": "what-next", "body": HOSTILE})
    comment_id = json.loads(response.body)["comment"]
    (req,) = wake.pending(conn)
    assert req["kind"] == "app_doc_comment"
    assert req["ack"] == f'mm doc resolve next {comment_id} --note "<your reply>"'
    assert _post(app, "/api/proposals/next/comment", {"section": "nope", "body": "x"}).status == 409
    assert cli.main(["doc", "comments", "next", "--unread"]) == 0
    assert HOSTILE in capsys.readouterr().out
    assert cli.main(["doc", "comments", "next", "--unread"]) == 0
    assert "no new comments" in capsys.readouterr().out
    assert cli.main(["doc", "resolve", "next", str(comment_id), "--note", "Yes, opt-in."]) == 0
    assert wake.pending(conn) == []
    body = _get(app, "/proposals/next").body
    assert "Yes, opt-in." in body
    assert HOSTILE not in body and "&lt;script&gt;" in body


def test_markdown_is_escaped_and_html_is_sandboxed(app, conn) -> None:
    docs.add(
        conn,
        key="md",
        title="Md",
        text=f"## One\n{HOSTILE}\n[x](javascript:alert(1))",
        fmt="markdown",
    )
    body = _get(app, "/proposals/md").body
    assert HOSTILE not in body and 'href="javascript' not in body
    docs.add(conn, key="h", title="H", text="<h2>One</h2><p>trusted <b>html</b></p>", fmt="html")
    body = _get(app, "/proposals/h").body
    assert '<iframe class="cc-doc-frame" sandbox="allow-same-origin' in body
    assert "allow-scripts" not in body
    assert "&lt;b&gt;html&lt;/b&gt;" in body  # inside srcdoc, escaped once


def test_the_doc_link_to_a_card_survives(app, conn) -> None:
    docs.add(conn, key="next", title="Next", text=DOC, fmt="markdown")
    assert (
        '<a href="/#card=share" rel="noreferrer">the card</a>' in _get(app, "/proposals/next").body
    )


def test_doc_cli_add_list_and_revise(mm_home, tmp_path, capsys) -> None:
    f = tmp_path / "p.md"
    f.write_text(DOC)
    assert cli.main(["doc", "add", "--key", "next", "--title", "Next", "--file", str(f)]) == 0
    assert "3 section(s)" in capsys.readouterr().out
    f.write_text(DOC.replace("Fast", "Quick"))
    assert cli.main(["doc", "add", "--key", "next", "--title", "Next", "--file", str(f)]) == 0
    out = capsys.readouterr().out
    assert "revision 2" in out and "changed: Where we are" in out
    assert cli.main(["doc", "list"]) == 0
    assert "next [proposal] r2 (not opened yet" in capsys.readouterr().out


def test_the_proposals_page_has_an_empty_state(app) -> None:
    assert "No proposals yet" in _get(app, "/proposals").body


# --------------------------------------------------------------------------- Replies


def _mention(item_id="m1", **extra):
    return {
        "id": item_id,
        "channel_id": "C1",
        "channel_name": "web-app",
        "sender": "Ana Lima",
        "sender_id": "U0ANA",
        "text": "<@U0ME> can you look?",
        "permalink": "https://example.slack.test/archives/C1/p1",
        "ts": "1764590000.000100",
        "thread": [{"sender": "Ben", "user_id": "U0BEN", "text": "+1", "ts": "1764590100.0"}],
        **extra,
    }


def test_sync_upserts_and_drops_replied_and_missing_items(conn) -> None:
    counts = inbox.sync(conn, [_mention("m1"), _mention("m2")], users={"U0ME": "you"})
    assert counts == {"added": 2, "updated": 0, "dropped": 0}
    row = inbox.get(conn, "m1")
    assert row["sender_id"] == "U0ANA"
    assert inbox.users_of(row) == {"U0ME": "you", "U0ANA": "Ana Lima", "U0BEN": "Ben"}
    assert inbox.thread_of(row)[0]["user_id"] == "U0BEN"
    assert inbox.sync(conn, [_mention("m1", replied=True)])["dropped"] == 1
    assert [r["id"] for r in inbox.open_items(conn)] == ["m2"]
    inbox.sync(conn, [_mention("m3")])  # not complete: m2 stays
    assert {r["id"] for r in inbox.open_items(conn)} == {"m2", "m3"}
    inbox.sync(conn, [_mention("m3")], complete=True)
    assert [r["id"] for r in inbox.open_items(conn)] == ["m3"]
    inbox.sync(conn, [_mention("m2")])  # back again without a reply: open again
    assert {r["id"] for r in inbox.open_items(conn)} == {"m2", "m3"}
    assert wake.get_meta(conn, inbox.SYNCED_KEY)


def test_sync_file_shapes_and_bad_input(mm_home, tmp_path, capsys) -> None:
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"complete": True, "users": {"U0ME": "you"}, "mentions": [_mention()]}))
    assert cli.main(["inbox", "sync", "--file", str(f)]) == 0
    assert "1 new" in capsys.readouterr().out
    f.write_text(json.dumps([_mention("m2")]))
    assert cli.main(["inbox", "sync", "--file", str(f)]) == 0
    f.write_text(json.dumps([{"id": "bad id!"}]))
    assert cli.main(["inbox", "sync", "--file", str(f)]) == 1
    f.write_text("not json")
    assert cli.main(["inbox", "sync", "--file", str(f)]) == 1


def test_connection_states_and_staleness(conn) -> None:
    now = datetime.now(UTC)
    assert inbox.status(conn, 10)["state"] == "never"
    inbox.set_status(conn, "not_configured")
    st = inbox.status(conn, 10)
    assert st["state"] == "not_configured" and "Add the Slack connector" in st["instructions"]
    inbox.set_status(conn, "needs_auth", "token expired")
    st = inbox.status(conn, 10)
    assert "type /mcp, choose Slack" in st["instructions"] and st["detail"] == "token expired"
    inbox.sync(conn, [])
    assert inbox.status(conn, 10)["state"] == "ok"
    wake.set_meta(conn, inbox.SYNCED_KEY, (now - timedelta(minutes=21)).isoformat())
    st = inbox.status(conn, 10)
    assert st["state"] == "stale" and "so the checks resume" in st["instructions"]
    with pytest.raises(inbox.InboxError):
        inbox.set_status(conn, "bogus")


def test_the_replies_page_shows_each_state(app, conn) -> None:
    body = _get(app, "/replies").body
    assert "No one is waiting on a reply" in body and 'data-inbox-state="never"' in body
    inbox.set_status(conn, "needs_auth")
    assert "type /mcp, choose Slack" in _get(app, "/replies").body
    inbox.sync(conn, [_mention(text=HOSTILE)], users={"U0ME": "you"})
    body = _get(app, "/replies").body
    assert 'data-inbox-state="ok"' in body and "Ana Lima" in body and "#web-app" in body
    assert HOSTILE not in body and "&lt;script&gt;" in body


def test_the_full_reply_loop(app, conn, capsys) -> None:
    inbox.sync(conn, [_mention(text=f"<@U0ME> {HOSTILE}")], users={"U0ME": "you"})
    body = _get(app, "/replies/m1").body
    assert "Propose a response" in body and "@you" in body and HOSTILE not in body
    assert "+1" in body and "Open in Slack" in body
    assert json.loads(_post(app, "/api/replies/m1/draft", {}).body)["ok"]
    assert json.loads(_get(app, "/api/replies/m1").body)["phase"] == "drafting"
    assert "Drafting…" in _get(app, "/replies/m1").body
    assert cli.main(["inbox", "pending"]) == 0
    assert "DRAFT a reply to Ana Lima" in capsys.readouterr().out
    (req,) = wake.pending(conn)
    assert req["kind"] == "inbox_draft_requested"
    inbox.write_draft(conn, "m1", "<@U0ANA> yes, and <@U0BEN> too")
    assert wake.pending(conn) == []
    body = _get(app, "/replies/m1").body
    assert "@Ana Lima" in body and "@Ben" in body
    assert "&lt;@U0ANA&gt; yes, and &lt;@U0BEN&gt; too</textarea>" in body  # raw in the box
    assert json.loads(_post(app, "/api/replies/m1/send", {"text": "<@U0ANA> edited"}).body)["ok"]
    (req,) = wake.pending(conn)
    assert req["kind"] == "inbox_send_requested" and "<@U0ANA> edited" in req["summary"]
    assert cli.main(["inbox", "pending", "--json"]) == 0
    (p,) = json.loads(capsys.readouterr().out)
    assert p["wants"] == "send" and p["text"] == "<@U0ANA> edited" and p["channel_id"] == "C1"
    assert cli.main(["inbox", "sent", "m1", "--ts", "1764590200.0"]) == 0
    assert wake.pending(conn) == [] and inbox.open_items(conn) == []
    body = _get(app, "/replies/m1").body
    assert ">Sent</p>" in body
    assert "m1" not in _get(app, "/replies").body.split("cc-list")[-1]


def test_mentions_render_as_names_and_unknown_ones_as_ids() -> None:
    users = {"U0ANA": "Ana <Lima>"}
    out = inbox.render_text("hi <@U0ANA> and <@U0ZED> and <@U0BOB|bob> & <b>", users)
    assert "@Ana &lt;Lima&gt;</span>" in out
    assert '<span class="cc-mention" title="U0ZED">@U0ZED</span>' in out
    assert "@bob</span>" in out
    assert "&amp; &lt;b&gt;" in out


def test_draft_and_send_are_refused_on_a_closed_item(conn) -> None:
    inbox.sync(conn, [_mention()])
    inbox.mark_sent(conn, "m1", "1.0")
    with pytest.raises(inbox.InboxError):
        inbox.request_draft(conn, "m1")
    with pytest.raises(inbox.InboxError):
        inbox.request_send(conn, "m1", "x")
    with pytest.raises(inbox.InboxError):
        inbox.mark_sent(conn, "m1", "1.0")


def test_inbox_status_cli(mm_home, capsys) -> None:
    assert cli.main(["inbox", "status", "--state", "not_configured"]) == 0
    assert "Add the Slack connector" in capsys.readouterr().out


# --------------------------------------------------------------------------- History


def _task_with_story(conn):
    from middle_manager import decisions, progress

    run_id = store.create_run(conn, "Saved searches")
    repo_id = store.get_repo(conn, "web-app")["id"]
    task_id = store.add_task(conn, run_id=run_id, title="Saved searches", repo_id=repo_id)
    store.append_event(
        conn, kind="dispatched", payload={"provider": "codex"}, run_id=run_id, task_id=task_id
    )
    progress.record(task_id, phase="plan", note=HOSTILE, conn=conn)
    store.append_event(
        conn,
        kind="reviewed",
        payload={"verdict": "approved", "head_sha": "a" * 40, "note": "fine"},
        run_id=run_id,
        task_id=task_id,
    )
    store.append_event(conn, kind="hook_stop", payload={}, run_id=run_id, task_id=task_id)
    decisions.record_decision(
        conn, question="Cap at fifty?", answer="Fifty", scope="task", run_id=run_id, task_id=task_id
    )
    return run_id, task_id


def test_the_timeline_merges_events_and_decisions_in_order(app, conn) -> None:
    _run, task_id = _task_with_story(conn)
    labels = [e.label for e in history.timeline(conn, task_id)]
    assert labels == ["Dispatched to a worker", "Progress note", "Code review", "Decision"]
    body = _get(app, f"/history/task/{task_id}").body
    assert HOSTILE not in body and "&lt;script&gt;" in body
    assert "Approved at commit aaaaaaaa" in body and "Cap at fifty?" in body


_KIND_TAG = re.compile(r'<span class="cc-kind cc-kind--([a-z]+)">([^<]+)</span>')


def test_every_kind_in_the_label_map_has_a_color_family() -> None:
    families = set(history.FAMILIES)
    assert families == {"worker", "manager", "system", "landed", "attention", "trouble"}
    listed = [k for kinds in history.FAMILIES.values() for k in kinds]
    assert len(listed) == len(set(listed)), "a kind belongs to one family"
    for kind in [*history.LABELS, *history.WORKER_KINDS, "decision", "merged"]:
        assert kind in listed, f"{kind} has no color family; add it to history.FAMILIES"
    assert history.family("a_kind_nobody_has_named_yet") == "system"


def test_each_kind_renders_its_label_in_its_family_color(app, conn) -> None:
    run_id = store.create_run(conn, "Every kind")
    task_id = store.add_task(conn, run_id=run_id, title="Every kind")
    kinds = [k for k in history.LABELS if k not in history.SKIP]
    for kind in kinds:
        store.append_event(conn, kind=kind, payload={}, run_id=run_id, task_id=task_id)
    tags = _KIND_TAG.findall(_get(app, f"/history/task/{task_id}").body)
    assert tags == [(history.family(k), web.esc(history.LABELS[k])) for k in kinds]
    assert ("worker", "Worker reflection") in tags and ("worker", "Final report") in tags
    assert ("worker", "Progress note") in tags


def _css_values(css: str, selector: str) -> dict[str, str]:
    """Every custom property set in the blocks that open with exactly ``selector``."""
    out: dict[str, str] = {}
    for block in re.findall(re.escape(selector) + r"\s*\{([^{}]*)\}", css):
        out.update(re.findall(r"(--[\w-]+):\s*([^;]+);", block))
    return out


def _contrast(fg: str, bg: tuple[float, ...]) -> float:
    def lum(rgb):
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    hi, lo = sorted((lum(_rgb(fg)), lum(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _rgb(hex_color: str) -> tuple[float, ...]:
    h = hex_color.strip().lstrip("#")
    return tuple(int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))


def test_kind_colors_come_from_the_palette_and_read_in_light_and_dark() -> None:
    from middle_manager.command_center import pages

    house = deck_page.house_css()
    themes = {
        "light": (_css_values(web.APP_CSS, ":root"), _css_values(house, ":root")),
        "dark": (
            _css_values(web.APP_CSS, ':root[data-theme="dark"]'),
            _css_values(house, ':root[data-theme="dark"]'),
        ),
    }
    light_app = themes["light"][0]
    system_dark = _css_values(web.APP_CSS, ':root:not([data-theme="light"])')
    for name in history.FAMILIES:
        token = f"--mm-kind-{name}"
        assert f".cc-kind--{name} {{ --cc-kind: var({token}); }}" in pages._HISTORY_CSS
        source = re.fullmatch(r"var\((--[\w-]+)\)", light_app[token])
        assert source, f"{token} must name a palette color, not a new value"
        palette = source.group(1)
        for theme, (app_vars, house_vars) in themes.items():
            value = app_vars.get(palette) or light_app[palette]
            assert re.fullmatch(r"#[0-9A-Fa-f]{6}", value), (theme, palette, value)
            tint = float((app_vars.get("--mm-kind-tint") or light_app["--mm-kind-tint"])[:-1])
            surface = _rgb(house_vars["--ads-surface"])
            fg = _rgb(value)
            bg = tuple(
                f * tint / 100 + s * (1 - tint / 100) for f, s in zip(fg, surface, strict=True)
            )
            assert _contrast(value, bg) >= 4.5, (name, theme, value)
        # The same colors when the system, rather than the page, asks for dark.
        for var in (palette, "--mm-kind-tint"):
            assert system_dark.get(var) == themes["dark"][0].get(var), var


def test_colored_labels_keep_the_timeline_in_time_order(app, conn) -> None:
    from middle_manager import decisions

    run_id = store.create_run(conn, "Mixed")
    task_id = store.add_task(conn, run_id=run_id, title="Mixed")
    story = [
        "dispatched",
        "worker_progress",
        "question",
        "answer",
        "worker_progress",
        "autocommit",
        "error",
        "final_report",
        "worker_reflection",
        "reviewed",
        "delivered",
    ]
    start = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    for minute, kind in enumerate(story):
        event = store.append_event(conn, kind=kind, payload={}, run_id=run_id, task_id=task_id)
        at = (start + timedelta(minutes=10 * minute)).isoformat()
        conn.execute("UPDATE events SET created_at = ? WHERE id = ?", (at, event))
    decision = decisions.record_decision(
        conn, question="Swap?", answer="Yes", scope="task", run_id=run_id, task_id=task_id
    )
    at = (start + timedelta(minutes=55)).isoformat()  # between the autocommit and the error
    conn.execute("UPDATE decisions SET created_at = ? WHERE id = ?", (at, decision))
    conn.commit()
    tags = _KIND_TAG.findall(_get(app, f"/history/task/{task_id}").body)
    expected = [history.family(k) for k in story[:6]] + ["manager"]
    expected += [history.family(k) for k in story[6:]]
    assert [family for family, _label in tags] == expected
    assert [label for _family, label in tags][6] == "Decision"
    assert len({family for family, _label in tags}) == 6, "every family, interleaved"


def test_history_lists_runs_newest_first_and_filters(app, conn) -> None:
    _task_with_story(conn)
    other = store.create_run(conn, "Newer run")
    store.add_task(conn, run_id=other, title="Other task")
    body = _get(app, "/history").body
    assert body.index("Newer run") < body.index("Saved searches")
    body = _get(app, "/history?repo=web-app").body
    assert "Newer run" not in body and "Saved searches" in body
    body = _get(app, "/history?status=delivered").body
    assert "Nothing matches those filters" in body
    assert "Nothing has run yet" not in body


def test_history_shows_a_run_of_one_same_named_task_once(app, conn) -> None:
    _task_at(conn, "Keep searches", "delivered")
    body = _get(app, "/history").body
    assert body.count(">Keep searches<") == 1
    assert "cc-run" not in body.split("<main", 1)[1], "no run heading repeats the task"


def test_history_empty_state(app) -> None:
    assert "Nothing has run yet" in _get(app, "/history").body


def test_decisions_view_is_searchable_and_shows_card_notes(app, conn) -> None:
    _task_with_story(conn)
    _card(conn)
    deck.answer(conn, "limit", action="answer", value="none", note=HOSTILE)
    body = _get(app, "/history/decisions").body
    assert "Cap at fifty?" in body and "Cap saved searches?" in body
    assert HOSTILE not in body and "&lt;script&gt;" in body
    body = _get(app, "/history/decisions?q=saved").body
    assert "Cap saved searches?" in body and "Cap at fifty?" not in body
    assert "No decision matches" in _get(app, "/history/decisions?q=zzz").body


def test_a_missing_task_is_a_404_page(app) -> None:
    assert _get(app, "/history/task/999").status == 404


def test_a_final_report_shows_with_its_radar(app, conn, tmp_path) -> None:
    from test_merge_card import _delivered

    task_id = _delivered(conn, tmp_path)
    body = _get(app, f"/history/task/{task_id}").body
    assert "Final report" in body and "merge-radar__svg" in body and "Delivered" in body


# --------------------------------------------------------------------------- the supervisor


def test_the_supervisor_starts_the_app_on_the_configured_port(mm_home, monkeypatch) -> None:
    from middle_manager import config
    from middle_manager.supervisor.server import SupervisorServer

    monkeypatch.setattr(config, "app_policy", lambda: AppPolicy(port=0))
    srv = SupervisorServer(app=True)
    srv.start_background()
    try:
        assert srv.app_url and srv.app_url.startswith("http://127.0.0.1:")
        port = int(srv.app_url.rsplit(":", 1)[1].strip("/"))
        assert server.is_running(port)
    finally:
        srv.stop()
    assert not server.is_running(port)


def test_the_supervisor_runs_without_the_app_when_it_cannot_start(mm_home, monkeypatch) -> None:
    from middle_manager import config
    from middle_manager.supervisor.server import SupervisorServer

    monkeypatch.setattr(config, "app_policy", lambda: AppPolicy(enabled=False))
    srv = SupervisorServer(app=True)
    srv.start_background()
    try:
        assert srv.app_url is None and "turned off" in srv.app_error
    finally:
        srv.stop()
    plain = SupervisorServer()
    plain.start_background()
    try:
        assert plain.app_url is None and plain.app_error is None
    finally:
        plain.stop()


def test_the_app_port_is_validated_and_round_trips(tmp_path) -> None:
    from middle_manager import config

    cfg = config.MMConfig()
    cfg.app.port = 0
    with pytest.raises(config.ConfigError):
        cfg.validate()
    cfg.app = AppPolicy(port=8123, check_minutes=5)
    path = config.save_config(cfg, tmp_path / "c.toml")
    assert config.load_config(path).app == AppPolicy(port=8123, check_minutes=5)
    assert "[app]" not in config._dumps_toml(config.MMConfig().to_dict())


def test_an_unreadable_config_never_opens_a_listener_but_a_missing_one_keeps_the_default(
    mm_home, monkeypatch
) -> None:
    """A fresh install before `mm setup` keeps today's first start (the app on its default
    port); a config that exists but cannot be read turns the app off, and says why."""
    from middle_manager import config

    monkeypatch.delenv(config.APP_SWITCH_ENV)
    assert not config.config_path().exists()
    assert config.app_policy() == AppPolicy()

    mm_home.mkdir(parents=True, exist_ok=True)
    config.config_path().write_text("this is = = not toml\n", encoding="utf-8")
    assert config.app_policy().enabled is False
    assert "off while the config cannot be read" in config.app_off_reason()

    config.save_config(config.MMConfig())
    assert config.app_policy().enabled is True
    monkeypatch.setenv(config.APP_SWITCH_ENV, "off")
    assert config.app_policy().enabled is False
    assert config.app_off_reason() == "turned off by MM_APP=off"


def test_demo_seeds_every_section(tmp_path, monkeypatch, capsys) -> None:
    home = tmp_path / "demo" / ".mm"
    monkeypatch.setenv("MM_HOME", str(tmp_path / "elsewhere"))
    assert cli.main(["app", "demo", "--home", str(home)]) == 0
    assert "mm app serve" in capsys.readouterr().out
    monkeypatch.setenv("MM_HOME", str(home))
    conn = init_db()
    keys = [c.key for c in deck.open_cards(conn)]
    assert (
        "share-scope" in keys
        and "plan:sharing" in keys
        and any(k.startswith("merge:") for k in keys)
    )
    assert inbox.open_count(conn) == 2 and len(docs.list_docs(conn)) == 2
    (brief,) = docs.list_docs(conn, "document")
    assert len(docs.comments(conn, brief["key"])) == 2
    assert cli.main(["app", "demo", "--home", str(home)]) == 1  # never over a used home
