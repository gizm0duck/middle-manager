"""A document in the Command Center: one whole page, with comments as annotations.

The page is shown in one frame exactly as the manager wrote it (its own stylesheet,
grids and tiles), with no sections, headings or forms added. The frame is
sandboxed without ``allow-scripts``: nothing in the document runs. Everything
interactive runs in the app page around it, which reaches into the same-origin
frame to listen for clicks and to mark what has been commented on:

- Clicking a part of the page (a paragraph, a list item, a table row, a tile, a
  heading), or selecting text, shows a small "Comment" button; it opens a box that
  posts the comment with the part's ``data-mm-anchor`` and a quote of the text.
- Each commented part is tinted and carries a numbered pin; a pin opens its thread
  with the manager's reply.
- "Comments" in the header opens a list of them all, collapsed by default; a
  comment whose part is not on this revision is listed as on an earlier version.

Comment text reaches the page escaped (the list) or as data that the script only
ever sets with ``textContent`` (the threads). A link in the document that opens a
new tab is opened by this page, since the frame may not open windows itself.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any
from urllib.parse import quote

from middle_manager import deck_page, markdown_render
from middle_manager.command_center import docs, wake
from middle_manager.command_center.web import esc, time_tag

#: Styles the app adds inside the frame: only how a part looks when it is pointed at,
#: picked, or commented on. None of them moves anything.
FRAME_CSS = """
[data-mm-anchor].mm-hover { outline: 1px dashed rgba(12, 102, 228, .55); outline-offset: 2px; }
[data-mm-anchor].mm-picked { outline: 2px solid #0c66e4; outline-offset: 2px; }
[data-mm-anchor].mm-marked { background-image:
  linear-gradient(rgba(245, 205, 71, .22), rgba(245, 205, 71, .22)); }
"""

CSS = """
.cc-dochead { display: flex; align-items: center; gap: var(--ads-space-100); flex-wrap: wrap;
  margin-bottom: var(--ads-space-150); }
.cc-dochead__title { font-weight: 650; margin-right: var(--ads-space-100); }
.cc-dochead__hint { color: var(--ads-color-text-subtlest); font-size: 12px; margin-left: auto; }
.cc-docwrap { position: relative; border: 1px solid var(--ads-border);
  border-radius: var(--ads-radius-large); }
.cc-annot-layer { position: absolute; inset: 0; pointer-events: none; }
.cc-pin { pointer-events: auto; position: absolute; min-width: 22px; height: 22px;
  padding: 0 6px; border-radius: 11px; border: 2px solid var(--ads-surface);
  background: var(--ads-bg-brand-bold); color: var(--ads-color-text-inverse);
  font: 700 11px/18px var(--ads-font-body); cursor: pointer; box-shadow: var(--ads-shadow-raised); }
.cc-pin--done { background: var(--ads-bg-success-bold); }
.cc-annot-add { position: absolute; z-index: 3; box-shadow: var(--ads-shadow-raised); }
.cc-annot-pop { position: absolute; z-index: 4; width: min(380px, 92%);
  background: var(--ads-surface-overlay); color: var(--ads-color-text);
  border-radius: var(--ads-radius-medium); box-shadow: var(--ads-shadow-overlay);
  padding: var(--ads-space-150); }
.cc-annot-pop > * + * { margin-top: var(--ads-space-100); }
.cc-annot-pop textarea { width: 100%; box-sizing: border-box; }
.cc-annot-quote { background: var(--ads-surface-sunken); border-radius: 2px;
  padding: 6px 10px; color: var(--ads-color-text-subtle); font-size: 13px;
  overflow-wrap: anywhere; margin: 0; }
.cc-annot-drawer { margin-bottom: var(--ads-space-200); border: 1px solid var(--ads-border);
  border-radius: var(--ads-radius-medium); padding: var(--ads-space-150);
  background: var(--ads-surface-raised); }
.cc-annot-drawer ol { list-style: none; margin: 0; padding: 0; }
.cc-annot-drawer li + li { margin-top: var(--ads-space-150); padding-top: var(--ads-space-150);
  border-top: 1px solid var(--ads-border); }
.cc-annot-item { display: flex; gap: var(--ads-space-100); align-items: flex-start; }
.cc-annot-item > div { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.cc-annot-item > div > * + * { margin-top: 4px; }
.cc-pin--static { position: static; flex: none; }
"""

SCRIPT = (
    "(function () {"
    + docs.FRAME_AUTOSIZE
    + r"""
  var wrap = document.querySelector('[data-annot]');
  if (!wrap) return;
  var frame = wrap.querySelector('iframe');
  var layer = wrap.querySelector('.cc-annot-layer');
  var add = wrap.querySelector('[data-annot-add]');
  var pop = wrap.querySelector('[data-annot-pop]');
  var url = wrap.dataset.url;
  var comments = [];
  try { comments = JSON.parse(wrap.dataset.comments || '[]'); } catch (e) {}
  var picked = null, hovered = null;

  function fdoc() { try { return frame.contentDocument; } catch (e) { return null; } }
  function anchorOf(node) {
    while (node && node.nodeType !== 1) node = node.parentNode;
    return node && node.closest ? node.closest('[data-mm-anchor]') : null;
  }
  function squash(s) { return (s || '').replace(/\s+/g, ' ').trim(); }
  function clip(s, n) { return s.length > n ? s.slice(0, n - 1).trim() + '…' : s; }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function find(anchor) {
    var d = fdoc();
    if (!d || !anchor) return null;
    return d.querySelector('[data-mm-anchor="' + anchor.replace(/[^A-Za-z0-9-]/g, '') + '"]');
  }
  function place(node, x, y) {
    var w = wrap.clientWidth;
    node.style.left = Math.max(4, Math.min(x, w - node.offsetWidth - 4)) + 'px';
    node.style.top = Math.max(4, y) + 'px';
  }
  function unpick() {
    if (picked && picked.el) picked.el.classList.remove('mm-picked');
    picked = null;
    add.hidden = true;
  }
  function close() { pop.hidden = true; pop.textContent = ''; unpick(); }

  function groups() {
    var out = {}, order = [];
    comments.forEach(function (c) {
      if (!c.anchor) return;
      if (!out[c.anchor]) { out[c.anchor] = []; order.push(c.anchor); }
      out[c.anchor].push(c);
    });
    return order.map(function (a) { return { anchor: a, items: out[a] }; });
  }
  function layout() {
    layer.textContent = '';
    groups().forEach(function (g) {
      var target = find(g.anchor);
      if (!target) return;
      target.classList.add('mm-marked');
      var r = target.getBoundingClientRect();
      if (!r.width && !r.height) return;
      var open = g.items.some(function (c) { return !c.resolved; });
      var pin = el('button', 'cc-pin' + (open ? '' : ' cc-pin--done'),
        String(g.items[0].n) + (g.items.length > 1 ? '+' : ''));
      pin.type = 'button';
      pin.setAttribute('aria-label', 'Comment ' + g.items[0].n + ': open the thread');
      pin.addEventListener('click', function (e) { e.stopPropagation(); thread(g.anchor); });
      layer.appendChild(pin);
      place(pin, r.right - 12, r.top - 10);
    });
  }

  function thread(anchor) {
    var target = find(anchor);
    var items = comments.filter(function (c) { return c.anchor === anchor; });
    if (!target || !items.length) return;
    unpick();
    pop.textContent = '';
    items.forEach(function (c) {
      var box = el('div');
      box.appendChild(el('blockquote', 'cc-annot-quote', c.quote));
      var who = el('div', 'ads-small');
      who.appendChild(el('strong', '', c.n + '. You'));
      who.appendChild(el('span', 'ads-subtlest', ' · ' + c.ago));
      box.appendChild(who);
      box.appendChild(el('div', '', c.body));
      if (c.resolved) {
        var reply = el('div', 'cc-comment__reply');
        reply.appendChild(el('strong', '', 'Manager: '));
        reply.appendChild(document.createTextNode(c.reply));
        box.appendChild(reply);
      } else {
        box.appendChild(el('div', 'ads-subtlest ads-small', 'Waiting on the manager'));
      }
      pop.appendChild(box);
    });
    var row = el('div', 'ads-row');
    var more = el('button', 'ads-btn ads-btn--sm', 'Add a comment here');
    more.type = 'button';
    more.addEventListener('click', function () {
      pick(target, items[0].quote);
      compose();
    });
    var shut = el('button', 'ads-btn ads-btn--subtle ads-btn--sm', 'Close');
    shut.type = 'button';
    shut.addEventListener('click', close);
    row.appendChild(more);
    row.appendChild(shut);
    pop.appendChild(row);
    pop.hidden = false;
    var r = target.getBoundingClientRect();
    place(pop, r.left, r.bottom + 8);
  }

  function pick(target, quote, at) {
    unpick();
    pop.hidden = true;
    picked = { el: target, anchor: target.getAttribute('data-mm-anchor'),
      quote: clip(squash(quote) || squash(target.textContent), 280) };
    target.classList.add('mm-picked');
    var r = at || target.getBoundingClientRect();
    add.hidden = false;
    place(add, r.right - add.offsetWidth, r.top - add.offsetHeight - 6);
  }

  function compose() {
    if (!picked) return;
    var mine = picked;
    add.hidden = true;
    pop.textContent = '';
    pop.appendChild(el('blockquote', 'cc-annot-quote', clip(mine.quote, 200)));
    var label = el('label', 'ads-label', 'Your comment');
    label.htmlFor = 'cc-annot-text';
    var text = el('textarea', 'ads-textarea');
    text.id = 'cc-annot-text';
    text.rows = 3;
    var status = el('p', 'ads-form__status');
    status.setAttribute('role', 'status');
    var row = el('div', 'ads-row');
    var send = el('button', 'ads-btn ads-btn--primary ads-btn--sm', 'Comment');
    send.type = 'button';
    var cancel = el('button', 'ads-btn ads-btn--subtle ads-btn--sm', 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', close);
    send.addEventListener('click', function () {
      var body = text.value.trim();
      if (!body) { status.textContent = 'Write a comment first.'; return; }
      send.disabled = true;
      mm.post(url, { anchor: mine.anchor, quote: mine.quote, body: body }).then(function (r) {
        if (!r.ok) {
          status.textContent = r.error || 'That did not go through.';
          send.disabled = false;
          return;
        }
        mm.flash('Comment sent. The manager will reply on it.');
        location.hash = 'comment-' + r.comment;
        location.reload();
      });
    });
    row.appendChild(send);
    row.appendChild(cancel);
    [label, text, row, status].forEach(function (n) { pop.appendChild(n); });
    pop.hidden = false;
    var r = mine.el.getBoundingClientRect();
    place(pop, r.left, r.bottom + 8);
    text.focus();
  }

  function reveal(target) {
    for (var p = target.parentElement; p; p = p.parentElement) {
      if (p.tagName === 'DETAILS') p.open = true;
    }
    size(frame);
    layout();
    var r = target.getBoundingClientRect();
    window.scrollTo({ top: wrap.getBoundingClientRect().top + window.scrollY + r.top - 96,
      behavior: 'smooth' });
  }
  function goto(id) {
    var c = comments.filter(function (x) { return String(x.id) === String(id); })[0];
    var target = c && find(c.anchor);
    if (!target) return;
    reveal(target);
    thread(c.anchor);
  }

  function attach() {
    var d = fdoc();
    if (!d || !d.body || d.__mmAnnot) return;
    d.__mmAnnot = true;
    var st = d.createElement('style');
    st.textContent = wrap.dataset.frameCss || '';
    d.head.appendChild(st);
    d.addEventListener('mouseover', function (e) {
      var a = anchorOf(e.target);
      if (a === hovered) return;
      if (hovered) hovered.classList.remove('mm-hover');
      hovered = a;
      if (a) a.classList.add('mm-hover');
    });
    d.addEventListener('mouseleave', function () {
      if (hovered) hovered.classList.remove('mm-hover');
      hovered = null;
    });
    d.addEventListener('click', function (e) {
      var link = e.target.closest && e.target.closest('a[href]');
      if (link) {
        var href = link.href || '';
        if ((link.target || '').toLowerCase() === '_blank' && /^https:/i.test(href)) {
          e.preventDefault();
          window.open(href, '_blank', 'noopener,noreferrer');
        }
        return;
      }
      var sel = d.getSelection();
      if (sel && !sel.isCollapsed && squash(sel.toString())) return;
      if (e.target.closest && e.target.closest('summary')) return;
      var a = anchorOf(e.target);
      if (!a) { close(); return; }
      pick(a, '');
    });
    d.addEventListener('mouseup', function () {
      setTimeout(function () {
        var sel = d.getSelection();
        if (!sel || sel.isCollapsed || !sel.rangeCount) return;
        var said = squash(sel.toString());
        if (!said) return;
        var range = sel.getRangeAt(0);
        var a = anchorOf(range.commonAncestorContainer);
        if (a) pick(a, said, range.getBoundingClientRect());
      }, 0);
    });
    d.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
    d.addEventListener('toggle', function () { setTimeout(layout, 0); }, true);
    layout();
  }

  add.addEventListener('click', compose);
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
  frame.addEventListener('load', function () { attach(); layout(); openHash(); });
  if (window.ResizeObserver) new ResizeObserver(function () { layout(); }).observe(frame);
  window.addEventListener('resize', layout);

  var toggle = document.querySelector('[data-annot-toggle]');
  var drawer = document.querySelector('[data-annot-drawer]');
  if (toggle && drawer) {
    toggle.addEventListener('click', function () {
      drawer.hidden = !drawer.hidden;
      toggle.setAttribute('aria-expanded', drawer.hidden ? 'false' : 'true');
    });
    Array.prototype.forEach.call(drawer.querySelectorAll('[data-goto]'), function (b) {
      b.addEventListener('click', function () { goto(b.dataset.goto); });
    });
  }
  function openHash() {
    var m = /^#comment-(\d+)$/.exec(location.hash);
    if (m) goto(m[1]);
  }
  attach();
})();
"""
)


def _frame(body: str, styles: str, *, markdown: bool = False) -> str:
    """The whole page in one frame that runs no scripts.

    A page with its own stylesheet gets that, after the installation's own colors (which
    a page picks up only where it names them); a fragment or a Markdown document gets the
    house stylesheet.
    """
    house = (
        f"<style>{deck_page.stylesheet()}\nbody{{margin:0;padding:var(--ads-space-300)}}</style>"
        if not styles
        else f"<style>{deck_page.local_css()}</style>"
    )
    # A Markdown document is laid out as a section body: room between its blocks.
    prose = ' class="cc-section-body"' if markdown and not styles else ""
    if prose:
        house += f"<style>{markdown_render.CSS}</style>"
    own = f"<style>{styles}</style>" if styles else ""
    doc = (
        '<!doctype html><html><head><meta charset="utf-8"><base target="_top">'
        f"{house}{own}</head><body{prose}>{body}</body></html>"
    )
    return (
        '<iframe class="cc-doc-frame" sandbox="allow-same-origin '
        'allow-top-navigation-by-user-activation" title="Document" '
        f'srcdoc="{esc(doc)}" data-autosize></iframe>'
    )


def comment_data(rows: list[sqlite3.Row], anchors: dict[str, str], now: datetime) -> list[dict]:
    """Each comment as the page's script sees it, numbered, placed on the current page."""
    out = []
    for n, c in enumerate(rows, 1):
        placed = docs.place(c, anchors)
        created = wake.parse_time(c["created_at"])
        out.append(
            {
                "id": c["id"],
                "n": n,
                "anchor": placed,
                "quote": c["quote"] or c["section"],
                "body": c["body"],
                "ago": wake.ago((now - created).total_seconds()) if created else "",
                "resolved": bool(c["resolved_at"]),
                "reply": c["resolution"] or "",
                "earlier": placed is None,
            }
        )
    return out


def _drawer(items: list[dict[str, Any]], rows: list[sqlite3.Row], now: datetime) -> str:
    if not items:
        return (
            '<aside class="cc-annot-drawer" data-annot-drawer hidden>'
            '<p class="ads-subtlest">No comments yet. Click any part of the page, or select '
            "some text, to comment on it.</p></aside>"
        )
    lis = []
    for item, row in zip(items, rows, strict=True):
        state = (
            f'<div class="cc-comment__reply"><strong>Manager:</strong> {esc(item["reply"])} '
            f'<span class="ads-subtlest ads-small">{time_tag(row["resolved_at"], now)}</span></div>'
            if item["resolved"]
            else '<div class="ads-subtlest ads-small">Waiting on the manager</div>'
        )
        earlier = (
            ' <span class="ads-lozenge ads-lozenge--moved">On an earlier version</span>'
            if item["earlier"]
            else ""
        )
        pin = (
            f'<span class="cc-pin cc-pin--static{"" if not item["resolved"] else " cc-pin--done"}">'
            f"{item['n']}</span>"
        )
        quote_html = f'<blockquote class="cc-annot-quote">{esc(item["quote"])}</blockquote>'
        if not item["earlier"]:
            quote_html = (
                f'<button type="button" class="ads-btn ads-btn--link" data-goto="{item["id"]}" '
                f'title="Show it on the page">{quote_html}</button>'
            )
        lis.append(
            f'<li id="comment-{item["id"]}"><div class="cc-annot-item">{pin}<div>'
            f"{quote_html}<div><strong>You</strong> "
            f'<span class="ads-subtlest ads-small">{time_tag(row["created_at"], now)}</span>'
            f"{earlier}</div><div>{esc(item['body'])}</div>{state}</div></div></li>"
        )
    return (
        f'<aside class="cc-annot-drawer" data-annot-drawer hidden><ol>{"".join(lis)}</ol></aside>'
    )


def document_body(
    conn: sqlite3.Connection, row: sqlite3.Row, *, area: str, area_title: str, now: datetime
) -> str:
    """The body of a document's page: a one-line header, the comment list, the page."""
    key = row["key"]
    body, anchors = docs.page_of(row)
    rows = docs.comments(conn, key)
    items = comment_data(rows, anchors, now)
    open_count = sum(1 for c in items if not c["resolved"])
    count = (
        f'<span class="cc-badge" aria-label="{open_count} open">{open_count}</span>'
        if open_count
        else ""
    )
    changed = (
        '<span class="ads-lozenge ads-lozenge--moved">Changed since you last looked</span>'
        if docs.changed_since_viewed(row)
        else ""
    )
    data = esc(json.dumps(items))
    return f"""
<h1 class="cc-sr">{esc(row["title"])}</h1>
<div class="cc-dochead">
<nav class="ads-breadcrumbs"><a href="/{area}">{esc(area_title)}</a></nav>
<span class="cc-dochead__title">{esc(row["title"])}</span>
<span class="ads-lozenge">revision {int(row["revision"])}</span>
<span class="ads-lozenge">updated {time_tag(row["updated_at"], now)}</span>{changed}
<button type="button" class="ads-btn ads-btn--subtle ads-btn--sm" data-annot-toggle
  aria-expanded="false">Comments ({len(items)}) {count}</button>
<span class="cc-dochead__hint">Click any part, or select text, to comment.</span>
</div>
{_drawer(items, rows, now)}
<div class="cc-docwrap" data-annot data-url="/api/{area}/{quote(key)}/comment"
  data-comments="{data}" data-frame-css="{esc(FRAME_CSS)}">
{_frame(body, docs.styles_of(row), markdown=row["format"] == "markdown")}
<div class="cc-annot-layer"></div>
<button type="button" class="ads-btn ads-btn--primary ads-btn--sm cc-annot-add"
  data-annot-add hidden>Comment</button>
<div class="cc-annot-pop" data-annot-pop role="dialog" aria-label="Comment" hidden></div>
</div>"""
