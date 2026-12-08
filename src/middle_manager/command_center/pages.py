"""The Command Center's four sections: Your desk (home), Replies, Proposals and History.

Each section registers its nav entry and its routes with :mod:`web`; a later
section (Maps, Routines) does the same from its own module, imported at the end
of this file.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from typing import Any
from urllib.parse import quote, urlencode

from middle_manager import deck, deck_page, markdown_render, merge_card
from middle_manager.command_center import (
    annotate,
    answered,
    changes,
    deck_drafts,
    docs,
    history,
    home,
    inbox,
    paging,
    shell,
    wake,
)
from middle_manager.command_center.web import (
    NavItem,
    Request,
    Response,
    esc,
    json_response,
    nav_counts,
    page,
    project_css,
    register_nav,
    register_route,
    time_tag,
    when,
)

# --------------------------------------------------------------------------- Your desk


def answer_card(
    conn: sqlite3.Connection,
    key: str,
    *,
    action: str,
    value: str | None = None,
    written: str | None = None,
    note: str | None = None,
    revision: str | None = None,
) -> tuple[deck.Card, deck.Outcome, str, int]:
    """Answer a card the way ``mm deck answer`` does, and raise the event that wakes the manager.

    ``revision`` is the version of the card the page showed; an answer to an older one
    is refused (:class:`deck.CardChanged`).
    """
    kw: dict[str, Any] = {}
    if action == "answer":
        kw["value"] = value
    elif action == "written":
        kw["written"] = written
    card, outcome, next_step = deck.answer(
        conn, key, action=action, note=note, revision=revision, **kw
    )
    said = {
        "answer": f"“{outcome.label}”",
        "written": f"“{outcome.written}”",
        "decline": "declined",
        "put_aside": "put aside",
    }[action]
    request_id = wake.raise_request(
        conn,
        kind=wake.CARD_ANSWERED,
        subject=f"Card “{card.title}”: {said}",
        summary=f"next: {next_step}",
        ack='mm app ack {id} --note "<what you did, in plain words>"',
        payload={
            "card": card.key,
            "action": action,
            "answer": outcome.answer,
            "written": outcome.written,
            "note": outcome.note,
            "decision_id": outcome.decision_id,
            "next_step": next_step,
        },
        run_id=card.run_id,
        task_id=card.task_id,
    )
    with contextlib.suppress(OSError):
        deck_page.write(conn)  # the static fallback stays current
    return card, outcome, next_step, request_id


_DECK_FOOTER = """
  <footer class="ads-subtlest ads-small">
    <kbd>[</kbd> and <kbd>]</kbd> move between cards; <kbd>1</kbd>&ndash;<kbd>9</kbd> pick an
    option. Nothing is sent until you submit: your answers stay drafts in this browser.
  </footer>"""


#: The desk's empty state, in the manager's voice, over the project colors.
_DESK_EMPTY = """
  <section class="cc-desk-empty" aria-label="Cards">
    <div class="cc-bands" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i></div>
    <p><strong>Nothing on your desk.</strong> I've got it.</p>
  </section>"""

#: The desk's list, in the order the user should take it. A group with no cards is left out.
_GROUPS = (
    "A worker is waiting",
    "Decide first",
    "Pick an answer",
    "Write an answer",
    "Put aside",
)


def _group_of(card: deck.Card) -> str:
    if card.status == "put_aside":
        return "Put aside"
    if card.blocks_worker:
        return "A worker is waiting"
    if card.details.first:
        return "Decide first"
    return "Pick an answer" if card.options else "Write an answer"


def _desk_row(at: int, card: deck.Card, now: Any) -> str:
    """One question in the list; picking it opens its card in the sidebar."""
    project = f' data-project="{esc(card.repo)}"' if card.repo else ""
    fact = card.details.why_now or deck_page.age_text(card, now)
    topic = card.repo or ("To-do" if card.kind == "todo" else deck.kind_of(card).label)
    return (
        f'<li><button type="button" class="cc-q" data-card-row="{esc(card.key)}" '
        f'data-at="{at}"{project}><span class="cc-q__topic">'
        f"{esc(topic)}</span>"
        f'<span class="cc-q__title">{esc(deck.heading(card.title))}</span>'
        f'<span class="cc-q__fact" data-fact="{esc(fact)}">{esc(fact)}</span></button></li>'
    )


def _desk_list(cards: list[deck.Card], now: Any) -> str:
    groups: dict[str, list[str]] = {g: [] for g in _GROUPS}
    for at, card in enumerate(cards):
        groups[_group_of(card)].append(_desk_row(at, card, now))
    return "".join(
        f'<h2 class="cc-home-h">{esc(g)}</h2><ul class="cc-qs">{"".join(rows)}</ul>'
        for g, rows in groups.items()
        if rows
    )


_NUMBERS = (
    "No",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
    "Ten",
    "Eleven",
    "Twelve",
)


def _desk_heading(waiting: int) -> str:
    if not waiting:
        return "Nothing needs you"
    n = _NUMBERS[waiting] if waiting < len(_NUMBERS) else str(waiting)
    return f"{n} {'question needs' if waiting == 1 else 'questions need'} you"


def _deck_page(req: Request) -> Response:
    """Home: the questions (the deck) and the open one beside them, then the rest of the work."""
    cards = deck.open_cards(req.conn)
    waiting = sum(1 for c in cards if c.status == "open")
    aside = len(cards) - waiting
    ready = sum(1 for c in cards if c.status == "open" and c.options)
    count = f"{waiting} waiting"
    if ready:
        count += f", {ready} with choices ready"
    if aside:
        count += f", {aside} put aside"
    body = f"""
<div class="cc-home">
  <section class="cc-desk" aria-labelledby="cc-desk-title">
    <div class="cc-desk__head"><div><h1 id="cc-desk-title">{esc(_desk_heading(waiting))}</h1>
      <p>{esc(count)}</p>{home.since_html(req.conn, req.now)}</div>
    {answered.deck_tabs(req.conn, "waiting")}</div>
    {_desk_list(cards, req.now) if cards else _DESK_EMPTY}
    {answered.pickup_line(req)}
  </section>
  {home.lanes_html(req.conn, req.now)}
  {home.live_operations_html(req.conn, req.now)}
</div>"""
    side = (
        shell.Side(
            "The open question",
            deck_page.stack_html(cards, req.now, footer=_DECK_FOOTER, app=True),
            overlay=True,
        )
        if cards
        else None
    )
    return page(
        req,
        active="deck",
        title="Your desk",
        body=body,
        css=deck_page.css() + answered.ANSWERED_CSS + home.HOME_CSS + project_css(req.conn),
        script=home.DESK_SCRIPT
        + deck_page.PAGER_SCRIPT
        + deck_drafts.deck_script(answered.anchor_href(""), answered.PATH),
        right=side,
    )


def _deck_answer(req: Request) -> Response:
    f = req.form
    action = f.get("action", "answer")
    if action not in deck.ACTIONS:
        return json_response({"ok": False, "error": "unknown action"}, 400)
    try:
        card, outcome, _next, request_id = answer_card(
            req.conn,
            f.get("key", ""),
            action=action,
            value=f.get("value"),
            written=f.get("written"),
            note=f.get("note"),
            revision=f.get("revision"),
        )
    except deck.CardError as exc:
        changed = isinstance(exc, deck.CardChanged)
        return json_response({"ok": False, "error": str(exc), "changed": changed}, 409)
    return json_response(
        {"ok": True, "card": card.key, "decision_id": outcome.decision_id, "request": request_id}
    )


def _deck_answers(req: Request) -> Response:
    """Send several finished drafts at once; each is answered on its own, like one answer.

    ``answers`` is a JSON list of ``{key, action, value, written, note, revision}``. The
    reply says, per card, whether it went through, so a failed one stays a draft;
    ``changed`` marks one refused because the card was revised after the page loaded.
    """
    try:
        items = json.loads(req.form.get("answers", ""))
    except ValueError:
        return json_response({"ok": False, "error": "answers must be a JSON list"}, 400)
    if not isinstance(items, list) or not items:
        return json_response({"ok": False, "error": "answers must be a JSON list"}, 400)
    if len(items) > deck_drafts.MAX_BATCH:
        return json_response(
            {"ok": False, "error": f"at most {deck_drafts.MAX_BATCH} answers at once"}, 400
        )
    results = []
    for item in items:
        if not isinstance(item, dict):
            results.append({"key": "", "ok": False, "error": "not an answer"})
            continue
        key = str(item.get("key") or "")
        action = str(item.get("action") or "")
        if action not in deck.ACTIONS:
            results.append({"key": key, "ok": False, "error": "unknown action"})
            continue

        try:
            card, outcome, _next, request_id = answer_card(
                req.conn,
                key,
                action=action,
                value=_text(item, "value"),
                written=_text(item, "written"),
                note=_text(item, "note"),
                revision=_text(item, "revision"),
            )
        except deck.CardError as exc:
            changed = isinstance(exc, deck.CardChanged)
            results.append({"key": key, "ok": False, "error": str(exc), "changed": changed})
            continue
        results.append(
            {
                "key": card.key,
                "ok": True,
                "decision_id": outcome.decision_id,
                "request": request_id,
            }
        )
    ok = all(r["ok"] for r in results)
    return json_response({"ok": ok, "results": results})


def _text(item: dict[str, Any], name: str) -> str | None:
    value = item.get(name)
    return None if value is None else str(value)


def _waiting(conn: sqlite3.Connection) -> int:
    return deck.waiting_count(conn)


register_nav(NavItem("deck", "Your desk", "/", 10, _waiting))
register_route("GET", "/", _deck_page)
register_route("POST", "/api/deck/answer", _deck_answer)
register_route("POST", "/api/deck/answers", _deck_answers)


# --------------------------------------------------------------------------- Replies


def _connection_message(req: Request) -> str:
    st = inbox.status(req.conn, req.check_minutes, now=req.now)
    synced = (
        f"Last checked {when(st['synced_at'], req.now)}."
        if st["synced_at"]
        else "Never checked yet."
    )
    if st["state"] == "ok":
        return f'<p class="ads-subtlest ads-small" data-inbox-state="ok">{esc(synced)}</p>'
    tone = "error" if st["state"] in ("needs_auth", "error") else "warning"
    title = {
        "not_configured": "Slack isn't connected",
        "needs_auth": "Slack needs you to sign in again",
        "error": "The last Slack check failed",
        "stale": "The list may be out of date",
        "never": "Slack hasn't been checked yet",
    }[st["state"]]
    detail = f"<p class='ads-muted'>{esc(st['detail'])}</p>" if st.get("detail") else ""
    return f"""<div class="ads-message ads-message--{tone}" role="status"
     data-inbox-state="{esc(st["state"])}">
  <span class="ads-message__icon" aria-hidden="true">!</span>
  <div class="ads-message__body"><p class="ads-message__title">{esc(title)}</p>
  <p>{esc(st["instructions"] or "")}</p><p>{esc(synced)}</p>{detail}</div></div>"""


def _ago_of_ts(row: sqlite3.Row, req: Request) -> str:
    at = inbox.message_time(row["ts"])
    return time_tag(at.isoformat() if at else row["first_seen_at"], req.now)


_PHASE_WORDS = {
    "new": "",
    "drafting": "Drafting…",
    "drafted": "Draft ready",
    "sending": "Sending…",
    "sent": "Sent",
    "dropped": "Replied elsewhere",
}


def _replies_page(req: Request) -> Response:
    items = inbox.open_items(req.conn)
    if items:
        return _reply_view(req, items[0])
    listing = """<section class="ads-empty"><h2>No one is waiting on a reply</h2>
<p>Mentions that need your reply show up here after the manager's next Slack check.</p>
</section>"""
    body = f"""
<header class="ads-header">
  <h1>Replies</h1>
  <p class="ads-lede">Slack mentions waiting on your reply. Ask for a draft, edit it, and send it;
  the manager sends it from your Slack and never sends anything on its own.</p>
</header>
{_connection_message(req)}
{listing}"""
    return page(req, active="replies", title="Replies", body=body)


_REPLY_SCRIPT = r"""
(function () {
  var root = document.querySelector('[data-reply]');
  if (!root) return;
  var id = root.dataset.reply, phase = root.dataset.phase;
  var users = JSON.parse(root.dataset.users || '{}');
  var status = root.querySelector('[data-reply-status]');
  function go(url, data, flash) {
    mm.post(url, data).then(function (r) {
      if (!r.ok) { if (status) status.textContent = r.error || 'That did not go through.'; return; }
      if (flash) mm.flash(flash);
      location.reload();
    });
  }
  var ask = root.querySelector('[data-ask-draft]');
  if (ask) ask.addEventListener('click', function () {
    ask.disabled = true;
    go('/api/replies/' + encodeURIComponent(id) + '/draft', {},
       'Asked for a draft. The manager writes it on its next check.');
  });
  var form = root.querySelector('[data-send-form]');
  var box = root.querySelector('textarea[name="text"]');
  var preview = root.querySelector('[data-preview]');
  function render() {
    if (!preview || !box) return;
    preview.textContent = '';
    var re = /<@([A-Z0-9]{2,32})(?:\|([^>]{1,80}))?>/g, last = 0, m, text = box.value;
    while ((m = re.exec(text))) {
      preview.appendChild(document.createTextNode(text.slice(last, m.index)));
      var s = document.createElement('span');
      s.className = 'cc-mention'; s.title = m[1];
      s.textContent = '@' + (users[m[1]] || m[2] || m[1]);
      preview.appendChild(s);
      last = re.lastIndex;
    }
    preview.appendChild(document.createTextNode(text.slice(last)));
  }
  if (box) { box.addEventListener('input', render); render(); }
  if (form) form.addEventListener('submit', function (e) {
    e.preventDefault();
    var text = box.value.trim();
    if (!text) { status.textContent = 'There is nothing to send.'; return; }
    form.querySelector('button[type="submit"]').disabled = true;
    go('/api/replies/' + encodeURIComponent(id) + '/send', { text: text },
       'Sent to the manager to post. It shows as sent once Slack confirms.');
  });
  if (phase === 'drafting' || phase === 'sending') {
    setInterval(function () {
      fetch('/api/replies/' + encodeURIComponent(id), { credentials: 'same-origin' })
        .then(function (r) { return r.json(); })
        .then(function (j) { if (j.phase && j.phase !== phase) location.reload(); });
    }, 4000);
  }
})();
"""


_REPLY_CSS = """
.cc-thread { list-style: none; margin: 0; padding: 0; max-width: 64ch; }
.cc-thread > li { padding: 12px 0; border-bottom: 1px solid var(--ads-border); }
.cc-thread .cc-quote { color: var(--ads-color-text-subtle); }
.cc-reply__said { font-size: 18px; line-height: 27px; padding: 12px 0; }
.cc-reply .ads-section { max-width: 720px; }
.cc-reply .ads-section > h2 { font-size: 15px; line-height: 20px; }
"""


def _thread_html(row: sqlite3.Row, users: dict[str, str], req: Request) -> str:
    thread = inbox.thread_of(row)
    if not thread:
        return ""
    items = []
    for entry in thread:
        at = inbox.message_time(entry.get("ts"))
        stamp = time_tag(at.isoformat(), req.now) if at else ""
        items.append(
            f'<li><div class="cc-item__meta"><strong>{esc(entry.get("sender") or "Someone")}'
            f"</strong> {stamp}</div>"
            f'<div class="cc-quote">{inbox.render_text(str(entry.get("text") or ""), users)}'
            "</div></li>"
        )
    return f'<section aria-label="The thread"><ul class="cc-thread">{"".join(items)}</ul></section>'


def _replies_rail(req: Request, current: str) -> shell.Side:
    """Everyone who is waiting, beside the one being answered."""
    items = []
    rows = inbox.open_items(req.conn)
    here = next((n for n, row in enumerate(rows) if row["id"] == current), None)
    cut = paging.rail(req, rows, at=here)
    for row in cut.items:
        at = inbox.message_time(row["ts"])
        facts = [
            f"#{row['channel_name']}" if row["channel_name"] else "Direct message",
            wake.ago((req.now - at).total_seconds()) if at else "",
            _PHASE_WORDS.get(inbox.phase(row), ""),
        ]
        items.append(
            (
                f"/replies/{quote(row['id'])}",
                row["sender"] or "Someone",
                ", ".join(f for f in facts if f),
                row["id"] == current,
            )
        )
    note = "" if items else "No one else is waiting."
    heading = "Waiting on a reply"
    return shell.Side(heading, shell.rail(heading, items, note) + paging.nav(req, cut, heading))


def _reply_about(req: Request, row: sqlite3.Row, channel: str) -> shell.Side:
    """Where the message is from, how long it has waited, and how fresh the list is."""
    link = row["permalink"] or ""
    open_link = (
        f'<p><a href="{esc(link)}" rel="noreferrer" target="_blank">Open in Slack</a></p>'
        if link.startswith("https://")
        else ""
    )
    body = (
        f"<h2>Where</h2><p>{esc(channel)}</p>{open_link}"
        f"<h2>Waiting since</h2><p>{_ago_of_ts(row, req)}</p>"
        f"<h2>Slack</h2>{_connection_message(req)}"
    )
    return shell.Side("About this message", body, slim=True)


def _reply_page(req: Request) -> Response:
    item_id = req.match.group("id") if req.match else ""
    try:
        row = inbox.get(req.conn, item_id)
    except inbox.InboxError:
        return _not_found(req, "replies", "That mention isn't in the list any more.")
    return _reply_view(req, row)


def _reply_view(req: Request, row: sqlite3.Row) -> Response:
    """One conversation: everyone who waits, the thread and the reply, and what it is about."""
    users = inbox.users_of(row)
    phase = inbox.phase(row)
    channel = f"#{row['channel_name']}" if row["channel_name"] else "a direct message"
    if phase == "new":
        action = """<div class="ads-row"><button type="button" class="ads-btn ads-btn--primary"
  data-ask-draft>Propose a response</button></div>"""
    elif phase == "drafting":
        action = f"""<div class="ads-message ads-message--discovery" role="status">
  <div class="ads-message__body"><p class="ads-message__title">Drafting…</p>
  <p>You asked {esc(when(row["draft_requested_at"], req.now))}. The draft shows up here once the
  manager writes it.</p></div></div>"""
    elif phase == "drafted":
        action = f"""<form class="ads-form" data-send-form>
  <div class="ads-field"><span class="ads-label">Preview</span>
    <div class="cc-quote" data-preview>{inbox.render_text(row["draft"], users)}</div></div>
  <div class="ads-field"><label class="ads-label" for="reply-text">Your reply</label>
    <textarea class="ads-textarea" id="reply-text" name="text" rows="6">{
            esc(row["draft"])
        }</textarea>
    <p class="ads-help">Drafted {esc(when(row["draft_at"], req.now))}. Edit it as you like;
    the manager sends exactly this text.</p></div>
  <div class="ads-form__actions">
    <button type="submit" class="ads-btn ads-btn--primary">Send</button>
    <button type="button" class="ads-btn ads-btn--subtle" data-ask-draft>Propose another</button>
  </div></form>"""
    elif phase == "sending":
        action = f"""<div class="ads-message ads-message--discovery" role="status">
  <span class="ads-message__icon" aria-hidden="true">…</span>
  <div class="ads-message__body"><p class="ads-message__title">Sending…</p>
  <p>You sent it {esc(when(row["send_requested_at"], req.now))}; the manager posts it on its next
  check.</p><div class="cc-quote">{inbox.render_text(row["send_text"] or "", users)}</div>
  </div></div>"""
    elif phase == "sent":
        action = f"""<div class="ads-message ads-message--success" role="status">
  <span class="ads-message__icon" aria-hidden="true">&#10003;</span>
  <div class="ads-message__body"><p class="ads-message__title">Sent</p>
  <p>Posted {esc(when(row["sent_at"], req.now))}.</p>
  <div class="cc-quote">{inbox.render_text(row["send_text"] or row["draft"] or "", users)}</div>
  </div></div>"""
    else:
        action = '<p class="ads-muted">This mention was replied to outside the Command Center.</p>'
    body = f"""
<header class="ads-header"><h1>{esc(row["sender"] or "Someone")}</h1>
  <p class="ads-lede">{esc(channel)}</p></header>
{_thread_html(row, users, req)}
<article class="cc-reply" data-reply="{esc(row["id"])}" data-phase="{esc(phase)}"
         data-users="{esc(json.dumps(users))}">
  <div class="cc-quote cc-reply__said">{inbox.render_text(row["text"], users)}</div>
  <section class="ads-section"><h2>Your reply</h2>{action}
    <p class="ads-form__status" role="status" data-reply-status></p></section>
</article>"""
    return page(
        req,
        active="replies",
        title="Reply",
        body=body,
        css=_REPLY_CSS,
        script=_REPLY_SCRIPT,
        left=_replies_rail(req, row["id"]),
        right=_reply_about(req, row, channel),
    )


def _reply_json(req: Request) -> Response:
    try:
        row = inbox.get(req.conn, req.match.group("id"))
    except inbox.InboxError as exc:
        return json_response({"ok": False, "error": str(exc)}, 404)
    return json_response({"ok": True, **inbox.to_dict(row)})


def _reply_draft(req: Request) -> Response:
    try:
        request_id = inbox.request_draft(req.conn, req.match.group("id"))
    except inbox.InboxError as exc:
        return json_response({"ok": False, "error": str(exc)}, 409)
    return json_response({"ok": True, "request": request_id})


def _reply_send(req: Request) -> Response:
    try:
        request_id = inbox.request_send(req.conn, req.match.group("id"), req.form.get("text", ""))
    except inbox.InboxError as exc:
        return json_response({"ok": False, "error": str(exc)}, 409)
    return json_response({"ok": True, "request": request_id})


_ITEM = r"(?P<id>[A-Za-z0-9][A-Za-z0-9._:-]{0,127})"
register_nav(NavItem("replies", "Replies", "/replies", 20, inbox.open_count))
register_route("GET", "/replies", _replies_page)
register_route("GET", f"/replies/{_ITEM}", _reply_page)
register_route("GET", f"/api/replies/{_ITEM}", _reply_json)
register_route("POST", f"/api/replies/{_ITEM}/draft", _reply_draft)
register_route("POST", f"/api/replies/{_ITEM}/send", _reply_send)


# --------------------------------------------------------------------------- Proposals, Documents


def markdown_html(text: str) -> str:
    """A Markdown section as safe HTML: escaped, with links to the app or to https pages."""
    return docs.markdown_html(text)


def _frame(body: str, styles: str = "") -> str:
    """Manager-authored HTML in a sandboxed frame: no scripts, links open in the app.

    ``styles`` is the source page's own CSS (a full HTML page's ``<style>`` blocks),
    placed after the house stylesheet so the page looks the way it was written.
    """
    own = f"<style>{styles}</style>" if styles else ""
    doc = (
        '<!doctype html><html><head><meta charset="utf-8"><base target="_top">'
        f"<style>{deck_page.stylesheet()}\n{markdown_render.CSS}"
        "body{margin:0;background:transparent}"
        "\nbody>.cc-section-body{display:flow-root}</style>"
        f'{own}</head><body><div class="cc-section-body">{body}</div></body></html>'
    )
    return (
        '<iframe class="cc-doc-frame" sandbox="allow-same-origin '
        'allow-top-navigation-by-user-activation" title="Section content" '
        f'srcdoc="{esc(doc)}" data-autosize></iframe>'
    )


_DOC_SCRIPT = (
    "(function () {"
    + docs.FRAME_AUTOSIZE
    + r"""
  Array.prototype.forEach.call(document.querySelectorAll('[data-comment-form]'), function (f) {
    var status = f.querySelector('.ads-form__status');
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var text = f.querySelector('textarea').value.trim();
      if (!text) { status.textContent = 'Write a comment first.'; return; }
      f.querySelector('button').disabled = true;
      mm.post(f.dataset.url, { section: f.dataset.section, body: text }).then(function (r) {
        if (!r.ok) { status.textContent = r.error || 'That did not go through.';
          f.querySelector('button').disabled = false; return; }
        mm.flash('Comment sent. The manager will reply under it.');
        location.hash = f.dataset.section;
        location.reload();
      });
    });
  });
})();
"""
)

#: What each area says about itself: its heading, lede, and empty state.
_AREA_TEXT = {
    docs.PROPOSAL: (
        "Proposals",
        "Write-ups from the manager that ask for your review, section by section. Comment on "
        "any section; the manager reads it and replies under your comment. Decisions are cards "
        "on your desk.",
        "No proposals yet",
        "When the manager writes something up for you to review and comment on, it shows up here.",
    ),
    docs.DOCUMENT: (
        "Documents",
        "Briefs and overviews from the manager for you to read: meeting briefs, status "
        "overviews, research summaries. Nothing here waits on your review; click any part of "
        "one to comment on it, and the manager replies there.",
        "No documents yet",
        "When the manager writes a brief or an overview for you to read, it shows up here.",
    ),
}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def _doc_list_page(req: Request, kind: str) -> Response:
    heading, lede, empty, empty_text = _AREA_TEXT[kind]
    area = docs.area(kind)
    cut = paging.paged(req, docs.list_docs(req.conn, kind))
    rows = cut.items
    if rows:
        lis = []
        for row in rows:
            changed = len(docs.changed_since_viewed(row))
            open_comments = docs.unresolved_count(req.conn, row["id"])
            tags = []
            if row["viewed_revision"] == 0:
                tags.append('<span class="ads-lozenge ads-lozenge--new">New</span>')
            elif changed:
                what = (
                    "Changed" if kind == docs.DOCUMENT else f"{_plural(changed, 'section')} changed"
                )
                tags.append(f'<span class="ads-lozenge ads-lozenge--moved">{what}</span>')
            if open_comments:
                tags.append(
                    f'<span class="ads-lozenge">{_plural(open_comments, "open comment")}</span>'
                )
            lis.append(
                f'<li><a class="cc-item" href="/{area}/{quote(row["key"])}">'
                f"<div><strong>{esc(row['title'])}</strong> {''.join(tags)}</div>"
                f'<div class="cc-item__meta">revision {int(row["revision"])} · updated '
                f"{time_tag(row['updated_at'], req.now)}</div></a></li>"
            )
        listing = f'<ul class="cc-list">{"".join(lis)}</ul>{paging.nav(req, cut)}'
    else:
        listing = f"""<section class="ads-empty"><h2>{esc(empty)}</h2>
<p>{esc(empty_text)}</p>
</section>"""
    body = f"""
<header class="ads-header"><h1>{esc(heading)}</h1>
<p class="ads-lede">{esc(lede)}</p>
</header>{listing}"""
    return page(req, active=area, title=heading, body=body)


def _proposals_page(req: Request) -> Response:
    return _doc_list_page(req, docs.PROPOSAL)


def _documents_page(req: Request) -> Response:
    return _doc_list_page(req, docs.DOCUMENT)


def _comment_html(c: sqlite3.Row, req: Request) -> str:
    reply = (
        f'<div class="cc-comment__reply"><strong>Manager:</strong> {esc(c["resolution"])}'
        f' <span class="ads-subtlest ads-small">{time_tag(c["resolved_at"], req.now)}</span></div>'
        if c["resolved_at"]
        else '<div class="ads-subtlest ads-small">Waiting on the manager</div>'
    )
    return (
        f'<li class="cc-comment"><div><strong>You</strong> '
        f'<span class="ads-subtlest ads-small">{time_tag(c["created_at"], req.now)}</span></div>'
        f"<div>{esc(c['body'])}</div>{reply}</li>"
    )


def _doc_rail(req: Request, kind: str, key: str) -> shell.Side:
    """Every write-up in this area, beside the one being read."""
    heading = _AREA_TEXT[kind][0]
    items = []
    rows = docs.list_docs(req.conn, kind)
    at = next((n for n, row in enumerate(rows) if row["key"] == key), None)
    cut = paging.rail(req, rows, at=at)
    for row in cut.items:
        new = row["viewed_revision"] == 0 or docs.changed_since_viewed(row)
        at = wake.parse_time(row["updated_at"])
        ago = wake.ago((req.now - at).total_seconds()) if at else ""
        fact = ", ".join(f for f in ("New" if new else "", f"updated {ago}" if ago else "") if f)
        items.append(
            (f"/{docs.area(kind)}/{quote(row['key'])}", row["title"], fact, row["key"] == key)
        )
    return shell.Side(heading, shell.rail(heading, items) + paging.nav(req, cut, heading))


def _doc_page(req: Request, kind: str) -> Response:
    """One write-up. A key asked for under the other area is sent to the right one."""
    key = req.match.group("key")
    area = docs.area(kind)
    try:
        row = docs.get(req.conn, key)
    except docs.DocError:
        return _not_found(req, area, f"There is no {docs.noun(kind)} by that name.")
    if row["kind"] != kind:
        suffix = f"?{urlencode(req.query)}" if req.query else ""
        return Response(
            status=303,
            body="",
            content_type="text/plain; charset=utf-8",
            headers={"Location": f"/{docs.area(row['kind'])}/{quote(key)}{suffix}"},
        )
    if kind == docs.DOCUMENT:
        body = annotate.document_body(
            req.conn, row, area=area, area_title=_AREA_TEXT[kind][0], now=req.now
        )
        response = page(
            req,
            active=area,
            title=row["title"],
            body=body,
            css=annotate.CSS,
            script=annotate.SCRIPT,
            left=_doc_rail(req, kind, key),
        )
        docs.mark_viewed(req.conn, key)
        return response
    changed = docs.changed_since_viewed(row)
    styles = docs.styles_of(row)
    comments: dict[str, list[sqlite3.Row]] = {}
    for c in docs.comments(req.conn, key):
        comments.setdefault(c["section"], []).append(c)
    blocks = []
    for s in docs.sections(row):
        slug = s["slug"]
        mark = (
            ' <span class="ads-lozenge ads-lozenge--moved">Changed since you last looked</span>'
            if slug in changed
            else ""
        )
        content = (
            markdown_html(s["body"]) if row["format"] == "markdown" else _frame(s["body"], styles)
        )
        said = "".join(_comment_html(c, req) for c in comments.get(slug, []))
        said_html = f'<ul class="cc-list ads-stack">{said}</ul>' if said else ""
        blocks.append(
            f'<section class="ads-card{" cc-changed" if slug in changed else ""}" id="{esc(slug)}">'
            f'<h2 class="ads-card__title">{esc(s["heading"])}{mark}</h2>'
            f'<div class="cc-section-body">{content}</div>'
            f"{said_html}"
            '<details class="cc-comment-box"><summary>Comment on this section</summary>'
            f'<form class="ads-form" data-comment-form data-section="{esc(slug)}" '
            f'data-url="/api/{area}/{quote(key)}/comment">'
            f'<label class="ads-label" for="c-{esc(slug)}">Your comment</label>'
            f'<textarea class="ads-textarea" id="c-{esc(slug)}" rows="2"></textarea>'
            '<div class="ads-form__actions"><button type="submit" class="ads-btn">Comment'
            '</button></div><p class="ads-form__status" role="status"></p></form></details>'
            "</section>"
        )
    revised = (
        f'<span class="ads-lozenge ads-lozenge--moved">{_plural(len(changed), "section")} '
        "changed since you last looked</span>"
        if changed
        else ""
    )
    body = f"""
<nav class="ads-breadcrumbs"><a href="/{area}">{esc(_AREA_TEXT[kind][0])}</a></nav>
<header class="ads-header"><h1>{esc(row["title"])}</h1>
<div class="ads-row"><span class="ads-lozenge">revision {int(row["revision"])}</span>
<span class="ads-lozenge">updated {time_tag(row["updated_at"], req.now)}</span>{revised}</div>
</header>
<div class="ads-stack">{"".join(blocks)}</div>"""
    toc = shell.Side(
        "Sections", shell.rail("Sections", ()) + _toc(docs.sections(row), changed), slim=True
    )
    response = page(
        req,
        active=area,
        title=row["title"],
        body=body,
        script=_DOC_SCRIPT,
        left=_doc_rail(req, kind, key),
        right=toc,
    )
    docs.mark_viewed(req.conn, key)
    return response


def _toc(sections: list[dict[str, Any]], changed: set[str]) -> str:
    """Links to a proposal's sections, saying which ones changed."""
    return (
        '<ul class="cc-toc">'
        + "".join(
            f'<li><a href="#{esc(s["slug"])}">{esc(s["heading"])}</a>'
            f"{' <span>changed</span>' if s['slug'] in changed else ''}</li>"
            for s in sections
        )
        + "</ul>"
    )


def _proposal_page(req: Request) -> Response:
    return _doc_page(req, docs.PROPOSAL)


def _document_page(req: Request) -> Response:
    return _doc_page(req, docs.DOCUMENT)


def _doc_comment(req: Request) -> Response:
    """A comment on a proposal's section or a part of a document; either path takes either."""
    try:
        comment_id = docs.add_comment(
            req.conn,
            req.match.group("key"),
            req.form.get("section", ""),
            req.form.get("body", ""),
            anchor=req.form.get("anchor"),
            quote=req.form.get("quote"),
        )
    except docs.DocError as exc:
        return json_response({"ok": False, "error": str(exc)}, 409)
    return json_response({"ok": True, "comment": comment_id})


_KEY = r"(?P<key>[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
register_nav(NavItem("proposals", "Proposals", "/proposals", 30))
register_nav(NavItem("documents", "Documents", "/documents", 35))
register_route("GET", "/proposals", _proposals_page)
register_route("GET", f"/proposals/{_KEY}", _proposal_page)
register_route("GET", "/documents", _documents_page)
register_route("GET", f"/documents/{_KEY}", _document_page)
register_route("POST", f"/api/proposals/{_KEY}/comment", _doc_comment)
register_route("POST", f"/api/documents/{_KEY}/comment", _doc_comment)


# --------------------------------------------------------------------------- History


def _history_tabs(active: str) -> str:
    tabs = [
        ("tasks", "/history", "Runs and tasks"),
        ("decisions", "/history/decisions", "Decisions"),
    ]
    return (
        '<nav class="cc-tabs" aria-label="History views">'
        + "".join(
            f'<a href="{href}"{" aria-current=page" if k == active else ""}>{label}</a>'
            for k, href, label in tabs
        )
        + "</nav>"
    )


#: A status whose own word would not say who has to act.
_STATUS_WORDS = {"waiting": "waiting on the manager"}


def _status_lozenge(status: str) -> str:
    tone = {
        "delivered": "success",
        "in_progress": "inprogress",
        "running": "inprogress",
        "waiting": "moved",
        "failed": "removed",
        "needs_recovery": "removed",
        "worker_stopped": "moved",
        "blocked": "moved",
        "worker_done": "new",
    }.get(status, "")
    cls = f" ads-lozenge--{tone}" if tone else ""
    words = _STATUS_WORDS.get(status, status.replace("_", " "))
    return f'<span class="ads-lozenge{cls}">{esc(words)}</span>'


_HISTORY_CSS = shell.rooms("""
.cc-find { padding: 0 24px 0 32px; }
.cc-find .ads-field { margin: 0 0 14px; }
.cc-find .ads-input { width: 100%; box-sizing: border-box; }
.cc-find .ads-form__actions { display: flex; gap: 16px; align-items: center; }
.cc-result { display: grid; grid-template-columns: minmax(0, 1fr) 150px 130px 110px; gap: 0 24px;
  align-items: baseline; padding: 11px 0; color: inherit; text-decoration: none; }
.cc-result strong { font-weight: 500; overflow-wrap: anywhere; }
.cc-result:hover strong { text-decoration: underline; text-decoration-thickness: 1px;
  text-underline-offset: 4px; }
.cc-result > span { color: var(--ads-color-text-subtle); }
.cc-result__project { color: var(--hue, var(--ads-color-text-subtle)) !important; }
.cc-run { padding: 20px 0 6px; }
.cc-run > h2 { font-size: 15px; line-height: 20px; margin: 0; }
.cc-run .cc-list { margin-top: 6px; border-top: 1px solid var(--ads-border); }
.cc-how { margin-top: var(--ads-space-300); }
.cc-how > summary { cursor: pointer; width: fit-content; padding: 8px 0; font-weight: 600; }
.cc-facts { display: grid; grid-template-columns: 140px 1fr; gap: 8px 24px; margin: 20px 0 0; }
.cc-facts dt { color: var(--ads-color-text-subtle); }
.cc-facts dd { margin: 0; overflow-wrap: anywhere; }
.cc-kind { display: inline-block; padding: 0 6px; border-radius: var(--ads-radius-small);
  font-size: 12px; line-height: 18px; font-weight: 600; color: var(--cc-kind);
  background: color-mix(in srgb, var(--cc-kind) var(--mm-kind-tint), var(--ads-surface)); }
.cc-kind--worker { --cc-kind: var(--mm-kind-worker); }
.cc-kind--manager { --cc-kind: var(--mm-kind-manager); }
.cc-kind--system { --cc-kind: var(--mm-kind-system); }
.cc-kind--landed { --cc-kind: var(--mm-kind-landed); }
.cc-kind--attention { --cc-kind: var(--mm-kind-attention); }
.cc-kind--trouble { --cc-kind: var(--mm-kind-trouble); }
@media (max-width: room(1100)) {
  .cc-result { grid-template-columns: minmax(0, 1fr) auto; }
  .cc-result__when, .cc-result__project { grid-column: 1 / -1; }
}
@media (max-width: room(820)) { .cc-find { padding: 0 16px; } }
""")


def _task_row(entry: dict[str, Any], req: Request, *, extra: str = "") -> str:
    """One result in History: what it was, where, how it ended, and when."""
    row = entry["row"]
    project = f' data-project="{esc(entry["repo"])}"' if entry["repo"] else ""
    said = ", ".join(f for f in (f"task {int(row['id'])}", extra) if f)
    return (
        f'<li><a class="cc-result" href="/history/task/{int(row["id"])}"{project}>'
        f'<strong title="{esc(said)}">{esc(row["title"])}</strong>'
        f'<span class="cc-result__project">{esc(entry["repo"] or "")}</span>'
        f"<span>{_status_lozenge(row['status'])}</span>"
        f'<span class="cc-result__when">{time_tag(row["updated_at"], req.now)}</span></a></li>'
    )


def _history_page(req: Request) -> Response:
    repo = req.query.get("repo") or None
    status = req.query.get("status") or None
    q = (req.query.get("q") or "").strip()
    repos = [r["name"] for r in req.conn.execute("SELECT name FROM repos ORDER BY name")]
    cut = paging.paged(req, history.runs(req.conn, repo=repo, status=status, query=q or None))
    runs = cut.items

    def options(values: list[str], chosen: str | None, empty: str) -> str:
        out = [f'<option value="">{esc(empty)}</option>']
        for v in values:
            sel = " selected" if v == chosen else ""
            out.append(f'<option value="{esc(v)}"{sel}>{esc(v.replace("_", " "))}</option>')
        return "".join(out)

    clear = '<a href="/history">Show everything</a>' if (repo or status or q) else ""
    filters = f"""<h2>Find</h2><form class="cc-find" method="get" action="/history" role="search">
  <div class="ads-field"><label class="ads-label" for="f-q">Words in the title</label>
    <input class="ads-input" id="f-q" name="q" type="search" value="{esc(q)}"></div>
  <div class="ads-field"><label class="ads-label" for="f-repo">Project</label>
    <select class="ads-input" id="f-repo" name="repo">{options(repos, repo, "All")}</select></div>
  <div class="ads-field"><label class="ads-label" for="f-status">Result</label>
    <select class="ads-input" id="f-status" name="status">{
        options(list(history.TASK_STATUSES), status, "Any")
    }</select></div>
  <div class="ads-form__actions"><button type="submit" class="ads-btn">Show</button>{clear}</div>
</form>"""
    if runs:
        rows = []
        for entry in runs:
            run, tasks = entry["run"], entry["tasks"]
            run_facts = f"run {int(run['id'])}"
            if len(tasks) == 1 and tasks[0]["row"]["title"] == run["objective"]:
                # A run of one task by the same name is that task: one row, its own status.
                rows.append(_task_row(tasks[0], req, extra=run_facts))
                continue
            inner = "".join(_task_row(t, req) for t in tasks)
            inner_html = (
                f'<ul class="cc-list cc-run__tasks">{inner}</ul>'
                if inner
                else '<p class="ads-muted">No tasks in this run.</p>'
            )
            rows.append(
                f'<li class="cc-run"><h2 class="ads-card__title">{esc(run["objective"])}</h2>'
                f'<div class="cc-item__meta">{_status_lozenge(run["status"])} {run_facts} · '
                f"started {time_tag(run['created_at'], req.now)}</div>{inner_html}</li>"
            )
        listing = f'<ul class="cc-list">{"".join(rows)}</ul>{paging.nav(req, cut)}'
    else:
        what = "matches those filters" if (repo or status or q) else "has run yet"
        listing = f"""<section class="ads-empty"><h2>Nothing {esc(what)}</h2>
<p>Every run and task the manager starts is recorded here.</p></section>"""
    body = f"""
<header class="ads-header"><h1>History</h1>
<p class="ads-lede">Everything the team has done, newest first, from Middle Manager's own
record.</p>
</header>{_history_tabs("tasks")}{listing}"""
    return page(
        req,
        active="history",
        title="History",
        body=body,
        css=_HISTORY_CSS + project_css(req.conn),
        left=shell.Side("Find in history", filters),
    )


def _task_page(req: Request) -> Response:
    task_id = int(req.match.group("id"))
    task = req.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        return _not_found(req, "history", "There is no task with that number.")
    repo = req.conn.execute("SELECT name FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    entries = history.timeline(req.conn, task_id)
    if entries:
        items = "".join(
            f'<li><div class="cc-timeline__when">{history.label_html(e.label, e.family)} · '
            f"{time_tag(e.at, req.now)}</div>"
            f'<div class="cc-timeline__body">{e.body}</div></li>'
            for e in entries
        )
        timeline = f'<ol class="cc-timeline">{items}</ol>'
    else:
        timeline = '<p class="ads-muted">Nothing has been recorded for this task yet.</p>'
    facts = [("Result", _status_lozenge(task["status"]))]
    if repo:
        facts.append(("Project", esc(repo["name"])))
    facts.append(("Last update", time_tag(task["updated_at"], req.now)))
    url = history.pull_request_url(req.conn, task_id)
    if url:
        link = f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(url)}</a>'
        facts.append(("Pull request", link))
    if task["branch"]:
        facts.append(("Branch", esc(task["branch"])))
    facts.append(("Task", f"{task_id}, in run {int(task['run_id'])}"))
    rows = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts)
    live = " open" if task["status"] in ("in_progress", "requested", "blocked") else ""
    body = f"""
<header class="ads-header"><h1>{esc(task["title"])}</h1></header>
<dl class="cc-facts">{rows}</dl>
<details class="cc-how"{live}><summary>How it got there</summary>
<section class="ads-section" aria-label="Timeline">{timeline}</section></details>"""
    return page(
        req,
        active="history",
        title=task["title"],
        body=body,
        css=merge_card.MERGE_CSS + _HISTORY_CSS,
        left=_results_rail(req, task_id),
    )


def _results_rail(req: Request, current: int) -> shell.Side:
    """The latest results, beside the one being read."""
    items = []
    for row in history.latest_tasks(req.conn, 30):
        at = wake.parse_time(row["updated_at"])
        ago = wake.ago((req.now - at).total_seconds()) if at else ""
        status = str(row["status"]).replace("_", " ").capitalize()
        items.append(
            (
                f"/history/task/{int(row['id'])}",
                row["title"],
                ", ".join(f for f in (status, ago) if f),
                int(row["id"]) == current,
            )
        )
    side = '<p class="cc-rail__note"><a href="/history">Search all of History</a></p>'
    return shell.Side("Latest results", shell.rail("Latest results", items) + side)


def _decisions_page(req: Request) -> Response:
    q = (req.query.get("q") or "").strip()
    cut = paging.paged(req, history.decision_rows(req.conn, query=q or None))
    rows = cut.items
    if rows:
        table = (
            '<div class="ads-table-wrap"><table class="ads-table"><thead><tr><th>Asked</th>'
            "<th>Answer</th><th>Note</th><th>When</th><th>Scope</th></tr></thead><tbody>"
            + "".join(history.decision_row_html(d, req.now) for d in rows)
            + f"</tbody></table></div>{paging.nav(req, cut)}"
        )
    else:
        what = f"No decision matches “{esc(q)}”" if q else "No decisions yet"
        why = "" if q else "<p>Every card you answer is kept here with what you said.</p>"
        table = f'<section class="ads-empty"><h2>{what}</h2>{why}</section>'
    body = f"""
<header class="ads-header"><h1>History</h1>
<p class="ads-lede">Every decision you have made and every card you answered.</p></header>
{_history_tabs("decisions")}
<form class="cc-filters" method="get" action="/history/decisions" role="search">
  <div class="ads-field"><label class="ads-label" for="q">Search</label>
  <input class="ads-input" id="q" name="q" type="search" value="{esc(q)}"
         placeholder="Words from the question, answer or note"></div>
  <button type="submit" class="ads-btn">Search</button>
</form>{table}"""
    return page(req, active="history", title="Decisions", body=body)


register_nav(NavItem("history", "History", "/history", 40))
register_route("GET", "/history", _history_page)
register_route("GET", r"/history/task/(?P<id>\d{1,9})", _task_page)
register_route("GET", "/history/decisions", _decisions_page)


# --------------------------------------------------------------------------- shared


def _not_found(req: Request, active: str, text: str) -> Response:
    body = f'<section class="ads-empty"><h2>Not found</h2><p>{esc(text)}</p></section>'
    response = page(req, active=active, title="Not found", body=body)
    response.status = 404
    return response


def _ping(req: Request) -> Response:
    return json_response({"ok": True, "app": "middle-manager-command-center"})


register_route("GET", "/api/ping", _ping, public=True)


def _changes(req: Request) -> Response:
    """Each section's badge, what arrived since ``since``, and the cursor to ask with next."""
    raw = req.query.get("since", "")
    cursor = changes.decode(raw) if raw else None
    reset = cursor is None
    mine = {m for m in req.query.get("mine", "").split(",") if m}
    mine = set(sorted(mine)[: changes.MAX_MINE])
    if cursor is None:
        items, after = [], changes.now(req.conn)
    else:
        items, after = changes.since(req.conn, cursor, mine)
    kinds: dict[str, int] = {}
    for item in items:
        kinds[item.kind] = kinds.get(item.kind, 0) + 1
    return json_response(
        {
            "ok": True,
            "cursor": after.encode(),
            "badges": nav_counts(req.conn),
            "count": len(items),
            "kinds": kinds,
            "items": [i.to_dict() for i in items[-changes.MAX_ITEMS :]],
            "reset": reset and bool(raw),
        }
    )


register_route("GET", "/api/changes", _changes)


# --------------------------------------------------------------------------- later sections

from middle_manager.command_center import maps_page as _maps_page  # noqa: E402,F401,I001
from middle_manager.command_center import routines_page as _routines_page  # noqa: E402,F401,I001
from middle_manager.command_center import tasks_page as _tasks_page  # noqa: E402,F401,I001
from middle_manager.command_center import workstreams_page as _workstreams_page  # noqa: E402,F401,I001
