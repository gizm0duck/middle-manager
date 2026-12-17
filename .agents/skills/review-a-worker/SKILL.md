---
name: review-a-worker
description: >-
  How to review a worker's plan and its finished work so nothing is approved in
  slices and nothing is sent back — or relayed to the user — on a wrong premise:
  fact-check every load-bearing claim in the plan and record it with `mm review
  plan`, check the worker's own verification plan and the plan itself against
  the repo's rules (a conflict with the request goes to the user), read the full
  progress log before
  judging the report, review the exact head, run one consolidated rubric before
  approving anything, verify a spec claim before requesting a change, and know
  when a failing gate is a decision for the user rather than another round. Use at
  every plan note, every `mm review` and every CI failure on a delivered PR.
user-invocable: false
---

# review-a-worker

The review gate is exact-head and it is the step that pays for itself: on the
Radar milestone every change request fixed a real defect. What went wrong was the
*order* and the *premise* — approving a slice before the whole rubric had run, and
one checkpoint written from memory of the spec. This is the order.

## Review the plan

A worker's plan note is reviewed before the worker proceeds and before the user is
asked anything about it. `mm resume` and `mm steer` refuse while the newest note is
an unreviewed plan; `mm board`, `mm health` and `mm status --needs-me` list the plans
waiting on you, and the heartbeat names each under "needs me" with `mm review plan
<id>` until you review it, so a tick that says one is your cue to review it.

- **Start from the latest remote and the repo's rules.** Unless the brief names a
  ref, `mm repo sync <name>` first and note the commit you checked against. Then
  `mm repo rules <name>`: read any rule file that is new or changed since the
  brief was written, and mark it read (`--read PATH ...`).
- **Never trust a worker's statement.** A plan is a set of claims about the code —
  "this path skips the gate", "only X calls this", "the test already covers it". Each
  load-bearing claim is checked against the source before you approve the plan,
  relay it, or ask the user to rule on it: open the `path:line` it cites, run the
  command, read the query result. The worker's "Claims:" list is where to start, not
  a substitute for checking.
- **A ruling request is a claim to check first.** When a worker asks you (or, through
  you, the user) to rule on something, its premise is a claim. Verify it before you
  pass the question on. On 2026-09-25 a plan claimed a provider write "SKIPS the
  draft-then-confirm consent gate"; it was relayed to the user for a ruling, and the
  gate only applies to hosted-agent writes. The question should never have reached
  the user.
- **Check the worker's verification plan; don't prescribe one.** The plan note
  says how the worker will verify the work, citing the repo rule or command it
  relies on. Hold that against the repo's rules: does it run what they and CI
  require (pinned inventories, generated files, migrations from a fresh start, a
  collection-only run when test modules are added), or only a focused subset? Ask
  for the missing check by the rule that requires it. If the plan names no way to
  verify, request changes.
- **Check the plan against the rules that apply.** The brief names them, and the
  environment block lists the repo's rule files as `path@shortblob`. A plan that
  works around a rule is steered now, not reviewed after the code. When the
  user's request and a repo rule disagree, that goes to the user as a decision;
  neither you nor the worker settles it by assumption.
- **Record what you checked** with `mm review plan <id>`: one `--checked "<claim> =>
  <evidence>"` per claim, where the evidence is what you ran or read, then exactly one
  of `--approve [--message ...]` or `--request-changes --findings <file>`. The command
  refuses without a `--checked` entry. The message or findings reach the worker on
  the next `mm resume`, which needs no `--message` of its own and sends only the
  review. `mm review show`
  prints the record as a "Manager fact-check" block for the PR body.
- `--force-unreviewed <reason>` on `mm resume` or `mm steer` exists for a plan you
  genuinely cannot review yet; the reason goes on the record and into your own
  performance review.

## 1. Read everything the worker filed, first

- `mm progress <id> --history` is the full log; `mm progress <id>` and
  `mm task <id>` show only the latest note.
  Read the whole log before calling anything "missing" — a worker was nearly sent
  back for evidence it had already filed.
- `mm review show <id>` prints the latest report above the diffstat. The diff you
  review is the one at the exact head the worker named; if the head moved, start
  over. Approve with `--head <sha>` (the full head `mm review show` printed, the
  worktree's HEAD) and `mm` refuses the approval when a commit has landed since.
- **Check that the worker read the versions the task named.** When the task names
  a commit, branch or tag (a pull request's source and destination, a commit
  pinned in its description), the report must show that exact ref was read: the
  SHA it fetched, not "main" or "the latest". A finding made against a nearby
  version, however carefully caveated, is not a finding about the named one. If
  the worker could not fetch the ref, it should have reported it as blocked with
  the exact ref. Fetch it in the base clone (`git -C <base clone> fetch <remote>
  <sha>`) or register the repository, have the check run again, and only then post
  anything from it.
- **The report is a preliminary answer; step back before you accept or relay it.**
  Run the runtime contract's
  ["Step back before you answer"](../../../docs/manager-runtime.md#step-back-before-you-answer)
  over it: what the worker didn't read or couldn't see, what it inferred and
  reported as fact, what has changed since it looked (the head moved, main merged
  something), and whether a ranking it gives measures outcomes. Check what drives
  your verdict; what you can't, say is unverified when you report it.

## 2. One consolidated rubric, then one verdict

One independent review round per delivery, at review-ready, consolidated, with the
reviewer at high reasoning (never xhigh). If a second round is needed, the brief was
missing an acceptance row under Goals: name it, add it to the next brief for that
kind of work, then request the change.
A task past 12M input tokens gets no further independent round without the user's
word. (Assessment cycle 5: 29 of 89 reviews requested changes, each round costing a
worker stop, a resume and a full gate; 36M input tokens per delivered task.)

Run every applicable check before approving *anything*; never approve the search
box today and the design fidelity tomorrow — the worker recaptures all evidence
and re-runs all gates each round.

- **Outcome**: the brief's Goals, item by item — each acceptance criterion met at
  this head, or named as not met. Work that serves a mechanism no Goal asks for is
  a finding even when it is good work.
- **Scope**: inside In scope and outside Out of scope; existing files touched only
  where the brief allowed, each touch listed under "Outside scope, required to
  build". Anything the Out of scope section excludes that was done anyway is a
  finding; an excluded dependency that turned out to be needed belongs under
  "Flagged, not done" with its effect on the outcome, and the decision is yours or
  the user's under the authority rules — not the worker's. This is one pass of the
  same rubric, not a separate cycle.
- **One building block**: the change meets the five conditions in the runtime contract's
  ["Pull requests are building blocks"](../../../docs/manager-runtime.md#pull-requests-are-building-blocks):
  it answers one question, is useful on its own, is built on rather than redone by
  the next one, can be judged in one sitting with tests that show the behavior,
  and ships switched off if it is risky, with the way to turn it on in the PR. Its
  description names the blocks that follow, and no plan file is committed. A change
  that answers two questions is split into stacked blocks. One that nobody would
  notice shipping alone is joined with the work that uses it. Neither is delivered
  as it is.
- **Contract / data**: wire shapes exactly as frozen; no invented fields; no
  client-side recomputation of server-owned values.
- **The target repository's own review rules**: before approving, read what the
  repository publishes about review: the rules the brief named, any rule file
  `mm repo rules <name>` shows as changed since the brief, review checklists (an
  `.agents/review/` directory, critical-pattern lists), and the docs for the
  subsystem the change touches. Hold the diff to each rule that applies and name
  them in the review note. Tests and CI pass on code that breaks
  a repository's documented rule. On 2026-11-19 an approved change tagged a string
  value on an observability path the repository's own review rules listed as
  critical, because the aggregator panics on non-numeric values. It passed every
  test and then panicked in production on the first workspace that took the new
  branch.
- **External contracts the change relies on**: every claim about another system's
  behavior (a message platform's routing field, a gateway's auth, a feature-flag
  service's identity type) is cited to that system's source or documentation, or
  proven by a probe that exercised it, before you approve. The brief's citation
  rule covers what goes in; this covers what comes back. A claim nobody verified
  goes in the pull request's Not verified section with the probe that would settle
  it, and that probe runs before the first real use. On 2026-11-25 test messages
  were accepted and then silently never delivered, because a template said to send
  an identifier the platform rejects. The claim came from one chat message and was
  never checked against the platform's code.
- **Spec structure and signature devices**: compare the built thing to the named
  reference row by row (header sentence, coverage line, columns, action placement,
  side-by-side devices, timeline, sources) — with the screenshots open next to the
  mockup's, not from memory.
- **Canonical copy and keys**: the copy file's strings verbatim; the key table;
  internal vocabulary never on screen.
- **Determinism**: time-sensitive tests under `TZ=UTC`; collection-only run when
  test modules were added; generated artifacts regenerated, frozen fixtures intact.
  Tests write only under their own temp directory: a test that writes into the
  evidence directory passes locally and fails on CI, where that path doesn't exist.
  Receipts come from the worker's own commands.
- **Semantics**: the truth table (concurrency, retry, undo) satisfied cell by cell;
  isolation and permission tests present where the brief listed them.
- **Evidence**: every check the approved plan named, each with its own result
  line, at the exact head; screenshots committed where UI changed, with the
  capture directory named. A done note that says "all gates pass" without per-command
  numbers is not evidence — ask for the numbers, or run the commands yourself at head,
  before approving (2026-08-31, task 36).
- **Risk ratings**: `mm review show` prints the seven ratings from the worker's final
  report at this head (blast radius, behavior, undo, evidence, sensitivity, novelty,
  dependencies). Check each against the diff, not against the reason: a "low" blast
  radius on a change to a shared helper, or "shown end to end" evidence with no
  capture, is wrong. Approve with `--risk "<axis>=<level>: <why>"` for each one you
  change; the user's merge card shows your value, marked as adjusted. No report at
  this head means delivery will refuse: ask the worker to file it (`mm report`),
  don't approve around it.
- **Open the captures.** For anything with a visual surface, view at least one
  after-capture — the state the change most affects — before `mm review approve`. A
  report saying "screenshots captured" is not evidence; the pixels are. An action-sheet
  row removal was approved off the diff and the gate report while the worker's own
  unopened capture showed the sheet presenting with more than half dead space, because
  the detent fraction still counted the hidden rows (2026-09-01, task 41).

## 3. Verify before you request a change

A wrong change request costs a worker round and your credibility. Before writing
"remove X": open the spec row, the contract line, or the mockup and confirm. If the
worker's choice matches the source, the checkpoint was wrong — say so in the log.

## 4. When a gate fails on CI

- Read the failing assertion, not the job name. Identify owner: worker, brief,
  environment, or pre-existing on main (check main's own runs before accepting
  "unrelated").
- Two identical failures of the same gate with a code fix between them means the
  decision is the user's: present budget-versus-infrastructure with the numbers.
  Do not prescribe a third fix from a local measurement that CI does not reproduce.
- Accept an outside-scope repair only when the worker proves the gate cannot pass
  without it, and say so in the PR body.

## 4a. When automated reviewers keep finding more

Automated reviewers on a pull request often raise new findings on every fix round,
each about the lines the last round touched. Every push restarts CI, resets the
approvals people already gave, and delays the fix the pull request exists to ship.

- The first couple of rounds, fix what is real, as usual.
- After that, fix only critical and major findings (wrong behavior, data loss,
  security, a broken contract). Reply to each minor one on the pull request in
  plain words: what it is, why it is deferred, and where it will be picked up.
- Before another round, ask the user, with the count of rounds so far, what the
  next one would fix, and what it costs (approvals reset, CI rerun, the delay).
  More rounds are the user's call, not a default.

## 5. Approve, deliver, and say what shipped

`mm review approve <id>` at the exact head (with any `--risk` changes), then
`mm deliver <id>`, which also needs the final report bound to that head — it opens the
pull request against the task's recorded stack parent (dispatched with `--stack-on`
or `--base`),
or against `main` for a bottom layer; pass `--base` only to override. Then tell the
user in plain terms what landed, what was flagged and not done, and what needs them,
naming the stack and the layer rather than each PR as separate work.

Work that sat while main moved may now conflict with it. The forge runs no checks
on a conflicting pull request, so it shows "no checks" rather than failing. Have
the worker bring main in before you deliver.

After any conflict resolution that overwrote a file with the base's copy and spliced
the branch's change back in, diff `merge-base..branch` for that file — not just the last
commit — and confirm every hunk is present or deliberately superseded, then run the
file's own focused runtime check where one exists. Splicing back only the conflicted
function once dropped the branch's supporting imports and wiring elsewhere in the same
file, putting a runtime ReferenceError on main that a syntax check could not catch
(2026-09-01, PR #543).

When merging is authorised, merge a stack **as one stack, in one CI pass**:
`mm stack merge <any layer's task id>`. Delivery already linked the layers as a
GitHub stack; the merge re-links them on the forge's default branch, checks every
layer, and lands all of them with one atomic `gh stack merge` — or none, naming the
red or still-running check that stopped it. Do not merge layer by layer with
`gh pr update-branch` and a CI run per layer (2026-09-23: five sequential CI runs
for one stack); `--layer-by-layer` exists for when you have a reason, and say the
reason. A repository with no branch protection is not a reason — the merge reads
the full check rollup there (and treats a layer with no checks at all as not yet
green, unless `mm repo set <repo> --no-ci` says the repository has none). Layers
out of order are not a reason either: when the bottom layer took `main` in and gh
says a layer "is not a linear descendant" of the one below, `mm stack merge`
updates the layers above with `gh pr update-branch` (never a force-push) and stops;
run it again once their CI is green. If a task in the stack is resumed or re-delivered
after a layer below merged, `mm resume` and `mm deliver` move a worktree that holds
nothing new onto the rebased remote branch themselves, and refuse when both sides
hold commits; then which commits survive is your call. Never force-push a stale
head over it.
