"""The page's columns: an optional sidebar on each side of the page itself.

A page passes :func:`middle_manager.command_center.web.page` a ``left`` and/or a
``right`` :class:`Side`. Each is a plain ``<aside>``, so without JavaScript it is
simply shown. The script then adds two controls to it:

- a grip on the inner edge: drag it, use the arrow keys (Home and End for the
  limits), or double-click it to go back to the default width;
- a button that collapses the sidebar to a thin strip, and opens it again.

Widths and whether a side is collapsed are kept in the browser (``localStorage``,
``mm-side:left``, ``mm-side:right`` and ``mm-side:slim``), so they hold from page to page. Nothing
about them reaches the server.

On a narrow screen there are no columns: a sidebar is shown in the page's flow, or,
when it is an ``overlay`` (the details of whatever was picked), it covers the page
while it is open. ``mm.side.open(name)`` and ``mm.side.close(name)`` do that, and
opening a collapsed side on a wide screen expands it.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

esc = html.escape

#: Each side's default, smallest and largest width, in pixels. ``slim`` is a right side
#: that only holds a short list; its width is kept apart from the wide one's.
WIDTHS = {"left": (288, 220, 520), "right": (460, 320, 860), "slim": (280, 200, 520)}

#: The app's own sidebar of sections (see ``web.py``) sits beside every page: this wide,
#: or this narrow (icons only) in a window of at most :data:`RAIL_AT` pixels.
NAV_WIDTH = 212
RAIL_WIDTH = 60
#: The icons-only sidebar in a desktop shell, wide enough for the window's controls.
RAIL_DESKTOP_WIDTH = 84
#: The room a page needs before its sidebars sit beside it as columns.
PAGE_COLUMNS = 820
#: The window widths where the layout changes, so that the page always has the room it
#: had before the sections moved into a sidebar: the sidebar becomes icons where the page
#: would lose its columns, and the page's columns stack only when even the icons leave
#: too little room. A page with both sides drops the right one under the page at
#: :data:`BOTH_AT`.
RAIL_AT = PAGE_COLUMNS + NAV_WIDTH


def window_at(room: int) -> int:
    """The window width at which the room beside the app's sidebar is ``room`` pixels.

    A page's own breakpoints are about the room it has, which the window gave it whole
    before the sections moved into a sidebar: above :data:`RAIL_AT` the sidebar takes
    :data:`NAV_WIDTH`, at or below it the icons take :data:`RAIL_WIDTH`.
    """
    return room + (NAV_WIDTH if room + NAV_WIDTH > RAIL_AT else RAIL_WIDTH)


def rooms(css: str) -> str:
    """``css`` with each ``room(N)`` written as the window width :func:`window_at` gives.

    A page writes ``@media (max-width: room(1100))`` for "when I have 1100px or less".
    """
    return re.sub(r"room\((\d+)\)", lambda m: f"{window_at(int(m.group(1)))}px", css)


STACK_AT = window_at(PAGE_COLUMNS)
BOTH_AT = window_at(1000)
#: The height of the title bar a desktop shell shows (``data-shell="desktop"``).
TITLEBAR_HEIGHT = 52


@dataclass(frozen=True)
class Side:
    """One sidebar: what it is called, and what is in it (safe HTML)."""

    label: str
    body: str
    #: Covers the page on a narrow screen instead of following it.
    overlay: bool = False
    #: A short list: narrower than a right side that holds details.
    slim: bool = False


def rail(heading: str, items: Iterable[tuple[str, str, str, bool]], note: str = "") -> str:
    """A left sidebar's list: ``(href, title, what to know about it, is this the page)``.

    Titles and notes are escaped here, so a caller passes plain text.
    """
    rows = "".join(
        f'<li><a href="{esc(href)}"{" aria-current=page" if current else ""}>'
        f"<strong>{esc(title)}</strong>"
        f"{f'<span>{esc(fact)}</span>' if fact else ''}</a></li>"
        for href, title, fact, current in items
    )
    listing = f'<ul class="cc-rail">{rows}</ul>' if rows else ""
    said = f'<p class="cc-rail__note">{esc(note)}</p>' if note else ""
    return f"<h2>{esc(heading)}</h2>{listing}{said}"


def _side_html(name: str, side: Side) -> str:
    overlay = " data-overlay" if side.overlay else ""
    size = "slim" if side.slim else name
    return (
        f'<aside class="cc-side cc-side--{name}" data-side="{name}" data-size="{size}"{overlay} '
        f'aria-label="{esc(side.label)}"><div class="cc-side__body" '
        f'id="cc-side-{name}">{side.body}</div></aside>'
    )


def shell_html(main: str, *, left: Side | None, right: Side | None) -> str:
    """The page body between its sidebars, or on its own when it has none."""
    page = f'<main class="ads-page" id="cc-main" tabindex="-1">\n{main}\n</main>'
    if left is None and right is None:
        return page
    names = "".join(
        f" cc-shell--{name}" for name, side in (("left", left), ("right", right)) if side
    )
    return (
        f'<div class="cc-shell{names}">'
        f"{_side_html('left', left) if left else ''}{page}"
        f"{_side_html('right', right) if right else ''}</div>"
    )


SHELL_CSS = """
.cc-shell { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; }
.cc-shell--left { grid-template-columns: var(--cc-left, 288px) minmax(0, 1fr); }
.cc-shell--right { grid-template-columns: minmax(0, 1fr) var(--cc-right, 460px); }
.cc-shell--left.cc-shell--right {
  grid-template-columns: var(--cc-left, 288px) minmax(0, 1fr) var(--cc-right, 460px); }
.cc-side { position: sticky; top: var(--cc-bar-h); height: calc(100vh - var(--cc-bar-h));
  box-sizing: border-box; min-width: 0; background: var(--ads-surface); }
.cc-side--left { border-right: 1px solid var(--ads-border); }
.cc-side--right { border-left: 1px solid var(--ads-border);
  background: var(--ads-surface-raised); }
.cc-side__body { box-sizing: border-box; height: 100%; overflow-y: auto;
  overscroll-behavior: contain; padding: 28px 32px 48px; }
.cc-side--left .cc-side__body { padding: 28px 0 48px; }
.cc-side h2 { font-size: 15px; line-height: 20px; margin: 24px 0 6px; }
.cc-side h2:first-child { margin-top: 0; padding-right: 40px; }
.cc-side--left h2 { padding-left: 32px; }
.cc-side__grip { position: absolute; top: 0; bottom: 0; width: 9px; z-index: 3;
  cursor: col-resize; touch-action: none; }
.cc-side--left .cc-side__grip { right: -5px; }
.cc-side--right .cc-side__grip { left: -5px; }
.cc-side__grip::after { content: ""; position: absolute; inset: 0 3px;
  transition: background .15s; }
.cc-side__grip:hover::after, .cc-side__grip:focus-visible::after,
.cc-resizing .cc-side__grip:active::after { background: var(--ads-border-focused); }
.cc-side__grip:focus-visible { outline: none; }
.cc-side__toggle { position: absolute; top: 22px; right: 10px; z-index: 4; width: 32px;
  height: 32px; padding: 0; border: 0; background: none; color: var(--ads-color-text-subtle);
  display: grid; place-items: center; cursor: pointer; border-radius: 2px; }
.cc-side__toggle:hover { color: var(--ads-color-text); background: var(--ads-surface-hovered); }
.cc-side__toggle:focus-visible { outline: 2px solid var(--ads-border-focused);
  outline-offset: 2px; }
.cc-side__toggle svg { width: 16px; height: 16px; fill: none; stroke: currentColor;
  stroke-width: 1.3; }
.cc-side__back { display: none; }
.cc-side--collapsed > .cc-side__body, .cc-side--collapsed > .cc-side__grip { display: none; }
.cc-side--collapsed > .cc-side__toggle { right: 7px; }
.cc-resizing, .cc-resizing * { cursor: col-resize !important; user-select: none !important; }
.cc-rail { list-style: none; margin: 0 0 20px; padding: 0; }
.cc-rail > li { margin: 0; border-top: 1px solid var(--ads-border); }
.cc-rail > li:last-child { border-bottom: 1px solid var(--ads-border); }
.cc-rail a { display: block; padding: 12px 24px 12px 32px; color: inherit;
  text-decoration: none; overflow-wrap: anywhere; }
.cc-rail a:hover strong { text-decoration: underline; text-underline-offset: 3px; }
.cc-rail a[aria-current] { background: var(--ads-bg-selected); }
.cc-rail strong { display: block; font-weight: 500; line-height: 1.4; }
.cc-rail span { color: var(--ads-color-text-subtle); font-size: 13px; }
.cc-toc { list-style: none; margin: 0; padding: 0; }
.cc-toc a { display: inline-block; padding: 7px 0; color: var(--ads-color-text-subtle);
  text-decoration: none; }
.cc-toc a:hover { color: var(--ads-color-text); text-decoration: underline;
  text-underline-offset: 3px; }
.cc-toc span { color: var(--mm-warn); font-size: 13px; }
.cc-rail__note { color: var(--ads-color-text-subtle); padding: 0 24px 0 32px; margin: 0; }
@media (max-width: __BOTH_AT__px) {
  .cc-shell--left.cc-shell--right { grid-template-columns: var(--cc-left, 260px) minmax(0, 1fr); }
  .cc-shell--left.cc-shell--right > .cc-side--right:not([data-overlay]) { grid-column: 2;
    position: static; height: auto; border-left: 0; border-top: 1px solid var(--ads-border); }
}
@media (max-width: __STACK_AT__px) {
  .cc-shell, .cc-shell--left, .cc-shell--right, .cc-shell--left.cc-shell--right {
    grid-template-columns: minmax(0, 1fr); }
  .cc-shell > .cc-side { grid-column: 1; position: static; height: auto; border: 0;
    border-top: 1px solid var(--ads-border); }
  .cc-shell > .cc-side--left { order: 2; }
  .cc-shell > .cc-side--right { order: 3; }
  .cc-side__grip, .cc-side__toggle { display: none !important; }
  .cc-side--collapsed > .cc-side__body { display: block; }
  .cc-side__body, .cc-side--left .cc-side__body { height: auto; padding-top: 20px;
    padding-bottom: 20px; }
  .cc-side--right .cc-side__body { padding-left: 16px; padding-right: 16px; }
  .cc-side--left h2, .cc-rail a, .cc-rail__note { padding-left: 16px; }
  .cc-shell > .cc-side[data-overlay] { display: none; }
  .cc-shell > .cc-side[data-overlay].cc-side--open { display: block; position: fixed; inset: 0;
    z-index: 20; overflow-y: auto; }
  .cc-side[data-overlay] .cc-side__back { display: inline-flex; align-items: center;
    min-height: 44px; border: 0; background: none; padding: 0 16px; font: inherit; cursor: pointer;
    color: var(--ads-color-text-subtle); }
  .cc-side[data-overlay] .cc-side__body { padding-top: 8px; }
}
@media (prefers-reduced-motion: reduce) { .cc-side__grip::after { transition: none; } }
""".replace("__BOTH_AT__", str(BOTH_AT)).replace("__STACK_AT__", str(STACK_AT))

#: The part with no page in it, so it can be run on its own.
CORE_JS = r"""
var mmSideCore = (function () {
  var LIMITS = __LIMITS__;
  /** The width to use: the saved one, kept between the limits and off most of the screen. */
  function width(size, saved, screen) {
    var l = LIMITS[size], share = size === 'right' ? 0.6 : 0.36;
    var most = Math.min(l[2], Math.round(screen * share));
    var w = Number(saved) > 0 ? Number(saved) : l[0];
    return Math.round(Math.max(l[1], Math.min(Math.max(l[1], most), w)));
  }
  /** A pointer that moved ``dx`` to the right, or an arrow key, as a new width. */
  function moved(name, start, dx) { return start + (name === 'left' ? dx : -dx); }
  function read(storage, name) {
    try { return JSON.parse(storage.getItem('mm-side:' + name) || '{}') || {}; }
    catch (e) { return {}; }
  }
  function write(storage, name, value) {
    try { storage.setItem('mm-side:' + name, JSON.stringify(value)); } catch (e) {}
  }
  return { LIMITS: LIMITS, width: width, moved: moved, read: read, write: write };
})();
if (typeof module !== 'undefined') module.exports = mmSideCore;
""".replace("__LIMITS__", json.dumps(WIDTHS))

SHELL_SCRIPT = (
    CORE_JS
    + r"""
(function () {
  var core = mmSideCore, root = document.documentElement, sides = {};
  function narrow() { return window.matchMedia('(max-width: __STACK_AT__px)').matches; }
  /** The room beside the app's sidebar, which a side's width is a share of. */
  function room() {
    var c = document.querySelector('.cc-content');
    return c ? c.clientWidth : window.innerWidth;
  }
  function paint(name) {
    var s = sides[name], saved = core.read(localStorage, s.size);
    var w = core.width(s.size, saved.width, room());
    root.style.setProperty('--cc-' + name, (saved.collapsed ? 48 : w) + 'px');
    s.el.classList.toggle('cc-side--collapsed', !!saved.collapsed);
    s.toggle.setAttribute('aria-expanded', String(!saved.collapsed));
    var label = (saved.collapsed ? 'Open the ' : 'Collapse the ') + name + ' sidebar';
    s.toggle.setAttribute('aria-label', label);
    s.toggle.title = label;
    s.grip.setAttribute('aria-valuenow', String(w));
    return w;
  }
  function set(name, change) {
    var size = sides[name].size;
    core.write(localStorage, size, Object.assign(core.read(localStorage, size), change));
    paint(name);
    window.dispatchEvent(new Event('resize'));
  }
  Array.prototype.forEach.call(document.querySelectorAll('.cc-side'), function (el) {
    var name = el.dataset.side, size = el.dataset.size, limits = core.LIMITS[size];
    var grip = document.createElement('div'), toggle = document.createElement('button');
    grip.className = 'cc-side__grip';
    grip.tabIndex = 0;
    grip.setAttribute('role', 'separator');
    grip.setAttribute('aria-orientation', 'vertical');
    grip.setAttribute('aria-label', 'Resize the ' + name + ' sidebar');
    grip.setAttribute('aria-controls', 'cc-side-' + name);
    grip.setAttribute('aria-valuemin', String(limits[1]));
    grip.setAttribute('aria-valuemax', String(limits[2]));
    toggle.type = 'button';
    toggle.className = 'cc-side__toggle';
    toggle.setAttribute('aria-controls', 'cc-side-' + name);
    var NS = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(NS, 'svg'), path = document.createElementNS(NS, 'path');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('aria-hidden', 'true');
    path.setAttribute('d', 'M1.5 2.5h13v11h-13zM' + (name === 'left' ? 5.5 : 10.5) + ' 2.5v11');
    svg.appendChild(path);
    toggle.appendChild(svg);
    el.insertBefore(toggle, el.firstChild);
    el.insertBefore(grip, el.firstChild);
    sides[name] = { el: el, grip: grip, toggle: toggle, size: size };
    toggle.addEventListener('click', function () {
      set(name, { collapsed: !core.read(localStorage, size).collapsed });
    });
    grip.addEventListener('dblclick', function () { set(name, { width: limits[0] }); });
    grip.addEventListener('keydown', function (e) {
      var dx = { ArrowLeft: -24, ArrowRight: 24 }[e.key], now = paint(name), to = null;
      if (dx) to = core.moved(name, now, dx);
      else if (e.key === 'Home') to = limits[1];
      else if (e.key === 'End') to = limits[2];
      if (to === null) return;
      e.preventDefault();
      set(name, { width: Math.max(limits[1], Math.min(limits[2], to)) });
    });
    grip.addEventListener('pointerdown', function (e) {
      e.preventDefault();
      var x = e.clientX, start = paint(name);
      try { grip.setPointerCapture(e.pointerId); } catch (err) {}
      document.body.classList.add('cc-resizing');
      function move(ev) { set(name, { width: core.moved(name, start, ev.clientX - x) }); }
      function done() {
        grip.removeEventListener('pointermove', move);
        document.body.classList.remove('cc-resizing');
        set(name, { width: core.width(size, core.read(localStorage, size).width, room()) });
      }
      grip.addEventListener('pointermove', move);
      grip.addEventListener('pointerup', done, { once: true });
      grip.addEventListener('pointercancel', done, { once: true });
    });
    if (el.hasAttribute('data-overlay')) {
      var back = document.createElement('button');
      back.type = 'button';
      back.className = 'cc-side__back';
      back.textContent = 'Back';
      back.addEventListener('click', function () { mm.side.close(name); });
      el.insertBefore(back, el.querySelector('.cc-side__body'));
    }
    paint(name);
  });
  var opener = null;
  mm.side = {
    /** Show a side: expand it, or, on a narrow screen, put it over the page. */
    open: function (name) {
      var s = sides[name];
      if (!s) return;
      if (core.read(localStorage, s.size).collapsed && !narrow()) set(name, { collapsed: false });
      if (narrow() && s.el.hasAttribute('data-overlay')) {
        opener = document.activeElement;
        s.el.classList.add('cc-side--open');
        s.el.querySelector('.cc-side__back').focus();
      }
    },
    close: function (name) {
      var s = sides[name];
      if (!s || !s.el.classList.contains('cc-side--open')) return;
      s.el.classList.remove('cc-side--open');
      if (opener && document.contains(opener)) opener.focus();
    }
  };
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') Object.keys(sides).forEach(function (n) { mm.side.close(n); });
  });
  var timer = null;
  window.addEventListener('resize', function () {
    clearTimeout(timer);
    timer = setTimeout(function () { Object.keys(sides).forEach(paint); }, 60);
  });
})();""".replace("__STACK_AT__", str(STACK_AT))
)
