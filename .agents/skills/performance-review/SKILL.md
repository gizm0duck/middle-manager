---
name: performance-review
description: >-
  Wrap up the manager's own performance review: pull the evidence packet (outcomes,
  rework, incidents, decisions, and every reflection the team filed about their work
  and about the manager), judge what improved and what did not, propose one to three
  measurable experiments, sweep memory for stale notes and conflicting learnings,
  check active learnings for promotion to the runtime, record the review, and align
  it with the user. Use when the user asks to "do / wrap up / close out the
  performance review", "assess yourself", "how did you do", or when `mm` reports an
  assessment is due. Mechanics live in `mm assessment`, `mm reflect`, `mm memory
  sweep` and `mm learn`; this skill owns the judgment and the order.
user-invocable: true
---

# performance-review

A review is only worth doing if it changes what happens next. This skill turns the
evidence `mm` has been collecting — and the team's own words — into a short, honest
review and a plan the user has signed off on. Never a vanity exercise, never a wall
of numbers.

## Procedure

1. **Is one due, or is this a wrap-up?** `./bin/mm assessment status`.
   - `ready` / `awaiting_user` → an open cycle: complete or align it (steps 3 to 7).
   - Nothing open and the user asked anyway → `./bin/mm assessment tick`; if policy
     says none is due (cooldown, too little work), do a **wrap-up** instead: revisit
     the last aligned plan's experiments against the evidence since, and record the
     outcome (step 8). Run the memory sweep and the promotion check anyway
     (steps 3 and 6). Say plainly that no new cycle was opened and why.
2. **Read the evidence, all of it.** `./bin/mm assessment show <id>` gives the packet:
   completed runs, task outcomes, rework and steering counts, incidents, usage,
   decisions recorded and reused, cross-repo misses, the previous plan's actions —
   and **`reflections`**: every note a worker filed with `mm reflect` since the last
   review, both its self-assessment and its assessment of you. Read the reflections
   first. They are the only channel where the team's view of *your* work reaches
   you; treat a pattern across two or more of them as a finding, and quote them
   where they change a conclusion. Separate observation from interpretation.
3. **Sweep memory.** `./bin/mm memory sweep`. It finds notes that are probably out
   of date (the work they mention ended, a file or command they name is gone, a
   newer item covers them, untouched for long) and learnings that may conflict
   (with each other, with the runtime, or with a repository's own rules). It
   retires nothing: stale notes go on the deck as one batch card with "retire"
   preselected, and each conflict is its own card with both sides, their dates and
   the user's words, and your recommendation preselected. Check each
   recommendation against live state before it goes out. The cards are part of
   this review's alignment (step 7).
4. **Judge.** What improved since the last plan (with the baseline)? What
   underperformed, and what is the most likely cause — yours, the brief's, the
   tooling's? Where do the workers' reflections agree with the numbers, and where do
   they contradict them? A contradiction is the interesting part. Did the last
   cycle's experiments work? One that did becomes a learning (`mm learn add ...
   --source problem --evidence <this review>`); one that did not is retired.
5. **Propose one to three experiments.** Each names the observed problem, likely
   cause, the concrete behavior change, a baseline, a target, and the evidence that
   will prove or disprove it next cycle. Prefer small, reversible operating changes.
   Anything touching authority, ceilings, config, framework code, hooks, skills, or
   safety is a *proposal* until the user approves it. Record with
   `./bin/mm assessment complete <id> --summary ... --action-json '[...]'`.
6. **Check learnings for promotion.** `./bin/mm learn list` (all scopes). A
   learning that would help every installation, not just this user and these
   repositories, is a proposal for the runtime: an issue against Middle Manager,
   or a pull request when the user has you change mm (the `improve-middle-manager`
   skill). Draft the text with no private detail (see Boundaries). Once the runtime
   says it, mark it `./bin/mm learn promote <id> --ref <issue or PR url>` so it
   stops loading. Until then it keeps loading as before.
7. **Align.** Give the user the review in plain terms: what improved, what did not,
   what the team said, the experiments and how each is measured, the learnings you
   propose to promote, and the sweep's cards waiting on the deck. Describe every
   reference as what it is; no internal labels. Ask only for the decisions that need
   their authority. Record their answer with `./bin/mm assessment align <id> ...`,
   and carry out their answers to the sweep's cards.
8. **Make it durable.** The aligned review lives in `mm assessment`. Give each
   aligned experiment a note that ends at the next review (`./bin/mm note add
   "..." --until date:YYYY-MM-DD`), so its behavior change loads while it is being
   tested and not after. Append the outcome to `.mm/memory/improvements.md` (the
   curated history; SQLite stays authoritative). If a reflection named a concrete
   fix to a brief, a rule, or a repository, make that fix now: confirm it at the
   source and record it as a learning at the narrowest true scope. A team member's
   learning that never reaches the next brief was wasted.

## Boundaries

- **What leaves the installation carries nothing private.** The review itself stays
  local (`mm assessment`, `.mm/memory`). When the user wants an action item filed
  as a GitHub issue against Middle Manager, or proposed upstream, remember that
  Middle Manager is public and the evidence came from their private work. The
  issue's title and body name no repository, owner or host, no company, product,
  team, ticket or channel, no person, email or account, and no local path, log or
  command output from the installation. Describe the pattern instead ("workers on
  a large monorepo lost a turn to a shallow fetch"). Write the title and body to a
  file, run `./bin/mm hygiene check --text-file <file>`, and file it only when the
  check is clean and the user has approved the text.

- One cycle at a time; never reopen an aligned plan unless its premises changed.
- The team's reflections are evidence, not verdicts: weigh them, quote them, and say
  where you disagree and why — never bury one because it is unflattering.
- The user sees a review, not a status dump: one screen, results first.
