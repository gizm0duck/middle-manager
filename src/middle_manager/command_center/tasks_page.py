"""The Tasks section: what the manager is tracking now, and each task's conversation.

``/tasks`` lists every active task (see :mod:`tasks`), newest activity first, with a
filter by where it stands in the left sidebar. ``/tasks/<id>`` is the same page with
that task open in the right sidebar: its facts, then the conversation between the
manager and its worker, oldest first. Read-only: nothing here changes state.
"""

from __future__ import annotations

from middle_manager.command_center import paging, shell, tasks
from middle_manager.command_center.web import (
    NavItem,
    Request,
    Response,
    esc,
    page,
    project_css,
    register_nav,
    register_route,
    time_tag,
)

_TONES = {
    "in_progress": "inprogress",
    "worker_done": "moved",
    "worker_stopped": "moved",
    "blocked": "removed",
    "needs_recovery": "removed",
    "failed": "removed",
    "delivered": "success",
}

TASKS_CSS = shell.rooms("""
.tk-list { list-style: none; margin: var(--ads-space-200) 0 0; padding: 0;
  border-top: 1px solid var(--ads-border); }
.tk-list > li { border-bottom: 1px solid var(--ads-border); }
.tk-row { display: grid; grid-template-columns: minmax(0, 1fr) 150px 220px 110px;
  gap: 2px 24px; align-items: baseline; padding: 12px 8px; margin: 0 -8px; }
.tk-row[aria-current="true"] { background: var(--ads-bg-selected); }
.tk-row__title { font-weight: 500; overflow-wrap: anywhere; color: var(--ads-color-text);
  text-decoration: none; }
.tk-row__title:hover { text-decoration: underline; text-decoration-thickness: 1px;
  text-underline-offset: 4px; }
.tk-row__title::before { content: attr(data-id); color: var(--ads-color-text-subtlest);
  font-weight: 400; margin-right: 8px; font-variant-numeric: tabular-nums; }
.tk-row__project { color: var(--hue, var(--ads-color-text-subtle)); }
.tk-row__when { color: var(--ads-color-text-subtle); text-align: right; }
.tk-row__facts, .tk-row__note { grid-column: 1 / -1; font-size: 13px; line-height: 18px;
  color: var(--ads-color-text-subtle); overflow-wrap: anywhere; }
.tk-row__facts code { font-size: 12px; }
.tk-row__note { color: var(--ads-color-text); }
.tk-facts { display: grid; grid-template-columns: 110px 1fr; gap: 6px 16px; margin: 14px 0 0;
  font-size: 13px; line-height: 18px; }
.tk-facts dt { color: var(--ads-color-text-subtle); }
.tk-facts dd { margin: 0; overflow-wrap: anywhere; }
.tk-side__title { font-size: 18px !important; line-height: 24px !important; }
.tk-talk { list-style: none; margin: 8px 0 0; padding: 0; }
.tk-talk > li { padding: 12px 0; border-top: 1px solid var(--ads-border); }
.tk-msg__head { display: flex; flex-wrap: wrap; gap: 0 8px; align-items: baseline;
  font-size: 13px; line-height: 18px; color: var(--ads-color-text-subtle); }
.tk-who { font-weight: 600; color: var(--ads-color-text); }
.tk-msg--system .tk-who { font-weight: 400; color: var(--ads-color-text-subtle); }
.tk-msg--system .tk-msg__body { color: var(--ads-color-text-subtle); font-size: 13px; }
.tk-msg--worker { padding-left: 16px !important; }
.tk-msg__head time { margin-left: auto; }
.tk-msg__body { margin-top: 4px; overflow-wrap: anywhere; }
.tk-msg__body > :first-child { margin-top: 0; }
.tk-msg__body > :last-child { margin-bottom: 0; }
.tk-msg__body .ads-eyebrow { margin: 10px 0 2px; }
.tk-fold > summary { cursor: pointer; width: fit-content; padding: 4px 0; font-size: 13px;
  color: var(--ads-color-link); }
.tk-pre { white-space: pre-wrap; font: inherit; font-size: 13px; line-height: 19px;
  margin: 6px 0 0; padding: 10px 12px; background: var(--ads-surface-sunken); }
@media (max-width: room(1100)) {
  .tk-row { grid-template-columns: minmax(0, 1fr) auto; }
  .tk-row__project, .tk-row__state { grid-column: 1 / -1; }
  .tk-row__when { grid-area: 1 / 2; }
}
""")


def _lozenge(status: str) -> str:
    tone = _TONES.get(status, "")
    cls = f" ads-lozenge--{tone}" if tone else ""
    return f'<span class="ads-lozenge{cls}">{esc(tasks.status_words(status))}</span>'


def _worker(provider: str | None, model: str | None) -> str:
    return " · ".join(str(v) for v in (provider, model) if v) or "worker not recorded"


def _pr_link(url: str | None, text: str = "pull request") -> str:
    if not url:
        return ""
    return f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>'


def _query(show: str | None) -> str:
    return f"?show={esc(show)}" if show else ""


def _row(t: tasks.ActiveTask, req: Request, show: str | None, current: int | None) -> str:
    project = f' data-project="{esc(t.repo)}"' if t.repo else ""
    facts = [esc(_worker(t.provider, t.model))] if (t.provider or t.model) else []
    if t.branch:
        facts.append(f"<code>{esc(t.branch)}</code>")
    if t.pr_url:
        facts.append(_pr_link(t.pr_url))
    note = f'<div class="tk-row__note">{esc(t.note)}</div>' if t.note else ""
    selected = ' aria-current="true"' if t.id == current else ""
    return (
        f'<li><div class="tk-row"{project}{selected} data-task="{t.id}">'
        f'<a class="tk-row__title" data-id="{t.id}" href="/tasks/{t.id}{_query(show)}">'
        f"{esc(t.title)}</a>"
        f'<span class="tk-row__project">{esc(t.repo or "")}</span>'
        f'<span class="tk-row__state">{_lozenge(t.status)}</span>'
        f'<span class="tk-row__when">{time_tag(t.last_activity, req.now)}</span>'
        f'<div class="tk-row__facts">{" · ".join(facts)}</div>{note}</div></li>'
    )


def _filters(active: list[tasks.ActiveTask], show: str | None, current: int | None) -> shell.Side:
    counts: dict[str, int] = {}
    for t in active:
        key = tasks.group_of(t.status)
        if key:
            counts[key] = counts.get(key, 0) + 1
    base = f"/tasks/{current}" if current else "/tasks"
    items = [(base, "Everything active", f"{len(active)} tasks", show is None)]
    for key, label, _statuses in tasks.GROUPS:
        items.append((f"{base}?show={key}", label, f"{counts.get(key, 0)}", show == key))
    note = "Closed, cancelled and merged work is in History."
    side = shell.rail("Show", items, note)
    return shell.Side("Show tasks", side)


def _item_html(item: tasks.Item, req: Request) -> str:
    body = item.body
    if item.fold or item.size > tasks.FOLD_CHARS:
        what = {"Brief": "the brief", "Final report": "the final report"}.get(item.label, "all")
        hint = f": {esc(item.summary)}" if item.summary else ""
        body = f'<details class="tk-fold"><summary>Show {what}{hint}</summary>{body}</details>'
    return (
        f'<li class="tk-msg tk-msg--{item.speaker.lower()}" data-speaker="{esc(item.speaker)}">'
        f'<div class="tk-msg__head"><span class="tk-who">{esc(item.speaker)}</span>'
        f"<span>{esc(item.label)}</span>{time_tag(item.at, req.now)}</div>"
        f'<div class="tk-msg__body">{body}</div></li>'
    )


def _detail(req: Request, task_id: int) -> shell.Side | None:
    row = req.conn.execute(
        "SELECT t.*, r.name AS repo_name FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id "
        "WHERE t.id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    from middle_manager.command_center import history

    facts = [("Status", _lozenge(str(row["status"])))]
    if row["repo_name"]:
        facts.append(("Project", esc(row["repo_name"])))
    worker = _worker(row["provider"], row["model"])
    if row["reasoning"]:
        worker += f", {row['reasoning']} reasoning"
    facts.append(("Worker", esc(worker)))
    if row["branch"]:
        facts.append(("Branch", f"<code>{esc(row['branch'])}</code>"))
    url = history.pull_request_url(req.conn, task_id)
    if url:
        facts.append(("Pull request", _pr_link(url, url)))
    facts.append(("Started", time_tag(row["created_at"], req.now)))
    facts.append(("Task", f'{task_id}, <a href="/history/task/{task_id}">full record</a>'))
    rows = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts)
    said = tasks.conversation(req.conn, task_id)
    if said:
        talk = f'<ol class="tk-talk">{"".join(_item_html(i, req) for i in said)}</ol>'
    else:
        talk = '<p class="ads-muted">Nothing has been said about this task yet.</p>'
    body = (
        f'<h2 class="tk-side__title">{esc(row["title"])}</h2><dl class="tk-facts">{rows}</dl>'
        f'<h2>Conversation</h2><section aria-label="Conversation">{talk}</section>'
    )
    return shell.Side("The task and its conversation", body, overlay=True)


_SCRIPT = r"""
(function () {
  // A task was picked: show its conversation, even where the sidebar covers the page.
  if (document.querySelector('.cc-side--right') && window.mm && mm.side) mm.side.open('right');
})();
"""


def _tasks_view(req: Request, current: int | None) -> Response:
    show = req.query.get("show") or None
    if show not in {key for key, _l, _s in tasks.GROUPS}:
        show = None
    active = tasks.active(req.conn)
    shown = [t for t in active if show is None or tasks.group_of(t.status) == show]
    right = None
    if current is not None:
        right = _detail(req, current)
        if right is None:
            from middle_manager.command_center.pages import _not_found

            return _not_found(req, "tasks", "There is no task with that number.")
    if shown:
        at = next((n for n, t in enumerate(shown) if t.id == current), None)
        cut = paging.paged(req, shown, at=at)
        rows = "".join(_row(t, req, show, current) for t in cut.items)
        listing = f'<ul class="tk-list">{rows}</ul>{paging.nav(req, cut)}'
    elif active:
        listing = """<section class="ads-empty"><h2>Nothing here right now</h2>
<p>No active task is in this state.</p></section>"""
    else:
        listing = """<section class="ads-empty"><h2>No active tasks</h2>
<p>Every task the manager dispatches shows here until it is closed or merged.</p></section>"""
    body = f"""
<header class="ads-header"><h1>Tasks</h1>
<p class="ads-lede">Every task the manager is tracking, newest activity first. Open one to read
its conversation with the worker.</p></header>{listing}"""
    return page(
        req,
        active="tasks",
        title="Tasks",
        body=body,
        css=TASKS_CSS + project_css(req.conn),
        script=_SCRIPT,
        left=_filters(active, show, current),
        right=right,
    )


def _tasks_page(req: Request) -> Response:
    return _tasks_view(req, None)


def _task_page(req: Request) -> Response:
    return _tasks_view(req, int(req.match.group("id")))


register_nav(NavItem("tasks", "Tasks", "/tasks", 12))
register_route("GET", "/tasks", _tasks_page)
register_route("GET", r"/tasks/(?P<id>\d{1,9})", _task_page)
