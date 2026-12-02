"""Proposals and documents: write-ups the manager makes for the user to read and comment on.

Each has a kind. A *proposal* (the default) asks for the user's review: a plan, a
design, a recommendation. A *document* is a brief or overview to read, with no
review asked: a meeting brief, a status overview, a research summary. They live
under Proposals and Documents in the app, and read and take comments the same way.

``mm doc add --key K --title T --file F [--kind document]`` stores one; adding the
same key again without ``--kind`` keeps the kind it has. A Markdown file is split
into sections on its ``##`` headings; an HTML file on its ``<section>`` elements,
or failing those on its ``<h2>`` headings. Text before the first heading is the
section "Overview". Adding the same key again is a revision: each section whose
content changed is stamped with the new revision, and the app marks the ones that
changed since the user last opened the write-up.

Markdown is rendered by mm with everything escaped. HTML is the manager's own and
trusted, but it is still shown in a sandboxed frame with no scripts, so nothing in
it can act on the page around it. A full HTML page (``<!doctype html>`` with its
own ``<head>``) is split from its ``<body>``; its ``<style>`` blocks are kept and
put into every section's frame, so it renders with its own stylesheet. Its
``<script>`` elements are dropped.

Each section takes comments. A comment raises ``app_doc_comment``; the manager
reads new ones with ``mm doc comments K --unread`` and answers with ``mm doc
resolve K ID --note``, which shows the reply under the comment.

Decisions inside a write-up are deck cards (``mm card add``) that the document
links to, not forms in the document.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from middle_manager.command_center import wake

FORMATS = ("markdown", "html")
PROPOSAL, DOCUMENT = "proposal", "document"
KINDS = (PROPOSAL, DOCUMENT)
#: Where each kind lives in the app: ``/proposals/K`` or ``/documents/K``.
AREAS = {PROPOSAL: "proposals", DOCUMENT: "documents"}
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MD_HEADING = re.compile(r"^##(?!#)\s*(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_SECTION = re.compile(r"<section\b[^>]*>(.*?)</section\s*>", re.I | re.S)
_H2 = re.compile(r"<h2\b[^>]*>(.*?)</h2\s*>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
_FULL_PAGE = re.compile(
    r"^\s*(?:<!--.*?-->\s*)*(?:<!doctype\s+html\b|<html\b|<head\b)", re.I | re.S
)
_STYLE = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.I | re.S)
_SCRIPT = re.compile(r"<script\b[^>]*>.*?</script\s*>|<script\b[^>]*/?>", re.I | re.S)
_HEAD = re.compile(r"<head\b[^>]*>.*?</head\s*>", re.I | re.S)
_BODY = re.compile(r"<body\b[^>]*>(.*?)(?:</body\s*>|\Z)", re.I | re.S)
MAX_COMMENT = 4000

#: Sizes each section frame to its content, and again whenever that changes: a
#: ``<details>`` opening or closing, an image loading, the window resizing. The
#: frame is same-origin with no scripts of its own, so this page measures it.
FRAME_AUTOSIZE = r"""
  function size(f) {
    try {
      var d = f.contentDocument, box = d.body && d.body.firstElementChild;
      var h = d.documentElement.scrollHeight;
      if (box) {
        var cs = d.defaultView.getComputedStyle(d.body);
        h = box.getBoundingClientRect().bottom + d.defaultView.scrollY
          + (parseFloat(cs.paddingBottom) || 0) + (parseFloat(cs.marginBottom) || 0);
      }
      f.style.height = (Math.ceil(h) + 4) + 'px';
    } catch (e) {}
  }
  function watch(f) {
    try {
      var d = f.contentDocument;
      if (!d || !d.body || d.__mmWatched) return;
      d.__mmWatched = true;
      d.addEventListener('toggle', function () { size(f); }, true);
      if (window.ResizeObserver && d.body.firstElementChild) {
        new ResizeObserver(function () { size(f); }).observe(d.body.firstElementChild);
      }
    } catch (e) {}
  }
  Array.prototype.forEach.call(document.querySelectorAll('iframe[data-autosize]'), function (f) {
    f.addEventListener('load', function () { watch(f); size(f); });
    watch(f);
    size(f);
  });
  window.addEventListener('resize', function () {
    Array.prototype.forEach.call(document.querySelectorAll('iframe[data-autosize]'), size);
  });
"""


class DocError(Exception):
    pass


def _slug(text: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "section"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    taken.add(slug)
    return slug


def _plain(fragment: str) -> str:
    return " ".join(html.unescape(_TAG.sub(" ", fragment)).split())


def split_markdown(text: str) -> list[tuple[str, str]]:
    """``(heading, body)`` per ``##`` section; a ``##`` inside a code fence is not one."""
    sections: list[tuple[str, list[str]]] = [("Overview", [])]
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        match = None if fenced else _MD_HEADING.match(line)
        if match:
            sections.append((match.group(1) or "Untitled", []))
        else:
            sections[-1][1].append(line)
    out = [(h, "\n".join(b).strip()) for h, b in sections]
    # A title line ("# T") alone before the first section is not an overview.
    if out and out[0][0] == "Overview":
        lines = [ln for ln in out[0][1].splitlines() if not ln.startswith("# ")]
        out[0] = ("Overview", "\n".join(lines).strip())
        if not out[0][1]:
            out.pop(0)
    return out


def split_html(text: str) -> list[tuple[str, str]]:
    """``(heading, html)`` per ``<section>``, else per ``<h2>``."""
    found = _SECTION.findall(text)
    if found:
        out = []
        for n, body in enumerate(found, 1):
            heading = _H2.search(body) or re.search(r"<h[1-3]\b[^>]*>(.*?)</h[1-3]>", body, re.S)
            out.append((_plain(heading.group(1)) if heading else f"Section {n}", body.strip()))
        return out
    parts = _H2.split(text)
    out = []
    lead = parts[0]
    lead = re.sub(r"<h1\b[^>]*>.*?</h1\s*>", "", lead, flags=re.I | re.S).strip()
    if _plain(lead):
        out.append(("Overview", lead))
    for i in range(1, len(parts), 2):
        out.append((_plain(parts[i]) or "Untitled", f"<h2>{parts[i]}</h2>{parts[i + 1]}".strip()))
    return out


def is_full_page(text: str) -> bool:
    """An HTML page of its own (a doctype, ``<html>`` or ``<head>`` first), not a fragment."""
    return bool(_FULL_PAGE.match(text))


def page_parts(text: str) -> tuple[str, str]:
    """A full HTML page as ``(body, styles)``: what is inside ``<body>``, and its CSS.

    ``styles`` joins every ``<style>`` block in the page, head or body, so the
    sections can be shown with the page's own stylesheet; the blocks are taken out
    of the body. Scripts are dropped from both: a section frame never runs one.
    """
    text = _SCRIPT.sub("", text)
    styles = "\n".join(css.strip() for css in _STYLE.findall(text) if css.strip())
    text = _STYLE.sub("", text)
    body = _BODY.search(text)
    inner = body.group(1) if body else _HEAD.sub("", text)
    inner = re.sub(r"<!doctype[^>]*>|</?html\b[^>]*>", "", inner, flags=re.I)
    return inner.strip(), styles


def noun(kind: str) -> str:
    return DOCUMENT if kind == DOCUMENT else PROPOSAL


def area(kind: str) -> str:
    return AREAS.get(kind, AREAS[PROPOSAL])


def detect_format(path: Path, text: str) -> str:
    if path.suffix.lower() in (".html", ".htm"):
        return "html"
    if path.suffix.lower() in (".md", ".markdown", ".txt"):
        return "markdown"
    return "html" if re.search(r"<(section|h2|p|div)\b", text, re.I) else "markdown"


def build_sections(text: str, fmt: str) -> list[dict[str, Any]]:
    if fmt == "html" and is_full_page(text):
        text = page_parts(text)[0]
    pairs = split_markdown(text) if fmt == "markdown" else split_html(text)
    if not pairs:
        raise DocError("the document has no content")
    taken: set[str] = set()
    out = []
    for heading, body in pairs:
        out.append(
            {
                "slug": _slug(heading, taken),
                "heading": heading,
                "body": body,
                "hash": hashlib.sha256(f"{heading}\n{body}".encode()).hexdigest()[:16],
            }
        )
    return out


def add(
    conn: sqlite3.Connection,
    *,
    key: str,
    title: str,
    text: str,
    fmt: str,
    kind: str | None = None,
) -> tuple[sqlite3.Row, list[str]]:
    """Store or revise a write-up. Returns the row and the headings that changed.

    ``kind`` is ``proposal`` or ``document``; left out, a new key is a proposal and
    an existing one keeps the kind it has.
    """
    if not _KEY.match(key or ""):
        raise DocError(f"doc key {key!r} must be letters, digits and . _ -")
    if kind is not None and kind not in KINDS:
        raise DocError(f"kind must be one of {KINDS}")
    existing = conn.execute("SELECT * FROM docs WHERE key = ?", (key,)).fetchone()
    kind = kind or (existing["kind"] if existing is not None else PROPOSAL)
    title = (title or "").strip()
    if not title:
        raise DocError(f"a {noun(kind)} needs a title")
    if fmt not in FORMATS:
        raise DocError(f"format must be one of {FORMATS}")
    sections = build_sections(text, fmt)
    styles = page_parts(text)[1] if fmt == "html" and is_full_page(text) else ""
    now = wake.now_iso()
    if existing is None:
        for s in sections:
            s["changed_revision"] = 1
        conn.execute(
            "INSERT INTO docs (key, title, kind, format, sections, styles, revision, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (key, title, kind, fmt, json.dumps(sections), styles or None, now, now),
        )
        changed = [s["heading"] for s in sections]
    else:
        revision = int(existing["revision"]) + 1
        before = {s["slug"]: s for s in json.loads(existing["sections"])}
        changed = []
        for s in sections:
            old = before.get(s["slug"])
            if old is not None and old.get("hash") == s["hash"]:
                s["changed_revision"] = old.get("changed_revision", 1)
            else:
                s["changed_revision"] = revision
                changed.append(s["heading"])
        conn.execute(
            "UPDATE docs SET title = ?, kind = ?, format = ?, sections = ?, styles = ?, "
            "revision = ?, updated_at = ? WHERE key = ?",
            (title, kind, fmt, json.dumps(sections), styles or None, revision, now, key),
        )
    conn.commit()
    return get(conn, key), changed


def get(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM docs WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise DocError(f"no proposal or document {key!r} (see `mm doc list`)")
    return row


def noun_of(row: sqlite3.Row) -> str:
    """``proposal`` or ``document``: what to call this write-up to the user."""
    return noun(row["kind"])


def styles_of(row: sqlite3.Row) -> str:
    """The source page's own CSS (empty unless it was a full HTML page)."""
    return row["styles"] or ""


def sections(row: sqlite3.Row) -> list[dict[str, Any]]:
    return json.loads(row["sections"] or "[]")


def changed_since_viewed(row: sqlite3.Row) -> set[str]:
    """Slugs of the sections that changed since the user last opened the write-up."""
    viewed = int(row["viewed_revision"] or 0)
    if viewed == 0:
        return set()
    return {s["slug"] for s in sections(row) if int(s.get("changed_revision", 1)) > viewed}


def mark_viewed(conn: sqlite3.Connection, key: str) -> None:
    conn.execute(
        "UPDATE docs SET viewed_revision = revision, viewed_at = ? WHERE key = ?",
        (wake.now_iso(), key),
    )
    conn.commit()


def list_docs(conn: sqlite3.Connection, kind: str | None = None) -> list[sqlite3.Row]:
    """Every write-up, or only those of ``kind``, newest first."""
    if kind is None:
        sql, args = "SELECT * FROM docs ORDER BY updated_at DESC, id DESC", ()
    else:
        sql, args = "SELECT * FROM docs WHERE kind = ? ORDER BY updated_at DESC, id DESC", (kind,)
    return list(conn.execute(sql, args).fetchall())


def comments(
    conn: sqlite3.Connection, key: str, *, unread: bool = False, mark_read: bool = False
) -> list[sqlite3.Row]:
    doc = get(conn, key)
    sql = "SELECT * FROM doc_comments WHERE doc_id = ?"
    if unread:
        sql += " AND read_at IS NULL"
    rows = list(conn.execute(sql + " ORDER BY id", (doc["id"],)).fetchall())
    if mark_read and rows:
        marks = ",".join("?" for _ in rows)
        conn.execute(
            f"UPDATE doc_comments SET read_at = ? WHERE read_at IS NULL AND id IN ({marks})",
            (wake.now_iso(), *[r["id"] for r in rows]),
        )
        conn.commit()
    return rows


def unresolved_count(conn: sqlite3.Connection, doc_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM doc_comments WHERE doc_id = ? AND resolved_at IS NULL", (doc_id,)
        ).fetchone()[0]
    )


def add_comment(conn: sqlite3.Connection, key: str, section: str, body: str) -> int:
    doc = get(conn, key)
    body = (body or "").strip()
    if not body:
        raise DocError("the comment is empty")
    if len(body) > MAX_COMMENT:
        raise DocError(f"a comment is at most {MAX_COMMENT} characters")
    heading = next((s["heading"] for s in sections(doc) if s["slug"] == section), None)
    if heading is None:
        raise DocError(f"{noun_of(doc)} {key} has no section {section!r}")
    cur = conn.execute(
        "INSERT INTO doc_comments (doc_id, section, body, revision, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc["id"], section, body, doc["revision"], wake.now_iso()),
    )
    comment_id = int(cur.lastrowid)
    conn.commit()
    wake.raise_request(
        conn,
        kind=wake.DOC_COMMENT,
        subject=f"Comment on “{heading}” in the {noun_of(doc)} “{doc['title']}”",
        summary=f"The user wrote: {json.dumps(body)}",
        ack=f'mm doc resolve {key} {comment_id} --note "<your reply>"',
        payload={"doc": key, "comment_id": comment_id, "section": section},
    )
    return comment_id


def resolve(conn: sqlite3.Connection, key: str, comment_id: int, note: str) -> None:
    doc = get(conn, key)
    note = (note or "").strip()
    if not note:
        raise DocError("--note is the reply the user sees under their comment")
    row = conn.execute(
        "SELECT * FROM doc_comments WHERE id = ? AND doc_id = ?", (comment_id, doc["id"])
    ).fetchone()
    if row is None:
        raise DocError(f"{noun_of(doc)} {key} has no comment {comment_id}")
    now = wake.now_iso()
    conn.execute(
        "UPDATE doc_comments SET resolved_at = ?, resolution = ?, read_at = COALESCE(read_at, ?) "
        "WHERE id = ?",
        (now, note, now, comment_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.DOC_COMMENT, doc=key, comment_id=comment_id)
