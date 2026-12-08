"""Step 3 of the weekly brief: rank the candidates with the recipe. No model.

Reads what the collect step found (``collect.json`` in the run folder) and what the
read-sources judgment wrote (``$MM_PREV_OUTPUT``). Drops a candidate without a
source link or one listed reason (and says so), merges the same thing seen in two
sources, scores the rest with the recipe's weights, keeps each section's limit,
numbers the items in page order, and works out the week's shape from the
meetings. Writes ``$MM_STEP_OUTPUT``; the write judgment reads only that.
"""

from __future__ import annotations

from typing import Any

import weekly

DEFAULT_CATEGORY = {
    "decide": ("Decisions to make", "Choices only you can make, and what each one holds up."),
    "due": ("Deadlines and deliverables", "Things you owe by a date."),
    "asks": ("Asks waiting on you", "Questions people asked you that are still unanswered."),
    "review": ("Reviews and approvals", "Work that waits on your review or sign-off."),
    "risk": ("Risks and blockers", "What could slip, and what is already stuck."),
    "meet": (
        "Meetings to prepare for",
        "Only the meetings that need you to read or bring something.",
    ),
    "know": ("Know about", "Team and project news. Nothing to do."),
}
CONNECTED = "connected"
UNREADABLE = "could not be read"
#: A source's candidates when the recipe gives it no ``budget.candidates``.
DEFAULT_SOURCE_CANDIDATES = 10
#: Meetings carried to the page (the week's shape); more are left out.
MAX_MEETINGS = 200


def categories(recipe: dict[str, Any]) -> list[dict[str, Any]]:
    """The seven sections in page order, with the recipe's titles, weights and limits."""
    given = {c.get("id"): c for c in recipe.get("categories", []) if isinstance(c, dict)}
    out = []
    for cid in weekly.CATEGORIES:
        title, intro = DEFAULT_CATEGORY[cid]
        c = given.get(cid, {})
        out.append(
            {
                "id": cid,
                "title": c.get("title") or title,
                "intro": c.get("intro") or intro,
                "weight": float(c.get("weight", 0)),
                "limit": int(c.get("limit", 5)),
            }
        )
    return out


def _clean(item: dict[str, Any], days: set[str]) -> dict[str, Any]:
    out = dict(item)
    if out.get("day") not in days:
        out["day"] = None
    for key in ("time", "end"):
        value = out.get(key)
        out[key] = value if isinstance(value, str) and weekly.CLOCK.match(value) else None
    if out["day"] is None:
        out["time"] = out["end"] = None
    # Collected text is capped where the scripts carry it: the write step reads only this.
    out["title"] = weekly.cap(out.get("title"), "title")
    out["short"] = weekly.cap(out.get("short") or out["title"], "short")
    out["body"] = weekly.cap(out.get("body"), "body")
    source = dict(out["source"])
    out["source"] = {
        "kind": weekly.cap(source.get("kind"), "label"),
        "label": weekly.cap(source.get("label"), "label"),
        "url": source["url"],
    }
    out["from"] = weekly.cap(out.get("from"), "label")
    out["same_as"] = weekly.cap(out.get("same_as"), "label")
    out["verified"] = out.get("verified") is not False
    return out


def score(item: dict[str, Any], recipe: dict[str, Any], weights: dict[str, float]) -> float:
    reasons = recipe.get("reasons", {})
    bonus = recipe.get("bonus", {})
    total = float(reasons.get(item["reason"], 0)) + weights.get(item["category"], 0.0)
    if item.get("day"):
        total += float(bonus.get("dated_this_week", 0))
    total += float(bonus.get("recurring_per_week", 0)) * int(item.get("weeks_running", 0))
    return total


def _hours(minutes_total: float) -> float:
    return round(minutes_total / 60, 2)


def shape(
    week: dict[str, Any], meetings: list[dict[str, Any]], recipe: dict[str, Any]
) -> dict[str, Any]:
    """Meeting hours per day, the longest free stretch in the workday, and the day with no room."""
    rules = recipe.get("week_shape", {})
    start, end = (weekly.minutes(t) for t in rules.get("workday", ["09:00", "17:30"]))
    block = float(rules.get("focus_block_hours", 2)) * 60
    tight = float(rules.get("no_room_under_hours", 1.5)) * 60
    days = []
    for day in week["days"]:
        spans = sorted(
            (weekly.minutes(m["start"]), weekly.minutes(m["end"]))
            for m in meetings
            if m.get("day") == day["date"]
            and weekly.CLOCK.match(str(m.get("start")))
            and weekly.CLOCK.match(str(m.get("end")))
            and weekly.minutes(m["end"]) > weekly.minutes(m["start"])
        )
        merged: list[list[int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        busy = sum(b - a for a, b in merged)
        free, cursor = [], start
        for a, b in merged:
            if a > cursor:
                free.append(min(a, end) - cursor)
            cursor = max(cursor, b)
            if cursor >= end:
                break
        if cursor < end:
            free.append(end - cursor)
        free = [f for f in free if f > 0]
        longest = max(free, default=0)
        days.append(
            {
                "date": day["date"],
                "meetings": len(spans),
                "meeting_hours": _hours(busy),
                "longest_free_hours": _hours(longest),
                "focus_hours": _hours(sum(f for f in free if f >= block)),
                "no_room": bool(spans) and longest < tight,
            }
        )
    return {
        "days": days,
        "meeting_hours": round(sum(d["meeting_hours"] for d in days), 2),
        "focus_hours": round(sum(d["focus_hours"] for d in days), 2),
        "no_room": [d["date"] for d in days if d["no_room"]],
        "focus_block_hours": block / 60,
    }


def _source_rows(
    collect: dict[str, Any], read: dict[str, Any], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    told = {s.get("id"): s for s in read.get("sources", []) if isinstance(s, dict) and s.get("id")}
    mm = collect.get("mm", {})
    rows = []
    for source in collect.get("sources", []):
        sid = source["id"]
        used = sum(1 for i in items if i.get("from") == sid)
        if source.get("read") == "script":
            what = (
                f"{len(mm.get('done', []))} task(s) finished since the last brief, "
                f"{len(mm.get('in_flight', []))} in flight, {len(mm.get('deck', []))} "
                f"card(s) on the deck, {len(mm.get('todos', []))} open to-do(s)"
            )
            problem = mm.get("problem")
            if problem:
                what = weekly.cap(f"Not all of it was read: {problem}", "read")
            rows.append(
                {
                    "id": sid,
                    "label": source["label"],
                    "read": what,
                    "used": used,
                    "reach": UNREADABLE if problem else CONNECTED,
                }
            )
            continue
        said = told.get(sid, {})
        reach = weekly.cap(said.get("reach") or "not read", "label").lower()
        rows.append(
            {
                "id": sid,
                "label": weekly.cap(said.get("label") or source["label"], "label"),
                "read": weekly.cap(said.get("read") or "Not read", "read"),
                "used": used,
                "reach": reach,
                "considered": said.get("considered"),
            }
        )
    known = {r["id"] for r in rows}
    for sid, said in told.items():
        if sid in known:
            continue
        rows.append(
            {
                "id": weekly.cap(sid, "label"),
                "label": weekly.cap(said.get("label") or sid, "label"),
                "read": weekly.cap(said.get("read") or "Not read", "read"),
                "used": sum(1 for i in items if i.get("from") == sid),
                "reach": weekly.cap(said.get("reach") or "not read", "label").lower(),
                "considered": said.get("considered"),
            }
        )
    return rows


def suggestions(rows: list[dict[str, Any]], limit: int) -> list[str]:
    """From what this run saw: connect a source it could not reach, drop one that gave nothing."""
    out = []
    for row in rows:
        if row["reach"] == UNREADABLE:
            out.append(f"{row['label']} could not be read this week: {row['read']}")
        elif row["reach"] in ("needs sign-in", "needs auth"):
            out.append(f"Sign in to {row['label'].lower()}: this week's brief could not read it.")
        elif row["reach"] != CONNECTED:
            out.append(f"Connect {row['label'].lower()}: nothing in this brief could come from it.")
    for row in rows:
        if row["reach"] == CONNECTED and row["used"] == 0 and row["id"] != "middle-manager":
            out.append(f"Drop {row['label'].lower()}: it was read and nothing from it was used.")
    return out[:limit]


def _within_budget(
    collect: dict[str, Any],
    read: dict[str, Any],
    recipe: dict[str, Any],
    dropped: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """The read step's candidates inside the recipe's budget; the rest are left out and counted.

    Each source keeps at most its ``budget.candidates`` (else
    :data:`DEFAULT_SOURCE_CANDIDATES`), in the order they were written, and the read
    step as a whole at most ``limits.candidates``.
    """
    budgets = {}
    for source in recipe.get("sources", []):
        if isinstance(source, dict) and source.get("id"):
            budget = source.get("budget") if isinstance(source.get("budget"), dict) else {}
            budgets[source["id"]] = int(budget.get("candidates", DEFAULT_SOURCE_CANDIDATES))
    total = int(recipe.get("limits", {}).get("candidates", 80))
    raw = read.get("candidates", [])
    kept: list[dict[str, Any]] = []
    per: dict[str, int] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("from") or "")
        title = weekly.cap(item.get("title") or "(untitled)", "title")
        limit = budgets.get(sid, DEFAULT_SOURCE_CANDIDATES)
        if per.get(sid, 0) >= limit:
            dropped.append({"title": title, "why": f"over the budget of {limit} from one source"})
            continue
        if len(kept) >= total:
            dropped.append({"title": title, "why": f"over the budget of {total} candidates"})
            continue
        per[sid] = per.get(sid, 0) + 1
        kept.append(item)
    return kept


def rank(collect: dict[str, Any], read: dict[str, Any]) -> dict[str, Any]:
    recipe = collect.get("recipe", {})
    week = collect["week"]
    days = {d["date"] for d in week["days"]}
    cats = categories(recipe)
    weights = {c["id"]: c["weight"] for c in cats}
    limits = recipe.get("limits", {})
    last = collect.get("last_brief") or {}
    earlier = [
        {weekly.same_key({"source": {"url": u}}) for u in urls if u}
        for urls in [[i.get("url") for i in last.get("items", [])], *last.get("earlier_urls", [])]
    ]

    dropped: list[dict[str, str]] = []
    given = [c for c in collect.get("candidates", []) if isinstance(c, dict)]
    given += _within_budget(collect, read, recipe, dropped)
    kept: dict[str, dict[str, Any]] = {}
    for raw in given:
        problems = weekly.problems_with(raw)
        if problems:
            dropped.append(
                {
                    "title": weekly.cap(raw.get("title") or "(untitled)", "title"),
                    "why": "; ".join(problems),
                }
            )
            continue
        item = _clean(raw, days)
        key = weekly.same_key(item)
        weeks = 0
        for urls in earlier:
            if key in urls:
                weeks += 1
            else:
                break
        item["weeks_running"] = weeks
        item["score"] = score(item, recipe, weights)
        other = kept.get(key)
        if other is None:
            item["also"] = []
            kept[key] = item
            continue
        best, rest = (item, other) if item["score"] > other["score"] else (other, item)
        best["also"] = [*other.get("also", []), *item.get("also", []), rest["source"]]
        best["day"] = best["day"] or rest["day"]
        best["time"] = best["time"] or rest["time"]
        kept[key] = best
        dropped.append({"title": rest["title"], "why": f"the same as {best['title']!r}"})

    by_cat: dict[str, list[dict[str, Any]]] = {c["id"]: [] for c in cats}
    for item in kept.values():
        by_cat[item["category"]].append(item)
    ordered: list[dict[str, Any]] = []
    for c in cats:
        mine = sorted(
            by_cat[c["id"]],
            key=lambda i: (-i["score"], i["day"] or "9999", i["time"] or "99:99", i["title"]),
        )
        for extra in mine[c["limit"] :]:
            dropped.append({"title": extra["title"], "why": f"over the limit of {c['title']}"})
        ordered.extend(mine[: c["limit"]])
    cap = int(limits.get("items", 30))
    if len(ordered) > cap:
        cut = sorted(ordered, key=lambda i: i["score"])[: len(ordered) - cap]
        cut_ids = {id(i) for i in cut}
        for extra in cut:
            dropped.append({"title": extra["title"], "why": f"over the brief's {cap} items"})
        ordered = [i for i in ordered if id(i) not in cut_ids]
    for n, item in enumerate(ordered, 1):
        item["n"] = n

    by_day = {
        d["date"]: [
            i["n"]
            for i in sorted(
                (i for i in ordered if i["day"] == d["date"]), key=lambda i: i["time"] or "99:99"
            )
        ]
        for d in week["days"]
    }
    meetings = [
        {
            "day": m.get("day"),
            "start": m.get("start"),
            "end": m.get("end"),
            "title": weekly.cap(m.get("title"), "label"),
        }
        for m in (read.get("meetings") if isinstance(read.get("meetings"), list) else [])
        if isinstance(m, dict)
    ][:MAX_MEETINGS]
    rows = _source_rows(collect, read, ordered)
    calendar = next((r for r in rows if r["id"] == "calendar"), None)
    carried = [
        {"n": i["n"], "title": i["title"], "weeks": i["weeks_running"]}
        for i in ordered
        if i["weeks_running"]
    ]
    return {
        "summary": f"{len(ordered)} item(s) ranked, {len(dropped)} left out",
        "week": week,
        "doc_key": collect.get("doc_key") or weekly.doc_key(week["monday"]),
        "recipe_version": recipe.get("version", 1),
        "categories": cats,
        "items": ordered,
        "by_day": by_day,
        "meetings": meetings,
        "calendar_read": bool(calendar and calendar["reach"] == CONNECTED),
        "shape": shape(week, meetings, recipe),
        "sources": rows,
        "left_out": weekly.cap(read.get("left_out"), "line"),
        "dropped": dropped,
        "suggested": suggestions(rows, int(limits.get("suggestions", 2))),
        "limits": {
            "focus": int(limits.get("focus", 3)),
            "suggestions": int(limits.get("suggestions", 2)),
        },
        "last_brief": last or None,
        "carried": carried,
        "done": collect.get("mm", {}).get("done", []),
        "cursors": read.get("cursors") if isinstance(read.get("cursors"), dict) else {},
    }


def main() -> None:
    run_dir = weekly.env_path("MM_RUN_DIR")
    collect = weekly.read_json(run_dir / "collect.json")
    read = weekly.read_json(weekly.env_path("MM_PREV_OUTPUT"))
    weekly.write_json(weekly.env_path("MM_STEP_OUTPUT"), rank(collect, read))


if __name__ == "__main__":
    main()
