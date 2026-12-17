---
name: update-middle-manager
description: >-
  Bring the harness itself up to date without losing the team's work: bring in-flight
  work to a good stopping point, save durable state, stop the supervisor and the
  heartbeat, pull the latest main, run whatever install and config changes the update
  needs, restart detached, and pick back up exactly where the work was paused. Use when
  the user asks to update, upgrade, or pull the latest Middle Manager, when `mm`
  reports it is behind main, or after you merge a Middle Manager change yourself.
  Mechanics live in `mm` and git; this skill owns the order and the judgment.
user-invocable: true
---

# update-middle-manager

Updating the harness is the one maintenance act that touches every worker at once:
the supervisor is the parent of every runner thread, and stopping it interrupts
every worker still running (waiting up to 20 s, then killing one that ignores the
interrupt) and records each cut-short turn as `worker_stopped`, to be resumed after
the update. A turn it could not finish recording is named by `mm supervisor stop`
and marked `needs_recovery` by `mm reconcile`. So the order is fixed — **settle,
save, stop, pull, reconfigure, restart, resume** — and nothing is skipped because
"nothing is running". An update
that ends with the manager unable to say where the team stands is a failed update.

Two repositories are involved and must not be confused: the **harness repo** (this
checkout, `mm`'s own source, where `git pull` happens) and the **registered repos**
under `.mm/repos/` (the user's code, never touched by an update). `.mm/` is
machine-local and gitignored; the pull cannot change it, and the update must not
either except through `mm` commands.

## 1. Settle: bring in-flight work to a good stopping point

1. `mm status`, `mm health`, `mm run <id>` for every open run — know what is live.
2. **Live turns.** A worker mid-turn is cheapest to let finish. If `mm health` shows
   workers alive and their last plan or progress note suggests the turn ends soon
   (a Codex worker at its gate, a Claude worker writing its done note), wait for it —
   the heartbeat's ticks through your listener (`mm watch --follow`) say when it lands,
   not a blocking `mm wait` in a live turn. If a
   worker is early in a long turn, decide with the user whether to wait or accept a
   resume after the update; say which workers and roughly how far along.
3. **Questions.** Answer anything `blocked` that an existing decision settles
   (`mm answer`); leave the rest — a question survives a restart, a live turn does not.
4. **Reviews and deliveries.** Do not start a review or a delivery you cannot finish
   before stopping; a `worker_done` task waits safely.
5. Do **not** dispatch anything new from here until step 7.

## 2. Save durable state

Run the `handoff` skill in full: make the todo ledger true right now — including a
todo per worker you expect to resume after the update — drop durable facts into
memory, then `./bin/mm handoff` for the snapshot and the pickup prompt. Keep the
prompt; step 7 follows it. Note the harness commit you are on:
`git -C <harness root> rev-parse --short HEAD`.

## 3. Stop the team's daemons cleanly

Stop all three, with the code you are about to replace:

1. The listener: end the `mm watch --follow` you armed as your harness monitor
   (in Claude Code, stop its Monitor). `mm status` must no longer say "listener armed".
2. The heartbeat: `mm watch --stop`. `mm status` must say the heartbeat is not
   running (`heartbeat: not running`, or `heartbeat: NOT RUNNING` while work waits).
3. The supervisor: `mm supervisor stop`. `mm supervisor status` must say no
   supervisor. The Command Center runs inside the supervisor, so this stops it
   too. An app started on its own with `mm app serve` is not the supervisor's:
   stop that one as well (end its harness task or terminal), or it keeps the
   port, serves the old code, and the new supervisor comes up without an app.

All three keep running the code they started with, and a heartbeat or listener
from older code holds no lock, so the new code cannot prove it is still running.
If one was missed, the new `mm status` says "a heartbeat (or listener) from older
code may be running as pid N" and `mm watch --detach` refuses to start a second
one: the advice prints what pid N is running; `mm watch --stop --pid N` stops it
only when that command line is a Middle Manager watch, and refuses anything else.

`mm supervisor stop` interrupts every worker still
running a turn, which is why step 1 lets live turns finish first. It waits up to
20 seconds for each interrupted worker to exit (then kills it, so it does not keep
its slot) and records the turn: the task lands `worker_stopped`, saying the
supervisor stop cut it short, and `mm resume` picks it up; its uncommitted edits
stay in the worktree, and no worktree is removed. While it stops it starts no
worker: a queued steer or answer stays queued and is delivered after the restart.
It prints the tasks it interrupted, the ones it had to kill, and any turn still
being recorded when it exited (that one is `mm reconcile`'s after the restart).
Do not kill workers by hand.

These stops come before the pull, never after: a supervisor keeps running the code
it started with, so pulling under a live one leaves the new CLI talking to old
code. If `mm status`, `mm health`, `mm doctor` or `mm supervisor status` ever says
"the supervisor is running older code; restart it", this step was missed: go back
to step 1 for the workers it runs, then stop it and start it again. Until then
`mm health` withholds its kill advice; follow it, and kill nothing.

## 4. Pull the latest main

In the harness root: `git status --porcelain` must be empty. A dirty harness checkout
is not yours to resolve during an update — stop and show the user what is modified.

No gating test run may be under way: a whole-suite run or `make contribution-check`
in this checkout or any of its worktrees (a worker or another session building a
change to Middle Manager). The suite fails a run when the checkout's HEAD moves
during it, and this pull moves it. Wait for the run to finish, or tell whoever
started it that the update will fail it and that they should run it again after.
Then `git fetch origin main` and `git pull --ff-only origin main`. A non-fast-forward
pull means the checkout is on a branch or has local commits; say so and stop. Record
what arrived: `git log --oneline <old>..HEAD`, and read the commit messages — they
are the record of *why* each change was made and what it changes for you.

## 5. Run the config changes the update needs

Every step is idempotent; run all of them, in order:

1. `./bin/install` — new or changed dependencies (`uv sync`), then the routines
   Middle Manager now ships (step 5 says what its `routine` lines mean).
2. `mm doctor` — validates `.mm/config.toml` against the new schema. A setting the
   update added takes its default; one it renamed or removed is named as skipped.
   Fix an invalid value with the `mm config …` command that owns it, never by
   hand-editing the file. A harness that lost auth shows here too.
3. `mm tools install` — companions at the versions the new `tools.lock` pins.
4. `mm status` — any `mm` command migrates `.mm/state.db` forward; this is the one
   that shows you the result.
5. Read the `routine` lines `./bin/install` printed. It ran the step `mm setup`
   runs, after migrating `.mm/state.db`: it copied in any routine Middle Manager
   now ships that the home lacks and was never offered, one line each. It never
   overwrites one (`left alone`), never brings back one the user removed
   (`skipped`), and installs a scheduled one paused; a problem is one line and the
   install carried on. Tell the user each `installed` line, and that a paused one
   starts with `mm routine resume NAME`: resuming it is the user's call, never
   yours. `mm doctor`'s `Shipped routines` line says how many this home has been
   offered and names `mm routine install NAME` for any never offered. If the lines
   say `shipped.json` cannot be read, nothing changed: show the user and repair the
   file, never delete it, then run `mm routine install`.
6. Reread [`docs/manager-runtime.md`](../../../docs/manager-runtime.md) — it is your
   contract and the update may have changed a command, a flag, a default, or a rule.
   Then any skill the commit messages name. If the runtime now says what one of
   your learnings says, retire it (`mm learn retire ID --reason "the runtime says
   it now"`), or mark it promoted if it was yours (`mm learn promote ID --ref
   <PR url>`). If the runtime now contradicts a learning, that is a conflict for
   the user: `mm memory sweep` puts it on the deck.

## 6. Restart, detached

`mm supervisor start` (never `serve` in a harness background task) and
`mm watch --detach`, then re-arm `mm watch --follow` (the old one ended in step 3)
with whatever turns each output line into an event: in Claude Code the Monitor tool,
re-armed whenever it expires; never a background shell command (Bash
`run_in_background`), which reports only when it exits, so its ticks are never seen. Confirm with `mm supervisor status` — it says `(detached)`,
names the log and the code it serves, and no line says to restart it — and
`mm status`, whose heartbeat line says the listener is armed and whose `app:`
line gives the Command Center's address. The supervisor starts the app itself;
when it could not, the `app:` line says `not running` and why (the port is taken,
say by an `mm app serve` still holding it) or `off` (the app is off in config).
Free the port and restart the supervisor rather than starting a separate
`mm app serve`.

If the desktop app was open before the update, quit it in step 3 and open it
again here, after the supervisor is back: it shows the Command Center the
supervisor serves. Run from this checkout, that is `npm start` from `desktop/`,
in the background so it does not hold your turn, and the relaunch picks up any
change the pull made under `desktop/`; an installed Middle Manager.app is opened
the usual way and changes only when a new build is installed. Check that its
process is running before you say it is back.

## 7. Pick back up where the work was paused

Follow the pickup prompt from step 2 exactly as a new session would (the `handoff`
skill's "On resume"): `mm reconcile` (a turn the old supervisor could not finish
recording lands in `needs_recovery`), `mm health` (it names any live pid it cannot
prove is a worker, such as one that outlived the old supervisor from before start
times were kept: check it with `ps -p <pid>`, kill it if it is the worker, or pass
`--not-the-worker <pid>` once you know it is not), then `mm resume <id>` for each
`worker_stopped` or `needs_recovery` task — every resume
verifies liveness and says `worker alive` or reports an incident; a resumed Codex
worker gets its queued messages, a Claude worker its session. Read the snapshot,
load the ledger and memory, reconcile against live state, and greet the user with:
the harness commit you moved from and to, what the update changed for the team in
one or two sentences, which workers resumed and which finished on their own, and the
single most actionable thing now.

## Boundaries

- Never `git pull` with workers you have not accounted for; never `git reset`, stash,
  or force anything in the harness checkout — a dirty checkout is the user's call.
- Never pull while a gating test run is under way in the checkout or its worktrees:
  the suite fails the run when HEAD moves.
- Never touch the registered repos or their worktrees during an update.
- Never edit `.mm/config.toml` or `.mm/state.db` by hand; `mm doctor`, `mm setup`
  and `mm config` are the tools.
- An update that fails part-way stops and reports which step failed and what is
  still running; it does not improvise past a failed `install` or `doctor`.
