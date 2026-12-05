"""The Workstreams section: every piece of work in one list, and a message box to the manager.

``/workstreams`` lists open work no workstream holds yet (*Unsorted*), then the
active workstreams, then the inactive ones (collapsed) and the retired ones
(collapsed), with a message box for anything that is not about one workstream.
``/workstreams/<key>`` shows one: its summary, every task with its status, every
in-app item as a link to its own page, the outside links, and its message thread.
What is active is worked out in :mod:`workstreams`, never stored.

``POST /api/workstreams/message`` (``text``, and ``workstream`` for a message from a
workstream's page) records the message and raises ``app_message``; the server has
already checked the Host, the Origin and the token. Everything shown is escaped.
"""

from __future__ import annotations

import json
from urllib.parse import quote

from middle_manager.command_center import changes, shell, tasks, wake, workstreams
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

PATH = "/workstreams"
#: A stack of three layers: the work, grouped.
ICON = "M8 1.75 14.25 5 8 8.25 1.75 5zM1.75 8 8 11.25 14.25 8M1.75 11 8 14.25 14.25 11"

_TONES = {
    "in_progress": "inprogress",
    "requested": "inprogress",
    "worker_done": "moved",
    "worker_stopped": "moved",
    "blocked": "removed",
    "needs_recovery": "removed",
    "failed": "removed",
    "delivered": "success",
}

_KIND_WORDS = {
    "run": "Run",
    "todo": "To-do",
    "doc": "Write-up",
    "map": "Map",
    "routine": "Routine",
    "card": "Card",
    "inbox": "Mention",
    "note": "Note",
    "task": "Task",
}

WS_CSS = shell.rooms("""
.ws-group { margin-top: var(--ads-space-400); }
.ws-group > h2, .ws-group > summary { font-size: 16px; line-height: 24px; font-weight: 600; }
.ws-group > summary { cursor: pointer; width: fit-content; }
.ws-group__note { color: var(--ads-color-text-subtle); font-size: 13px; margin: 2px 0 0; }
.ws-list { list-style: none; margin: var(--ads-space-150) 0 0; padding: 0;
  border-top: 1px solid var(--ads-border); }
.ws-list > li { border-bottom: 1px solid var(--ads-border); padding: 12px 0; }
.ws-row { display: grid; grid-template-columns: minmax(0, 1fr) 140px; gap: 2px 24px;
  align-items: baseline; }
.ws-row__title { font-weight: 500; color: var(--ads-color-text); text-decoration: none;
  overflow-wrap: anywhere; }
.ws-row__title:hover { text-decoration: underline; text-underline-offset: 4px; }
.ws-row__when { color: var(--ads-color-text-subtle); text-align: right; font-size: 13px; }
.ws-row__summary, .ws-row__counts { grid-column: 1 / -1; font-size: 13px; line-height: 18px;
  color: var(--ads-color-text-subtle); overflow-wrap: anywhere; }
.ws-row__summary { color: var(--ads-color-text); }
.ws-summary { white-space: pre-wrap; overflow-wrap: anywhere; margin: 8px 0 0; }
.ws-items { list-style: none; margin: 8px 0 0; padding: 0; }
.ws-items > li { display: grid; grid-template-columns: 90px minmax(0, 1fr) auto; gap: 2px 16px;
  align-items: baseline; padding: 8px 0; border-top: 1px solid var(--ads-border); }
.ws-items__kind { color: var(--ads-color-text-subtle); font-size: 13px; }
.ws-items__label { overflow-wrap: anywhere; }
.ws-items__state { color: var(--ads-color-text-subtle); font-size: 13px; text-align: right; }
.ws-items__state--open { color: var(--ads-color-text); font-weight: 500; }
.ws-thread { list-style: none; margin: 8px 0 0; padding: 0; }
.ws-thread > li { padding: 12px 0; border-top: 1px solid var(--ads-border); }
.ws-msg__head { display: flex; flex-wrap: wrap; gap: 0 8px; align-items: baseline;
  font-size: 13px; line-height: 18px; color: var(--ads-color-text-subtle); }
.ws-msg__head time { margin-left: auto; }
.ws-who { font-weight: 600; color: var(--ads-color-text); }
.ws-msg__body { margin-top: 4px; white-space: pre-wrap; overflow-wrap: anywhere; }
.ws-reply { margin: 10px 0 0 16px; padding-left: 12px; border-left: 2px solid var(--ads-border); }
.ws-compose { margin-top: var(--ads-space-200); }
@media (max-width: room(700)) {
  .ws-items > li { grid-template-columns: minmax(0, 1fr); }
  .ws-items__state { text-align: left; }
  .ws-row { grid-template-columns: minmax(0, 1fr); }
  .ws-row__when { text-align: left; }
}
""")

_SCRIPT = r"""
(function () {
  Array.prototype.forEach.call(document.querySelectorAll('[data-ws-message]'), function (f) {
    var status = f.querySelector('.ads-form__status');
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var text = f.querySelector('textarea').value.trim();
      if (!text) { status.textContent = 'Write a message first.'; return; }
      var button = f.querySelector('button');
      button.disabled = true;
      var data = { text: text };
      if (f.dataset.workstream) data.workstream = f.dataset.workstream;
      mm.post('/api/workstreams/message', data).then(function (r) {
        if (!r.ok) { status.textContent = r.error || 'That did not go through.';
          button.disabled = false; return; }
        mm.flash('Message sent. The manager picks it up at its next check and replies here.');
        location.hash = 'messages';
        location.reload();
      });
    });
  });
})();
"""


def _lozenge(status: str) -> str:
    tone = _TONES.get(status, "")
    cls = f" ads-lozenge--{tone}" if tone else ""
    return f'<span class="ads-lozenge{cls}">{esc(tasks.status_words(status))}</span>'


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def _href(key: str) -> str:
    return f"{PATH}/{quote(key, safe='')}"


def _counts(ws: workstreams.Workstream) -> str:
    parts = []
    if ws.tasks:
        parts.append(f"{_plural(len(ws.tasks), 'task')} ({ws.open_tasks} open)")
    others = len(ws.items)
    if others:
        open_ = sum(1 for i in ws.items if i.open)
        parts.append(f"{_plural(others, 'item')} ({open_} open)")
    if ws.links:
        parts.append(_plural(len(ws.links), "link"))
    if ws.messages:
        waiting = sum(1 for m in ws.messages if not m.replied_at)
        said = _plural(len(ws.messages), "message")
        parts.append(f"{said} ({waiting} waiting on the manager)" if waiting else said)
    return " · ".join(parts) or "nothing linked yet"


def _row(ws: workstreams.Workstream, req: Request) -> str:
    summary = workstreams.clip(ws.summary, 240)
    return (
        f'<li><div class="ws-row" data-workstream="{esc(ws.key)}">'
        f'<a class="ws-row__title" href="{esc(_href(ws.key))}">{esc(ws.title)}</a>'
        f'<span class="ws-row__when">{time_tag(ws.last_activity, req.now)}</span>'
        + (f'<div class="ws-row__summary">{esc(summary)}</div>' if summary else "")
        + f'<div class="ws-row__counts">{esc(_counts(ws))}</div></div></li>'
    )


def _task_li(t: workstreams.TaskLine, req: Request) -> str:
    repo = f" · {esc(t.repo)}" if t.repo else ""
    return (
        f'<li data-task="{t.id}"><span class="ws-items__kind">Task {t.id}</span>'
        f'<span class="ws-items__label"><a href="/tasks/{t.id}">{esc(t.title)}</a>{repo}</span>'
        f'<span class="ws-items__state">{_lozenge(t.status)} {time_tag(t.at, req.now)}</span></li>'
    )


def _item_li(i: workstreams.Item, req: Request) -> str:
    label = esc(i.label)
    if i.href:
        label = f'<a href="{esc(i.href)}">{label}</a>'
    cls = " ws-items__state--open" if i.open else ""
    when = f" · {time_tag(i.at, req.now)}" if i.at else ""
    return (
        f'<li data-kind="{esc(i.kind)}" data-ref="{esc(i.ref)}">'
        f'<span class="ws-items__kind">{esc(_KIND_WORDS.get(i.kind, i.kind))}</span>'
        f'<span class="ws-items__label">{label}</span>'
        f'<span class="ws-items__state{cls}">{esc(i.state)}{when}</span></li>'
    )


def _link_li(url: str, label: str) -> str:
    if workstreams.safe_url(url):
        shown = f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(label)}</a>'
    else:
        shown = esc(label)
    host = ""
    if label != url:
        host = f'<span class="ws-items__state">{esc(url)}</span>'
    return (
        f'<li><span class="ws-items__kind">Link</span>'
        f'<span class="ws-items__label">{shown}</span>{host}</li>'
    )


def _thread(messages: list[workstreams.Message], req: Request) -> str:
    if not messages:
        return '<p class="ads-muted">No messages yet.</p>'
    lis = []
    for m in messages:
        if m.state == "replied":
            state = '<span class="ads-lozenge ads-lozenge--success">Replied</span>'
        elif m.state == "seen":
            state = '<span class="ads-lozenge ads-lozenge--inprogress">Seen by the manager</span>'
        else:
            state = '<span class="ads-lozenge">Sent, not seen yet</span>'
        reply = ""
        if m.replied_at:
            said = m.reply or "Handled, without a reply."
            reply = (
                '<div class="ws-reply" data-reply>'
                '<div class="ws-msg__head"><span class="ws-who">Manager</span>'
                f"{time_tag(m.replied_at, req.now)}</div>"
                f'<div class="ws-msg__body">{esc(said)}</div></div>'
            )
        lis.append(
            f'<li class="ws-msg" data-message="{m.id}" data-state="{m.state}">'
            '<div class="ws-msg__head"><span class="ws-who">You</span>'
            f"{state}{time_tag(m.sent_at, req.now)}</div>"
            f'<div class="ws-msg__body">{esc(m.text)}</div>{reply}</li>'
        )
    return f'<ol class="ws-thread">{"".join(lis)}</ol>'


def _compose(key: str | None, label: str) -> str:
    data = f' data-workstream="{esc(key)}"' if key else ""
    field_id = "ws-message"
    return (
        f'<form class="ads-form ws-compose" data-ws-message{data}>'
        f'<label class="ads-label" for="{field_id}">{esc(label)}</label>'
        f'<textarea class="ads-textarea" id="{field_id}" rows="3" '
        f'maxlength="{workstreams.MAX_MESSAGE}"></textarea>'
        '<div class="ads-form__actions"><button type="submit" class="ads-btn ads-btn--primary">'
        'Send to the manager</button></div><p class="ads-form__status" role="status"></p></form>'
    )


def _unsorted_html(u: workstreams.Unsorted, req: Request) -> str:
    if not u:
        return ""
    lis = "".join(_task_li(t, req) for t in u.tasks) + "".join(_item_li(i, req) for i in u.items)
    return (
        '<section class="ws-group" aria-labelledby="ws-unsorted" data-group="unsorted">'
        '<h2 id="ws-unsorted">Unsorted</h2>'
        '<p class="ws-group__note">Open work no workstream holds yet. The manager files it '
        f'at its next check.</p><ul class="ws-items">{lis}</ul></section>'
    )


def _list_page(req: Request) -> Response:
    ctx = workstreams.Context(req.conn, req.now)
    every = workstreams.all_workstreams(ctx)
    active = [w for w in every if w.active]
    inactive = [w for w in every if not w.active and not w.retired]
    retired = [w for w in every if w.retired]
    parts = [_unsorted_html(workstreams.unsorted(ctx), req)]
    if active:
        rows = "".join(_row(w, req) for w in active)
        parts.append(
            '<section class="ws-group" aria-labelledby="ws-active" data-group="active">'
            f'<h2 id="ws-active">Active ({len(active)})</h2><ul class="ws-list">{rows}</ul>'
            "</section>"
        )
    elif not every:
        parts.append(
            '<section class="ads-empty"><h2>No workstreams yet</h2><p>The manager groups the '
            "work into workstreams as it goes: each task, run, write-up and link it finds "
            "lands in one. Nothing for you to set up.</p></section>"
        )
    else:
        parts.append(
            '<section class="ws-group" data-group="active"><h2>Active (0)</h2>'
            '<p class="ws-group__note">Nothing is moving right now.</p></section>'
        )
    quiet = f"Nothing open, and nothing new in the last {workstreams.RECENT_DAYS} days."
    for name, label, group, note in (
        ("inactive", "Inactive", inactive, quiet),
        ("retired", "Retired", retired, "The manager marked these as over."),
    ):
        if group:
            rows = "".join(_row(w, req) for w in group)
            parts.append(
                f'<details class="ws-group" data-group="{name}"><summary>{label} '
                f'({len(group)})</summary><p class="ws-group__note">{esc(note)}</p>'
                f'<ul class="ws-list">{rows}</ul></details>'
            )
    general = workstreams.messages(req.conn, None)[-workstreams.GENERAL_THREAD :]
    parts.append(
        '<section class="ws-group" id="messages" aria-labelledby="ws-messages">'
        '<h2 id="ws-messages">Message the manager</h2>'
        '<p class="ws-group__note">For anything that is not about one workstream. Open a '
        "workstream to message about it.</p>"
        f"{_compose(None, 'Your message')}{_thread(general, req)}</section>"
    )
    body = (
        '<header class="ads-header"><h1>Workstreams</h1>'
        '<p class="ads-lede">Everything the manager is working on with you, grouped by '
        "piece of work: active first. The manager keeps this list current; open one for "
        "its tasks, links and a message thread.</p></header>" + "".join(parts)
    )
    return page(
        req, active="workstreams", title="Workstreams", body=body, css=WS_CSS, script=_SCRIPT
    )


def _detail_page(req: Request) -> Response:
    key = req.match.group("key")
    ctx = workstreams.Context(req.conn, req.now)
    ws = workstreams.get(ctx, key)
    if ws is None:
        from middle_manager.command_center.pages import _not_found

        return _not_found(req, "workstreams", "There is no workstream with that key.")
    if ws.retired:
        state = '<span class="ads-lozenge">Retired</span>'
    elif ws.active:
        state = '<span class="ads-lozenge ads-lozenge--inprogress">Active</span>'
    else:
        state = '<span class="ads-lozenge">Inactive</span>'
    summary = (
        f'<p class="ws-summary">{esc(ws.summary)}</p>'
        if ws.summary
        else '<p class="ads-muted">No summary yet.</p>'
    )
    sections = []
    if ws.tasks:
        lis = "".join(_task_li(t, req) for t in ws.tasks)
        sections.append(
            f'<section class="ws-group" aria-labelledby="ws-tasks"><h2 id="ws-tasks">Tasks '
            f'({ws.open_tasks} open of {len(ws.tasks)})</h2><ul class="ws-items">{lis}</ul>'
            "</section>"
        )
    if ws.items:
        lis = "".join(_item_li(i, req) for i in ws.items)
        sections.append(
            '<section class="ws-group" aria-labelledby="ws-items"><h2 id="ws-items">In the app'
            f'</h2><ul class="ws-items">{lis}</ul></section>'
        )
    if ws.links:
        lis = "".join(_link_li(u, label) for u, label in ws.links)
        sections.append(
            '<section class="ws-group" aria-labelledby="ws-links"><h2 id="ws-links">Links</h2>'
            f'<ul class="ws-items">{lis}</ul></section>'
        )
    if not (ws.tasks or ws.items or ws.links):
        sections.append('<p class="ads-muted ws-group">Nothing is linked to it yet.</p>')
    sections.append(
        '<section class="ws-group" id="messages" aria-labelledby="ws-messages">'
        '<h2 id="ws-messages">Messages</h2>'
        f"{_thread(ws.messages, req)}{_compose(ws.key, 'Message the manager about this')}"
        "</section>"
    )
    body = (
        f'<p class="ads-small"><a href="{PATH}">All workstreams</a></p>'
        f'<header class="ads-header"><h1>{esc(ws.title)}</h1><p class="ads-lede">{state} '
        f"Last activity {time_tag(ws.last_activity, req.now)}.</p></header>"
        f"{summary}{''.join(sections)}"
    )
    return page(req, active="workstreams", title=ws.title, body=body, css=WS_CSS, script=_SCRIPT)


def _message(req: Request) -> Response:
    key = (req.form.get("workstream") or "").strip() or None
    try:
        request_id = workstreams.send_message(req.conn, req.form.get("text", ""), key)
    except workstreams.WorkstreamError as exc:
        return json_response({"ok": False, "error": str(exc)}, 409)
    return json_response({"ok": True, "request": request_id})


def _reply_events(conn, floor: str) -> list[changes.Event]:
    """The manager's reply to a message sent from the app."""
    out = []
    for r in conn.execute(
        "SELECT id, payload, handled_at, handled_note FROM app_requests "
        "WHERE kind = ? AND handled_at >= ?",
        (wake.APP_MESSAGE, floor),
    ).fetchall():
        at = changes.second(r["handled_at"])
        if at is None:
            continue
        try:
            key = json.loads(r["payload"] or "{}").get("workstream")
        except ValueError:
            key = None
        link = (_href(key) if key else PATH) + "#messages"
        title = "The manager replied to your message"
        if r["handled_note"]:
            title += f": {workstreams.clip(r['handled_note'], 80)}"
        out.append(
            changes.Event(
                key=f"reply:message:{r['id']}",
                kind="reply",
                title=title,
                link=link,
                at=at,
                ref=f"reply:message:{r['id']}",
            )
        )
    return out


def _reply_latest(conn) -> str | None:
    row = conn.execute(
        "SELECT MAX(handled_at) FROM app_requests WHERE kind = ?", (wake.APP_MESSAGE,)
    ).fetchone()
    return row[0] if row else None


_KEY = r"(?P<key>[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
register_nav(NavItem("workstreams", "Workstreams", PATH, 11, icon=ICON))
register_route("GET", PATH, _list_page)
register_route("GET", f"{PATH}/{_KEY}", _detail_page)
register_route("POST", "/api/workstreams/message", _message)
changes.register_source(changes.Source("messages", _reply_latest, _reply_events))
