---
name: connected-maps
description: >-
  Show the user many interconnected pieces at once as a map in the Command Center
  (`mm map add`): lanes of boxes with a status each, arrows with a reason, walks
  that trace a path, a side panel per piece with a comment box, and decisions that
  become cards on the deck. Use for a proposal or decision with dependencies, a
  question about how many parts connect (an architecture, a launch and its
  blockers, why something broke), or any time three or more pieces whose
  relationships are the point need explaining. Not for one decision (a card) or a
  proposal that is all prose (a document).
user-invocable: true
---

# connected-maps

Some answers are a picture: what blocks a launch, how a request crosses five
services, which of twelve changes a decision touches. Written as prose they turn
into a wall of "which depends on which". A map shows the pieces in lanes, the
arrows between them with the reason for each, and lets the user hover, click,
filter and walk through it. Each piece can be anything (a service, a repository,
a pull request, a ticket, a person, a decision, a risk, a step), and each map
defines its own statuses and lanes.

## When to draw one

| What you have | Where it goes |
| --- | --- |
| A proposal or decision whose parts depend on each other | A map |
| A question about how many parts connect: an architecture, a launch and its blockers, why something broke | A map |
| Three or more pieces whose relationships are the point | A map |
| One decision | A card (`mm card add`), not a map |
| A proposal that is mostly reading | A document (`mm doc add`) |
| A finished answer with no structure to explore | The chat |

## How to author one

Write the spec as JSON (the full field list is in
`src/middle_manager/command_center/maps.py`), then `mm map add --file map.json`.

- **The title states the takeaway** as a sentence: "Sharing can launch once the
  access check lands", not "Sharing launch map".
- **The summary answers first**: two to four short paragraphs, the answer in the
  first sentence. The list of maps shows only that sentence.
- **Lanes are the reader's mental groupings**, the way they would sketch it on a
  whiteboard (the services a request crosses, the stages of a launch), not the
  org chart. Order them so the main path runs left to right.
- **Statuses are defined per map**, each with a label, a one- or two-character
  icon and a tone (`good`, `active`, `todo`, `warn`, `risk`, `neutral`). Tones
  carry meaning only: green is done, red is risk. Never pick one for decoration;
  the app maps tones to the house colors, so a spec never carries a color.
- **Every edge has a reason in a few words** ("calls", "blocks", "must land
  first") and a kind: `flow` for the main path (solid), `feeds`, `blocks` or
  `decides` (dashed). Verify every edge against a source. An edge you could not
  verify goes in `not_verified`, not on the map.
- **One concept per walk.** A `path` walk pulses along the main path step by step
  (each step must be joined by an edge); a `spotlight` walk lights up a set, like
  "what blocks launch". Two or three walks at most.
- **Keep it under about 40 nodes.** Split a larger map into two that link to each
  other (`/maps/<key>#node=<id>` is a valid link).
- **Each node's description says what it is and what it needs**, in plain words,
  with `evidence` pointing at where you checked it. Titles must fit their box (26
  characters, subtitles 34); `mm map add` refuses longer ones.
- **Decisions go on nodes**, as `decision: {question, options, recommend}`. Each
  becomes a card on the deck (`map:<map key>:<node id>`). The user answers it on the
  deck or in the map's side panel, with the same result, and the card links back to
  the map with that node selected.
  Don't add a separate `mm card add` for the same question.
- Links are `https://` or a path in the app. Name sources in `sources` and put
  what you could not check in `not_verified`.
- Let the layout place the nodes: leave out `row` and mm orders each lane by
  dependency and lines boxes up with their neighbors. Set `row` only to fix a
  specific spot.

`mm map add` refuses a spec with any problem (unknown lanes or statuses, edges or
walks through missing nodes, duplicate ids, titles that don't fit, links that are
not https) and lists every problem at once. Fix them all and run it again.

## Hand it over, then read the answers

1. `mm map add --file map.json` prints the map's address
   (`http://127.0.0.1:7717/maps/<key>`). Give the user that URL in one line with
   the takeaway, and end your turn. A single piece is `<url>#node=<id>`.
2. The user comments on pieces in the side panel. Each comment raises
   `app_map_comment`, which wakes you; `mm app pending` lists it with the command
   that finishes it. Read new ones with `mm map comments <key> --unread`.
3. A decision answered on the deck arrives as `app_card_answered`, like every
   card: do its next step, then `mm app ack <id> --note "<what you did>"`.
4. Revise the map with `mm map add` on the same key: the old spec is kept, and
   the pieces that changed since the user last looked carry a "changed" marker.
   An open decision card is updated in place; an answered one is never asked
   again; one whose node lost its decision is withdrawn.
5. Reply to each comment with `mm map resolve <key> <comment id> --note "…"`; the
   reply shows under it.

`mm map list` and `mm map show <key> [--json]` show what is on each map, what
changed, and which decisions are still open.
