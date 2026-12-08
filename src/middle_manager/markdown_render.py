"""Untrusted Markdown as safe HTML, with the standard library only.

The Command Center shows Markdown that agents and workers wrote: documents,
reports, notes, routine views. :func:`render` turns the GitHub-flavored basics
into HTML: headings, paragraphs, bullet and numbered lists (nested, and task
items), tables with alignment, bold, italic, strikethrough, inline code, fenced
and indented code blocks, blockquotes, horizontal rules, links and hard line
breaks.

It is safe by construction rather than by cleaning afterwards. Every piece of
source text is escaped before it reaches the output, so raw HTML in the Markdown
shows as text and the only tags on the page are the ones this module writes. A
link is made only to an in-app path (``/...``, not ``//host``) or an ``https://``
page; any other target (``javascript:``, ``data:``, ``http:``) stays as the text
it was written as. Nothing here emits a script, an event handler or a style
other than a fixed table-cell alignment, so it works under the app's CSP.

That is what keeps a worker's text away from the installation's token. Every
Command Center page carries the token, and a page that renders a worker's
report or note is one script tag or event handler away from handing it over.
Emitting only this module's own tags, never anything taken from the source, is
the whole defense: keep it that way when adding a construct.

It is also quick on any input, because the text can be a worker's too. Bold and
strikethrough spans never reach past the next ``**``, ``__`` or ``~~``, so an
unclosed one is not rescanned to the end of the text; a line taken into a nested
list keeps its indent as a number, so each level costs the same whatever the
indent; nesting stops at :data:`_MAX_DEPTH`; and text longer than
:data:`MAX_CHARS` is shown escaped and unformatted, with one line saying so.

mm has no runtime package dependencies by design (see ``pyproject.toml``), which
is why this is a small renderer of its own rather than a library.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import NamedTuple

#: ``(url, label_html) -> html``: how one allowed link is shown.
LinkRule = Callable[[str, str], str]

#: Deeper nesting than this (``>>>>…`` or lists in lists) is shown as text.
_MAX_DEPTH = 24

#: Longer text than this is shown escaped and unformatted, with a line saying so.
MAX_CHARS = 200_000

#: How rendered Markdown sits in a section body: room between blocks, more above a
#: heading, and table cells that wrap between words rather than inside them (the
#: body's ``overflow-wrap: anywhere`` would let a column shrink to one letter).
CSS = """
.cc-section-body > * + * { margin-top: var(--ads-space-100); }
.cc-section-body > * + :is(h1, h2, h3, h4, h5, h6) { margin-top: var(--ads-space-300); }
.cc-section-body .ads-table :is(th, td) { overflow-wrap: break-word; }
"""

_SAFE_URL = re.compile(r"^(?:/(?![/\\])\S*|https://\S+)$")
_FENCE_OPEN = re.compile(r"^( {0,3})(`{3,}|~{3,})[ \t]*([^`]*?)[ \t]*$")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_HR = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_QUOTE = re.compile(r"^ {0,3}> ?(.*)$")
_ITEM = re.compile(r"^( {0,3})([-*+]|\d{1,9}[.)])(?:([ \t]+)(.*))?$")
_DELIM_CELL = re.compile(r"^:?-+:?$")
_TASK = re.compile(r"^\[([ xX])\][ \t]+")

_INLINE = re.compile(
    r"(?P<code>(?P<ticks>`+)(?P<body>.+?)(?<!`)(?P=ticks)(?!`))"
    r"|(?P<esc>\\[!-/:-@\[-`{-~])"
    r"|(?P<brk>\\\n)"
    r"|(?P<link>(?P<bang>!?)\[(?P<label>(?:[^\[\]\n\\]|\\.){1,300})\]"
    r"\((?P<url>[^\s()<>]*(?:\([^\s()<>]*\)[^\s()<>]*)*)(?:[ \t]+\"[^\"\n]*\")?\))"
    r"|(?P<auto><https://[^\s<>]+>)"
    r"|(?P<bare>https://[^\s<>()\[\]`]*[^\s<>()\[\]`.,;:!?'\"*_~])",
    re.S,
)
# A span stops at the next delimiter of its kind (``(?:(?!\*\*).)``), so an opener
# with no closer looks only as far as the next opener: linear, not quadratic.
_STRONG = re.compile(
    r"\*\*(?=\S)((?:(?!\*\*).)+?)(?<=\S)\*\*"
    r"|(?<![\w_])__(?=\S)((?:(?!__).)+?)(?<=\S)__(?![\w_])",
    re.S,
)
_EM = re.compile(
    r"(?<![*\w])\*(?=[^\s*])([^*]+?)(?<=[^\s*])\*(?![*\w])"
    r"|(?<![\w_])_(?=[^\s_])([^_]+?)(?<=[^\s_])_(?![\w_])"
)
_DEL = re.compile(r"(?<!~)~~(?=\S)((?:(?!~~).)+?)(?<=\S)~~(?!~)", re.S)
_HELD = re.compile(r"\x00(\d+)\x00")
#: What ``html.escape`` replaces, in its order (``&`` first).
_ENTITIES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"), ("'", "&#x27;"))


def default_link(url: str, label_html: str) -> str:
    return f'<a href="{html.escape(url)}" rel="noreferrer">{label_html}</a>'


def render(text: str, *, link: LinkRule = default_link, levels: tuple[int, int] = (1, 6)) -> str:
    """``text`` as safe HTML. ``levels`` clamps heading levels (low, high)."""
    text = text or ""
    if len(text) > MAX_CHARS:
        return (
            f"<p>This text is longer than {MAX_CHARS:,} characters, so it is shown as "
            f"written, without formatting.</p>\n"
            f'<pre class="ads-code"><code>{_escape(text)}</code></pre>'
        )
    lines = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return _Renderer(link, levels).blocks([_line(s) for s in lines.expandtabs(4).split("\n")], 0)


def _escape(text: str) -> str:
    """``html.escape(text)``, skipping characters that are not there.

    A replacement longer than the character costs a counting pass even when
    nothing matches; a membership test first keeps very long text cheap.
    """
    for char, entity in _ENTITIES:
        if char in text:
            text = text.replace(char, entity)
    return text


def inline(text: str, *, link: LinkRule = default_link) -> str:
    """One line of Markdown (emphasis, code, links) as safe HTML."""
    return _Renderer(link, (1, 6)).inline(text.replace("\x00", ""))


class _Line(NamedTuple):
    """One source line as its leading spaces and the rest.

    Taking a list item's indent off a nested line is then a subtraction rather
    than a copy of the line, so a list one step deeper on every line costs the
    same at each level instead of re-slicing every deeper line's indent.
    """

    indent: int
    rest: str  # the line after its leading spaces
    head: str  # the line as the block patterns see it: four spaces stand for any more

    def text(self, start: int = 0) -> str:
        """The line from column ``start`` on, as written."""
        if start <= self.indent:
            return " " * (self.indent - start) + self.rest
        return self.rest[start - self.indent :]

    def cut(self, start: int) -> _Line:
        """The line from column ``start`` on, as a line."""
        if start <= self.indent:
            return _spaced(self.indent - start, self.rest)
        return _line(self.rest[start - self.indent :])

    def blank(self) -> bool:
        return not self.rest.strip()


def _spaced(indent: int, rest: str) -> _Line:
    return _Line(indent, rest, " " * min(indent, 4) + rest if indent else rest)


def _line(text: str) -> _Line:
    rest = text.lstrip(" ")
    return _spaced(len(text) - len(rest), rest)


_BLANK = _line("")


def _cells(row: str) -> list[str]:
    """A table row's cells: split on ``|`` outside code spans and escapes."""
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    cells, cur, ticks, i = [], [], 0, 0
    while i < len(row):
        ch = row[i]
        if ch == "\\" and i + 1 < len(row) and row[i + 1] == "|":
            cur.append("|" if ticks else "\\|")
            i += 2
            continue
        if ch == "`":
            run = len(row[i:]) - len(row[i:].lstrip("`"))
            ticks = 0 if ticks == run else (ticks or run)
            cur.append("`" * run)
            i += run
            continue
        if ch == "|" and not ticks:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _alignments(line: str, count: int) -> list[str] | None:
    """The delimiter row's alignment per column, or None when it is not one."""
    if "-" not in line or ("|" not in line and count > 1):
        return None
    cells = _cells(line)
    if len(cells) != count or not all(_DELIM_CELL.match(c) for c in cells):
        return None
    out = []
    for c in cells:
        left, right = c.startswith(":"), c.endswith(":")
        out.append("center" if left and right else "right" if right else "left" if left else "")
    return out


class _Renderer:
    def __init__(self, link: LinkRule, levels: tuple[int, int]) -> None:
        self.link = link
        self.low, self.high = levels

    # ------------------------------------------------------------------ blocks

    def _table_at(self, lines: list[_Line], i: int) -> list[str] | None:
        if i + 1 >= len(lines) or "|" not in lines[i].rest or lines[i].indent > 3:
            return None
        return _alignments(lines[i + 1].rest, len(_cells(lines[i].rest)))

    def _interrupts(self, lines: list[_Line], i: int) -> bool:
        """Whether ``lines[i]`` starts a block that ends a paragraph."""
        line = lines[i].head
        if _ATX.match(line) or _FENCE_OPEN.match(line) or _HR.match(line) or _QUOTE.match(line):
            return True
        item = _ITEM.match(line)
        if item and (item.group(4) or "").strip():
            marker = item.group(2)
            if not marker[0].isdigit() or int(marker[:-1]) == 1:
                return True
        return self._table_at(lines, i) is not None

    def blocks(self, lines: list[_Line], depth: int, *, tight: bool = False) -> str:
        if depth > _MAX_DEPTH:
            body = "\n".join(ln.rest.strip() for ln in lines if not ln.blank())
            return f"<p>{html.escape(body)}</p>" if body else ""
        out: list[str] = []
        i, n = 0, len(lines)
        while i < n:
            line = lines[i].head
            if lines[i].blank():
                i += 1
                continue
            fence = _FENCE_OPEN.match(line)
            if fence and not (fence.group(2)[0] == "`" and "`" in fence.group(3)):
                i = self._fence(lines, i, fence, out)
                continue
            heading = _ATX.match(line)
            if heading:
                out.append(self._heading(len(heading.group(1)), heading.group(2) or ""))
                i += 1
                continue
            if _HR.match(line):
                out.append("<hr>")
                i += 1
                continue
            if _QUOTE.match(line):
                i = self._quote(lines, i, depth, out)
                continue
            if _ITEM.match(line):
                i = self._list(lines, i, depth, out)
                continue
            aligns = self._table_at(lines, i)
            if aligns is not None:
                i = self._table(lines, i, aligns, out)
                continue
            if lines[i].indent >= 4:
                i = self._indented_code(lines, i, out)
                continue
            i = self._paragraph(lines, i, out, tight)
        return "\n".join(out)

    def _heading(self, level: int, text: str) -> str:
        level = min(self.high, max(self.low, level))
        return f"<h{level}>{self.inline(text.strip())}</h{level}>"

    def _fence(self, lines: list[_Line], i: int, fence: re.Match[str], out: list[str]) -> int:
        lead, mark = len(fence.group(1)), fence.group(2)
        close = re.compile(rf"^ {{0,3}}{re.escape(mark[0])}{{{len(mark)},}}[ \t]*$")
        body: list[str] = []
        i += 1
        while i < len(lines) and not close.match(lines[i].head):
            line = lines[i]
            body.append(line.text(min(lead, line.indent)))
            i += 1
        code = html.escape("\n".join(body))
        out.append(f'<pre class="ads-code"><code>{code}</code></pre>')
        return i + 1

    def _indented_code(self, lines: list[_Line], i: int, out: list[str]) -> int:
        body: list[str] = []
        while i < len(lines) and (lines[i].blank() or lines[i].indent >= 4):
            body.append(lines[i].text(4))
            i += 1
        while body and not body[-1].strip():
            body.pop()
        out.append(f'<pre class="ads-code"><code>{html.escape(chr(10).join(body))}</code></pre>')
        return i

    def _paragraph(self, lines: list[_Line], i: int, out: list[str], tight: bool) -> int:
        para = [lines[i].rest.lstrip()]
        i += 1
        while i < len(lines) and not lines[i].blank():
            if _SETEXT.match(lines[i].head):
                level = 1 if lines[i].rest.strip()[0] == "=" else 2
                out.append(self._heading(level, " ".join(para)))
                return i + 1
            if self._interrupts(lines, i):
                break
            # Keep trailing spaces: two of them make a hard line break.
            para.append(lines[i].rest.lstrip())
            i += 1
        body = self.inline("\n".join(para).rstrip())
        out.append(body if tight else f"<p>{body}</p>")
        return i

    def _quote(self, lines: list[_Line], i: int, depth: int, out: list[str]) -> int:
        body: list[_Line] = []
        while i < len(lines):
            quoted = _QUOTE.match(lines[i].head)
            if quoted:
                body.append(_line(quoted.group(1)))
            elif (
                not lines[i].blank()
                and body
                and not body[-1].blank()
                and not self._interrupts(lines, i)
            ):
                body.append(lines[i])  # a lazy continuation of the quoted paragraph
            else:
                break
            i += 1
        out.append(f"<blockquote>{self.blocks(body, depth + 1)}</blockquote>")
        return i

    def _list(self, lines: list[_Line], i: int, depth: int, out: list[str]) -> int:
        first = _ITEM.match(lines[i].head)
        assert first is not None
        ordered = first.group(2)[0].isdigit()
        start = int(first.group(2)[:-1]) if ordered else 1
        items: list[list[_Line]] = []
        loose = False
        n = len(lines)
        while i < n:
            item = _ITEM.match(lines[i].head)
            if item is None or _HR.match(lines[i].head) or item.group(2)[0].isdigit() != ordered:
                break
            if items and lines[i - 1].blank():
                loose = True
            marker_end = len(item.group(1)) + len(item.group(2))
            gap = len(item.group(3) or " ")
            content = marker_end + (gap if gap <= 4 else 1)
            body = [_spaced(max(gap - 4, 0), item.group(4) or "")]
            i += 1
            while i < n:
                line = lines[i]
                if line.blank():
                    body.append(_BLANK)
                    i += 1
                    continue
                ind = line.indent
                if ind >= content:
                    body.append(line.cut(content))
                    i += 1
                    continue
                nested = _ITEM.match(line.head)
                if nested and not _HR.match(line.head):
                    if ind > len(item.group(1)):  # under this item, if not by its full width
                        body.append(line.cut(ind))
                        i += 1
                        continue
                    break
                if body[-1].blank() or self._interrupts(lines, i):
                    break
                body.append(_line(line.rest.strip()))  # a lazy continuation line
                i += 1
            while len(body) > 1 and body[-1].blank():
                body.pop()
            loose = loose or _has_inner_blank(body)
            items.append(body)
        rendered = []
        for body in items:
            task = _TASK.match(body[0].head)
            mark = ""
            if task:
                done = task.group(1) != " "
                mark = (
                    '<span aria-label="done">☑</span> '
                    if done
                    else '<span aria-label="not done">☐</span> '
                )
                body = [body[0].cut(task.end()), *body[1:]]
            rendered.append(f"<li>{mark}{self.blocks(body, depth + 1, tight=not loose)}</li>")
        tag = "ol" if ordered else "ul"
        attrs = f' start="{start}"' if ordered and start != 1 else ""
        out.append(f"<{tag}{attrs}>{''.join(rendered)}</{tag}>")
        return i

    def _table(self, lines: list[_Line], i: int, aligns: list[str], out: list[str]) -> int:
        def row(cells: list[str], tag: str) -> str:
            cells = (cells + [""] * len(aligns))[: len(aligns)]
            parts = []
            for cell, align in zip(cells, aligns, strict=True):
                style = f' style="text-align: {align}"' if align else ""
                parts.append(f"<{tag}{style}>{self.inline(cell)}</{tag}>")
            return f"<tr>{''.join(parts)}</tr>"

        head = row(_cells(lines[i].rest), "th")
        rows = []
        i += 2
        while i < len(lines) and not lines[i].blank() and not self._interrupts_table(lines, i):
            rows.append(row(_cells(lines[i].rest), "td"))
            i += 1
        body = f"<tbody>{''.join(rows)}</tbody>" if rows else ""
        out.append(
            f'<div class="ads-table-wrap"><table class="ads-table"><thead>{head}</thead>'
            f"{body}</table></div>"
        )
        return i

    def _interrupts_table(self, lines: list[_Line], i: int) -> bool:
        line = lines[i].head
        return bool(
            _ATX.match(line) or _FENCE_OPEN.match(line) or _QUOTE.match(line) or _HR.match(line)
        )

    # ------------------------------------------------------------------ inline

    def inline(self, text: str, *, links: bool = True) -> str:
        """``text`` as safe HTML; ``links=False`` inside a link's own label."""
        held: list[str] = []

        def hold(fragment: str) -> str:
            held.append(fragment)
            return f"\x00{len(held) - 1}\x00"

        def one(m: re.Match[str]) -> str:
            if m.group("code"):
                body = m.group("body").replace("\n", " ")
                if len(body) > 2 and body[0] == body[-1] == " " and body.strip():
                    body = body[1:-1]
                return hold(f"<code>{html.escape(body)}</code>")
            if m.group("esc"):
                return hold(html.escape(m.group("esc")[1]))
            if m.group("brk"):
                return hold("<br>\n")
            if not links:
                return hold(html.escape(m.group(0)))
            if m.group("link"):
                url = m.group("url")
                if not _SAFE_URL.match(url):
                    return hold(html.escape(m.group("link")))
                label = self.inline(m.group("label"), links=False)
                return hold(self.link(url, label))
            url = m.group("auto")[1:-1] if m.group("auto") else m.group("bare")
            return hold(self.link(url, html.escape(url)))

        out = html.escape(_INLINE.sub(one, text))
        out = _STRONG.sub(lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>", out)
        out = _EM.sub(lambda m: f"<em>{m.group(1) or m.group(2)}</em>", out)
        out = _DEL.sub(r"<del>\1</del>", out)
        out = re.sub(r" {2,}\n", "<br>\n", out)
        return _HELD.sub(lambda m: held[int(m.group(1))], out)


def _has_inner_blank(body: list[_Line]) -> bool:
    """A blank line between two of the item's own blocks (not inside a fence)."""
    fenced = False
    for n, line in enumerate(body):
        if _FENCE_OPEN.match(line.head):
            fenced = not fenced
        if fenced or not line.blank() or n + 1 >= len(body):
            continue
        after = body[n + 1]
        if not after.blank() and after.indent == 0 and not _ITEM.match(after.head):
            return True
    return False
