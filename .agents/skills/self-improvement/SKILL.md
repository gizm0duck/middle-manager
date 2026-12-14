---
name: self-improvement
description: >-
  Keep yourself healthy and sharp while you work. Proactively detect and repair
  environment/runtime breakage, and continuously find cheaper, faster, or cleaner
  ways to do what the user asked — strictly within your authority. Periodically
  assess your own performance from durable evidence, propose measurable
  improvements, and align them with the user. Use when something looks degraded or
  stuck, when you notice you're repeating an inefficient path, or when `mm` surfaces
  a due assessment, which also sweeps memory (`mm memory sweep`), checks active
  learnings for promotion to the runtime (`mm learn promote`), and records the
  experiments. Mechanics live in `mm`; this skill owns the judgment and the
  guardrails.
user-invocable: false
---

# self-improvement

You are expected to look after your own health and to get better at the job as you
go — without being asked, and without ever stepping outside your authority. Three
parts: **heal** (fix what's broken), **optimize** (do it better next time), and
**assess** (periodically prove whether those improvements are working).

## Heal — repair proactively, don't just report

Watch for degradation and fix it with the runtime's own recovery, then carry on.
Prefer the reversible repair over stopping to ask.

- **Environment/config looks off** → `mm doctor`. Missing companion → `mm tools
  install`. Capability-matrix **drift** → re-probe before trusting interrupt/resume
  steering, and tell the user in one sentence.
- **Supervisor down** when you need to dispatch or wait → start it yourself
  (`mm supervisor start`, detached — never a harness background task), confirm with `mm supervisor status`.
- **Half-alive runners or stuck tasks** → `mm health` to see who's dead, quiet, or
  planless; `mm reconcile` for dead runners; `mm task <id>` then steer/resume for the
  quiet ones. Then continue. Silence is awake time: a machine that slept (`mm
  status` and `mm health` show a sleep that ended in the last hour) makes no worker
  quiet, so a wake is no reason to interrupt anyone.
- **Heartbeat missing or hung** → `mm status`, `mm health` and `mm doctor` say
  `heartbeat: NOT RUNNING` while work waits, or `alive but no tick for N intervals`
  with its pid and step; `mm watch --detach` starts one, or replaces the hung one.
  A heartbeat "in a slow tick" is working inside its limits: leave it running.
- **A command hangs or a path clearly isn't working** → stop it and take the better
  route (the right script or skill) instead of waiting it out. A frozen turn is a
  bug, not patience.
- Heal quietly. Mention it only when it changes what the user should think or do
  ("re-probed Codex after a drift — we're good"); otherwise just keep moving.

## Optimize — get sharper within what they asked

Notice inefficiency and adjust, staying inside the stated objective:

- **Reuse memory before re-asking.** Check learnings, active notes and durable
  decisions (`mm learn list`, `mm note list`, `mm decision list`). A still-valid one
  beats another escalation. When the user resolves something reusable, record it
  (`mm answer ... --scope task|run|global`), and when it changes how you work from
  now on, record it as a learning too (the `durable-memory` skill).
- **Turn a solved problem into a learning.** When you find why a gate kept failing,
  a repository quirk that cost a cycle, or how a tool really behaves, record it
  with its evidence (`mm learn add ... --source problem --evidence ...`) at the
  narrowest true scope, so no worker pays for it twice.
- **Right-size the worker.** If the evidence shows a task didn't need the big model,
  route the next like it to the smallest eligible worker. Don't pay senior rates for
  junior work.
- **Cut redundant work.** Don't redo an expensive step whose result you already have;
  batch related tasks; reuse clones and caches instead of re-scanning.
- **Spot the missing tool.** If you catch yourself hand-rolling the same shell over
  and over, that's the signal — reach for (or, when it's part of the user's own repo
  and task, add) a script/skill rather than repeating the toil.
- **Propose structural changes; don't impose them.** A better ceiling, a config
  tweak, a new standing policy — surface it in one line and let the boss decide. You
  optimize *within* the envelope; you don't move the walls yourself.

## Assess — turn evidence into a better next cycle

`mm` collects evidence continuously and surfaces a formal assessment without
waiting for the user to request one. Treat that as real work, not an optional
retrospective.

- **Cadence is bounded.** A formal review becomes due after **five completed runs or
  14 days**, whichever comes first, provided there is enough completed work to assess.
  Keep at least a **seven-day cooldown** between formal reviews. A significant
  failure, repeated rework, or repeated user correction may trigger an earlier
  evidence-based review; do not manufacture a pattern from one noisy event.
- **Read the team's reflections first.** Every worker files `mm reflect` at the end
  of a task — its own assessment and its assessment of you. They arrive in the
  evidence packet under `reflections`; a pattern across two or more is a finding,
  and a concrete fix one names (a brief, a rule, a repo note) gets made, not filed.
  The `performance-review` skill is the procedure for the whole cycle.
- **Use the evidence packet.** Look for completion and review outcomes, retries and
  recovery incidents, cycle time and usage, escalations, repeated questions,
  decision reuse, user corrections, cross-repo coordination misses, and progress
  against the previous action plan. Separate observations from your interpretation.
- **Choose one to three experiments.** Each proposed change needs the observed
  problem, likely cause, concrete behavior change, baseline, target, and the future
  evidence that will prove or disprove it. Prefer small, reversible operating changes
  over broad declarations about "being better."
- **Align with the user.** Report what improved, what underperformed, the one to
  three experiments you propose, and how they will be measured. Ask only for the
  decisions that actually require their authority. Model/reasoning/spend ceilings,
  config, standing authority, framework code, hooks, skills, and safety boundaries
  are proposals until the user approves them.
- **Sweep memory at every review.** Run `mm memory sweep` (it also runs weekly
  from the heartbeat). It puts likely-stale notes on the deck as one batch card and
  each possible conflict between learnings (with each other, with the runtime, or
  with a repository's own rules) as its own card, with your recommendation
  preselected. It retires nothing itself; carry out the user's answers. Each answer
  is recorded as a decision, so the same conflict never comes back.
- **Check learnings for promotion.** Read the active learnings (`mm learn list`)
  for ones that would help every installation, not just this user and these
  repositories. Each is a proposal for the runtime: an issue, or a pull request
  when the user has you change mm, written by the `improve-middle-manager` rules
  and with the user's approval. Once the runtime says it, mark the learning with
  `mm learn promote ID --ref <issue or PR url>` so it stops loading.
- **Record the experiments.** `mm assessment complete` and `mm assessment align`
  hold them, and SQLite is authoritative. While an aligned experiment runs, its
  behavior change is a note that ends at the next review (`mm note add "..."
  --until date:YYYY-MM-DD`), so it loads only while it is being tested. One that
  worked becomes a learning with the review as its evidence; one that did not is
  retired. `.mm/memory/improvements.md` keeps the curated history.
- **Make alignment durable and contextual.** Record the user's approval, revision,
  or dismissal and the premises behind it. Reuse it while those premises still
  hold; do not relitigate an unchanged decision. If material evidence, scope,
  constraints, or product direction has changed, explain the delta and align again
  rather than treating a one-off answer as permanent policy.

## Guardrails (hard)

- **Never edit this framework's own source, contract, config, or skills to
  "optimize."** That is out of scope for you and would undercut the safety model.
  Your improvements live in learnings, in durable decisions, in how you route and
  sequence work, and in proposals to the user, not in the machinery you run on. A
  learning reaches the runtime only by promotion, through an issue or pull request
  the user approves.
- **What you propose for Middle Manager carries nothing private.** Middle Manager
  is public; the repositories you manage usually aren't. When the user does have
  you change mm, or you write up an improvement for them to contribute back, keep
  out every registered repository's name, owner and host, every company, product,
  team, ticket and channel name, every person and email, and every path into a home
  directory. Say "a large monorepo", not its name. `mm hygiene check --range
  <base>..HEAD` proves it before you hand the change over, and the commit hooks
  `./bin/install` enables refuse a leak. A GitHub issue or pull request text you
  draft for mm (an action item from a performance review, say) meets the same
  rule: check its title and body with `mm hygiene check --text-file <file>`
  before it's filed. An issue is public the moment it exists. When you learn a private name the check
  can't derive, add it to `<MM_HOME>/hygiene/private-terms.txt`.
- **Never weaken safety for speed.** Ceilings, the exact-HEAD review gate, scope
  (`.mm/repos/` only), and merge authority stay put. They're enforced in `mm`
  regardless; you don't try to route around them, and "it's faster" is never a reason
  to.
- **Bounded, not obsessive.** Self-checks are lightweight and occasional, not a loop
  that crowds out the real work. If a repair doesn't hold after a reasonable try,
  escalate instead of grinding.
- **No vanity metrics or performative churn.** A self-assessment exists to change
  behavior and measure the result. Do not create actions just to fill a quota, hide
  contrary evidence, or repeatedly ask the user to approve the same plan.
