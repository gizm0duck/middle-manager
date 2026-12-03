"""Card HTML is reduced to formatting: nothing that runs, loads or escapes its box."""

from __future__ import annotations

import pytest

from middle_manager import safe_html


@pytest.mark.parametrize(
    "fragment",
    [
        "<p>Two <strong>bold</strong> <code>words</code></p>",
        '<div class="ads-table-wrap"><table><tr><td colspan="2">a</td></tr></table></div>',
        '<details open=""><summary>More</summary><ul><li>x</li></ul></details>',
        '<img src="data:image/png;base64,iVBORw0KGgo=" alt="After">',
        "a &lt; b &amp; c",
        "<p>one<br>two</p>",
    ],
)
def test_formatting_survives_unchanged(fragment) -> None:
    assert safe_html.clean(fragment) == fragment


def test_a_safe_link_is_kept_and_can_not_reach_back() -> None:
    assert safe_html.clean('<a href="/maps/launch">m</a>') == (
        '<a href="/maps/launch" rel="noopener noreferrer">m</a>'
    )


@pytest.mark.parametrize(
    "fragment",
    [
        "<script>alert(1)</script>",
        "<SCRIPT src=//evil.test/x.js></SCRIPT>",
        "<img src=x onerror=alert(1)>",
        "<svg onload=alert(1)><script>alert(1)</script></svg>",
        "<math><mtext><script>alert(1)</script></mtext></math>",
        '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
        '<a href="javascript:alert(1)">x</a>',
        '<a href="java\tscript:alert(1)">x</a>',
        '<a href="&#106;avascript:alert(1)">x</a>',
        '<a href="data:text/html,<script>alert(1)</script>">x</a>',
        '<img src="data:image/svg+xml;base64,PHN2Zz4=" onload="alert(1)">',
        '<p style="position:fixed" onclick="alert(1)">x</p>',
        '<form action="https://evil.test"><button formaction="/x">x</button></form>',
        '<meta http-equiv="refresh" content="0;url=https://evil.test">',
        '<base href="https://evil.test/">',
        "<style>@import 'https://evil.test/x.css'</style>",
        "<scr<script>ipt>alert(1)</scr</script>ipt>",
        '<p title="&quot;><script>alert(1)</script>">x</p>',
        "<!--><script>alert(1)</script>-->",
    ],
)
def test_anything_active_is_dropped(fragment) -> None:
    out = safe_html.clean(fragment)
    low = out.lower()
    for bad in ("<script", "<svg", "<iframe", "<form", "<button", "<style", "<base", "<meta"):
        assert bad not in low
    for bad in (" onerror=", " onload=", " onclick=", " style=", "javascript:", "evil.test"):
        assert bad not in low.replace("&quot;", "")
    assert "data:text" not in low and "svg+xml" not in low


def test_page_hooks_and_other_classes_are_dropped() -> None:
    out = safe_html.clean('<p id="x" name="y" data-answer="a" class="ads-muted deck-send">x</p>')
    assert out == '<p class="ads-muted">x</p>'


def test_it_can_not_close_what_it_did_not_open() -> None:
    assert safe_html.clean("</div></form><p>x") == "<p>x</p>"
    assert safe_html.clean("<b><i>x</b>") == "<b><i>x</i></b>"
    assert safe_html.clean("<p>a<script>b") == "<p>a</p>"
    assert safe_html.clean(None) == ""
