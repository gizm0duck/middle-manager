"""Markdown as safe HTML: each GitHub-flavored construct, and the safety rules."""

from __future__ import annotations

import time

import pytest

from middle_manager.markdown_render import MAX_CHARS, inline, render


def test_headings_atx_and_setext_with_inline_markup() -> None:
    out = render("# One\n## Two **b** ##\n###### Six\n#not a heading\n\nTitle\n===\nSub\n---")
    assert "<h1>One</h1>" in out
    assert "<h2>Two <strong>b</strong></h2>" in out
    assert "<h6>Six</h6>" in out
    assert "<p>#not a heading</p>" in out
    assert "<h1>Title</h1>" in out and "<h2>Sub</h2>" in out


def test_heading_levels_can_be_clamped() -> None:
    assert render("# A\n#### B\n###### C", levels=(2, 3)) == "<h2>A</h2>\n<h3>B</h3>\n<h3>C</h3>"


def test_paragraphs_split_on_blank_lines_and_soft_breaks_stay_in_one() -> None:
    assert render("one\ntwo\n\nthree") == "<p>one\ntwo</p>\n<p>three</p>"


def test_hard_line_breaks_by_two_spaces_or_a_backslash() -> None:
    assert render("one  \ntwo\\\nthree") == "<p>one<br>\ntwo<br>\nthree</p>"


def test_emphasis_strong_strikethrough_and_inline_code() -> None:
    out = inline("*a* _b_ **c** __d__ ~~e~~ `f **g** <h>` snake_case_name 2*3*4")
    assert out == (
        "<em>a</em> <em>b</em> <strong>c</strong> <strong>d</strong> <del>e</del> "
        "<code>f **g** &lt;h&gt;</code> snake_case_name 2*3*4"
    )


def test_backslash_escapes_keep_the_character() -> None:
    assert inline(r"\*not em\* and \[x\](/y)") == "*not em* and [x](/y)"


def test_bullet_lists_nest_and_tight_items_have_no_paragraphs() -> None:
    out = render("- a\n- b\n  - b1\n    - b1a\n* c")
    assert out.startswith("<ul><li>a</li><li>b\n<ul><li>b1\n<ul><li>b1a</li></ul></li></ul></li>")
    assert "<li>c</li>" in out


def test_numbered_lists_keep_their_start_and_nest_under_short_indents() -> None:
    out = render("3. three\n4. four\n  - under four\n\n1. new")
    assert out.startswith('<ol start="3">')
    assert "<li><p>four</p>\n<ul><li>under four</li></ul></li>" in out
    assert out.count("<ol") == 1 and "<li><p>new</p></li>" in out  # loose: a blank between


def test_a_paragraph_then_a_list_with_no_blank_line_between() -> None:
    assert render("Steps:\n1. one\n2. two") == "<p>Steps:</p>\n<ol><li>one</li><li>two</li></ol>"


def test_a_list_item_continues_on_indented_and_lazy_lines() -> None:
    assert render("- one\n  more\nlazy\n- two") == "<ul><li>one\nmore\nlazy</li><li>two</li></ul>"


def test_task_list_items() -> None:
    out = render("- [x] done\n- [ ] open")
    assert '<li><span aria-label="done">☑</span> done</li>' in out
    assert '<li><span aria-label="not done">☐</span> open</li>' in out


def test_tables_with_alignment_inline_markup_and_escaped_pipes() -> None:
    out = render(
        "| Left | Center | Right | None |\n|:-----|:------:|------:|------|\n"
        "| **a** | `x|y` | 3 \\| 4 | |\n| short |"
    )
    assert out.startswith('<div class="ads-table-wrap"><table class="ads-table"><thead><tr>')
    assert '<th style="text-align: left">Left</th>' in out
    assert '<th style="text-align: center">Center</th>' in out
    assert '<th style="text-align: right">Right</th>' in out
    assert "<th>None</th>" in out
    assert '<td style="text-align: left"><strong>a</strong></td>' in out
    assert "<code>x|y</code>" in out and ">3 | 4</td>" in out
    # A short row is padded to the header's width.
    assert out.count("<td") == 8


def test_a_table_needs_its_delimiter_row() -> None:
    assert "<table" not in render("| a | b |\n| c | d |")
    assert "<table" not in render("a | b\n--- | --- | ---")


def test_fenced_code_keeps_its_text_and_hides_markdown_inside() -> None:
    out = render("```python\n<b>x</b> & **y**\n## not a heading\n\n  indented\n```\nafter")
    assert out == (
        '<pre class="ads-code"><code>&lt;b&gt;x&lt;/b&gt; &amp; **y**\n## not a heading\n\n'
        "  indented</code></pre>\n<p>after</p>"
    )
    assert render("~~~\nopen to the end").startswith('<pre class="ads-code"><code>open')


def test_indented_code_block() -> None:
    assert render("    code <x>\n    more") == (
        '<pre class="ads-code"><code>code &lt;x&gt;\nmore</code></pre>'
    )


def test_blockquotes_nest_and_hold_other_blocks() -> None:
    out = render("> one **b**\nlazy\n>\n> - item\n>> deeper")
    assert out.startswith("<blockquote><p>one <strong>b</strong>\nlazy</p>")
    assert "<ul><li>item</li></ul>" in out
    assert "<blockquote><p>deeper</p></blockquote></blockquote>" in out


def test_horizontal_rules() -> None:
    assert render("a\n\n---\n\n***\n_ _ _") == "<p>a</p>\n<hr>\n<hr>\n<hr>"


def test_links_in_app_and_https_and_autolinks() -> None:
    assert inline("[the plan](/proposals/plan)") == (
        '<a href="/proposals/plan" rel="noreferrer">the plan</a>'
    )
    assert inline('[**doc**](https://example.test/a_(b) "title")') == (
        '<a href="https://example.test/a_(b)" rel="noreferrer"><strong>doc</strong></a>'
    )
    assert inline("see https://example.test/x.") == (
        'see <a href="https://example.test/x" rel="noreferrer">https://example.test/x</a>.'
    )
    assert inline("<https://example.test/y>") == (
        '<a href="https://example.test/y" rel="noreferrer">https://example.test/y</a>'
    )
    # A link's label never holds a second link.
    assert inline("[https://example.test](https://example.test)").count("<a ") == 1


def test_a_link_rule_decides_how_each_link_shows() -> None:
    out = render("[a](/x) and [b](https://example.test)", link=lambda url, label: f"{label}<{url}>")
    assert out == "<p>a</x> and b<https://example.test></p>"


# --------------------------------------------------------------------------- safety


@pytest.mark.parametrize(
    "source",
    [
        "<script>alert(1)</script>",
        '<img src=x onerror="alert(1)">',
        "<div onclick=alert(1)>hi</div>",
        "| <script>x</script> |\n|---|\n| <b>y</b> |",
        "> <iframe src=//evil.test></iframe>",
        "- <style>body{}</style>",
        "# <svg onload=alert(1)>",
        "`</code><script>x</script>`",
    ],
)
def test_raw_html_in_markdown_stays_text(source: str) -> None:
    out = render(source)
    for tag in ("<script", "<img", "<div onclick", "<iframe", "<style", "<svg", "<b>"):
        assert tag not in out
    assert "&lt;" in out


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,x",
        "http://example.test/",
        "//evil.test/x",
        "/\\evil.test",
        "vbscript:x",
        "relative/path",
    ],
)
def test_links_to_anything_but_the_app_or_https_stay_text(url: str) -> None:
    out = render(f"[click]({url}) ![pic]({url})")
    assert "<a " not in out and "href" not in out
    assert "[click]" in out


def test_quotes_in_a_url_cannot_break_out_of_the_attribute() -> None:
    out = inline('[x](https://example.test/"onmouseover="alert(1))')
    assert 'onmouseover="' not in out


def test_hostile_nesting_does_not_crash() -> None:
    out = render(">" * 5000 + " deep\n" + "- " * 3000 + "x")
    assert "deep" in out and "<script" not in out


def test_nul_characters_cannot_forge_a_held_fragment() -> None:
    assert render("\x000\x00 `<b>`") == "<p>0 <code>&lt;b&gt;</code></p>"


# --------------------------------------------------------------------------- speed


def test_render_time_is_bounded_on_hostile_input() -> None:
    # The first two took about 20 seconds at 32,000 repeats before: an unclosed ``**``
    # or ``~~`` rescanned the rest of the text from every opener. A list one step
    # deeper on every line re-sliced every deeper line at each level; it is timed
    # just under the size limit (formatted) and just over it (shown as written).
    def staircase(lines: int) -> str:
        return "".join(" " * (2 * i) + "- x\n" for i in range(lines))

    under, over = staircase(445), staircase(448)
    assert len(under) < MAX_CHARS < len(over)
    hostile = {
        "unclosed bold": "**a " * 32_000,
        "unclosed strikethrough": "~~a " * 32_000,
        "a list one step deeper on every line, under the limit": under,
        "the same list, over the limit": over,
    }
    for name, source in hostile.items():
        started = time.perf_counter()
        out = render(source)
        assert time.perf_counter() - started < 1.0, name
        assert ("without formatting" in out) == (source is over), name


def test_bounded_spans_still_close_where_they_should() -> None:
    assert inline("**a *b* c** ~~d `**` e~~ __f__") == (
        "<strong>a <em>b</em> c</strong> <del>d <code>**</code> e</del> <strong>f</strong>"
    )
    assert inline("**open **closed**") == "**open <strong>closed</strong>"
    assert inline("~~~~~") == "~~~~~"


def test_a_deep_list_under_the_size_limit_is_still_formatted() -> None:
    source = "".join(" " * (2 * i) + f"- level {i}\n" for i in range(30))
    out = render(source)
    assert len(source) < MAX_CHARS
    assert out.count("<ul>") == 25  # nesting stops at its cap; the rest is text
    assert "level 29" in out


def test_text_over_the_size_limit_shows_escaped_and_unformatted() -> None:
    source = "**bold** <script>x</script>\n" * (MAX_CHARS // 20)
    out = render(source)
    note, _, body = out.partition("\n")
    assert note == (
        f"<p>This text is longer than {MAX_CHARS:,} characters, so it is shown as "
        "written, without formatting.</p>"
    )
    assert body.startswith('<pre class="ads-code"><code>**bold** &lt;script&gt;x&lt;/script&gt;\n')
    assert "<strong>" not in out and "<script" not in out
    assert render("**bold**" + " " * (MAX_CHARS - 8)).startswith("<p><strong>bold</strong>")
