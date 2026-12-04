"""Replies: Slack mentions waiting on the user's reply.

mm has no Slack access and never sends anything. The manager session reads Slack
through its own tools and pushes what it finds in:

- ``mm inbox sync --file mentions.json`` upserts the open mentions. An item marked
  ``replied``, or missing from a sync that says it is ``complete``, drops off, and
  any draft or send the user asked for on it is withdrawn from ``mm app pending``:
  someone already answered, so posting the approved text would be a second reply.
- ``mm inbox status --state ok|not_configured|needs_auth|error`` records whether
  the session could reach Slack at all, so the app can say what to do.

The user works the list in the browser. "Propose a response" raises
``inbox_draft_requested``; the manager writes one back with ``mm inbox draft``.
"Send" raises ``inbox_send_requested`` with the exact final text; the manager
sends it through its own Slack tools and confirms with ``mm inbox sent``.

People are addressed in a draft as Slack mentions, ``<@USERID>``, never by plain
name, so they are notified. The sync carries each person's user id (the sender,
everyone in the thread) and, when it has one, their display name; the app shows
the name and keeps the raw mention in the text that is sent.

The sync file is either a list of mentions or an object::

    {"complete": true,
     "users": {"U0123": "Ana Lima"},
     "mentions": [{"id": "C01-1733000000.000100", "channel_id": "C01",
                   "channel_name": "web-app", "sender": "Ana Lima",
                   "sender_id": "U0123", "text": "<@U0999> can you look?",
                   "permalink": "https://example.slack.test/archives/...",
                   "ts": "1733000000.000100", "replied": false,
                   "thread": [{"sender": "Ben", "user_id": "U0456",
                               "text": "...", "ts": "..."}]}]}

Everything in it is untrusted text and escaped wherever it is shown.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

from middle_manager.command_center import wake

STATES = ("ok", "not_configured", "needs_auth", "error")
STATE_KEY = "inbox_state"
DETAIL_KEY = "inbox_detail"
STATE_AT_KEY = "inbox_state_at"
SYNCED_KEY = "inbox_last_synced_at"

#: The fixed instructions the app shows for each connection state.
INSTRUCTIONS = {
    "not_configured": (
        "Slack isn't connected yet. Add the Slack connector to Claude Code or Codex, connect "
        "your workspace, and the list fills in on the next check."
    ),
    "needs_auth": (
        "Slack needs you to sign in again. In the manager session type /mcp, choose Slack, "
        "and sign in again."
    ),
    "error": "The last check of Slack failed. It will try again on the next check.",
    "stale": (
        "No check has run for a while. Open Claude Code or Codex in the Middle Manager folder "
        "so the checks resume."
    ),
    "never": (
        "Nothing has been checked yet. Open Claude Code or Codex in the Middle Manager folder; "
        "the manager checks Slack every few minutes and fills this in."
    ),
}

_MENTION = re.compile(r"&lt;@([A-Z0-9]{2,32})(?:\|([^&<>]{1,80}))?&gt;")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_USER_ID = re.compile(r"^[A-Z0-9]{2,32}$")


class InboxError(Exception):
    pass


# --------------------------------------------------------------------------- sync


def _str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _thread(raw: Any) -> list[dict[str, str | None]]:
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:100]:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "sender": _str(item.get("sender")),
                "user_id": _str(item.get("user_id") or item.get("sender_id")),
                "text": _str(item.get("text")) or "",
                "ts": _str(item.get("ts")),
            }
        )
    return out


def _users(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if _USER_ID.match(str(k)) and isinstance(v, str)}


def parse_sync(data: Any) -> tuple[list[dict[str, Any]], bool, dict[str, str]]:
    """The mentions, whether the sync is complete, and the user-id -> name map."""
    if isinstance(data, list):
        return data, False, {}
    if not isinstance(data, dict):
        raise InboxError("the sync file is a list of mentions or an object with 'mentions'")
    mentions = data.get("mentions", [])
    if not isinstance(mentions, list):
        raise InboxError("'mentions' must be a list")
    return mentions, bool(data.get("complete")), _users(data.get("users"))


def sync(
    conn: sqlite3.Connection,
    mentions: list[dict[str, Any]],
    *,
    complete: bool = False,
    users: dict[str, str] | None = None,
) -> dict[str, int]:
    """Upsert open mentions; drop replied ones, and on a complete sync the missing ones."""
    now = wake.now_iso()
    users = dict(users or {})
    seen: set[str] = set()
    counts = {"added": 0, "updated": 0, "dropped": 0}
    dropped: list[str] = []
    for raw in mentions:
        if not isinstance(raw, dict):
            raise InboxError("each mention is an object")
        item_id = _str(raw.get("id"))
        if not item_id or not _ID.match(item_id):
            raise InboxError(
                f"a mention needs an id of letters, digits and . _ : -, got {item_id!r}"
            )
        seen.add(item_id)
        names = dict(users)
        names.update(_users(raw.get("users")))
        sender_id = _str(raw.get("sender_id") or raw.get("user_id"))
        if sender_id and raw.get("sender") and sender_id not in names:
            names[sender_id] = str(raw["sender"])
        thread = _thread(raw.get("thread"))
        for entry in thread:
            if entry["user_id"] and entry["sender"] and entry["user_id"] not in names:
                names[str(entry["user_id"])] = str(entry["sender"])
        existing = conn.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
        if raw.get("replied"):
            if existing is not None and existing["state"] == "open":
                conn.execute(
                    "UPDATE inbox_items SET state = 'dropped', updated_at = ? WHERE id = ?",
                    (now, item_id),
                )
                counts["dropped"] += 1
                dropped.append(item_id)
            continue
        values = (
            _str(raw.get("channel_id")),
            _str(raw.get("channel_name")),
            _str(raw.get("sender")),
            sender_id,
            _str(raw.get("text")) or "",
            _str(raw.get("permalink")),
            json.dumps(thread),
            json.dumps(names),
            _str(raw.get("ts")),
        )
        if existing is None:
            conn.execute(
                "INSERT INTO inbox_items (channel_id, channel_name, sender, sender_id, text, "
                "permalink, thread, users, ts, id, state, first_seen_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (*values, item_id, now, now),
            )
            counts["added"] += 1
        else:
            conn.execute(
                "UPDATE inbox_items SET channel_id = ?, channel_name = ?, sender = ?, "
                "sender_id = ?, text = ?, permalink = ?, thread = ?, users = ?, ts = ?, "
                "state = CASE WHEN state = 'dropped' THEN 'open' ELSE state END, "
                "updated_at = ? WHERE id = ?",
                (*values, now, item_id),
            )
            counts["updated"] += 1
    if complete:
        for row in conn.execute("SELECT id FROM inbox_items WHERE state = 'open'").fetchall():
            if row["id"] not in seen:
                conn.execute(
                    "UPDATE inbox_items SET state = 'dropped', updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                counts["dropped"] += 1
                dropped.append(row["id"])
    conn.commit()
    for item_id in dropped:
        _withdraw_requests(conn, item_id)
    wake.set_meta(conn, SYNCED_KEY, now)
    # A sync that worked means the connection works.
    if wake.get_meta(conn, STATE_KEY) != "ok":
        set_status(conn, "ok")
    return counts


def set_status(conn: sqlite3.Connection, state: str, detail: str | None = None) -> None:
    if state not in STATES:
        raise InboxError(f"--state must be one of {', '.join(STATES)}")
    wake.set_meta(conn, STATE_KEY, state)
    wake.set_meta(conn, DETAIL_KEY, (detail or "").strip() or None)
    wake.set_meta(conn, STATE_AT_KEY, wake.now_iso())


# --------------------------------------------------------------------------- reading


def get(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise InboxError(f"no mention {item_id!r} (see `mm inbox list`)")
    return row


def open_items(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Mentions waiting on a reply, oldest message first."""
    rows = conn.execute("SELECT * FROM inbox_items WHERE state = 'open'").fetchall()
    return sorted(rows, key=lambda r: (_ts_float(r["ts"]), r["id"]))


def open_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM inbox_items WHERE state = 'open'").fetchone()[0])


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Open mentions the user asked the manager to draft or send, waiting on it."""
    return [
        r
        for r in open_items(conn)
        if (r["draft_requested_at"] and not r["draft"]) or r["send_requested_at"]
    ]


def _ts_float(ts: str | None) -> float:
    try:
        return float(ts or 0)
    except ValueError:
        return 0.0


def message_time(ts: str | None) -> datetime | None:
    value = _ts_float(ts)
    return datetime.fromtimestamp(value, UTC) if value > 0 else None


def status(conn: sqlite3.Connection, interval_minutes: int, *, now: datetime | None = None) -> dict:
    """The connection state the app shows: ok, not_configured, needs_auth, error, stale, never."""
    state = wake.get_meta(conn, STATE_KEY)
    synced = wake.freshness(wake.get_meta(conn, SYNCED_KEY), interval_minutes, now=now)
    if state in ("not_configured", "needs_auth", "error"):
        shown = state
    elif synced.never:
        shown = "never"
    elif synced.stale:
        shown = "stale"
    else:
        shown = "ok"
    return {
        "state": shown,
        "reported": state,
        "detail": wake.get_meta(conn, DETAIL_KEY),
        "synced_at": synced.at.isoformat() if synced.at else None,
        "synced_ago": synced.ago,
        "instructions": INSTRUCTIONS.get(shown),
    }


# --------------------------------------------------------------------------- the loop


def request_draft(conn: sqlite3.Connection, item_id: str) -> int:
    row = get(conn, item_id)
    if row["state"] != "open":
        raise InboxError(f"mention {item_id} is already {row['state']}")
    now = wake.now_iso()
    conn.execute(
        "UPDATE inbox_items SET draft_requested_at = ?, draft = NULL, draft_at = NULL, "
        "updated_at = ? WHERE id = ?",
        (now, now, item_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.DRAFT_REQUESTED, item_id=item_id)  # a new ask replaces it
    who = row["sender"] or "someone"
    where = f" in #{row['channel_name']}" if row["channel_name"] else ""
    return wake.raise_request(
        conn,
        kind=wake.DRAFT_REQUESTED,
        subject=f"Draft a reply to {who}{where}",
        summary=f"Read mention {item_id} (`mm inbox show {item_id}`) and its thread, and draft a "
        "reply addressing people as <@USERID> mentions.",
        ack=f"mm inbox draft {item_id} --file draft.txt",
        payload={"item_id": item_id},
    )


def write_draft(conn: sqlite3.Connection, item_id: str, text: str) -> None:
    get(conn, item_id)
    text = text.strip()
    if not text:
        raise InboxError("the draft is empty")
    now = wake.now_iso()
    conn.execute(
        "UPDATE inbox_items SET draft = ?, draft_at = ?, updated_at = ? WHERE id = ?",
        (text, now, now, item_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.DRAFT_REQUESTED, item_id=item_id)


def request_send(conn: sqlite3.Connection, item_id: str, text: str) -> int:
    row = get(conn, item_id)
    if row["state"] != "open":
        raise InboxError(f"mention {item_id} is already {row['state']}")
    text = text.strip()
    if not text:
        raise InboxError("there is nothing to send")
    now = wake.now_iso()
    conn.execute(
        "UPDATE inbox_items SET send_text = ?, send_requested_at = ?, updated_at = ? WHERE id = ?",
        (text, now, now, item_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.SEND_REQUESTED, item_id=item_id)  # a newer text replaces it
    who = row["sender"] or "someone"
    return wake.raise_request(
        conn,
        kind=wake.SEND_REQUESTED,
        subject=f"Send the approved reply to {who}",
        summary=(
            f"Reply in the thread of {row['permalink'] or item_id} "
            f"(channel {row['channel_id'] or '?'}, thread ts {row['ts'] or '?'}) with exactly "
            "this text: " + json.dumps(text)
        ),
        ack=f"mm inbox sent {item_id} --ts <ts of the sent message>",
        payload={"item_id": item_id, "text": text},
    )


def _withdraw_requests(conn: sqlite3.Connection, item_id: str) -> None:
    """Take a dropped mention's draft and send requests out of ``mm app pending``."""
    wake.handle_matching(conn, wake.SEND_REQUESTED, item_id=item_id)
    wake.handle_matching(conn, wake.DRAFT_REQUESTED, item_id=item_id)


def release(conn: sqlite3.Connection, request: sqlite3.Row) -> str | None:
    """A draft or send request the manager acked without doing it: hand the reply back.

    ``mm app ack`` on an ``inbox_send_requested`` means the reply was not posted (the
    post failed, or the manager decided not to): without this the Replies page says
    "Sending…" forever and the user cannot approve it again. The approved text stays
    as the draft. Returns what the user now sees, or ``None`` when nothing changed.
    """
    if request["kind"] not in (wake.SEND_REQUESTED, wake.DRAFT_REQUESTED):
        return None
    item_id = json.loads(request["payload"] or "{}").get("item_id")
    row = conn.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
    if row is None or row["state"] != "open":
        return None
    now = wake.now_iso()
    if request["kind"] == wake.SEND_REQUESTED and row["send_requested_at"]:
        conn.execute(
            "UPDATE inbox_items SET send_requested_at = NULL, "
            "draft = COALESCE(send_text, draft), updated_at = ? WHERE id = ?",
            (now, item_id),
        )
        conn.commit()
        return "the reply was not sent; it is back to a draft the user can send again"
    if request["kind"] == wake.DRAFT_REQUESTED and row["draft_requested_at"] and not row["draft"]:
        conn.execute(
            "UPDATE inbox_items SET draft_requested_at = NULL, updated_at = ? WHERE id = ?",
            (now, item_id),
        )
        conn.commit()
        return "no draft was written; the user can ask for one again"
    return None


def mark_sent(conn: sqlite3.Connection, item_id: str, ts: str) -> None:
    row = get(conn, item_id)
    if row["state"] == "sent":
        raise InboxError(f"mention {item_id} was already marked sent")
    now = wake.now_iso()
    conn.execute(
        "UPDATE inbox_items SET state = 'sent', sent_ts = ?, sent_at = ?, updated_at = ? "
        "WHERE id = ?",
        (ts, now, now, item_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.SEND_REQUESTED, item_id=item_id)
    wake.handle_matching(conn, wake.DRAFT_REQUESTED, item_id=item_id)


def phase(row: sqlite3.Row) -> str:
    """Where one mention is in the loop: new, drafting, drafted, sending, sent, dropped."""
    if row["state"] != "open":
        return row["state"]
    if row["send_requested_at"]:
        return "sending"
    if row["draft"]:
        return "drafted"
    if row["draft_requested_at"]:
        return "drafting"
    return "new"


def to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "phase": phase(row),
        "draft": row["draft"],
        "draft_at": row["draft_at"],
        "draft_requested_at": row["draft_requested_at"],
        "send_requested_at": row["send_requested_at"],
        "sent_at": row["sent_at"],
        "sent_ts": row["sent_ts"],
    }


# --------------------------------------------------------------------------- rendering


def users_of(row: sqlite3.Row) -> dict[str, str]:
    try:
        return _users(json.loads(row["users"] or "{}"))
    except ValueError:
        return {}


def thread_of(row: sqlite3.Row) -> list[dict[str, Any]]:
    try:
        return _thread(json.loads(row["thread"] or "[]"))
    except ValueError:
        return []


def render_text(text: str, users: dict[str, str]) -> str:
    """Escape untrusted Slack text and show ``<@ID>`` mentions as the person's name."""
    escaped = html.escape(text or "")

    def name(match: re.Match[str]) -> str:
        user_id, label = match.group(1), match.group(2)
        shown = users.get(user_id) or (html.unescape(label) if label else None)
        if not shown:
            return f'<span class="cc-mention" title="{user_id}">@{user_id}</span>'
        return (
            f'<span class="cc-mention" title="{user_id}">@{html.escape(shown, quote=True)}</span>'
        )

    return _MENTION.sub(name, escaped).replace("\n", "<br>")
