---
name: review-surfaces
description: >-
  How Middle Manager shows the user what it needs from them and collects their
  answers without freezing the conversation: the Command Center, the local web app
  the supervisor runs, with the deck of decisions (`mm card add`) and proposals to
  comment on (`mm doc add`) and maps of many connected pieces (`mm map add`). Use for every alignment the `align-with-the-user`
  skill sends here (a plan for review, or more than two things to align on), and
  whenever you want to show the user something richer than prose and get comments
  back. Lavish (the bundled `lavish-review` script) is only the fallback for an
  installation where the app can't run. Mechanics live in `mm`; this skill owns
  the judgment: when to use a surface and how to run the loop.
user-invocable: false
---

# review-surfaces

A plan for the user to review, or more than two things to align on, always goes on
the deck: the `align-with-the-user` skill owns that rule and the shape of a card,
and this skill owns the mechanics. Beyond that, a write-up that is mostly reading
goes into the app as a proposal, and its decisions go on the deck as cards. Either
way, put it in the app and hand control back to the user. The cardinal rule:
**never hold your turn open waiting for their feedback.** A review is a hand-off:
you put it up, step back, and pick up their answers when they arrive.

## The Command Center: where alignments go

The Command Center is a local web app (`mm app` prints its URL, by default
`http://127.0.0.1:7717/`) that the supervisor runs, rendered live from mm's state
in the house design. Each command below that hands over a page prints its browser
URL (`show the user:`) and, on the next line, its `middle-manager://` link for the
desktop app; give the user the app link when they run the desktop app. You don't author its pages; you author cards and proposals:

```bash
mm card add --key K --title "…" --body-file body.html \
  --option "value|label|what it means" --option "…" --recommend value   # per decision
mm doc add --key K --title "…" --file proposal.md                       # a write-up to review
mm doc add --key K --title "…" --file brief.html --kind document         # a brief to read
mm map add --file map.json                  # many connected pieces (the connected-maps skill)
mm app                      # the URL, and opens the user's browser on it
# ... end your turn; the user answers and comments in the browser ...
mm app pending              # what they did, each with the command that finishes it
mm app ack ID --note "…"    # after an answered card's next step: what you did, for the user
mm doc resolve K ID --note "…"   # your reply to a comment, shown under it
mm app reply ID --text "…"       # your reply to a message from a workstream page
mm workstream sync --file ws.json   # keep the Workstreams page current (you define them)
```

*Your desk* is the deck, on the home page: every call waiting on the user, one card at a time
(your cards, todos blocked on them, plans, merges, a performance review awaiting
alignment). The user works through the cards in any order, and each answer stays a
draft in their browser until they submit it (all finished ones at once, or one
card on its own), so answers can arrive in a batch. A submitted answer goes through
the same path as `mm deck answer`, so it is a durable decision at once, and it
raises an event (`app_card_answered`) per card that
wakes you through `mm wait`, `mm watch` and the session hooks. *Proposals* holds
your write-ups section by section with a comment box on each; a comment raises
`app_doc_comment`. Link a decision from a proposal as `[the question](/#card=K)`.

Proposal or document: a *proposal* (the default) asks for the user's review: a
plan, a design, a recommendation they should push back on. A *document*
(`--kind document`) is something to read with no review asked: a meeting brief, a
status overview, a research summary. Documents live under *Documents*, and each
is shown as one whole page, exactly as you wrote it: no sections, no comment
boxes. The user comments by clicking a part of the page (a paragraph, a list item,
a table row) or selecting text; the comment carries a quote of that text,
and raises the same `app_doc_comment`. `mm doc comments K` shows the quote; a
comment whose part you rewrote in a later revision is listed as on an earlier
version, so keep unchanged text unchanged when you revise. Revising a key without
`--kind` keeps the kind it has; a URL under the wrong area sends the user to the
right one. A document may be a full HTML page (`<!doctype html>` with its own
`<head><style>`): its stylesheet is kept, its scripts are dropped, and `<details>`
expands work. A status update has its own format and process: follow the
`status-update` skill, and the `manager-brief` skill for the layout of one meant
for a manager or stakeholder.
When many interconnected things are the point (a proposal or decision with
dependencies, three or more pieces whose relationships matter), use a map instead
of prose: *Maps* (`/maps`) draws them in lanes with the reason on every arrow, the
`connected-maps` skill says how to author one, its decision nodes become cards,
and a comment on a piece raises `app_map_comment`.
When the user asks what the team is working on, or what a worker was told and
said back, point them at *Tasks* (`/tasks`): every active task, and under each one
its conversation with the worker, read straight from mm's record. It changes nothing.
`mm deck list` is still the one answer to "what do you need from me".
*Workstreams* (`/workstreams`) is where the user coordinates with you: every piece of
work, active first (worked out from what it links to, never set by hand), each with
its tasks, linked items, outside links and a message box to you. You keep it current
with `mm workstream sync --file ws.json` whenever work starts, changes or finishes and
at every handoff; open work you have not filed shows there as *Unsorted*. A message
raises `app_message`; answer it with `mm app reply ID --text "…"`, shown under it.

The app shows when you last checked in (any `mm status`, `mm wait`, `mm deck`,
`mm inbox sync` or `mm app pending`), so the user can tell a quiet day from a
stopped session.

## When the app can't run: Lavish

Use this only on an installation where the Command Center can't run. `mm deck`
still writes the deck as one static page (`<MM_HOME>/run/deck.html`), and each
card's form queues one Lavish prompt carrying the `mm deck answer` command that
records it; without Lavish the page shows that command for the user to paste back.

```bash
mm deck                     # re-render; prints the deck path and a count
scripts/lavish-review open <deck path>
# ... end your turn; the user answers card by card, then presses Send to Agent ...
scripts/lavish-review drain <deck path>
mm deck answer K --answer value [--note "…"]   # for each queued answer
```

## Pick a Lavish surface (fallback only, for a one-off reading surface)

- **Rich (preferred when available): `lavish-axi`.** An interactive HTML surface the
  user can annotate. Drive it with the bundled script, never by calling
  `lavish-axi poll` yourself (that long-polls and will freeze your turn):

  ```bash
  scripts/lavish-review new   <file> --title "…"   # scaffold from the shipped default (below)
  scripts/lavish-review open  <file>   # opens the surface + backgrounds the poller
  # ... end your turn; let the user annotate ...
  scripts/lavish-review drain <file>   # read whatever they've left (non-blocking)
  scripts/lavish-review stop  <file>   # when you're done with the surface
  ```

  Author the HTML yourself. Learn `lavish-axi`'s current authoring surface live
  (`lavish-axi --help`, `lavish-axi playbook <id>` — `input` for anything that
  collects decisions) — do not assume flags. Advanced authoring is fine; just never
  foreground the poll.

## Pick the design

Every surface uses the installation's design unless the user asks for another
look. Say which one you used when you hand the surface over.

1. **The user named a look or a design system for this surface** — use that.
2. **Otherwise, the installation's design: `lavish-review new`.** By default that
   is Middle Manager's house design, the same for every installation: one
   self-contained file with the house stylesheet (`assets/ads.css`, an
   Atlassian-style system: ADS-named tokens, light and dark, lozenges, section
   messages, dynamic tables, stat tiles, cards, native-control forms, disclosures)
   inlined into the house layout (`assets/surface.html`: header → key numbers →
   verdict → one card per decision with its own *Queue answer* form → evidence
   table → folded reference). Replace the placeholder content; keep the classes.
   An installation that wants its own look puts it in `<MM_HOME>/review-surfaces/`:
   `style.css` is appended after the house stylesheet (restyle the tokens, or
   replace any rule), and `surface.html` replaces the house layout (it places the
   stylesheet with `/*__ADS_CSS__*/` and the title with `__TITLE__`). The script
   picks them up and says which design it used.
3. **A mock of a specific product's UI** — a proposed screen, a before and after —
   renders *that product's* design system (its theme config, CSS tokens, component
   library, existing styled pages), shown inside the installation-styled surface.
   The surface around it stays in the installation's design.

Never fall back to the Tailwind/DaisyUI CDN snippet that `lavish-axi design`
suggests: the house design exists so surfaces from this manager look like one
product, render offline, and never depend on a CDN.

  Whichever source: no horizontal overflow at any nesting level (tables go inside
  `.ads-table-wrap`), native controls for choices, one queued prompt per decision
  from the form's submit — never from a radio change — and a clear *Send to Agent*
  path at the end.

- **Local fallback (always available): `mm`.** If `lavish-axi`/Node is missing, use
  the built-in surface: `mm artifact <run_id> --title ... --sections '[...]'` to
  write it, then `mm feedback <artifact_id>` to read the sidecar. Same shape:
  produce, hand back, drain later.

## The Lavish loop (fallback only)

1. Produce the surface (Lavish HTML, or `mm artifact`).
2. `lavish-review open <file>` (or just tell the user where the artifact is).
3. **Return to the user in one line** — "It's up; annotate it and tell me when
   you're ready." Then end your turn. Do not block.
4. When they say they've left notes (or on your next natural turn), `drain` /
   `mm feedback` to collect annotations, act on them, and report the outcome.
5. `stop` the poller when the review is finished.

If the browser says the agent is not listening, the background poller died:
`lavish-review open <file>` again re-arms it. When your harness offers a *tracked*
background job that wakes you on completion, prefer it over the sidecar poller and
arm `lavish-axi poll <file>` through that facility — the user's answer then
interrupts you rather than waiting for your next turn. Use the wrapper's sidecar
poller only when no completion-aware background facility exists. In either case,
hand the turn back immediately; never hold it open waiting for feedback.

## Write for someone who has not read the source

The surface is read by the user, not by you. Every card, row, badge, and option
must say what the thing *is* — "the plan step that adds per-item summaries and
links (second backend PR)", "the section of the plan on continuity" — never a bare
label like "1B", "§6.3", "rev3", "informs 1B/1D". A label may appear once, in
parentheses, after the description. Badges are the worst offender: a lozenge that
reads "gates PR 1B" is noise; "must be settled before the summaries-and-links PR
starts" is information. Read the finished surface as someone who has never opened
the plan; anything they would have to look up gets rewritten.

## Boundaries

- **Plumbing is the script's job, not yours.** Don't hand-roll `lavish-axi poll`,
  `&`, `nohup`, or pidfiles inline — call `lavish-review`.
- **A frozen prompt is never acceptable.** The only thing you ever block on is
  producing your reply. `mm wait` is a scripting primitive; in a live turn use it
  only as a non-blocking drain (`--timeout 0`), as the runtime contract says.
- Keep the machinery backstage in what you tell the user: "I've put the plan up for
  you to mark up" — not the command you ran.
