"""The Routines section: every routine, one routine with its history, and one run.

Each routine's page shows its latest output in the routine's own view, a spec in
its manifest (``view.sections``) rendered here from the run's ``output.json``.
Every value from an output is escaped (``esc``); a ``text`` section is Markdown
rendered the safe way proposals are; a ``map`` section is drawn by the maps
script from JSON escaped for a script element. A ``view.html`` in the routine
folder is a fully custom view: it is shown in a sandboxed frame that may run no
script at all, its ``{{ path }}`` placeholders are filled with escaped values, and
the whole output is in it as an escaped JSON script element.

What the browser can run
------------------------
The Run button is the first thing in the app that starts a local command, so it
is narrow on purpose:

- It is a ``POST`` and passes the server's Host, Origin and token checks first.
- It names a routine by its folder name. Only that routine's steps run, as its
  ``routine.json`` on disk lists them; nothing in the request names a command, a
  file, an argument or an environment variable.
- The only thing taken from the request body is input values: ``input.<name>``
  for an input the manifest declares, checked against its type (unknown names,
  bad values, control characters and over-long text are refused). They reach the
  scripts as ``MM_INPUT_<NAME>`` and in ``inputs.json``, never in an argument
  list, and nothing runs through a shell (``shell=False``).
- One run per routine at a time; the scripts run in a background thread and the
  page polls ``/api/routines/<name>/runs/<run_id>``.
- A routine with a judgment step runs only its scripts, then raises
  ``app_routine_run``; the manager does the judgment and calls
  ``mm routine continue`` or ``finish``. The browser never starts a model.

Pause and Resume, for a routine with a schedule, are ``POST`` requests through
the same checks. They name a routine and nothing else, and only write its
``state/mm-schedule.json``; they never run anything or edit ``routine.json``.
Schedules run only while a manager session's heartbeat calls ``mm routine due``,
so the pages say so when no heartbeat has asked recently.
"""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from pathlib import Path
from typing import Any
from urllib.parse import quote

from middle_manager import deck_page
from middle_manager.command_center import maps, maps_page, paging, routines, shell, wake
from middle_manager.command_center.web import (
    NavItem,
    Request,
    Response,
    esc,
    json_response,
    page,
    register_nav,
    register_route,
    time_tag,
)

TREND_RUNS = 20
#: The last runs are "slower" when their median is this much above the earlier ones'.
SLOWER = 1.2
TAIL = 4000

ROUTINE_CSS = shell.rooms(
    "\n".join(f".rt-tone-{t} {{ --rt-tone: var({v}); }}" for t, v in maps_page._TONE_TOKEN.items())
    + """
.rt-pill { display: inline-flex; align-items: center; gap: 6px; font-weight: 600;
  color: var(--rt-tone, var(--ads-color-text)); }
.rt-pill::before { content: ""; width: 8px; height: 8px; border-radius: 50%;
  background: var(--rt-tone, var(--ads-border-bold)); flex: none; }
.rt-stat .ads-stat__value { color: var(--rt-tone, var(--ads-color-text)); }
.rt-routine { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 24px;
  align-items: center; }
.rt-routine__trends { display: flex; gap: 16px; align-items: center; }
.rt-trend { display: inline-flex; flex-direction: column; gap: 2px; font-size: 11px;
  color: var(--ads-color-text-subtlest); }
.rt-trend svg { width: 120px; height: 30px; display: block; }
.rt-trend polyline { fill: none; stroke: var(--ads-border-information); stroke-width: 1.8;
  stroke-linejoin: round; stroke-linecap: round; }
.rt-trend circle { fill: var(--ads-border-information); }
.rt-trend--slower { color: var(--ads-color-text-danger); font-weight: 650; }
.rt-trend--slower polyline { stroke: var(--ads-border-danger); stroke-width: 2.4; }
.rt-trend--slower circle { fill: var(--ads-border-danger); }
.rt-facts { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 12px;
  color: var(--ads-color-text-subtle); }
.rt-view > * + * { margin-top: var(--ads-space-300); }
.rt-view h3 { font-size: 16px; line-height: 20px; margin: 0 0 var(--ads-space-100); }
.rt-compare { display: grid; gap: var(--ads-space-200);
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
.rt-compare h4 { margin: 0 0 6px; font-size: 13px; color: var(--ads-color-text-subtle); }
.rt-compare ul { margin: 0; padding-left: 18px; }
.rt-was { color: var(--ads-color-text-subtlest); text-decoration: line-through; }
.rt-form { display: flex; flex-wrap: wrap; gap: var(--ads-space-150); align-items: end; }
.rt-form .ads-field { margin: 0; min-width: 160px; }
.rt-steps details { border: 1px solid var(--ads-border); border-radius: var(--ads-radius-medium);
  padding: var(--ads-space-100) var(--ads-space-150); }
.rt-steps details + details { margin-top: var(--ads-space-100); }
.rt-steps summary { cursor: pointer; display: flex; gap: 10px; align-items: center;
  flex-wrap: wrap; }
.rt-log { background: var(--ads-surface-sunken); border-radius: var(--ads-radius-small);
  padding: var(--ads-space-100); font-family: var(--ads-font-code); font-size: 12px;
  white-space: pre-wrap; overflow-wrap: anywhere; max-height: 320px; overflow: auto; }
.rt-history td:first-child, .rt-history td:nth-child(4) { white-space: nowrap; }
.rt-history td:last-child { min-width: 16em; }
.rt-missing { color: var(--ads-color-text-subtlest); font-style: italic; }
.rt-schedule { display: flex; flex-wrap: wrap; gap: 6px 14px; align-items: center;
  font-size: 13px; color: var(--ads-color-text-subtle); }
.rt-schedule strong { color: var(--ads-color-text); }
.rt-listed > .rt-schedule { padding: 4px var(--ads-space-200) var(--ads-space-150); }
.rt-skill h2 { font-size: 18px; margin: var(--ads-space-300) 0 var(--ads-space-100); }
.rt-skill h3 { font-size: 15px; margin: var(--ads-space-200) 0 var(--ads-space-100); }
@media (max-width: room(720)) {
  .rt-routine { grid-template-columns: minmax(0, 1fr); }
}
"""
)

_STATUS = {
    "succeeded": ("success", "succeeded"),
    "running": ("inprogress", "running"),
    "waiting": ("moved", "waiting on the manager"),
    "failed": ("removed", "failed"),
}


def _status(status: str) -> str:
    tone, words = _STATUS.get(status, ("", status))
    cls = f" ads-lozenge--{tone}" if tone else ""
    return f'<span class="ads-lozenge{cls}">{esc(words)}</span>'


def seconds_text(value: float | None) -> str:
    if value is None:
        return "–"
    value = float(value)
    if value < 10:
        return f"{value:.1f} s"
    if value < 60:
        return f"{round(value)} s"
    if value < 3600:
        m, s = divmod(round(value), 60)
        return f"{m} min {s} s" if s else f"{m} min"
    h, rest = divmod(round(value), 3600)
    return f"{h} h {rest // 60} min"


def _usage(row: sqlite3.Row) -> str:
    parts = []
    if row["tokens"]:
        parts.append(f"{int(row['tokens']):,} tokens")
    if row["cost"]:
        parts.append(f"${float(row['cost']):.4f}")
    if row["model"]:
        parts.append(row["model"])
    return " · ".join(parts) or "–"


def _started(started_by: str | None) -> str:
    """How a run started, for the history: a "scheduled" or a "manual" lozenge."""
    kind = "scheduled" if started_by == "schedule" else "manual"
    tone = " ads-lozenge--discovery" if kind == "scheduled" else ""
    return (
        f'<span class="ads-lozenge{tone}" data-started="{kind}">'
        f"{esc(routines.started_words(started_by))}</span>"
    )


# --------------------------------------------------------------------------- schedules


def _schedule_line(req: Request, routine: routines.Routine, *, show_last: bool = True) -> str:
    """The schedule in plain words, its next and last run, and a Pause or Resume button."""
    schedule = routine.manifest.get("schedule")
    if not schedule:
        return ""
    status = routines.due_status(req.conn, routine, req.now)
    tz = routines.schedule_zone(schedule)
    state = (
        '<span class="ads-lozenge ads-lozenge--moved" data-schedule-state="paused">paused</span>'
        if status["paused"]
        else '<span class="ads-lozenge ads-lozenge--success" data-schedule-state="active">'
        "active</span>"
    )
    last = f"<span>{esc(routines.last_run_words(status, tz, req.now))}</span>" if show_last else ""
    action, label = ("resume", "Resume") if status["paused"] else ("pause", "Pause")
    button = (
        f'<button type="button" class="ads-btn ads-btn--subtle" data-schedule-action="{action}" '
        f'data-name="{esc(routine.name)}">{label}</button>'
    )
    return (
        f'<div class="rt-schedule" data-schedule="{esc(routine.name)}">'
        f"<strong>{esc(status['schedule'])}</strong>{state}"
        f"<span>{esc(routines.schedule_words(status, tz, req.now))}</span>{last}{button}</div>"
    )


def _heartbeat_note(req: Request, active: list[routines.Routine]) -> str:
    """Say so when a schedule is active but no session has asked what is due lately."""
    if not active:
        return ""
    shortest = min(r.manifest["schedule"]["seconds"] for r in active)
    if routines.heartbeat_recent(shortest, req.now):
        return ""
    last = routines.last_heartbeat()
    since = (
        f"The last check was {time_tag(last.isoformat(), req.now)}."
        if last
        else "No session has checked yet."
    )
    return (
        '<div class="ads-message ads-message--warning" role="status" data-heartbeat="stale">'
        '<div class="ads-message__body"><p class="ads-message__title">Schedules are not running '
        "right now</p><p>Scheduled routines run only while a manager session is open: its "
        "heartbeat calls <code>mm routine due --start</code>, and nothing has called it "
        f"recently. {since} Open a manager session and they pick up where they left off.</p>"
        "</div></div>"
    )


_SCHEDULE_SCRIPT = r"""
(function () {
  Array.prototype.forEach.call(document.querySelectorAll('[data-schedule-action]'), function (b) {
    b.addEventListener('click', function (e) {
      e.preventDefault(); e.stopPropagation();
      var action = b.dataset.scheduleAction;
      b.disabled = true;
      mm.post('/api/routines/' + encodeURIComponent(b.dataset.name) + '/' + action, {})
        .then(function (r) {
          if (!r.ok) { mm.flash(r.error || 'That did not work.', 'error'); b.disabled = false;
            return; }
          mm.flash(action === 'pause' ? 'Paused: it runs only when you start it, until you resume.'
                                      : 'Resumed: it runs on its schedule again.', 'success');
          location.reload();
        });
    });
  });
})();
"""


def _api_schedule(req: Request) -> Response:
    try:
        routine = routines.load(req.match.group("name"))
    except routines.RoutineError as exc:
        return json_response({"ok": False, "error": str(exc)}, 404)
    paused = req.match.group("action") == "pause"
    try:
        changed = routines.set_paused(routine, paused, by="app")
    except routines.RoutineError as exc:
        return json_response({"ok": False, "error": str(exc)}, 400)
    return json_response({"ok": True, "paused": paused, "changed": changed})


# --------------------------------------------------------------------------- trend


def trend(values: list[float]) -> bool:
    """Is the routine getting slower? The last three runs' median against the ones before."""
    if len(values) < 4:
        return False
    recent, earlier = values[-3:], values[:-3]
    base = statistics.median(earlier)
    return base > 0 and statistics.median(recent) > base * SLOWER


def trend_svg(values: list[float], *, label: str, unit: str = "duration") -> str:
    """A tiny line of the last runs, oldest first; a slower trend is drawn in red."""
    if len(values) < 2:
        return ""
    w, h, pad = 120, 30, 3
    top, low = max(values), min(values)
    span = (top - low) or 1
    step = (w - 2 * pad) / (len(values) - 1)
    points = [
        (round(pad + i * step, 1), round(h - pad - (v - low) / span * (h - 2 * pad), 1))
        for i, v in enumerate(values)
    ]
    slower = unit == "duration" and trend(values)
    cls = "rt-trend rt-trend--slower" if slower else "rt-trend"
    words = f"{label}: {'getting slower' if slower else 'last ' + str(len(values)) + ' runs'}"
    line = " ".join(f"{x},{y}" for x, y in points)
    x, y = points[-1]
    return (
        f'<span class="{cls}" data-trend="{esc(unit)}"><svg viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="{esc(words)}"><polyline points="{line}"/><circle cx="{x}" cy="{y}" r="2.6"/>'
        f"</svg>{esc(words)}</span>"
    )


# --------------------------------------------------------------------------- views

_MISSING = object()


def resolve(data: Any, path: str) -> Any:
    """The value at a dotted path, or ``_MISSING``."""
    value = data
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return _MISSING
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _missing(path: str, what: str = "") -> str:
    return (
        f'<p class="rt-missing">Nothing at <code>{esc(path)}</code> in this run\'s output'
        f"{esc(what)}.</p>"
    )


def _link(label: str, url: Any) -> str:
    if isinstance(url, str) and maps.safe_url(url):
        ext = "" if url.startswith("/") else ' target="_blank" rel="noopener noreferrer"'
        return f'<a href="{esc(url)}"{ext}>{esc(label)}</a>'
    return esc(label)


def _pill(value: Any, tones: dict[str, str]) -> str:
    text = _text(value)
    tone = tones.get(text)
    if tone is None:
        return esc(text)
    return f'<span class="rt-pill rt-tone-{esc(tone)}">{esc(text)}</span>'


def _stats(section: dict, data: Any) -> str:
    out = []
    for item in section["items"]:
        value = resolve(data, item["path"])
        shown = "–" if value is _MISSING else _text(value) + (item["unit"] or "")
        tone = f" rt-tone-{esc(item['tone'])}" if item["tone"] else ""
        out.append(
            f'<div class="ads-stat rt-stat{tone}"><div class="ads-stat__label">'
            f'{esc(item["label"])}</div><div class="ads-stat__value">{esc(shown)}</div></div>'
        )
    return f'<div class="ads-stats">{"".join(out)}</div>'


def _rows(section: dict, data: Any) -> list | None:
    value = resolve(data, section["path"])
    return value if isinstance(value, list) else None


def _table(section: dict, data: Any) -> str:
    rows = _rows(section, data)
    if rows is None:
        return _missing(section["path"], " (a list)")
    if not rows:
        return f'<p class="ads-muted">{esc(section.get("empty") or "Nothing this run.")}</p>'
    head = "".join(f"<th>{esc(c['label'])}</th>" for c in section["columns"])
    body = []
    for row in rows:
        row = row if isinstance(row, dict) else {"value": row}
        cells = []
        for col in section["columns"]:
            value = row.get(col["key"])
            if col["link"] and row.get(col["link"]):
                cell = _link(_text(value), row.get(col["link"]))
            else:
                cell = _pill(value, col["tones"])
            cells.append(f"<td>{cell}</td>")
        body.append(f"<tr>{''.join(cells)}</tr>")
    return (
        f'<div class="ads-table-wrap"><table class="ads-table"><thead><tr>{head}</tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></div>"
    )


def _list(section: dict, data: Any) -> str:
    rows = _rows(section, data)
    if rows is None:
        return _missing(section["path"], " (a list)")
    if not rows:
        return f'<p class="ads-muted">{esc(section.get("empty") or "Nothing this run.")}</p>'
    f = section["item"]
    out = []
    for row in rows:
        row = row if isinstance(row, dict) else {}
        title = _text(row.get(f["title"]))
        head = _link(title, row.get(f["link"])) if f.get("link") else esc(title)
        tone_value = row.get(f["tone"]) if f.get("tone") else None
        tone = section["tones"].get(_text(tone_value), _text(tone_value)) if tone_value else None
        tag = (
            f' <span class="rt-pill rt-tone-{esc(tone)}">{esc(_text(tone_value))}</span>'
            if tone in routines.TONES
            else ""
        )
        meta = (
            f'<div class="cc-item__meta">{esc(_text(row.get(f["meta"])))}</div>'
            if f.get("meta") and row.get(f["meta"]) is not None
            else ""
        )
        body = (
            f'<div class="cc-section-body">{_markdown(_text(row.get(f["body"])))}</div>'
            if f.get("body") and row.get(f["body"])
            else ""
        )
        out.append(f'<li class="cc-item"><div><strong>{head}</strong>{tag}</div>{meta}{body}</li>')
    return f'<ul class="cc-list">{"".join(out)}</ul>'


def _timeline(section: dict, data: Any) -> str:
    rows = _rows(section, data)
    if rows is None:
        return _missing(section["path"], " (a list)")
    if not rows:
        return f'<p class="ads-muted">{esc(section.get("empty") or "Nothing this run.")}</p>'
    f = section["item"]
    out = []
    for row in rows:
        row = row if isinstance(row, dict) else {}
        when = _text(row.get(f["when"])) if f.get("when") else ""
        body = (
            f'<div class="cc-timeline__body">{esc(_text(row.get(f["body"])))}</div>'
            if f.get("body") and row.get(f["body"])
            else ""
        )
        out.append(
            f'<li><div class="cc-timeline__when"><strong>{esc(_text(row.get(f["title"])))}'
            f"</strong>{' · ' + esc(when) if when else ''}</div>{body}</li>"
        )
    return f'<ol class="cc-timeline">{"".join(out)}</ol>'


def _markdown(text: str) -> str:
    from middle_manager.command_center.pages import markdown_html

    return markdown_html(text)


def _text_section(section: dict, data: Any) -> str:
    value = resolve(data, section["path"])
    if value is _MISSING or not isinstance(value, str):
        return _missing(section["path"], " (text)")
    return f'<div class="cc-section-body">{_markdown(value)}</div>'


def _map(section: dict, data: Any) -> tuple[str, bool]:
    value = resolve(data, section["path"])
    if value is _MISSING:
        return _missing(section["path"], " (a map spec)"), False
    try:
        spec = maps.validate(value)
    except maps.MapError as exc:
        return (
            f'<div class="ads-message ads-message--warning"><div class="ads-message__body">'
            f"The map at <code>{esc(section['path'])}</code> is not a valid map: "
            f"{esc(str(exc))}</div></div>",
            False,
        )
    data_ = maps_page.map_data(spec, comments=False)
    return maps_page.explore_html(spec, data_, heading=section.get("title") or spec["title"]), True


def _compare(section: dict, data: Any, prior: Any) -> str:
    rows = _rows(section, data)
    if rows is None:
        return _missing(section["path"], " (a list)")
    if prior is None:
        return '<p class="ads-muted">This is the first run with output; nothing to compare yet.</p>'
    before = _rows(section, prior) or []
    key, label = section["key"], section.get("label") or section["key"]

    def index(items: list) -> dict[str, dict]:
        return {_text(r.get(key)): r for r in items if isinstance(r, dict) and key in r}

    now, was = index(rows), index(before)
    new = [now[k] for k in now if k not in was]
    gone = [was[k] for k in was if k not in now]
    changed = []
    for k in now:
        if k not in was:
            continue
        diffs = [
            (f, was[k].get(f), now[k].get(f))
            for f in section["fields"]
            if was[k].get(f) != now[k].get(f)
        ]
        if diffs:
            changed.append((now[k], diffs))

    def name(r: dict) -> str:
        return esc(_text(r.get(label, r.get(key))))

    def block(title: str, items: list[str]) -> str:
        inner = (
            "<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>"
            if items
            else '<p class="ads-subtlest">None.</p>'
        )
        return f"<div><h4>{esc(title)} ({len(items)})</h4>{inner}</div>"

    changed_items = [
        name(r)
        + ": "
        + "; ".join(
            f'{esc(f)} <span class="rt-was">{esc(_text(a))}</span> → {esc(_text(b))}'
            for f, a, b in diffs
        )
        for r, diffs in changed
    ]
    return (
        '<div class="rt-compare">'
        + block("New", [name(r) for r in new])
        + block("Gone", [name(r) for r in gone])
        + block("Changed", changed_items)
        + "</div>"
    )


def _custom_frame(routine: routines.Routine, data: Any) -> str:
    """``view.html`` in a frame that runs no script, filled with escaped values."""
    text = (routine.folder / "view.html").read_text(encoding="utf-8", errors="replace")

    def fill(m: re.Match[str]) -> str:
        value = resolve(data, m.group(1).strip())
        return "" if value is _MISSING else esc(_text(value))

    filled = routines.PLACEHOLDER.sub(fill, text)
    blob = (
        f'<script type="application/json" id="routine-data">{maps_page._json_script(data)}</script>'
    )
    doc = (
        '<!doctype html><html><head><meta charset="utf-8"><base target="_top">'
        f"<style>{deck_page.stylesheet()}\nbody{{margin:0;background:transparent}}</style>"
        f"</head><body>{filled}{blob}</body></html>"
    )
    return (
        '<iframe class="cc-doc-frame" sandbox="allow-same-origin" title="Custom view" '
        f'srcdoc="{esc(doc)}" data-autosize></iframe>'
    )


def render_view(routine: routines.Routine, data: Any, prior: Any = None) -> tuple[str, bool]:
    """A run's output in the routine's view. Returns the HTML and whether it has a map."""
    if data is None:
        return '<p class="ads-muted">This run has no output.</p>', False
    parts, has_map = [], False
    for section in routine.manifest["view"]["sections"]:
        kind = section["type"]
        if kind == "map":
            body, drew = _map(section, data)
            has_map = has_map or drew
            parts.append(f'<section class="rt-section" data-section="map">{body}</section>')
            continue
        body = {
            "stats": lambda s: _stats(s, data),
            "table": lambda s: _table(s, data),
            "list": lambda s: _list(s, data),
            "timeline": lambda s: _timeline(s, data),
            "text": lambda s: _text_section(s, data),
            "compare": lambda s: _compare(s, data, prior),
        }[kind](section)
        title = f"<h3>{esc(section['title'])}</h3>" if section.get("title") else ""
        parts.append(
            f'<section class="rt-section" data-section="{esc(kind)}">{title}{body}</section>'
        )
    if (routine.folder / "view.html").is_file():
        parts.append(
            '<section class="rt-section" data-section="html">'
            f"{_custom_frame(routine, data)}</section>"
        )
    return f'<div class="rt-view">{"".join(parts)}</div>', has_map


# --------------------------------------------------------------------------- pages


def _not_found(req: Request, text: str) -> Response:
    body = f'<section class="ads-empty"><h2>Not found</h2><p>{esc(text)}</p></section>'
    response = page(req, active="routines", title="Not found", body=body, css=ROUTINE_CSS)
    response.status = 404
    return response


def _durations(rows: list[sqlite3.Row]) -> list[float]:
    done = [r for r in rows if r["status"] == "succeeded" and r["duration_s"] is not None]
    return [float(r["duration_s"]) for r in reversed(done[:TREND_RUNS])]


def _costs(rows: list[sqlite3.Row]) -> list[float]:
    done = [r for r in rows if r["status"] == "succeeded" and r["cost"]]
    return [float(r["cost"]) for r in reversed(done[:TREND_RUNS])]


def _routines_page(req: Request) -> Response:
    found = routines.list_routines()
    items: list[str] = []
    active: list[routines.Routine] = []
    latest = {name: routines.runs_of(req.conn, name, 1) for name, _, _ in found}

    def needs_a_look(entry: tuple) -> bool:
        name, routine, _problem = entry
        return routine is None or bool(
            latest[name] and latest[name][0]["status"] in ("failed", "waiting")
        )

    found = sorted(found, key=lambda entry: not needs_a_look(entry))
    looks = sum(1 for entry in found if needs_a_look(entry))
    for _name, routine, _problem in found:
        if routine is None or not routine.manifest.get("schedule"):
            continue
        if not routines.schedule_state(routine)["paused"]:
            active.append(routine)
    cut = paging.paged(req, found)
    for name, routine, problem in cut.items:
        if routine is None:
            items.append(
                f'<li class="cc-item"><div><strong>{esc(name)}</strong> '
                '<span class="ads-lozenge ads-lozenge--removed">cannot load</span></div>'
                f'<div class="cc-item__meta">{esc(problem or "")}</div></li>'
            )
            continue
        rows = routines.runs_of(req.conn, name, TREND_RUNS * 2)
        count = routines.run_count(req.conn, name)
        durations = _durations(rows)
        facts = [f"{count} run{'s' if count != 1 else ''}"]
        if durations:
            facts.append(f"median {seconds_text(statistics.median(durations))}")
        expected = routine.manifest["efficiency"]["expected_seconds"]
        if expected:
            facts.append(f"expected {seconds_text(expected)}")
        if rows:
            last = rows[0]
            last_html = f"Last run {_status(last['status'])}" + (
                ""
                if routine.manifest.get("schedule")
                else " " + time_tag(last["started_at"], req.now)
            )
        else:
            last_html = '<span class="ads-subtlest">Never run</span>'
        trends = trend_svg(durations, label="duration") + trend_svg(
            _costs(rows), label="cost", unit="cost"
        )
        items.append(
            f'<li class="rt-listed"><a class="cc-item rt-routine" href="/routines/{quote(name)}">'
            f"<div><div><strong>{esc(routine.title)}</strong></div>"
            f'<div class="cc-preview">{esc(routine.manifest["goal"])}</div>'
            f'<div class="cc-item__meta">{last_html}</div>'
            f'<div class="rt-facts">{"".join(f"<span>{esc(x)}</span>" for x in facts)}</div></div>'
            f'<div class="rt-routine__trends">{trends}</div></a>'
            f"{_schedule_line(req, routine)}</li>"
        )
    if items:
        listing = f'<ul class="cc-list" aria-label="Routines">{"".join(items)}</ul>'
        listing += paging.nav(req, cut)
    else:
        listing = """<section class="ads-empty"><h2>No routines yet</h2>
<p>When you ask for the same thing again and again, the manager offers to make it a routine:
scripts for the mechanical part, the manager only for the judgment, and a page like this for
every run.</p></section>"""
    if not found:
        lede = "Work you ask for again and again, made repeatable."
    elif looks:
        lede = f"{looks} of {len(found)} {'needs' if looks == 1 else 'need'} a look."
    else:
        lede = "All working."
    about = shell.Side(
        "About routines",
        "<h2>What they are</h2><p>Work you ask for again and again, made repeatable. Open one to "
        "run it, see its latest result and look back at every run.</p>"
        "<h2>Schedules</h2><p>A routine with a schedule runs on its own while a manager session "
        "is open. Pause it here.</p>"
        "<h2>Trends</h2><p>A climbing red line means a routine is getting slower. Ask the manager "
        "to make it cheaper.</p>",
        slim=True,
    )
    body = f"""
<header class="ads-header"><h1>Routines</h1>
<p class="ads-lede">{esc(lede)}</p>
</header>{_heartbeat_note(req, active)}{listing}"""
    response = page(
        req,
        active="routines",
        title="Routines",
        body=body,
        css=ROUTINE_CSS,
        script=_SCHEDULE_SCRIPT,
        right=about,
    )
    routines.mark_viewed(req.conn)
    return response


def _inputs_form(routine: routines.Routine, busy: bool) -> str:
    fields = []
    for spec in routine.manifest["inputs"]:
        fid = f"in-{spec['name']}"
        name = f"input.{spec['name']}"
        default = spec["default"]
        help_ = f'<p class="ads-help">{esc(spec["help"])}</p>' if spec["help"] else ""
        if spec["type"] == "boolean":
            checked = " checked" if default else ""
            control = (
                f'<label class="ads-label"><input type="checkbox" id="{fid}" name="{esc(name)}" '
                f"data-bool{checked}> {esc(spec['label'])}</label>"
            )
            fields.append(f'<div class="ads-field">{control}{help_}</div>')
            continue
        if spec["type"] == "choice":
            opts = "".join(
                f'<option value="{esc(c)}"{" selected" if c == default else ""}>{esc(c)}</option>'
                for c in spec["choices"] or []
            )
            control = f'<select class="ads-input" id="{fid}" name="{esc(name)}">{opts}</select>'
        else:
            kind = "number" if spec["type"] in ("integer", "number") else "text"
            stepattr = (
                ' step="1"'
                if spec["type"] == "integer"
                else ' step="any"'
                if kind == "number"
                else ""
            )
            value = "" if default is None else esc(_text(default).replace(",", ""))
            required = " required" if default is None else ""
            control = (
                f'<input class="ads-input" type="{kind}"{stepattr} id="{fid}" name="{esc(name)}" '
                f'value="{value}" maxlength="{routines.MAX_INPUT_TEXT}"{required}>'
            )
        fields.append(
            f'<div class="ads-field"><label class="ads-label" for="{fid}">{esc(spec["label"])}'
            f"</label>{control}{help_}</div>"
        )
    what = (
        "Runs the scripts here, then the manager does the judgment step."
        if routine.has_judgment
        else "Runs on this machine; the result shows here when it is done."
    )
    disabled = " disabled" if busy else ""
    return f"""<form class="ads-card rt-form" data-run-form data-name="{esc(routine.name)}">
  {"".join(fields)}
  <div class="ads-form__actions"><button type="submit" class="ads-btn ads-btn--primary"{disabled}>
  Run</button></div>
  <p class="ads-form__status" role="status" data-run-status>{
        esc("A run is going now." if busy else what)
    }</p>
</form>"""


_RUN_SCRIPT = r"""
(function () {
  Array.prototype.forEach.call(document.querySelectorAll('iframe[data-autosize]'), function (f) {
    function size() {
      try { f.style.height = (f.contentDocument.documentElement.scrollHeight + 4) + 'px'; }
      catch (e) {}
    }
    f.addEventListener('load', size); size();
  });
  var form = document.querySelector('[data-run-form]');
  function poll(name, run, status) {
    fetch('/api/routines/' + encodeURIComponent(name) + '/runs/' + encodeURIComponent(run),
          { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (j.status === 'running') {
          var at = (j.steps || []).filter(function (s) { return s.status === 'running'; })[0];
          if (status) status.textContent = 'Running' + (at ? ' ' + at.id : '') + '…';
          setTimeout(function () { poll(name, run, status); }, 1200);
          return;
        }
        var words = {
          succeeded: 'The run finished: ' + (j.summary || 'done.'),
          waiting: 'The scripts are done. The manager does the judgment step next.',
          failed: 'The run failed: ' + (j.error || 'see its page.')
        }[j.status] || ('The run is ' + j.status + '.');
        mm.flash(words, j.status === 'failed' ? 'error' : 'success');
        location.reload();
      })
      .catch(function () { setTimeout(function () { poll(name, run, status); }, 2500); });
  }
  var live = document.querySelector('[data-poll-run]');
  if (live) poll(live.dataset.name, live.dataset.pollRun, live);
  if (!form) return;
  var status = form.querySelector('[data-run-status]');
  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var data = {};
    Array.prototype.forEach.call(form.querySelectorAll('[name^="input."]'), function (el) {
      data[el.name] = el.hasAttribute('data-bool') ? (el.checked ? 'true' : 'false') : el.value;
    });
    var btn = form.querySelector('button[type="submit"]');
    btn.disabled = true; status.textContent = 'Starting…';
    mm.post('/api/routines/' + encodeURIComponent(form.dataset.name) + '/run', data)
      .then(function (r) {
        if (!r.ok) { status.textContent = r.error || 'That did not start.'; btn.disabled = false;
          return; }
        poll(form.dataset.name, r.run, status);
      });
  });
})();
"""


def _waiting_words(row: sqlite3.Row) -> str:
    if row["status"] != "waiting":
        return ""
    steps = routines.steps_of(row)
    at = steps[int(row["current_step"])]["id"] if steps else "a judgment step"
    return f"Scripts done; waiting on the manager at {at}"


def _history(req: Request, name: str) -> str:
    cut = paging.window(req, routines.run_count(req.conn, name))
    rows = routines.runs_of(req.conn, name, paging.PAGE_SIZE, max(cut.first - 1, 0))
    if not rows:
        return '<p class="ads-muted">No runs yet. Press Run, or run it from the command line.</p>'
    trs = []
    for r in rows:
        href = f"/routines/{quote(name)}/runs/{quote(r['run_id'])}"
        trs.append(
            f'<tr><td><a href="{esc(href)}">{time_tag(r["started_at"], req.now)}</a></td>'
            f"<td>{_started(r['started_by'])}</td><td>{_status(r['status'])}</td>"
            f"<td>{esc(seconds_text(r['duration_s']))}</td><td>{esc(_usage(r))}</td>"
            f"<td>{esc(r['summary'] or r['error'] or _waiting_words(r))}</td></tr>"
        )
    return (
        '<div class="ads-table-wrap"><table class="ads-table rt-history"><thead><tr><th>When</th>'
        "<th>Started by</th><th>Status</th><th>Duration</th><th>Tokens and cost</th>"
        f"<th>Summary</th></tr></thead><tbody>{''.join(trs)}</tbody></table></div>"
        + paging.nav(req, cut)
    )


def _load(req: Request) -> routines.Routine | Response:
    try:
        return routines.load(req.match.group("name"))
    except routines.RoutineError as exc:
        return _not_found(req, str(exc))


def _rail(req: Request, current: str) -> shell.Side:
    """Every routine, beside the one being read."""
    items = []
    found = routines.list_routines()
    at = next((n for n, entry in enumerate(found) if entry[0] == current), None)
    cut = paging.rail(req, found, at=at)
    for name, routine, _problem in cut.items:
        latest = routines.runs_of(req.conn, name, 1)
        if routine is None:
            fact = "Cannot load"
        elif not latest:
            fact = "Never run"
        else:
            at = wake.parse_time(latest[0]["started_at"])
            ago = wake.ago((req.now - at).total_seconds()) if at else ""
            status = str(latest[0]["status"]).replace("_", " ").capitalize()
            fact = ", ".join(f for f in (status, ago) if f)
        title = routine.title if routine is not None else name
        items.append((f"/routines/{quote(name)}", title, fact, name == current))
    return shell.Side("Routines", shell.rail("Routines", items) + paging.nav(req, cut))


def _page_with_view(req: Request, title: str, body: str, has_map: bool, current: str) -> Response:
    css = ROUTINE_CSS + (maps_page.MAP_CSS if has_map else "")
    script = _RUN_SCRIPT + _SCHEDULE_SCRIPT + (maps_page._MAP_SCRIPT if has_map else "")
    return page(
        req,
        active="routines",
        title=title,
        body=body,
        css=css,
        script=script,
        left=_rail(req, current),
    )


def _routine_page(req: Request) -> Response:
    routine = _load(req)
    if isinstance(routine, Response):
        return routine
    rows = routines.runs_of(req.conn, routine.name, 50)
    busy = routines.running_run(req.conn, routine.name)
    latest = routines.latest_with_output(req.conn, routine.name)
    eff = routine.manifest["efficiency"]
    tags = [
        '<span class="ads-lozenge">'
        f"{'script and judgment' if routine.has_judgment else 'scripts only'}</span>",
        f'<span class="ads-lozenge">expected {esc(seconds_text(eff["expected_seconds"]))}</span>',
    ]
    if routine.has_judgment:
        tags.append(
            f'<span class="ads-lozenge">judgment on the {esc(eff["model_tier"])} tier</span>'
        )
    notices = []
    if busy is not None:
        notices.append(
            f'<div class="ads-message ads-message--discovery" role="status" data-poll-run='
            f'"{esc(busy["run_id"])}" data-name="{esc(routine.name)}">'
            '<div class="ads-message__body">'
            f"Running now, started {time_tag(busy['started_at'], req.now)}.</div></div>"
        )
    for r in rows:
        if r["status"] == "waiting":
            href = f"/routines/{quote(routine.name)}/runs/{quote(r['run_id'])}"
            notices.append(
                '<div class="ads-message ads-message--warning" role="status">'
                '<div class="ads-message__body"><p class="ads-message__title">Waiting on the '
                f'manager</p><p>The <a href="{esc(href)}">run from '
                f"{time_tag(r['started_at'], req.now)}</a> "
                "finished its scripts; the manager picks up the judgment step on its next "
                "check.</p></div></div>"
            )
    if latest is not None:
        _, prior = routines.previous_output(req.conn, latest)
        view, has_map = render_view(routine, routines.output_of(latest), prior)
        href = f"/routines/{quote(routine.name)}/runs/{quote(latest['run_id'])}"
        latest_html = (
            f'<section class="ads-section"><h2>Latest result</h2>'
            f'<p class="ads-muted"><a href="{esc(href)}">{time_tag(latest["started_at"], req.now)}'
            f"</a> · {esc(latest['summary'] or '')}</p>{view}</section>"
        )
    else:
        has_map = False
        latest_html = (
            '<section class="ads-section"><h2>Latest result</h2>'
            '<p class="ads-muted">No run has finished yet.</p></section>'
        )
    schedule_html = ""
    if routine.manifest.get("schedule"):
        paused = routines.schedule_state(routine)["paused"]
        schedule_html = (
            '<section class="ads-section"><h2>Schedule</h2>'
            f"{'' if paused else _heartbeat_note(req, [routine])}"
            f"{_schedule_line(req, routine)}</section>"
        )
    body = f"""
<nav class="ads-breadcrumbs"><a href="/routines">Routines</a></nav>
<header class="ads-header"><h1>{esc(routine.title)}</h1>
<p class="ads-lede">{esc(routine.manifest["goal"])}</p>
<div class="ads-row">{"".join(tags)}<a href="/routines/{quote(routine.name)}/skill">How it works
(its skill)</a></div></header>
{"".join(notices)}
{schedule_html}
{_inputs_form(routine, busy is not None)}
{latest_html}
<section class="ads-section"><h2>History</h2>{_history(req, routine.name)}</section>"""
    return _page_with_view(req, routine.title, body, has_map, routine.name)


def _tail(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    text = data[-TAIL:].decode("utf-8", "replace")
    return ("…" if len(data) > TAIL else "") + text


def _run_page(req: Request) -> Response:
    routine = _load(req)
    if isinstance(routine, Response):
        return routine
    try:
        row = routines.get_run(req.conn, req.match.group("run"))
    except routines.RoutineError as exc:
        return _not_found(req, str(exc))
    if row["routine"] != routine.name:
        return _not_found(req, "That run belongs to another routine.")
    _, prior = routines.previous_output(req.conn, row)
    data = routines.output_of(row)
    if data is not None:
        view, has_map = render_view(routine, data, prior)
    else:
        view, has_map = '<p class="ads-muted">This run has no output yet.</p>', False
    run_dir = Path(row["run_dir"])
    steps = []
    for step, spec in zip(routines.steps_of(row), routine.manifest["steps"], strict=False):
        logs = ""
        if spec["type"] == "script":
            for stream in ("stdout", "stderr"):
                tail = _tail(run_dir / "logs" / f"{step['id']}.{stream}.txt")
                logs += f"<h4>{stream}</h4>" + (
                    f'<pre class="rt-log">{esc(tail)}</pre>'
                    if tail
                    else '<p class="ads-subtlest">empty</p>'
                )
            what = (
                f"<code>{esc(' '.join(spec['run']))}</code>, timeout "
                f"{esc(seconds_text(spec['timeout']))}"
            )
        else:
            what = (
                f"judgment: reads <code>{esc(spec['input'])}</code>, writes "
                f"<code>{esc(spec['output'])}</code><p>{esc(spec['prompt'])}</p>"
            )
        code = f" · exit {step['exit_code']}" if step.get("exit_code") is not None else ""
        steps.append(
            f"<details><summary><strong>{esc(step['id'])}</strong> "
            f'<span class="ads-lozenge">{esc(step["status"])}</span>'
            f'<span class="ads-subtlest">{esc(seconds_text(step.get("seconds")))}{esc(code)}</span>'
            f"</summary><div>{what}</div>{logs}</details>"
        )
    inputs = json.loads(row["inputs"] or "{}")
    inputs_html = (
        '<dl class="ads-kv">'
        + "".join(f"<dt>{esc(k)}</dt><dd>{esc(_text(v))}</dd>" for k, v in inputs.items())
        + "</dl>"
        if inputs
        else '<p class="ads-subtlest">No inputs.</p>'
    )
    error = (
        f'<div class="ads-message ads-message--error"><div class="ads-message__body">'
        f"{esc(row['error'])}</div></div>"
        if row["error"]
        else ""
    )
    waiting = ""
    if row["status"] == "waiting":
        brief = routines.judgment_brief(routine, row)
        waiting = (
            '<div class="ads-message ads-message--warning"><div class="ads-message__body">'
            f'<p class="ads-message__title">Waiting on the manager at {esc(brief["step"])}</p>'
            f"<p>{esc(brief['prompt'])}</p></div></div>"
        )
    usage = f'<span class="ads-lozenge">{esc(_usage(row))}</span>' if _usage(row) != "–" else ""
    body = f"""
<nav class="ads-breadcrumbs"><a href="/routines">Routines</a>
<a href="/routines/{quote(routine.name)}">{esc(routine.title)}</a></nav>
<header class="ads-header"><h1>{esc(routine.title)}: run of {
        time_tag(row["started_at"], req.now)
    }</h1>
<div class="ads-row">{_status(row["status"])}{_started(row["started_by"])}
<span class="ads-lozenge">{esc(seconds_text(row["duration_s"]))}</span>
{usage}</div>
<p class="ads-lede">{esc(row["summary"] or "")}</p></header>
{error}{waiting}
<section class="ads-section"><h2>Result</h2>{view}</section>
<section class="ads-section"><h2>Inputs</h2>{inputs_html}</section>
<section class="ads-section rt-steps"><h2>Steps</h2>{"".join(steps)}</section>"""
    return _page_with_view(req, routine.title, body, has_map, routine.name)


_FRONT = re.compile(r"\A---\n.*?\n---\n", re.S)


def skill_html(text: str) -> str:
    """A ``SKILL.md`` as safe HTML: its frontmatter dropped, headings kept."""
    text = _FRONT.sub("", text)
    out, chunk = [], []

    def flush() -> None:
        if chunk:
            out.append(_markdown("\n".join(chunk)))
            chunk.clear()

    for line in text.splitlines():
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            flush()
            level = min(3, max(2, len(m.group(1))))
            out.append(f"<h{level}>{esc(m.group(2))}</h{level}>")
        else:
            chunk.append(line)
    flush()
    return "".join(out)


def _skill_page(req: Request) -> Response:
    routine = _load(req)
    if isinstance(routine, Response):
        return routine
    text = routine.skill.read_text(encoding="utf-8", errors="replace")
    body = f"""
<nav class="ads-breadcrumbs"><a href="/routines">Routines</a>
<a href="/routines/{quote(routine.name)}">{esc(routine.title)}</a></nav>
<header class="ads-header"><h1>How “{esc(routine.title)}” works</h1>
<p class="ads-lede">The routine's skill: what its scripts do and what only the manager decides.
Read-only here; the manager edits it.</p></header>
<article class="ads-card rt-skill cc-section-body">{skill_html(text)}</article>"""
    return page(req, active="routines", title=routine.title, body=body, css=ROUTINE_CSS)


def _api_run(req: Request) -> Response:
    try:
        routine = routines.load(req.match.group("name"))
    except routines.RoutineError as exc:
        return json_response({"ok": False, "error": str(exc)}, 404)
    given = {k[len("input.") :]: v for k, v in req.form.items() if k.startswith("input.")}
    try:
        run_id = routines.run_in_background(req.conn, routine, given)
    except routines.RoutineBusy as exc:
        return json_response({"ok": False, "error": str(exc)}, 409)
    except routines.RoutineError as exc:
        return json_response({"ok": False, "error": str(exc)}, 400)
    return json_response(
        {
            "ok": True,
            "run": run_id,
            "url": f"/routines/{quote(routine.name)}/runs/{quote(run_id)}",
            "judgment": routine.has_judgment,
            "mine": f"run:{run_id}",
        }
    )


def _api_status(req: Request) -> Response:
    try:
        row = routines.get_run(req.conn, req.match.group("run"))
    except routines.RoutineError as exc:
        return json_response({"ok": False, "error": str(exc)}, 404)
    if row["routine"] != req.match.group("name"):
        return json_response({"ok": False, "error": "not this routine's run"}, 404)
    return json_response(
        {
            "ok": True,
            "run": row["run_id"],
            "status": row["status"],
            "summary": row["summary"],
            "error": row["error"],
            "duration_s": row["duration_s"],
            "steps": [
                {"id": s["id"], "status": s["status"], "seconds": s.get("seconds")}
                for s in routines.steps_of(row)
            ],
        }
    )


def _badge(conn: sqlite3.Connection) -> int:
    return routines.attention_count(conn)


_NAME = r"(?P<name>[a-z0-9][a-z0-9-]{0,47})"
_RUN = r"(?P<run>\d{8}-\d{6}-[0-9a-f]{4})"
register_nav(NavItem("routines", "Routines", "/routines", 25, _badge))
register_route("GET", "/routines", _routines_page)
register_route("GET", f"/routines/{_NAME}", _routine_page)
register_route("GET", f"/routines/{_NAME}/skill", _skill_page)
register_route("GET", f"/routines/{_NAME}/runs/{_RUN}", _run_page)
register_route("POST", f"/api/routines/{_NAME}/run", _api_run)
register_route("GET", f"/api/routines/{_NAME}/runs/{_RUN}", _api_status)
register_route("POST", f"/api/routines/{_NAME}/(?P<action>pause|resume)", _api_schedule)
