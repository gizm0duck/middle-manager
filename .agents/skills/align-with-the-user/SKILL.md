---
name: align-with-the-user
description: >-
  When and how to get the user's decisions so it happens the same way every time:
  a plan for them to review, or more than two things to align on, goes on the deck
  in the Command Center (one card per decision, `mm card add`), and a proposal to
  read goes in as a document (`mm doc add`), never a list of questions in the
  chat. Use whenever you are about to ask the user to approve, choose, rank,
  scope, or sign off on something, when you have put together a plan or proposal for
  review, and when the user asks to "align", "review the plan", "walk me through
  the options" or "what do you need from me".
user-invocable: true
---

# align-with-the-user

Alignment is the moment the user's judgment enters the work. It should look the
same every time, so the user always knows where to answer and nothing they say
gets lost in scrollback.

## The rule

Count the things you need from the user: each decision, open question, choice
between options, or plan they must approve is one thing.

| What you have | Where it goes |
| --- | --- |
| A plan or proposal for the user to review, of any size | The deck: a card to approve it, one card per decision in it |
| Work split into several pull requests | The deck: one plan card (`mm plan add`), approved once; the parts then start themselves |
| More than two things to align on | The deck: one card per decision |
| A rich proposal that is mostly reading (a write-up, mocks, a side-by-side comparison) | A proposal in the Command Center (`mm doc add`) for the reading, and its decisions as cards on the deck |
| Many interconnected things: a proposal or decision with dependencies, three or more pieces whose relationships are the point | A map in the Command Center (`mm map add`, the `connected-maps` skill); its decisions go on its nodes and become cards |
| One or two questions with clear options | The chat, each question standing on its own |
| A short progress report, an outcome, a finished answer | The chat (a written status update or meeting brief is a document: the `status-update` skill) |

Don't split a larger set across several chat turns to stay under the line. When
the count is borderline, use the deck. First-run onboarding, before a config exists
and the app can run, is the exception: it stays in the chat, as the runtime
contract's "First contact" describes.

The deck is the Command Center's *Your desk*, on its home page: the local web app the
supervisor runs, rendered live from mm state, holding every call that waits on the
user, one card at a time: your cards, todos blocked on them, plans, merges, a
performance review awaiting alignment. The user always answers in the same place.
An answer there is recorded straight into state (the same path as `mm deck
answer`, so it becomes a durable decision) and raises an event that wakes you; you
never have to ask them to paste anything back.

## Before you add a card

- **Decide what is yours to decide.** Only put a question on the deck when the
  answer is genuinely the user's: irreversible, outward-facing, a product or scope
  call, or something you could not resolve from the code, the docs or durable
  memory. Decide the rest yourself and say so in the card body ("Decided, tell me
  if this is wrong"), so the user can still overturn it.
- **One card, one decision.** Two to four options, each with a short label and
  what it means or costs. Mark the one that matches today's build with
  `--as-built` when there is one.
- **Recommend.** Every card carries your pick (`--recommend`, preselected on the
  page) and the body says why. The user should be able to agree with everything in
  one pass.
- **Quote them.** When the user's own words prompted the question, pass them as
  `--asked` so the card shows "You asked: …".
- **Describe, don't cite.** Say what each thing is. Never use a bare label like
  "1B", "§5" or "rev3" (the `review-surfaces` skill has the full rule).

## Add the cards and hand off

1. One `mm card add` per decision:

   ```bash
   mm card add --key saved-searches-limit --title "Cap saved searches per user?" \
     --body-file body.html \
     --option "none|No limit|What users get today" \
     --option "fifty|Fifty|Covers every account we have seen" \
     --recommend fifty --as-built none --repo web-app --asked "can we cap these?"
   ```

   The key is stable: adding it again while the card is open revises it in place
   (the user sees a new revision); a key the user already answered is refused, so
   a new question gets a new key. The body is HTML you write (context, evidence,
   a small table inside `.ads-table-wrap`). `mm card withdraw <key>` takes a card
   off when the question goes away. The app shows the change on the next load.
2. Tell the user in one line that it is waiting for them, with the app's URL
   (`mm app` prints it and opens their browser on it, `http://127.0.0.1:7717/`
   by default; a single card is `<url>#card=<key>`, and `mm card add` prints it).
   When the user runs the desktop app, give the `middle-manager://` link that
   `mm` prints on its `in the desktop app:` line instead. A card's body keeps formatting
   and drops scripts, styles, forms and ids. Never point them at a Lavish page or a file path. End
   your turn; never hold it open for the answer.
3. Their answer arrives as an `app_card_answered` event: `mm wait`, `mm watch`
   and the session hooks surface it. Run `mm app pending`: each answered card is
   already recorded (its decision is durable, so the same question is never asked
   twice) and its line says what to do next. Do it, then `mm app ack <id> --note
   "<what you did>"` (the user reads that note beside their answer), and report
   what you did. Don't ask again in the chat what is already on the deck.
   When the user answers in the chat instead, record it yourself with `mm deck
   answer <key> (--answer VALUE | --written TEXT | --decline | --put-aside)
   [--note TEXT]`.
4. A put-aside card stays on the deck, last; leave it until the user comes back
   to it. `mm deck list` shows what is still open.

## A proposal to read

A write-up the user should read and react to (a design, a comparison, a plan in
prose) goes into the app as a proposal: `mm doc add --key K --title T --file
proposal.md` (Markdown split on `##` headings, or HTML split on `<section>` or
`<h2>`). Adding the same key again revises it, and the user sees which sections
changed since they last looked. An HTML proposal follows "How it looks" in the
`manager-brief` skill (no stripes, tinted panels, chips, all-caps or matching cards).
They comment per section; each comment wakes you
(`app_doc_comment`). Read new ones with `mm doc comments K --unread` and answer
each with `mm doc resolve K <comment id> --note "…"`, which shows your reply under
it. Every decision in the proposal is its own card (`mm card add`), linked from
the document as `[the question](/#card=<key>)`, never a form in the document.

## Many interconnected things

When what you need the user to see is how pieces connect (a decision with
dependencies, a launch and what blocks it, an architecture, why something
broke), draw a map with the `connected-maps` skill: `mm map add --file map.json`.
Put each decision on the node it belongs to; it becomes a card on the deck
(`map:<map key>:<node id>`) that links back to the map, so it is answered like
every other card. Comments on pieces wake you as `app_map_comment`.

## A plan in several parts

When the work splits into several pull requests, the user approves the chain once,
on a plan card, instead of a card per part. Write the plan file (parts and what each
waits for, with a full brief for the first; the steps only the user can do) and run `mm plan
add --key K --title T --file plan.json`; the runtime contract's "Work in several
parts" has the format. The card puts the user's own steps at the top and says, for
every part, when it starts. Each part is a building block: a part
with `stack_on` starts once the part below has passed review, and its brief can be
written then, with what that block taught. Ask for `started` only for work that truly
doesn't depend on how the part below turns out. If the outline itself changes, put the
new plan on the deck with `--supersedes`, so the user approves it again. Once approved, every part starts by
itself when its turn comes, and each user step comes back as its own card at the
moment it is needed. Don't put the parts on the deck one at a time as well.

## When the app can't run

The app needs the supervisor (or `mm app serve`) on this machine. If it can't run
(the port is taken, the machine has no browser the user can reach), `mm deck`
still writes the deck as one static page; open it with the `review-surfaces`
skill's Lavish loop, the only place Lavish is still used, and each card's *Send
answer* shows the `mm deck answer` command for the user to paste back. If no page
can be opened at all, ask in the chat as a numbered list, each item standing on
its own with your recommendation, record each answer with `mm deck answer`, and
say why the app wasn't available so the cause gets fixed.
