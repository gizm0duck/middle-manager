---
name: align-with-the-user
description: >-
  When and how to get the user's decisions so it happens the same way every time:
  a plan for them to review, or more than two things to align on, goes on the deck
  (one standing Lavish page, one card per decision, `mm card add`), never a list
  of questions in the chat. Use whenever you are about to ask the user to approve, choose, rank, scope,
  or sign off on something, when you have put together a plan or proposal for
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
| A rich proposal that is mostly reading (mocks, a side-by-side comparison) | A one-off Lavish review surface for the reading, and its decisions as cards on the deck |
| One or two questions with clear options | The chat, each question standing on its own |
| A status report, an outcome, a finished answer | The chat |

Don't split a larger set across several chat turns to stay under the line. When
the count is borderline, use the deck.

The deck is one standing page (`mm deck` renders it from mm state) holding every
call that waits on the user, one card at a time: your cards, todos blocked on
them, a performance review awaiting alignment. The user always answers in the
same place, and their answers come back into the session (`lavish-review drain`)
instead of staying in a browser tab.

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
   off when the question goes away. Each command re-renders the deck and prints its
   path.
2. Load the `review-surfaces` skill for the loop: `lavish-review open <deck path>`,
   then tell the user in one line that the deck is up, and end your turn. Never
   hold the turn open for the answer. The deck is one file, so if it is already
   open, re-rendering is enough; tell the user to reload.
3. On their next message, or when they say they've answered, `lavish-review drain
   <deck path>`. Each queued answer names its card and carries the command that
   records it: run `mm deck answer <key> (--answer VALUE | --written TEXT |
   --decline | --put-aside) [--note TEXT]` for every one. That records a durable
   decision (so the same question is never asked twice) and prints what to do
   next for that card. Do it, and report what you did. Don't ask again in the chat
   what is already on the deck.
4. A put-aside card stays on the deck, last; leave it until the user comes back
   to it. `mm deck list` shows what is still open.

## A plan in several parts

When the work splits into several pull requests, the user approves the chain once,
on a plan card, instead of a card per part. Write the plan file (parts with their
briefs and what each waits for; the steps only the user can do) and run `mm plan
add --key K --title T --file plan.json`; the runtime contract's "Work in several
parts" has the format. The card puts the user's own steps at the top and says, for
every part, when it starts. Default to stacked and parallel: a part with
`stack_on` starts as soon as the part below has a branch. Ask for `merged` only
when the later part truly cannot start before. Once approved, every part starts by
itself when its turn comes, and each user step comes back as its own card at the
moment it is needed. Don't put the parts on the deck one at a time as well.

## When Lavish isn't there

The deck still works: each card's *Send answer* shows the `mm deck answer`
command for the user to paste back. If the page can't be opened at all, ask in
the chat as a numbered list, each item standing on its own with your
recommendation, record each answer with `mm deck answer`, and say why the deck
wasn't available so the cause gets fixed.
