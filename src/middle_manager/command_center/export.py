"""Standalone HTML copies of a proposal, a document or a map, to share outside the app.

``mm doc export KEY`` (a proposal or a document) and ``mm map export KEY`` write one
file that opens from disk with no server and no network: the house stylesheet (and the
installation's override) inlined, the content, and nothing of the app around it: no
title bar, nav, badges, notification poller, token, forms or comment boxes.

A proposal is its sections, each a card with its heading. A document is its one
page in one frame, as it was written: none of the app's annotation UI (no markers,
pins or comment boxes), and the anchors mm stamped on it are taken out.

What changes on the way out:

- A link to a map that exists (``/maps/K``) becomes a link to a read-only copy of
  that map, embedded after the section that first mentions it: the interactive
  explorer without its comment box, or, with ``maps=False``, a plain table of its
  pieces.
- A link to a deck card (``/#card=K``) points at that decision, listed as static
  text at the end: the question, the options with the recommended one marked, and
  the answer if there is one. So are the decisions of every embedded map.
- Any other link into the app becomes plain text with "(in Middle Manager)", since
  it cannot work outside it. ``https://`` links stay and open in a new tab; other
  schemes become plain text.
- Comments and the manager's replies are left out unless ``comments=True``:
  they are often internal.

Safety: everything from state is escaped. A manager-authored HTML section is shown
in a ``srcdoc`` frame sandboxed without ``allow-scripts``, as the app shows it, so
none of its markup can run; an embedded map is a frame with scripts but without
``allow-same-origin``, so its script cannot reach the page around it. The page's
Content-Security-Policy (inherited by every frame) allows inline styles and scripts
only, and nothing from the network: an image or stylesheet a section points at
outside the file is not fetched.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from middle_manager import deck_page, markdown_render
from middle_manager.command_center import docs, maps, wake
from middle_manager.command_center.maps_page import (
    _MAP_SCRIPT,
    MAP_CSS,
    _link,
    explore_html,
    map_data,
)
from middle_manager.paths import mm_home

esc = html.escape

#: No network for the page or any frame in it; inline styles and scripts only.
CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "img-src data:; font-src data:; frame-src 'self' data:; base-uri 'none'; "
    "form-action 'none'"
)

#: The few Command Center rules an exported section uses (the rest is app chrome).
EXPORT_CSS = """
[hidden] { display: none !important; }
body { margin: 0; }
.cc-list { list-style: none; margin: 0; padding: 0; }
.cc-list > li + li { border-top: 1px solid var(--ads-border); }
.cc-section-body { overflow-wrap: anywhere; }
.cc-section-body > * + * { margin-top: var(--ads-space-100); }
.cc-comment { background: var(--ads-surface-sunken); border-radius: var(--ads-radius-medium);
  padding: var(--ads-space-100) var(--ads-space-150); overflow-wrap: anywhere; }
.cc-comment__reply { margin-top: var(--ads-space-100); padding-left: var(--ads-space-150);
  border-left: 3px solid var(--ads-border-success); }
.ex-meta { color: var(--ads-color-text-subtle); font-size: 12px; margin: 0; }
.ex-frame { width: 100%; border: 0; min-height: 80px; display: block; }
.ex-map { margin: var(--ads-space-200) 0 0; min-width: 0; }
.ex-map > figcaption { font-weight: 600; margin-bottom: var(--ads-space-100); }
.ex-map-frame { width: 100%; border: 1px solid var(--ads-border);
  border-radius: var(--ads-radius-medium); min-height: 360px; display: block; }
.ex-inapp { color: var(--ads-color-text-subtle); }
.ex-comments { margin-top: var(--ads-space-200); }
.ex-comments h3 { font-size: 14px; margin: 0 0 var(--ads-space-100); }
.ex-options { margin: var(--ads-space-100) 0 0; padding-left: var(--ads-space-300); }
.ex-options li + li { margin-top: var(--ads-space-075, 6px); }
.ex-answer { font-weight: 600; }
.ex-table { overflow-wrap: break-word; }
.ex-table td, .ex-table th { vertical-align: top; }
main.ads-page:has(.mp-stage), main.ads-page:has(.ex-map-frame) { max-width: 1400px; }
"""

#: Sizes each frame to its content: HTML sections are read directly (same origin, no
#: scripts in them); a map frame reports its own height, since it has no access here.
_PAGE_SCRIPT = (
    "(function () {"
    + docs.FRAME_AUTOSIZE
    + r"""
  var mapFrames = Array.prototype.slice.call(document.querySelectorAll('iframe[data-map-frame]'));
  window.addEventListener('message', function (e) {
    var h = e.data && e.data.mmExportHeight;
    if (typeof h !== 'number' || !isFinite(h)) return;
    mapFrames.forEach(function (f) {
      if (f.contentWindow === e.source) {
        f.style.height = Math.max(240, Math.min(Math.ceil(h) + 2, 6000)) + 'px';
      }
    });
  });
})();
"""
)

#: Inside a map frame: tell the page how tall the map is whenever that changes.
_REPORT_HEIGHT = r"""
(function () {
  function report() {
    var h = document.documentElement.getBoundingClientRect().height;
    parent.postMessage({ mmExportHeight: h }, '*');
  }
  if (window.ResizeObserver) new ResizeObserver(report).observe(document.documentElement);
  window.addEventListener('load', report);
  report();
})();
"""

_ANCHOR = re.compile(
    r"<a\b([^>]*?)\bhref\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))([^>]*)>(.*?)</a\s*>",
    re.I | re.S,
)
_MAP_PATH = re.compile(r"^/maps/([A-Za-z0-9][A-Za-z0-9._-]{0,63})/?(?:[?#].*)?$")
_CARD_PATH = re.compile(r"^/?(?:\?[^#]*)?#card=([^&\s]+)")
_TAGS = re.compile(r"<[^>]+>")
#: The legend's "changed since you last looked" means nothing to someone else.
_CHANGED_LEGEND = re.compile(r"<span><svg[^>]*>(?:(?!</span>).)*mp-mark-changed.*?</span>", re.S)
IN_APP = ' <span class="ads-subtlest">(in Middle Manager)</span>'


def default_path(key: str, *, kind: str = "doc") -> Path:
    """``<MM_HOME>/exports/<key>.html`` for a proposal, ``exports/maps/<key>.html`` for a map."""
    base = mm_home() / "exports"
    return base / "maps" / f"{key}.html" if kind == "map" else base / f"{key}.html"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _stamp(value: str | None) -> str:
    at = wake.parse_time(value)
    return at.strftime("%Y-%m-%d %H:%M UTC") if at else "unknown time"


def _document(title: str, body: str, *, css: str = "", script: str = "") -> str:
    scripts = f"<script>{script}</script>" if script else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{esc(CSP)}">
<meta name="referrer" content="no-referrer">
<title>{esc(title)}</title>
<style>
{deck_page.stylesheet()}
{EXPORT_CSS}
{markdown_render.CSS}
{css}
</style>
</head>
<body>
<main class="ads-page">
{body}
</main>
{scripts}
</body>
</html>
"""


def _exported_line(now: datetime) -> str:
    return f"Exported from Middle Manager on {now.strftime('%Y-%m-%d')}"


# --------------------------------------------------------------------------- links


@dataclass
class _Links:
    """What the links in the exported content can point at, and what they did point at."""

    conn: sqlite3.Connection
    maps_mode: str  # "embed" or "table"
    maps_seen: list[str] = field(default_factory=list)
    cards_seen: list[str] = field(default_factory=list)
    _map_rows: dict[str, sqlite3.Row | None] = field(default_factory=dict)
    _card_rows: dict[str, sqlite3.Row | None] = field(default_factory=dict)

    def map_row(self, key: str) -> sqlite3.Row | None:
        if key not in self._map_rows:
            try:
                self._map_rows[key] = maps.get(self.conn, key)
            except maps.MapError:
                self._map_rows[key] = None
        return self._map_rows[key]

    def card_row(self, key: str) -> sqlite3.Row | None:
        if key not in self._card_rows:
            self._card_rows[key] = self.conn.execute(
                "SELECT * FROM cards WHERE key = ?", (key,)
            ).fetchone()
        return self._card_rows[key]

    def note_card(self, key: str) -> None:
        if key not in self.cards_seen:
            self.cards_seen.append(key)

    def rewrite(self, url: str, label_html: str, *, framed: bool) -> str:
        """One link, as the export shows it. ``label_html`` is already safe HTML."""
        url = url.strip()
        if url.startswith("#"):
            return f'<a href="{esc(url)}">{label_html}</a>'
        if url.startswith("https://"):
            return (
                f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{label_html}</a>'
            )
        found = _MAP_PATH.match(url)
        if found and self.map_row(found.group(1)) is not None:
            key = found.group(1)
            if key not in self.maps_seen:
                self.maps_seen.append(key)
            if framed:
                return f'{label_html} <span class="ads-subtlest">(map below)</span>'
            return f'<a href="#map-{esc(key)}">{label_html}</a>'
        card = _CARD_PATH.match(url)
        if card and self.card_row(unquote(card.group(1))) is not None:
            key = unquote(card.group(1))
            self.note_card(key)
            if framed:
                return f'{label_html} <span class="ads-subtlest">(listed under Decisions)</span>'
            return f'<a href="#card-{esc(_anchor(key))}">{label_html}</a>'
        if url.startswith("/"):
            return f'<span class="ex-inapp">{label_html}{IN_APP}</span>'
        return label_html

    def markdown(self, text: str) -> str:
        """A Markdown section: escaped by mm, with its links rewritten."""
        return markdown_render.render(
            text, link=lambda url, label: self.rewrite(url, label, framed=False)
        )

    def anchors(self, fragment: str, *, framed: bool) -> str:
        """Every ``<a href>`` in trusted HTML (the manager's, or mm's own), rewritten."""

        def one(m: re.Match[str]) -> str:
            url = m.group(2) if m.group(2) is not None else m.group(3) or m.group(4) or ""
            return self.rewrite(html.unescape(url), m.group(6), framed=framed)

        return _ANCHOR.sub(one, fragment)


def _anchor(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", key)


# --------------------------------------------------------------------------- pieces


def _html_frame(body: str, styles: str = "") -> str:
    """Manager-authored HTML in a frame that runs no scripts and cannot touch this page.

    ``styles`` is the source page's own CSS, for a document written as a full page.
    """
    own = f"<style>{styles}</style>" if styles else ""
    doc = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<style>{deck_page.stylesheet()}\n{EXPORT_CSS}\n"
        "body{margin:0;background:transparent}\nbody>.cc-section-body{display:flow-root}</style>"
        f'{own}</head><body><div class="cc-section-body">{body}</div></body></html>'
    )
    return (
        '<iframe class="ex-frame" sandbox="allow-same-origin allow-popups '
        'allow-popups-to-escape-sandbox" title="Section content" '
        f'srcdoc="{esc(doc)}" data-autosize></iframe>'
    )


def _map_parts(
    conn: sqlite3.Connection, row: sqlite3.Row, links: _Links
) -> tuple[dict[str, Any], str]:
    """A map's read-only body (summary, explorer, what's unverified, sources)."""
    spec = maps.spec_of(row)
    cards = maps.decision_cards(conn, row)
    for node_id in cards:
        links.note_card(maps.card_key(row["key"], node_id))
    data = map_data(spec, cards=cards, comments=False)
    data["static"] = True
    summary = "".join(f"<p>{esc(p)}</p>" for p in spec["summary"])
    not_verified = (
        '<section class="ads-section"><h2 class="mp-h2">Not verified</h2><ul>'
        + "".join(f"<li>{esc(t)}</li>" for t in spec["not_verified"])
        + "</ul></section>"
        if spec["not_verified"]
        else ""
    )
    sources = (
        '<footer class="mp-sources">Sources: '
        + " · ".join(_link(s["label"], s.get("url")) for s in spec["sources"])
        + "</footer>"
        if spec["sources"]
        else ""
    )
    explore = _CHANGED_LEGEND.sub("", explore_html(spec, data, cards=cards), count=1)
    body = f'<div class="mp-summary">{summary}</div>\n{explore}\n{not_verified}\n{sources}'
    return spec, body


def _map_frame(conn: sqlite3.Connection, row: sqlite3.Row, links: _Links) -> str:
    spec, body = _map_parts(conn, row, links)
    body = links.anchors(body, framed=True)
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<style>{deck_page.stylesheet()}\n{EXPORT_CSS}\n{MAP_CSS}\n"
        "body{margin:0;background:transparent} main.ads-page{max-width:none;padding:0}</style>"
        f'</head><body><main class="ads-page">{body}</main>'
        f"<script>{_MAP_SCRIPT}</script><script>{_REPORT_HEIGHT}</script></body></html>"
    )
    return (
        f'<figure class="ex-map" id="map-{esc(row["key"])}">'
        f"<figcaption>Map: {esc(spec['title'])} "
        f'<span class="ads-subtlest">(revision {int(row["revision"])})</span></figcaption>'
        '<iframe class="ex-map-frame" sandbox="allow-scripts allow-popups '
        f'allow-popups-to-escape-sandbox" title="Map: {esc(spec["title"])}" '
        f'srcdoc="{esc(doc)}" data-map-frame></iframe></figure>'
    )


def _map_table(conn: sqlite3.Connection, row: sqlite3.Row, links: _Links) -> str:
    """A map as a static table of its pieces, for ``--no-maps``."""
    spec = maps.spec_of(row)
    cards = maps.decision_cards(conn, row)
    status = {s["id"]: s for s in spec["statuses"]}
    lanes = {lane["id"]: lane for lane in spec["lanes"]}
    titles = {n["id"]: n["title"] for n in spec["nodes"]}
    order = {lane["id"]: i for i, lane in enumerate(spec["lanes"])}
    rows = maps.layout(spec)
    trs = []
    for n in sorted(spec["nodes"], key=lambda n: (order[n["lane"]], rows[n["id"]])):
        leads = "<br>".join(
            f"{esc(e['reason'])} → {esc(titles[e['to']])}"
            for e in spec["edges"]
            if e["from"] == n["id"]
        )
        decision = ""
        if n.get("decision"):
            key = maps.card_key(row["key"], n["id"])
            if n["id"] in cards:
                links.note_card(key)
                decision = (
                    f'<a href="#card-{esc(_anchor(key))}">{esc(n["decision"]["question"])}</a>'
                )
            else:
                decision = esc(n["decision"]["question"])
        sub = f'<br><span class="ads-subtlest">{esc(n["sub"])}</span>' if n.get("sub") else ""
        trs.append(
            f"<tr><td><strong>{esc(n['title'])}</strong>{sub}</td>"
            f"<td>{esc(lanes[n['lane']]['title'])}</td>"
            f"<td>{esc(status[n['status']]['label'])}</td>"
            f"<td>{esc(', '.join(n['owners'])) or 'Nobody named'}</td>"
            f"<td>{leads}</td><td>{decision}</td></tr>"
        )
    summary = "".join(f"<p>{esc(p)}</p>" for p in spec["summary"])
    return (
        f'<figure class="ex-map" id="map-{esc(row["key"])}">'
        f"<figcaption>Map: {esc(spec['title'])} "
        f'<span class="ads-subtlest">(revision {int(row["revision"])})</span></figcaption>'
        f'<div class="cc-section-body">{summary}</div>'
        '<div class="ads-table-wrap"><table class="ads-table ex-table"><thead><tr>'
        "<th>Piece</th><th>Lane</th><th>Status</th><th>Owners</th><th>Leads to</th>"
        f"<th>Decision</th></tr></thead><tbody>{''.join(trs)}</tbody></table></div></figure>"
    )


def _card_html(row: sqlite3.Row) -> str:
    """One decision as static text: never a form."""
    options = json.loads(row["options"] or "[]")
    lis = []
    for o in options:
        mark = (
            ' <span class="ads-lozenge ads-lozenge--success">Recommended</span>'
            if o.get("recommended")
            else ""
        )
        desc = (
            f'<div class="ads-subtlest ads-small">{esc(o["description"])}</div>'
            if o.get("description")
            else ""
        )
        lis.append(f"<li>{esc(o.get('label') or o.get('value') or '')}{mark}{desc}</li>")
    status = row["status"]
    if status == "answered":
        if row["written"]:
            said = row["written"]
        else:
            said = next(
                (o.get("label") for o in options if o.get("value") == row["answer"]),
                row["answer"] or "",
            )
        when = f" ({_stamp(row['answered_at'])})" if row["answered_at"] else ""
        answer = f'<p class="ex-answer">Answered: {esc(said)}{esc(when)}</p>'
    else:
        answer = (
            '<p class="ex-answer">'
            + {
                "open": "Not answered yet.",
                "put_aside": "Put aside; not answered yet.",
                "declined": "Declined.",
                "withdrawn": "Withdrawn; no longer asked.",
            }.get(status, esc(str(status)))
            + "</p>"
        )
    body = _text_of(row["body"] or "")
    body_html = f"<p>{esc(body)}</p>" if body else ""
    return (
        f'<section class="ads-card" id="card-{esc(_anchor(row["key"]))}">'
        f'<h3 class="ads-card__title">{esc(row["title"])}</h3>{body_html}'
        f'<ul class="ex-options">{"".join(lis)}</ul>{answer}</section>'
    )


_BLOCK_TAG = re.compile(r"</?(?:p|div|br|li|ul|ol|h[1-6]|tr|td|th|table|section)\b[^>]*>", re.I)


def _text_of(fragment: str) -> str:
    """A card body (the manager's HTML) as plain text: block tags break, inline ones vanish."""
    text = _TAGS.sub("", _BLOCK_TAG.sub(" ", fragment))
    return " ".join(html.unescape(text).split())


def _decisions(links: _Links) -> str:
    cards = [r for k in links.cards_seen if (r := links.card_row(k)) is not None]
    if not cards:
        return ""
    return (
        '<section class="ads-section" aria-labelledby="ex-decisions">'
        '<h2 id="ex-decisions">Decisions</h2>'
        f'<div class="ads-stack">{"".join(_card_html(r) for r in cards)}</div></section>'
    )


def _comments_html(rows: list[sqlite3.Row]) -> str:
    items = []
    for c in rows:
        reply = (
            '<div class="cc-comment__reply"><strong>Manager’s reply:</strong> '
            f"{esc(c['resolution'])}</div>"
            if c["resolved_at"]
            else '<div class="ads-subtlest ads-small">No reply yet</div>'
        )
        items.append(
            f'<li class="cc-comment"><div><strong>Comment</strong> '
            f'<span class="ads-subtlest ads-small">{esc(_stamp(c["created_at"]))}</span></div>'
            f"<div>{esc(c['body'])}</div>{reply}</li>"
        )
    return (
        '<div class="ex-comments"><h3>Comments</h3>'
        f'<ul class="cc-list ads-stack">{"".join(items)}</ul></div>'
    )


# --------------------------------------------------------------------------- the exports


def export_doc(
    conn: sqlite3.Connection,
    key: str,
    *,
    comments: bool = False,
    embed_maps: bool = True,
    now: datetime | None = None,
) -> str:
    """The proposal or document ``key`` as one self-contained HTML page."""
    row = docs.get(conn, key)  # DocError if there is none
    now = now or datetime.now(UTC)
    links = _Links(conn, "embed" if embed_maps else "table")
    if row["kind"] == docs.DOCUMENT:
        return _export_page(conn, row, links, comments=comments, embed_maps=embed_maps, now=now)
    said: dict[str, list[sqlite3.Row]] = {}
    if comments:
        for c in docs.comments(conn, key):
            said.setdefault(c["section"], []).append(c)
    placed: set[str] = set()
    render_map: Callable[[sqlite3.Connection, sqlite3.Row, _Links], str] = (
        _map_frame if embed_maps else _map_table
    )
    blocks = []
    for s in docs.sections(row):
        before = len(links.maps_seen)
        if row["format"] == "markdown":
            content = links.markdown(s["body"])
        else:
            content = _html_frame(links.anchors(s["body"], framed=True), docs.styles_of(row))
        embeds = ""
        for map_key in links.maps_seen[before:]:
            if map_key not in placed:
                placed.add(map_key)
                embeds += render_map(conn, links.map_row(map_key), links)
        notes = _comments_html(said[s["slug"]]) if said.get(s["slug"]) else ""
        blocks.append(
            f'<section class="ads-card" id="{esc(s["slug"])}">'
            f'<h2 class="ads-card__title">{esc(s["heading"])}</h2>'
            f'<div class="cc-section-body">{content}</div>{embeds}{notes}</section>'
        )
    meta = (
        f"Revision {int(row['revision'])} · last changed {_stamp(row['updated_at'])} · "
        f"{_exported_line(now)}"
    )
    body = (
        f'<header class="ads-header"><h1>{esc(row["title"])}</h1>'
        f'<p class="ex-meta">{esc(meta)}</p></header>'
        f'<div class="ads-stack">{"".join(blocks)}</div>{_decisions(links)}'
    )
    return _document(row["title"], body, script=_PAGE_SCRIPT)


def _page_frame(body: str, styles: str, *, markdown: bool = False) -> str:
    """A document's whole page in one frame that runs no scripts, as the app shows it."""
    house = (
        f"<style>{deck_page.stylesheet()}\nbody{{margin:0;padding:var(--ads-space-300)}}</style>"
        if not styles
        else ""
    )
    # A Markdown document is laid out as a section body: room between its blocks.
    prose = ' class="cc-section-body"' if markdown and not styles else ""
    if prose:
        house += f"<style>{markdown_render.CSS}</style>"
    own = f"<style>{styles}</style>" if styles else ""
    doc = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"{house}{own}</head><body{prose}>{body}</body></html>"
    )
    return (
        '<iframe class="ex-frame ex-page" sandbox="allow-same-origin allow-popups '
        'allow-popups-to-escape-sandbox" title="Document" '
        f'srcdoc="{esc(doc)}" data-autosize></iframe>'
    )


def _page_comments(rows: list[sqlite3.Row]) -> str:
    """A document's comments, each with the quote it was made on, after the page."""
    items = []
    for c in rows:
        reply = (
            '<div class="cc-comment__reply"><strong>Manager’s reply:</strong> '
            f"{esc(c['resolution'])}</div>"
            if c["resolved_at"]
            else '<div class="ads-subtlest ads-small">No reply yet</div>'
        )
        quote = f'<blockquote class="cc-quote">{esc(c["quote"] or c["section"])}</blockquote>'
        items.append(
            f'<li class="cc-comment">{quote}<div><strong>Comment</strong> '
            f'<span class="ads-subtlest ads-small">{esc(_stamp(c["created_at"]))}</span></div>'
            f"<div>{esc(c['body'])}</div>{reply}</li>"
        )
    return (
        '<section class="ads-section ex-comments"><h2>Comments</h2>'
        f'<ul class="cc-list ads-stack">{"".join(items)}</ul></section>'
    )


def _export_page(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    links: _Links,
    *,
    comments: bool,
    embed_maps: bool,
    now: datetime,
) -> str:
    """A document as it reads in the app, without the app: the page, then what it links to."""
    body, _anchors = docs.page_of(row)
    content = _page_frame(
        links.anchors(docs.strip_anchors(body), framed=True),
        docs.styles_of(row),
        markdown=row["format"] == "markdown",
    )
    render_map = _map_frame if embed_maps else _map_table
    embeds = "".join(render_map(conn, links.map_row(k), links) for k in list(links.maps_seen))
    said = docs.comments(conn, row["key"]) if comments else []
    meta = (
        f"Revision {int(row['revision'])} · last changed {_stamp(row['updated_at'])} · "
        f"{_exported_line(now)}"
    )
    page = (
        f"{content}{embeds}{_decisions(links)}"
        f"{_page_comments(said) if said else ''}"
        f'<footer class="ex-meta ex-page-meta">{esc(meta)}</footer>'
    )
    css = (
        "main.ads-page:has(.ex-page) { max-width: 1240px; padding-top: 0; }\n"
        ".cc-quote { border-left: 3px solid var(--ads-border-bold); margin: 0 0 6px;"
        " padding-left: var(--ads-space-150); }\n"
        ".ex-page-meta { margin-top: var(--ads-space-200); }"
    )
    return _document(row["title"], page, css=css, script=_PAGE_SCRIPT)


def export_map(conn: sqlite3.Connection, key: str, *, now: datetime | None = None) -> str:
    """The map ``key`` on its own, as one self-contained, read-only HTML page."""
    row = maps.get(conn, key)  # MapError if there is none
    now = now or datetime.now(UTC)
    links = _Links(conn, "embed")
    spec, body = _map_parts(conn, row, links)
    body = links.anchors(body, framed=False)
    meta = (
        f"Revision {int(row['revision'])} · last changed {_stamp(row['updated_at'])} · "
        f"{_exported_line(now)}"
    )
    page = (
        f'<header class="ads-header"><h1>{esc(spec["title"])}</h1>'
        f'<p class="ex-meta">{esc(meta)}</p></header>{body}{_decisions(links)}'
    )
    return _document(spec["title"], page, css=MAP_CSS, script=_MAP_SCRIPT)
