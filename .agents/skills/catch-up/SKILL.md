---
name: catch-up
description: >-
  Brief the user when they come back from an absence (leave, a conference, a
  long project heads-down): find the real length of the gap, load what is
  already known, research it in parallel slices (key people and direct
  messages, the user's own team, leadership and org channels, cross-team work
  and product keywords), audit coverage before showing anything, offer a short
  topic menu on the deck, then build one page for the topics the user picks as
  a document in the Command Center (`mm doc add --kind document`), and seed a
  cursor per item so the next refresh only reads what is newer. Use when the
  user says they are back, asks "catch me up", "what did I miss", "I was out
  for N weeks", or wants a refresh of an earlier catch-up. The `chat-research`
  skill owns how each search is done; this skill owns the order and the page.
user-invocable: true
---

# Catch-up

Someone back from weeks away needs three things fast: what was decided without
them, what is waiting on them, and what is due this week. They do not need a
month of messages summarized. A catch-up that reads everything and shows
everything wastes their first morning; one that silently skips a source makes
them walk into a meeting not knowing the plan changed. This skill fixes the
order: measure the gap, research it with known coverage, let the user choose,
then write one page.

Every search in it follows the `chat-research` skill (start from what is known,
the right lookup for the job, the traps, the budgets). Read that first, and read
the installation's tool routing from its memory.

## 1. Find the real absence

The stated duration is a guess. One user said they had been out 30 days and had
been out two months. Find the user's **last message before the gap** (their most
recent message in the chat tool before the quiet stretch, or their last tracker
or review activity) and start the window there. If it differs from what they
said by more than a few days, say so in one line ("Your last message before the
break was on 2026-09-14, so I'm covering from then, not from October").

## 2. Load what's known

Before any new search: earlier catch-ups and status updates in Documents
(`mm doc list`), the installation's research memory, open todos (`mm todo list`)
and any cursors already set (`mm watermark list`). A refresh of an earlier
catch-up only reads from those cursors forward.

## 3. Fan out in parallel slices

Research the window in parallel, one helper per slice, each briefed with the
window, the people and channels for its slice, the `chat-research` rules and a
call budget (10 to 25 calls each):

| Slice | What it covers |
| --- | --- |
| Key people and direct messages | Messages to the user, mentions, and what their manager and closest collaborators said |
| The user's own team | The team's channels, its tracker board, pull requests and docs it changed |
| Leadership and org | Org and leadership channels, announcements, planning and reorg news |
| Cross-team work and product keywords | The projects and products the user depends on or ships into, by name |

Each slice returns:

- **Topics**, each with a one-line summary, dates, the people involved, what was
  decided, any ask on the user, and a link for every claim.
- **A coverage block:** what it read (sources, channels, the time range) and
  what it skipped, with why (no access, over budget, out of scope).

Merge the topics yourself: the same topic from two slices is one topic, and
links are deduped as `chat-research` says. A claim about a registered
repository's code is checked at its latest remote (`mm repo sync <name>`), with
the commit named.

## 4. Audit coverage before showing anything

Read every coverage block before the user sees a word. A slice that ran out of
budget, lost access or skipped a channel is either re-run or reported as a gap.
**Never present partial coverage as complete.** Cross-check every fact that
drives an action (a deadline, a decision, an ask on the user) against a second
source or the system of record, and trust the one with a link.

## 5. Checkpoint: a short topic menu

Do not build the page yet. Show a menu of **6 to 9 topics**, each with its bottom
line first and what is due this week, and let the user pick which to expand.
That is an alignment with more than two things, so it follows the
`align-with-the-user` skill: one card per topic on the deck (`mm card add`), with
the full page built only for the topics the user picks. A page built before they
choose is mostly the wrong page.

## 6. Build the page for the picked topics

Store it as a document: `mm doc add --key K --title "…" --file catch-up.html
--kind document`, and give the user the URL it prints. The layout:

1. **Bottom line:** two or three sentences on what changed and what needs them.
2. **This week's actions:** at most 6, each with why it matters and a link.
3. **One section per topic**, split into **decided**, **still open** and **your
   call** (what only the user can decide or answer).
4. **Dates ahead:** deadlines, launches and meetings in the next few weeks.
5. **Scope footer:** the topics skipped from the menu, each with its one urgent
   item if it has one; the sources not searched; and the areas you are least
   confident about.

Writing rules: real numbers and dates over adjectives ("2 of 3 migrations done,
the last due on the 18th", not "good progress"); every ticket, pull request and
thread is a link with a sentence that says what it is; no em dashes. Render it
and look before handing it over, as the `status-update` skill's process says.

## 7. Seed the cursors

For every item on the page, set a cursor (`mm watermark set KEY TIMESTAMP --note
"<query or thread id>"`) at the newest message you read. The next refresh runs
the same queries from there and only reads what is newer, then revises the same
document under the same key.
