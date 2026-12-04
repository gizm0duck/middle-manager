"""Long lists, a page at a time.

A list page cuts its rows with :func:`paged` before doing any work per row, so a page
costs the same however long the record behind it grows, and shows :func:`nav` under
the list. The page number rides in the address (``?page=2``) beside the filters, which
every link keeps; a filter form leaves it out, so a new search starts at its top.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from middle_manager.command_center.web import Request, esc

#: Rows on one page of a list.
PAGE_SIZE = 50
#: Rows in a sidebar's list.
RAIL_SIZE = 30


@dataclass(frozen=True)
class Paged[T]:
    items: Sequence[T]
    page: int
    pages: int
    total: int
    first: int  # 1-based, for "51 to 100 of 387"
    last: int
    param: str = "page"


def window(
    req: Request, total: int, *, size: int = PAGE_SIZE, at: int | None = None, param: str = "page"
) -> Paged[None]:
    """Where the page asked for sits among ``total`` rows, for a query with an offset."""
    pages = max(1, -(-total // size))
    asked = req.query.get(param, "")
    if asked.isascii() and asked.isdigit() and len(asked) < 10:
        number = int(asked)
    else:
        number = at // size + 1 if at is not None else 1
    number = min(max(number, 1), pages)
    start = (number - 1) * size
    return Paged((), number, pages, total, min(start + 1, total), min(start + size, total), param)


def paged[T](
    req: Request,
    items: Sequence[T],
    *,
    size: int = PAGE_SIZE,
    at: int | None = None,
    param: str = "page",
) -> Paged[T]:
    """The rows on the page asked for, or on the page that holds row ``at``.

    ``at`` (an index) only decides when the address names no page. A page number that
    is not one, or is out of range, gives the nearest page there is.
    """
    w = window(req, len(items), size=size, at=at, param=param)
    return replace(w, items=items[max(w.first - 1, 0) : w.last])


def rail[T](req: Request, items: Sequence[T], *, at: int | None = None) -> Paged[T]:
    """A sidebar's rows, with a page number of their own: the page beside it may have one."""
    return paged(req, items, size=RAIL_SIZE, at=at, param="side")


def nav(req: Request, p: Paged, label: str = "Pages") -> str:
    """Previous, where you are, next: nothing at all when everything fits on one page."""
    if p.pages < 2:
        return ""

    def link(number: int, words: str, rel: str) -> str:
        if not 1 <= number <= p.pages:
            return f'<span aria-disabled="true">{words}</span>'
        query = {k: v for k, v in req.query.items() if k != p.param}
        query[p.param] = str(number)
        return f'<a href="{esc(req.path)}?{esc(urlencode(query))}" rel="{rel}">{words}</a>'

    return (
        f'<nav class="cc-pages" aria-label="{esc(label)}">{link(p.page - 1, "Previous", "prev")}'
        f"<span>{p.first} to {p.last} of {p.total}</span>"
        f"{link(p.page + 1, 'Next', 'next')}</nav>"
    )
