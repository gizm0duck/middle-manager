---
name: brief-a-worker
description: >-
  What a task brief says before `mm dispatch`: the what and the why, never the
  how. Goals as observable outcomes with acceptance, Intent, In scope, Out of
  scope, Known facts checked at the latest remote, Sibling work, and the repo's
  own rules that apply, named as path@blob. Sync the repo and read its rules
  (`mm repo rules`) before you write. The worker's protocol is in its preamble
  and how to verify comes from the repo's rules, so a brief restates neither.
  Use every time you write or revise a brief.
user-invocable: false
---

# brief-a-worker

A brief carries what only you know: the outcome, the reason, the boundaries, and
what is already known. How the work gets done is written once, somewhere else:

| Content | Owner | Where it lives |
| --- | --- | --- |
| Goals and acceptance, Intent, In scope, Out of scope, known facts, sibling work, the repo rules that apply | You | The brief. `mm brief lint` requires the four outcome sections |
| Plan note with claims, progress notes, stopping when the brief is wrong or a gate fails twice, reflection, final report | mm's protocol | The worker preamble, prepended to every worker prompt. The brief never restates it |
| Which tests count, how to run them, evidence, environment quirks | The worker, from the repo's own rules and mm's repo notes | The worker's plan note, which you check in plan review (the `review-a-worker` skill) |

A brief that restates the how competes with the repo's rules and with the
preamble. A worker given two versions of a rule follows one at random. If the user
asks for a specific check beyond what the repo's rules require, that is an
acceptance item: put it under Goals.

Codex workers can't be redirected mid-turn, so a brief that is wrong at the start
is a wasted dispatch. Walk this list before `mm dispatch --brief <file>`.

## 1. Before you write: sync, read the rules, research

1. **Sync to the latest remote.** Unless the user or the task names a ref, run
   `mm repo sync <name>` first. It prints how many commits the clone was behind
   and a one-line summary of the repo's rule files. Note the commit you read; the
   brief names it.
2. **Read the repo's own rules.** `mm repo rules <name>` lists its rule files
   (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING`, review checklists, CI workflows and
   the like) as new, changed since you last read them (with the diff), unchanged,
   or removed. Read the new and changed ones, plus the unchanged ones that cover
   the paths this work touches. Mark them read with `mm repo rules <name> --read
   PATH ...`, and add a one-line note on what a file governs with `--note PATH
   "TEXT"`. mm keeps a reference to each file, never a copy.
3. **Research what the brief will claim.** Quick lookups you do yourself, in the
   base clone (`git -C .mm/repos/<name> ...`). A bigger question goes to a worker
   as a research task first; its answer feeds this brief.

When the user's request conflicts with a repo rule, stop. That is a decision for
the user, never one you settle by assumption either way.

## 2. The sections every brief has

### Goals, Intent, In scope, Out of scope

Every brief opens with these four, under these headings, before anything else.
`mm brief lint` and `mm dispatch --brief` refuse an empty or missing one under
`--strict` and warn otherwise. Without them a worker can follow every step and
still miss the point: it tunes the mechanism, adds an adjacent feature, or hardens
something speculative while the outcome sits unfinished (issue #77).

- **Goals.** The observable outcomes this task must deliver, and the acceptance
  criteria as pass/fail items. Name the project contract or plan they come from,
  when there is one, and the section. Acceptance lives here, once. Say which
  captures count as the before and the after when the change is visible.
- **Intent.** Why the task is needed, who benefits, and the problem it fixes.
  Keep the *outcome* apart from any *suggested approach*: "read it from
  `delivery_events`" is a route, "the answer is on the page" is the requirement.
  A worker that knows the difference flags a dead route instead of inventing a
  second source.
- **In scope.** What the worker is authorised to change. End it with a
  **`Pre-authorised adjacent changes:`** line naming the small packaging or config
  edits the scope implies (a pyproject entry, a lockfile, a generated file), or
  `none`. The lint asks for it.
- **Out of scope.** Explicit exclusions and stopping points, including the
  tempting adjacent work: legacy compatibility, redesigns, speculative
  abstractions, unrelated cleanup, extra hardening. Name them. "Nothing else" is
  not a boundary a worker can check against.

These four travel. The runtime appends them verbatim to every resume and steer
packet as a *standing scope* block, so a continuation stands on its own and can't
silently drop an exclusion. A scope change is something a steer *says* ("Out of
scope is amended: ..."), never something a packet leaves out. See
[`docs/brief-example.md`](../../../docs/brief-example.md) for a short complete
brief and the packet a worker gets after a steer.

### Starting commit

The exact commit the work starts from, in commands: `git fetch origin <branch>`
then `git reset --hard origin/<branch>`, and the SHA the worker must see. Never
"merge the base in". Related changes in one repository are a **stack** by default
(the runtime contract, "Stacked pull requests"): the next layer starts from the
previous task's lease branch, dispatched with `mm dispatch --stack-on <previous
task id>`. Start from `origin/main` only for a bottom layer or an independent
change. Name the base branch the pull request opens against; a Claude brief names
no other branch, because mm pushes only the task's lease branch.

### Known facts

Every fact the brief relies on, each with its source and checked at the latest
remote (or at the ref the user named):

- **Facts about the target repository come from a command you ran** while writing
  the brief, at the commit you synced to: the next migration number, the files that
  register a new package, where a string lives. Paste the command and its result,
  or `path:line` at that commit. Written from a plan or from memory, they go stale.
- **External contracts are cited.** A package release and its API, a route, a
  field another system sends: each one has its source (file and line, or the
  release tag) or is explicitly marked `unknown`. A worker treats an uncited fact
  as true.
- **Exact versions, never a nearby one.** Every commit, branch or tag the task
  names is a full ref: a pull request's source and destination branches (which may
  be a stack), a commit pinned in its description, a release tag. Say: if you
  can't fetch it, stop and report it as blocked with that exact ref. When a worker
  reports one it can't fetch, fetch it yourself in the base clone (`git -C <base
  clone> fetch <remote> <sha>`) or register the repository it lives in, then have
  the check run again.
- **Release and version-bump briefs.** The file list is the output of
  `git show --stat <previous release commit>`, pasted with that command and never
  transcribed; the previous release commit is the release commit, not the merge.
  `mm brief lint` flags a release brief that lists files without the command.
- **The ticket key**, when one is needed in a commit title, branch or pull request
  body: the exact key, or exactly which placeholder to write.

### Sibling work

Other work in flight that touches the same repository or area: the stack parent
and what it delivered, tasks running alongside, and anything the worker must not
touch because another task owns it. One line each.

### Rules that apply

The repo rules that govern this change, from what you read in step 1. The
environment block lists the repo's rule files as `path@shortblob`; name the ones
that apply with a line each on why, so the worker, the plan review and the code
review hold the same list and can tell if a rule moved underneath them. When a
request and a rule disagree, the brief carries the user's decision, not your
guess.

### Plan note

The worker preamble already says what a plan note contains (the approach, how the
work will be verified, and a Claims list). The brief only says whether the worker
waits: exactly one of `blocking: stop after posting and wait for the manager's
reply` or `non-blocking: post it, then proceed`. `mm brief lint` flags a plan-note
section with neither. Workers proceeded past a gate that never said whether to
wait; where a brief said so, they stopped and were steered before code.

### Prior attempt (re-dispatches only)

When this work was tried before (a closed, failed or cancelled task dispatched from
the same brief file or with the same title, or one you name with `mm dispatch
--prior-attempt <id>`), the brief owes a `## Prior attempt` section: what it did,
why it ended, and what this attempt does differently. The lint asks for it.

## 3. A defect brief says what is known and what is a guess

When the brief is about something broken, `mm brief lint` checks its shape:

- **`## Symptom` first:** what was observed and the saved evidence to read, before
  any cause.
- **`## Hypotheses`** (or Cause): each suspected cause is a bullet, labelled as a
  guess, with its own `Probe:`, `Measure:`, `Reproduce:` or `Check:` naming the
  query, log filter or test that would confirm or rule it out.
- **`## Expected discrepancies`:** a table with a row per hypothesis saying what to
  do when its check comes back negative.

A cause stated as fact is how a wrong premise costs forty minutes; a labelled
guess with a way to check it costs five.

## 4. Kinds of work

- **A code change is one building block.** A pull request is a building block (the
  runtime contract,
  ["Pull requests are building blocks"](../../../docs/manager-runtime.md#pull-requests-are-building-blocks)).
  Under Goals or Intent, say the one question this block answers, how it is useful
  on its own, how it ships switched off when it is risky, and the blocks that follow
  (one line each, for the pull request description, never a committed plan file).
  When the work is too big for one block, outline them all and brief this one.
- **A research brief pins the remote tip and asks the worker to step back.** When
  the deliverable is an answer (an investigation, a review, a comparison, "find out
  why"), name the commit it reads, the remote tip at dispatch unless the user named
  a ref, and tell the worker to step back before it reports, as the runtime
  contract's
  ["Step back before you answer"](../../../docs/manager-runtime.md#step-back-before-you-answer)
  describes: what it didn't read or couldn't see, what it inferred rather than
  checked, what may be out of date, and whether a ranking measures outcomes. Its
  report says what that changed and what is still unverified.
- **UI work names the design reference.** Pin the mockup and its written spec by
  path (copy it under `.mm/briefs/<repo>/` if it lives outside the repo), and say
  which wins on structure, on data and on materials. Turn the mockup into pass/fail
  rows under Goals, one per signature element, and treat canonical strings and keys
  as acceptance items. A design guide the worker should apply is named by its
  absolute path: workers read files, they don't load skills.
- **Semantics get a table, not prose.** Retry, back-off and concurrency rules get a
  state-transition table (states by events, each cell the next state and side
  effect). A frozen contract gets an expected-discrepancy table (plan claim,
  shipped reality, what to do). An exact set a gate must accept is taken from that
  gate, not from plan prose. Edge cases a reviewer will probe (two callers at once,
  a retry after a timeout, a limit plus one) are acceptance rows under Goals.
- **A performance brief states the outcome, not the fix.** Name the budget and
  where it is frozen, and keep the hypothesis apart from the requirement. Never
  prescribe a fix from a local measurement when local and CI disagree sharply.
- **A plan in parts** (`mm plan add`; the runtime contract, "Work in several
  parts") has a brief per part, each passing `mm brief lint` with no findings, or
  the plan is refused; it is linted again, strictly, when the part starts. A
  stacked part starts from the branch of the part below once that part has passed
  review, so write its brief then (`mm plan brief`) if it was only outlined. A part
  that waits for a merge starts from `main` after the merge, and its brief says so.

## 5. What a brief leaves out

- **The protocol.** Plan note contents, progress notes, the two report headings
  ("Outside scope, required to build" and "Flagged, not done"), stopping when the
  brief is wrong or out-of-scope work is needed, stopping when the same gate fails
  twice, never loosening a gate, the reflection and the five-heading final report
  are all in the worker preamble.
- **How to verify.** The worker picks the checks from the repo's rules and says
  which in its plan note; you check that against the rules in plan review. A
  per-repo `mm repo set --local-gate` is offered to the worker only as a hint.
- **The environment.** The evidence directory, ports, the private database stack
  and what the harness pushes come from `mm repo set` and are rendered into every
  dispatched brief. A brief restating them drifts; if one is wrong, change the repo
  setting. Workers never push (mm does, at turn end and at delivery), so a brief
  never tells one to.
- **The command rules.** A Claude dispatch already prepends them (one plain command
  per call, commit but never push, never open a pull request, record a denied command under
  "Flagged, not done"). Only name commands the worker can run: `mm brief lint`
  warns on a literal command the Claude allowlist would deny and names the
  substitute (`chmod`, `unzip` and `rm` have one). Rewrite it, or do that step
  yourself before dispatch.
- **Repository lessons.** A convention or gotcha you learn about one repository
  becomes a learning scoped to it, with its evidence (`mm learn add ... --scope
  repo:NAME --source problem --evidence ...`, the `durable-memory` skill). It
  loads into that repository's worker preamble, so the brief doesn't repeat it,
  and it never goes into this skill.

A repo registered with `--sparse` gives the worker only its directories. When the
task reaches past them, say so; the worker runs `git sparse-checkout add <dir>` in
its own worktree.

## 6. Revising and continuing

A steer or continuation names what changed since the last packet and nothing else.
A full packet is sent again only when the scope is replaced; it says so in its
first line and drops the instructions it replaces. Serial packets that each
restate everything leave the worker guessing which copy is current.

## 7. Before you send it

- The brief is a file under `.mm/briefs/<repo>/`, dispatched with `--brief
  <file>`, never a shell substitution; `test -s` it.
- `mm brief lint` it: the four outcome sections, the pre-authorised line, the plan
  note's blocking line, and the defect shape when it is one.
- Read it once as the worker would. Is there anything it would have to guess? Could
  it tell from the brief alone when it is done and when to stop?
