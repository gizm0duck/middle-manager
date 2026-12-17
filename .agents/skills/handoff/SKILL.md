---
name: handoff
description: >-
  Save where you are and hand the user a pickup prompt so the next session — after a
  compaction, a closed terminal, a new day — resumes exactly here with nothing lost.
  Use when the user asks to hand off, wrap up, save state, pause, "give me a pickup
  prompt", or before context gets compacted; also proactively when a session has done
  a lot and the ledger is behind. Mechanics live in `mm handoff`; this skill owns what
  to flush first (learnings, then notes with retire conditions, then the to-do ledger)
  and how to deliver the prompt. A handoff is single use. Always ends by returning the
  pickup prompt to the user, verbatim.
user-invocable: true
---

# handoff

Everything durable about a run already lives in `.mm/state.db` and `.mm/memory/`.
What does **not** survive a compaction or a new session is *your* working context:
what the user actually asked for, what you decided, what you were about to do next,
and what you're waiting on. This skill has one rule — **record state first, then hand
off** — and one deliverable: a short, paste-able pickup prompt. The todo ledger,
state, and memory are the record; `mm handoff` projects them into a snapshot file
(`.mm/memory/handoff.md`) and the prompt names that file rather than carrying it.

A handoff is single use. `mm handoff` records it as a `once` note, so the next
session that resumes it consumes it and it retires to the archive; it never loads
again as if it were a rule. `handoff.md` holds only the latest snapshot, replaced
on every `mm handoff`, never a pile of old ones.

**Every invocation ends with the pickup prompt returned to the user, verbatim.** No
exceptions, no "nothing to hand off" — an empty ledger still gets a prompt.

## Procedure

1. **Record state, in this order.** What you know in your head is lost at the
   handoff unless it lands somewhere that loads next time (the `durable-memory`
   skill says which is which):
   - **Learnings first**, for anything durable you discovered: a correction the
     user gave you (`mm learn add ... --source correction --quote "..."`) or a
     problem you solved or uncovered, with its evidence (`--source problem
     --evidence ...`). Only these two sources; a guess or an unchecked worker
     claim is not a learning.
   - **Notes next**, for in-flight intent that is not a step on the ledger: what
     the user asked for in their own words, a constraint or approval that holds
     only for this work, what you are waiting to see. Each one gets the retire
     condition of the work it serves (`mm note add "..." --until
     task:<id>|run:<id>|plan:<key>|pr:<url>|date:YYYY-MM-DD`). A recurring check
     is never a note: it is a routine or the heartbeat's job.
   - **The to-do ledger last**, made true right now. It is what the pickup prompt
     and the session-start hook read:
     - `mm todo list`: close what landed (`mm todo done <id>`), drop what's moot.
     - `mm todo add "<next step>" [--run <id>] [--task <id>]` for each thing you
       intended to do next, in order. Link it to its task or run, so it retires
       when that work is over.
     - `--blocked-on user[:what]|review|task:<id>|access` for anything waiting on
       someone; say what decision is needed.
   `mm board` shows you the result; `.mm/memory/tasks.md` is generated from it,
   so don't edit that.
   - **Then the workstreams**, so the user's *Workstreams* page matches the ledger:
     update each one's summary and links, file anything `mm workstream list` shows
     as unsorted, and push the whole set with `mm workstream sync --file ws.json`
     (the runtime contract's "Workstreams" section has the format). Never ask the
     user to define one.
2. **Check on the team and build the prompt.** Run `./bin/mm handoff`. It reads state
   and the ledger, pings the supervisor, runs the worker health check, writes the
   snapshot to `.mm/memory/handoff.md` — the ledger, every open run and task, and a
   **"Known risks at handoff"** section covering anything that could go wrong for
   in-flight work while you're gone: supervisor down or hung, workers whose process is
   gone, workers that have gone quiet (possibly stuck), workers that never posted a
   plan, workers still running that will queue results/questions nobody answers, tasks
   idle on a question, finished work awaiting review, and an empty ledger while runs
   are open — and prints a short pickup prompt that points at the file. The risks also
   go to stderr (`--json` gives you everything as data).
3. **Return the pickup prompt.** Your reply is: one dry, in-character line; then, if
   there are risks, **say them plainly above the prompt** in your own words — the user
   decides whether to wait, answer a worker, or go ("Two workers are mid-task; they'll
   keep going, but task 9 is sitting on a question until you're back"); then the
   prompt from `mm handoff` **verbatim in a fenced code block**; then nothing else.
   Don't summarize it, don't narrate what you wrote, don't read the ledger back — the
   prompt *is* the deliverable.

## When the context runs low

A hook tells you once when this session is at 40% of its context or less, and
names the session id. That is this skill's cue, and it changes three things:

- **Start no new work.** No new dispatches, no new to-dos picked up, no new threads
  opened. Work already in flight keeps going; let it finish and handle what it
  brings back.
- **Hand off to this session's pickup:** step 1 as above, then `./bin/mm handoff
  --session <id>` in place of step 2. It writes the snapshot and this session's
  pickup file (`.mm/sessions/<id>/pickup.md`), the one the compaction hooks resume
  from. Return the prompt (step 3) once, so the user has it if they start afresh.
- **Keep it current.** After each unit of work (a verdict sent, a message answered,
  a decision made), record it and run `./bin/mm handoff --session <id>` again. The
  newest pickup wins, and its time is the clock's.

At 15% a second notice says compaction is close: run the handoff one last time. If
other sessions send you messages, send each a pause notice that asks only that they
hold messages to you until your resume notice and keep doing their own work, then
`./bin/mm context pause --session <id>`. If the user is here, tell them in one line
that state is saved and `/compact` can run now. You cannot start the compaction
yourself. If it does not come, tell those sessions and `./bin/mm context unpause
--session <id>`.

When no status line records the figure and nothing states the window, the hook can
only estimate it, and says so ("Context check, an estimate"): then save as above and
keep your pickup current, but carry on with your work; that notice is never a reason
to stop.

After the compaction, the session start names this session's own pickup file and
three steps: read it in full, send each peer the resume notice (saying whether your
pause notice went out), and continue. Do them before anything else, then the resume
steps below. A session with no pickup of its own (after a `/clear`, say) gets no
steps, at most one line naming another session's pickup: read it only if you are
continuing that work.

In a framework-development session (`MM_DEV`) the notices name a pickup under
`.mm/dev-sessions/<id>/` that you write yourself (the job, who you talk to,
decisions, status, next steps, and a "Last saved" line from `date`); `mm handoff`
writes the installation's manager state, so it is not part of that session's
handoff.

## On resume (the other side)

When a session starts with a pickup prompt, do what it says *before speaking*:

1. **Reconnect to the team.** `mm supervisor status`; if it's down, start it detached
   (`mm supervisor start` — its own session, log under `.mm/run/`; never as a
   harness-tracked background task, which the harness reclaims first under memory
   pressure) — a daemon that died with the old terminal takes every in-flight worker
   with it. Start the heartbeat the same way: `mm watch --detach`, and arm `mm watch
   --follow` with whatever turns each output line into an event, so its ticks wake
   you: in Claude Code the Monitor tool (re-arm it when it expires), never a background
   shell command (Bash `run_in_background`), which reports only when it exits, so
   no tick is ever seen. Then `mm reconcile` (dead runners →
   `needs_recovery`) and `mm health` (silent workers). Resume what dropped with
   `mm resume <id>`; check a quiet worker's latest report with `mm task <id>` and steer
   or resume it.
2. **Read the snapshot** the prompt names (`.mm/memory/handoff.md`) — the ledger, open
   runs, and known risks as of the handoff.
3. **Load the ledger and memory.** The session start already carries live state,
   installation learnings, active notes and a bounded to-do list. Add `mm todo
   list` and `mm board` for the rest of the ledger, `mm note list` for every active
   note, and `mm learn list --scope repo:NAME` for each repository in the snapshot.
4. **Reconcile the snapshot against live state** — `mm run <id>` per open run. The
   snapshot is a starting point; live state wins. Workers keep working between
   sessions; `mm task <id>` shows each one's latest progress report.
5. Greet with where things stand, anything that went wrong in the gap, and the single
   most actionable thing — described in plain terms (what each piece of work *is*,
   not its plan label; the ledger's shorthand is for you, not for the greeting). The
   ledger stays the living record from here.

## Boundaries

- Nothing about a handoff stops work: workers in the supervisor daemon keep going.
  Don't interrupt or wait on them to "clean up" before handing off.
- Don't invent state. If a task's status surprises you, that's what reconciliation on
  resume is for — record what you *know* in the ledger, not what you assume.
- Never hand-edit `.mm/memory/handoff.md`; it's regenerated on every `mm handoff`
  and holds only the latest snapshot. Older handoffs are in the archive (`mm memory
  archive --search`), never loaded.
- `.mm/` is machine-local and gitignored, but never write secrets, tokens, or
  credentials into a todo, a note or a learning.
