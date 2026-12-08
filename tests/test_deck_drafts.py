"""Waiting on you is worked through, then submitted: every answer is a draft until it is sent."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from middle_manager import deck, deck_page
from middle_manager.command_center import answered, deck_drafts, server, wake
from middle_manager.state import init_db, store
from test_command_center import HOSTILE, TOKEN, _card, _get, _post


@pytest.fixture
def conn(mm_home):
    c = init_db()
    store.add_repo(
        c, name="web-app", origin="/o", local_path="/l", default_branch="main", base_sha="0" * 40
    )
    return c


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


def _batch(app, answers, **kw):
    response = _post(app, "/api/deck/answers", {"answers": json.dumps(answers)}, **kw)
    return response.status, json.loads(response.body)


# --------------------------------------------------------------------------- the page


def test_nothing_on_a_card_submits_it_but_submit_answer(app, conn) -> None:
    _card(conn)
    body = _get(app, "/").body
    form = body[body.index('<form class="ads-form deck-form"') : body.index("</form>")]
    # No option is picked for the user, and nothing in the form is a submit button.
    assert " checked" not in form
    assert 'type="submit"' not in form
    for marker in ("data-submit-one", 'data-choose="decline"', 'data-choose="put_aside"'):
        assert marker in form, marker
    assert "Submit answer<" in form and "Send answer" not in form
    assert "data-ready-marker hidden" in body and "data-ready-count" in body
    assert "data-submit-open" in body and "<dialog" in body and "data-review-confirm" in body
    assert "data-submitbar hidden" in body, "the batch bar waits for two ready answers"
    assert "<noscript>" in body and "nothing here is sent without it" in body


def test_moving_and_picking_send_nothing() -> None:
    # The pager and the number keys only show cards and check radios: no request at all.
    for call in ("fetch(", "mm.post(", "XMLHttpRequest", "sendBeacon", ".submit("):
        assert call not in deck_page.PAGER_SCRIPT, call
    script = deck_drafts.DECK_SCRIPT
    # The deck's one request is the submit, and the form's own submit is always swallowed.
    assert script.count("mm.post(") == 1 and "mm.post('/api/deck/answers'" in script
    assert "fetch(" not in script and "sendBeacon" not in script
    assert "f.addEventListener('submit', function (e) { e.preventDefault(); });" in script
    send_calls = [m.start() for m in re.finditer(r"\bsend\(", script)]
    assert len(send_calls) == 3, "defined once, called from Submit answer and Confirm"
    # There is no keyboard shortcut that submits.
    keys = deck_page.PAGER_SCRIPT[deck_page.PAGER_SCRIPT.index("keydown") :]
    assert "send(" not in keys and ".post(" not in keys and ".click()" not in keys


def test_a_card_carries_its_revision_and_a_revision_changes_it(app, conn) -> None:
    _card(conn)
    first = re.search(r'data-revision="([^"]+)"', _get(app, "/").body).group(1)
    _card(conn, title="Cap saved searches at fifty?")  # the same key again: a revision
    second = re.search(r'data-revision="([^"]+)"', _get(app, "/").body).group(1)
    assert first.startswith("1:") and second.startswith("2:") and first != second


def test_drafts_live_in_the_browser_shared_by_every_tab() -> None:
    script = deck_drafts.CORE_JS + deck_drafts.DECK_SCRIPT
    assert "window.localStorage" in script and "sessionStorage" not in script
    assert "window.addEventListener('storage'" in script
    # A field the user is in is never overwritten from another tab.
    assert "if (box && box !== focused)" in script and "if (!inRadios)" in script
    # Saving a draft never reaches the server.
    assert "/api/deck/draft" not in script


def test_the_static_page_still_sends_each_card_on_its_own(conn) -> None:
    _card(conn)
    html = deck_page.render(deck.open_cards(conn))
    assert 'type="submit" name="action" value="answer"' in html and " checked" in html
    assert "data-submit-open" not in html


# --------------------------------------------------------------------------- submitting


def test_the_batch_sends_only_what_it_is_given_and_wakes_the_manager_per_card(app, conn) -> None:
    _card(conn, "a", "First?")
    _card(conn, "b", "Second?")
    _card(conn, "c", "Third?")
    status, data = _batch(
        app,
        [
            {"key": "a", "action": "answer", "value": "fifty", "note": "per site"},
            {"key": "b", "action": "written", "written": "Only admins"},
        ],
    )
    assert status == 200 and data["ok"]
    assert [r["key"] for r in data["results"]] == ["a", "b"]
    assert {c.key for c in deck.open_cards(conn)} == {"c"}, "the unfinished card stays"
    assert [json.loads(r["payload"])["card"] for r in wake.pending(conn)] == ["a", "b"]
    body = _get(app, answered.PATH).body
    assert 'id="answered-a"' in body and "per site" in body and "“Only admins”" in body
    assert 'data-pickup="waiting"' in body


def test_submit_just_this_one_is_a_batch_of_one(app, conn) -> None:
    _card(conn, "a")
    _card(conn, "b")
    status, data = _batch(app, [{"key": "b", "action": "decline"}])
    assert status == 200 and data["ok"] and data["results"][0]["request"]
    assert [c.key for c in deck.open_cards(conn)] == ["a"]


def test_a_partial_failure_says_which_card_failed(app, conn) -> None:
    _card(conn, "a")
    _card(conn, "b")
    deck.answer(conn, "b", action="decline")  # answered elsewhere meanwhile
    status, data = _batch(
        app,
        [
            {"key": "a", "action": "answer", "value": "none"},
            {"key": "b", "action": "answer", "value": "none"},
            {"key": "a2", "action": "explode"},
            {"key": HOSTILE, "action": "answer", "value": "x"},
        ],
    )
    assert status == 200 and not data["ok"]
    by = {r["key"]: r for r in data["results"]}
    assert by["a"]["ok"]
    assert not by["b"]["ok"] and "already declined" in by["b"]["error"]
    assert by["a2"]["error"] == "unknown action"
    assert not by[HOSTILE]["ok"]
    assert len(wake.pending(conn)) == 1


def test_an_answer_to_a_card_revised_since_the_page_loaded_is_refused(app, conn) -> None:
    # A tab opened before the manager revised the card holds the old revision. Its
    # answer must not approve the new version, which the user never saw.
    _card(conn)
    seen = re.search(r'data-revision="([^"]+)"', _get(app, "/").body).group(1)
    _card(conn, title="Cap saved searches at fifty, and delete the rest?")  # a revision
    answers = [{"key": "limit", "action": "answer", "value": "fifty", "revision": seen}]
    status, data = _batch(app, answers)
    assert status == 200 and not data["ok"]
    result = data["results"][0]
    assert not result["ok"] and result["changed"] and "changed after this page" in result["error"]
    assert deck.find(conn, "limit") is not None and wake.pending(conn) == []
    response = _post(app, "/api/deck/answer", {"key": "limit", "value": "fifty", "revision": seen})
    assert response.status == 409 and json.loads(response.body)["changed"]
    # The page now shows the new revision; answering that one goes through.
    current = re.search(r'data-revision="([^"]+)"', _get(app, "/").body).group(1)
    assert current != seen and current == deck.answer_revision(deck.find(conn, "limit"))
    answers[0]["revision"] = current
    status, data = _batch(app, answers)
    assert status == 200 and data["ok"] and deck.find(conn, "limit") is None


def test_a_derived_card_changes_revision_when_its_item_does(conn) -> None:
    # A plan rewritten under the same key keeps revision 1 but changes its stamp.
    card = deck.Card(key="plan:x", kind="plan", title="Approve?", stamp="2026-12-01T00:00:00")
    later = deck.Card(key="plan:x", kind="plan", title="Approve?", stamp="2026-12-02T00:00:00")
    assert deck.answer_revision(card) != deck.answer_revision(later)


def test_the_page_sends_the_revision_and_reloads_on_a_changed_card() -> None:
    script = deck_drafts.deck_script(answered.anchor_href(""), answered.PATH)
    assert "revision: c.dataset.revision" in script
    assert "x.changed" in script and "location.reload()" in script


def test_the_batch_has_the_same_checks_as_one_answer(app, conn) -> None:
    _card(conn)
    answers = [{"key": "limit", "action": "answer", "value": "fifty"}]
    for case in ({"token": None}, {"token": "wrong"}, {"origin": "http://evil.test"}):
        status, _ = _batch(app, answers, **case)
        assert status == 403, case
    assert deck.find(conn, "limit") is not None and wake.pending(conn) == []
    for bad in ("nope", "{}", "[]"):
        response = _post(app, "/api/deck/answers", {"answers": bad})
        assert response.status == 400, bad
    status, data = _batch(app, [{"key": "x", "action": "decline"}] * 51)
    assert status == 400 and "at most 50" in data["error"]


def test_the_toast_after_a_submit_links_to_the_answers() -> None:
    script = deck_drafts.deck_script(answered.anchor_href(""), answered.PATH)
    assert "'/answered#answered-' +" in script and ": '/answered';" in script
    assert "label: 'See what you answered'" in script
    assert "Not sent: " in script and "keeps its draft" in script


# --------------------------------------------------------------------------- the draft rules

_CORE_TEST = r"""
const assert = require('assert');
const core = mmDeckCore;
function Storage() {
  const m = new Map();
  return {
    get length() { return m.size; },
    key(i) { return Array.from(m.keys())[i] ?? null; },
    getItem(k) { return m.has(k) ? m.get(k) : null; },
    setItem(k, v) { m.set(k, String(v)); },
    removeItem(k) { m.delete(k); },
  };
}
const W = core.WRITTEN;
// What counts as ready.
assert.strictEqual(core.isReady(null), false);
assert.strictEqual(core.isReady({ note: 'just a note' }), false);
assert.strictEqual(core.isReady({ choice: 'fifty' }), true);
assert.strictEqual(core.isReady({ choice: W, written: '  ' }), false);
assert.strictEqual(core.isReady({ choice: W, written: 'mine' }), true);
assert.strictEqual(core.isReady({ decided: 'decline' }), true);
assert.strictEqual(core.isReady({ decided: 'put_aside' }), true);
// Saved per card and revision; a refresh (a new load) finds it; a revision flags it.
const s = Storage();
core.save(s, 'limit', '1:t1', { choice: 'fifty', note: 'per site' });
let got = core.load(s, 'limit', '1:t1');
assert.strictEqual(got.stale, false);
assert.strictEqual(got.draft.choice, 'fifty');
assert.strictEqual(got.draft.note, 'per site');
assert.strictEqual(core.load(s, 'limit', '2:t2').stale, true);
assert.strictEqual(core.load(s, 'other', '1:t1'), null);
// An empty draft is not kept; clearing removes it.
core.save(s, 'limit', '1:t1', { choice: null, written: '', note: ' ' });
assert.strictEqual(core.load(s, 'limit', '1:t1'), null);
core.save(s, 'a', 'r', { choice: 'x' });
core.clear(s, 'a');
assert.strictEqual(core.load(s, 'a', 'r'), null);
// Only finished drafts are sent, each as the answer the server takes.
const out = core.batch([
  { key: 'a', draft: { choice: 'fifty', note: ' n ' } },
  { key: 'b', draft: { note: 'unfinished' } },
  { key: 'c', draft: { choice: W, written: ' mine ' } },
  { key: 'd', draft: { choice: 'fifty', decided: 'decline' } },
  { key: 'e', draft: null },
]);
assert.deepStrictEqual(out, [
  { key: 'a', note: 'n', action: 'answer', value: 'fifty' },
  { key: 'c', note: '', action: 'written', written: 'mine' },
  { key: 'd', note: '', action: 'decline' },
]);
// The revision the card was drawn at goes with its answer, when there is one.
assert.deepStrictEqual(core.batch([{ key: 'a', draft: { choice: 'x' }, revision: '2:t' }]),
  [{ key: 'a', note: '', revision: '2:t', action: 'answer', value: 'x' }]);
// What the user said, in words, and the counts the page shows.
assert.strictEqual(core.said({ choice: 'fifty' }, { fifty: 'Fifty' }), 'Fifty');
assert.strictEqual(core.said({ choice: W, written: 'mine' }, {}), '“mine”');
assert.strictEqual(core.said({ decided: 'put_aside' }, {}), 'Put aside');
assert.strictEqual(core.readyText(3), '3 ready to submit');
assert.strictEqual(core.submitLabel(1), 'Submit 1 answer');
assert.strictEqual(core.submitLabel(3), 'Submit 3 answers');
// Drafts of cards no longer open are dropped; others (and other keys) stay.
const p = Storage();
core.save(p, 'open', 'r', { choice: 'x' });
core.save(p, 'gone', 'r', { choice: 'x' });
p.setItem('unrelated', '1');
assert.strictEqual(core.prune(p, { open: true }), 1);
assert.notStrictEqual(core.load(p, 'open', 'r'), null);
assert.strictEqual(core.load(p, 'gone', 'r'), null);
assert.strictEqual(p.getItem('unrelated'), '1');
console.log('ok');
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_draft_rules(tmp_path) -> None:
    script = tmp_path / "core_test.js"
    script.write_text(deck_drafts.CORE_JS + _CORE_TEST, encoding="utf-8")
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
