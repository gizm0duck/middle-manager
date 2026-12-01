"""The Command Center's page framework: routes, the nav, and the frame every page shares.

Extending: a new section (Maps, Routines, ...)
----------------------------------------------
A later section touches neither this file's logic nor the other pages:

- :func:`register_nav` adds a :class:`NavItem` to the title bar: a ``key`` (the
  page passes it as ``active``), the ``label``, the ``path`` it links to, an
  ``order`` (Waiting on you is 10, Maps 15, Replies 20, Routines 25, Proposals 30,
  History 40; leave gaps), and optionally ``badge(conn) -> int`` for a count shown beside it.
- :func:`register_route` maps a method and a path regex to a handler,
  ``handler(req: Request) -> Response``. Use :func:`page` to wrap a body in the
  frame (title bar, house stylesheet, theme) and :func:`json_response` for a small
  JSON endpoint. A ``POST`` route is only ever reached after the server has
  checked the Host, the Origin and the token, so a handler never re-checks them.
- Everything shown that did not come from the manager is escaped (``esc``).

Import the module that registers the section from ``command_center/pages.py``'s
last lines, the way Maps (``maps_page.py``) and Routines (``routines_page.py``) are.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from middle_manager import deck_page
from middle_manager.command_center import wake

esc = html.escape

LOGO_SVG = (
    '<svg viewBox="0 0 48 48" aria-label="Middle Manager logo: a stack of three cards with a '
    'check mark"><rect x="12" y="4" width="28" height="20" rx="4" fill="#1d3b6e" '
    'stroke="#4c9aff" stroke-opacity=".5"/><rect x="8" y="10" width="30" height="22" rx="4" '
    'fill="#24508f" stroke="#4c9aff" stroke-opacity=".7"/><rect x="4" y="17" width="32" '
    'height="25" rx="5" fill="#4c9aff"/><path d="M12 30l5 5 10-11" fill="none" '
    'stroke="#0b1220" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"/></svg>'
)
_FAVICON_SVG = LOGO_SVG.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1)
FAVICON = "data:image/svg+xml," + quote(_FAVICON_SVG, safe="")

APP_NAME = "Middle Manager Command Center"


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    conn: sqlite3.Connection
    token: str
    check_minutes: int
    match: re.Match[str] | None = None
    form: dict[str, str] = field(default_factory=dict)
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    supervisor_up: Callable[[], bool] = lambda: False


@dataclass
class Response:
    status: int = 200
    body: str = ""
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NavItem:
    key: str
    label: str
    path: str
    order: int
    badge: Callable[[sqlite3.Connection], int] | None = None


@dataclass(frozen=True)
class Route:
    method: str
    pattern: re.Pattern[str]
    handler: Callable[[Request], Response]


NAV: list[NavItem] = []
ROUTES: list[Route] = []


def register_nav(item: NavItem) -> NavItem:
    NAV[:] = sorted([n for n in NAV if n.key != item.key] + [item], key=lambda n: n.order)
    return item


def register_route(method: str, pattern: str, handler: Callable[[Request], Response]) -> None:
    compiled = re.compile(f"^{pattern}$")
    ROUTES[:] = [r for r in ROUTES if not (r.method == method and r.pattern == compiled)]
    ROUTES.append(Route(method, compiled, handler))


def find_route(method: str, path: str) -> tuple[Route | None, re.Match[str] | None, bool]:
    """The route for this request, its match, and whether the path exists for another method."""
    other = False
    for route in ROUTES:
        match = route.pattern.match(path)
        if match is None:
            continue
        if route.method == method:
            return route, match, True
        other = True
    return None, None, other


def json_response(data: Any, status: int = 200) -> Response:
    return Response(status=status, body=json.dumps(data), content_type="application/json")


# --------------------------------------------------------------------------- the frame


APP_CSS = """
body { margin: 0; }
[hidden] { display: none !important; }
.cc-bar { background: #0b1220; color: #dfe1e6; border-bottom: 1px solid #1d2a44; }
.cc-bar__inner { max-width: 1120px; margin: 0 auto; padding: 10px var(--ads-space-300);
  display: flex; align-items: center; gap: var(--ads-space-300); flex-wrap: wrap; }
.cc-brand { display: flex; align-items: center; gap: 10px; color: inherit; text-decoration: none; }
.cc-brand svg { width: 34px; height: 34px; flex: none; }
.cc-brand__name { font-weight: 650; font-size: 15px; line-height: 18px; color: #fff; }
.cc-brand__sub { font-size: 10px; letter-spacing: .16em; line-height: 12px; color: #8c9bab;
  font-weight: 600; }
.cc-nav { display: flex; gap: 2px; flex-wrap: wrap; }
.cc-nav a { color: #b6c2cf; text-decoration: none; padding: 6px 10px; border-radius: 6px;
  font-weight: 500; display: inline-flex; align-items: center; gap: 6px; }
.cc-nav a:hover { background: #1d2a44; color: #fff; }
.cc-nav a[aria-current="page"] { background: #1d3b6e; color: #fff; }
.cc-badge { min-width: 18px; padding: 0 6px; border-radius: 999px; background: #4c9aff;
  color: #0b1220; font-size: 11px; line-height: 18px; font-weight: 700; text-align: center; }
.cc-status { margin-left: auto; text-align: right; font-size: 12px; line-height: 16px; }
.cc-status__line { display: flex; align-items: center; gap: 6px; justify-content: flex-end; }
.cc-dot { width: 8px; height: 8px; border-radius: 50%; background: #22a06b; flex: none; }
.cc-dot--off { background: #e2483d; }
.cc-dot--stale { background: #f5cd47; }
.cc-checkin { color: #8c9bab; }
.cc-checkin--stale { color: #f5cd47; }
.cc-checkin__help { color: #f5cd47; max-width: 340px; margin-left: auto; }
.cc-flash { position: fixed; right: var(--ads-space-300); bottom: var(--ads-space-300);
  z-index: 5; max-width: 440px; box-shadow: var(--ads-shadow-overlay); }
.cc-mention { color: var(--ads-color-text-brand); font-weight: 600; }
.cc-list { list-style: none; margin: 0; padding: 0; }
.cc-list > li + li { border-top: 1px solid var(--ads-border); }
.cc-item { display: block; padding: var(--ads-space-150) var(--ads-space-100); color: inherit;
  text-decoration: none; border-radius: var(--ads-radius-medium); }
.cc-item:hover { background: var(--ads-surface-hovered); }
.cc-item__meta { color: var(--ads-color-text-subtlest); font-size: 12px; }
.cc-preview { color: var(--ads-color-text-subtle); overflow: hidden; text-overflow: ellipsis;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.cc-quote { border-left: 3px solid var(--ads-border-bold); padding-left: var(--ads-space-150);
  overflow-wrap: anywhere; }
.cc-timeline { list-style: none; margin: 0; padding: 0; position: relative; }
.cc-timeline > li { position: relative; padding: 0 0 var(--ads-space-200) var(--ads-space-300); }
.cc-timeline > li::before { content: ""; position: absolute; left: 6px; top: 6px; bottom: -6px;
  width: 2px; background: var(--ads-border); }
.cc-timeline > li:last-child::before { display: none; }
.cc-timeline > li::after { content: ""; position: absolute; left: 1px; top: 4px; width: 12px;
  height: 12px; border-radius: 50%; background: var(--ads-surface);
  border: 2px solid var(--ads-border-brand); }
.cc-timeline__when { color: var(--ads-color-text-subtlest); font-size: 12px; }
.cc-timeline__body { overflow-wrap: anywhere; }
.cc-timeline__body > * + * { margin-top: var(--ads-space-075, 6px); }
.cc-filters { display: flex; gap: var(--ads-space-100); flex-wrap: wrap; align-items: end; }
.cc-filters .ads-field { margin: 0; }
.cc-filters input[type=search] { min-width: min(360px, 70vw); }
.cc-changed { border-left: 3px solid var(--ads-border-warning); }
.cc-comment { background: var(--ads-surface-sunken); border-radius: var(--ads-radius-medium);
  padding: var(--ads-space-100) var(--ads-space-150); overflow-wrap: anywhere; }
.cc-comment__reply { margin-top: var(--ads-space-100); padding-left: var(--ads-space-150);
  border-left: 3px solid var(--ads-border-success); }
.cc-doc-frame { width: 100%; border: 0; min-height: 80px; display: block; }
.cc-section-body { overflow-wrap: anywhere; }
.cc-section-body > * + * { margin-top: var(--ads-space-100); }
@media (max-width: 720px) {
  .cc-status { margin-left: 0; text-align: left; width: 100%; }
  .cc-status__line { justify-content: flex-start; }
  .cc-checkin__help { margin-left: 0; }
}
"""


def _badge(n: int) -> str:
    return f' <span class="cc-badge" aria-label="{n} open">{n}</span>' if n else ""


def _workers(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'in_progress'").fetchone()[0]
    )


def title_bar(req: Request, active: str) -> str:
    links = []
    for item in NAV:
        count = 0
        if item.badge is not None:
            try:
                count = int(item.badge(req.conn))
            except Exception:  # noqa: BLE001 - a badge must never take a page down
                count = 0
        current = ' aria-current="page"' if item.key == active else ""
        links.append(f'<a href="{esc(item.path)}"{current}>{esc(item.label)}{_badge(count)}</a>')
    up = req.supervisor_up()
    workers = _workers(req.conn)
    supervisor = (
        f"Supervisor running · {workers} worker{'s' if workers != 1 else ''}"
        if up
        else "Supervisor not running"
    )
    seen = wake.manager_freshness(req.conn, req.check_minutes, now=req.now)
    if seen.never:
        checkin = "Manager hasn't checked in yet"
    else:
        checkin = f"Manager last checked in {seen.ago}"
    help_line = ""
    if seen.stale:
        help_line = (
            '<div class="cc-checkin__help">Open Claude Code or Codex in the Middle Manager '
            "folder so it can pick up your answers.</div>"
        )
    stale = " cc-checkin--stale" if seen.stale else ""
    dot = "" if up else " cc-dot--off"
    checkin_dot = " cc-dot--stale" if seen.stale else ""
    return f"""<header class="cc-bar"><div class="cc-bar__inner">
  <a class="cc-brand" href="/">{LOGO_SVG}<span><span class="cc-brand__name">Middle Manager</span>
    <br><span class="cc-brand__sub">COMMAND CENTER</span></span></a>
  <nav class="cc-nav" aria-label="Sections">{"".join(links)}</nav>
  <div class="cc-status" role="status">
    <div class="cc-status__line"><span class="cc-dot{dot}"></span>{esc(supervisor)}</div>
    <div class="cc-status__line cc-checkin{stale}"><span class="cc-dot{checkin_dot}"></span>{
        esc(checkin, quote=False)
    }</div>
    {help_line}
  </div>
</div></header>"""


_FRAME_SCRIPT = r"""
window.mm = window.mm || {};
mm.token = document.querySelector('meta[name="mm-token"]').content;
mm.post = function (url, data) {
  var body = new URLSearchParams();
  Object.keys(data || {}).forEach(function (k) {
    if (data[k] !== null && data[k] !== undefined) body.append(k, data[k]);
  });
  return fetch(url, {
    method: 'POST', credentials: 'same-origin', body: body,
    headers: { 'X-MM-Token': mm.token }
  }).then(function (r) {
    return r.json().catch(function () { return { ok: false, error: 'HTTP ' + r.status }; })
      .then(function (j) { if (!r.ok && j.ok === undefined) j.ok = false; return j; });
  });
};
mm.flash = function (text, tone) {
  try { sessionStorage.setItem('mm-flash', JSON.stringify({ text: text, tone: tone })); }
  catch (e) {}
};
(function () {
  var raw = null;
  try { raw = sessionStorage.getItem('mm-flash'); sessionStorage.removeItem('mm-flash'); }
  catch (e) {}
  if (!raw) return;
  var f = JSON.parse(raw);
  var box = document.querySelector('[data-flash]');
  if (!box) return;
  box.hidden = false;
  box.className = 'ads-message cc-flash ads-message--' + (f.tone || 'success');
  box.querySelector('.ads-message__body').textContent = f.text;
})();
"""


def page(
    req: Request,
    *,
    active: str,
    title: str,
    body: str,
    css: str = "",
    script: str = "",
) -> Response:
    """Wrap a page body in the shared frame: the title bar, the house design and the token."""
    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="mm-token" content="{esc(req.token)}">
<link rel="icon" href="{FAVICON}">
<title>{esc(title)} · {APP_NAME}</title>
<style>
{deck_page.stylesheet()}
{APP_CSS}
{css}
</style>
</head>
<body>
{title_bar(req, active)}
<main class="ads-page">
{body}
</main>
<div class="ads-message cc-flash" data-flash hidden role="status">
  <span class="ads-message__icon" aria-hidden="true">&#10003;</span>
  <div class="ads-message__body"></div>
</div>
<script>{_FRAME_SCRIPT}</script>
<script>{script}</script>
</body>
</html>
"""
    return Response(body=doc)


def when(value: str | None, now: datetime) -> str:
    """A timestamp as "3 min ago (2026-12-01 14:05 UTC)"."""
    at = wake.parse_time(value)
    if at is None:
        return "unknown time"
    return f"{wake.ago((now - at).total_seconds())} ({at.strftime('%Y-%m-%d %H:%M UTC')})"


def time_tag(value: str | None, now: datetime) -> str:
    at = wake.parse_time(value)
    if at is None:
        return '<span class="ads-subtlest">unknown time</span>'
    return (
        f'<time datetime="{esc(at.isoformat())}" title="{esc(at.strftime("%Y-%m-%d %H:%M UTC"))}">'
        f"{esc(wake.ago((now - at).total_seconds()))}</time>"
    )
