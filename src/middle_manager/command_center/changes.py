"""What arrived since a page was rendered: the feed every Command Center page polls.

A page carries a *cursor* for the moment it was rendered (``<meta name="mm-cursor">``).
Every 15 seconds it asks ``GET /api/changes?since=<cursor>`` and gets back each
nav section's badge count, the items that arrived since, and a new cursor.

The cursor is opaque to the browser. Inside it is the latest timestamp state held
(``t``, to the second) and the keys of the items stamped with exactly that second
(``k``), so an item written later in the same second is still new and one already
counted is not counted twice. Nothing is based on the server's clock: the cursor only
moves to timestamps found in state.

Each kind of item comes from a :class:`Source`: a ``latest`` timestamp (one indexed
``MAX``) and the ``events`` stamped at or after a second. A later section adds its
own with :func:`register_source`.

"Items the user caused in this tab" are left out: an action that starts something
the feed would later report (a routine run started from the app) returns a
``mine`` reference, the page keeps those for the tab's life, and passes them back
as ``mine=``; an item whose ``ref`` is one of them is not counted.
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from middle_manager import deck
from middle_manager.command_center import wake

#: At most this many items are returned by one poll; ``count`` says how many arrived.
MAX_ITEMS = 50
#: At most this many keys ride in the cursor for the latest second. A batch bigger
#: than that (a sync of hundreds of mentions) moves the cursor past its second instead.
MAX_CURSOR_KEYS = 200
#: At most this many ``mine`` references are honored per poll.
MAX_MINE = 50

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Event:
    """One thing that arrived: a card, a mention, a draft, a map, a reply, a run..."""

    key: str
    kind: str
    title: str
    link: str
    at: datetime
    #: What the item is about, so an item the user caused in this tab can be left out.
    ref: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "key": self.key,
            "kind": self.kind,
            "title": self.title,
            "link": self.link,
            "at": self.at.isoformat(),
        }


@dataclass(frozen=True)
class Source:
    name: str
    latest: Callable[[sqlite3.Connection], str | None]
    events: Callable[[sqlite3.Connection, str], list[Event]]


SOURCES: list[Source] = []


def register_source(source: Source) -> Source:
    SOURCES[:] = [s for s in SOURCES if s.name != source.name] + [source]
    return source


def second(value: str | None) -> datetime | None:
    """A stored timestamp to the second, so second- and microsecond-stamped rows compare."""
    at = wake.parse_time(value)
    return at.astimezone(UTC).replace(microsecond=0) if at is not None else None


def floor_text(at: datetime) -> str:
    """The SQL lower bound for rows stamped in this second or later.

    Every stored stamp starts ``YYYY-MM-DDTHH:MM:SS``, so this prefix sorts at or
    before each of them; the exact second is then compared in Python.
    """
    return at.strftime("%Y-%m-%dT%H:%M:%S")


def _clip(text: str | None, n: int = 90) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


# --------------------------------------------------------------------------- the cursor


@dataclass(frozen=True)
class Cursor:
    at: datetime
    keys: frozenset[str]

    def encode(self) -> str:
        data = {"t": self.at.isoformat(), "k": sorted(self.keys)}
        raw = json.dumps(data, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode(text: str) -> Cursor | None:
    """The cursor in ``text``, or ``None`` when it is not one this server made."""
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        data = json.loads(raw)
        at = second(data["t"])
        keys = data.get("k", [])
        if at is None or not isinstance(keys, list):
            return None
        return Cursor(at, frozenset(str(k) for k in keys))
    except (binascii.Error, ValueError, KeyError, TypeError):
        return None


def _bounded(at: datetime, keys: set[str] | frozenset[str]) -> Cursor:
    if len(keys) > MAX_CURSOR_KEYS:
        return Cursor(at + timedelta(seconds=1), frozenset())
    return Cursor(at, frozenset(keys))


def _all_events(conn: sqlite3.Connection, at: datetime) -> list[Event]:
    floor = floor_text(at)
    out: list[Event] = []
    for source in SOURCES:
        try:
            out.extend(e for e in source.events(conn, floor) if e.at >= at)
        except Exception:  # noqa: BLE001 - one source's trouble never hides the others
            continue
    return out


def now(conn: sqlite3.Connection) -> Cursor:
    """The cursor for this moment: the latest stamp in state and what carries it."""
    stamps = []
    for source in SOURCES:
        try:
            at = second(source.latest(conn))
        except Exception:  # noqa: BLE001 - like a badge, a source never takes a page down
            continue
        if at is not None:
            stamps.append(at)
    at = max(stamps, default=EPOCH)
    keys = {e.key for e in _all_events(conn, at) if e.at == at}
    return _bounded(at, keys)


def since(
    conn: sqlite3.Connection, cursor: Cursor, mine: set[str] | None = None
) -> tuple[list[Event], Cursor]:
    """The items that arrived after ``cursor`` (oldest first) and the cursor after them."""
    events = _all_events(conn, cursor.at)
    fresh = [e for e in events if e.at > cursor.at or e.key not in cursor.keys]
    latest = max((e.at for e in events), default=cursor.at)
    keys = {e.key for e in events if e.at == latest}
    if latest == cursor.at:
        keys |= cursor.keys
    mine = mine or set()
    fresh = [e for e in fresh if not (e.ref and e.ref in mine)]
    fresh.sort(key=lambda e: (e.at, e.key))
    return fresh, _bounded(latest, keys)


# --------------------------------------------------------------------------- sources


def _card_at(card: deck.Card) -> datetime | None:
    stamps = [second(v) for v in (card.created_at, card.updated_at, card.stamp)]
    return max((s for s in stamps if s is not None), default=None)


def _card_events(conn: sqlite3.Connection, floor: str) -> list[Event]:
    out = []
    for card in deck.open_cards(conn):
        if card.status != "open":
            continue
        at = _card_at(card)
        if at is None or floor_text(at) < floor:
            continue
        fresh = card.revision <= 1 and second(card.created_at) == at
        out.append(
            Event(
                key=f"card:{card.key}:{card.revision}:{at.isoformat()}",
                kind="card",
                title=("New card: " if fresh else "Card revised: ") + _clip(card.title),
                link="/#card=" + quote(card.key, safe=""),
                at=at,
                ref=f"card:{card.key}",
            )
        )
    return out


def _card_latest(conn: sqlite3.Connection) -> str | None:
    stamps = [_card_at(c) for c in deck.open_cards(conn) if c.status == "open"]
    latest = max((s for s in stamps if s is not None), default=None)
    return latest.isoformat() if latest else None


def _max(conn: sqlite3.Connection, sql: str) -> str | None:
    row = conn.execute(sql).fetchone()
    return row[0] if row else None


def _mention_events(conn: sqlite3.Connection, floor: str) -> list[Event]:
    out = []
    rows = conn.execute(
        "SELECT id, sender, channel_name, text, first_seen_at FROM inbox_items "
        "WHERE first_seen_at >= ? AND state = 'open'",
        (floor,),
    ).fetchall()
    for r in rows:
        at = second(r["first_seen_at"])
        if at is None:
            continue
        where = f" in #{r['channel_name']}" if r["channel_name"] else ""
        out.append(
            Event(
                key=f"mention:{r['id']}",
                kind="mention",
                title=f"Mention from {r['sender'] or 'someone'}{where}: {_clip(r['text'], 60)}",
                link="/replies/" + quote(r["id"], safe=""),
                at=at,
                ref=f"mention:{r['id']}",
            )
        )
    return out


def _draft_events(conn: sqlite3.Connection, floor: str) -> list[Event]:
    out = []
    rows = conn.execute(
        "SELECT id, sender, draft_at FROM inbox_items "
        "WHERE draft_at >= ? AND state = 'open' AND draft IS NOT NULL",
        (floor,),
    ).fetchall()
    for r in rows:
        at = second(r["draft_at"])
        if at is None:
            continue
        out.append(
            Event(
                key=f"draft:{r['id']}:{at.isoformat()}",
                kind="draft",
                title=f"Draft written: your reply to {r['sender'] or 'someone'}",
                link="/replies/" + quote(r["id"], safe=""),
                at=at,
                ref=f"draft:{r['id']}",
            )
        )
    return out


def _revision_events(table: str, kind: str, path: str, noun: str):
    def events(conn: sqlite3.Connection, floor: str) -> list[Event]:
        out = []
        # A docs row is a proposal or a document, and says so in its own column.
        cols = "key, title, revision, updated_at" + (", kind" if table == "docs" else "")
        rows = conn.execute(
            f"SELECT {cols} FROM {table} WHERE updated_at >= ?",
            (floor,),
        ).fetchall()
        for r in rows:
            at = second(r["updated_at"])
            if at is None:
                continue
            k, p, n = kind, path, noun
            if table == "docs" and r["kind"] == "document":
                k, p, n = "document", "documents", "document"
            verb = f"New {n}" if int(r["revision"]) <= 1 else f"{n.capitalize()} revised"
            out.append(
                Event(
                    key=f"{k}:{r['key']}:{r['revision']}",
                    kind=k,
                    title=f"{verb}: {_clip(r['title'])}",
                    link=f"/{p}/" + quote(r["key"], safe=""),
                    at=at,
                    ref=f"{k}:{r['key']}",
                )
            )
        return out

    return events


def _reply_events(conn: sqlite3.Connection, floor: str) -> list[Event]:
    out = []
    for table, parent, path, kind in (
        ("doc_comments", "docs", "proposals", "doc"),
        ("map_comments", "maps", "maps", "map"),
    ):
        owner = "doc_id" if parent == "docs" else "map_id"
        rows = conn.execute(
            f"SELECT c.id, c.resolution, c.resolved_at, p.key, p.title FROM {table} c "
            f"JOIN {parent} p ON p.id = c.{owner} "
            "WHERE c.resolved_at >= ? AND c.resolution IS NOT NULL",
            (floor,),
        ).fetchall()
        for r in rows:
            at = second(r["resolved_at"])
            if at is None:
                continue
            out.append(
                Event(
                    key=f"reply:{kind}:{r['id']}",
                    kind="reply",
                    title=f"Reply to your comment on {_clip(r['title'], 50)}: "
                    f"{_clip(r['resolution'], 60)}",
                    link=f"/{path}/" + quote(r["key"], safe=""),
                    at=at,
                    ref=f"reply:{kind}:{r['id']}",
                )
            )
    return out


_RUN_SAID = {
    "succeeded": "finished",
    "failed": "failed",
    "waiting": "is waiting on the manager",
}


def _run_events(conn: sqlite3.Connection, floor: str) -> list[Event]:
    out = []
    rows = conn.execute(
        "SELECT routine, run_id, status, finished_at, updated_at FROM routine_runs "
        "WHERE (status IN ('succeeded', 'failed') AND finished_at >= ?) "
        "OR (status = 'waiting' AND updated_at >= ?)",
        (floor, floor),
    ).fetchall()
    for r in rows:
        at = second(r["updated_at"] if r["status"] == "waiting" else r["finished_at"])
        if at is None:
            continue
        out.append(
            Event(
                key=f"run:{r['run_id']}:{r['status']}",
                kind="routine",
                title=f"Routine {r['routine']} {_RUN_SAID[r['status']]}",
                link=f"/routines/{quote(r['routine'], safe='')}/runs/{quote(r['run_id'], safe='')}",
                at=at,
                ref=f"run:{r['run_id']}",
            )
        )
    return out


def _handled_events(conn: sqlite3.Connection, floor: str) -> list[Event]:
    """An answer the manager acked (``mm app ack``): the Answered view shows what it did."""
    out = []
    rows = conn.execute(
        "SELECT id, payload, handled_at, handled_note FROM app_requests "
        "WHERE kind = ? AND handled_at >= ?",
        (wake.CARD_ANSWERED, floor),
    ).fetchall()
    for r in rows:
        at = second(r["handled_at"])
        if at is None:
            continue
        try:
            key = str(json.loads(r["payload"] or "{}").get("card") or "")
        except ValueError:
            key = ""
        card = conn.execute("SELECT title FROM cards WHERE key = ?", (key,)).fetchone()
        title = f"Answer handled: {_clip(card['title'] if card else key, 60)}"
        if r["handled_note"]:
            title += f" — {_clip(r['handled_note'], 80)}"
        out.append(
            Event(
                key=f"handled:{r['id']}",
                kind="handled",
                title=title,
                link=f"/answered?card={quote(key, safe=':/')}#answered-{quote(key, safe=':/')}"
                if key
                else "/answered",
                at=at,
                ref=f"handled:{r['id']}",
            )
        )
    return out


register_source(Source("cards", _card_latest, _card_events))
register_source(
    Source(
        "handled",
        lambda c: _max(
            c,
            "SELECT MAX(handled_at) FROM app_requests WHERE kind = '" + wake.CARD_ANSWERED + "'",
        ),
        _handled_events,
    )
)
register_source(
    Source(
        "mentions",
        lambda c: _max(c, "SELECT MAX(first_seen_at) FROM inbox_items"),
        _mention_events,
    )
)
register_source(
    Source("drafts", lambda c: _max(c, "SELECT MAX(draft_at) FROM inbox_items"), _draft_events)
)
register_source(
    Source(
        "proposals",
        lambda c: _max(c, "SELECT MAX(updated_at) FROM docs"),
        _revision_events("docs", "proposal", "proposals", "proposal"),
    )
)
register_source(
    Source(
        "maps",
        lambda c: _max(c, "SELECT MAX(updated_at) FROM maps"),
        _revision_events("maps", "map", "maps", "map"),
    )
)
register_source(
    Source(
        "replies",
        lambda c: max(
            (
                v
                for v in (
                    _max(c, "SELECT MAX(resolved_at) FROM doc_comments"),
                    _max(c, "SELECT MAX(resolved_at) FROM map_comments"),
                )
                if v
            ),
            default=None,
            key=lambda v: second(v) or EPOCH,
        ),
        _reply_events,
    )
)
register_source(
    Source(
        "routines",
        lambda c: max(
            (
                v
                for v in (
                    _max(c, "SELECT MAX(finished_at) FROM routine_runs"),
                    _max(c, "SELECT MAX(updated_at) FROM routine_runs WHERE status = 'waiting'"),
                )
                if v
            ),
            default=None,
            key=lambda v: second(v) or EPOCH,
        ),
        _run_events,
    )
)
