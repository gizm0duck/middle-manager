"""Step 5 of the weekly brief: render the page, publish it, move the cursors. No model.

Reads the ranked list (``rank.json`` in the run folder) and what the write
judgment wrote (``$MM_PREV_OUTPUT``), and refuses to render an item without a
source link and exactly one reason from the fixed list. Fills ``page.html``,
stores it as one document in the Command Center (``mm doc add --kind document``,
one key per week, so running again revises it and its comments stay), and only
then records each source's cursor with ``mm watermark set``. Writes
``$MM_STEP_OUTPUT``.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import weekly

TEMPLATE = Path(__file__).resolve().parent / "page.html"
#: Status words for last week's focus areas, and the class each one wears.
STATES = {"at risk": "risk", "slipping": "warn", "watch": "warn", "paused": "warn"}
REACH = {
    "connected": "Connected",
    "needs sign-in": "Needs sign-in",
    "needs auth": "Needs sign-in",
    "not connected": "Not connected",
    "not read": "Not read",
}
_REF = re.compile(r"\{(\d{1,3})\}")
_ITEM = re.compile(r"\{(\d{1,3})\}|\bitem (\d{1,3})\b")
_FRACTIONS = {0: "", 25: "¼", 50: "½", 75: "¾"}


class RenderRefused(ValueError):
    """The ranked list or the writing breaks a rule of the page; nothing is published."""


def esc(text: Any) -> str:
    return escape(str(text), quote=True)


def ext(url: str, text: str) -> str:
    return f'<a href="{esc(url)}" target="_blank" rel="noopener">{esc(text)}</a>'


def ref(n: int, text: str | None = None) -> str:
    """A link to item ``n`` on this page; ``_self``, since the frame's base target is the top."""
    n = int(n)
    return f'<a href="#i{n}" target="_self">{esc(text or f"item {n}")}</a>'


def hours(value: float) -> str:
    """2.25 as "2¼", 0.5 as "½", 3 as "3"."""
    quarters = round(value * 4)
    whole, part = divmod(quarters, 4)
    frac = _FRACTIONS[part * 25]
    return (f"{whole}" if whole or not frac else "") + frac or "0"


# --------------------------------------------------------------------------- checks


def _is_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def check(rank: dict[str, Any], writing: dict[str, Any]) -> list[str]:
    """Every reason the page may not render. Empty means it may.

    ``rank.json`` is checked again here, not trusted: it sits in the run folder
    while the write step runs. Every item has a source link and one listed
    reason; its number is a whole number, once; the sections are the seven, by
    id; and every focus area cites at least one ranked item as ``{N}``.
    """
    problems = []
    numbers: set[int] = set()
    for item in rank.get("items", []):
        n = item.get("n")
        if not _is_number(n) or n in numbers:
            problems.append(f"an item's number {n!r} is not a new whole number")
        else:
            numbers.add(n)
        for p in weekly.problems_with(item):
            problems.append(f"item {n} ({item.get('title')!r}): {p}")
    ids = [c.get("id") for c in rank.get("categories", []) if isinstance(c, dict)]
    if ids != list(weekly.CATEGORIES):
        problems.append(f"the sections are not the seven, in order: {ids!r}")
    for day, pinned in (rank.get("by_day") or {}).items():
        if not isinstance(pinned, list) or not all(p in numbers for p in pinned):
            problems.append(f"the week pins something that is not a ranked item on {day!r}")
    if not weekly.visible(writing.get("title")):
        problems.append("the writing has no title: the week's takeaway in one sentence")
    for f in writing.get("focus", []):
        if not isinstance(f, dict):
            continue
        text = f"{f.get('head', '')} {f.get('evidence', '')}"
        cited = [int(m.group(1)) for m in _REF.finditer(text)]
        if not cited:
            problems.append(
                f"a focus area cites no item ({weekly.cap(f.get('head'), 'short')!r}): "
                "each one names its evidence as {N}"
            )
        for n in cited:
            if n not in numbers:
                problems.append(f"a focus area points at item {n}, which is not in the ranked list")
    return problems


# --------------------------------------------------------------------------- pieces


def linkify(text: str, numbers: set[int]) -> str:
    """Escape ``text`` and make each "item N" and "{N}" a link to that item."""

    def link(m: re.Match[str]) -> str:
        n = int(m.group(1) or m.group(2))
        return ref(n) if n in numbers else m[0]

    return _ITEM.sub(link, esc(text))


def why(reason: str) -> str:
    cls = ' class="risk"' if reason == "at risk" else ""
    return f"<span{cls}>{esc(reason)}</span>"


def when(item: dict[str, Any], days: dict[str, dict[str, Any]]) -> str:
    day = days.get(item.get("day") or "")
    if not day:
        return ""
    clock = item.get("time") or ""
    if clock and item.get("end"):
        clock += f" to {item['end']}"
    date_part = f"{day['name']} {day['label'].split()[-1]} {day['month']}"
    return f"{date_part}, {clock}" if clock else date_part


def item_html(item: dict[str, Any], days: dict, numbers: set[int], body: str | None) -> str:
    n = int(item["n"])
    num = (
        f'<a class="num" href="#d{n}" target="_self">{n}</a>'
        if item.get("day") in days
        else f'<span class="num">{n}</span>'
    )
    at = when(item, days)
    at_html = f'<span class="when">{esc(at)}</span>' if at else ""
    src = item["source"]
    also = "".join(
        f" Also in {ext(a['url'], a.get('label') or a['url'])}."
        for a in item.get("also", [])
        if isinstance(a, dict) and weekly.is_link(a.get("url")) and a.get("url") != src["url"]
    )
    unverified = " Not verified at its source." if not item.get("verified", True) else ""
    return (
        f'<li id="i{n}">{num}<span class="t">{esc(item["title"])}</span>{at_html}'
        f'<span class="b">{linkify(body if body is not None else item.get("body", ""), numbers)}'
        f'</span><span class="m">Why: {why(item["reason"])}. '
        f"Source: {ext(src['url'], src['label'])}.{also}{unverified}</span></li>"
    )


def strip_html(rank: dict[str, Any], by_n: dict[int, dict], cats: dict, today: str) -> str:
    shape = {d["date"]: d for d in rank["shape"]["days"]}
    out = []
    for day in rank["week"]["days"]:
        mark = ' <span class="muted">today</span>' if day["date"] == today else ""
        s = shape.get(day["date"], {})
        if not rank.get("calendar_read"):
            load = "Calendar not read"
        elif s.get("no_room"):
            load = f'<span class="warn">{hours(s["meeting_hours"])} h of meetings, no room</span>'
        elif s.get("meetings"):
            load = f"{hours(s['meeting_hours'])} h of meetings"
        else:
            load = "No meetings"
        pins = []
        for n in rank["by_day"].get(day["date"], []):
            item = by_n[n]
            n = int(n)
            pins.append(
                f'<li id="d{n}"><span class="time">{esc(item.get("time") or "Any time")}</span>'
                f'<span class="num">{n}</span> {ref(n, item.get("short") or item["title"])}'
                f'<span class="cat">{esc(cats[item["category"]])}</span></li>'
            )
        body = (
            f'<ul class="pins">{"".join(pins)}</ul>'
            if pins
            else ('<span class="none">Nothing dated</span>')
        )
        out.append(
            f'<li><h3>{esc(day["label"])}{mark}</h3><span class="load">{load}</span>{body}</li>'
        )
    return (
        "<h2>The week</h2>\n"
        '<p class="cat-intro">Everything with a day or time this week. '
        "Each entry links to its item below, and each item's number links back here.</p>\n"
        f'<ol class="strip">{"".join(out)}</ol>'
    )


def shape_lines(rank: dict[str, Any], writing: dict[str, Any]) -> list[str]:
    given = [str(s) for s in writing.get("shape", []) if str(s).strip()]
    if given:
        return given
    if not rank.get("calendar_read"):
        return ["Your calendar was not read this week, so the shape of your week is unknown."]
    s = rank["shape"]
    lines = [
        f"About {hours(s['meeting_hours'])} hours of meetings and {hours(s['focus_hours'])} "
        f"hours of focus time in stretches of {hours(s['focus_block_hours'])} hours or more."
    ]
    names = {d["date"]: d["long"].split()[0] for d in rank["week"]["days"]}
    for date in s["no_room"]:
        lines.append(f"{names[date]} has no room: no free stretch long enough to focus.")
    return lines


def last_week_html(rank: dict[str, Any], writing: dict[str, Any], numbers: set[int]) -> str:
    rows = [r for r in writing.get("last_week", []) if isinstance(r, dict) and r.get("name")]
    note = str(writing.get("last_week_note") or "").strip()
    if not rows:
        if not rank.get("last_brief"):
            return (
                "<h2>Last week, closed out</h2>\n"
                "<p>This is the first weekly brief, so there is nothing to close out yet.</p>"
            )
        carried = rank.get("carried", [])
        done = rank.get("done", [])
        rows = [
            {"name": t["title"], "state": "Done", "text": "Finished in Middle Manager."}
            for t in done[:5]
        ]
        if carried:
            note = note or "Carried over: " + ", ".join(f"item {c['n']}" for c in carried) + "."
        if not rows:
            text = linkify(note, numbers) if note else "Nothing from last week was closed out."
            return f"<h2>Last week, closed out</h2>\n<p>{text}</p>"
    lis = []
    for r in rows:
        state = str(r.get("state") or "").strip()
        cls = STATES.get(state.lower(), "")
        word = f': <span class="state {cls}">{esc(state)}</span>.' if state else "."
        lis.append(
            f"<li><strong>{esc(r['name'])}</strong>{word} "
            f"{linkify(r.get('text', ''), numbers)}</li>"
        )
    out = f'<h2>Last week, closed out</h2>\n<ul class="closed">{"".join(lis)}</ul>'
    if note:
        out += f'\n<p class="muted">{linkify(note, numbers)}</p>'
    return out


def left_out_line(rank: dict[str, Any]) -> str:
    said = rank.get("left_out") or ""
    dropped = rank.get("dropped", [])
    if not dropped:
        return said or "Nothing was left out."
    counts: dict[str, int] = {}
    for d in dropped:
        w = d["why"]
        if w.startswith("the same as"):
            key = "same"
        elif w.startswith("over the budget"):
            key = "budget"
        elif w.startswith("over "):
            key = "limit"
        else:
            key = "rule"
        counts[key] = counts.get(key, 0) + 1
    words = {
        "budget": ("was over the recipe's budget", "were over the recipe's budget"),
        "rule": ("had no source link or no reason from the list",) * 2,
        "same": ("was the same as another item", "were the same as another item"),
        "limit": ("was over a limit of the recipe", "were over a limit of the recipe"),
    }
    parts = ", ".join(f"{n} {words[k][n != 1]}" for k, n in counts.items())
    tail = f"{len(dropped)} candidate(s) were left out: {parts}."
    return f"{said} {tail}".strip()


def sources_html(rank: dict[str, Any]) -> str:
    rows = []
    for s in rank["sources"]:
        reach = REACH.get(s["reach"], s["reach"].capitalize())
        cls = ' class="warn"' if s["reach"] not in ("connected",) else ""
        rows.append(
            f"<tr><td>{esc(s['label'])}</td><td>{esc(s['read'])}</td>"
            f'<td class="n">{int(s["used"])}</td><td{cls}>{esc(reach)}</td></tr>'
        )
    return (
        "<h2>Sources and coverage</h2>\n"
        '<div class="scroll"><table>\n'
        '<tr><th>Source</th><th>What was read</th><th class="n">In this brief</th>'
        "<th>Reach</th></tr>\n"
        f"{''.join(rows)}\n</table></div>\n"
        f'<p class="muted" style="margin-top:10px">{esc(left_out_line(rank))}</p>'
    )


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def footer(rank: dict[str, Any], run: dict[str, Any], built: datetime) -> str:
    stamp = f"{weekly.long_date(built.date())} at {built:%H:%M}"
    parts = [f"Built {stamp} with recipe v{rank.get('recipe_version', 1)}."]
    seconds = run.get("seconds")
    if seconds is not None:
        mins, secs = divmod(int(seconds), 60)
        took = _plural(secs, "second")
        if mins:
            took = f"{_plural(mins, 'minute')} {took}"
        cost = []
        if run.get("tokens"):
            cost.append(f"about {int(run['tokens']):,} tokens")
        if run.get("cost"):
            cost.append(f"${float(run['cost']):.2f}")
        parts.append(f"The run took {took}" + (f" and {' and '.join(cost)}" if cost else "") + ".")
    return f"<footer>{esc(' '.join(parts))}</footer>"


# --------------------------------------------------------------------------- the page


def shown_focus(rank: dict[str, Any], writing: dict[str, Any]) -> list[dict[str, Any]]:
    """The focus areas the page shows: those with a head, at most the recipe's limit."""
    focus = [f for f in writing.get("focus", []) if isinstance(f, dict) and f.get("head")]
    return focus[: rank.get("limits", {}).get("focus", 3)]


def render(
    rank: dict[str, Any],
    writing: dict[str, Any],
    *,
    run: dict[str, Any] | None = None,
    built: datetime | None = None,
    today: str = "",
) -> str:
    """The whole page; raises :class:`RenderRefused` with every problem instead."""
    problems = check(rank, writing)
    if problems:
        raise RenderRefused("the brief was not rendered:\n" + "\n".join(f"- {p}" for p in problems))
    run = run or {}
    built = built or datetime.now(UTC)
    items = rank["items"]
    by_n = {i["n"]: i for i in items}
    numbers = set(by_n)
    days = {d["date"]: d for d in rank["week"]["days"]}
    cats = {c["id"]: c["title"] for c in rank["categories"]}
    bodies = {str(k): str(v) for k, v in (writing.get("bodies") or {}).items()}
    limits = rank.get("limits", {})
    week = rank["week"]
    first, last = week["days"][0], week["days"][-1]
    dated = sum(1 for i in items if i.get("day"))
    sources = len({i.get("from") or i["source"].get("kind") for i in items})
    title = " ".join(str(writing["title"]).split())
    start = first["long"] if first["month"] != last["month"] else first["long"].rsplit(" ", 1)[0]
    sub = (
        f"Weekly brief, {start} to {last['long']}. {len(items)} item(s) from "
        f"{sources} source(s); {dated} of them fall on a day this week."
    )
    parts = [f"<h1>{esc(title)}</h1>", f'<p class="sub">{esc(sub)}</p>']

    focus = shown_focus(rank, writing)
    if focus:
        lis = "".join(
            f"<li><strong>{linkify(f['head'], numbers)}</strong> "
            f"{linkify(f.get('evidence', ''), numbers)}</li>"
            for f in focus
        )
        parts.append(f'<h2>Focus this week</h2>\n<ol class="focus">{lis}</ol>')

    parts.append(strip_html(rank, by_n, cats, today))

    for c in rank["categories"]:
        mine = [i for i in items if i["category"] == c["id"]]
        lis = "".join(item_html(i, days, numbers, bodies.get(str(i["n"]))) for i in mine)
        listing = (
            f'<ol class="items">{lis}</ol>' if mine else '<p class="none">Nothing this week.</p>'
        )
        parts.append(
            f'<h2 id="c-{esc(c["id"])}">{esc(c["title"])}</h2>\n'
            f'<p class="cat-intro">{esc(c["intro"])}</p>\n{listing}'
        )

    shape = "".join(f"<li>{linkify(s, numbers)}</li>" for s in shape_lines(rank, writing))
    parts.append(f'<h2>Your week\'s shape</h2>\n<ul class="shape">{shape}</ul>')
    parts.append(last_week_html(rank, writing, numbers))
    parts.append(sources_html(rank))

    said = [str(s) for s in writing.get("suggestions", []) if str(s).strip()]
    suggested = (said or rank.get("suggested", []))[: limits.get("suggestions", 2)]
    if suggested:
        lis = "".join(f"<li>{linkify(s, numbers)}</li>" for s in suggested)
        parts.append(
            f"<h2>Suggestions for the brief itself</h2>\n<ol>{lis}</ol>\n"
            '<p class="muted">Comment on a suggestion to say yes or no.</p>'
        )
    else:
        parts.append("<h2>Suggestions for the brief itself</h2>\n<p>None this week.</p>")

    unverified = [
        f"Item {i['n']}, {i['title']}: not checked at its source."
        for i in items
        if not i.get("verified", True)
    ]
    unverified += [str(s) for s in writing.get("not_verified", []) if str(s).strip()]
    inner = (
        "<ul>" + "".join(f"<li>{linkify(s, numbers)}</li>" for s in unverified) + "</ul>"
        if unverified
        else "<p>Everything in this brief was checked at its source.</p>"
    )
    parts.append(
        f'<details class="fine"><summary>Not verified</summary><div>{inner}</div></details>'
    )
    parts.append(footer(rank, run, built))
    page = TEMPLATE.read_text(encoding="utf-8")
    before, after = page.split("{{body}}", 1)
    return before.replace("{{title}}", esc(title)) + "\n".join(parts) + after


# --------------------------------------------------------------------------- publishing


def _run_record(home: Path, run_id: str) -> dict[str, Any]:
    path = home / "state.db"
    try:
        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute(
                "SELECT started_at, tokens, cost FROM routine_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    started = datetime.fromisoformat(row[0])
    return {
        "seconds": (datetime.now(UTC) - started).total_seconds(),
        "tokens": row[1],
        "cost": row[2],
    }


def _mm(*args: str) -> str:
    """Run this same Middle Manager (the runner's ``PYTHONPATH`` and ``MM_HOME``)."""
    proc = subprocess.run(  # noqa: S603 - our own CLI, an argument list, no shell
        [sys.executable, "-m", "middle_manager", *args],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
        timeout=60,
        check=False,
    )
    print(proc.stdout, end="")
    if proc.returncode != 0:
        raise RuntimeError(f"mm {args[0]} {args[1]} failed: {proc.stderr.strip() or proc.stdout}")
    return proc.stdout


def cursors_to_move(rank: dict[str, Any]) -> tuple[list[tuple[str, str]], list[str]]:
    """The cursors to record (a listed source's key and a timestamp), and why others are not.

    Only a source this run listed moves, and only to a real timestamp: anything
    else (text, or a value that starts with a dash) is said and skipped, never a
    failure after the page is stored.
    """
    allowed = {s.get("id") for s in rank.get("sources", []) if isinstance(s, dict)}
    move, skipped = [], []
    for mark, stamp in (rank.get("cursors") or {}).items():
        if not (isinstance(mark, str) and mark.startswith("weekly-brief:")):
            skipped.append(f"{mark!r} is not one of this brief's cursors")
            continue
        if mark.split(":", 1)[1] not in allowed:
            skipped.append(f"{mark} names a source this run did not list")
            continue
        try:
            datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            skipped.append(f"{mark}: {str(stamp)[:40]!r} is not a timestamp")
            continue
        move.append((mark, str(stamp)))
    return move, skipped


def move_cursors(rank: dict[str, Any], key: str) -> tuple[int, list[str]]:
    move, skipped = cursors_to_move(rank)
    for mark, stamp in move:
        _mm("watermark", "set", f"--note=weekly brief {key}", "--", mark, stamp)
    for line in skipped:
        print(f"cursor not moved: {line}")
    return len(move), skipped


def main() -> None:
    run_dir = weekly.env_path("MM_RUN_DIR")
    rank = weekly.read_json(run_dir / "rank.json")
    writing = weekly.read_json(weekly.env_path("MM_PREV_OUTPUT"))
    tz = rank["week"]["tz"]
    built = datetime.now(UTC).astimezone(ZoneInfo(tz))
    run = _run_record(weekly.env_path("MM_HOME"), os.environ.get("MM_RUN_ID", ""))
    try:
        page = render(rank, writing, run=run, built=built, today=built.date().isoformat())
    except RenderRefused as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc
    path = run_dir / "page.html"
    path.write_text(page, encoding="utf-8")
    title = " ".join(str(writing["title"]).split())
    key = rank["doc_key"]
    # Every value rides in its option (``--title=...``), so text starting with a dash
    # is never read as an option of its own.
    said = _mm(
        "doc", "add", f"--key={key}", f"--title={title}", f"--file={path}", "--kind=document"
    )
    url = next(
        (
            line.split("show the user:", 1)[1].strip()
            for line in said.splitlines()
            if "show the user:" in line
        ),
        "",
    )
    moved, skipped = move_cursors(rank, key)
    cats = {c["id"]: c["title"] for c in rank["categories"]}
    items = [
        {
            "n": i["n"],
            "title": i["title"],
            "section": cats[i["category"]],
            "reason": i["reason"],
            "why": f"Why: {i['reason']}. Source: {i['source']['label']}.",
            "source": i["source"]["label"],
            "url": i["source"]["url"],
            "day": i.get("day"),
        }
        for i in rank["items"]
    ]
    summary = str(writing.get("summary") or "").strip() or title
    weekly.write_json(
        weekly.env_path("MM_STEP_OUTPUT"),
        {
            "summary": summary,
            "title": title,
            "doc_key": key,
            "url": url,
            "count": len(items),
            "items": items,
            "focus": [f["head"] for f in shown_focus(rank, writing)],
            "sources": [
                {"source": s["label"], "read": s["read"], "used": s["used"], "reach": s["reach"]}
                for s in rank["sources"]
            ],
            "cursors_moved": moved,
            "cursors_skipped": skipped,
        },
    )


if __name__ == "__main__":
    main()
