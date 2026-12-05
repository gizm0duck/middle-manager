"""Workstreams: every piece of work the manager and the user coordinate on, in one list.

A workstream groups what one piece of work is made of: its tasks and runs, the
to-dos, cards, proposals, documents, maps, routines, Slack mentions and notes that
belong to it, and the outside pages found along the way (a pull request, a ticket,
a chat thread). The user never defines one. The manager does, by judgment, and
pushes the whole set in with ``mm workstream sync --file ws.json``, the way
``mm inbox sync`` pushes mentions. The file is a list of workstreams or an object::

    {"retire_missing": false,
     "workstreams": [
       {"key": "search-speed",
        "title": "Make search faster",
        "summary": "Two tasks in flight: an index on saved searches and a cache.",
        "items": [{"kind": "task", "ref": 12}, {"kind": "run", "ref": 4},
                  {"kind": "doc", "ref": "search-plan"}],
        "links": [{"url": "https://forge.example.com/acme/web-app/pull/7",
                   "label": "Index pull request"}],
        "retired": false}]}

A sync is idempotent: the same file twice changes nothing, and a workstream's
``updated_at`` moves only when its title, summary, items, links or retirement
changed. Each workstream's items and links are replaced by the ones in the file,
in its order. A key the file leaves out is kept as it is; ``"retired": true`` on an
entry retires it, and ``"retire_missing": true`` retires every key left out. A
retired key that comes back in a later sync is no longer retired.

Active or inactive
------------------
Whether a workstream is active is worked out here every time, never stored or set
by hand. It is active when any in-app item it links to is open, or when anything
in it happened within :data:`RECENT_DAYS` days; otherwise it is inactive. Open
means, per kind:

=========  ==========================================================================
Kind       Open when
=========  ==========================================================================
task       the Tasks page still tracks it (:func:`tasks.active`): any status but
           ``closed`` and ``cancelled``, except a delivered task whose pull request
           is no longer open on record
run        its status is ``requested``, ``running`` or ``waiting`` (worked out from
           its tasks, see ``store.RUN_STATUS_SQL``)
todo       its status is ``open`` (not ``done`` or ``dropped``)
card       it is still on the deck: status ``open`` or ``put_aside``
doc, map   a comment on it has no reply yet (``resolved_at`` unset)
routine    it has a schedule that is not paused, or a run is running or waits at
           its judgment step
inbox      the mention still waits on the user's reply (state ``open``)
note       never: a note counts only through its activity
=========  ==========================================================================

Activity is the latest of: the workstream's own ``updated_at``, each item's own
timestamps (a task's last event, a doc's or map's revision and comments, a
routine's last run, and so on) and the messages sent from its page and their
replies. A retired workstream is listed apart from both and counts toward neither.

Nothing goes missing between syncs: any open task, open run, open to-do or active
routine that no workstream links to (directly, or through its task or run) shows in
an *Unsorted* group at the top of ``/workstreams``, until the manager files it.

Messages
--------
Each workstream page has a message box, and ``/workstreams`` has one for a message
about no workstream in particular. A message raises ``app_message`` through
:func:`wake.raise_request`, so it reaches the manager as every other browser action
does; ``mm app reply ID --text`` answers it, and the reply shows under it. Its
thread shows each message as sent, seen (``mm app pending`` showed it) or replied.
The request's subject, the one line the hooks show, names only the request's id and
the workstream's key; the message itself reaches the manager only JSON-encoded in
``mm app pending`` and ``mm wait`` (see :func:`send_message`). A title is one line:
the sync refuses line breaks and other control characters in it.

Everything the manager or the user wrote is untrusted text and escaped where shown.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

from middle_manager.command_center import wake

#: A workstream with nothing open stays active this long after its last activity.
RECENT_DAYS = 3

#: The in-app records a workstream can link to.
ITEM_KINDS = ("task", "run", "todo", "doc", "map", "routine", "card", "inbox", "note")
#: Kinds whose ``ref`` is a number.
NUMERIC_KINDS = ("task", "run", "todo", "note")

#: Run statuses that mean the run still has work going or waiting.
OPEN_RUN_STATUSES = ("requested", "running", "waiting")
#: Card statuses that mean the card is still on the deck.
OPEN_CARD_STATUSES = ("open", "put_aside")
#: Routine run statuses that mean a run is in progress.
OPEN_ROUTINE_RUN_STATUSES = ("running", "waiting")

KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MAX_TITLE = 200
MAX_SUMMARY = 4000
MAX_LABEL = 200
MAX_URL = 2000
#: The longest message the app accepts.
MAX_MESSAGE = 4000
#: How many messages about no workstream in particular ``/workstreams`` shows.
GENERAL_THREAD = 20


class WorkstreamError(Exception):
    """A sync file or a message the store refused; nothing was changed."""


# --------------------------------------------------------------------------- the sync


@dataclass(frozen=True)
class Spec:
    """One workstream as the sync file describes it."""

    key: str
    title: str
    summary: str = ""
    items: tuple[tuple[str, str], ...] = ()
    links: tuple[tuple[str, str], ...] = ()
    retired: bool = False

    def rows(self) -> list[tuple[str, str | None, str | None, str | None]]:
        """Its links as stored: (kind, ref, url, label), items first, in order."""
        out: list[tuple[str, str | None, str | None, str | None]] = [
            (kind, ref, None, None) for kind, ref in self.items
        ]
        out += [("url", None, url, label) for url, label in self.links]
        return out


def _text(value: Any, where: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise WorkstreamError(f"{where} must be text")
    value = value.strip()
    if required and not value:
        raise WorkstreamError(f"{where} is required")
    if len(value) > limit:
        raise WorkstreamError(f"{where} is longer than {limit} characters")
    return value


#: Unicode categories a title may not hold: control characters (line breaks and tabs
#: among them) and the line and paragraph separators.
_NOT_IN_A_TITLE = ("Cc", "Zl", "Zp")


def _title(value: Any, where: str) -> str:
    """A workstream's title: required, and one line of plain text.

    The title is the manager's own words, shown in the app and printed by ``mm
    workstream list`` and ``show``; a line break in it would start a line of its own
    there, so it is refused rather than cleaned up.
    """
    value = _text(value, where, MAX_TITLE, required=True)
    for ch in value:
        if unicodedata.category(ch) in _NOT_IN_A_TITLE:
            raise WorkstreamError(
                f"{where} must be one line of text, with no line breaks, tabs or other "
                f"control characters; it holds {ch!r}"
            )
    return value


def safe_url(url: str) -> bool:
    """Only an http or https address with a host is linked."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _item(raw: Any, where: str) -> tuple[str, str]:
    if not isinstance(raw, dict):
        raise WorkstreamError(f"{where} is an object with 'kind' and 'ref'")
    kind = raw.get("kind")
    if kind not in ITEM_KINDS:
        raise WorkstreamError(f"{where}: 'kind' is one of {', '.join(ITEM_KINDS)}, got {kind!r}")
    ref = raw.get("ref")
    if isinstance(ref, bool) or ref is None:
        raise WorkstreamError(f"{where}: 'ref' is the {kind}'s id or key")
    ref = str(ref).strip()
    if kind in NUMERIC_KINDS and not ref.isdigit():
        raise WorkstreamError(f"{where}: a {kind}'s 'ref' is its number, got {ref!r}")
    if not _REF.match(ref):
        raise WorkstreamError(f"{where}: {ref!r} is not an id or key")
    return kind, ref


def _link(raw: Any, where: str) -> tuple[str, str]:
    if not isinstance(raw, dict):
        raise WorkstreamError(f"{where} is an object with 'url' and 'label'")
    url = _text(raw.get("url"), f"{where} 'url'", MAX_URL, required=True)
    if not safe_url(url):
        raise WorkstreamError(f"{where}: {url!r} is not an http or https address")
    label = _text(raw.get("label"), f"{where} 'label'", MAX_LABEL) or url
    return url, label


def parse_sync(data: Any) -> tuple[list[Spec], bool]:
    """The workstreams in a sync file, and whether keys it leaves out are retired."""
    retire_missing = False
    if isinstance(data, dict):
        retire_missing = data.get("retire_missing") is True
        data = data.get("workstreams", [])
    if not isinstance(data, list):
        raise WorkstreamError(
            "the sync file is a list of workstreams or an object with 'workstreams'"
        )
    specs: list[Spec] = []
    seen: set[str] = set()
    for n, raw in enumerate(data, 1):
        where = f"workstream {n}"
        if not isinstance(raw, dict):
            raise WorkstreamError(f"{where} is an object")
        key = raw.get("key")
        if not isinstance(key, str) or not KEY.match(key):
            raise WorkstreamError(
                f"{where} needs a 'key' of letters, digits and . _ - (64 at most), got {key!r}"
            )
        if key in seen:
            raise WorkstreamError(f"the key {key!r} is in the file twice")
        seen.add(key)
        where = f"workstream {key!r}"
        items_raw = raw.get("items", [])
        links_raw = raw.get("links", [])
        if not isinstance(items_raw, list) or not isinstance(links_raw, list):
            raise WorkstreamError(f"{where}: 'items' and 'links' are lists")
        items: list[tuple[str, str]] = []
        for i, item in enumerate(items_raw, 1):
            pair = _item(item, f"{where} item {i}")
            if pair not in items:
                items.append(pair)
        links: list[tuple[str, str]] = []
        for i, link in enumerate(links_raw, 1):
            pair = _link(link, f"{where} link {i}")
            if pair[0] not in [u for u, _ in links]:
                links.append(pair)
        specs.append(
            Spec(
                key=key,
                title=_title(raw.get("title"), f"{where} 'title'"),
                summary=_text(raw.get("summary"), f"{where} 'summary'", MAX_SUMMARY),
                items=tuple(items),
                links=tuple(links),
                retired=raw.get("retired") is True,
            )
        )
    return specs, retire_missing


def _stored_rows(conn: sqlite3.Connection, ws_id: int) -> list[tuple]:
    return [
        (r["kind"], r["ref"], r["url"], r["label"])
        for r in conn.execute(
            "SELECT kind, ref, url, label FROM workstream_links WHERE workstream_id = ? "
            "ORDER BY position, id",
            (ws_id,),
        )
    ]


def sync(
    conn: sqlite3.Connection, specs: list[Spec], *, retire_missing: bool = False
) -> dict[str, Any]:
    """Upsert every workstream in ``specs``; return what changed and refs not found.

    Counts are ``added``, ``updated``, ``unchanged`` and ``retired``; ``missing`` lists
    each linked ref that is not in state (kept: it may be created later).
    """
    now = wake.now_iso()
    counts: dict[str, Any] = {"added": 0, "updated": 0, "unchanged": 0, "retired": 0}
    keys = {s.key for s in specs}
    try:
        for spec in specs:
            row = conn.execute("SELECT * FROM workstreams WHERE key = ?", (spec.key,)).fetchone()
            rows = spec.rows()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO workstreams (key, title, summary, retired_at, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (spec.key, spec.title, spec.summary, now if spec.retired else None, now, now),
                )
                ws_id = int(cur.lastrowid)
                counts["added"] += 1
                counts["retired"] += int(spec.retired)
            else:
                ws_id = int(row["id"])
                was_retired = row["retired_at"] is not None
                same = (
                    row["title"] == spec.title
                    and row["summary"] == spec.summary
                    and was_retired == spec.retired
                    and _stored_rows(conn, ws_id) == rows
                )
                if same:
                    counts["unchanged"] += 1
                    continue
                retired_at = (row["retired_at"] or now) if spec.retired else None
                conn.execute(
                    "UPDATE workstreams SET title = ?, summary = ?, retired_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (spec.title, spec.summary, retired_at, now, ws_id),
                )
                conn.execute("DELETE FROM workstream_links WHERE workstream_id = ?", (ws_id,))
                counts["updated"] += 1
                counts["retired"] += int(spec.retired and not was_retired)
            conn.executemany(
                "INSERT INTO workstream_links (workstream_id, position, kind, ref, url, label) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(ws_id, n, *r) for n, r in enumerate(rows)],
            )
        if retire_missing:
            for row in conn.execute(
                "SELECT id, key FROM workstreams WHERE retired_at IS NULL"
            ).fetchall():
                if row["key"] not in keys:
                    conn.execute(
                        "UPDATE workstreams SET retired_at = ?, updated_at = ? WHERE id = ?",
                        (now, now, row["id"]),
                    )
                    counts["retired"] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    counts["missing"] = [
        f"{kind} {ref}"
        for spec in specs
        for kind, ref in spec.items
        if not _exists(conn, kind, ref)
    ]
    return counts


# --------------------------------------------------------------------------- reading items


def _parse(value: Any) -> datetime | None:
    return wake.parse_time(str(value)) if value else None


def latest(*values: Any) -> str | None:
    """The latest of several stored timestamps, as stored; ``None`` when there are none."""
    best: tuple[datetime, str] | None = None
    for v in values:
        at = _parse(v)
        if at is not None and (best is None or at > best[0]):
            best = (at, str(v))
    return best[1] if best else None


def clip(text: str | None, n: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


@dataclass
class Item:
    """One in-app record a workstream links to, as its page shows it."""

    kind: str
    ref: str
    label: str
    href: str | None
    open: bool
    state: str
    at: str | None = None
    exists: bool = True


@dataclass
class TaskLine:
    id: int
    title: str
    status: str
    open: bool
    at: str | None
    repo: str | None = None


@dataclass
class Message:
    id: int
    text: str
    sent_at: str
    seen_at: str | None
    replied_at: str | None
    reply: str | None

    @property
    def state(self) -> str:
        if self.replied_at:
            return "replied"
        if self.seen_at:
            return "seen"
        return "sent"


@dataclass
class Workstream:
    key: str
    title: str
    summary: str
    updated_at: str
    retired_at: str | None
    items: list[Item] = field(default_factory=list)
    tasks: list[TaskLine] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)
    active: bool = False
    last_activity: str | None = None

    @property
    def retired(self) -> bool:
        return self.retired_at is not None

    @property
    def open_tasks(self) -> int:
        return sum(1 for t in self.tasks if t.open)

    @property
    def open_items(self) -> int:
        return sum(1 for i in self.items if i.open) + self.open_tasks

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "summary": self.summary,
            "active": self.active,
            "retired": self.retired,
            "last_activity": self.last_activity,
            "updated_at": self.updated_at,
            "tasks": [t.__dict__ for t in self.tasks],
            "items": [i.__dict__ for i in self.items],
            "links": [{"url": u, "label": label} for u, label in self.links],
            "messages": [{**m.__dict__, "state": m.state} for m in self.messages],
        }


class Context:
    """What every workstream on one page is judged against, read once per request."""

    def __init__(self, conn: sqlite3.Connection, now: datetime | None = None) -> None:
        from middle_manager.command_center import tasks

        self.conn = conn
        self.now = now or datetime.now(UTC)
        self.active_tasks = {t.id: t for t in tasks.active(conn)}
        self._routines: dict[str, Any] | None = None

    def routine(self, name: str):
        """The routine named ``name`` (or ``None``), loaded from disk once per page."""
        if self._routines is None:
            from middle_manager.command_center import routines

            self._routines = {n: r for n, r, _ in routines.list_routines()}
        return self._routines.get(name)

    def recent(self, at: str | None) -> bool:
        when = _parse(at)
        return when is not None and self.now - when <= timedelta(days=RECENT_DAYS)


def _exists(conn: sqlite3.Connection, kind: str, ref: str) -> bool:
    table, col = _TABLES[kind]
    if kind == "routine":
        from middle_manager.command_center import routines

        try:
            routines.load(ref)
        except routines.RoutineError:
            return False
        return True
    return conn.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", (ref,)).fetchone() is not None


_TABLES = {
    "task": ("tasks", "id"),
    "run": ("runs", "id"),
    "todo": ("todos", "id"),
    "doc": ("docs", "key"),
    "map": ("maps", "key"),
    "routine": ("routine_runs", "routine"),
    "card": ("cards", "key"),
    "inbox": ("inbox_items", "id"),
    "note": ("memory_items", "id"),
}


def _task_at(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    event = conn.execute(
        "SELECT created_at FROM events WHERE id = (SELECT MAX(id) FROM events WHERE task_id = ?)",
        (row["id"],),
    ).fetchone()
    return latest(row["updated_at"], event["created_at"] if event else None)


def _task_line(ctx: Context, row: sqlite3.Row) -> TaskLine:
    tid = int(row["id"])
    return TaskLine(
        id=tid,
        title=str(row["title"]),
        status=str(row["status"]),
        open=tid in ctx.active_tasks,
        at=_task_at(ctx.conn, row),
        repo=row["repo_name"],
    )


_TASK_SQL = "SELECT t.*, r.name AS repo_name FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id "


def _missing(kind: str, ref: str) -> Item:
    return Item(kind, ref, f"{kind} {ref}", None, False, "not found", None, exists=False)


def _comment_item(ctx: Context, kind: str, ref: str) -> Item:
    from middle_manager.command_center import docs

    table, owner, comments = (
        ("docs", "doc_id", "doc_comments") if kind == "doc" else ("maps", "map_id", "map_comments")
    )
    row = ctx.conn.execute(f"SELECT * FROM {table} WHERE key = ?", (ref,)).fetchone()
    if row is None:
        return _missing(kind, ref)
    c = ctx.conn.execute(
        f"SELECT COUNT(*) AS n, SUM(resolved_at IS NULL) AS waiting, MAX(created_at) AS said, "
        f"MAX(resolved_at) AS replied FROM {comments} WHERE {owner} = ?",
        (row["id"],),
    ).fetchone()
    waiting = int(c["waiting"] or 0)
    if kind == "doc":
        noun = docs.noun(row["kind"])
        href = f"/{docs.area(row['kind'])}/{quote(ref, safe='')}"
    else:
        noun, href = "map", f"/maps/{quote(ref, safe='')}"
    state = (
        f"{waiting} comment{'s' if waiting != 1 else ''} waiting on a reply" if waiting else noun
    )
    return Item(
        kind,
        ref,
        str(row["title"]),
        href,
        waiting > 0,
        state,
        latest(row["updated_at"], c["said"], c["replied"]),
    )


def _routine_item(ctx: Context, ref: str) -> Item:
    from middle_manager.command_center import routines

    routine = ctx.routine(ref)
    if routine is None:
        return _missing("routine", ref)
    runs = ctx.conn.execute(
        "SELECT MAX(updated_at) AS at, SUM(status IN ('running', 'waiting')) AS busy "
        "FROM routine_runs WHERE routine = ?",
        (ref,),
    ).fetchone()
    scheduled = bool(routine.manifest.get("schedule"))
    paused = scheduled and routines.schedule_state(routine)["paused"]
    busy = int(runs["busy"] or 0) > 0
    if busy:
        state = "a run is in progress"
    elif paused:
        state = "schedule paused"
    elif scheduled:
        state = "on a schedule"
    else:
        state = "runs on request"
    return Item(
        "routine",
        ref,
        routine.title,
        f"/routines/{quote(ref, safe='')}",
        busy or (scheduled and not paused),
        state,
        runs["at"],
    )


def item_for(ctx: Context, kind: str, ref: str) -> Item:
    """One linked record as a page shows it: its label, its page, and whether it is open."""
    conn = ctx.conn
    if kind == "run":
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (ref,)).fetchone()
        if row is None:
            return _missing(kind, ref)
        status = str(row["status"])
        return Item(
            kind,
            ref,
            str(row["objective"]),
            f"/history?q={quote(str(row['objective'])[:80])}",
            status in OPEN_RUN_STATUSES,
            status,
            row["updated_at"],
        )
    if kind == "todo":
        row = conn.execute("SELECT * FROM todos WHERE id = ?", (ref,)).fetchone()
        if row is None:
            return _missing(kind, ref)
        open_ = row["status"] == "open"
        state = f"waiting on {row['blocked_on']}" if open_ and row["blocked_on"] else row["status"]
        href = "/" if open_ and row["blocked_on"] == "user" else None
        return Item(kind, ref, str(row["text"]), href, open_, str(state), row["updated_at"])
    if kind in ("doc", "map"):
        return _comment_item(ctx, kind, ref)
    if kind == "routine":
        return _routine_item(ctx, ref)
    if kind == "card":
        from middle_manager.command_center import answered

        row = conn.execute("SELECT * FROM cards WHERE key = ?", (ref,)).fetchone()
        if row is None:
            return _missing(kind, ref)
        open_ = row["status"] in OPEN_CARD_STATUSES
        href = f"/#card={quote(ref, safe='')}" if open_ else answered.anchor_href(ref)
        state = "waiting on you" if open_ else str(row["status"]).replace("_", " ")
        at = latest(row["updated_at"], row["answered_at"])
        return Item(kind, ref, str(row["title"]), href, open_, state, at)
    if kind == "inbox":
        row = conn.execute("SELECT * FROM inbox_items WHERE id = ?", (ref,)).fetchone()
        if row is None:
            return _missing(kind, ref)
        open_ = row["state"] == "open"
        who = row["sender"] or "someone"
        label = f"{who}: {clip(row['text'], 80)}"
        state = "waiting on your reply" if open_ else str(row["state"])
        return Item(
            kind, ref, label, f"/replies/{quote(ref, safe='')}", open_, state, row["updated_at"]
        )
    if kind == "note":
        row = conn.execute("SELECT * FROM memory_items WHERE id = ?", (ref,)).fetchone()
        if row is None:
            return _missing(kind, ref)
        return Item(
            kind, ref, clip(row["text"]), None, False, str(row["status"]), row["updated_at"]
        )
    raise WorkstreamError(f"unknown kind {kind!r}")


def messages(conn: sqlite3.Connection, key: str | None) -> list[Message]:
    """The messages the user sent from ``key``'s page (``None``: from ``/workstreams``)."""
    out = []
    for row in conn.execute(
        "SELECT * FROM app_requests WHERE kind = ? ORDER BY id", (wake.APP_MESSAGE,)
    ):
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if payload.get("workstream") != key:
            continue
        out.append(
            Message(
                id=int(row["id"]),
                text=str(payload.get("text") or ""),
                sent_at=str(row["created_at"]),
                seen_at=row["seen_at"],
                replied_at=row["handled_at"],
                reply=row["handled_note"],
            )
        )
    return out


def _load(ctx: Context, row: sqlite3.Row) -> Workstream:
    conn = ctx.conn
    ws = Workstream(
        key=str(row["key"]),
        title=str(row["title"]),
        summary=str(row["summary"] or ""),
        updated_at=str(row["updated_at"]),
        retired_at=row["retired_at"],
    )
    task_ids: list[int] = []
    for link in conn.execute(
        "SELECT * FROM workstream_links WHERE workstream_id = ? ORDER BY position, id",
        (row["id"],),
    ):
        if link["kind"] == "url":
            ws.links.append((str(link["url"]), str(link["label"] or link["url"])))
        elif link["kind"] == "task":
            task_ids.append(int(link["ref"]))
        else:
            ws.items.append(item_for(ctx, str(link["kind"]), str(link["ref"])))
            if link["kind"] == "run":
                task_ids += [
                    int(t["id"])
                    for t in conn.execute(
                        "SELECT id FROM tasks WHERE run_id = ? ORDER BY id", (link["ref"],)
                    )
                ]
    seen: set[int] = set()
    for tid in task_ids:
        if tid in seen:
            continue
        seen.add(tid)
        t = conn.execute(_TASK_SQL + "WHERE t.id = ?", (tid,)).fetchone()
        if t is None:
            ws.items.append(_missing("task", str(tid)))
        else:
            ws.tasks.append(_task_line(ctx, t))
    ws.messages = messages(conn, ws.key)
    ws.last_activity = latest(
        ws.updated_at,
        *(t.at for t in ws.tasks),
        *(i.at for i in ws.items),
        *(m.sent_at for m in ws.messages),
        *(m.replied_at for m in ws.messages),
    )
    ws.active = any(t.open for t in ws.tasks) or any(i.open for i in ws.items)
    ws.active = ws.active or ctx.recent(ws.last_activity)
    if ws.retired:
        ws.active = False
    return ws


def _order(ws: Workstream) -> tuple:
    at = _parse(ws.last_activity) or datetime(1970, 1, 1, tzinfo=UTC)
    return (-at.timestamp(), ws.title.lower())


def all_workstreams(ctx: Context) -> list[Workstream]:
    """Every workstream, newest activity first."""
    rows = ctx.conn.execute("SELECT * FROM workstreams ORDER BY id").fetchall()
    return sorted((_load(ctx, r) for r in rows), key=_order)


def get(ctx: Context, key: str) -> Workstream | None:
    row = ctx.conn.execute("SELECT * FROM workstreams WHERE key = ?", (key,)).fetchone()
    return _load(ctx, row) if row is not None else None


def exists(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM workstreams WHERE key = ?", (key,)).fetchone()


# --------------------------------------------------------------------------- unsorted


@dataclass
class Unsorted:
    """Open work that no workstream links to yet."""

    tasks: list[TaskLine] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.tasks or self.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tasks": [t.__dict__ for t in self.tasks],
            "items": [i.__dict__ for i in self.items],
        }


def unsorted(ctx: Context) -> Unsorted:
    """Every open task, open run, open to-do and active routine no live workstream covers.

    A task is covered when a workstream links it or its run; a run when one links it
    or any of its tasks; a to-do when one links it, its task or its run. Retired
    workstreams cover nothing, so their open work comes back here.
    """
    conn = ctx.conn
    linked: dict[str, set[str]] = {k: set() for k in ITEM_KINDS}
    for r in conn.execute(
        "SELECT l.kind, l.ref FROM workstream_links l JOIN workstreams w ON w.id = l.workstream_id "
        "WHERE w.retired_at IS NULL AND l.kind != 'url'"
    ):
        linked.setdefault(r["kind"], set()).add(str(r["ref"]))
    runs = set(linked["run"])
    tasks_ = set(linked["task"])
    for r in conn.execute("SELECT id, run_id FROM tasks"):
        if str(r["run_id"]) in linked["run"]:
            tasks_.add(str(r["id"]))
        if str(r["id"]) in linked["task"]:
            runs.add(str(r["run_id"]))
    out = Unsorted()
    shown_runs: set[str] = set()
    for tid in sorted(ctx.active_tasks):
        if str(tid) in tasks_:
            continue
        row = conn.execute(_TASK_SQL + "WHERE t.id = ?", (tid,)).fetchone()
        if row is not None:
            out.tasks.append(_task_line(ctx, row))
            shown_runs.add(str(row["run_id"]))
    marks = ",".join("?" for _ in OPEN_RUN_STATUSES)
    for r in conn.execute(
        f"SELECT id FROM runs WHERE status IN ({marks}) ORDER BY id", OPEN_RUN_STATUSES
    ):
        rid = str(r["id"])
        if rid not in runs and rid not in shown_runs:
            out.items.append(item_for(ctx, "run", rid))
    for r in conn.execute("SELECT * FROM todos WHERE status = 'open' ORDER BY position, id"):
        if str(r["id"]) in linked["todo"]:
            continue
        if r["task_id"] is not None and str(r["task_id"]) in tasks_:
            continue
        if r["run_id"] is not None and str(r["run_id"]) in runs:
            continue
        out.items.append(item_for(ctx, "todo", str(r["id"])))
    from middle_manager.command_center import routines

    for name, routine, _err in routines.list_routines():
        if routine is None or name in linked["routine"]:
            continue
        item = _routine_item(ctx, name)
        if item.open:
            out.items.append(item)
    return out


# --------------------------------------------------------------------------- messages


def send_message(conn: sqlite3.Connection, text: str, key: str | None = None) -> int:
    """Record a message to the manager and raise ``app_message``; return the request id.

    The subject (what the Stop and session-start hooks, ``mm app pending`` and ``mm
    wait`` show as the request's one line) holds no text anyone typed: only the
    request's id and the workstream's key, which :data:`KEY` keeps to letters, digits
    and ``. _ -``. The user's words go only in the summary, JSON-encoded after "The
    user wrote:", and the payload, so nothing in them can close a quote or start a
    line of its own in a hook line. The workstream's title stays out too.
    """
    text = (text or "").strip()
    if not text:
        raise WorkstreamError("write a message first")
    if len(text) > MAX_MESSAGE:
        raise WorkstreamError(f"a message is at most {MAX_MESSAGE} characters")
    if key:
        if not KEY.match(key) or exists(conn, key) is None:
            raise WorkstreamError(f"there is no workstream {key!r}")
        subject = f"Message from the Command Center (#{{id}}, workstream {key})"
    else:
        subject = "Message from the Command Center (#{id})"
    return wake.raise_request(
        conn,
        kind=wake.APP_MESSAGE,
        subject=subject,
        summary=f"The user wrote: {json.dumps(text)}"
        + (f" (workstream {key}; `mm workstream show {key}`)" if key else ""),
        ack='mm app reply {id} --text "<your reply>"',
        payload={"workstream": key or None, "text": text},
        subject_has_id=True,
    )


# --------------------------------------------------------------------------- the CLI


def describe(ws: Workstream) -> str:
    """One workstream as ``mm workstream list`` prints it."""
    state = "retired" if ws.retired else ("active" if ws.active else "inactive")
    counts = f"{len(ws.tasks)} task(s), {ws.open_items} open item(s), {len(ws.links)} link(s)"
    return f"{ws.key} [{state}] {ws.title} — {counts}; last activity {ws.last_activity or 'never'}"


def show(ws: Workstream) -> str:
    """One workstream in full, as ``mm workstream show`` prints it."""
    state = "retired" if ws.retired else ("active" if ws.active else "inactive")
    lines = [f"{ws.title} ({ws.key}, {state})", f"last activity: {ws.last_activity or 'never'}"]
    if ws.summary:
        lines += ["", ws.summary]
    if ws.tasks:
        lines += ["", "tasks:"]
        lines += [f"  #{t.id} [{t.status}{', open' if t.open else ''}] {t.title}" for t in ws.tasks]
    if ws.items:
        lines += ["", "items:"]
        lines += [
            f"  {i.kind} {i.ref} [{i.state}{', open' if i.open else ''}] {i.label}"
            for i in ws.items
        ]
    if ws.links:
        lines += ["", "links:"] + [f"  {label}: {url}" for url, label in ws.links]
    if ws.messages:
        lines += ["", "messages:"]
        for m in ws.messages:
            lines.append(f"  #{m.id} [{m.state}] {clip(m.text, 100)}")
            if m.reply:
                lines.append(f"      reply: {clip(m.reply, 100)}")
    return "\n".join(lines)
