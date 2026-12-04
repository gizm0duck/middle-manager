"""Waiting on you as work-through-then-submit: every answer is a draft until the user submits.

Moving between cards, picking an option, writing an answer or a note, and pressing
Decline or Put aside never send anything and never take a card off the stack. Each
card's draft (the option picked, the user's own words, the note, and Decline or Put
aside) is kept in the browser's ``localStorage`` under ``mm-deck-draft:<card key>``
with the card's revision (``deck_page.draft_revision``), so it survives moving
between cards, a refresh and a closed tab. A draft saved against an older revision
of the card is not applied: the card says it changed and offers the draft back.

Saving a draft is not a submission: it never reaches the server, so it raises no
browser request and wakes nothing. Drafts are cleared when they are sent, and each
page load drops the drafts whose card is no longer open (answered elsewhere, with
``mm deck answer``, withdrawn, merged or superseded).

A card is *ready* once it has an answer: an option picked, words written in, or
Decline or Put aside. The pager says "2 of 5 · 3 ready to submit", each ready card
carries a marker, and the submit bar's "Submit 3 answers" opens a review of exactly
what will be sent. Confirm posts the ready ones together to ``/api/deck/answers``;
"Submit answer" on a card posts only that card, and the bar shows only once two are
ready. A card with no options has one box, and its words are the answer. Nothing
else sends. Sent
drafts are cleared; a card that failed keeps its draft and the toast names it.

Each answer carries the revision the card was drawn at. A card the manager revised
after the page loaded (a plan rewritten under the same key, say) refuses it, so
nothing the user did not see is approved; the page reloads to the new version and
offers the draft back, the same as for a draft saved against an older revision.

There is no keyboard shortcut for submitting: one could fire by accident. Without
JavaScript the page says that nothing is sent and points the user at the chat.

:data:`CORE_JS` is the part with no page in it (what counts as ready, what a draft
says, what is sent), so it can be run on its own; :data:`DECK_SCRIPT` wires it to
the page.
"""

from __future__ import annotations

from middle_manager import deck_page

#: At most this many answers are taken by one batch submit.
MAX_BATCH = 50


CORE_JS = r"""
var mmDeckCore = (function () {
  var WRITTEN = '__WRITTEN__', PREFIX = 'mm-deck-draft:';
  var DECIDED = { decline: 'Declined', put_aside: 'Put aside' };
  function trim(s) { return String(s || '').trim(); }
  function storageKey(key) { return PREFIX + key; }
  function isEmpty(d) {
    return !d || (!d.choice && !trim(d.written) && !trim(d.note) && !d.decided);
  }
  /** Is this draft an answer that can be sent? */
  function isReady(d) {
    if (!d) return false;
    if (d.decided === 'decline' || d.decided === 'put_aside') return true;
    if (!d.choice) return false;
    if (d.choice === WRITTEN) return !!trim(d.written);
    return true;
  }
  /** The draft saved for ``key``; ``stale`` when it was saved against another revision. */
  function load(storage, key, revision) {
    var raw = null;
    try { raw = storage.getItem(storageKey(key)); } catch (e) { return null; }
    if (!raw) return null;
    var d;
    try { d = JSON.parse(raw); } catch (e) { return null; }
    if (!d || typeof d !== 'object') return null;
    return { draft: d, stale: d.revision !== revision };
  }
  function save(storage, key, revision, d) {
    try {
      if (isEmpty(d)) { storage.removeItem(storageKey(key)); return; }
      var out = {
        revision: revision, choice: d.choice || null, written: d.written || '',
        note: d.note || '', decided: d.decided || null, saved_at: new Date().toISOString()
      };
      storage.setItem(storageKey(key), JSON.stringify(out));
    } catch (e) {}
  }
  function clear(storage, key) {
    try { storage.removeItem(storageKey(key)); } catch (e) {}
  }
  /** What the user said, in words: the option's label, their words, Declined, Put aside. */
  function said(d, labels) {
    if (!d) return '';
    if (DECIDED[d.decided]) return DECIDED[d.decided];
    if (d.choice === WRITTEN) return trim(d.written) ? '“' + trim(d.written) + '”' : '';
    if (d.choice) return (labels && labels[d.choice]) || d.choice;
    return '';
  }
  /** The answer ``/api/deck/answers`` takes for one ready draft, with the card's
   *  revision when known: the server refuses an answer to a revision since replaced. */
  function answer(key, d, revision) {
    var out = { key: key, note: trim(d.note) };
    if (revision) out.revision = revision;
    if (d.decided) { out.action = d.decided; return out; }
    if (d.choice === WRITTEN) { out.action = 'written'; out.written = trim(d.written); }
    else { out.action = 'answer'; out.value = d.choice; }
    return out;
  }
  /** Only the ready drafts, as answers, in the order given. */
  function batch(entries) {
    return entries.filter(function (e) { return isReady(e.draft); })
      .map(function (e) { return answer(e.key, e.draft, e.revision); });
  }
  /** Drop the drafts of cards no longer open (``open`` is the set of shown keys). */
  function prune(storage, open) {
    try {
      var gone = [];
      for (var i = 0; i < storage.length; i++) {
        var k = storage.key(i);
        if (k && k.indexOf(PREFIX) === 0 && !open[k.slice(PREFIX.length)]) gone.push(k);
      }
      gone.forEach(function (k) { storage.removeItem(k); });
      return gone.length;
    } catch (e) { return 0; }
  }
  function readyText(n) { return n ? n + ' ready to submit' : ''; }
  function submitLabel(n) {
    return n ? 'Submit ' + n + ' answer' + (n === 1 ? '' : 's') : 'Submit answers';
  }
  return {
    WRITTEN: WRITTEN, trim: trim, storageKey: storageKey, isEmpty: isEmpty,
    isReady: isReady, load: load,
    save: save, clear: clear, said: said, answer: answer, batch: batch, prune: prune,
    readyText: readyText,
    submitLabel: submitLabel
  };
})();
if (typeof module !== 'undefined') module.exports = mmDeckCore;
""".replace("__WRITTEN__", deck_page.WRITTEN)

DECK_SCRIPT = r"""
(function () {
  var core = mmDeckCore, store = window.localStorage;
  var cards = Array.prototype.slice.call(document.querySelectorAll('.deck-card'));
  var shown = {};
  cards.forEach(function (c) { shown[c.dataset.key] = true; });
  core.prune(store, shown);  // answered elsewhere, withdrawn, merged: no longer open
  if (!cards.length) return;
  function fromHash() {
    var m = /card=([^&]+)/.exec(location.hash || '');
    if (!m) return;
    var want = decodeURIComponent(m[1]);
    var at = cards.findIndex(function (c) { return c.dataset.key === want; });
    if (at < 0) return;
    document.dispatchEvent(new CustomEvent('deck:go', { detail: { at: at } }));
    document.dispatchEvent(new CustomEvent('deck:wanted'));
  }
  fromHash();
  window.addEventListener('hashchange', fromHash);
  var drafts = {};  // card key -> the draft in effect (a stale one is not, until applied)
  function form(card) { return card.querySelector('.deck-form'); }
  function labels(card) {
    var out = {};
    Array.prototype.forEach.call(card.querySelectorAll('input[name="choice"]'), function (r) {
      out[r.value] = r.dataset.label || r.value;
    });
    return out;
  }
  function read(card) {
    var f = form(card), picked = f.querySelector('input[name="choice"]:checked');
    var d = drafts[card.dataset.key] || {};
    var written = f.querySelector('textarea[name="written"]').value;
    var note = f.querySelector('textarea[name="note"]');  // a one-box card has none
    var own = f.hasAttribute('data-written-only') && !!core.trim(written);
    return {
      choice: picked ? picked.value : own ? core.WRITTEN : null,
      written: written,
      note: note ? note.value : '',
      decided: d.decided || null
    };
  }
  /** Put a draft into a card's form, leaving alone the field the user is in. */
  function apply(card, d) {
    var f = form(card), focused = document.activeElement;
    var radios = f.querySelectorAll('input[name="choice"]');
    var inRadios = Array.prototype.indexOf.call(radios, focused) >= 0;
    if (!inRadios) {
      Array.prototype.forEach.call(radios, function (r) {
        r.checked = !!d.choice && r.value === d.choice;
      });
    }
    ['written', 'note'].forEach(function (name) {
      var box = f.querySelector('textarea[name="' + name + '"]');
      if (box && box !== focused) box.value = d[name] || '';
    });
  }
  function paintCard(card) {
    var key = card.dataset.key, d = drafts[key], ready = core.isReady(d);
    var marker = card.querySelector('[data-ready-marker]');
    if (marker) marker.hidden = !ready;
    var clear = card.querySelector('[data-clear]');
    if (clear) clear.hidden = core.isEmpty(d);
    Array.prototype.forEach.call(card.querySelectorAll('[data-choose]'), function (b) {
      b.setAttribute('aria-pressed', String(!!d && d.decided === b.dataset.choose));
    });
    var state = card.querySelector('[data-draft-state]');
    if (state) {
      state.textContent = ready ? 'Ready to submit: ' + core.said(d, labels(card)) +
        '. Saved as a draft in this browser; nothing is sent until you submit.'
        : core.isEmpty(d) ? '' : 'Draft saved. Pick an answer to make it ready to submit.';
    }
  }
  function ready() {
    return cards.filter(function (c) { return core.isReady(drafts[c.dataset.key]); });
  }
  var count = document.querySelector('[data-ready-count]');
  var summary = document.querySelector('[data-ready-summary]');
  var open = document.querySelector('[data-submit-open]');
  var bar = document.querySelector('[data-submitbar]');
  function paint() {
    cards.forEach(paintCard);
    var n = ready().length;
    document.dispatchEvent(new CustomEvent('deck:painted', {
      detail: { ready: ready().map(function (c) { return c.dataset.key; }) } }));
    if (count) count.textContent = n ? ' · ' + core.readyText(n) : '';
    if (bar) bar.hidden = n < 2;  // one answer has its own button on the card
    if (open) { open.disabled = !n; open.textContent = core.submitLabel(n); }
    if (summary) {
      summary.textContent = n
        ? n + ' of ' + cards.length + ' cards ready. Review them, then send; the rest stay on ' +
          'the deck.'
        : '';
    }
  }
  function remember(card) {
    var key = card.dataset.key;
    drafts[key] = read(card);
    core.save(store, key, card.dataset.revision, drafts[key]);
    paint();
  }
  cards.forEach(function (card) {
    var key = card.dataset.key, f = form(card), rev = card.dataset.revision;
    var saved = core.load(store, key, rev);
    var staleBox = card.querySelector('[data-draft-stale]');
    if (saved && !saved.stale) { drafts[key] = saved.draft; apply(card, saved.draft); }
    else if (saved && saved.stale && staleBox) {
      staleBox.hidden = false;
      var said = core.said(saved.draft, labels(card)) || 'no answer yet';
      var note = String(saved.draft.note || '').trim();
      staleBox.querySelector('[data-draft-stale-text]').textContent =
        said + (note ? ' (note: ' + note + ')' : '');
      staleBox.querySelector('[data-draft-apply]').addEventListener('click', function () {
        var d = saved.draft;
        if (d.choice && d.choice !== core.WRITTEN && !labels(card)[d.choice]) d.choice = null;
        drafts[key] = d; apply(card, d); staleBox.hidden = true; remember(card);
      });
      staleBox.querySelector('[data-draft-discard]').addEventListener('click', function () {
        core.clear(store, key); staleBox.hidden = true; delete drafts[key]; paint();
      });
    }
    f.addEventListener('submit', function (e) { e.preventDefault(); });  // never on Enter
    f.addEventListener('change', function (e) {
      if (e.target && e.target.name === 'choice' && drafts[key]) drafts[key].decided = null;
      remember(card);
    });
    f.addEventListener('input', function () { remember(card); });
    Array.prototype.forEach.call(card.querySelectorAll('[data-choose]'), function (b) {
      b.addEventListener('click', function () {
        var d = read(card);
        d.decided = d.decided === b.dataset.choose ? null : b.dataset.choose;
        drafts[key] = d;
        core.save(store, key, rev, d);
        paint();
      });
    });
    var clearBtn = card.querySelector('[data-clear]');
    if (clearBtn) clearBtn.addEventListener('click', function () {
      apply(card, {}); delete drafts[key]; core.clear(store, key); paint();
    });
    var one = card.querySelector('[data-submit-one]');
    if (one) one.addEventListener('click', function () {
      var status = f.querySelector('.ads-form__status');
      if (!core.isReady(drafts[key])) {
        status.textContent = 'Pick an answer, write one, or choose Decline or Put aside first.';
        return;
      }
      one.disabled = true;
      status.textContent = 'Sending…';
      send([card], function (failed) {
        if (failed.length) { one.disabled = false; status.textContent = failed[0].error; }
      });
    });
  });
  function send(list, done) {
    var answers = core.batch(list.map(function (c) {
      return { key: c.dataset.key, draft: drafts[c.dataset.key], revision: c.dataset.revision };
    }));
    var byKey = {};
    list.forEach(function (c) { byKey[c.dataset.key] = c; });
    mm.post('/api/deck/answers', { answers: JSON.stringify(answers) }).then(function (r) {
      var results = r.results || [];
      if (!results.length) {
        done([{ key: '', error: r.error || 'That did not go through; nothing was sent.' }]);
        return;
      }
      var sent = results.filter(function (x) { return x.ok; });
      var failed = results.filter(function (x) { return !x.ok; });
      sent.forEach(function (x) { core.clear(store, x.key); });
      var title = function (x) {
        var c = byKey[x.key];
        return c ? c.querySelector('.deck-form').dataset.title : x.key;
      };
      var changed = failed.filter(function (x) { return x.changed; });
      if (!sent.length && !changed.length) { done(failed); return; }
      if (!sent.length) {
        // The manager revised a card after this page loaded: nothing was sent. Reload
        // so the new version shows; the draft stays and the card offers it back.
        mm.flash(changed.map(function (x) { return x.error; }).join(' '), 'warning');
        location.reload();
        return;
      }
      var href = sent.length === 1 ? '__ANSWERED__' +
        encodeURIComponent(sent[0].key).replace(/%3A/g, ':').replace(/%2F/g, '/')
        : '__ANSWERED_PATH__';
      var first = sent[0], firstCard = byKey[first.key];
      var text = sent.length === 1
        ? 'Sent: ' + title(first) + ' — ' +
          core.said(drafts[first.key], firstCard ? labels(firstCard) : {}) + '.'
        : 'Sent ' + sent.length + ' answers.';
      text += ' The manager will pick ' + (sent.length === 1 ? 'it' : 'them') + ' up.';
      if (failed.length) {
        text += ' Not sent: ' + failed.map(function (x) {
          return title(x) + ' (' + x.error + ')';
        }).join('; ') + '. A card still on the deck keeps its draft.';
      }
      mm.flash(text, failed.length ? 'warning' : 'success',
        { href: href, label: 'See what you answered' });
      location.hash = '';
      location.reload();
    });
  }
  // Another tab edited, cleared or sent a draft: show it here too, live. localStorage
  // is shared by every tab on this address (the server sends localhost here).
  window.addEventListener('storage', function (e) {
    if (!e.key || e.key.indexOf('mm-deck-draft:') !== 0) return;
    var key = e.key.slice('mm-deck-draft:'.length);
    var card = cards.find(function (c) { return c.dataset.key === key; });
    if (!card) return;
    var saved = core.load(store, key, card.dataset.revision);
    if (!saved) { delete drafts[key]; apply(card, {}); paint(); return; }
    if (saved.stale) return;
    drafts[key] = saved.draft;
    apply(card, saved.draft);
    paint();
  });
  var dialog = document.querySelector('[data-review]');
  var list = document.querySelector('[data-review-list]');
  var reviewStatus = document.querySelector('[data-review-status]');
  var confirmBtn = document.querySelector('[data-review-confirm]');
  if (open && dialog) {
    open.addEventListener('click', function () {
      var finished = ready();
      if (!finished.length) return;
      list.textContent = '';
      finished.forEach(function (c) {
        var d = drafts[c.dataset.key], li = document.createElement('li');
        var q = document.createElement('div');
        q.className = 'deck-review__q';
        q.textContent = form(c).dataset.title;
        var a = document.createElement('div');
        a.className = 'deck-review__a';
        var note = String(d.note || '').trim();
        a.textContent = core.said(d, labels(c)) + (note ? ' · Note: ' + note : '');
        li.appendChild(q); li.appendChild(a); list.appendChild(li);
      });
      confirmBtn.textContent = 'Confirm and send ' + finished.length;
      confirmBtn.disabled = false;
      reviewStatus.textContent = '';
      dialog.showModal();
      confirmBtn.focus();
    });
    document.querySelector('[data-review-cancel]').addEventListener('click', function () {
      dialog.close();
    });
    confirmBtn.addEventListener('click', function () {
      confirmBtn.disabled = true;
      reviewStatus.textContent = 'Sending…';
      send(ready(), function (failed) {
        confirmBtn.disabled = false;
        reviewStatus.textContent = 'Nothing was sent: ' + failed.map(function (x) {
          return x.error;
        }).join('; ');
      });
    });
  }
  paint();
})();
"""


def deck_script(answered_href: str, answered_path: str) -> str:
    """The deck's script for the app: the draft core, then the page wiring."""
    return CORE_JS + DECK_SCRIPT.replace("__ANSWERED_PATH__", answered_path).replace(
        "__ANSWERED__", answered_href
    )
