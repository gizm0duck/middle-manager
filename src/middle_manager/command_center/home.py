"""The home page's two companions to the deck: the plan lanes and Live operations.

Both are read from mm's own state on every page load; nothing here asks a forge
or a provider.

The plan lanes place every task that is not over in one of five lanes, from its
status and its newest progress note:

========  ===========================================================================
Lane      Tasks
========  ===========================================================================
Intake    ``requested``: dispatched, no worker has started yet.
Plan      ``in_progress`` with no progress note yet, or a newest note of ``plan``.
Execute   ``in_progress`` at ``implement``, ``test`` or ``blocked``.
Verify    ``in_progress`` whose newest note is ``review`` or ``done`` (wrapping up),
          ``worker_done`` (waiting on the manager's review), and ``delivered`` with a
          pull request on record that has not merged or closed.
Ship      ``delivered`` with a merge on record or seen on the forge, or delivered without
          a pull request. One whose pull request was closed unmerged is in no lane.
          Only the most recent few are shown.
========  ===========================================================================

Work that failed or stopped (``worker_stopped``, ``blocked``, ``failed``,
``needs_recovery``) is in no lane: it is not moving, so it has a list of its own.
``closed`` and ``cancelled`` tasks are not shown. Live operations lists only what
is running now: workers, and routines that are running or wait on the manager.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from middle_manager import merge_card
from middle_manager.command_center import wake
from middle_manager.command_center.web import esc
from middle_manager.state import store

LANES = ("Intake", "Plan", "Execute", "Verify", "Ship")
#: Work that is not moving: counted apart from the lanes, so Execute means executing.
STOPPED = "Failed or stopped"
#: How many items a group shows before the rest fold away.
LANE_LIMIT = 3
#: How many shipped tasks the Ship lane keeps.
SHIP_LIMIT = 5
#: How many workers and routines Live operations lists.
OPS_LIMIT = 8

_STUCK = ("worker_stopped", "blocked", "failed", "needs_recovery")
_OVER = ("closed", "cancelled")


@dataclass
class LaneItem:
    task_id: int
    title: str
    lane: str
    state: str
    repo: str | None
    updated_at: str


def _latest_phase(conn: sqlite3.Connection, task_id: int) -> str | None:
    row = store.latest_progress(conn, task_id)
    if row is None:
        return None
    try:
        return (json.loads(row["payload"]) or {}).get("phase")
    except (TypeError, ValueError):
        return None


def _open_pr(conn: sqlite3.Connection, task: sqlite3.Row) -> bool:
    from middle_manager import turn_end

    return turn_end.open_pull_request(conn, task) is not None


def lane_of(conn: sqlite3.Connection, task: sqlite3.Row) -> tuple[str, str] | None:
    """The lane a task sits in and a few words on where it stands, or None if it is over."""
    status = str(task["status"])
    if status in _OVER:
        return None
    if status == "requested":
        return "Intake", "waiting for a worker"
    if status == "in_progress":
        phase = _latest_phase(conn, int(task["id"]))
        if phase in (None, "plan"):
            return "Plan", "planning"
        if phase in ("review", "done"):
            return "Verify", "wrapping up"
        return "Execute", {"implement": "implementing", "test": "testing"}.get(
            str(phase), str(phase)
        )
    if status in _STUCK:
        return STOPPED, status.replace("_", " ")
    if status == "worker_done":
        return "Verify", "ready for review"
    if status == "delivered":
        if task["merged_sha"]:
            return "Ship", "merged"
        if _open_pr(conn, task):
            return "Verify", "pull request open"
        seen = merge_card.observed(conn, int(task["id"]))
        if str(seen.get("state") or "").upper() == "CLOSED":
            return None  # closed on the forge without a merge: over, and nothing shipped
        return "Ship", "delivered"
    return "Execute", status.replace("_", " ")


def plan_lanes(conn: sqlite3.Connection) -> dict[str, list[LaneItem]]:
    """Every task that is not over, by lane, most recently updated first."""
    rows = conn.execute(
        "SELECT t.*, r.name AS repo_name FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id "
        "WHERE t.status NOT IN (?, ?) ORDER BY t.updated_at DESC, t.id DESC",
        _OVER,
    ).fetchall()
    lanes: dict[str, list[LaneItem]] = {lane: [] for lane in (*LANES, STOPPED)}
    for row in rows:
        placed = lane_of(conn, row)
        if placed is None:
            continue
        lane, state = placed
        if lane == "Ship" and len(lanes["Ship"]) >= SHIP_LIMIT:
            continue
        lanes[lane].append(
            LaneItem(
                task_id=int(row["id"]),
                title=str(row["title"]),
                lane=lane,
                state=state,
                repo=row["repo_name"],
                updated_at=str(row["updated_at"]),
            )
        )
    return lanes


def _item_html(item: LaneItem, now: datetime) -> str:
    bad = " cc-work__state--bad" if item.lane == STOPPED else ""
    facts = [f for f in (item.repo, f"task {item.task_id}", _ago(item.updated_at, now)) if f]
    return (
        f'<li><a class="cc-work" href="/history/task/{item.task_id}" '
        f'data-task="{item.task_id}"><span class="cc-work__main">'
        f'<span class="cc-work__title">{esc(item.title)}</span>'
        f'<span class="cc-work__sub">{esc(" · ".join(facts))}</span></span>'
        f'<span class="cc-work__state{bad}">{esc(item.state)}</span></a></li>'
    )


def _group_html(lane: str, items: list[LaneItem], now: datetime) -> str:
    """One heading and its work; everything past the first few folds away."""
    rows = [_item_html(i, now) for i in items]
    more = ""
    if len(rows) > LANE_LIMIT:
        more = (
            f'<details class="cc-more"><summary>Show {len(rows) - LANE_LIMIT} more</summary>'
            f'<ul class="cc-works">{"".join(rows[LANE_LIMIT:])}</ul></details>'
        )
    return (
        f'<section class="cc-group"><h3 class="cc-group__h">{esc(lane)} <span>{len(items)}</span>'
        f'</h3><ul class="cc-works">{"".join(rows[:LANE_LIMIT])}</ul>{more}</section>'
    )


def lanes_html(conn: sqlite3.Connection, now: datetime) -> str:
    """The five lanes as one row of counts, then the work itself: what broke comes first."""
    lanes = plan_lanes(conn)
    counts = "".join(
        f'<li data-lane="{esc(lane.lower())}"><span>{esc(lane)}</span> '
        f"<b>{len(lanes[lane])}</b>"
        f"{' <span>latest</span>' if lane == 'Ship' and lanes[lane] else ''}</li>"
        for lane in LANES
    )
    groups = "".join(
        _group_html(lane, lanes[lane], now) for lane in (STOPPED, *LANES) if lanes[lane]
    )
    return (
        '<section class="cc-plan" aria-labelledby="cc-plan-title">'
        '<h2 class="cc-home-h" id="cc-plan-title">The plan</h2>'
        f'<ul class="cc-lanes" aria-label="Tasks in each step">{counts}</ul>{groups}</section>'
    )


# --------------------------------------------------------------------------- Live operations


@dataclass
class OpsRow:
    label: str
    state: str
    href: str


def _ago(value: str | None, now: datetime) -> str:
    at = wake.parse_time(value)
    return wake.ago((now - at).total_seconds()) if at is not None else ""


def workers(conn: sqlite3.Connection, now: datetime) -> list[OpsRow]:
    """The tasks a worker is on now, newest first."""
    rows = conn.execute(
        "SELECT id, title, status, updated_at FROM tasks WHERE status IN ('in_progress', "
        "'requested') ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, "
        "updated_at DESC, id DESC LIMIT ?",
        (OPS_LIMIT,),
    ).fetchall()
    out = []
    for row in rows:
        phase = _latest_phase(conn, int(row["id"])) if row["status"] == "in_progress" else None
        ago = _ago(row["updated_at"], now)
        state = phase or str(row["status"]).replace("_", " ")
        out.append(
            OpsRow(
                label=str(row["title"]),
                state=state + (f" · {ago}" if ago else ""),
                href=f"/history/task/{row['id']}",
            )
        )
    return out


def routine_rows(conn: sqlite3.Connection, now: datetime) -> list[OpsRow]:
    """Each routine whose latest run is going, or waits on the manager."""
    rows = conn.execute(
        "SELECT routine, status, started_at FROM routine_runs r WHERE id = "
        "(SELECT id FROM routine_runs WHERE routine = r.routine "
        "ORDER BY started_at DESC, id DESC LIMIT 1) AND status IN ('running', 'waiting') "
        "ORDER BY started_at DESC LIMIT ?",
        (OPS_LIMIT,),
    ).fetchall()
    out = []
    for row in rows:
        ago = _ago(row["started_at"], now)
        state = "waiting on the manager" if row["status"] == "waiting" else "running"
        out.append(
            OpsRow(
                label=str(row["routine"]),
                state=state + (f" · {ago}" if ago else ""),
                href=f"/routines/{row['routine']}",
            )
        )
    return out


def live_operations_html(conn: sqlite3.Connection, now: datetime) -> str:
    rows = workers(conn, now) + routine_rows(conn, now)
    if rows:
        items = "".join(
            f'<li><a class="cc-work" href="{esc(r.href)}"><span class="cc-work__main">'
            f'<span class="cc-work__title">{esc(r.label)}</span></span>'
            f'<span class="cc-work__state">{esc(r.state)}</span></a></li>'
            for r in rows
        )
        body = f'<ul class="cc-works">{items}</ul>'
    else:
        body = (
            '<p class="cc-home-empty">Nothing is running. Workers and routines show here '
            "while they run.</p>"
        )
    return (
        '<section class="cc-ops" aria-labelledby="cc-ops-title">'
        f'<h2 class="cc-home-h" id="cc-ops-title">Live operations</h2>{body}</section>'
    )


#: A visit ends after this long with no look at the desk; the next look starts a new one.
VISIT_MINUTES = 30
VISIT_META = "desk_visit"


def last_visit(conn: sqlite3.Connection, now: datetime) -> datetime | None:
    """When the user's previous visit to the desk ended; records this look.

    Looks less than :data:`VISIT_MINUTES` apart are one visit, so a reload doesn't
    make everything old.
    """
    try:
        saved = json.loads(wake.get_meta(conn, VISIT_META) or "{}")
    except ValueError:
        saved = {}
    looked = wake.parse_time(saved.get("looked"))
    before = wake.parse_time(saved.get("before"))
    if looked is not None and (now - looked).total_seconds() > VISIT_MINUTES * 60:
        before = looked
    saved = {"looked": now.isoformat(), "before": before.isoformat() if before else None}
    wake.set_meta(conn, VISIT_META, json.dumps(saved))
    return before


def since_html(conn: sqlite3.Connection, now: datetime) -> str:
    """One line on what happened since the user's previous visit, or nothing on the first."""
    before = last_visit(conn, now)
    if before is None:
        return ""
    since = before.isoformat()

    def count(sql: str) -> int:
        return int(conn.execute(sql, (since,)).fetchone()[0])

    finished = count(
        "SELECT COUNT(DISTINCT task_id) FROM events WHERE kind = 'delivered' AND created_at > ?"
    )
    broke = count(
        "SELECT COUNT(*) FROM tasks WHERE status IN ('failed', 'worker_stopped', "
        "'needs_recovery') AND updated_at > ?"
    )
    handled = count(
        "SELECT COUNT(*) FROM app_requests WHERE kind = 'app_card_answered' AND handled_at > ?"
    )
    facts = [
        f"{n} {one if n == 1 else many}"
        for n, one, many in (
            (finished, "task finished", "tasks finished"),
            (broke, "task stopped or failed", "tasks stopped or failed"),
            (handled, "of your answers handled", "of your answers handled"),
        )
        if n
    ]
    ago = wake.ago((now - before).total_seconds())
    said = ", ".join(facts) if facts else "nothing new"
    return f'<p class="cc-since">Since your last visit, {esc(ago)}: {esc(said)}.</p>'


HOME_CSS = """
.cc-home > * + * { margin-top: 44px; }
.cc-since { margin: 2px 0 0; color: var(--ads-color-text-subtle); }
.cc-qs { list-style: none; margin: 0; padding: 0; }
.cc-qs > li { margin: 0; border-top: 1px solid var(--ads-border); }
.cc-qs > li:last-child { border-bottom: 1px solid var(--ads-border); }
.cc-q { display: grid; grid-template-columns: 150px minmax(0, 1fr) 130px; gap: 0 24px; width: 100%;
  align-items: baseline; box-sizing: border-box; min-height: 46px; padding: 11px 16px;
  margin: 0 -16px; width: calc(100% + 32px); border: 0; background: none; color: inherit;
  font: inherit; text-align: left; cursor: pointer; }
.cc-q__topic { color: var(--hue, var(--ads-color-text-subtle)); overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }
.cc-q__title { font-weight: 500; line-height: 1.4; overflow-wrap: anywhere; }
.cc-q__fact { color: var(--ads-color-text-subtle); text-align: right; }
.cc-q__fact--draft { color: var(--ads-bg-brand-bold); font-weight: 600; }
.cc-q:hover .cc-q__title { text-decoration: underline; text-decoration-thickness: 1px;
  text-underline-offset: 4px; }
.cc-q[aria-current="true"] { background: var(--ads-bg-selected); }
.cc-q:focus-visible { outline: 2px solid var(--ads-border-focused); outline-offset: -2px; }
/* The open question, in the sidebar: no box around it, its project's color on its title. */
.cc-side .deck-card.ads-card { border: 0; padding: 0; background: none; }
.cc-side .deck-card .ads-card__title { font-size: 22px; line-height: 27px; letter-spacing: -.02em;
  font-weight: 600; color: var(--hue, var(--ads-color-text)); }
.cc-side .deck-pager { padding-right: 44px; }
.cc-side .deck-form .ads-choice { border-width: 1px 0 0; padding: 11px 0; background: none; }
.cc-side .deck-form .ads-choice + .ads-choice { margin-top: 0; }
.cc-side .deck-form .ads-choice:last-of-type { border-bottom-width: 1px; }
.cc-side .deck-form .ads-choice:has(input:checked) { border-color: var(--ads-border); }
.cc-side .deck-form .ads-choice:has(input:checked) .ads-choice__label {
  color: var(--hue, var(--ads-color-text)); }
.cc-side .merge-card { display: block; }
.cc-side .merge-card > * + * { margin-top: var(--ads-space-200); }
.cc-bands { display: flex; height: 150px; margin: 22px 0; }
.cc-bands i { flex: 1; animation: cc-rise .45s cubic-bezier(.22, 1, .36, 1) both; }
.cc-bands i:nth-child(1) { background: var(--mm-hue-1); animation-delay: 0ms; }
.cc-bands i:nth-child(2) { background: var(--mm-hue-2); animation-delay: 40ms; }
.cc-bands i:nth-child(3) { background: var(--mm-hue-3); animation-delay: 80ms; }
.cc-bands i:nth-child(4) { background: var(--mm-hue-4); animation-delay: 120ms; }
.cc-bands i:nth-child(5) { background: var(--mm-hue-5); animation-delay: 160ms; }
.cc-bands i:nth-child(6) { background: var(--mm-hue-6); animation-delay: 200ms; }
@keyframes cc-rise { from { clip-path: inset(100% 0 0 0); } to { clip-path: inset(0); } }
@media (prefers-reduced-motion: reduce) { .cc-bands i { animation: none; } }
.cc-desk > * + * { margin-top: var(--ads-space-200); }
.cc-desk__head { display: flex; flex-wrap: wrap; gap: 4px 24px; align-items: flex-start;
  justify-content: space-between; }
.cc-desk__head h1 { font-size: 26px; line-height: 32px; letter-spacing: -.022em; font-weight: 600;
  margin: 0; }
.cc-desk__head .cc-deck-tabs { margin: 0; border: 0; }
.cc-desk__head p { margin: 0; color: var(--ads-color-text-subtle); }
.cc-desk-empty strong { color: var(--ads-color-text); }
.cc-home-h { font-size: 15px; line-height: 20px; font-weight: 600; margin: 0 0 6px; }
.cc-desk > .cc-home-h { margin-top: 28px; }
.cc-desk > .cc-qs { margin-top: 0; }
.cc-home-empty { margin: 0; color: var(--ads-color-text-subtle); }
.cc-lanes { list-style: none; margin: 0; padding: 0; display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  border: solid var(--ads-border); border-width: 1px 0; }
.cc-lanes > li { margin: 0; padding: 10px 12px; color: var(--ads-color-text-subtle); }
.cc-lanes > li:first-child { padding-left: 0; }
.cc-lanes b { color: var(--ads-color-text); font-variant-numeric: tabular-nums;
  margin-left: 6px; }
.cc-group { margin-top: var(--ads-space-300); }
.cc-group__h { font-size: 15px; line-height: 20px; margin: 0 0 4px; }
.cc-group__h span { font-weight: 400; color: var(--ads-color-text-subtle);
  font-variant-numeric: tabular-nums; margin-left: 4px; }
.cc-works { list-style: none; margin: 0; padding: 0; }
.cc-works > li { margin: 0; }
.cc-works > li + li { border-top: 1px solid var(--ads-border); }
.cc-work { display: flex; gap: 4px 20px; justify-content: space-between; align-items: baseline;
  padding: 10px 0; color: inherit; text-decoration: none; }
.cc-work:hover .cc-work__title { text-decoration: underline; text-underline-offset: 3px; }
.cc-work__main { min-width: 0; }
.cc-work__title { display: block; font-weight: 500; max-width: 72ch; overflow-wrap: anywhere; }
.cc-work__sub { display: block; font-size: 13px; color: var(--ads-color-text-subtle); }
.cc-work__state { flex: none; font-size: 13px; color: var(--ads-color-text-subtle); }
.cc-work__state::first-letter { text-transform: uppercase; }
.cc-work__state { display: inline-block; }
.cc-work__state--bad { color: var(--mm-stop); font-weight: 600; }
.cc-more > summary { cursor: pointer; width: fit-content; padding: 10px 0;
  text-decoration: underline; text-underline-offset: 3px; list-style: none; }
.cc-more > summary::-webkit-details-marker { display: none; }
.cc-more[open] > summary { display: none; }
.cc-more > .cc-works { border-top: 1px solid var(--ads-border); }
@media (max-width: 1100px) {
  .cc-q { grid-template-columns: minmax(0, 1fr) auto; }
  .cc-q__topic { grid-column: 1 / -1; font-size: 13px; }
}
@media (max-width: 720px) {
  .cc-lanes { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .cc-lanes > li { padding: 8px 0; }
  .cc-work { flex-wrap: wrap; }
}
"""

#: The list and the open card follow each other: picking a question opens its card, and the
#: list marks which card is open and which have an answer waiting to be sent.
DESK_SCRIPT = r"""
(function () {
  var rows = Array.prototype.slice.call(document.querySelectorAll('[data-card-row]'));
  if (!rows.length) return;
  rows.forEach(function (row) {
    row.addEventListener('click', function () {
      document.dispatchEvent(new CustomEvent('deck:go', {
        detail: { at: Number(row.dataset.at) } }));
      mm.side.open('right');
    });
    row.addEventListener('keydown', function (e) {
      var step = { ArrowDown: 1, ArrowUp: -1 }[e.key], to = rows[rows.indexOf(row) + (step || 0)];
      if (!step || !to) return;
      e.preventDefault();
      to.focus();
    });
  });
  document.addEventListener('deck:shown', function (e) {
    rows.forEach(function (row) {
      row.setAttribute('aria-current', String(Number(row.dataset.at) === e.detail.at));
    });
    var body = document.querySelector('.cc-side--right .cc-side__body');
    if (body) body.scrollTop = 0;
  });
  document.addEventListener('deck:wanted', function () { mm.side.open('right'); });
  document.addEventListener('deck:painted', function (e) {
    rows.forEach(function (row) {
      var fact = row.querySelector('.cc-q__fact');
      var ready = e.detail.ready.indexOf(row.dataset.cardRow) >= 0;
      fact.textContent = ready ? 'Ready to send' : fact.dataset.fact;
      fact.classList.toggle('cc-q__fact--draft', ready);
    });
  });
})();
"""
