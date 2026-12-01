"""Proposals: documents the manager writes for the user to read and comment on.

``mm doc add --key K --title T --file F`` stores one. A Markdown file is split
into sections on its ``##`` headings; an HTML file on its ``<section>`` elements,
or failing those on its ``<h2>`` headings. Text before the first heading is the
section "Overview". Adding the same key again is a revision: each section whose
content changed is stamped with the new revision, and the app marks the ones that
changed since the user last opened the proposal.

Markdown is rendered by mm with everything escaped. HTML is the manager's own and
trusted, but it is still shown in a sandboxed frame with no scripts, so nothing in
it can act on the page around it.

Each section takes comments. A comment raises ``app_doc_comment``; the manager
reads new ones with ``mm doc comments K --unread`` and answers with ``mm doc
resolve K ID --note``, which shows the reply under the comment.

Decisions inside a proposal are deck cards (``mm card add``) that the document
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
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MD_HEADING = re.compile(r"^##(?!#)\s*(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_SECTION = re.compile(r"<section\b[^>]*>(.*?)</section\s*>", re.I | re.S)
_H2 = re.compile(r"<h2\b[^>]*>(.*?)</h2\s*>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
MAX_COMMENT = 4000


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


def detect_format(path: Path, text: str) -> str:
    if path.suffix.lower() in (".html", ".htm"):
        return "html"
    if path.suffix.lower() in (".md", ".markdown", ".txt"):
        return "markdown"
    return "html" if re.search(r"<(section|h2|p|div)\b", text, re.I) else "markdown"


def build_sections(text: str, fmt: str) -> list[dict[str, Any]]:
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
    conn: sqlite3.Connection, *, key: str, title: str, text: str, fmt: str
) -> tuple[sqlite3.Row, list[str]]:
    """Store or revise a proposal. Returns the row and the headings that changed."""
    if not _KEY.match(key or ""):
        raise DocError(f"doc key {key!r} must be letters, digits and . _ -")
    title = (title or "").strip()
    if not title:
        raise DocError("a proposal needs a title")
    if fmt not in FORMATS:
        raise DocError(f"format must be one of {FORMATS}")
    sections = build_sections(text, fmt)
    now = wake.now_iso()
    existing = conn.execute("SELECT * FROM docs WHERE key = ?", (key,)).fetchone()
    if existing is None:
        for s in sections:
            s["changed_revision"] = 1
        conn.execute(
            "INSERT INTO docs (key, title, format, sections, revision, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 1, ?, ?)",
            (key, title, fmt, json.dumps(sections), now, now),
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
            "UPDATE docs SET title = ?, format = ?, sections = ?, revision = ?, updated_at = ? "
            "WHERE key = ?",
            (title, fmt, json.dumps(sections), revision, now, key),
        )
    conn.commit()
    return get(conn, key), changed


def get(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM docs WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise DocError(f"no proposal {key!r} (see `mm doc list`)")
    return row


def sections(row: sqlite3.Row) -> list[dict[str, Any]]:
    return json.loads(row["sections"] or "[]")


def changed_since_viewed(row: sqlite3.Row) -> set[str]:
    """Slugs of the sections that changed since the user last opened the proposal."""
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


def list_docs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM docs ORDER BY updated_at DESC, id DESC").fetchall())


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
        raise DocError(f"proposal {key} has no section {section!r}")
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
        subject=f"Comment on “{heading}” in the proposal “{doc['title']}”",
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
        raise DocError(f"proposal {key} has no comment {comment_id}")
    now = wake.now_iso()
    conn.execute(
        "UPDATE doc_comments SET resolved_at = ?, resolution = ?, read_at = COALESCE(read_at, ?) "
        "WHERE id = ?",
        (now, note, now, comment_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.DOC_COMMENT, doc=key, comment_id=comment_id)
