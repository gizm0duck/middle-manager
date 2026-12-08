"""Exports: a proposal or a map as one standalone HTML file, with none of the app around it."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from middle_manager import cli, deck
from middle_manager.command_center import docs, export, maps
from middle_manager.state import init_db
from test_maps import _decision_node, _spec

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def conn(mm_home):
    return init_db()


def _map(conn, **over) -> None:
    spec = _spec(**over)
    spec["nodes"].append(_decision_node())
    spec["nodes"][0]["links"] = [
        {"label": "Design doc", "url": "https://example.test/design"},
        {"label": "The proposal", "url": "/proposals/plan"},
    ]
    maps.add(conn, spec)


def _card(conn, key: str = "scope") -> None:
    deck.add_card(
        conn,
        key=key,
        title="Who can open a shared link?",
        body="<p>Workspace-wide is <b>simpler</b>.</p><p>Per-person is safer.</p>",
        options=[
            deck.Option("all", "Whole workspace", "Anyone in it"),
            deck.Option("some", "Only people I pick", "The sharer names them"),
        ],
        recommend="some",
    )


PLAN = """# Plan

## The plan
How it fits together: [the launch map](/maps/launch). The call: [who can open it](/#card=scope).
Earlier: [the old proposal](/proposals/old) and [history](/history/42).
Public: [design](https://example.test/design-note). Not this: [plain](http://example.test/x).

## Risks
The check is the long pole. The map again: [launch](/maps/launch). No such map: [gone](/maps/gone).
"""


def _doc(conn, text: str = PLAN, fmt: str = "markdown", key: str = "plan") -> None:
    docs.add(conn, key=key, title="Sharing plan", text=text, fmt=fmt)


def _everything(conn) -> None:
    _map(conn)
    _card(conn)
    _doc(conn)


def _frames(page: str, cls: str) -> list[str]:
    """The documents inside each ``srcdoc`` frame of a class, unescaped."""
    return [
        html.unescape(m.group(1))
        for m in re.finditer(rf'<iframe class="{cls}"[^>]*srcdoc="([^"]*)"', page)
    ]


# --------------------------------------------------------------------------- no app chrome


def test_the_export_carries_none_of_the_command_center(conn) -> None:
    _everything(conn)
    docs.add_comment(conn, "plan", "the-plan", "Private thought")
    page = export.export_doc(conn, "plan", now=NOW)
    every = page + "".join(_frames(page, "ex-map-frame"))
    for chrome in (
        "cc-bar",
        "cc-nav",
        "cc-brand",
        "cc-badge",
        "cc-notify",
        "data-notify",
        "mm-token",
        "mm-cursor",
        "/api/",
        "api/changes",
        "<form",
        "<textarea",
        "data-comment-form",
        "COMMAND CENTER",
        "Supervisor",
        'rel="icon"',
    ):
        assert chrome not in every, chrome
    assert "Private thought" not in every  # comments are off by default
    assert "Sharing plan" in page and "Exported from Middle Manager on 2026-12-01" in page
    assert "Revision 1" in page


def test_the_export_reaches_nothing_outside_the_file(conn) -> None:
    _everything(conn)
    page = export.export_doc(conn, "plan", now=NOW)
    every = html.unescape(page + "".join(_frames(page, "ex-map-frame")))
    assert not re.search(r"<script[^>]*\bsrc\s*=", every, re.I)
    assert not re.search(r"<link\b", every, re.I)
    assert "@import" not in every
    assert not re.search(r"url\(\s*['\"]?(?!#)", every)  # only in-document url(#marker)
    allowed = {
        "http://www.w3.org/2000/svg",  # the SVG namespace in the map script, not a request
        "https://example.test/design",
        "https://example.test/design-note",
        "http://example.test/x",  # an http link is not one: it stays as the words written
    }
    found = set(re.findall(r"https?://[^\s\"'<>)&]+", every))
    assert found <= allowed, found - allowed
    # Every https link is a link the content made, and opens in a new tab.
    for tag in re.findall(r"<a\b[^>]*href=\"https://[^>]*>", page):
        assert 'target="_blank"' in tag and "noopener" in tag
    # The page and every frame in it may load nothing from the network.
    assert "default-src 'none'" in export.CSP and "connect-src" not in export.CSP
    assert f'http-equiv="Content-Security-Policy" content="{html.escape(export.CSP)}"' in page


# --------------------------------------------------------------------------- links


def test_in_app_links_become_plain_text_and_https_links_stay(conn) -> None:
    _everything(conn)
    page = export.export_doc(conn, "plan", now=NOW)
    for gone in ('href="/proposals/old"', 'href="/history/42"', 'href="/maps/', 'href="/#card'):
        assert gone not in page
    assert "the old proposal" in page and "history" in page
    assert page.count("(in Middle Manager)") >= 3  # old proposal, history, the missing map
    assert "gone" in page and 'href="/maps/gone"' not in page
    assert '<a href="#map-launch">the launch map</a>' in page
    assert '<a href="#card-scope">who can open it</a>' in page
    assert (
        '<a href="https://example.test/design-note" target="_blank" '
        'rel="noopener noreferrer">design</a>' in page
    )
    assert 'href="http://' not in page and "[plain](http://example.test/x)" in page


# --------------------------------------------------------------------------- maps


def test_a_linked_map_is_embedded_once_read_only_with_its_script(conn) -> None:
    _everything(conn)
    page = export.export_doc(conn, "plan", now=NOW)
    frames = _frames(page, "ex-map-frame")
    assert len(frames) == 1 and page.count('id="map-launch"') == 1
    frame = frames[0]
    tag = re.search(r'<iframe class="ex-map-frame"[^>]*>', page).group(0)
    assert 'sandbox="allow-scripts' in tag and "allow-same-origin" not in tag
    assert 'id="mp-map"' in frame and 'id="mp-data"' in frame and "mp-walks" in frame
    assert "Show everything as a table" in frame
    data = re.search(r'<script type="application/json" id="mp-data">(.*?)</script>', frame, re.S)
    assert '"comments": false' in data.group(1) and '"static": true' in data.group(1)
    assert '"commentUrl": null' in data.group(1)
    assert "a comment box" not in frame and "changed since you last looked" not in frame
    # The in-app link on a node becomes text; the https one stays.
    assert 'href="/proposals/plan"' not in frame
    assert "The proposal" in frame and "(in Middle Manager)" in frame
    assert "addEventListener('message'" in page  # the page sizes the frame to the map


def test_no_maps_puts_a_table_of_the_pieces_in_place_of_the_map(conn) -> None:
    _everything(conn)
    page = export.export_doc(conn, "plan", embed_maps=False, now=NOW)
    assert (
        '<iframe class="ex-map-frame"' not in page
        and "createElementNS" not in page
        and 'id="mp-map"' not in page
    )
    figure = re.search(r'<figure class="ex-map" id="map-launch">(.*?)</figure>', page, re.S)
    table = figure.group(1)
    for text in ("Button", "Endpoint", "Check", "Rollout", "calls → Endpoint", "Front", "Ana"):
        assert text in table
    assert "All at once or ramp up?" in table  # the decision, linked to its static card


def test_a_map_exports_on_its_own(conn) -> None:
    _map(conn)
    page = export.export_map(conn, "launch", now=NOW)
    assert "<h1>The launch waits on one check</h1>" in page
    assert 'id="mp-map"' in page and "Exported from Middle Manager on 2026-12-01" in page
    assert "<form" not in page and "/api/" not in page and "mm-token" not in page
    assert 'href="/proposals/plan"' not in page
    assert '<section class="ads-card" id="card-map-launch-rollout">' in page
    assert "Not answered yet." in page


# --------------------------------------------------------------------------- decisions


def _decision(page: str, key: str) -> str:
    return re.search(rf'<section class="ads-card" id="card-{key}">(.*?)</section>', page, re.S)[1]


def test_decisions_are_static_text_open_or_answered(conn) -> None:
    _everything(conn)
    page = export.export_doc(conn, "plan", now=NOW)
    card = _decision(page, "scope")
    assert "Who can open a shared link?" in card
    assert "Workspace-wide is simpler. Per-person is safer." in card  # tags go, words stay
    assert "Only people I pick" in card and "Recommended" in card
    assert card.index("Only people I pick") < card.index("Recommended")
    assert "Not answered yet." in card
    assert "<form" not in card and "<button" not in card and "<input" not in card
    # The map's own decision is listed too.
    assert "All at once or ramp up?" in _decision(page, "map-launch-rollout")

    deck.answer(conn, "scope", action="answer", value="some")
    deck.answer(conn, maps.card_key("launch", "rollout"), action="written", written="Ramp slowly")
    page = export.export_doc(conn, "plan", now=NOW)
    assert "Answered: Only people I pick" in _decision(page, "scope")
    assert "Answered: Ramp slowly" in _decision(page, "map-launch-rollout")


# --------------------------------------------------------------------------- comments


def test_with_comments_shows_comments_and_replies_read_only(conn) -> None:
    _everything(conn)
    first = docs.add_comment(conn, "plan", "the-plan", "Is the map current?")
    docs.add_comment(conn, "plan", "risks", "What about the trial?")
    docs.resolve(conn, "plan", first, "Yes, revised this morning.")
    page = export.export_doc(conn, "plan", comments=True, now=NOW)
    assert "Is the map current?" in page and "Yes, revised this morning." in page
    assert "What about the trial?" in page and "No reply yet" in page
    assert "<form" not in page and "<textarea" not in page
    plan = re.search(r'<section class="ads-card" id="the-plan">(.*?)<section', page, re.S)[1]
    assert "Is the map current?" in plan and "What about the trial?" not in plan


# --------------------------------------------------------------------------- safety


def test_hostile_text_from_state_is_escaped(conn) -> None:
    deck.add_card(
        conn,
        key="evil",
        title=HOSTILE,
        body=HOSTILE,
        options=[deck.Option("a", HOSTILE, HOSTILE), deck.Option("b", "B")],
        recommend="a",
    )
    text = (
        f'## {HOSTILE}\n{HOSTILE} [x](/#card=evil) [y](https://example.test/a"onclick=alert(1))\n'
    )
    docs.add(conn, key="evil", title=HOSTILE, text=text, fmt="markdown")
    comment = docs.add_comment(
        conn, "evil", docs.sections(docs.get(conn, "evil"))[0]["slug"], HOSTILE
    )
    docs.resolve(conn, "evil", comment, HOSTILE)
    page = export.export_doc(conn, "evil", comments=True, now=NOW)
    assert "<script>alert" not in page and "<img src=x" not in page
    assert '"onclick' not in page
    assert page.count("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;") >= 4


def test_an_html_section_is_framed_with_no_scripts(conn) -> None:
    _map(conn)
    body = (
        "<section><h2>Rich</h2><p>See <a href='/maps/launch'>the map</a>, "
        '<a href="https://example.test/x">this</a> and <a href="/history">history</a>.</p>'
        '<img src="https://example.test/pixel.png"><script>document.title="owned"</script>'
        "<form action='/api/x'><input></form></section>"
    )
    _doc(conn, body, "html", key="rich")
    page = export.export_doc(conn, "rich", now=NOW)
    # Nothing of the section's markup is live on the page itself.
    assert "<script>document.title" not in page and "<form action" not in page
    frames = _frames(page, "ex-frame")
    assert len(frames) == 1
    tag = re.search(r'<iframe class="ex-frame"[^>]*>', page).group(0)
    sandbox = re.search(r'sandbox="([^"]*)"', tag).group(1).split()
    assert "allow-scripts" not in sandbox and "allow-forms" not in sandbox
    assert "allow-top-navigation" not in " ".join(sandbox)
    inner = frames[0]
    assert "the map <span" in inner and "(map below)" in inner
    assert 'href="/history"' not in inner and "(in Middle Manager)" in inner
    assert 'href="https://example.test/x" target="_blank"' in inner
    # The linked map still lands after the section; the image is never fetched (CSP).
    assert 'id="map-launch"' in page and "img-src data:" in export.CSP


def test_the_installation_stylesheet_override_is_inlined(conn, mm_home) -> None:
    _doc(conn)
    (mm_home / "review-surfaces").mkdir(parents=True)
    (mm_home / "review-surfaces" / "style.css").write_text(".house-override { color: teal; }")
    page = export.export_doc(conn, "plan", now=NOW)
    assert ".house-override { color: teal; }" in page
    assert "--ads-color-text" in page  # the house sheet itself
    assert "prefers-color-scheme: dark" in page  # and its dark theme


# --------------------------------------------------------------------------- commands


def test_the_commands_write_to_the_default_path_or_out(conn, mm_home, tmp_path, capsys) -> None:
    _everything(conn)
    assert cli.main(["doc", "export", "plan"]) == 0
    path = mm_home / "exports" / "plan.html"
    assert path.is_file() and str(path) in capsys.readouterr().out
    assert '<iframe class="ex-map-frame"' in path.read_text()

    out = tmp_path / "share" / "plan.html"
    assert (
        cli.main(["doc", "export", "plan", "--out", str(out), "--no-maps", "--with-comments"]) == 0
    )
    assert out.is_file() and '<iframe class="ex-map-frame"' not in out.read_text()

    assert cli.main(["map", "export", "launch"]) == 0
    assert (mm_home / "exports" / "maps" / "launch.html").is_file()

    assert cli.main(["doc", "export", "nothing"]) == 1
    assert cli.main(["map", "export", "nothing"]) == 1
    assert "no map 'nothing'" in capsys.readouterr().err


def test_the_export_skill_is_general_and_names_the_commands() -> None:
    skill = (ROOT / ".agents" / "skills" / "export-proposals" / "SKILL.md").read_text()
    assert skill.startswith("---\nname: export-proposals\n")
    for text in ("mm doc export", "mm map export", "--with-comments", "--no-maps", "confirm"):
        assert text in skill
    link = ROOT / ".claude" / "skills" / "export-proposals"
    assert link.is_symlink() and (link / "SKILL.md").is_file()


def test_an_exported_markdown_proposal_keeps_its_formatting(conn) -> None:
    text = (
        "## Options\n| Option | Notes |\n|---|:-:|\n| [old](/proposals/old) | *fine* |\n\n"
        "- [design](https://example.test/d)\n- [bad](javascript:alert(1))\n\n"
        "```\n<script>x</script>\n```\n> quoted\n"
    )
    _doc(conn, text=text)
    page = export.export_doc(conn, "plan", now=NOW)
    assert '<table class="ads-table">' in page and "<em>fine</em>" in page
    # The export's own link rule still applies inside a table and a list.
    assert 'href="/proposals/old"' not in page and "(in Middle Manager)" in page
    assert '<a href="https://example.test/d" target="_blank"' in page
    assert "javascript:alert(1)" in page and 'href="javascript' not in page
    assert '<pre class="ads-code"><code>&lt;script&gt;' in page
    assert "<blockquote><p>quoted</p></blockquote>" in page
