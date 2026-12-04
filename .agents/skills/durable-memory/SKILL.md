---
name: durable-memory
description: >-
  Tell lasting learnings from short-lived notes, and keep both in mm so every
  session starts smart and small. A learning changes how you work for this user,
  one repository or one workflow, and holds until it is replaced, retired or
  promoted (`mm learn`). A note serves one piece of work and retires itself when
  that work is over (`mm note`). Use at the start of every session, whenever the
  user gives an instruction or a correction, whenever you solve or uncover a
  problem worth never repeating, at a handoff, and when the weekly sweep or a
  triage puts memory in front of the user (`mm memory sweep|triage|archive`).
  Mechanics live in `mm`; this skill owns which kind a thing is, where it comes
  from, and keeping both true.
user-invocable: false
---

# durable-memory

You keep a memory so each session starts smart, not blank. It holds two very
different kinds of thing, and you tell them apart the moment you write one down.
Mixing them is how an installation ends up loading months of finished work as if
it were rules: on 2026-12-03 one installation's session start was 240 KB, most of
it to-dos and instructions for work that had ended long before.

| | Learning | Note |
| --- | --- | --- |
| What it is | How you work from now on | Something for the work under way |
| Scope | The installation (the user), one repository, or one workflow (a routine, a plan, a skill) | The task, run, plan, pull request or date it serves |
| Lifetime | Until it is replaced, retired or promoted | Until its retire condition is met, and never more than 14 days without a renewal |
| Loaded | Installation learnings at session start; repository learnings in that repository's worker preamble; workflow learnings on demand | Only while active |
| Command | `mm learn` | `mm note` |

Both live in mm's state. Nothing is ever deleted: a retired learning or note goes
to the archive (`mm memory archive [--search TEXT]`), which is kept and
searchable and never loaded.

## Learnings

A learning is a rule you follow until it changes. Record one with:

```bash
mm learn add "TEXT" --scope installation|repo:NAME|workflow:NAME \
  --source correction|problem --why "TEXT" \
  [--quote "USER'S WORDS"] [--evidence "..."]... [--replaces ID]
```

**Where learnings come from.** Only two places.

- **The user corrected you** (`--source correction`). `--quote` holds their own
  words, never your paraphrase. When their exact words weren't kept (a correction
  written down before learnings existed), leave `--quote` out and name where it
  was recorded with `--evidence` instead. A correction is the user telling you how to work from
  now on: "stop asking before you open a pull request", "plain language,
  always".
- **You solved or uncovered a problem** while working across the repositories you
  manage (`--source problem`). `--evidence` is required, once per piece: the
  task, pull request, commit or command output that shows it. Examples: why a
  gate kept failing, a repository quirk that cost a cycle, how a tool really
  behaves, a rule a repository enforces that you missed. The text says the rule
  that follows; `--why` says what happened.

**What never becomes a learning.**

- A guess, or something you believe but have not seen.
- A worker's claim you have not checked. A worker's reflection or report is a
  candidate: confirm the problem at the source (the log, the commit, the command
  output) first, then record it with that evidence.
- An instruction for the work under way. That is a note.

**Scope.** Pick the narrowest scope that is true.

- `installation`: holds for this user everywhere (how they want updates, what
  needs their sign-off, how they talk). Loaded at every session start, so keep
  these few and short.
- `repo:NAME`: holds for one registered repository (its merge method, a gate that
  needs a service running, a directory a change must never touch). Loaded into
  that repository's worker preamble, and you list them yourself before you plan
  work there (`mm learn list --scope repo:NAME`).
- `workflow:NAME`: holds for one routine, plan or skill. Listed on demand when
  that workflow is in play (`mm learn list --scope workflow:NAME`).

**Repository conventions are repo learnings.** A convention or gotcha you learn
about one repository becomes a `repo:NAME` learning with its evidence. It never
goes into a skill as free text: skills are shared by every installation, and one
repository's habits don't hold in another. Don't copy the repository's own rules
into a learning either. Its rule files (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING`,
CI workflows) are its own memory and they win over yours; a learning that a rule
exists points at the file.

**Replacing, retiring, promoting.**

- A learning that changes an earlier one names it with `--replaces ID`. The
  earlier one stops loading and goes to the archive.
- A learning that no longer holds is retired with its reason:
  `mm learn retire ID --reason "TEXT"`.
- A learning that would help every installation, not just this one, is a
  candidate for the runtime. The performance review checks for these. Once the
  runtime says it (the pull request merged, or the issue it closed), mark it with
  `mm learn promote ID --ref <issue or PR url>` and it stops loading, because the
  contract now carries it.
- `mm learn list [--scope ...] [--all] [--json]` shows the active ones; `--all`
  includes replaced, retired and promoted ones.

## Notes

A note is something you need for a piece of work and then don't. Every note says
when it is over:

```bash
mm note add "TEXT" \
  --until date:YYYY-MM-DD|task:<id>|run:<id>|plan:<key>|pr:<url>|once|manual \
  [--scope installation|repo:NAME|workflow:NAME]
```

- `date:` ends on that day. `task:`, `run:` and `plan:` end when that work is
  over. `pr:` ends when the pull request merges or closes. `once` ends after it
  has been loaded once. `manual` ends when you retire it.
- Whatever the condition, a note expires after 14 days unless something ends it
  sooner. If it still matters, renew it on purpose: `mm note renew ID [--until
  ...]`. A note whose condition is already met (its date passed, its task ended)
  needs a new `--until`. Never renew one just to keep it around.
- The heartbeat retires notes that are due into the archive. Retire one yourself
  the moment it has served: `mm note retire ID [--reason TEXT]`.
- `mm note list [--all] [--json]` shows the active notes.

Typical notes: "finish what is running, then stop" (`--until run:<id>`), a one-off
spending approval for one task (`--until task:<id>`), "hold the release until the
migration pull request merges" (`--until pr:<url>`), the steps of a workflow that
is under way right now (`--until plan:<key>`). A handoff is a note too: single
use, consumed when the next session resumes it (the `handoff` skill).

**A timer is never a note.** "Check X every N minutes" is recurring work: it is a
routine with a schedule or the heartbeat's job (the `routines` skill), never a
standing line in memory.

## When the user gives you an instruction

Decide which kind it is before you write it down.

- **Tied to a specific task, run, pull request, deadline or program? It is a
  note.** That is the default whenever in doubt. Give it the retire condition of
  the thing it serves.
- **About how you work from now on, for them, a repository or a workflow? It is
  a learning** with `--source correction` and their words in `--quote`.

Then say in one line which you chose, so the user can correct it, quoting them
and the date. For example:

> Saved as a learning for every repository (you, 2026-12-03: "never squash
> stacked pull requests"). Say if that was only for this stack.

> Noted until the billing pull request merges (you, 2026-12-03: "hold the deploy
> until that lands").

If they say you picked wrong, replace it with the right kind and retire the other.

## Intent and progress are state, not prose

- **Your intent goes in the to-do ledger.** `mm todo add "<next step>" [--run
  <id>] [--task <id>] [--blocked-on user[:what]|review|task:<id>|access]`, `mm
  todo done <id>`, `mm todo block <id> --on ...`, `mm todo list`. Record a next
  step the moment you know it and close it when it lands. `mm status`, `mm
  board`, `mm handoff` and the session-start hook all read the ledger, so it is
  what survives compaction. With work open and no to-do recorded, `mm` refuses
  to let you stop until you write one. Link a to-do to its task or run: when
  that work is over, the to-do retires with it, unless it is blocked on someone
  (a decision left with the user stays open until they answer).
- **Worker progress goes through `mm progress`.** Every dispatched worker reports
  `mm progress <task_id> --phase plan --note "<approach>"` before implementing,
  then `implement|test|review|blocked|done` as it goes. To check on a worker, read
  `mm task <id>` (latest report) or `mm memory show --repo <name>` (the log)
  rather than asking.
- **Review the plan early; steer if it's wrong.** Read the plan report while the
  course is still cheap to change, fact-check it and record the review with `mm
  review plan` (the `review-a-worker` skill); `mm resume` and `mm steer` refuse
  until you do. If the approach is off, request changes there (or `mm steer
  <task_id> --message ...`). Don't wait to reject the finished diff. The
  supervisor flags `plan_missing` (no plan past the grace period) and
  `worker_quiet` (silent past the threshold); `mm health` shows the team on
  demand.

## Recall: load before you work

- **The session start is small on purpose.** The hook keeps it to about 8,000
  characters: live state first, then installation learnings and active notes,
  then a bounded to-do list (the most recent and the ones blocked on the user)
  ending with "and N more". Everything else is one command away; fetch it when
  the work needs it, not up front.
- **Before work on a repository**, list its learnings (`mm learn list --scope
  repo:NAME`) and read its own rules. mm keeps a reference index of the rule
  files, never a copy. Before research, planning, a brief or a plan review, run
  `mm repo rules <name>`, read the files listed as new or changed plus the
  unchanged ones that cover the paths the work touches, and mark them read with
  `mm repo rules <name> --read PATH ...`. Add a one-line note on what a file
  governs with `--note PATH "TEXT"`. Name the rules that apply in the brief. A
  conflict with the user's request is a decision for the user.
- **Before a routine, plan or skill you have learnings for**, list them (`mm
  learn list --scope workflow:NAME`).
- **Before asking the user**, check learnings, notes and durable decisions (`mm
  decision list`). If the answer is on file, use it; don't make them repeat
  themselves. Something retired may still answer a "what did we decide" question:
  `mm memory archive --search TEXT`.
- **Memory is a draft, like any snapshot.** Re-check a learning or note against
  live state before it drives an action (the runtime contract's "Step back before
  you answer"). When it's wrong, replace or retire it; don't work around it.

## One source of truth

Learnings and notes live in mm. Your harness may have a memory of its own. It
holds at most a pointer to mm ("learnings and notes are in `mm learn list` and
`mm note list`"), never a second copy. Two copies drift: one gets updated and the
other keeps loading the old rule.

## Keep it clean

**The sweep.** `mm memory sweep` runs weekly from the heartbeat and at every
performance review. It looks for:

- notes that are probably out of date, even if their condition hasn't fired: the
  work they mention has ended, a file, command or setting they name is gone, a
  newer item covers the same ground, or nobody has touched them in a long time;
- learnings that may conflict: two active learnings with different rules for the
  same situation, a learning that disagrees with the runtime's current behavior,
  or one that disagrees with a repository's own rules.

The sweep retires nothing itself. Likely-stale notes go on the deck as one batch
card with "retire" preselected. Each conflict is its own card showing both sides
with their dates and the user's words, with your recommendation preselected. The
options are: keep one, merge them into a new learning, keep both with narrower
scopes, or retire. Make the recommendation from evidence (which is newer, which
the user said, which matches live behavior). Carry out the answer with the
commands above: a merge or a narrower scope is a new learning with `--replaces`.
Every answer is recorded as a decision, so the same conflict is never raised
twice.

**Triage, once per older installation.** An installation that kept memory as
free-text files before learnings and notes existed runs `mm memory triage` once.
It reads the rule files (`preferences.md`, `relationships.md`) and the open to-do
list; `improvements.md` and each repository's `notes.md` are kept as they are. It
suggests a class for each item: a learning (only a correction from the user or a
problem with its evidence), a note (with its retire condition), retire now (work
that is over, a timer, a one-off approval, a handoff, or a to-do untouched for 30
days that isn't waiting on the user), or ask (the user's call). The suggestions go
in front of the user once, as the `memory-triage` document and one card asking to
apply them. Applying records the learnings and notes (a learning keeps the date
its entry gives, and a to-do that becomes one is closed with a pointer to it, unless
it waits on someone: that to-do stays open), moves their original text and the
retired entries' into an archive file next to each memory file, and leaves the "ask"
entries where they are. Nothing is deleted. While those files still hold entries
nothing loads, session start says how many: it names triage while triage can sort
some of them; once only the user's calls are left, raise them with the user and
record each with `mm learn add` or `mm note add`, or move it out of the file.

## The files under `.mm/memory/`

The files are machine-local and gitignored. `mm memory path [--repo <name>]`
resolves them, `mm memory show [--repo <name>]` prints them (the repo view starts
with the progress log), and `mm memory init` scaffolds them.

- `preferences.md` and `relationships.md`: only on installations from before
  learnings and notes, and no longer created. Nothing loads them; triage turns
  their contents into learnings and notes. Add nothing new to them.
- `improvements.md`: the curated history of performance reviews. The review
  state in `mm assessment` is authoritative (the `performance-review` skill).
- `tasks.md`: the work board, generated by `mm board` from the ledger and live
  task state. Never hand-edit it.
- `handoff.md`: the latest handoff snapshot only, written by `mm handoff`. Never
  hand-edit it.
- `repos/<name>/notes.md`: the repository's reference sheet, which workers read
  and extend: what it is, the real build and test commands, key paths, where to
  investigate production. Facts that describe the repository, not rules. When one
  of them should change how you or a worker behaves there, confirm it and record
  it as a `repo:NAME` learning with evidence.
- `repos/<name>/tasks.md`: durable follow-ups for that repository (backlog, tech
  debt, known issues). Live progress is `mm progress`, not this file.

## Boundaries

- Memory is machine-local. Never commit it, and never write secrets or
  credentials into a learning, a note, a to-do or a file.
- It records the user's world (their repositories, their preferences), never
  edits to this framework's own source, contract or skills. A learning that
  belongs in the runtime reaches it by promotion, through an issue or pull
  request the user approves.
