"""The merge card: a delivered change waiting on the user's merge, told as a story.

When a worker's change is delivered as a pull request, the call left for the user
is whether to merge it, and reading the diff is the wrong way to make it. This card
tells the change's story from the worker's final report (see
:mod:`middle_manager.final_report`): why (Intent), what changed, before/after
pictures, what is not done, and a seven-point risk radar, with a strip of facts
from mm's own state (checks, whether the approval is pinned to the delivered
commit, lines added and removed, the layer below in a stack).

Source ``merge:<task_id>``: a task that is ``delivered`` with a pull request
recorded, no merge on record, and no observation by ``mm watch`` that the pull
request has since merged or closed. Nothing here asks the forge: the deck renders
from state.

Answering "merge" records the user's consent as a decision, and the next step names
the command the manager runs (``mm stack merge``, which keeps its own merge-authority
check). While merge authority is off, which is the default, the first option is the
user merging on the forge instead, and the heartbeat records that merge. The deck
never merges by itself.

Everything taken from the report is untrusted and escaped.
"""

from __future__ import annotations

import base64
import html
import json
import math
import re
import shlex
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from middle_manager import deck, final_report
from middle_manager.paths import mm_home
from middle_manager.state import store

PREFIX = "merge:"
#: The ``task_env`` key ``mm watch`` keeps its last look at a task's pull request in.
OBSERVED_KEY = "pr_observed"
_PR_NUMBER = re.compile(r"/(\d+)/?(?:[#?].*)?$")

_e = html.escape

MERGE_OPTIONS = (
    ("merge", "Merge it", "The manager merges the pull request for you."),
    (
        "independent-review",
        "Ask for an independent review",
        "Hold the merge; the manager gets a second reviewer to read it at this commit.",
    ),
    (
        "send-back",
        "Send back with notes",
        "Hold the merge; say what to change in the note.",
    ),
)

#: The first option while merge authority is off (the default). The manager cannot
#: merge, so the card never offers "Merge it" as if it would: the user merges on the
#: forge, and the heartbeat records the merge when the forge reports it.
MERGE_ON_FORGE = (
    "merge-on-forge",
    "I'll merge it on the forge",
    "Merging is off for the manager. You press merge on the forge; the heartbeat "
    "notices and records it.",
)


#: How long after "I'll merge it on the forge" an open pull request brings its card back.
MERGE_ON_FORGE_REMINDER = timedelta(days=1)


def _said_merge_on_forge(conn: sqlite3.Connection, key: str) -> datetime | None:
    """When the user last answered "I'll merge it on the forge" on this card, if they did."""
    row = conn.execute(
        "SELECT status, answer, updated_at FROM cards WHERE key = ?", (key,)
    ).fetchone()
    if row is None or row["status"] != "answered" or row["answer"] != MERGE_ON_FORGE[0]:
        return None
    return deck._parse(row["updated_at"])


def _promise_words(said: datetime, checked_at: Any) -> str:
    """How a returned card says the promised merge has not happened.

    "Still open" is only true when the forge was asked after the promise; an older
    observation could miss a merge the user already made.
    """
    checked = deck._parse(checked_at) if isinstance(checked_at, str) else None
    if checked is not None and checked > said:
        return "Still open, and you said you would merge it"
    return "You said you would merge it, and I have not seen it merge"


def merge_options() -> tuple[tuple[str, str, str], ...]:
    """The card's options under the current merge authority."""
    from middle_manager.config import merge_allowed

    if merge_allowed():
        return MERGE_OPTIONS
    return (MERGE_ON_FORGE, *MERGE_OPTIONS[1:])


def pr_number(url: str | None) -> int | None:
    match = _PR_NUMBER.search(url or "")
    return int(match.group(1)) if match else None


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    try:
        return json.loads(row["payload"]) or {}
    except (TypeError, ValueError):
        return {}


def _last_delivery(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM events WHERE task_id = ? AND kind = 'delivered' ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def observed(conn: sqlite3.Connection, task_id: int) -> dict[str, Any]:
    raw = store.get_task_env(conn, task_id, OBSERVED_KEY)
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def record_observation(
    conn: sqlite3.Connection,
    task_id: int,
    entry: dict[str, Any],
    *,
    now: datetime | None = None,
) -> None:
    """Keep the latest look at a pull request and when it was taken, for the card's facts."""
    seen = {
        "pr": entry.get("pr"),
        "state": entry.get("state"),
        "ci": entry.get("ci"),
        "checked_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
    }
    if observed(conn, task_id) != seen:
        store.set_task_env(conn, task_id, OBSERVED_KEY, json.dumps(seen), source="watch")


def _stacked_on(conn: sqlite3.Connection, task: sqlite3.Row) -> str | None:
    parent_id = task["stacked_on_task"]
    if parent_id:
        parent_delivery = _last_delivery(conn, int(parent_id))
        number = pr_number(_payload(parent_delivery).get("pr_url")) if parent_delivery else None
        if number is not None:
            return f"stacked on #{number}"
        parent = store.get_task(conn, int(parent_id))
        if parent is not None and parent["branch"]:
            return f"stacked on {parent['branch']}"
    return None


def closed_unmerged(conn: sqlite3.Connection, task_id: int) -> bool:
    """Was this task's pull request last seen closed on the forge without a merge?"""
    return str(observed(conn, task_id).get("state") or "").upper() == "CLOSED"


def waiting_tasks(conn: sqlite3.Connection) -> list[int]:
    """The tasks whose pull request the deck asks the user to merge."""
    return [int(c.context["task_id"]) for c in _merge_cards(conn)]


def _merge_cards(conn: sqlite3.Connection) -> list[deck.Card]:
    repos = {r["id"]: r["name"] for r in store.list_repos(conn)}
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status = 'delivered' "
        "AND (merged_sha IS NULL OR merged_sha = '') ORDER BY id"
    ).fetchall()
    cards = []
    options = merge_options() if rows else ()
    for task in rows:
        event = _last_delivery(conn, int(task["id"]))
        if event is None:
            continue
        delivered = _payload(event)
        if delivered.get("merged_outside_mm") or not (
            delivered.get("pr_exists") or delivered.get("pr_url")
        ):
            continue
        seen = observed(conn, int(task["id"]))
        if str(seen.get("state") or "").upper() in ("MERGED", "CLOSED"):
            continue
        head = str(delivered.get("head_sha") or "")
        report = final_report.for_head(conn, int(task["id"]), head)
        review = conn.execute(
            "SELECT * FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task["id"],)
        ).fetchone()
        stamp = event["created_at"]
        if report is not None and report["created_at"] > stamp:
            stamp = report["created_at"]
        title = task["title"]
        # "I'll merge it on the forge" settles the card, and a forgotten merge would
        # leave the pull request open with nothing on the deck. A day later, while the
        # forge has not reported it merged or closed, the card comes back as a fresh call.
        said = _said_merge_on_forge(conn, f"{PREFIX}{task['id']}")
        if said is not None and datetime.now(UTC) >= said + MERGE_ON_FORGE_REMINDER:
            stamp = max(stamp, (said + MERGE_ON_FORGE_REMINDER).isoformat())
            title = f"{_promise_words(said, seen.get('checked_at'))}: {title}"
        number = pr_number(delivered.get("pr_url"))
        if number is None and isinstance(seen.get("pr"), int):
            number = seen["pr"]
        context: dict[str, Any] = {
            "task_id": int(task["id"]),
            "pr_number": number,
            "pr_url": delivered.get("pr_url"),
            "head_sha": head,
            "pinned": bool(
                review is not None
                and review["verdict"] == "approved"
                and head
                and review["head_sha"] == head
            ),
            "checks": seen.get("ci"),
            "checked_at": seen.get("checked_at"),
            "stacked_on": _stacked_on(conn, task),
            "report": None,
        }
        if report is not None:
            context["report"] = {
                "sections": final_report.sections(report),
                "ratings": final_report.effective_ratings(conn, report),
                "figures": final_report.figures(report),
                "added": report["added"],
                "removed": report["removed"],
            }
        cards.append(
            deck.Card(
                key=f"{PREFIX}{task['id']}",
                kind="merge",
                title=title,
                options=[
                    deck.Option(value=v, label=label, description=d, recommended=i == 0)
                    for i, (v, label, d) in enumerate(options)
                ],
                repo=repos.get(task["repo_id"]),
                run_id=task["run_id"],
                task_id=int(task["id"]),
                created_at=event["created_at"],
                updated_at=stamp,
                stamp=stamp,
                context=context,
                source="merge",
            )
        )
    return cards


# --------------------------------------------------------------------------- #
# The radar
# --------------------------------------------------------------------------- #

RADAR_SIZE = 260
RADAR_RADIUS = 78
_LEVEL_STEP = {"low": 1, "medium": 2, "high": 3}
_TONE = {"low": "success", "medium": "warning", "high": "danger"}


def _point(i: int, n: int, r: float, c: float) -> tuple[float, float]:
    """Axis ``i`` of ``n``, clockwise from 12 o'clock, at radius ``r``."""
    angle = -math.pi / 2 + 2 * math.pi * i / n
    return round(c + r * math.cos(angle), 1), round(c + r * math.sin(angle), 1)


def _poly(points: list[tuple[float, float]]) -> str:
    return " ".join(f"{x},{y}" for x, y in points)


def radar_svg(ratings: list[dict[str, Any]]) -> str:
    """An inline SVG radar of the seven ratings; one focusable, titled dot per axis."""
    n = len(ratings)
    c = RADAR_SIZE / 2
    rings = "".join(
        f'<polygon class="merge-radar__ring" points="'
        f'{_poly([_point(i, n, RADAR_RADIUS * step / 3, c) for i in range(n)])}"/>'
        for step in (1, 2, 3)
    )
    spokes = "".join(
        f'<line class="merge-radar__spoke" x1="{c}" y1="{c}" '
        f'x2="{_point(i, n, RADAR_RADIUS, c)[0]}" y2="{_point(i, n, RADAR_RADIUS, c)[1]}"/>'
        for i in range(n)
    )
    steps = [_LEVEL_STEP.get(r["level"], 0) for r in ratings]
    shape = _poly([_point(i, n, RADAR_RADIUS * s / 3, c) for i, s in enumerate(steps)])
    dots, labels = [], []
    for i, (rating, step) in enumerate(zip(ratings, steps, strict=True)):
        x, y = _point(i, n, RADAR_RADIUS * step / 3, c)
        adjusted = " (adjusted by the manager; the worker said " + rating["worker_level"] + ")"
        title = f"{rating['label']}: {rating['level']} — {rating['reason']}" + (
            adjusted if rating.get("adjusted") else ""
        )
        tone = _TONE.get(rating["level"], "neutral")
        extra = " merge-radar__dot--adjusted" if rating.get("adjusted") else ""
        dots.append(
            f'<g class="merge-radar__dot merge-radar__dot--{tone}{extra}" tabindex="0" '
            f'role="img" aria-label="{_e(title)}" data-axis="{_e(rating["axis"])}" '
            f'data-level="{_e(rating["level"])}"><title>{_e(title)}</title>'
            f'<circle cx="{x}" cy="{y}" r="6"/></g>'
        )
        lx, ly = _point(i, n, RADAR_RADIUS + 18, c)
        anchor = "middle" if abs(lx - c) < 4 else ("start" if lx > c else "end")
        labels.append(
            f'<text class="merge-radar__label" x="{lx}" y="{ly}" text-anchor="{anchor}" '
            f'dominant-baseline="middle">{_e(rating["short"])}</text>'
        )
    return (
        f'<svg class="merge-radar__svg" viewBox="0 0 {RADAR_SIZE} {RADAR_SIZE}" role="group" '
        'aria-label="Risk, axis by axis; further out is riskier" '
        'preserveAspectRatio="xMidYMid meet">'
        f"{rings}{spokes}"
        f'<polygon class="merge-radar__shape" points="{shape}"/>'
        f"{''.join(labels)}{''.join(dots)}</svg>"
    )


# --------------------------------------------------------------------------- #
# The body
# --------------------------------------------------------------------------- #

_STRONG = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_EM = re.compile(r"(?<![*\w])\*(?=\S)([^*]+?)(?<=\S)\*(?![*\w])")


def text_html(text: str) -> str:
    """Untrusted Markdown-ish text as safe HTML: paragraphs, bullet lists, inline code."""
    text = final_report._FIGURE.sub("", text or "")
    blocks: list[str] = []
    para: list[str] = []
    items: list[str] = []

    def inline(s: str) -> str:
        # Escape first, then mark up: only tags this function writes reach the page.
        out = []
        for n, piece in enumerate(re.split(r"(`[^`]+`)", s)):
            if n % 2:
                out.append(f"<code>{_e(piece[1:-1])}</code>")
                continue
            piece = _STRONG.sub(r"<strong>\1</strong>", _e(piece))
            out.append(_EM.sub(r"<em>\1</em>", piece))
        return "".join(out)

    def flush() -> None:
        if para:
            blocks.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()
        if items:
            blocks.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in items) + "</ul>")
            items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        bullet = re.match(r"^[-*+]\s+(.*)$", stripped)
        if not stripped or stripped.startswith("```") or stripped.startswith("~~~"):
            flush()
        elif bullet:
            if para:
                flush()
            items.append(bullet.group(1))
        elif items and line.startswith((" ", "\t")):
            items[-1] += " " + stripped
        else:
            if items:
                flush()
            para.append(stripped.lstrip("#").strip())
    flush()
    return "\n".join(blocks)


def _figure_html(fig: dict[str, Any]) -> str:
    path = (mm_home() / str(fig.get("file", ""))).resolve()
    home = mm_home().resolve()
    mime = str(fig.get("mime", ""))
    if not path.is_relative_to(home) or not mime.startswith("image/") or not path.is_file():
        return ""
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    kind = "Before" if fig.get("kind") == "before" else "After"
    caption = str(fig.get("caption") or "")
    alt = f"{kind}: {caption}" if caption else kind
    return (
        f'<figure class="merge-shot"><img src="data:{_e(mime)};base64,{data}" alt="{_e(alt)}">'
        f"<figcaption><strong>{kind}</strong>{': ' + _e(caption) if caption else ''}"
        "</figcaption></figure>"
    )


def _checks(value: Any) -> str | None:
    return {
        "pass": "checks passing",
        "fail": "checks failing",
        "pending": "checks running",
        "none": "no checks reported",
    }.get(str(value or ""))


def _merge_body(card: deck.Card) -> str:
    ctx = card.context
    report = ctx.get("report")
    parts = ['<div class="merge-card">']
    if report is None:
        parts.append(
            '<div class="merge-story"><p class="ads-muted">No final report was filed for the '
            "delivered commit, so there is no story or risk picture to show; read the pull "
            "request before deciding.</p></div>"
        )
    else:
        written = report["sections"]
        ratings = report["ratings"]
        adjusted = sum(1 for r in ratings if r.get("adjusted"))
        note = (
            f'<p class="ads-subtlest ads-small">{adjusted} rating'
            f"{'s' if adjusted != 1 else ''} adjusted by the manager</p>"
            if adjusted
            else ""
        )
        rows = "".join(
            f'<li><span class="merge-level merge-level--{_TONE.get(r["level"], "neutral")}">'
            f"{_e(r['level'])}</span> <strong>{_e(r['label'])}</strong>: {_e(r['reason'])}"
            + (
                f' <em class="ads-muted">(adjusted by the manager; the worker said '
                f"{_e(r['worker_level'])}: {_e(r['worker_reason'])})</em>"
                if r.get("adjusted")
                else ""
            )
            + "</li>"
            for r in ratings
        )
        parts.append(
            '<figure class="merge-radar">'
            + radar_svg(ratings)
            + '<figcaption class="ads-subtlest ads-small">Risk as rated; further out is '
            "riskier. No overall score, on purpose.</figcaption>"
            + note
            + f'<details class="merge-ratings"><summary>The seven ratings</summary><ul>{rows}'
            "</ul></details></figure>"
        )
        parts.append(
            '<div class="merge-story">'
            f'<p class="ads-eyebrow">Why</p>{text_html(written.get("Intent", ""))}'
            f'<p class="ads-eyebrow">What changed</p>{text_html(written.get("What changed", ""))}'
            "</div>"
        )
        shots = [_figure_html(f) for f in report.get("figures", [])]
        shots = [s for s in shots if s]
        if shots:
            parts.append(f'<div class="merge-shots">{"".join(shots)}</div>')
        parts.append(
            '<div class="merge-notdone"><p class="ads-eyebrow">Not done</p>'
            f"{text_html(written.get('Not done', ''))}</div>"
        )
    facts = []
    checks = _checks(ctx.get("checks"))
    if checks:
        facts.append(checks)
    facts.append(
        "review pinned to the current head commit"
        if ctx.get("pinned")
        else "the approval is not on the delivered commit"
    )
    if report is not None and report.get("added") is not None:
        facts.append(f"+{int(report['added'])} −{int(report['removed'] or 0)}")
    if ctx.get("stacked_on"):
        facts.append(str(ctx["stacked_on"]))
    facts.append(_checked_words(ctx.get("checked_at")))
    parts.append(
        '<ul class="merge-facts" aria-label="Facts">'
        + "".join(f"<li>{_e(f)}</li>" for f in facts)
        + "</ul></div>"
    )
    return "\n".join(parts)


def _checked_words(checked_at: Any) -> str:
    """When the pull request was last really looked up, or that it never was."""
    at = deck._parse(checked_at) if isinstance(checked_at, str) else None
    if at is None:
        return "not checked since it was delivered"
    return f"last checked {at.astimezone(UTC).strftime('%Y-%m-%d %H:%M')} UTC"


def _merge_facts(card: deck.Card) -> list[str]:
    number = card.context.get("pr_number")
    return [f"PR #{number}" if number is not None else "PR open"]


def _merge_next(card: deck.Card, outcome: deck.Outcome) -> str:
    ctx = card.context
    task_id = ctx["task_id"]
    pr = f"PR #{ctx['pr_number']}" if ctx.get("pr_number") is not None else "the pull request"
    note = f" Their note: {outcome.note}" if outcome.note else ""
    if outcome.action == "put_aside":
        return f"Leave {pr} unmerged for now; its card stays on the deck, last."
    if outcome.action == "decline":
        return (
            f"The user declined to merge {pr} (decision #{outcome.decision_id}): do not merge "
            f"it; ask what they want done with task {task_id}.{note}"
        )
    choice = outcome.answer if outcome.action == "answer" else None
    if choice == "merge-on-forge":
        return (
            f"The user will merge {pr} on the forge themselves (decision "
            f"#{outcome.decision_id}). Do not merge it: the heartbeat records the merge when "
            f"the forge reports it.{note}"
        )
    if choice == "merge":
        stack = (
            " It is stacked, so this merges the unmerged layers below it too, in order."
            if ctx.get("stacked_on")
            else ""
        )
        head = str(ctx.get("head_sha") or "")[:12]
        bound = (
            f" It merges only at the reviewed head {head}: if a commit landed after review, "
            "it refuses and names both heads."
            if head
            else ""
        )
        return (
            f"The user consented to merge {pr} (decision #{outcome.decision_id}). Merge it "
            f"with `mm stack merge {task_id}`.{stack}{bound}{note}"
        )
    if choice == "independent-review":
        head = str(ctx.get("head_sha") or "")[:8]
        return (
            f"The user wants an independent review of {pr} before merging (decision "
            f"#{outcome.decision_id}). Do not merge. Have a second reviewer read it at "
            f"commit {head}, then put the merge back in front of the user.{note}"
        )
    if outcome.action == "written":
        return (
            f"The user answered in their own words: {outcome.written}. Do not merge {pr} "
            f"unless those words say to; act on them (decision #{outcome.decision_id}).{note}"
        )
    words = outcome.note or ""
    findings = f" --findings {shlex.quote(words)}" if words else " --findings '<their notes>'"
    return (
        f"Do not merge {pr} (decision #{outcome.decision_id}). Send task {task_id} back: "
        f"`mm review request-changes {task_id}{findings}`, resume its worker with those notes, "
        "and deliver again when it is re-reviewed."
    )


MERGE_CSS = """
.merge-card { display: grid; gap: var(--ads-space-150) var(--ads-space-300);
  grid-template-columns: minmax(0, 1fr) minmax(180px, 220px);
  grid-template-areas: "story radar" "notdone radar" "shots shots" "facts facts";
  grid-template-rows: auto 1fr; max-width: 900px; }
.merge-card:not(:has(.merge-radar)) { display: block; }
.merge-story { grid-area: story; min-width: 0; }
.merge-story > * + *, .merge-notdone > * + * { margin-top: var(--ads-space-100); }
.merge-radar { grid-area: radar; margin: 0; align-self: start; }
.merge-shots { grid-area: shots; display: grid; gap: var(--ads-space-200);
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 240px), 1fr)); }
.merge-notdone { grid-area: notdone; }
.merge-facts { grid-area: facts; display: flex; flex-wrap: wrap; gap: var(--ads-space-100);
  list-style: none; margin: 0; padding: var(--ads-space-100) 0 0;
  border-top: 1px solid var(--ads-border); color: var(--ads-color-text-subtle);
  font-size: 12px; }
.merge-facts li { margin: 0; }
.merge-facts li + li::before { content: "·"; margin-right: var(--ads-space-100);
  color: var(--ads-color-text-subtlest); }
.merge-shot { margin: 0; }
.merge-shot img { display: block; width: 100%; height: auto;
  border: 1px solid var(--ads-border); border-radius: var(--ads-radius-medium); }
.merge-shot figcaption { margin-top: var(--ads-space-050); font-size: 12px;
  color: var(--ads-color-text-subtle); }
.merge-radar__svg { display: block; width: 100%; height: auto; overflow: visible; }
.merge-radar__ring { fill: none; stroke: var(--ads-border); stroke-width: 1; }
.merge-radar__spoke { stroke: var(--ads-border); stroke-width: 1; opacity: 0.6; }
.merge-radar__shape { fill: var(--ads-bg-brand-bold); fill-opacity: 0.16;
  stroke: var(--ads-border-brand); stroke-width: 1.5; }
.merge-radar__label { font-size: 11px; fill: var(--ads-color-text-subtle); }
.merge-radar__dot circle { stroke: var(--ads-surface-raised); stroke-width: 2; }
.merge-radar__dot--success circle { fill: var(--ads-bg-success-bold); }
.merge-radar__dot--warning circle { fill: var(--ads-bg-warning-bold); }
.merge-radar__dot--danger circle { fill: var(--ads-bg-danger-bold); }
.merge-radar__dot--adjusted circle { stroke: var(--ads-color-text); stroke-width: 2; }
.merge-radar__dot:focus { outline: none; }
.merge-radar__dot:focus circle, .merge-radar__dot:hover circle {
  stroke: var(--ads-border-focused); stroke-width: 3; }
.merge-ratings { margin-top: var(--ads-space-100); font-size: 12px; }
.merge-ratings ul { padding-left: 0; list-style: none; }
.merge-ratings li + li { margin-top: var(--ads-space-050); }
.merge-level { display: inline-block; min-width: 4.5em; padding: 0 var(--ads-space-050);
  border-radius: var(--ads-radius-small); font-weight: 600; text-align: center; }
.merge-level--success { background: var(--ads-accent-green-bg);
  color: var(--ads-accent-green-text); }
.merge-level--warning { background: var(--ads-accent-yellow-bg);
  color: var(--ads-accent-yellow-text); }
.merge-level--danger { background: var(--ads-accent-red-bg);
  color: var(--ads-accent-red-text); }
@media (max-width: 640px) {
  .merge-card { grid-template-columns: minmax(0, 1fr);
    grid-template-areas: "story" "radar" "shots" "notdone" "facts"; }
  .merge-radar { max-width: 300px; justify-self: center; width: 100%; }
}
"""


deck.register_kind(
    deck.CardKind(
        "merge",
        "Ready to merge",
        _merge_body,
        _merge_next,
        facts=_merge_facts,
        css=MERGE_CSS,
    )
)
deck.register_source(deck.CardSource("merge", PREFIX, _merge_cards))
