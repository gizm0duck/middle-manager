# Example brief: show the delivery state on the order page

This is a complete brief in the shape `mm brief lint` accepts, kept short. The
four outcome sections come first because they are what the worker plans
against, what steering is checked against, and what every continuation packet
carries (see below). The sections after them say what is already known: the
starting commit, checked facts, sibling work and the repo rules that apply.

A brief says what and why, not how. Which tests to run, where evidence goes and
what to do when a gate fails are not here: the worker preamble and the repo's own
rules cover them, and the worker's plan note says which checks it will use. See
the `brief-a-worker` skill for why each section exists.

## Goals

- The order page shows a delivery state line ("Packed", "Out for delivery",
  "Delivered at 14:02") for every order that has one; orders without one show
  nothing new. Acceptance: the three fixture orders in `tests/fixtures/orders/`
  render the three lines exactly as the copy file has them.
- The authoritative contract is `docs/contracts/orders.md` §3 (frozen 2026-09-01).
- The report's Verified section shows the three fixture orders as rendered, as
  after captures.

## Intent

Support agents answer "where is my order" by opening the order page; today they
open the courier tool as well. The outcome is the answer on the page. Reading it
from the existing `delivery_events` table is the suggested route, not the
requirement — if the table cannot give the state, say so under "Flagged, not
done" rather than inventing a second source.

## In scope

- `web/orders/page.py`, `web/orders/templates/order.html`, and their tests.
- A read of `delivery_events` through the existing repository class.
- The copy file's three new strings, added verbatim from `docs/copy/orders.md`.
- Pre-authorised adjacent changes: the copy file's index entry and the snapshot
  fixture it regenerates. Nothing else outside the files above.

## Out of scope

- No courier-tool integration, polling, or webhook — the table is the source.
- No redesign of the order page and no new components; one line in the existing
  summary card.
- No changes to `delivery_events` or its migrations; if the state cannot be
  derived from it, stop and flag.
- No backfill of historical orders; no speculative caching.

## Starting commit

`git fetch origin main` then `git reset --hard origin/main`; you must see
`4a37e1a9`. The PR opens against `main`.

## Known facts

Read at `4a37e1a9`, the remote tip after `mm repo sync shop` on 2026-12-03.

- `delivery_events.state` holds `packed`, `out_for_delivery` and `delivered`
  (`db/schema.sql:212`).
- The copy file has no delivery strings yet: `git grep -n "Out for delivery"
  docs/copy/` prints nothing.
- The summary card is `web/orders/templates/order.html:40-58`.

## Sibling work

- The refund email task changes `web/emails/` only. Nothing else in flight
  touches `web/orders/`.

## Rules that apply

The environment block lists the repo's rule files as `path@shortblob`. These
govern this change:

- `AGENTS.md@3f2c1d0`: a page change ships with a snapshot test.
- `web/AGENTS.md@9b8e7a6`: user-facing strings come only from `docs/copy/`.

## Plan note

blocking: stop after posting and wait for the manager's reply.

<!-- brief ends -->

---

## What a continuation packet looks like

A resume or steer replaces the worker's instructions for the turn. So that it
stands on its own, the runtime appends the brief's four sections to every
message it delivers (`resumed` events record `scope_preserved: true`). A
deliberate scope change is something the message *says*; it is never something
the packet drops. For `mm steer <task> --message "Also handle orders whose
latest event is a return; render it as 'Returned'"`, the worker receives:

```text
Also handle orders whose latest event is a return; render it as 'Returned'

--- Standing scope, carried from the brief. It is unchanged unless the message above says otherwise; anything it excludes stays excluded. ---

## Goals
- The order page shows a delivery state line ("Packed", "Out for delivery",
  "Delivered at 14:02") for every order that has one; orders without one show
  nothing new. Acceptance: the three fixture orders in `tests/fixtures/orders/`
  render the three lines exactly as the copy file has them.
- The authoritative contract is `docs/contracts/orders.md` §3 (frozen 2026-09-01).
- The report's Verified section shows the three fixture orders as rendered, as
  after captures.

## Intent
Support agents answer "where is my order" by opening the order page; today they
open the courier tool as well. The outcome is the answer on the page. Reading it
from the existing `delivery_events` table is the suggested route, not the
requirement — if the table cannot give the state, say so under "Flagged, not
done" rather than inventing a second source.

## In scope
- `web/orders/page.py`, `web/orders/templates/order.html`, and their tests.
- A read of `delivery_events` through the existing repository class.
- The copy file's three new strings, added verbatim from `docs/copy/orders.md`.
- Pre-authorised adjacent changes: the copy file's index entry and the snapshot
  fixture it regenerates. Nothing else outside the files above.

## Out of scope
- No courier-tool integration, polling, or webhook — the table is the source.
- No redesign of the order page and no new components; one line in the existing
  summary card.
- No changes to `delivery_events` or its migrations; if the state cannot be
  derived from it, stop and flag.
- No backfill of historical orders; no speculative caching.
```

Had that steer been meant to change a boundary — say, allowing a schema change —
the message would have to say so explicitly ("Out of scope is amended: a
migration adding `returned_at` is now in scope"), because the standing block
still says the opposite and the worker is told the message wins only where it
speaks.
