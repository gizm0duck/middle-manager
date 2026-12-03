---
name: manager-brief
description: >-
  Lay out a brief for a manager or stakeholder as one quiet page: a takeaway title,
  "What I need from you", "My concern", one row per workstream (its name, a status
  word from a fixed set, where it stands, what is next, an expand with every
  evidence link), the decision, a staffing or asks table, and a collapsed "Not
  verified, and sources". Ships a self-contained HTML template (light and dark).
  Use before a chat with a manager or stakeholder, for a weekly status for
  leadership, or whenever a status update is meant to be read by someone above or
  beside the user. The `status-update` skill still owns the research and the
  fact-checking; this skill owns the layout.
---

# Manager brief

A brief to a manager or stakeholder is read in the minute before a conversation,
often on a laptop between meetings. It has to show, at a glance, what you need from
them, what worries you, and where each workstream stands, and it has to hold up
when they ask "how do you know?". This skill fixes the layout so every brief reads
the same way; the `status-update` skill fixes how the facts in it are gathered and
checked. Use both: research with `status-update`, lay out with this.

## When to use it

- A brief before a one-to-one or a check-in with a manager or a stakeholder.
- A weekly status for leadership.
- Any status update the user will hand to, or walk through with, someone above or
  beside them. A catch-up for the user themself follows the `status-update` format
  instead.

## The template

Start from [`assets/template.html`](assets/template.html): one self-contained file
with its own stylesheet (light and dark, the rows, the table and the expands). In the
Command Center it takes the installation's own colors; opened on its own it uses the
fallbacks in the file. Copy it, replace every placeholder, and
delete the parts a brief does not need. Do not add scripts; the Command Center
drops them, and nothing in the layout needs one.

## The layout, top to bottom

1. **A takeaway title and a one-line subtitle.** The title is the sentence you
   would open the conversation with ("Search latency is back on track; the billing
   migration needs a second engineer"), never "Weekly status". The subtitle says
   what this is and when ("Brief for the weekly check-in, 2 December. Four
   workstreams, one decision.").
2. **"What I need from you."** The asks, numbered, each one a thing they can say yes
   or no to. It comes first because it is why they are reading.
3. **"My concern."** The one thing that worries you, in a sentence and two or three
   supporting facts. Leave it out when there is none.
4. **"Where things stand": one row per workstream**, the ones in trouble first. Each
   row has:
   - the workstream's name and a status word from this fixed set, and no other:

     | Status | Class | Means |
     | --- | --- | --- |
     | At risk | `state risk` | will miss its date or goal without a change |
     | Watch, Slipping, Paused | `state warn` | moving, but not as planned |
     | Unstaffed | `state` | nobody is on it |
     | Done | `state` | finished and holding |

     Only trouble gets a color, and the word always says it too;
   - where it stands, with its one number in the sentence ("2 of 5 invoice types
     have moved");
   - one "Next:" line (what happens next, with its date) or "Gap:" line (what is
     missing for anything to happen);
   - a "Details and evidence" expand with the specifics and every evidence link:
     the pull requests, the tickets, the dashboards, the threads.
5. **"The decision to make."** The recommendation in bold, then the trade-off: what it
   costs, and what the alternative costs. One decision; if there are more, the
   others are asks.
6. **A staffing or asks table**, only when people or money are needed: the effort,
   its size (labeled an estimate), and why now.
7. **"Not verified, and sources"**, collapsed: every claim taken second-hand or not
   checked at its source and who it came from, then the sources consulted. Then a
   one-line footer with the date it was prepared.

## How it looks

The page reads like a well-set letter, not a control panel. Keep it that way:

- No colored stripes, tinted panels or boxes around sections. A heading and space
  separate them; a thin rule separates rows.
- No row of matching cards, and no big number over a small label. A number belongs
  in the sentence that says what it means.
- No pill or chip around a status, and no label above a heading. No all-caps.
- Color marks trouble only (At risk, Watch, Slipping, Paused) and never carries the
  meaning alone. "Done" needs no green.
- Use the template's color names. Do not add a color, a font, a shadow or an icon.

## Granularity

A row says what you would say aloud about that workstream in ten seconds: the
status, where it stands with its number, what is next. Everything else (dates, owners,
sub-steps, numbers behind the number, links) goes in its expand. If a row needs a
third sentence to make sense, rewrite it. The asks and the decision carry the
conversation; the rows are the evidence that it is grounded.

## Writing rules

The `status-update` skill's writing rules apply to every word here: plain
sentences, real numbers and dates instead of adjectives, every ticket or pull
request a link that says what it is, no em dashes, estimates labeled. In a brief,
every link also opens in a new tab (`target="_blank" rel="noopener"`), since the
reader is in the middle of something else.

## The process

1. **Research** each workstream in parallel and **check at the source**: follow
   the `status-update` skill's process (confirm at the system of record before
   saying something has *not* happened; check pull request and ticket states at the
   forge and the tracker, not from a summary).
2. **Fill the template** under the rules above.
3. **Store it** in the Command Center as a document: `mm doc add --key K --title
   "…" --file brief.html --kind document`, and give the user the URL it prints.
   The user reads it as one page and comments by clicking any part of it.
4. **Render it and look** before handing it over: open it in the Command Center or
   take a headless Chrome screenshot (`--headless=new --screenshot`), in light and
   dark and in a narrow window, and open an expand. Nothing should wrap awkwardly or
   run off the side, and every link should work.
5. **When the user corrects a fact,** revise in place under the same key and tell
   them in one line what changed. Leave the text you did not change exactly as it
   was, so the comments on it stay where they are.
6. **Export only to share outside the app**: `mm doc export K`, then the
   `export-proposals` skill's checks before it goes anywhere.
