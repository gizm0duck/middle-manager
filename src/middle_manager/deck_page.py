"""Render the deck (see :mod:`middle_manager.deck`) as one self-contained HTML page.

The page is in the house design: the review-surface stylesheet
(``.agents/skills/review-surfaces/assets/ads.css``) is inlined, followed by the
installation's ``<MM_HOME>/review-surfaces/style.css`` when there is one, the same
way ``lavish-review new`` builds a surface. No CDN, no external script: it renders
offline, with or without Lavish.

One card shows at a time, with the rest peeking behind it; a pager (and the ``[``
and ``]`` keys) moves through them and the number keys pick an option. Each card
is one form, and its submit queues exactly one Lavish prompt keyed by the card,
so sending again replaces the earlier answer. Without Lavish the page shows the
``mm deck answer`` command instead.

The generic parts of a card (lozenges, title, "You asked", options, footer) are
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


def stylesheet() -> str:
    parts = [HOUSE_CSS.read_text(encoding="utf-8")] if HOUSE_CSS.exists() else []
    local = mm_home() / "review-surfaces" / "style.css"
    if local.exists():
        parts.append(local.read_text(encoding="utf-8"))
    return "\n".join(parts)


_DECK_CSS = """
.deck-stack > * + * { margin-top: var(--ads-space-200); }
/* The cards behind peek out above the shown one, like a stack seen from the front. */
.deck-pile { position: relative; isolation: isolate; }
.deck-pile[data-many] { padding-top: var(--ads-space-150); }
.deck-pile[data-many]::before, .deck-pile[data-many]::after {
  content: ""; position: absolute; z-index: -1; height: 24px;
  border-radius: var(--ads-radius-large); background: var(--ads-surface-raised);
  box-shadow: var(--ads-shadow-raised);
}
/* ::after paints over ::before, so it is the nearer (wider, lower) card. */
.deck-pile[data-many]::before { left: 24px; right: 24px; top: 0; opacity: 0.7; }
.deck-pile[data-many]::after { left: 12px; right: 12px; top: 6px; }
.deck-card { min-width: 0; }
.deck-card[hidden] { display: none; }
.deck-asked { border-left: 3px solid var(--ads-border-discovery);
  padding-left: var(--ads-space-150); color: var(--ads-color-text-subtle); }
.deck-body { min-width: 0; overflow-wrap: anywhere; }
.deck-body > * + * { margin-top: var(--ads-space-100); }
.deck-pill { display: inline-block; margin-left: var(--ads-space-050);
  padding: 0 var(--ads-space-100); border-radius: 999px; font-size: 11px; line-height: 16px;
  font-weight: 600; vertical-align: middle; white-space: nowrap; }
.deck-pill--recommended { background: var(--ads-bg-success-bold);
  color: var(--ads-color-text-inverse); }
.deck-pill--built { border: 1px solid var(--ads-border-bold); color: var(--ads-color-text-subtle); }
.deck-choice__key { color: var(--ads-color-text-subtlest); margin-right: var(--ads-space-050); }
.deck-written { display: none; }
.deck-form:has(input[value="__written__"]:checked) .deck-written { display: block; }
.deck-actions .deck-send { order: 3; margin-left: auto; }
.deck-actions .deck-quiet { order: 1; }
.deck-cmd[hidden] { display: none; }
.deck-cmd { white-space: pre-wrap; overflow-wrap: anywhere; }
.deck-pager__pos { font-variant-numeric: tabular-nums; color: var(--ads-color-text-subtle); }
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


def _none(_card: deck.Card) -> list[str]:
    return []


def _lozenges(card: deck.Card, now: datetime) -> str:
    kind = deck.kind_of(card)
    items = [f'<span class="ads-lozenge ads-lozenge--{_e(kind.tone)}">{_e(kind.label)}</span>']
    items += [f'<span class="ads-lozenge">{_e(x)}</span>' for x in (kind.lozenges or _none)(card)]
    if card.status == "put_aside":
        items.append('<span class="ads-lozenge ads-lozenge--moved">Put aside</span>')
    if card.blocks_worker:
        items.append(
            '<span class="ads-lozenge ads-lozenge--bold ads-lozenge--moved">'
            "Blocks a running worker</span>"
        )
    if card.repo:
        items.append(f'<span class="ads-lozenge">{_e(card.repo)}</span>')
    if card.task_id is not None:
        items.append(
            f'<span class="ads-lozenge ads-lozenge--inprogress">task {card.task_id}</span>'
        )
    age = _age(card.created_at, now)
    if age:
        items.append(f'<span class="ads-lozenge">{_e(age)}</span>')
    if card.revision > 1:
        items.append(f'<span class="ads-lozenge">revision {card.revision}</span>')
    return '<div class="ads-row">' + "".join(items) + "</div>"


def _option(index: int, n: int, opt: deck.Option) -> str:
    pills = ""
    if opt.recommended:
        pills += '<span class="deck-pill deck-pill--recommended">Recommended</span>'
    if opt.as_built:
        pills += '<span class="deck-pill deck-pill--built">As built today</span>'
    desc = f'<div class="ads-choice__desc">{_e(opt.description)}</div>' if opt.description else ""
    checked = " checked" if opt.recommended else ""
    return (
        f'<label class="ads-choice" for="c{index}-o{n}">'
        f'<input type="radio" id="c{index}-o{n}" name="choice" value="{_e(opt.value)}" '
        f'data-label="{_e(opt.label)}"{checked}>'
        f'<span><span class="ads-choice__label"><span class="deck-choice__key">{n}.</span>'
        f"{_e(opt.label)}</span>{pills}{desc}</span></label>"
    )


def _card(index: int, card: deck.Card, now: datetime) -> str:
    kind = deck.kind_of(card)
    options = "".join(_option(index, n, o) for n, o in enumerate(card.options, 1))
    other_checked = "" if card.options else " checked"
    asked = (
        f'<p class="deck-asked"><strong>You asked:</strong> {_e(card.asked)}</p>'
        if card.asked
        else ""
    )
    hidden = " hidden" if index else ""
    key = _e(card.key)
    return f"""
    <article class="ads-card deck-card" id="card-{index}" data-key="{key}"{hidden}>
      {_lozenges(card, now)}
      <h2 class="ads-card__title">{_e(card.title)}</h2>
      {asked}
      <div class="deck-body">{kind.body_html(card)}</div>
      <form class="ads-form deck-form" data-lavish-question="{key}" data-key="{key}"
            data-title="{_e(card.title)}">
        <fieldset style="border:0;margin:0;padding:0;min-width:0">
          <legend class="ads-label">Your answer</legend>
          {options}
          <label class="ads-choice" for="c{index}-other">
            <input type="radio" id="c{index}-other" name="choice" value="{WRITTEN}"{other_checked}>
            <span><span class="ads-choice__label">Something else</span>
            <div class="ads-choice__desc">Say it in your own words.</div></span>
          </label>
        </fieldset>
        <div class="ads-field deck-written">
          <label class="ads-label" for="c{index}-written">In your words</label>
          <textarea class="ads-textarea" id="c{index}-written" name="written" rows="2"></textarea>
        </div>
        <div class="ads-field">
          <label class="ads-label" for="c{index}-note">Anything to add?</label>
          <textarea class="ads-textarea" id="c{index}-note" name="note" rows="2"
                    placeholder="Optional: anything the answer alone does not say"></textarea>
        </div>
        <div class="ads-form__actions deck-actions">
          <button type="submit" name="action" value="answer"
                  class="ads-btn ads-btn--primary deck-send">Send answer</button>
          <button type="submit" name="action" value="decline"
                  class="ads-btn ads-btn--subtle deck-quiet">Decline</button>
          <button type="submit" name="action" value="put_aside"
                  class="ads-btn ads-btn--subtle deck-quiet">Put aside</button>
        </div>
        <p class="ads-form__status" role="status"></p>
        <pre class="ads-code deck-cmd" hidden><code></code></pre>
      </form>
    </article>"""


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
  }
  var prev = document.querySelector('[data-deck-prev]');
  var next = document.querySelector('[data-deck-next]');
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
      if (r) { r.checked = true; r.focus(); e.preventDefault(); }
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
        if (!picked) { status.textContent = 'Pick an option first.'; return; }
        if (picked.value === '__WRITTEN__') {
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


def stack_html(cards: list[deck.Card], now: datetime, *, footer: str = _FOOTER) -> str:
    """The pager and the pile of cards (the shown one first), or the empty state."""
    if not cards:
        return EMPTY
    many = " data-many" if len(cards) > 1 else ""
    return f"""
  <section class="deck-stack" aria-label="Cards">
    <div class="ads-row ads-row--between deck-pager">
      <button type="button" class="ads-btn ads-btn--subtle ads-btn--sm" data-deck-prev
              aria-label="Previous card">&larr; Previous</button>
      <span class="deck-pager__pos" aria-live="polite">1 of {len(cards)}</span>
      <button type="button" class="ads-btn ads-btn--subtle ads-btn--sm" data-deck-next
              aria-label="Next card">Next &rarr;</button>
    </div>
    <div class="deck-pile"{many}>{"".join(_card(i, c, now) for i, c in enumerate(cards))}
    </div>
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
{stylesheet()}
{css()}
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
