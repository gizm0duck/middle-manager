"""Documents: briefs to read, kept beside the Proposals that ask for a review."""

from __future__ import annotations

import html
import json
import sqlite3
from urllib.parse import urlencode

import pytest

from middle_manager import cli
from middle_manager.command_center import docs, export, server, wake
from middle_manager.state import init_db
from middle_manager.state.db import SCHEMA_VERSION, schema_version

TOKEN = "t" * 43
BRIEF = "## Where things stand\nOn track.\n\n## Next week\nThe launch review."

FULL_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Weekly brief</title>
<style>.callout { border-left: 4px solid teal; }</style>
<script>document.title = "ran";</script>
<style>h2 { color: rebeccapurple; }</style>
</head>
<body>
<h1>Weekly brief</h1>
<p>Lead paragraph.</p>
<h2>Status</h2>
<div class="callout">On track.</div>
<script src="https://example.test/x.js"></script>
<h2>Details</h2>
<details><summary>Dates</summary><p>Review on the 9th.</p></details>
</body>
</html>
"""


class Headers(dict):
    """A header mapping with the ``get`` the handler uses."""


@pytest.fixture
def conn(mm_home):
    return init_db()


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


def _get(app, path):
    headers = Headers(Host="127.0.0.1:7717", Cookie=f"{server.COOKIE}={TOKEN}")
    return app.handle("GET", path, headers, b"")


def _post(app, path, data):
    headers = Headers(Host="127.0.0.1:7717", Origin="http://127.0.0.1:7717")
    headers["Cookie"] = f"{server.COOKIE}={TOKEN}"
    headers[server.TOKEN_HEADER] = TOKEN
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    return app.handle("POST", path, headers, urlencode(data).encode())


# --------------------------------------------------------------------------- the migration


def test_a_version_26_database_gains_kind_proposal_on_every_existing_row(mm_home) -> None:
    path = mm_home / "old.db"
    conn = init_db(path)
    docs.add(conn, key="plan", title="Plan", text=BRIEF, fmt="markdown")
    conn.execute("ALTER TABLE docs DROP COLUMN kind")
    conn.execute("ALTER TABLE docs DROP COLUMN styles")
    conn.execute("PRAGMA user_version = 26")
    conn.commit()
    conn.close()

    migrated = init_db(path)
    assert schema_version(migrated) == SCHEMA_VERSION
    row = docs.get(migrated, "plan")
    assert row["kind"] == "proposal" and row["styles"] is None
    assert [r["key"] for r in docs.list_docs(migrated, "proposal")] == ["plan"]
    assert docs.list_docs(migrated, "document") == []


def test_a_version_27_database_gains_comment_anchors_and_keeps_its_comments(mm_home) -> None:
    path = mm_home / "old.db"
    conn = init_db(path)
    docs.add(conn, key="plan", title="Plan", text=BRIEF, fmt="markdown")
    docs.add_comment(conn, "plan", "next-week", "Before anchors")
    conn.execute("ALTER TABLE doc_comments DROP COLUMN anchor")
    conn.execute("ALTER TABLE doc_comments DROP COLUMN quote")
    conn.execute("PRAGMA user_version = 27")
    conn.commit()
    conn.close()

    migrated = init_db(path)
    assert schema_version(migrated) == SCHEMA_VERSION
    (old,) = docs.comments(migrated, "plan")
    assert (old["section"], old["body"], old["anchor"], old["quote"]) == (
        "next-week",
        "Before anchors",
        None,
        None,
    )
    assert docs.where(old) == "next-week"


# --------------------------------------------------------------------------- the CLI


def test_the_kind_flag_stores_a_document_and_a_revision_keeps_it(mm_home, tmp_path, capsys):
    f = tmp_path / "brief.md"
    f.write_text(BRIEF)
    args = ["doc", "add", "--key", "brief", "--title", "Brief", "--file", str(f)]
    assert cli.main([*args, "--kind", "document"]) == 0
    out = capsys.readouterr().out
    assert "document brief added" in out and "/documents/brief" in out
    f.write_text(BRIEF.replace("On track.", "Slipping a week."))
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "document brief revised (revision 2)" in out
    conn = init_db()
    assert docs.get(conn, "brief")["kind"] == "document"

    assert cli.main(["doc", "add", "--key", "plan", "--title", "Plan", "--file", str(f)]) == 0
    assert "proposal plan added" in capsys.readouterr().out
    assert cli.main(["doc", "list"]) == 0
    listed = capsys.readouterr().out
    assert "brief [document] r2" in listed and "plan [proposal] r1" in listed
    assert cli.main(["doc", "list", "--json"]) == 0
    kinds = {d["key"]: d["kind"] for d in json.loads(capsys.readouterr().out)}
    assert kinds == {"brief": "document", "plan": "proposal"}


def test_an_explicit_kind_on_a_revision_moves_it(conn) -> None:
    docs.add(conn, key="x", title="X", text=BRIEF, fmt="markdown", kind="document")
    row, _ = docs.add(conn, key="x", title="X", text=BRIEF, fmt="markdown", kind="proposal")
    assert row["kind"] == "proposal"
    with pytest.raises(docs.DocError):
        docs.add(conn, key="y", title="Y", text=BRIEF, fmt="markdown", kind="memo")


# --------------------------------------------------------------------------- the pages


def test_each_area_lists_only_its_own_kind_newest_first(app, conn) -> None:
    docs.add(conn, key="plan", title="The rollout proposal", text=BRIEF, fmt="markdown")
    docs.add(conn, key="brief-a", title="Brief A", text=BRIEF, fmt="markdown", kind="document")
    docs.add(conn, key="brief-b", title="Brief B", text=BRIEF, fmt="markdown", kind="document")
    conn.execute("UPDATE docs SET updated_at = '2026-01-01T00:00:00+00:00' WHERE key = 'brief-a'")
    conn.commit()

    documents = _get(app, "/documents").body
    assert "Brief A" in documents and "Brief B" in documents
    assert "The rollout proposal" not in documents
    assert documents.index("Brief B") < documents.index("Brief A")
    assert 'href="/documents/brief-b"' in documents and "New" in documents
    proposals = _get(app, "/proposals").body
    assert "The rollout proposal" in proposals and "Brief A" not in proposals
    assert 'href="/documents"' in proposals  # the nav item


def test_the_documents_page_has_an_empty_state(app) -> None:
    assert "No documents yet" in _get(app, "/documents").body


def test_a_key_asked_for_under_the_wrong_area_is_sent_to_the_right_one(app, conn) -> None:
    docs.add(conn, key="plan", title="Plan", text=BRIEF, fmt="markdown")
    docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    wrong = _get(app, "/proposals/brief")
    assert wrong.status == 303 and wrong.headers["Location"] == "/documents/brief"
    wrong = _get(app, "/documents/plan")
    assert wrong.status == 303 and wrong.headers["Location"] == "/proposals/plan"
    right = _get(app, "/documents/brief")
    assert right.status == 200 and '<a href="/documents">Documents</a>' in right.body
    assert _get(app, "/documents/nothing").status == 404


def _anchor(row, text: str) -> str:
    """The anchor of the smallest part of a document's page whose text contains ``text``."""
    anchors = docs.page_of(row)[1]
    return min((a for a, t in anchors.items() if text in t), key=lambda a: len(anchors[a]))


def test_a_document_takes_comments_on_a_part_and_says_document(app, conn) -> None:
    row, _ = docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    body = _get(app, "/documents/brief").body
    assert 'data-url="/api/documents/brief/comment"' in body
    anchor = _anchor(row, "launch review")
    response = _post(
        app,
        "/api/documents/brief/comment",
        {"anchor": anchor, "quote": "The launch  review.", "body": "Ok"},
    )
    assert json.loads(response.body)["ok"]
    (req,) = wake.pending(conn)
    assert req["subject"] == "Comment on “The launch review.” in the document “Brief”"
    (stored,) = docs.comments(conn, "brief")
    assert (stored["section"], stored["anchor"], stored["quote"]) == (
        "page",
        anchor,
        "The launch review.",
    )
    with pytest.raises(docs.DocError, match="document brief has no comment 999"):
        docs.resolve(conn, "brief", 999, "reply")


def test_a_comment_with_no_quote_quotes_the_part_it_is_on(conn) -> None:
    row, _ = docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    docs.add_comment(conn, "brief", "", "Why?", anchor=_anchor(row, "On track"))
    assert docs.comments(conn, "brief")[0]["quote"] == "On track."
    long = "word " * 200
    docs.add_comment(conn, "brief", "", "Long", anchor=_anchor(row, "On track"), quote=long)
    assert len(docs.comments(conn, "brief")[1]["quote"]) == docs.MAX_QUOTE


@pytest.mark.parametrize(
    "form, error",
    [
        ({"body": "x"}, "pick a part of the document"),
        ({"anchor": "", "body": "x"}, "pick a part of the document"),
        ({"anchor": "a0000000000", "body": "x"}, "document brief has no part 'a0000000000'"),
        ({"anchor": '"><script>', "body": "x"}, "pick a part of the document"),
        ({"section": "next-week", "body": "x"}, "pick a part of the document"),
    ],
)
def test_the_comment_api_refuses_a_bad_anchor(app, conn, form, error) -> None:
    docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    bad = _post(app, "/api/documents/brief/comment", form)
    assert bad.status == 409 and error in json.loads(bad.body)["error"]
    assert docs.comments(conn, "brief") == []


def test_a_document_is_one_page_with_no_sections_or_comment_forms(app, conn) -> None:
    docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    body = _get(app, "/documents/brief").body
    assert 'class="ads-card' not in body and "data-comment-form" not in body
    assert "Comment on this section" not in body
    (frame,) = _frames(body)
    # The Markdown headings are the document's own, not cards the app added.
    assert "<h2 data-mm-anchor=" in frame and ">Where things stand</h2>" in frame
    page = body[body.index("<main") : body.index("</main>")]
    assert page.count("<h2") == 0  # no heading of the app's own in the flow
    assert "data-annot-drawer hidden" in body and "Comments (0)" in body
    assert 'sandbox="allow-same-origin allow-top-navigation-by-user-activation"' in body
    assert "allow-scripts" not in body


def test_a_proposal_keeps_its_sections_and_comment_forms(app, conn) -> None:
    docs.add(conn, key="plan", title="Plan", text=BRIEF, fmt="markdown")
    body = _get(app, "/proposals/plan").body
    assert (
        body.count('<section class="ads-card') == 2
        and body.count('<form class="ads-form" data-comment-form') == 2
    )
    assert "data-annot" not in body and "data-mm-anchor" not in body
    response = _post(app, "/api/proposals/plan/comment", {"section": "next-week", "body": "Ok"})
    assert json.loads(response.body)["ok"]
    (stored,) = docs.comments(conn, "plan")
    assert stored["section"] == "next-week" and stored["anchor"] is None
    assert "Comment on “Next week” in the proposal" in wake.pending(conn)[0]["subject"]


# --------------------------------------------------------------------------- anchors


def test_anchors_are_stamped_on_block_elements_and_are_stable() -> None:
    fragment = (
        "<h1>Brief</h1><p>One <b>two</b><p>Three<ul><li>a<li>b</ul>"
        '<table><tr><td>x<td>y<tr><td>z</table><div class="tile"><h3>S</h3></div>'
        "<p>One <b>two</b></p><span>inline</span><p></p>"
    )
    out, anchors = docs.stamp_anchors(fragment)
    assert sorted(anchors.values()) == sorted(
        ["Brief", "One two", "Three", "a", "b", "x y", "z", "S", "S", "One two"]
    )
    assert 'class="tile"' in out and '<div data-mm-anchor="' in out
    assert "<span>inline</span>" in out and "<p></p>" in out  # no text, no anchor
    # A repeat of the same tag and text is told apart by its place.
    assert len([a for a in anchors if anchors[a] == "One two"]) == 2
    assert any(a.endswith("-2") for a in anchors)
    # Stamping is idempotent and the same input always gives the same ids.
    assert docs.stamp_anchors(out) == (out, anchors)
    assert docs.strip_anchors(out) == fragment


def test_an_unchanged_revision_keeps_every_anchor_and_comment(conn) -> None:
    row, _ = docs.add(conn, key="w", title="W", text=FULL_PAGE, fmt="html", kind="document")
    first = docs.page_of(row)[1]
    status = _anchor(row, "On track")
    docs.add_comment(conn, "w", "", "Really?", anchor=status, quote="On track")
    row, changed = docs.add(conn, key="w", title="W", text=FULL_PAGE, fmt="html")
    assert row["revision"] == 2 and changed == [] and docs.page_of(row)[1] == first

    # Change one paragraph: its anchor changes, the others stay.
    revised = FULL_PAGE.replace("Lead paragraph.", "A new lead.")
    row, changed = docs.add(conn, key="w", title="W", text=revised, fmt="html")
    after = docs.page_of(row)[1]
    assert changed == ["W"] and status in after
    assert _anchor(row, "A new lead") not in first
    assert set(first) - set(after)  # the old lead's anchor is gone
    (comment,) = docs.comments(conn, "w")
    assert docs.place(comment, after) == status


def test_a_comment_whose_part_is_gone_is_on_an_earlier_version(app, conn) -> None:
    row, _ = docs.add(conn, key="w", title="W", text=FULL_PAGE, fmt="html", kind="document")
    docs.add_comment(conn, "w", "", "Gone", anchor=_anchor(row, "Lead"), quote="Lead paragraph.")
    docs.add_comment(conn, "w", "", "Moved", anchor=_anchor(row, "On track"), quote="On track.")
    revised = FULL_PAGE.replace("Lead paragraph.", "A new lead.").replace(
        "On track.", "On track. Review moved."
    )
    row, _ = docs.add(conn, key="w", title="W", text=revised, fmt="html")
    gone, moved = docs.comments(conn, "w")
    anchors = docs.page_of(row)[1]
    assert docs.place(gone, anchors) is None
    # The quote still on the page places a comment whose element changed.
    assert docs.place(moved, anchors) == _anchor(row, "Review moved")

    body = _get(app, "/documents/w").body
    assert body.count("On an earlier version") == 1
    data = json.loads(html.unescape(body.split('data-comments="', 1)[1].split('"', 1)[0]))
    assert [(c["body"], c["earlier"]) for c in data] == [("Gone", True), ("Moved", False)]


def test_a_document_stored_with_sections_shows_as_one_page(app, conn) -> None:
    """A document added before documents were one page still reads, and takes comments."""
    docs.add(conn, key="old", title="Old", text=BRIEF, fmt="markdown")
    conn.execute("UPDATE docs SET kind = 'document' WHERE key = 'old'")
    conn.commit()
    row = docs.get(conn, "old")
    body, anchors = docs.page_of(row)
    assert "<h2 data-mm-anchor=" in body and "Where things stand" in anchors.values()
    assert docs.page_of(row) == (body, anchors)  # the same every time
    (frame,) = _frames(_get(app, "/documents/old").body)
    assert "Where things stand" in frame
    docs.add_comment(conn, "old", "", "Hm", anchor=_anchor(row, "On track"))


def test_comment_text_and_quotes_are_escaped_everywhere(app, conn) -> None:
    row, _ = docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    hostile = '<img src=x onerror=alert(1)>"</script><script>alert(2)</script>'
    docs.add_comment(conn, "brief", "", hostile, anchor=_anchor(row, "On track"), quote=hostile)
    body = _get(app, "/documents/brief").body
    assert "<img src=x" not in body and "<script>alert" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body
    export_text = export.export_doc(conn, "brief", comments=True)
    assert "<img src=x" not in export_text and "<script>alert" not in export_text
    assert "&lt;img src=x onerror=alert(1)&gt;" in export_text


def test_export_of_a_document_has_no_annotation_ui(conn) -> None:
    row, _ = docs.add(conn, key="w", title="W", text=FULL_PAGE, fmt="html", kind="document")
    docs.add_comment(conn, "w", "", "Private thought", anchor=_anchor(row, "On track"))
    text = export.export_doc(conn, "w")
    for needle in ("data-annot", "cc-pin", "mm-marked", "data-mm-anchor", 'class="ads-card'):
        assert needle not in text
    assert "Private thought" not in text
    (frame,) = _frames(text)
    assert "rebeccapurple" in frame and '<div class="callout">On track.</div>' in frame
    with_comments = export.export_doc(conn, "w", comments=True)
    assert "Private thought" in with_comments and "On track." in with_comments


def test_the_cli_shows_the_quote_a_comment_is_on(mm_home, tmp_path, capsys) -> None:
    conn = init_db()
    row, _ = docs.add(conn, key="w", title="W", text=FULL_PAGE, fmt="html", kind="document")
    cid = docs.add_comment(conn, "w", "", "Sure?", anchor=_anchor(row, "On track"), quote="track")
    assert cli.main(["doc", "comments", "w"]) == 0
    assert f"#{cid} on “track” (r1" in capsys.readouterr().out
    assert cli.main(["doc", "resolve", "w", str(cid), "--note", "Yes"]) == 0
    assert f"comment #{cid} on “track” in w resolved" in capsys.readouterr().out
    f = tmp_path / "w.html"
    f.write_text(FULL_PAGE.replace("On track.", "Late."))
    assert cli.main(["doc", "add", "--key", "w", "--title", "W", "--file", str(f)]) == 0
    out = capsys.readouterr().out
    assert "document w revised (revision 2): one page" in out
    assert f"1 comment(s) are on an earlier version now: #{cid} on “track”" in out


# --------------------------------------------------------------------------- full HTML pages


def _frames(body: str) -> list[str]:
    """The ``srcdoc`` of every section frame in a page, unescaped."""
    out = []
    for part in body.split('srcdoc="')[1:]:
        out.append(html.unescape(part.split('"', 1)[0]))
    return out


def test_a_full_page_keeps_its_own_styles_and_loses_its_scripts(app, conn) -> None:
    row, _ = docs.add(
        conn, key="weekly", title="Weekly", text=FULL_PAGE, fmt="html", kind="document"
    )
    assert [s["slug"] for s in docs.sections(row)] == ["page"]
    assert "Weekly brief</title>" not in json.dumps(docs.sections(row))
    assert ".callout" in row["styles"] and "rebeccapurple" in row["styles"]
    assert "<script" not in row["sections"] and "<script" not in row["styles"]

    body = _get(app, "/documents/weekly").body
    (frame,) = _frames(body)
    assert ".callout { border-left: 4px solid teal; }" in frame
    assert "<script" not in frame
    # The page is whole, in its own order: lead, status, details.
    assert frame.index("Lead paragraph.") < frame.index('class="callout"') < frame.index("Dates")
    assert "<summary data-mm-anchor=" in frame and ">Dates</summary>" in frame
    # The sandbox is exactly as strict as for any proposal: no scripts.
    assert body.count('sandbox="allow-same-origin allow-top-navigation-by-user-activation"') == 1
    assert "allow-scripts" not in body
    # The frame is resized when a <details> inside it opens or closes.
    assert "'toggle'" in body and "ResizeObserver" in body


def test_a_fragment_carries_no_styles(conn) -> None:
    row, _ = docs.add(
        conn, key="frag", title="F", text="<style>p{}</style><h2>One</h2><p>a</p>", fmt="html"
    )
    assert row["styles"] is None


def test_export_works_for_a_full_page_document(conn) -> None:
    docs.add(conn, key="weekly", title="Weekly", text=FULL_PAGE, fmt="html", kind="document")
    text = export.export_doc(conn, "weekly")
    frames = _frames(text)
    assert frames and all("rebeccapurple" in f and "<script" not in f for f in frames)
    assert "allow-scripts" not in text.split("<iframe", 1)[1].split(">", 1)[0]


def test_export_cli_names_the_kind(mm_home, tmp_path, capsys) -> None:
    conn = init_db()
    docs.add(conn, key="weekly", title="Weekly", text=FULL_PAGE, fmt="html", kind="document")
    out = tmp_path / "w.html"
    assert cli.main(["doc", "export", "weekly", "--out", str(out)]) == 0
    assert "document weekly exported" in capsys.readouterr().out
    assert out.exists()


def test_the_docs_table_defaults_kind_to_proposal(conn) -> None:
    conn.execute(
        "INSERT INTO docs (key, title, format, sections, created_at, updated_at) "
        "VALUES ('raw', 'Raw', 'markdown', '[]', 'x', 'x')"
    )
    assert conn.execute("SELECT kind FROM docs WHERE key = 'raw'").fetchone()[0] == "proposal"
    assert isinstance(conn, sqlite3.Connection)


# --------------------------------------------------------------------------- Markdown

RICH = """# Search intent

## Options
| Option | Cost | Fit |
|:-------|-----:|:---:|
| **Keep** | 0 | ok |
| [Rewrite](/proposals/old) | 3 | best |

1. First
   - a nested point
2. Second with `code`

> A quoted *finding*.

```
<script>alert(1)</script>
```

---
"""


def _rich_marks(html_text: str) -> None:
    assert '<table class="ads-table">' in html_text
    assert 'style="text-align: right"' in html_text and 'style="text-align: center"' in html_text
    assert "<strong>Keep</strong>" in html_text
    assert '<a href="/proposals/old" rel="noreferrer">Rewrite</a>' in html_text
    assert "<ol" in html_text and "<ul" in html_text and "nested point" in html_text
    assert "<code>code</code>" in html_text
    assert "<blockquote" in html_text and "<em>finding</em>" in html_text
    assert 'class="ads-code"><code>&lt;script&gt;' in html_text
    assert "<hr" in html_text
    assert "<script>alert" not in html_text and "| Option |" not in html_text


def test_a_markdown_document_renders_tables_lists_quotes_and_code(app, conn) -> None:
    docs.add(conn, key="rich", title="Rich", text=RICH, fmt="markdown", kind="document")
    (frame,) = _frames(_get(app, "/documents/rich").body)
    _rich_marks(frame)
    # Comments anchor to the rendered parts: a table row, a list item, the quote.
    anchors = docs.page_of(docs.get(conn, "rich"))[1].values()
    assert "Keep 0 ok" in anchors and "First" in " ".join(anchors)


def test_a_markdown_proposal_renders_each_section_and_keeps_its_sections(app, conn) -> None:
    docs.add(conn, key="rich", title="Rich", text=RICH, fmt="markdown")
    body = _get(app, "/proposals/rich").body
    assert body.count('<section class="ads-card') == 1  # one ## heading, one part
    _rich_marks(body)
