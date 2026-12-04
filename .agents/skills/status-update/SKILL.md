---
name: status-update
description: >-
  Produce a status update in one consistent format and granularity: a brief for a
  chat with a manager or stakeholder, a weekly overview, or "where do things stand"
  across several workstreams. Stored in the Command Center as a document
  (`mm doc add --kind document`) and exported (`mm doc export`) only when it must
  be shared outside the app. Covers the format (takeaway title, unlabeled summary,
  one talking point per workstream with evidence links and an expand for the
  specifics, the ask, the decision to raise, what is not verified, sources), the
  writing rules, and the process: research workstreams in parallel, confirm any
  "has not happened" at the system of record, check pull request and ticket states
  at the source, render and look before handing it over, and revise in place when
  the user corrects a fact. An update meant for a conversation with a manager or
  stakeholder uses the `manager-brief` skill's layout; this skill still
  owns its research and fact-checking. Use when the user asks for a status update,
  a brief before a meeting, a weekly summary, "catch me up on X, Y and Z", or
  "what do I tell my manager".
---

# Status updates

A status update is read once, shortly before a conversation. It has to say where
things stand in the time it takes to walk into the meeting, and every claim in it
has to survive the question "how do you know?". This skill fixes one format and one
process so every update reads the same way and nothing in it is a guess dressed up
as a fact.

It is a **document**, not a proposal: something to read, with no review asked.
Store it with `mm doc add --kind document` (the `review-surfaces` skill owns the
Command Center mechanics). If a decision in it needs the user's answer, that
decision is a card on the deck, linked from the document.

**Meant for a manager or stakeholder?** When the update is a brief for a
conversation with a manager or stakeholder, or a weekly status for leadership, lay
it out with the `manager-brief` skill (its template has the asks, the concern, one
row per workstream and the decision). This skill still owns everything about
getting the facts right: the writing rules and the process below apply to it in
full. The format below is for every other update, such as a catch-up for the user
themself.

## The format

One HTML file; it may be a full page with its own `<style>` (the stylesheet is
kept, scripts are dropped). The Command Center shows it as one page, and the user
comments by clicking any part of it.

1. **Title: the takeaway as a sentence.** "Search rollout is on track; the billing
   migration needs a second engineer", not "Weekly status".
2. **Opening summary, unlabeled, 2 to 4 sentences.** The state of things overall,
   with the one decision or ask in **bold**. No heading above it; it is the first
   thing on the page.
3. **One talking point per workstream.** Each is an `<h3>` whose heading
   is a status headline: "Report export: works in staging, production slipping
   to January". Under it, 2 to 4 bullets, each with a link to its evidence (the
   pull request, the ticket, the dashboard, the thread). Then a `<details>` expand
   with the specifics: dates, numbers, owners, a small table if it helps.
   **Granularity rule:** the bullets are what you would say out loud in under a
   minute; everything else goes in the expand.
4. **The ask.** A table, one row per effort: the effort, its rough size (labeled an
   estimate), why now, and when staffing or support is needed.
5. **Decision to raise.** One recommendation, in bold, then the trade-off: what it
   costs, and what the alternative costs.
6. **Not verified.** Every claim taken second-hand or not checked at its source,
   each with who or what it came from. Empty is fine; say "Nothing: every claim
   above was checked at its source."
7. **Footer.** The date it was prepared and the sources consulted (systems,
   channels, people), each linked where it can be.

A skeleton:

```html
<!doctype html>
<html><head><meta charset="utf-8"><title>…</title>
</head><body>
<h1>Report export is on track; the import cleanup needs a second engineer</h1>
<p>Two of three workstreams are on schedule. Import cleanup is two weeks behind
because one engineer is covering it. <strong>Ask: one more engineer for import
cleanup from the 15th.</strong></p>
<h2>Workstreams</h2>
<h3>Report export: works in staging, production slipping to January</h3>
<ul>
  <li>All 14 report types pass in staging (<a href="…">test run</a>).</li>
  <li>Production waits on the storage quota increase (<a href="…">request</a>).</li>
</ul>
<details><summary>Specifics</summary>
  <table>…dates, owners, numbers…</table>
</details>
<h2>The ask</h2>
<table><tr><th>Effort</th><th>Rough size (estimate)</th><th>Why now</th><th>Needed by</th></tr>…</table>
<h2>Decision to raise</h2>
<p><strong>I recommend …</strong></p>
<p>What it costs, and what the alternative costs.</p>
<h2>Not verified</h2>
<ul><li>…, from …</li></ul>
<h2>Sources</h2>
<p>Prepared 2026-12-02. Sources: …</p>
</body></html>
```

It carries no stylesheet, so the Command Center's own applies. When a page truly
needs its own `<style>`, follow "How it looks" in the `manager-brief` skill: no
stripes, tinted panels, chips, all-caps or matching cards; color only for trouble.

## Writing rules

- Plain sentences. Real numbers and dates over adjectives: "3 of 5 endpoints
  migrated, the last due on the 18th", not "good progress".
- No bare ticket or pull request numbers: every one is a link, and the sentence
  says what it is ("the quota request", linked), so it reads without clicking.
- No em dashes; use a colon, a comma or a new sentence.
- A size is labeled as an estimate when it is one ("about two weeks, estimate").
- Keep it to what fits one read before a meeting. If a workstream needs more, it
  goes in that workstream's expand, not in more bullets.

## The process

1. **Research each workstream in parallel** when there are several: one helper per
   workstream, each told to return a link for every claim and to mark what it
   could not verify. Merge their findings yourself; do not paste them. Every
   search of chat and connected sources follows the `chat-research` skill: start
   from earlier updates and cursors, pick the lookup for the job, and report
   what was not searched.
2. **Check open pull request and ticket states at the source** (the forge, the
   tracker), not from a summary, a chat message or a helper's paraphrase. States
   change between the research and the meeting. A claim about a registered
   repository's code is read at its latest remote: `mm repo sync <name>` first,
   unless a ref is named, and the update says which commit was read.
3. **Before stating that something has not happened** (not sent, not merged, not
   shipped, not decided), confirm it at the system of record or with the owner.
   Absence of evidence in a chat search is not evidence. If you cannot confirm it,
   it goes under *Not verified*. This rule exists because a status update once said
   a customer email had not been sent when it had.
   **The same holds for why something happened.** A root cause ranked from
   reading the code is a guess until the team that owns the system confirms it.
   Label it as a guess in the text ("likely, from the code: …"), put it next to a
   link to the question you asked the owning team, and when they answer, correct
   it in place under the same key: the guess becomes their answer, with a link to
   it.
4. **Step back before you store it,** as the runtime contract's
   ["Step back before you answer"](../../../docs/manager-runtime.md#step-back-before-you-answer)
   asks: what you didn't read or couldn't see, what you inferred, what may have
   changed since you pulled it, and whether a ranking measures outcomes. Fix what
   that finds; what you can't settle goes under *Not verified*.
5. **Store it** as a document: `mm doc add --key K --title "…" --file update.html
   --kind document`, and give the user the URL `mm doc add` prints.
6. **Render it and look** before handing it over: open it in the Command Center,
   expand a `<details>`, check that every link works and that it fits one read.
7. **When the user corrects a fact,** fix the document under the same key (a new
   revision; the app marks what changed) and tell them in one line what changed.
   Leave the rest of the text exactly as it was: a comment stays on a part whose
   text did not change, and one on a rewritten part is listed as on an earlier
   version.
8. **Share outside the app** only when asked: `mm doc export K`, then follow the
   `export-proposals` skill to check the file before it goes anywhere.
