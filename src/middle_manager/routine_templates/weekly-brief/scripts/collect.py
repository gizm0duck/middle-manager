"""Step 1 of the weekly brief: what Middle Manager already knows, in one JSON file. No model.

Reads the home's state database read-only: tasks finished since the last brief and
in flight, the pull requests they opened, what waits on you, the open deck and
to-dos, Slack mentions without a reply, and last week's brief. Turns what waits
on you into candidate items (each with its source link and one reason), and lists
the sources the recipe names for the next step to read, with each one's cursor.
Writes ``$MM_STEP_OUTPUT``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import weekly

#: Task statuses that wait on the manager or the user, and what each one means here.
NEEDS_YOU = {
    "worker_done": ("review", "blocks others", "Finished work waits on review"),
    "blocked": ("asks", "asked of you", "A worker asked a question and is waiting"),
    "worker_stopped": ("risk", "at risk", "The worker stopped before it finished"),
    "needs_recovery": ("risk", "at risk", "The worker ended and the task needs recovery"),
    "failed": ("risk", "at risk", "The task failed and needs a decision"),
}
IN_FLIGHT = ("requested", "in_progress")
DONE = ("delivered", "closed")
WATERMARK = "weekly-brief:{}"
#: How many of an earlier brief's items are carried forward (for "recurring").
MAX_LAST_ITEMS = 40
MENTION = re.compile(r"<@([A-Z0-9]+)>")


#: Why the state database could not be read, as the brief says it; empty when it was.
PROBLEMS: list[str] = []


def _problem(text: str) -> None:
    if text not in PROBLEMS:
        PROBLEMS.append(text)


def _connect(home: Path) -> sqlite3.Connection | None:
    path = home / "state.db"
    if not path.is_file():
        _problem("there is no state database in this home")
        return None
    try:
        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.Error as exc:
        _problem(f"the state database could not be read ({exc})")
        return None
    return conn


def _rows(conn: sqlite3.Connection | None, sql: str, *args: Any) -> list[sqlite3.Row]:
    """Rows of a read-only query; a failure is recorded, so the brief says it read less."""
    if conn is None:
        return []
    try:
        return list(conn.execute(sql, args).fetchall())
    except sqlite3.Error as exc:
        _problem(f"part of the state database could not be read ({exc})")
        return []


def _base_url() -> str:
    try:
        from middle_manager.command_center import server
        from middle_manager.config import app_policy

        return server.url(app_policy().port)
    except Exception:  # noqa: BLE001 - a link base is never worth failing the run
        return "http://127.0.0.1:8765/"


def _day(stamp: str | None, tz: str) -> str:
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return ""
    local = at.astimezone(ZoneInfo(tz))
    return f"{local.day} {weekly.MONTHS[local.month - 1][:3]}"


def _since(last: dict[str, Any] | None, now: datetime) -> str:
    """When the last brief of an earlier week was built (its run started), else a week ago."""
    if last and last.get("started_at"):
        return str(last["started_at"])
    return (now - timedelta(days=7)).isoformat(timespec="seconds")


def _pr_urls(conn) -> dict[int, str]:
    out: dict[int, str] = {}
    for row in _rows(
        conn, "SELECT task_id, payload FROM events WHERE kind = 'delivered' ORDER BY id"
    ):
        try:
            url = json.loads(row["payload"] or "{}").get("pr_url")
        except ValueError:
            continue
        if isinstance(url, str) and weekly.is_link(url):
            out[int(row["task_id"])] = url
    return out


def _tasks(conn, base: str, since: str, tz: str) -> dict[str, list[dict[str, Any]]]:
    prs = _pr_urls(conn)
    out: dict[str, list[dict[str, Any]]] = {"done": [], "in_flight": [], "needs_you": []}
    rows = _rows(
        conn,
        "SELECT t.id, t.title, t.status, t.updated_at, t.merged_at, r.name AS repo FROM tasks t "
        "LEFT JOIN repos r ON r.id = t.repo_id ORDER BY t.id",
    )
    for row in rows:
        task = {
            "task_id": row["id"],
            "title": weekly.cap(row["title"], "title"),
            "repo": row["repo"],
            "status": row["status"],
            "updated_at": row["updated_at"],
            "url": f"{base}history/task/{row['id']}",
            "pr_url": prs.get(row["id"]),
            "merged": bool(row["merged_at"]),
        }
        if row["status"] in DONE and str(row["updated_at"]) >= since:
            out["done"].append(task)
        elif row["status"] in IN_FLIGHT:
            out["in_flight"].append(task)
        elif row["status"] in NEEDS_YOU:
            out["needs_you"].append(task)
    return out


def _candidates(mm: dict[str, Any], tz: str) -> list[dict[str, Any]]:
    """What waits on you in Middle Manager, as items with a source and a reason."""
    out = []
    for task in mm["needs_you"]:
        category, reason, what = NEEDS_YOU[task["status"]]
        repo = f" in {task['repo']}" if task["repo"] else ""
        out.append(
            {
                "title": f"{task['title']}: {what.lower()}",
                "short": task["title"],
                "body": f"{what}{repo}. Task {task['task_id']}, last moved "
                f"{_day(task['updated_at'], tz)}.",
                "category": category,
                "reason": reason,
                "source": {
                    "kind": "Middle Manager",
                    "label": f"task {task['task_id']} in Middle Manager",
                    "url": task["url"],
                },
                "from": "middle-manager",
                "same_as": task["pr_url"] or "",
            }
        )
    for pr in mm["pull_requests"]:
        out.append(
            {
                "title": f"Merge or send back the pull request for {pr['title']}",
                "short": pr["title"],
                "body": f"Delivered, reviewed and waiting for a merge. Task {pr['task_id']}.",
                "category": "review",
                "reason": "blocks others",
                "source": {
                    "kind": "Code forge",
                    "label": f"pull request for task {pr['task_id']}",
                    "url": pr["url"],
                },
                "from": "middle-manager",
            }
        )
    for card in mm["deck"]:
        out.append(
            {
                "title": card["title"],
                "short": card["title"],
                "body": f"On your deck since {_day(card['created_at'], tz)}.",
                "category": "decide",
                "reason": "asked of you",
                "source": {
                    "kind": "Middle Manager",
                    "label": "card on your deck",
                    "url": card["url"],
                },
                "from": "middle-manager",
            }
        )
    for mention in mm["mentions"]:
        out.append(
            {
                "title": f"Answer {mention['sender']}",
                "short": f"{mention['sender']}: {mention['text'][:40]}",
                "body": mention["text"],
                "category": "asks",
                "reason": "asked of you",
                "source": {
                    "kind": "Chat",
                    "label": mention["label"],
                    "url": mention["permalink"] or "",
                },
                "from": "chat",
            }
        )
    return out


def _named(text: str, users: dict[str, Any]) -> str:
    """Slack's ``<@U123>`` as ``@name``, from the mention's own users."""
    return MENTION.sub(lambda m: "@" + str(users.get(m.group(1), m.group(1))), text)


def _mentions(conn, tz: str) -> list[dict[str, Any]]:
    out = []
    for row in _rows(
        conn,
        "SELECT id, channel_name, sender, text, permalink, users, first_seen_at FROM inbox_items "
        "WHERE state = 'open' ORDER BY first_seen_at",
    ):
        where = f"#{row['channel_name']}" if row["channel_name"] else "a direct message"
        try:
            users = json.loads(row["users"] or "{}")
        except ValueError:
            users = {}
        text = _named(str(row["text"] or ""), users)
        out.append(
            {
                "id": row["id"],
                "sender": weekly.cap(row["sender"] or "someone", "label"),
                "text": weekly.cap(text, "body"),
                "permalink": row["permalink"],
                "label": f"{where}, {_day(row['first_seen_at'], tz)}",
            }
        )
    return out


def _last_brief(conn, this_week: str) -> dict[str, Any] | None:
    """The brief of the newest earlier week, from the routine's finished runs.

    A run of this same week (a brief built again) is never last week's: it would
    count this week's own items as carried over. Of several runs for one week, the
    newest counts, and the two weeks before it give ``earlier_urls`` (for
    "recurring").
    """
    rows = _rows(
        conn,
        "SELECT run_id, started_at, output_path FROM routine_runs WHERE routine = ? "
        "AND status = 'succeeded' ORDER BY started_at DESC LIMIT 30",
        os.environ.get("MM_ROUTINE", "weekly-brief"),
    )
    briefs: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            data = json.loads(Path(row["output_path"]).read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            continue
        key = data.get("doc_key") if isinstance(data, dict) else None
        if not isinstance(key, str) or key >= this_week or key in briefs:
            continue
        focus = data.get("focus") if isinstance(data.get("focus"), list) else []
        items = data.get("items") if isinstance(data.get("items"), list) else []
        briefs[key] = {
            "run_id": row["run_id"],
            "started_at": row["started_at"],
            "doc_key": key,
            "title": weekly.cap(data.get("title"), "title"),
            # What an earlier brief brings forward is capped: it is collected text too.
            "focus": [weekly.cap(f, "line") for f in focus[:3]],
            "items": [
                {
                    "title": weekly.cap(i.get("title"), "title"),
                    "url": i.get("url") if weekly.is_link(i.get("url")) else None,
                }
                for i in items[:MAX_LAST_ITEMS]
                if isinstance(i, dict)
            ],
        }
        if len(briefs) == 3:
            break
    if not briefs:
        return None
    newest = sorted(briefs.values(), key=lambda b: b["doc_key"], reverse=True)
    last = dict(newest[0])
    last["earlier_urls"] = [[i.get("url") for i in b["items"]] for b in newest[1:]]
    return last


def main() -> None:
    home = weekly.env_path("MM_HOME")
    state = weekly.env_path("MM_STATE_DIR")
    inputs = weekly.read_json(weekly.env_path("MM_INPUTS"))
    tz = weekly.zone()
    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo(tz)).date()
    given = str(inputs.get("week_of") or "")
    monday = weekly.monday_of(given, today, os.environ.get("MM_PERIOD", ""))
    the_week = weekly.week(monday, tz)
    recipe, recipe_path = weekly.recipe(state)

    conn = _connect(home)
    base = _base_url()
    this_key = weekly.doc_key(the_week["monday"])
    last = _last_brief(conn, this_key)
    since = _since(last, now)
    mm: dict[str, Any] = _tasks(conn, base, since, tz)
    mm["pull_requests"] = [
        {"task_id": t["task_id"], "title": t["title"], "url": t["pr_url"]}
        for t in mm["done"]
        if t["pr_url"] and t["status"] == "delivered" and not t["merged"]
    ]
    mm["deck"] = [
        {
            "key": r["key"],
            "title": weekly.cap(r["title"], "title"),
            "created_at": r["created_at"],
            "url": f"{base}#card={quote(r['key'], safe='')}",
        }
        for r in _rows(conn, "SELECT key, title, created_at FROM cards WHERE status = 'open'")
    ]
    mm["todos"] = [
        {
            "id": r["id"],
            "text": weekly.cap(r["text"], "line"),
            "blocked_on": weekly.cap(r["blocked_on"], "label") if r["blocked_on"] else None,
        }
        for r in _rows(
            conn, "SELECT id, text, blocked_on FROM todos WHERE status = 'open' ORDER BY position"
        )
    ]
    mm["mentions"] = _mentions(conn, tz)
    mm["base_url"] = base
    mm["problem"] = "; ".join(PROBLEMS) or None

    marks = {r["key"]: r["watermark"] for r in _rows(conn, "SELECT key, watermark FROM watermarks")}
    sources = []
    for source in recipe.get("sources", []):
        key = WATERMARK.format(source["id"])
        sources.append(
            {
                **source,
                "watermark_key": key,
                "read_since": marks.get(key) or since,
            }
        )
    candidates = _candidates(mm, tz)
    weekly.write_json(
        weekly.env_path("MM_STEP_OUTPUT"),
        {
            "summary": (
                f"{len(candidates)} item(s) from Middle Manager for the week of "
                f"{weekly.long_date(monday)}; {sum(1 for s in sources if s['read'] == 'judgment')} "
                "source(s) to read"
            ),
            "week": the_week,
            "since": since,
            "doc_key": this_key,
            "recipe": recipe,
            "recipe_path": str(recipe_path),
            "sources": sources,
            "mm": mm,
            "candidates": candidates,
            "last_brief": last,
            # A week asked for by name is the week this run built; the schedule
            # counts it (routines.due_status). Otherwise the run's own week stands.
            **({"period": the_week["monday"]} if given.strip() else {}),
        },
    )


if __name__ == "__main__":
    main()
