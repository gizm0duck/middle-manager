"""The Answered view of Your desk: what the user said, and what the manager did with it.

Every card the user answered, declined or put aside, newest first, with the option
they picked (its label), their own words or note, when they answered, where the
card came from (a map node, a plan, a merge card, or one the manager wrote), and
its *pickup*: the browser request the answer raised (``wake``), so the user sees
whether the manager has seen it yet and, once it acks it with ``mm app ack ID
--note``, what it did.

The deck header also says when answers are read (:func:`pickup_line`): at the
manager's next check-in, judged from when it last checked in and ``[app]
check_minutes``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

from middle_manager import deck
from middle_manager.command_center import paging, wake
from middle_manager.command_center.web import (
    Request,
    Response,
    esc,
    page,
    register_route,
    time_tag,
)

#: Card statuses the Answered view lists, with the words the user sees.
STATUS_WORDS = {"answered": "Answered", "declined": "Declined", "put_aside": "Put aside"}
#: Pickup states, in the order the request moves through them.
PICKUP_WORDS = {
    "waiting": "Waiting for pickup",
    "seen": "Seen, not handled yet",
    "handled": "Handled",
    "direct": "Given to the manager directly",
}
PATH = "/answered"


@dataclass(frozen=True)
class Pickup:
    """How far the manager got with the request an answer raised."""

    state: str  # one of PICKUP_WORDS
    seen_at: str | None = None
    handled_at: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class AnsweredCard:
    key: str
    title: str
    status: str
    #: What the user said: the option's label, their own words, "Declined" or "Put aside".
    said: str
    written: bool
    note: str | None
    answered_at: str | None
    source: str
    link: str | None
    pickup: Pickup

    @property
    def anchor(self) -> str:
        return "answered-" + self.key

    def words(self) -> str:
        """Everything a search matches against."""
        return " ".join(
            x for x in (self.title, self.said, self.note, self.pickup.note, self.source) if x
        ).lower()


def anchor_href(key: str) -> str:
    """The link to one card in the Answered view (the toast after answering uses it).

    A card just answered is on the first page. A link to an older one adds ``?card=``,
    which opens the page that holds it (see :func:`_answered_page`).
    """
    return f"{PATH}#answered-{quote(key, safe=':/')}"


def _pickups(conn: sqlite3.Connection) -> dict[str, Pickup]:
    """Each card's latest answer request, as a pickup state."""
    out: dict[str, Pickup] = {}
    rows = conn.execute(
        "SELECT payload, seen_at, handled_at, handled_note FROM app_requests "
        "WHERE kind = ? ORDER BY id",
        (wake.CARD_ANSWERED,),
    ).fetchall()
    for row in rows:
        try:
            key = str(json.loads(row["payload"] or "{}").get("card") or "")
        except ValueError:
            continue
        if not key:
            continue
        if row["handled_at"]:
            state = "handled"
        elif row["seen_at"]:
            state = "seen"
        else:
            state = "waiting"
        out[key] = Pickup(state, row["seen_at"], row["handled_at"], row["handled_note"])
    return out


def _label(row: sqlite3.Row) -> str:
    if row["status"] == "declined":
        return "Declined"
    if row["status"] == "put_aside":
        return "Put aside"
    if row["written"]:
        return row["written"]
    try:
        options = json.loads(row["options"] or "[]")
    except ValueError:
        options = []
    label = next((o.get("label") for o in options if o.get("value") == row["answer"]), None)
    return str(label or row["answer"] or "Answered")


class _Sources:
    """Where each card came from, looked up once per page."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._maps: dict[str, dict[str, Any] | None] = {}
        self._plans: dict[str, str | None] = {}

    def _map(self, key: str) -> dict[str, Any] | None:
        if key not in self._maps:
            row = self.conn.execute("SELECT spec FROM maps WHERE key = ?", (key,)).fetchone()
            self._maps[key] = json.loads(row["spec"]) if row else None
        return self._maps[key]

    def _plan(self, key: str) -> str | None:
        if key not in self._plans:
            row = self.conn.execute("SELECT title FROM plans WHERE key = ?", (key,)).fetchone()
            self._plans[key] = row["title"] if row else None
        return self._plans[key]

    def of(self, row: sqlite3.Row) -> tuple[str, str | None]:
        """The source in words and the link back to it, if it has a page."""
        from middle_manager import merge_card, plan_parts
        from middle_manager.command_center import maps

        key = row["key"]
        task = f"/history/task/{int(row['task_id'])}" if row["task_id"] is not None else None
        if key.startswith("map:") and key.count(":") >= 2:
            _, map_key, node_id = key.split(":", 2)
            spec = self._map(map_key)
            if spec is None:
                return f"A map that is gone ({map_key})", None
            node = next((n for n in spec.get("nodes", []) if n.get("id") == node_id), None)
            where = f"Map: {spec.get('title', map_key)}"
            if node is not None:
                where += f" · {node.get('title', node_id)}"
            return where, maps.node_url(map_key, node_id)
        if key.startswith(plan_parts.STEP_PREFIX):
            plan_key = key[len(plan_parts.STEP_PREFIX) :].split(":", 1)[0]
            return f"A step from the plan to {self._plan(plan_key) or plan_key}", task
        if key.startswith(plan_parts.PREFIX):
            plan_key = key[len(plan_parts.PREFIX) :]
            return f"Plan: {self._plan(plan_key) or plan_key}", task
        if key.startswith(merge_card.PREFIX):
            task_id = key[len(merge_card.PREFIX) :]
            link = f"/history/task/{task_id}" if task_id.isdigit() else task
            return f"Merge card for task {task_id}", link
        if key.startswith("todo:"):
            return "A to-do blocked on you", task
        if key.startswith("assessment:"):
            return "A performance review", task
        return "A card from the manager", task


def answered_cards(conn: sqlite3.Connection) -> list[AnsweredCard]:
    """Every card the user answered, declined or put aside, newest first."""
    marks = ",".join("?" for _ in STATUS_WORDS)
    rows = conn.execute(
        f"SELECT * FROM cards WHERE status IN ({marks}) "
        "ORDER BY COALESCE(answered_at, updated_at) DESC, id DESC",
        tuple(STATUS_WORDS),
    ).fetchall()
    pickups = _pickups(conn)
    sources = _Sources(conn)
    out = []
    for row in rows:
        source, link = sources.of(row)
        out.append(
            AnsweredCard(
                key=row["key"],
                title=row["title"],
                status=row["status"],
                said=_label(row),
                written=bool(row["written"]) and row["status"] == "answered",
                note=row["note"],
                answered_at=row["answered_at"] or row["updated_at"],
                source=source,
                link=link,
                pickup=pickups.get(row["key"], Pickup("direct")),
            )
        )
    return out


def answered_count(conn: sqlite3.Connection) -> int:
    marks = ",".join("?" for _ in STATUS_WORDS)
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM cards WHERE status IN ({marks})", tuple(STATUS_WORDS)
        ).fetchone()[0]
    )


# --------------------------------------------------------------------------- rendering


def _at(value: str | None, now: datetime) -> str:
    """ "2026-12-01 14:05 UTC (3 min ago)" as a ``<time>``."""
    at = wake.parse_time(value)
    if at is None:
        return "an unknown time"
    return (
        f'<time datetime="{esc(at.isoformat())}">{esc(at.strftime("%Y-%m-%d %H:%M UTC"))}</time>'
        f" ({esc(wake.ago((now - at).total_seconds()))})"
    )


def pickup_html(p: Pickup, now: datetime) -> str:
    if p.state == "handled":
        note = f": {esc(p.note)}" if p.note else ". The manager didn't say what it did."
        return (
            '<div class="cc-pickup cc-pickup--handled" data-pickup="handled">'
            '<span class="ads-lozenge ads-lozenge--success">Handled</span> '
            f"Handled at {_at(p.handled_at, now)}{note}</div>"
        )
    if p.state == "seen":
        return (
            '<div class="cc-pickup" data-pickup="seen">'
            '<span class="ads-lozenge ads-lozenge--inprogress">Seen</span> '
            f"Seen by the manager at {_at(p.seen_at, now)}; not handled yet.</div>"
        )
    if p.state == "waiting":
        return (
            '<div class="cc-pickup" data-pickup="waiting">'
            '<span class="ads-lozenge ads-lozenge--moved">Waiting</span> '
            "Waiting for the manager to pick it up.</div>"
        )
    return (
        '<div class="cc-pickup" data-pickup="direct"><span class="ads-lozenge">Direct</span> '
        "Given to the manager directly, so there was nothing to pick up.</div>"
    )


def _item_html(c: AnsweredCard, now: datetime) -> str:
    tone = {"answered": "success", "declined": "removed", "put_aside": "moved"}[c.status]
    if c.status == "answered":
        said = (
            f'<p class="cc-said"><span class="ads-label">Your words</span> “{esc(c.said)}”</p>'
            if c.written
            else f'<p class="cc-said"><span class="ads-label">You picked</span> '
            f"<strong>{esc(c.said)}</strong></p>"
        )
    else:
        said = ""
    note = (
        f'<p class="cc-said"><span class="ads-label">Your note</span> {esc(c.note)}</p>'
        if c.note
        else ""
    )
    source = f'<a href="{esc(c.link)}">{esc(c.source)}</a>' if c.link else esc(c.source)
    return (
        f'<li class="cc-answered" id="{esc(c.anchor)}" data-key="{esc(c.key)}" '
        f'data-status="{esc(c.status)}">'
        f'<h2 class="cc-answered__q">{esc(deck.heading(c.title))}</h2>'
        f'<div class="ads-row"><span class="ads-lozenge ads-lozenge--{tone}">'
        f"{esc(STATUS_WORDS[c.status])}</span>"
        f'<span class="cc-item__meta">{time_tag(c.answered_at, now)} · {source}</span></div>'
        f"{said}{note}"
        f"{pickup_html(c.pickup, now)}</li>"
    )


def pickup_line(req: Request) -> str:
    """When the user's answers get read, from the manager's last check-in."""
    seen = wake.manager_freshness(req.conn, req.check_minutes, now=req.now)
    every = f"Checks run about every {req.check_minutes} minutes while a session is open."
    lead = "Answers are picked up when the manager next checks in."
    if seen.never:
        state, detail = "never", "The manager hasn't checked in yet."
    elif seen.stale:
        state, detail = "stale", f"Last check-in: {seen.ago}, so no session seems to be open."
    else:
        state, detail = "ok", f"Last check-in: {seen.ago}. {every}"
    if state == "ok":
        return (
            f'<p class="cc-pickup-line ads-subtlest ads-small" data-pickup-line="ok">'
            f"{esc(lead)} {esc(detail)}</p>"
        )
    return f"""<div class="ads-message ads-message--warning cc-pickup-line" role="status"
     data-pickup-line="{state}">
  <span class="ads-message__icon" aria-hidden="true">!</span>
  <div class="ads-message__body"><p>{esc(lead)} {esc(detail)} Open Claude Code or Codex in the
  Middle Manager folder so it can pick up your answers.</p></div></div>"""


def deck_tabs(conn: sqlite3.Connection, active: str) -> str:
    """ "Waiting (N) | Answered (M)" above both views of Your desk."""
    tabs = [
        ("waiting", "/", f"Waiting ({deck.waiting_count(conn)})"),
        ("answered", PATH, f"Answered ({answered_count(conn)})"),
    ]
    return (
        '<nav class="cc-tabs cc-deck-tabs" aria-label="Your desk views">'
        + "".join(
            f'<a href="{href}" data-tab="{k}"{" aria-current=page" if k == active else ""}>'
            f"{esc(label)}</a>"
            for k, href, label in tabs
        )
        + "</nav>"
    )


ANSWERED_CSS = """
.cc-answered { padding: var(--ads-space-200) var(--ads-space-100); scroll-margin-top: 96px; }
.cc-answered:target { background: var(--ads-surface-hovered); border-radius: 6px; }
.cc-answered__q { font-size: 16px; margin: var(--ads-space-075) 0; overflow-wrap: anywhere; }
.cc-said { margin: var(--ads-space-050) 0; overflow-wrap: anywhere; }
.cc-said .ads-label { display: inline; margin-right: var(--ads-space-075); }
.cc-pickup { margin-top: var(--ads-space-100); color: var(--ads-color-text-subtle);
  overflow-wrap: anywhere; }
.cc-pickup--handled { color: inherit; }
.cc-pickup-line { margin: var(--ads-space-100) 0; }
.cc-deck-tabs { margin: var(--ads-space-150) 0; }
"""


def _options(values: dict[str, str], chosen: str, empty: str) -> str:
    out = [f'<option value="">{esc(empty)}</option>']
    for v, label in values.items():
        sel = " selected" if v == chosen else ""
        out.append(f'<option value="{esc(v)}"{sel}>{esc(label)}</option>')
    return "".join(out)


def _answered_page(req: Request) -> Response:
    q = (req.query.get("q") or "").strip()
    status = req.query.get("status") or ""
    status = status if status in STATUS_WORDS else ""
    pickup = req.query.get("pickup") or ""
    pickup = pickup if pickup in PICKUP_WORDS else ""
    items = answered_cards(req.conn)
    total = len(items)
    if status:
        items = [c for c in items if c.status == status]
    if pickup:
        items = [c for c in items if c.pickup.state == pickup]
    if q:
        items = [c for c in items if all(w in c.words() for w in q.lower().split())]
    filters = f"""<form class="cc-filters" method="get" action="{PATH}" role="search">
  <div class="ads-field"><label class="ads-label" for="a-q">Search</label>
    <input class="ads-input" id="a-q" name="q" type="search" value="{esc(q)}"
           placeholder="Words from the question, your answer or a note"></div>
  <div class="ads-field"><label class="ads-label" for="a-status">Your answer</label>
    <select class="ads-input" id="a-status" name="status">{
        _options(STATUS_WORDS, status, "Any")
    }</select></div>
  <div class="ads-field"><label class="ads-label" for="a-pickup">Pickup</label>
    <select class="ads-input" id="a-pickup" name="pickup">{
        _options(PICKUP_WORDS, pickup, "Any")
    }</select></div>
  <button type="submit" class="ads-btn">Filter</button>
</form>"""
    if items:
        asked = req.query.get("card")
        at = next((n for n, c in enumerate(items) if c.key == asked), None)
        cut = paging.paged(req, items, at=at)
        listing = (
            '<ul class="cc-list" aria-label="Cards you answered">'
            + "".join(_item_html(c, req.now) for c in cut.items)
            + f"</ul>{paging.nav(req, cut)}"
        )
    elif total:
        clear = f'<a href="{PATH}">Show every answer</a>'
        listing = f"""<section class="ads-empty"><h2>No answer matches</h2>
<p>Nothing you answered matches {"“" + esc(q) + "”" if q else "those filters"}. {clear}</p>
</section>"""
    else:
        listing = """<section class="ads-empty"><h2>You haven't answered a card yet</h2>
<p>Each card you answer, decline or put aside shows up here with what you said and what the
manager did with it.</p></section>"""
    body = f"""
<header class="ads-header">
  <h1>Your desk</h1>
  <p class="ads-lede">What you said on each card, newest first, and whether the manager has
  picked it up.</p>
  {pickup_line(req)}
</header>{deck_tabs(req.conn, "answered")}{filters}{listing}"""
    return page(req, active="deck", title="Answered", body=body, css=ANSWERED_CSS)


register_route("GET", PATH, _answered_page)
