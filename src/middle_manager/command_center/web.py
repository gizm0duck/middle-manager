"""The Command Center's page framework: routes, the nav, and the frame every page shares.

Extending: a new section (Maps, Routines, ...)
----------------------------------------------
A later section touches neither this file's logic nor the other pages:

- :func:`register_nav` adds a :class:`NavItem` to the title bar: a ``key`` (the
  page passes it as ``active``), the ``label``, the ``path`` it links to, an
  ``order`` (Your desk is 10, Tasks 12, Maps 15, Replies 20, Routines 25, Proposals 30,
  Documents 35, History 40; leave gaps), and optionally ``badge(conn) -> int`` for a
  count shown beside it.
- :func:`register_route` maps a method and a path regex to a handler,
  ``handler(req: Request) -> Response``. Use :func:`page` to wrap a body in the
  frame (title bar, house stylesheet, theme) and :func:`json_response` for a small
  JSON endpoint. A ``POST`` route is only ever reached after the server has
  checked the Host, the Origin and the token, so a handler never re-checks them.
- Everything shown that did not come from the manager is escaped (``esc``).
- A list that grows with the record shows a page at a time (``paging.py``), and a query
  on ``events`` names the task, so it never reads the whole table.

Import the module that registers the section from ``command_center/pages.py``'s
last lines, the way Maps (``maps_page.py``), Routines (``routines_page.py``) and Tasks
(``tasks_page.py``) are.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from middle_manager import deck_page
from middle_manager.command_center import changes, shell, wake

esc = html.escape

#: The accent, the one color the brand uses: the wordmark's second word, the active nav
#: item's underline, badges, and the favicon.
ACCENT = "#E4502B"

LOGO_SVG = (
    '<svg viewBox="0 0 48 48" aria-label="Middle Manager logo: the letters MM, the second '
    'in the accent color"><rect width="48" height="48" rx="10" fill="#16171A"/>'
    '<path d="M9 34V14l7 10 7-10v20" fill="none" stroke="#FFFFFF" stroke-width="4" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    f'<path d="M25 34V14l7 10 7-10v20" fill="none" stroke="{ACCENT}" stroke-width="4" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)
_FAVICON_SVG = LOGO_SVG.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1)
FAVICON = "data:image/svg+xml," + quote(_FAVICON_SVG, safe="")

APP_NAME = "Middle Manager Command Center"
#: How often every page asks ``/api/changes`` what arrived, while its tab is visible.
POLL_SECONDS = 15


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
    #: The changes cursor for the moment this page was rendered (see ``changes.py``);
    #: the server takes it before the handler runs, so nothing written meanwhile is lost.
    cursor: str | None = None
    #: The one value this response's own scripts carry; no other script runs.
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(16))


@dataclass
class Response:
    status: int = 200
    body: str = ""
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)
    #: Set by the server from the request, for the content security policy.
    nonce: str | None = None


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
    #: A ``GET`` anyone on this machine may make; every other one needs the session cookie.
    public: bool = False


NAV: list[NavItem] = []
ROUTES: list[Route] = []


def register_nav(item: NavItem) -> NavItem:
    NAV[:] = sorted([n for n in NAV if n.key != item.key] + [item], key=lambda n: n.order)
    return item


def register_route(
    method: str,
    pattern: str,
    handler: Callable[[Request], Response],
    *,
    public: bool = False,
) -> None:
    compiled = re.compile(f"^{pattern}$")
    ROUTES[:] = [r for r in ROUTES if not (r.method == method and r.pattern == compiled)]
    ROUTES.append(Route(method, compiled, handler, public))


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
:root { --mm-accent: #E4502B; --mm-accent-ink: #ffffff; --mm-go: #1F7A47; --mm-warn: #A06A00;
  --mm-stop: #C9372C; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { --mm-accent: #F0643F; --mm-go: #4BCE97;
    --mm-warn: #E2B203; --mm-stop: #F87168; }
}
:root[data-theme="dark"] { --mm-accent: #F0643F; --mm-go: #4BCE97; --mm-warn: #E2B203;
  --mm-stop: #F87168; }
/* The accent is for links and focus; primary buttons and the picked choice are ink. An
   installation's own colors (review-surfaces/style.css) load after this and win. */
:root { --ads-bg-brand-bold: #16171A; --ads-bg-brand-bold-hovered: #34363B;
  --ads-bg-brand-bold-pressed: #000000; --ads-color-text-brand: #B93A1C;
  --ads-color-link: #B93A1C; --ads-color-link-pressed: #8F2C14;
  --ads-border-brand: var(--ads-bg-brand-bold);
  --ads-border-focused: #E4502B; --ads-bg-selected: var(--ads-surface-sunken);
  --ads-bg-selected-hovered: var(--ads-surface-hovered); }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { --ads-bg-brand-bold: #ECECEA;
    --ads-bg-brand-bold-hovered: #D4D4D1; --ads-bg-brand-bold-pressed: #BDBDB9;
    --ads-color-text-brand: #F58A6B; --ads-color-link: #F58A6B; --ads-color-link-pressed: #F0643F;
    --ads-border-brand: var(--ads-bg-brand-bold);
  --ads-border-focused: #F0643F; }
}
:root[data-theme="dark"] { --ads-bg-brand-bold: #ECECEA; --ads-bg-brand-bold-hovered: #D4D4D1;
  --ads-bg-brand-bold-pressed: #BDBDB9; --ads-color-text-brand: #F58A6B;
  --ads-color-link: #F58A6B; --ads-color-link-pressed: #F0643F;
  --ads-border-brand: var(--ads-bg-brand-bold);
  --ads-border-focused: #F0643F; }
/* One color per project, in this order; an installation's own colors can set them. */
:root { --mm-hue-1: #8A5A00; --mm-hue-2: #A8324A; --mm-hue-3: #4453B8; --mm-hue-4: #B0431F;
  --mm-hue-5: #1E6A91; --mm-hue-6: #1F6F63; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { --mm-hue-1: #E9C46A; --mm-hue-2: #F2A0AE;
    --mm-hue-3: #AEB8F5; --mm-hue-4: #F4A183; --mm-hue-5: #9CCFEA; --mm-hue-6: #86CFC0; }
}
:root[data-theme="dark"] { --mm-hue-1: #E9C46A; --mm-hue-2: #F2A0AE; --mm-hue-3: #AEB8F5;
  --mm-hue-4: #F4A183; --mm-hue-5: #9CCFEA; --mm-hue-6: #86CFC0; }
body { margin: 0; --cc-bar-h: 56px; }
[hidden] { display: none !important; }
/* Shared rules for every page: quiet facts instead of all-caps tags, one set of control
   sizes, one focus ring, one page width, and no colored stripes. */
.ads-page { max-width: none; min-width: 0; box-sizing: border-box; margin: 0; width: 100%;
  padding: 30px 32px 80px; }
.ads-page > * { max-width: 1240px; }
.ads-header h1 { font-size: 26px; line-height: 32px; letter-spacing: -.022em; font-weight: 600;
  text-wrap: balance; }
.ads-header .ads-lede { font-size: 14px; line-height: 21px; }
.ads-lozenge, .ads-lozenge[class*="--"] { padding: 0; background: none; font-size: 13px;
  line-height: 18px; font-weight: 400; letter-spacing: 0; text-transform: none;
  color: var(--ads-color-text-subtle); }
.ads-lozenge:first-child::first-letter, .ads-lozenge[class*="--"]::first-letter {
  text-transform: uppercase; }
.ads-lozenge[class*="--success"], .ads-lozenge[class*="--inprogress"],
.ads-lozenge[class*="--new"], .ads-lozenge[class*="--discovery"] { font-weight: 600;
  color: var(--ads-color-text); }
.ads-lozenge[class*="--moved"] { font-weight: 600; color: var(--mm-warn); }
.ads-lozenge[class*="--removed"] { font-weight: 600; color: var(--mm-stop); }
.ads-row:has(> .ads-lozenge) { gap: 2px 14px; }
.cc-item .ads-lozenge { margin-left: 8px; }
.cc-item__meta .ads-lozenge { margin: 0 6px 0 0; }
.ads-breadcrumbs + .ads-header { margin-top: var(--ads-space-100); }
.ads-page > .cc-list { margin-top: var(--ads-space-200); }
.ads-eyebrow, .ads-stat__label { font-size: 13px; line-height: 18px; font-weight: 600;
  letter-spacing: 0; text-transform: none; color: var(--ads-color-text-subtle); }
.ads-message { border-radius: 2px; }
.ads-message__icon { display: none; }
.ads-message { grid-template-columns: minmax(0, 1fr); }
.ads-btn { height: 36px; line-height: 36px; border-radius: 2px; }
.ads-btn--sm { height: 32px; line-height: 32px; font-size: 13px; padding: 0 12px; }
.ads-input, .ads-textarea, .ads-select { border-width: 1px; border-radius: 2px; }
.ads-input, .ads-select { min-height: 36px; }
.ads-label { font-size: 13px; line-height: 18px; color: var(--ads-color-text); }
.ads-card { border: 1px solid var(--ads-border); box-shadow: none; border-radius: 0; }
.ads-choice { border-radius: 0; }
.ads-empty { text-align: left; border: 0; padding: var(--ads-space-200) 0; max-width: 60ch; }
.ads-empty h2 { font-size: 16px; line-height: 22px; margin: 0 0 4px; }
.ads-empty p { margin: 0; }
.ads-page :is(a, button, input, select, textarea, summary):focus-visible,
.cc-bar :is(a, button, input, summary):focus-visible {
  outline: 2px solid var(--ads-border-focused); outline-offset: 2px; }
::selection { background: var(--ads-bg-brand-bold); color: var(--ads-color-text-inverse); }
:root { --ads-radius-small: 2px; --ads-radius-medium: 2px; --ads-radius-large: 2px; }
:root { accent-color: var(--ads-bg-brand-bold); caret-color: var(--ads-color-text); }
.cc-tabs { display: flex; gap: 20px; border-bottom: 1px solid var(--ads-border); }
.cc-tabs a { color: var(--ads-color-text-subtle); text-decoration: none; padding: 8px 0;
  min-height: 36px; box-sizing: border-box; font-weight: 600; }
.cc-tabs a:hover { color: var(--ads-color-text); }
.cc-tabs a[aria-current="page"] { color: var(--ads-color-text);
  box-shadow: inset 0 -2px 0 var(--ads-bg-brand-bold); }
.cc-pages { display: flex; gap: 20px; align-items: baseline; padding: 14px 0;
  color: var(--ads-color-text-subtle); font-variant-numeric: tabular-nums; }
.cc-pages [aria-disabled] { color: var(--ads-color-text-subtlest); opacity: .5; }
.cc-side .cc-pages { padding: 14px 24px 14px 32px; gap: 14px; font-size: 13px; }
.cc-bar { position: sticky; top: 0; z-index: 10; background: var(--ads-surface);
  color: var(--ads-color-text); border-bottom: 1px solid var(--ads-border); }
.cc-bar__inner { box-sizing: border-box; height: 55px; padding: 0 32px; display: flex;
  align-items: center; gap: 36px; }
.cc-brand { color: inherit; text-decoration: none; flex: none; }
.cc-mark { display: block; font-weight: 900; font-size: 15px; line-height: .94;
  letter-spacing: -.01em; }
.cc-mark > span { display: block; }
.cc-mark__second { color: var(--mm-accent); }
.cc-nav { display: flex; gap: 24px; min-width: 0; height: 100%; overflow-x: auto;
  scrollbar-width: none; }
.cc-nav::-webkit-scrollbar { display: none; }
.cc-nav a { color: var(--ads-color-text-subtle); text-decoration: none; padding: 0;
  min-height: 36px; font-weight: 500; font-size: 15px; display: inline-flex;
  align-items: center; gap: 6px; white-space: nowrap; }
.cc-nav a:hover { color: var(--ads-color-text); }
.cc-nav a[aria-current="page"] { color: var(--ads-color-text);
  box-shadow: inset 0 -2px 0 var(--ads-bg-brand-bold); }
.cc-badge { font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums;
  color: var(--ads-color-text); }
.cc-status { margin-left: auto; flex: none; display: flex; align-items: center; gap: 12px;
  font-size: 13px; }
.cc-health { color: var(--ads-color-text-subtle); }
.cc-health--amber { color: var(--mm-warn); font-weight: 600; }
.cc-health--red { color: var(--mm-stop); font-weight: 600; }
.cc-checkin--stale, .cc-offline { color: var(--mm-warn); }
.cc-flash { position: fixed; right: var(--ads-space-300); bottom: var(--ads-space-300);
  z-index: 5; max-width: 440px; box-shadow: var(--ads-shadow-overlay); }
.cc-mention { color: var(--ads-color-text-brand); font-weight: 600; }
.cc-list { list-style: none; margin: 0; padding: 0; }
.cc-list > li + li { border-top: 1px solid var(--ads-border); }
.cc-item { display: block; padding: var(--ads-space-150) 0; color: inherit;
  text-decoration: none; }
.cc-item:hover strong { text-decoration: underline; text-underline-offset: 3px; }
.cc-item__meta { color: var(--ads-color-text-subtlest); font-size: 12px; }
.cc-preview { color: var(--ads-color-text-subtle); overflow: hidden; text-overflow: ellipsis;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.cc-quote { max-width: 64ch; overflow-wrap: anywhere; }
.cc-timeline { list-style: none; margin: 0; padding: 0; position: relative; }
.cc-timeline > li { position: relative; padding: 0 0 var(--ads-space-200) var(--ads-space-300); }
.cc-timeline > li::before { content: ""; position: absolute; left: 6px; top: 6px; bottom: -6px;
  width: 2px; background: var(--ads-border); }
.cc-timeline > li:last-child::before { display: none; }
.cc-timeline > li::after { content: ""; position: absolute; left: 1px; top: 4px; width: 12px;
  height: 12px; border-radius: 50%; background: var(--ads-surface);
  border: 2px solid var(--ads-border-bold); box-sizing: border-box; }
.cc-timeline__when { color: var(--ads-color-text-subtlest); font-size: 12px; }
.cc-timeline__body { overflow-wrap: anywhere; }
.cc-timeline__body > * + * { margin-top: var(--ads-space-075, 6px); }
.cc-filters { display: flex; gap: var(--ads-space-100); flex-wrap: wrap; align-items: end; }
.cc-filters .ads-field { margin: 0; }
.cc-filters input[type=search] { min-width: min(360px, 70vw); }
.cc-comment { border-top: 1px solid var(--ads-border); padding: var(--ads-space-100) 0;
  overflow-wrap: anywhere; }
.cc-comment__reply { margin-top: var(--ads-space-100); padding-left: var(--ads-space-150); }
.cc-comment-box > summary { cursor: pointer; width: fit-content; text-decoration: underline;
  text-underline-offset: 3px; color: var(--ads-color-text-subtle); }
.cc-comment-box[open] > summary { margin-bottom: var(--ads-space-100); }
.cc-comment-box .ads-form { max-width: 720px; }
.cc-section-body > :is(p, ul, ol) { max-width: 76ch; }
.cc-doc-frame { width: 100%; border: 0; min-height: 80px; display: block; }
.cc-section-body { overflow-wrap: anywhere; }
.cc-section-body > * + * { margin-top: var(--ads-space-100); }
.cc-menu { position: relative; }
.cc-menu > summary { list-style: none; cursor: pointer; min-height: 36px; padding: 0 10px;
  border-radius: 2px; display: flex; align-items: center; gap: 8px; white-space: nowrap; }
.cc-menu > summary::-webkit-details-marker { display: none; }
.cc-menu > summary:hover, .cc-menu[open] > summary { background: var(--ads-surface-hovered); }
.cc-menu > summary svg { width: 12px; height: 12px; flex: none; fill: none;
  stroke: currentColor; stroke-width: 1.75; stroke-linecap: round; stroke-linejoin: round; }
.cc-menu__panel { position: absolute; right: 0; top: calc(100% + 6px); z-index: 6; width: 290px;
  background: var(--ads-surface-raised); color: var(--ads-color-text); border-radius: 2px;
  border: 1px solid var(--ads-border); box-shadow: var(--ads-shadow-overlay);
  padding: var(--ads-space-200); }
.cc-menu__panel > p { margin: 0 0 var(--ads-space-100); }
.cc-menu__panel > .cc-menu__item { padding-top: var(--ads-space-150);
  border-top: 1px solid var(--ads-border); }
.cc-menu__item { display: flex; gap: 8px; align-items: center; font-weight: 600; }
.cc-menu__hint { margin: 6px 0 0; color: var(--ads-color-text-subtle); font-size: 12px; }
.cc-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0);
  white-space: nowrap; margin: -1px; }
.cc-notify { background: var(--ads-bg-information); color: var(--ads-color-text);
  border-bottom: 1px solid var(--ads-border-brand); }
.cc-notify__inner { padding: 8px 32px;
  display: flex; align-items: center; gap: var(--ads-space-100); flex-wrap: wrap; }
.cc-notify__dot { width: 8px; height: 8px; border-radius: 50%; flex: none;
  background: var(--ads-border-brand); }
.cc-notify__text { margin: 0; font-weight: 600; flex: 1 1 260px; }
.cc-notify__list { margin: 0; list-style: none; padding: 0 32px var(--ads-space-150); }
.cc-notify__list li { padding: 4px 0; display: flex; gap: var(--ads-space-100);
  align-items: baseline; flex-wrap: wrap; }
.cc-notify__list a { overflow-wrap: anywhere; }
.cc-notify__when { color: var(--ads-color-text-subtlest); font-size: 12px; }
@media (max-width: 1080px) {
  body { --cc-bar-h: 0px; }
  .cc-bar { position: static; }
  .cc-bar__inner { height: auto; flex-wrap: wrap; gap: 0 12px; padding-top: 8px; }
  .cc-nav { order: 3; width: 100%; height: 44px; }
}
@media (max-width: 820px) {
  .cc-bar__inner { padding-left: 16px; padding-right: 16px; }
  .ads-page { padding: 24px 16px 64px; }
  .cc-notify__inner, .cc-notify__list { padding-left: 16px; padding-right: 16px; }
}
@media (max-width: 720px), (pointer: coarse) {
  .ads-btn, .ads-btn--sm { height: 44px; line-height: 44px; }
  .ads-input, .ads-select, .cc-nav a, .cc-tabs a, .cc-menu > summary { min-height: 44px; }
  .cc-tabs a { padding: 12px 0; }
}
@media (prefers-reduced-motion: reduce) { * { scroll-behavior: auto; } }
"""


def _badge(n: int) -> str:
    return f' <span class="cc-badge" aria-label="{n} open">{n}</span>' if n else ""


def _workers(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'in_progress'").fetchone()[0]
    )


def nav_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Each nav section's badge count, as the title bar shows it and ``/api/changes`` sends it."""
    counts: dict[str, int] = {}
    for item in NAV:
        count = 0
        if item.badge is not None:
            try:
                count = int(item.badge(conn))
            except Exception:  # noqa: BLE001 - a badge must never take a page down
                count = 0
        counts[item.key] = count
    return counts


def health(supervisor_up: bool, manager_stale: bool) -> str:
    """The level behind the title bar's status, from the two facts its menu shows.

    Red: the supervisor is not running, so no worker can start or finish. Amber: it
    runs, but the manager has not checked in lately (or ever), so answers wait.
    Green: both are fine.
    """
    if not supervisor_up:
        return "red"
    if manager_stale:
        return "amber"
    return "green"


def health_words(level: str, workers: int) -> str:
    """The status in words, so nobody has to know what a color means."""
    if level == "red":
        return "Supervisor is off"
    if level == "amber":
        return "Manager is away"
    if not workers:
        return "Running, no workers active"
    return f"Running, {workers} worker{'s' if workers != 1 else ''} active"


_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
#: How many project colors there are (``--mm-hue-1`` and on); later projects reuse them.
HUES = 6


def project_css(conn: sqlite3.Connection) -> str:
    """Each registered project's color, as ``--hue`` on what carries ``data-project``.

    The order is the projects' names, so a project keeps its color from page to page.
    """
    names = [str(r["name"]) for r in conn.execute("SELECT name FROM repos ORDER BY name")]
    return "".join(
        f'[data-project="{name}"] {{ --hue: var(--mm-hue-{i % HUES + 1}); }}\n'
        for i, name in enumerate(names)
        if _PROJECT.match(name)
    )


def title_bar(req: Request, active: str) -> str:
    links = []
    counts = nav_counts(req.conn)
    for item in NAV:
        count = counts.get(item.key, 0)
        current = ' aria-current="page"' if item.key == active else ""
        links.append(
            f'<a href="{esc(item.path)}" data-nav="{esc(item.key)}"{current}>'
            f"{esc(item.label)}{_badge(count)}</a>"
        )
    up = req.supervisor_up()
    workers = _workers(req.conn)
    supervisor = (
        f"Supervisor running · {workers} worker{'s' if workers != 1 else ''}"
        if up
        else "Supervisor not running. Start it with mm supervisor start."
    )
    seen = wake.manager_freshness(req.conn, req.check_minutes, now=req.now)
    if seen.never:
        checkin = "Manager hasn't checked in yet"
    else:
        checkin = f"Manager last checked in {seen.ago}"
    help_line = ""
    if seen.stale:
        help_line = (
            "<p>Open Claude Code or Codex in the Middle Manager "
            "folder so it can pick up your answers.</p>"
        )
    level = health(up, seen.stale)
    stale = " cc-checkin--stale" if seen.stale else ""
    return f"""<header class="cc-bar"><div class="cc-bar__inner">
  <a class="cc-brand" href="/" aria-label="Middle Manager, home">
    <span class="cc-mark" aria-hidden="true"><span>MIDDLE</span><span
      class="cc-mark__second">MANAGER</span></span></a>
  <nav class="cc-nav" aria-label="Sections">{"".join(links)}</nav>
  <div class="cc-status">
    <span class="cc-offline" role="status" data-offline hidden>Can't reach mm, retrying</span>
    <details class="cc-menu">
      <summary class="cc-health cc-health--{level}" data-health="{level}">{
        esc(health_words(level, workers))
    }<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5"/></svg></summary>
      <div class="cc-menu__panel">
        <p>{esc(supervisor)}</p>
        <p class="cc-checkin{stale}">{esc(checkin, quote=False)}</p>
        {help_line}
        <label class="cc-menu__item"><input type="checkbox" data-desktop-toggle>
          Desktop notifications</label>
        <p class="cc-menu__hint" data-desktop-hint>Off. When on, your browser shows a notice
          when something new arrives while you're in another window.</p>
      </div>
    </details>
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
      .then(function (j) {
        if (!r.ok && j.ok === undefined) j.ok = false;
        if (j && j.mine) mm.remember(j.mine);
        return j;
      });
  });
};
// What this tab itself started (a routine run, say): the changes feed leaves it out.
mm.mine = function () {
  try { return JSON.parse(sessionStorage.getItem('mm-mine') || '[]'); } catch (e) { return []; }
};
mm.remember = function (ref) {
  var refs = mm.mine().filter(function (r) { return r !== ref; });
  refs.push(String(ref));
  try { sessionStorage.setItem('mm-mine', JSON.stringify(refs.slice(-__MAX_MINE__))); }
  catch (e) {}
};
// A toast for the next page load; ``link`` ({href, label}) adds a link to a page in the app.
mm.flash = function (text, tone, link) {
  try {
    sessionStorage.setItem('mm-flash', JSON.stringify({ text: text, tone: tone, link: link }));
  } catch (e) {}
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
  box.querySelector('.ads-message__icon').textContent = f.tone === 'warning' ? '!' : '\u2713';
  var body = box.querySelector('.ads-message__body');
  body.textContent = f.text;
  if (f.link && typeof f.link.href === 'string' && f.link.href.charAt(0) === '/' &&
      f.link.href.charAt(1) !== '/') {
    var a = document.createElement('a');
    a.href = f.link.href;
    a.textContent = f.link.label || 'Open';
    a.className = 'cc-flash__link';
    body.appendChild(document.createTextNode(' '));
    body.appendChild(a);
  }
})();
""".replace("__MAX_MINE__", str(changes.MAX_MINE))


_NOTIFY_HTML = """<div class="cc-notify" data-notify role="region"
  aria-label="New since you loaded this page" hidden>
  <div class="cc-notify__inner">
    <span class="cc-notify__dot" aria-hidden="true"></span>
    <p class="cc-notify__text" data-notify-text></p>
    <button type="button" class="ads-btn ads-btn--subtle ads-btn--sm" data-notify-show
      aria-expanded="false" aria-controls="cc-notify-list">Show</button>
    <button type="button" class="ads-btn ads-btn--primary ads-btn--sm" data-notify-refresh
      >Refresh</button>
    <button type="button" class="ads-btn ads-btn--subtle ads-btn--sm" data-notify-dismiss
      aria-label="Dismiss">Dismiss</button>
  </div>
  <ul class="cc-notify__list" id="cc-notify-list" data-notify-list hidden></ul>
</div>
<p class="cc-sr" aria-live="polite" data-notify-live></p>"""

#: Every page polls ``/api/changes`` with the cursor it was rendered with. It never
#: reloads by itself: the banner offers Refresh, and Refresh asks first when a form
#: on the page has unsaved text.
_NOTIFY_SCRIPT = r"""
(function () {
  var meta = document.querySelector('meta[name="mm-cursor"]');
  var box = document.querySelector('[data-notify]');
  if (!meta || !box || !window.fetch) return;
  var cursor = meta.content;
  var BASE = __POLL_MS__, MAX = 300000, delay = BASE, timer = null;
  var baseTitle = document.title, total = 0, kinds = {}, order = [], items = [];
  var text = box.querySelector('[data-notify-text]');
  var list = box.querySelector('[data-notify-list]');
  var show = box.querySelector('[data-notify-show]');
  var live = document.querySelector('[data-notify-live]');
  var offline = document.querySelector('[data-offline]');
  var NOUNS = {
    card: ['card', 'cards'], mention: ['mention', 'mentions'], draft: ['draft', 'drafts'],
    proposal: ['proposal', 'proposals'], document: ['document', 'documents'],
    map: ['map', 'maps'], reply: ['reply', 'replies'],
    routine: ['routine run', 'routine runs'], handled: ['answer handled', 'answers handled']
  };
  function noun(kind, n) {
    var w = NOUNS[kind] || ['item', 'items'];
    return n + ' ' + w[n === 1 ? 0 : 1];
  }
  function summary(n, counts, keys) {
    return n + ' new since you loaded this page: ' +
      keys.map(function (k) { return noun(k, counts[k]); }).join(', ');
  }
  function ago(iso) {
    var s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
    if (s < 60) return 'just now';
    if (s < 3600) return Math.round(s / 60) + ' min ago';
    return Math.round(s / 3600) + ' h ago';
  }
  function paintList() {
    list.textContent = '';
    items.slice().reverse().forEach(function (it) {
      var li = document.createElement('li');
      var tag = document.createElement('span');
      tag.className = 'ads-lozenge';
      tag.textContent = it.kind === 'handled' ? 'handled' : (NOUNS[it.kind] || ['item'])[0];
      var a = document.createElement(it.link && it.link.charAt(0) === '/' ? 'a' : 'span');
      if (a.tagName === 'A') a.href = it.link;
      a.textContent = it.title;
      var when = document.createElement('time');
      when.className = 'cc-notify__when';
      when.dateTime = it.at;
      when.textContent = ago(it.at);
      li.appendChild(tag); li.appendChild(a); li.appendChild(when);
      list.appendChild(li);
    });
  }
  function paint() {
    if (!total) {
      box.hidden = true;
      document.title = baseTitle;
      return;
    }
    text.textContent = summary(total, kinds, order);
    paintList();
    box.hidden = false;
    document.title = '(' + total + ') ' + baseTitle;
  }
  function announce(line) {
    live.textContent = '';
    setTimeout(function () { live.textContent = line; }, 50);
  }
  function setBadges(badges) {
    Object.keys(badges || {}).forEach(function (key) {
      var link = document.querySelector('.cc-nav a[data-nav="' + CSS.escape(key) + '"]');
      if (!link) return;
      var n = Number(badges[key]) || 0;
      var badge = link.querySelector('.cc-badge');
      if (!n) { if (badge) badge.remove(); return; }
      if (!badge) {
        badge = document.createElement('span');
        badge.className = 'cc-badge';
        link.appendChild(document.createTextNode(' '));
        link.appendChild(badge);
      }
      badge.textContent = String(n);
      badge.setAttribute('aria-label', n + ' open');
    });
  }
  var DESKTOP = 'mm-desktop-notify';
  function desktopOn() {
    try { return localStorage.getItem(DESKTOP) === 'on'; } catch (e) { return false; }
  }
  function notify(n, counts, keys) {
    if (!desktopOn() || !('Notification' in window)) return;
    if (Notification.permission !== 'granted' || document.hasFocus()) return;
    var icon = document.querySelector('link[rel="icon"]');
    var note = new Notification('Middle Manager', {
      body: summary(n, counts, keys).replace(' since you loaded this page', ''),
      tag: 'mm-changes', icon: icon ? icon.href : undefined
    });
    note.onclick = function () { window.focus(); note.close(); };
  }
  function arrived(j) {
    var fresh = j.items || [];
    var n = Number(j.count) || fresh.length;
    if (!n) return;
    var counts = {}, keys = [];
    Object.keys(j.kinds || {}).forEach(function (k) {
      counts[k] = j.kinds[k]; keys.push(k);
      if (!(k in kinds)) { kinds[k] = 0; order.push(k); }
      kinds[k] += j.kinds[k];
    });
    total += n;
    items = items.concat(fresh).slice(-__MAX_ITEMS__);
    paint();
    announce(text.textContent);
    notify(n, counts, keys);
  }
  function schedule(ms) {
    clearTimeout(timer);
    timer = document.hidden ? null : setTimeout(poll, ms === undefined ? delay : ms);
  }
  function poll() {
    timer = null;
    if (document.hidden) return;
    var url = '/api/changes?since=' + encodeURIComponent(cursor);
    var mine = mm.mine ? mm.mine() : [];
    if (mine.length) url += '&mine=' + encodeURIComponent(mine.join(','));
    fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(function (j) {
        if (!j.ok) throw new Error(j.error || 'refused');
        if (offline) offline.hidden = true;
        delay = BASE;
        cursor = j.cursor || cursor;
        setBadges(j.badges);
        arrived(j);
        schedule();
      })
      .catch(function () {
        if (offline) offline.hidden = false;
        delay = Math.min(delay * 2, MAX);
        schedule();
      });
  }
  function dirty() {
    var fields = document.querySelectorAll('main textarea, main input, main select');
    return Array.prototype.some.call(fields, function (el) {
      if (el.type === 'checkbox' || el.type === 'radio') return el.checked !== el.defaultChecked;
      if (el.tagName === 'SELECT') {
        return Array.prototype.some.call(el.options, function (o) {
          return o.selected !== o.defaultSelected;
        });
      }
      if (/^(hidden|submit|button|reset)$/.test(el.type)) return false;
      return el.value !== el.defaultValue;
    });
  }
  show.addEventListener('click', function () {
    var open = show.getAttribute('aria-expanded') !== 'true';
    show.setAttribute('aria-expanded', String(open));
    show.textContent = open ? 'Hide' : 'Show';
    list.hidden = !open;
  });
  box.querySelector('[data-notify-refresh]').addEventListener('click', function () {
    if (dirty() && !window.confirm('You have unsaved text on this page. Refresh and lose it?')) {
      return;
    }
    location.reload();
  });
  box.querySelector('[data-notify-dismiss]').addEventListener('click', function () {
    total = 0; kinds = {}; order = []; items = [];
    live.textContent = '';
    paint();
  });
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { clearTimeout(timer); timer = null; } else { schedule(0); }
  });
  var toggle = document.querySelector('[data-desktop-toggle]');
  var hint = document.querySelector('[data-desktop-hint]');
  function paintToggle() {
    if (!toggle) return;
    if (!('Notification' in window)) {
      toggle.checked = false; toggle.disabled = true;
      hint.textContent = "This browser can't show desktop notifications.";
      return;
    }
    var on = desktopOn() && Notification.permission === 'granted';
    toggle.checked = on;
    if (on) {
      hint.textContent = 'On. You get one notice per check while you are in another window.';
    } else if (desktopOn() || Notification.permission === 'denied') {
      hint.textContent = 'Your browser blocks notifications for this page; allow them in its ' +
        'site settings, then turn this on again.';
    } else {
      hint.textContent = 'Off. When on, your browser shows a notice when something new ' +
        'arrives while you are in another window.';
    }
  }
  function setDesktop(on) {
    try { localStorage.setItem(DESKTOP, on ? 'on' : 'off'); } catch (e) {}
  }
  if (toggle) {
    toggle.addEventListener('change', function () {
      if (!toggle.checked) { setDesktop(false); paintToggle(); return; }
      Promise.resolve(Notification.requestPermission()).then(function (p) {
        setDesktop(p === 'granted');
        paintToggle();
      });
    });
    paintToggle();
  }
  schedule();
})();
"""
_NOTIFY_SCRIPT = _NOTIFY_SCRIPT.replace("__POLL_MS__", str(POLL_SECONDS * 1000)).replace(
    "__MAX_ITEMS__", str(changes.MAX_ITEMS)
)


def page(
    req: Request,
    *,
    active: str,
    title: str,
    body: str,
    css: str = "",
    script: str = "",
    left: shell.Side | None = None,
    right: shell.Side | None = None,
) -> Response:
    """Wrap a page body in the shared frame: the title bar, the house design and the token.

    ``left`` and ``right`` are the page's sidebars (see :mod:`shell`).

    The page also carries the changes cursor for the moment it was rendered, and the
    script that polls ``/api/changes`` with it (see :data:`_NOTIFY_SCRIPT`).
    """
    cursor = req.cursor
    if cursor is None:
        cursor = changes.now(req.conn).encode()
    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="mm-token" content="{esc(req.token)}">
<meta name="mm-cursor" content="{esc(cursor)}">
<link rel="icon" href="{FAVICON}">
<title>{esc(title)} · {APP_NAME}</title>
<style>
{deck_page.house_css()}
{APP_CSS}
{shell.SHELL_CSS}
{css}
{deck_page.local_css()}
</style>
</head>
<body>
{title_bar(req, active)}
{_NOTIFY_HTML}
{shell.shell_html(body, left=left, right=right)}
<div class="ads-message cc-flash" data-flash hidden role="status">
  <span class="ads-message__icon" aria-hidden="true">&#10003;</span>
  <div class="ads-message__body"></div>
</div>
<script nonce="{esc(req.nonce)}">{_FRAME_SCRIPT}</script>
<script nonce="{esc(req.nonce)}">{shell.SHELL_SCRIPT}</script>
<script nonce="{esc(req.nonce)}">{_NOTIFY_SCRIPT}</script>
<script nonce="{esc(req.nonce)}">{script}</script>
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
