"""Reduce HTML the manager wrote to formatting only, before it joins a live page.

A card's body is HTML the manager authored, but the words in it often come from
elsewhere: a ticket, a pull request, a worker's note. The Command Center inserts
it into the same page that answers cards, so anything active in it could answer
for the user. :func:`clean` keeps an allowlist of formatting elements and
attributes and drops everything else. Text is always escaped again on the way out.

The page's content security policy is the second wall: only scripts carrying the
response's nonce run (see ``command_center/server.py``).
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

# fmt: off
_TAGS = frozenset((
    "a", "abbr", "b", "blockquote", "br", "caption", "code", "col", "colgroup", "dd", "del",
    "details", "div", "dl", "dt", "em", "figcaption", "figure", "h2", "h3", "h4", "h5", "h6",
    "hr", "i", "img", "ins", "kbd", "li", "mark", "ol", "p", "pre", "s", "samp", "small",
    "span", "strong", "sub", "summary", "sup", "table", "tbody", "td", "tfoot", "th", "thead",
    "tr", "u", "ul",
))
# fmt: on
_VOID = frozenset(("br", "col", "hr", "img"))
#: Elements dropped with everything inside them.
# fmt: off
_DROPPED = frozenset((
    "script", "style", "template", "noscript", "iframe", "object", "embed", "svg", "math",
    "textarea", "select", "title", "head", "xmp", "noembed", "noframes", "plaintext",
))
# fmt: on
_ATTRS = {
    "a": frozenset(("href",)),
    "img": frozenset(("src", "alt", "width", "height")),
    "td": frozenset(("colspan", "rowspan")),
    "th": frozenset(("colspan", "rowspan", "scope")),
    "ol": frozenset(("start",)),
    "details": frozenset(("open",)),
}
_ANYWHERE = frozenset(("class", "title"))
#: Only the house design's own classes: a page script finds its controls by others.
_CLASS = re.compile(r"^ads-[a-z0-9_-]+$")
_HREF = re.compile(r"^(?:https?://|mailto:|#|/(?![/\\]))", re.I)
_IMAGE = re.compile(r"^data:image/(?:png|jpeg|gif|webp);base64,[a-z0-9+/=\s]+$", re.I)
_HIDDEN = re.compile(r"[\x00-\x20\x7f]+")


def _value(tag: str, name: str, value: str | None) -> str | None:
    """The attribute's safe value, or ``None`` to drop it."""
    if name not in _ANYWHERE and name not in _ATTRS.get(tag, ()):
        return None
    value = value or ""
    if name == "class":
        kept = [c for c in value.split() if _CLASS.match(c)]
        return " ".join(kept) or None
    if name == "href":
        # A browser ignores control characters and spaces inside a scheme.
        target = _HIDDEN.sub("", value)
        return target if _HREF.match(target) else None
    if name == "src":
        return value if _IMAGE.match(value) else None
    return value


class _Cleaner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._open: list[str] = []
        self._dropping: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROPPED:
            self._dropping.append(tag)
            return
        if self._dropping or tag not in _TAGS:
            return
        parts = [tag]
        for name, value in attrs:
            safe = _value(tag, name, value)
            if safe is not None:
                parts.append(f'{name}="{html.escape(safe)}"')
        if tag == "a":
            parts.append('rel="noopener noreferrer"')
        self.out.append(f"<{' '.join(parts)}>")
        if tag not in _VOID:
            self._open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # HTML ignores the slash on anything but a void element.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._dropping:
            if tag in self._dropping:
                while self._dropping.pop() != tag:
                    pass
            return
        # Never close an element the surrounding page opened.
        if tag in self._open:
            while True:
                last = self._open.pop()
                self.out.append(f"</{last}>")
                if last == tag:
                    return

    def handle_data(self, data: str) -> None:
        if not self._dropping:
            self.out.append(html.escape(data))

    def finish(self) -> str:
        self.close()
        while self._open:
            self.out.append(f"</{self._open.pop()}>")
        return "".join(self.out)


def clean(text: str | None) -> str:
    """``text`` as balanced HTML holding only formatting: nothing that runs or loads."""
    cleaner = _Cleaner()
    cleaner.feed(text or "")
    return cleaner.finish()
