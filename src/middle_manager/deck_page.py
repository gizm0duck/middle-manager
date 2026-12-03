"""Render the deck (see :mod:`middle_manager.deck`) as one self-contained HTML page.

The page is in the house design: the review-surface stylesheet
(``.agents/skills/review-surfaces/assets/ads.css``) is inlined, followed by the
installation's ``<MM_HOME>/review-surfaces/style.css`` when there is one, the same
way ``lavish-review new`` builds a surface. No CDN, no external script: it renders
offline, with or without Lavish.

One card shows at a time; a pager (and the ``[``
and ``]`` keys) moves through them and the number keys pick an option. On this
static page each card is one form, and its submit queues exactly one Lavish prompt
keyed by the card, so sending again replaces the earlier answer. Without Lavish the
page shows the ``mm deck answer`` command instead. The Command Center renders the
same cards with ``stack_html(..., app=True)``: answers are drafts until submitted
(see ``command_center/deck_drafts.py``).

The generic parts of a card (title, facts, "You asked", options, footer) are
rendered here; the body comes from the card kind's ``body_html`` (see ``KINDS``).
"""

from __future__ import annotations

import html
from datetime import UTC, datetime
from pathlib import Path

from middle_manager import deck
from middle_manager.paths import mm_home, run_dir

#: The house stylesheet, shipped with the review-surfaces skill.
HOUSE_CSS = (
    Path(__file__).resolve().parents[2]
    / ".agents"
    / "skills"
    / "review-surfaces"
    / "assets"
    / "ads.css"
)
WRITTEN = "__written__"

_e = html.escape


def deck_path() -> Path:
    return run_dir() / "deck.html"


def house_css() -> str:
    return HOUSE_CSS.read_text(encoding="utf-8") if HOUSE_CSS.exists() else ""


def local_css() -> str:
    """The installation's own rules, such as its colors; they go last so they win."""
    local = mm_home() / "review-surfaces" / "style.css"
    return local.read_text(encoding="utf-8") if local.exists() else ""


def stylesheet() -> str:
    return "\n".join(part for part in (house_css(), local_css()) if part)


_DECK_CSS = """
.deck-stack > * + * { margin-top: var(--ads-space-200); }
.deck-card { min-width: 0; }
.deck-card[hidden] { display: none; }
.deck-card.ads-card { border: 1px solid var(--ads-border); box-shadow: none; }
.deck-card .ads-card__title { font-size: 18px; line-height: 25px; max-width: 60ch;
  text-wrap: balance; overflow-wrap: anywhere; }
.deck-facts { display: flex; flex-wrap: wrap; gap: 2px 14px; margin: var(--ads-space-050) 0 0;
  font-size: 13px; line-height: 18px; color: var(--ads-color-text-subtle); }
.deck-facts__urgent { font-weight: 600; color: var(--ads-color-text); }
.deck-facts__ready { font-weight: 600; color: var(--ads-color-text-success); }
.deck-asked { color: var(--ads-color-text-subtle); max-width: 72ch; }
.deck-note > summary { cursor: pointer; width: fit-content; text-decoration: underline;
  text-underline-offset: 3px; }
.deck-note > p { margin: var(--ads-space-100) 0 0; max-width: 72ch; overflow-wrap: anywhere; }
.deck-form { max-width: 720px; }
.deck-form legend { padding: 0; margin-bottom: var(--ads-space-100); }
.deck-form textarea[name="note"] { min-height: 44px; }
.deck-form .ads-choice { border: 1px solid var(--ads-border);
  padding: var(--ads-space-100) var(--ads-space-150); }
.deck-form .ads-choice + .ads-choice { margin-top: var(--ads-space-100); }
.deck-form .ads-choice:has(input:checked) { border-color: var(--ads-border-brand); }
.deck-body { min-width: 0; overflow-wrap: anywhere; }
.deck-body > * + * { margin-top: var(--ads-space-100); }
.deck-pill { margin-left: var(--ads-space-100); font-size: 12px;
  color: var(--ads-color-text-subtle); white-space: nowrap; }
.deck-choice__key { color: var(--ads-color-text-subtlest); margin-right: var(--ads-space-050); }
.deck-undo--hard { color: var(--ads-color-text-danger); }
.deck-details h3 { font-size: 15px; line-height: 20px; margin: 22px 0 4px; }
.deck-details p { margin: 0; color: var(--ads-color-text-subtle); max-width: 64ch; }
.deck-evidence { list-style: none; margin: 0; padding: 0; }
.deck-evidence > li { display: grid; grid-template-columns: 92px minmax(0, 1fr); gap: 0 12px;
  margin: 0; padding: 7px 0; border-top: 1px solid var(--ads-border); overflow-wrap: anywhere; }
.deck-evidence > li > span, .deck-evidence small { color: var(--ads-color-text-subtle); }
.deck-evidence > li[data-evidence="unchecked"] > span { color: var(--ads-color-text-danger); }
.deck-evidence small { display: block; font-size: 13px; }
.deck-written { display: none; }
.deck-form:has(input[value="__written__"]:checked) .deck-written,
.deck-form[data-written-only] .deck-written { display: block; }
.deck-actions .deck-send { order: 3; margin-left: auto; }
.deck-actions .deck-quiet { order: 1; }
.deck-cmd[hidden] { display: none; }
.deck-cmd { white-space: pre-wrap; overflow-wrap: anywhere; }
.deck-pager__pos { font-variant-numeric: tabular-nums; color: var(--ads-color-text-subtle); }
.deck-pager__ready { color: var(--ads-color-text-success); font-weight: 600; }
.deck-actions [aria-pressed="true"] {
  background: var(--ads-bg-selected, var(--ads-surface-hovered));
  box-shadow: inset 0 0 0 1px var(--ads-border-selected, var(--ads-border-bold)); }
.deck-draft-state:empty { display: none; }
.deck-stale[hidden] { display: none; }
.deck-submitbar[hidden], .deck-actions [hidden] { display: none; }
.deck-submitbar { position: sticky; bottom: 0; z-index: 2; display: flex; gap: var(--ads-space-150);
  align-items: center; justify-content: space-between; flex-wrap: wrap;
  margin-top: var(--ads-space-200); padding: var(--ads-space-150) var(--ads-space-200);
  border: 1px solid var(--ads-border); border-radius: var(--ads-radius-large);
  background: var(--ads-surface-raised); box-shadow: var(--ads-shadow-overlay); }
.deck-submitbar__text { margin: 0; min-width: 0; flex: 1 1 240px; }
.deck-review { width: min(640px, calc(100vw - 32px)); max-height: calc(100vh - 64px);
  border: 1px solid var(--ads-border); border-radius: var(--ads-radius-large);
  background: var(--ads-surface-overlay, var(--ads-surface-raised));
  color: var(--ads-color-text); box-shadow: var(--ads-shadow-overlay);
  padding: var(--ads-space-300); }
.deck-review::backdrop { background: rgba(9, 30, 66, 0.54); }
.deck-review__title { margin-top: 0; }
.deck-review__list { padding-left: var(--ads-space-300); }
.deck-review__list > li + li { margin-top: var(--ads-space-150); }
.deck-review__q { font-weight: 600; overflow-wrap: anywhere; }
.deck-review__a { color: var(--ads-color-text-subtle); overflow-wrap: anywhere; }
"""


def _age(created_at: str, now: datetime) -> str:
    when = deck._parse(created_at)
    if when is None:
        return ""
    seconds = max(0, int((now - when).total_seconds()))
    if seconds < 3600:
        return "just now" if seconds < 120 else f"{seconds // 60} min old"
    if seconds < 86400:
        return f"{seconds // 3600} h old"
    days = seconds // 86400
    return f"{days} day{'s' if days != 1 else ''} old"


def age_text(card: deck.Card, now: datetime) -> str:
    """How old a card is, for a list of cards."""
    return _age(card.created_at, now)


def _none(_card: deck.Card) -> list[str]:
    return []


def _facts(card: deck.Card, now: datetime, *, ready_marker: bool = False) -> str:
    """One quiet line under the title: what the card is, where it is from, how old."""
    kind = deck.kind_of(card)
    items = []
    if card.blocks_worker:
        items.append('<span class="deck-facts__urgent">Blocks a running worker</span>')
    if card.status == "put_aside":
        items.append("<span>Put aside</span>")
    facts = [kind.label, *(kind.facts or _none)(card)]
    if card.repo:
        facts.append(card.repo)
    if card.task_id is not None:
        facts.append(f"task {card.task_id}")
    age = _age(card.created_at, now)
    if age:
        facts.append(age)
    if card.revision > 1:
        facts.append(f"revision {card.revision}")
    items += [f"<span>{_e(fact)}</span>" for fact in facts]
    if ready_marker:
        items.append(
            '<span class="deck-facts__ready" data-ready-marker hidden>Ready to submit</span>'
        )
    return f'<p class="deck-facts">{"".join(items)}</p>'


def _option(index: int, n: int, opt: deck.Option, *, preselect: bool = True) -> str:
    pills = ""
    if opt.recommended:
        pills += '<span class="deck-pill">Recommended</span>'
    if opt.as_built:
        pills += '<span class="deck-pill">As built today</span>'
    desc = f'<div class="ads-choice__desc">{_e(opt.description)}</div>' if opt.description else ""
    checked = " checked" if opt.recommended and preselect else ""
    undo = deck.UNDO.get(opt.undo, "")
    if undo:
        tone = "" if opt.undo == "easy" else " deck-undo--hard"
        desc += f'<div class="ads-choice__desc deck-undo{tone}">{_e(undo)}</div>'
    return (
        f'<label class="ads-choice" for="c{index}-o{n}">'
        f'<input type="radio" id="c{index}-o{n}" name="choice" value="{_e(opt.value)}" '
        f'data-label="{_e(opt.label)}"{checked}>'
        f'<span><span class="ads-choice__label"><span class="deck-choice__key">{n}.</span>'
        f"{_e(opt.label)}</span>{pills}{desc}</span></label>"
    )


#: The Command Center's card actions: nothing here submits the form. Picking, typing,
#: Decline and Put aside only change the card's draft; "Submit answer" sends it.
_APP_ACTIONS = """
        <div class="ads-form__actions deck-actions">
          <button type="button" class="ads-btn ads-btn--primary deck-send"
                  data-submit-one>Submit answer</button>
          <button type="button" class="ads-btn ads-btn--subtle deck-quiet"
                  data-choose="decline" aria-pressed="false">Decline</button>
          <button type="button" class="ads-btn ads-btn--subtle deck-quiet"
                  data-choose="put_aside" aria-pressed="false">Put aside</button>
          <button type="button" class="ads-btn ads-btn--subtle deck-quiet"
                  data-clear hidden>Clear</button>
        </div>
        <div class="ads-message ads-message--warning deck-stale" role="status"
             data-draft-stale hidden>
          <span class="ads-message__icon" aria-hidden="true">!</span>
          <div class="ads-message__body"><p class="ads-message__title">This card changed since
          you saved a draft</p><p>Your draft: <span data-draft-stale-text></span></p>
          <div class="ads-row"><button type="button" class="ads-btn ads-btn--sm"
            data-draft-apply>Use my draft</button><button type="button"
            class="ads-btn ads-btn--subtle ads-btn--sm" data-draft-discard>Discard it</button>
          </div></div>
        </div>
        <p class="ads-help deck-draft-state" data-draft-state></p>"""

_LAVISH_ACTIONS = """
        <div class="ads-form__actions deck-actions">
          <button type="submit" name="action" value="answer"
                  class="ads-btn ads-btn--primary deck-send">Send answer</button>
          <button type="submit" name="action" value="decline"
                  class="ads-btn ads-btn--subtle deck-quiet">Decline</button>
          <button type="submit" name="action" value="put_aside"
                  class="ads-btn ads-btn--subtle deck-quiet">Put aside</button>
        </div>"""


def draft_revision(card: deck.Card) -> str:
    """What a saved draft is checked against: it changes whenever the card is revised."""
    return f"{card.revision}:{card.stamp or card.updated_at or card.created_at}"


def _card(index: int, card: deck.Card, now: datetime, *, app: bool = False) -> str:
    kind = deck.kind_of(card)
    title = deck.heading(card.title)
    note = (
        '<details class="deck-note"><summary>Show the full note</summary>'
        f"<p>{_e(card.title)}</p></details>"
        if title != " ".join(card.title.split())
        else ""
    )
    asked = (
        f'<p class="deck-asked"><strong>You asked:</strong> {_e(card.asked)}</p>'
        if card.asked
        else ""
    )
    hidden = " hidden" if index else ""
    key = _e(card.key)
    fields = _choices(index, card, app=app) if card.options else _WRITTEN_FIELD.format(i=index)
    written_only = "" if card.options else " data-written-only"
    project = f' data-project="{_e(card.repo)}"' if card.repo else ""
    return f"""
    <article class="ads-card deck-card" id="card-{index}"{project} data-key="{key}"
             data-revision="{_e(draft_revision(card))}"{hidden}>
      <div>
        <h2 class="ads-card__title">{_e(title)}</h2>
        {_facts(card, now, ready_marker=app)}
      </div>
      {asked}
      <div class="deck-body">{kind.body_html(card)}</div>
      {note}
      <form class="ads-form deck-form" data-lavish-question="{key}" data-key="{key}"
            data-title="{_e(title)}"{written_only}>
        {fields}
        {_APP_ACTIONS if app else _LAVISH_ACTIONS}
        <p class="ads-form__status" role="status"></p>
        <pre class="ads-code deck-cmd" hidden><code></code></pre>
      </form>
      {_details(card)}
    </article>"""


def _details(card: deck.Card) -> str:
    """What waits on the answer, what happens next, and what the question rests on."""
    d = card.details
    parts = [
        f"<h3>{heading}</h3><p>{_e(text)}</p>"
        for heading, text in (("Waiting on this", d.holds_up), ("After you answer", d.after))
        if text
    ]
    if d.evidence:
        rows = []
        for e in d.evidence:
            text = _e(e.text)
            if e.url.startswith("https://"):
                text = f'<a href="{_e(e.url)}" target="_blank" rel="noopener noreferrer">{text}</a>'
            at = deck._parse(e.at)
            when = f"<small>{at.strftime('%Y-%m-%d')}</small>" if at else ""
            rows.append(
                f'<li data-evidence="{_e(e.kind)}"><span>{_e(deck.EVIDENCE[e.kind])}</span>'
                f"<div>{text}{when}</div></li>"
            )
        parts.append(
            f'<h3>What this is based on</h3><ul class="deck-evidence">{"".join(rows)}</ul>'
        )
    return f'<div class="deck-details">{"".join(parts)}</div>' if parts else ""


#: A card with nothing to pick from has one box, and the box is the answer.
_WRITTEN_FIELD = """<div class="ads-field deck-written">
          <label class="ads-label" for="c{i}-written">Your answer</label>
          <textarea class="ads-textarea" id="c{i}-written" name="written" rows="3"
                    placeholder="Tell the manager what to do"></textarea>
        </div>"""


def _choices(index: int, card: deck.Card, *, app: bool) -> str:
    """The options, "Something else" with its own box, and an optional note."""
    options = "".join(
        _option(index, n, o, preselect=not app) for n, o in enumerate(card.options, 1)
    )
    return f"""<fieldset style="border:0;margin:0;padding:0;min-width:0">
          <legend class="ads-label">Your answer</legend>
          {options}
          <label class="ads-choice" for="c{index}-other">
            <input type="radio" id="c{index}-other" name="choice" value="{WRITTEN}">
            <span><span class="ads-choice__label">Something else</span></span>
          </label>
        </fieldset>
        <div class="ads-field deck-written">
          <label class="ads-label" for="c{index}-written">In your words</label>
          <textarea class="ads-textarea" id="c{index}-written" name="written" rows="2"></textarea>
        </div>
        <div class="ads-field">
          <label class="ads-label" for="c{index}-note">Note (optional)</label>
          <textarea class="ads-textarea" id="c{index}-note" name="note" rows="1"></textarea>
        </div>"""


PAGER_SCRIPT = r"""
(function () {
  var cards = Array.prototype.slice.call(document.querySelectorAll('.deck-card'));
  var pos = document.querySelector('.deck-pager__pos');
  var at = 0;
  function show(n) {
    if (!cards.length) return;
    at = (n + cards.length) % cards.length;
    cards.forEach(function (c, j) { c.hidden = j !== at; });
    if (pos) pos.textContent = (at + 1) + ' of ' + cards.length;
    document.dispatchEvent(new CustomEvent('deck:shown', { detail: { at: at } }));
  }
  var prev = document.querySelector('[data-deck-prev]');
  var next = document.querySelector('[data-deck-next]');
  document.addEventListener('deck:go', function (e) { show(e.detail.at); });
  if (prev) prev.addEventListener('click', function () { show(at - 1); });
  if (next) next.addEventListener('click', function () { show(at + 1); });
  document.addEventListener('keydown', function (e) {
    var t = e.target;
    var typing = t && (t.tagName === 'TEXTAREA' || t.isContentEditable ||
      (t.tagName === 'INPUT' && !/^(radio|checkbox|button|submit)$/.test(t.type)));
    if (typing || e.metaKey || e.ctrlKey || e.altKey || !cards.length) return;
    if (e.key === '[') { show(at - 1); e.preventDefault(); return; }
    if (e.key === ']') { show(at + 1); e.preventDefault(); return; }
    if (/^[1-9]$/.test(e.key)) {
      var radios = cards[at].querySelectorAll('input[name="choice"]');
      var r = radios[Number(e.key) - 1];
      if (r) {
        r.checked = true; r.focus(); e.preventDefault();
        r.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }
  });
  show(0);
})();
"""

#: Without the app: each card's submit queues a Lavish prompt, or shows the command.
LAVISH_SCRIPT = r"""
(function () {
  function q(s) { return "'" + String(s).replace(/'/g, "'\\''") + "'"; }
  Array.prototype.forEach.call(document.querySelectorAll('.deck-form'), function (f) {
    var status = f.querySelector('.ads-form__status');
    var pre = f.querySelector('.deck-cmd');
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var action = (e.submitter && e.submitter.value) || 'answer';
      var fd = new FormData(f);
      var key = f.dataset.key, title = f.dataset.title;
      var note = String(fd.get('note') || '').trim();
      var answer = null, written = null, label = null;
      if (action === 'answer') {
        var picked = f.querySelector('input[name="choice"]:checked');
        var own = f.hasAttribute('data-written-only');
        if (!picked && !own) { status.textContent = 'Pick an option first.'; return; }
        if (own || picked.value === '__WRITTEN__') {
          written = String(fd.get('written') || '').trim();
          if (!written) { status.textContent = 'Write your answer in the box first.'; return; }
          action = 'written';
        } else {
          answer = picked.value; label = picked.dataset.label;
        }
      }
      var said = action === 'answer' ? 'chose "' + label + '" (' + answer + ')'
        : action === 'written' ? 'answered in their own words: "' + written + '"'
        : action === 'decline' ? 'declined it' : 'put it aside for later';
      var flag = action === 'answer' ? '--answer ' + q(answer)
        : action === 'written' ? '--written ' + q(written)
        : action === 'decline' ? '--decline' : '--put-aside';
      var cmd = 'mm deck answer ' + q(key) + ' ' + flag + (note ? ' --note ' + q(note) : '');
      var text = 'Deck card ' + key + ' "' + title + '": the user ' + said + '.' +
        (note ? ' Their note: "' + note + '".' : '') + ' Record it with: ' + cmd;
      if (window.lavish && typeof window.lavish.queuePrompt === 'function') {
        window.lavish.queuePrompt(text, {
          tag: 'deck', queueKey: key, element: f, text: title + ': ' + said,
          data: { card: key, action: action, answer: answer, written: written, note: note }
        });
        status.textContent = 'Queued: press Send to Agent when you are done. ' +
          'Sending this card again replaces it.';
      } else {
        pre.hidden = false;
        pre.firstChild.textContent = cmd;
        status.textContent = 'Lavish is not running here, so nothing was sent. ' +
          'Run this, or paste it to the manager:';
      }
    });
  });
})();
""".replace("__WRITTEN__", WRITTEN)
_SCRIPT = PAGER_SCRIPT + LAVISH_SCRIPT


def css() -> str:
    """The deck's rules and every card kind's, for a page that shows cards."""
    return _DECK_CSS + "".join(k.css for k in deck.KINDS.values())


_FOOTER = """
  <footer class="ads-subtlest ads-small">
    <kbd>[</kbd> and <kbd>]</kbd> move between cards; <kbd>1</kbd>&ndash;<kbd>9</kbd> pick an
    option. Send each card, then press <em>Send to Agent</em>.
  </footer>"""

EMPTY = """
  <section class="ads-empty" aria-label="Cards">
    <h2>Nothing waits on you</h2>
    <p>Every call is made. New ones will show up here.</p>
  </section>"""


#: The Command Center's submit bar and its review dialog (see ``command_center/pages.py``).
_SUBMIT_HTML = """
    <noscript><div class="ads-message ads-message--warning" role="status">
      <span class="ads-message__icon" aria-hidden="true">!</span>
      <div class="ads-message__body"><p>This page needs JavaScript to keep your drafts and
      submit them, so nothing here is sent without it. Answer the manager in the chat
      instead; it records your answer with <code>mm deck answer</code>.</p></div></div>
    </noscript>
    <div class="deck-submitbar" data-submitbar hidden>
      <p class="deck-submitbar__text" data-ready-summary aria-live="polite"></p>
      <button type="button" class="ads-btn ads-btn--primary" data-submit-open
              disabled>Submit answers</button>
    </div>
    <dialog class="deck-review" data-review aria-labelledby="deck-review-title">
      <h2 id="deck-review-title" class="deck-review__title">Send these answers?</h2>
      <p class="ads-muted">Only the cards you finished are sent. The rest stay on the deck.</p>
      <ol class="deck-review__list" data-review-list></ol>
      <p class="ads-form__status" role="status" data-review-status></p>
      <div class="ads-form__actions">
        <button type="button" class="ads-btn ads-btn--subtle" data-review-cancel>Cancel</button>
        <button type="button" class="ads-btn ads-btn--primary deck-send"
                data-review-confirm>Confirm and send</button>
      </div>
    </dialog>"""


def stack_html(
    cards: list[deck.Card], now: datetime, *, footer: str = _FOOTER, app: bool = False
) -> str:
    """The pager and the pile of cards (the shown one first), or the empty state.

    ``app`` is the Command Center's work-through-then-submit deck: no option is
    picked for the user, every answer is a draft until it is submitted, and a
    submit bar sends the finished ones. Without it, each card sends on its own (the
    static page, through Lavish).
    """
    if not cards:
        return EMPTY
    ready = (
        ' <span class="deck-pager__ready" data-ready-count aria-live="polite"></span>'
        if app
        else ""
    )
    return f"""
  <section class="deck-stack" aria-label="Cards">
    <div class="ads-row ads-row--between deck-pager">
      <button type="button" class="ads-btn" data-deck-prev
              aria-label="Previous card">Previous</button>
      <span><span class="deck-pager__pos" aria-live="polite">1 of {len(cards)}</span>{ready}</span>
      <button type="button" class="ads-btn" data-deck-next
              aria-label="Next card">Next</button>
    </div>
    <div class="deck-pile">{"".join(_card(i, c, now, app=app) for i, c in enumerate(cards))}
    </div>{_SUBMIT_HTML if app else ""}
  </section>{footer}"""


def render(cards: list[deck.Card], *, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    stamp = now.strftime("%Y-%m-%d %H:%M UTC")
    waiting = sum(1 for c in cards if c.status == "open")
    aside = len(cards) - waiting
    count = f"{waiting} waiting on you" + (f", {aside} put aside" if aside else "")
    body = stack_html(cards, now)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Waiting on you ({waiting})</title>
<style>
{house_css()}
{css()}
{local_css()}
</style>
</head>
<body>
<main class="ads-page">
  <header class="ads-header">
    <div class="ads-row">
      <span class="ads-lozenge">Middle Manager</span>
      <span class="ads-lozenge">as of {_e(stamp)}</span>
      <span class="ads-lozenge ads-lozenge--inprogress">{_e(count)}</span>
    </div>
    <h1>Waiting on you</h1>
    <p class="ads-lede">Every call that waits on you, one card at a time. Pick an answer and
    send it; the manager records it and gets on with the work.</p>
  </header>{body}
</main>
<script>{_SCRIPT}</script>
</body>
</html>
"""


def write(conn) -> Path:
    """Render the deck from state and write it; return its path."""
    path = deck_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(deck.open_cards(conn)), encoding="utf-8")
    return path
