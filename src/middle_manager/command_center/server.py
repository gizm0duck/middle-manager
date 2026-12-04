"""The Command Center's HTTP server: stdlib only, loopback only, and careful about who asks.

Any website the user visits can send requests to ``127.0.0.1``, so every request
passes these checks before a page or an action runs:

- **Host.** The ``Host`` header must be ``127.0.0.1:<port>`` or
  ``localhost:<port>``. A DNS-rebinding page arrives with its own host name and is
  refused, so it can never read a response.
- **State changes are POST only**, and each one carries the installation's secret
  token twice: in the ``mm_cc`` cookie (``SameSite=Strict``, set at sign-in) and
  echoed in the ``X-MM-Token`` header or a ``token`` form field. Both must match
  the token stored at ``<MM_HOME>/command-center/token`` (mode 0600). Another site
  can make the browser send the cookie only without ``SameSite``, and can never
  read the token to echo it.
- **Origin.** A POST must carry an ``Origin`` of this server's own address.
- **Signed-in reads.** Every ``GET`` requires the cookie too, except routes registered
  ``public=True`` (``/api/ping``) and ``/login``. Only ``/login`` sets the cookie, for
  a one-time code that ``mm app`` issued (see ``signin.py``), so a program that can
  reach the port but not ``MM_HOME`` gets neither a page nor the token.
- Every response forbids framing and sets a content security policy that allows
  no outside source at all, and runs only scripts carrying that response's nonce.

The server binds ``127.0.0.1`` only. The supervisor starts it on the configured
port (``[app] port`` in config.toml); ``mm app serve`` runs it in the foreground.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from middle_manager import pr_check
from middle_manager.command_center import changes, signin
from middle_manager.command_center import pages as _pages  # noqa: F401 - registers routes
from middle_manager.command_center.web import Request, Response, find_route, json_response
from middle_manager.paths import mm_home

HOST = "127.0.0.1"
COOKIE = "mm_cc"
TOKEN_HEADER = "X-MM-Token"
MAX_BODY = 256 * 1024

#: How long a signed-in browser stays signed in.
COOKIE_SECONDS = 30 * 24 * 60 * 60


def csp(nonce: str | None) -> str:
    """The content security policy: no outside source, and no script without ``nonce``."""
    scripts = f"'nonce-{nonce}'" if nonce else "'none'"
    return (
        f"default-src 'none'; script-src {scripts}; style-src 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-src 'self'; "
        "base-uri 'self'; frame-ancestors 'none'"
    )


def same(a: str, b: str) -> bool:
    """Compare secrets in constant time, whatever characters were sent."""
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def _signed_out(raw_path: str) -> Response:
    """What a browser without the cookie sees.

    The link reloads the page it asked for: a strict cookie is left out when another
    site's link led here, and sent when this page's own link does.
    """
    path = raw_path if re.match(r"^/(?![/\\])", raw_path) else "/"
    return Response(
        status=401,
        body=(
            '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Sign in</title>'
            "</head><body><h1>Sign in to the Command Center</h1>"
            "<p>Run <code>mm app</code> in a terminal, or ask your manager to open it. "
            "It opens this browser with a link that works once.</p>"
            f'<p>Already signed in? <a href="{html.escape(path)}">Open this page</a>.</p>'
            "</body></html>"
        ),
    )


def token_path() -> Path:
    return mm_home() / "command-center" / "token"


def load_token() -> str:
    """The installation's secret token, created on first use with owner-only permissions."""
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if len(value) >= 32:
            os.chmod(path, 0o600)
            return value
    value = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)
    os.chmod(path, 0o600)
    return value


def allowed_hosts(port: int) -> set[str]:
    return {f"{HOST}:{port}", f"localhost:{port}"}


def allowed_origins(port: int) -> set[str]:
    return {f"http://{h}" for h in allowed_hosts(port)}


def _supervisor_up() -> bool:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    try:
        SupervisorClient()._call({"cmd": "ping"}, timeout=0.5)
    except (SupervisorUnavailable, OSError, ValueError):
        return False
    return True


class App:
    """Everything the handler needs: the token, the port and how to read state."""

    def __init__(
        self,
        *,
        port: int,
        token: str | None = None,
        check_minutes: int = 10,
        connect: Callable[[], sqlite3.Connection] | None = None,
        supervisor_up: Callable[[], bool] = _supervisor_up,
        check_pulls: Callable[[Callable[[], sqlite3.Connection]], object] | None = None,
    ) -> None:
        from middle_manager.state import db, init_db

        if connect is None:
            init_db().close()  # create and migrate once; each request then just connects
            connect = db.connect
        self.port = port
        self.token = token or load_token()
        self.check_minutes = check_minutes
        self.connect = connect
        self.supervisor_up = supervisor_up
        #: Looks up the deck's pull requests in the background; off unless it is given.
        self.check_pulls = check_pulls

    def refuse(self, method: str, headers, path: str) -> tuple[int, str] | None:
        """Why this request is refused, or ``None`` when it may proceed."""
        if headers.get("Host", "") not in allowed_hosts(self.port):
            return 421, "this server only answers to its own loopback address"
        if method == "POST":
            origin = headers.get("Origin")
            if origin not in allowed_origins(self.port):
                return 403, "the request did not come from the Command Center"
            if not self.cookie_ok(headers):
                return 403, "missing or wrong token"
        return None

    def cookie_ok(self, headers) -> bool:
        """Does the request carry this installation's session cookie?"""
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001 - a malformed cookie is simply no cookie
            return False
        sent = cookie.get(COOKIE)
        return sent is not None and same(sent.value, self.token)

    def sign_in(self, code: str) -> Response:
        """Trade a one-time code from ``mm app`` for the session cookie."""
        if not signin.spend(code):
            response = _signed_out("/")
            response.body = response.body.replace(
                "<p>Run", "<p>That link was already used or has expired.</p><p>Run", 1
            )
            return response
        cookie = (
            f"{COOKIE}={self.token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={COOKIE_SECONDS}"
        )
        return Response(
            status=303,
            body="",
            content_type="text/plain; charset=utf-8",
            headers={"Location": "/", "Set-Cookie": cookie},
        )

    def handle(self, method: str, raw_path: str, headers, body: bytes) -> Response:
        refused = self.refuse(method, headers, raw_path)
        if refused is not None:
            return json_response({"ok": False, "error": refused[1]}, refused[0])
        if method == "GET" and headers.get("Host", "") == f"localhost:{self.port}":
            # One address, so one browser storage: the deck's drafts live in
            # localStorage, which is per origin, and localhost would keep its own.
            # A POST is not redirected (a redirect would drop its body); an old
            # localhost tab can still send, and its next load moves it over.
            target = raw_path if raw_path.startswith("/") else "/"
            return Response(
                status=308,
                body="",
                content_type="text/plain; charset=utf-8",
                headers={"Location": f"http://{HOST}:{self.port}{target}"},
            )
        parts = urlsplit(raw_path)
        query = dict(parse_qsl(parts.query))
        form: dict[str, str] = {}
        if method == "POST":
            kind = headers.get("Content-Type", "")
            text = body.decode("utf-8", "replace")
            if kind.startswith("application/json"):
                try:
                    data = json.loads(text or "{}")
                except ValueError:
                    return json_response({"ok": False, "error": "bad JSON"}, 400)
                if not isinstance(data, dict):
                    return json_response({"ok": False, "error": "bad JSON"}, 400)
                form = {str(k): str(v) for k, v in data.items() if v is not None}
            else:
                form = dict(parse_qsl(text, keep_blank_values=True))
            echoed = headers.get(TOKEN_HEADER) or form.pop("token", "")
            if not same(str(echoed), self.token):
                return json_response({"ok": False, "error": "missing or wrong token"}, 403)
        if method == "GET" and parts.path == signin.PATH:
            return self.sign_in(query.get("code", ""))
        route, match, other = find_route(method, parts.path)
        if method == "GET" and not (route and route.public) and not self.cookie_ok(headers):
            if parts.path.startswith("/api/"):
                return json_response({"ok": False, "error": "missing or wrong token"}, 403)
            return _signed_out(raw_path)
        if route is None:
            if other:
                return json_response({"ok": False, "error": "method not allowed"}, 405)
            return json_response({"ok": False, "error": "not found"}, 404)
        conn = self.connect()
        try:
            # A page's changes cursor is taken before its handler reads anything, so
            # what is written while the page is built shows up in the next poll.
            cursor = None
            if method == "GET" and not parts.path.startswith("/api/"):
                cursor = changes.now(conn).encode()
            req = Request(
                method=method,
                path=parts.path,
                query=query,
                conn=conn,
                token=self.token,
                check_minutes=self.check_minutes,
                match=match,
                form=form,
                supervisor_up=self.supervisor_up,
                cursor=cursor,
            )
            response = route.handler(req)
            response.nonce = req.nonce
        finally:
            conn.close()
        if method == "GET" and parts.path == "/" and self.check_pulls is not None:
            self.check_pulls(self.connect)  # in the background; the next load shows it
        return response


def _handler_class(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "MiddleManagerCommandCenter"
        sys_version = ""

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
            return  # quiet: the supervisor's log is for the supervisor

        def _respond(self, response: Response) -> None:
            data = response.body.encode("utf-8")
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", csp(response.nonce))
            for k, v in response.headers.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _run(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._respond(json_response({"ok": False, "error": "too large"}, 413))
                return
            body = self.rfile.read(length) if length else b""
            try:
                response = app.handle(method, self.path, self.headers, body)
            except Exception as exc:  # noqa: BLE001 - one bad request never stops the app
                response = json_response({"ok": False, "error": f"server error: {exc}"}, 500)
            self._respond(response)

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            self._run("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._run("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._run("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._respond(json_response({"ok": False, "error": "method not allowed"}, 405))

        do_DELETE = do_PUT  # noqa: N815
        do_PATCH = do_PUT  # noqa: N815

    return Handler


def make_server(app: App, port: int | None = None) -> ThreadingHTTPServer:
    """Bind ``127.0.0.1:<port>`` (0 picks a free one, and the app learns which)."""
    server = ThreadingHTTPServer((HOST, app.port if port is None else port), _handler_class(app))
    server.daemon_threads = True
    app.port = server.server_address[1]
    return server


def url(port: int) -> str:
    return f"http://{HOST}:{port}/"


def start_background(
    app: App, port: int | None = None
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    from middle_manager.supervisor.threads import guarded_thread

    server = make_server(app, port)
    thread = guarded_thread("command-center", server.serve_forever)
    thread.start()
    return server, thread


def from_config(**overrides) -> App:
    from middle_manager.config import app_policy

    policy = app_policy()
    kwargs = {
        "port": policy.port,
        "check_minutes": policy.check_minutes,
        "check_pulls": pr_check.kick,
    }
    kwargs.update(overrides)
    return App(**kwargs)


def is_running(port: int, timeout: float = 0.5) -> bool:
    """Is a Command Center answering on this port?"""
    import http.client

    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET", "/api/ping", headers={"Host": f"{HOST}:{port}"})
        response = conn.getresponse()
        data = json.loads(response.read() or b"{}")
        return response.status == 200 and data.get("app") == "middle-manager-command-center"
    except (OSError, ValueError):
        return False
    finally:
        conn.close()
