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
Execute   ``in_progress`` at ``implement``, ``test`` or ``blocked``, and the stuck
          states a resume picks back up: ``worker_stopped``, ``blocked``, ``failed``,
          ``needs_recovery``.
Verify    ``in_progress`` whose newest note is ``review`` or ``done`` (wrapping up),
          ``worker_done`` (waiting on the manager's review), and ``delivered`` with a
          pull request on record that has not merged or closed.
Ship      ``delivered`` with a merge on record, or delivered without a pull request.
          Only the most recent few are shown.
========  ===========================================================================

``closed`` and ``cancelled`` tasks are not shown. Live operations lists the
workers (the most recently updated tasks, live ones first) and every routine
with its latest run.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from middle_manager.command_center import wake
from middle_manager.command_center.web import esc
from middle_manager.state import store

LANES = ("Intake", "Plan", "Execute", "Verify", "Ship")
#: How many items a lane shows before it says how many more there are.
LANE_LIMIT = 6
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
        return "Execute", status.replace("_", " ")
    if status == "worker_done":
        return "Verify", "ready for review"
    if status == "delivered":
        if task["merged_sha"]:
            return "Ship", "merged"
        if _open_pr(conn, task):
            return "Verify", "pull request open"
        return "Ship", "delivered"
    return "Execute", status.replace("_", " ")


def plan_lanes(conn: sqlite3.Connection) -> dict[str, list[LaneItem]]:
    """Every task that is not over, by lane, most recently updated first."""
    rows = conn.execute(
        "SELECT t.*, r.name AS repo_name FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id "
        "WHERE t.status NOT IN (?, ?) ORDER BY t.updated_at DESC, t.id DESC",
        _OVER,
    ).fetchall()
    lanes: dict[str, list[LaneItem]] = {lane: [] for lane in LANES}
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


def _item_html(item: LaneItem) -> str:
    where = f"{item.repo} · " if item.repo else ""
    tone = {"Verify": " cc-lane-item--verify", "Ship": " cc-lane-item--ship"}.get(item.lane, "")
    return (
        f'<li><a class="cc-lane-item{tone}" href="/history/task/{item.task_id}" '
        f'data-task="{item.task_id}"><span class="cc-lane-item__title">{esc(item.title)}</span>'
        f'<span class="cc-lane-item__sub">{esc(where)}task {item.task_id} · '
        f"{esc(item.state)}</span></a></li>"
    )


def lanes_html(conn: sqlite3.Connection) -> str:
    lanes = plan_lanes(conn)
    cols = []
    for lane in LANES:
        items = lanes[lane]
        shown = items[:LANE_LIMIT]
        more = len(items) - len(shown)
        body = "".join(_item_html(i) for i in shown)
        if more:
            body += f'<li class="cc-lane__more">and {more} more in History</li>'
        if not items:
            body = '<li class="cc-lane__none">None</li>'
        cols.append(
            f'<section class="cc-lane" data-lane="{esc(lane.lower())}" aria-label="{esc(lane)}">'
            f'<h3 class="cc-lane__head">{esc(lane)} <span>{len(items)}</span></h3>'
            f'<ul class="cc-lane__items">{body}</ul></section>'
        )
    return (
        '<section class="cc-plan" aria-labelledby="cc-plan-title">'
        '<h2 class="cc-home-h" id="cc-plan-title">The plan</h2>'
        f'<div class="cc-lanes">{"".join(cols)}</div></section>'
    )


# --------------------------------------------------------------------------- Live operations


@dataclass
class OpsRow:
    label: str
    state: str
    tone: str  # "ok", "busy", "bad"
    href: str


_WORKER_TONE = {
    "in_progress": "busy",
    "requested": "busy",
    "worker_done": "ok",
    "delivered": "ok",
    "worker_stopped": "bad",
    "blocked": "bad",
    "failed": "bad",
    "needs_recovery": "bad",
}

_RUN_TONE = {
    "running": "busy",
    "waiting": "busy",
    "succeeded": "ok",
    "failed": "bad",
    "timed_out": "bad",
}


def _ago(value: str | None, now: datetime) -> str:
    at = wake.parse_time(value)
    return wake.ago((now - at).total_seconds()) if at is not None else ""


def workers(conn: sqlite3.Connection, now: datetime) -> list[OpsRow]:
    """The live workers first, then the most recently finished, newest first."""
    rows = conn.execute(
        "SELECT id, title, role, status, updated_at FROM tasks WHERE status NOT IN (?, ?) "
        "ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, updated_at DESC, id DESC "
        "LIMIT ?",
        (*_OVER, OPS_LIMIT),
    ).fetchall()
    out = []
    for row in rows:
        status = str(row["status"])
        ago = _ago(row["updated_at"], now)
        state = status.replace("_", " ") + (f" · {ago}" if ago and status != "in_progress" else "")
        out.append(
            OpsRow(
                label=f"task {row['id']} · {row['role'] or 'worker'}",
                state=state,
                tone=_WORKER_TONE.get(status, "ok"),
                href=f"/history/task/{row['id']}",
            )
        )
    return out


def routine_rows(conn: sqlite3.Connection, now: datetime) -> list[OpsRow]:
    """Each routine with its latest run, the most recently run first."""
    rows = conn.execute(
        "SELECT routine, status, started_at, finished_at FROM routine_runs r WHERE id = "
        "(SELECT id FROM routine_runs WHERE routine = r.routine "
        "ORDER BY started_at DESC, id DESC LIMIT 1) ORDER BY started_at DESC LIMIT ?",
        (OPS_LIMIT,),
    ).fetchall()
    out = []
    for row in rows:
        status = str(row["status"])
        ago = _ago(row["finished_at"] or row["started_at"], now)
        out.append(
            OpsRow(
                label=str(row["routine"]),
                state=status + (f" · {ago}" if ago else ""),
                tone=_RUN_TONE.get(status, "ok"),
                href=f"/routines/{row['routine']}",
            )
        )
    return out


def _ops_list(title: str, rows: list[OpsRow], empty: str) -> str:
    if not rows:
        items = f'<li class="cc-ops__none">{esc(empty)}</li>'
    else:
        items = "".join(
            f'<li><a class="cc-ops__row" href="{esc(r.href)}"><span>{esc(r.label)}</span>'
            f'<span class="cc-ops__state cc-ops__state--{esc(r.tone)}">{esc(r.state)}</span>'
            "</a></li>"
            for r in rows
        )
    return f'<h3 class="cc-ops__h">{esc(title)}</h3><ul class="cc-ops__list">{items}</ul>'


def live_operations_html(conn: sqlite3.Connection, now: datetime) -> str:
    return (
        '<section class="cc-ops" aria-labelledby="cc-ops-title">'
        '<h2 class="cc-ops__title" id="cc-ops-title">Live operations</h2>'
        + _ops_list("Workers", workers(conn, now), "No workers yet.")
        + _ops_list("Routines", routine_rows(conn, now), "No routines have run yet.")
        + "</section>"
    )


HOME_CSS = """
.ads-page:has(.cc-home) { max-width: 1240px; }
.cc-desk > * + * { margin-top: var(--ads-space-150); }
.cc-desk-empty strong { color: var(--ads-color-text); }
.cc-home { display: grid; grid-template-columns: minmax(0, 2.1fr) minmax(260px, 1fr);
  gap: var(--ads-space-300); align-items: start; }
.cc-home__main > * + * { margin-top: var(--ads-space-400); }
.cc-home-h { font-size: 13px; line-height: 18px; font-weight: 650;
  color: var(--ads-color-text-subtle); margin: 0 0 var(--ads-space-150); }
.cc-lanes { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: var(--ads-space-150); }
.cc-lane__head { display: flex; justify-content: space-between; font-size: 12px;
  font-weight: 650; color: var(--ads-color-text-subtle); margin: 0 0 var(--ads-space-100); }
.cc-lane__head span { color: var(--ads-color-text); }
.cc-lane__items { list-style: none; margin: 0; padding: 0; }
.cc-lane__items > li + li { margin-top: var(--ads-space-100); }
.cc-lane-item { display: block; background: var(--ads-surface-raised, var(--ads-surface));
  border: 1px solid var(--ads-border); border-radius: 8px; padding: 9px 10px;
  color: inherit; text-decoration: none; font-size: 13px; }
.cc-lane-item:hover { border-color: var(--ads-border-bold); }
.cc-lane-item--verify { border-left: 3px solid var(--mm-warn); }
.cc-lane-item--ship { border-left: 3px solid var(--mm-go); }
.cc-lane-item__title { display: block; font-weight: 600; line-height: 1.25;
  overflow-wrap: anywhere; }
.cc-lane-item__sub { display: block; color: var(--ads-color-text-subtle); font-size: 12px;
  margin-top: 3px; }
.cc-lane__none, .cc-lane__more { color: var(--ads-color-text-subtlest); font-size: 12px; }
.cc-ops { background: var(--mm-term); color: var(--mm-term-ink); border-radius: 10px;
  padding: 14px 16px; font-family: var(--ads-font-code); }
.cc-ops__title { font-family: var(--ads-font-code); font-size: 13px; font-weight: 600;
  color: var(--mm-term-ink); opacity: .75; margin: 0 0 var(--ads-space-100); }
.cc-ops__h { font-family: var(--ads-font-code); font-size: 11px; font-weight: 600;
  letter-spacing: .06em; text-transform: uppercase; color: var(--mm-term-ink); opacity: .55;
  margin: var(--ads-space-150) 0 2px; }
.cc-ops__list { list-style: none; margin: 0; padding: 0; }
.cc-ops__list > li + li { border-top: 1px solid var(--mm-term-line); }
.cc-ops__row { display: flex; justify-content: space-between; gap: 10px; padding: 6px 0;
  color: inherit; text-decoration: none; font-size: 12.5px; }
.cc-ops__row:hover { text-decoration: underline; }
.cc-ops__row > span:first-child { overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; }
.cc-ops__state { white-space: nowrap; }
.cc-ops__state--ok { color: var(--mm-term-green); }
.cc-ops__state--busy { color: var(--mm-term-amber); }
.cc-ops__state--bad { color: var(--mm-term-red); }
.cc-ops__none { padding: 6px 0; font-size: 12.5px; opacity: .7; }
@media (max-width: 960px) {
  .cc-home { grid-template-columns: minmax(0, 1fr); }
  .cc-lanes { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
"""
