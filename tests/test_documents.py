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
    return app.handle("GET", path, Headers(Host="127.0.0.1:7717"), b"")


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
    assert schema_version(migrated) == SCHEMA_VERSION == 27
    row = docs.get(migrated, "plan")
    assert row["kind"] == "proposal" and row["styles"] is None
    assert [r["key"] for r in docs.list_docs(migrated, "proposal")] == ["plan"]
    assert docs.list_docs(migrated, "document") == []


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
    docs.add(conn, key="plan", title="The plan", text=BRIEF, fmt="markdown")
    docs.add(conn, key="brief-a", title="Brief A", text=BRIEF, fmt="markdown", kind="document")
    docs.add(conn, key="brief-b", title="Brief B", text=BRIEF, fmt="markdown", kind="document")
    conn.execute("UPDATE docs SET updated_at = '2026-01-01T00:00:00+00:00' WHERE key = 'brief-a'")
    conn.commit()

    documents = _get(app, "/documents").body
    assert "Brief A" in documents and "Brief B" in documents and "The plan" not in documents
    assert documents.index("Brief B") < documents.index("Brief A")
    assert 'href="/documents/brief-b"' in documents and "New" in documents
    proposals = _get(app, "/proposals").body
    assert "The plan" in proposals and "Brief A" not in proposals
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


def test_a_document_takes_comments_and_says_document(app, conn) -> None:
    docs.add(conn, key="brief", title="Brief", text=BRIEF, fmt="markdown", kind="document")
    body = _get(app, "/documents/brief").body
    assert 'data-url="/api/documents/brief/comment"' in body
    response = _post(app, "/api/documents/brief/comment", {"section": "next-week", "body": "Ok"})
    assert json.loads(response.body)["ok"]
    (req,) = wake.pending(conn)
    assert "in the document “Brief”" in req["subject"]
    bad = _post(app, "/api/documents/brief/comment", {"section": "nope", "body": "x"})
    assert bad.status == 409 and "document brief has no section" in json.loads(bad.body)["error"]
    with pytest.raises(docs.DocError, match="document brief has no comment 999"):
        docs.resolve(conn, "brief", 999, "reply")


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
    assert [s["heading"] for s in docs.sections(row)] == ["Overview", "Status", "Details"]
    assert "Weekly brief</title>" not in json.dumps(docs.sections(row))
    assert ".callout" in row["styles"] and "rebeccapurple" in row["styles"]
    assert "<script" not in row["sections"] and "<script" not in row["styles"]

    body = _get(app, "/documents/weekly").body
    frames = _frames(body)
    assert len(frames) == 3
    for frame in frames:
        assert ".callout { border-left: 4px solid teal; }" in frame
        assert "<script" not in frame
    assert "<details><summary>Dates</summary>" in frames[2]
    # The sandbox is exactly as strict as for any proposal: no scripts.
    assert body.count('sandbox="allow-same-origin allow-top-navigation-by-user-activation"') == 3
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
