# Task status, steering, and resume

A task's status is a claim about what is happening right now. It has to be true:
the manager schedules, nags, and reports off it, and the heartbeat treats
`failed` as an incident. This is the contract.

## Statuses

| Status | Meaning |
| --- | --- |
| `requested` | The task row exists; no worker has started. |
| `in_progress` | A worker session is live, or is being started right now. |
| `worker_done` | The worker finished a turn and reached its stored terminal phase. A `done` task also has nothing unpushed; a `review` task stays local for manager review and delivery. Neither may leave a backgrounded command hanging. |
| `worker_stopped` | The turn ended mid-gate, or ran over its time limit, or a supervisor stop cut it short. Not terminal, not a failure — the work is there and unfinished, and `mm resume` picks it up. |
| `blocked` | The worker filed a blocked note and ended its turn: its newest note this turn is `--phase blocked`, and that note's text (a question or a statement of what is in the way) is shown as "Blocked: <note>". A bare `mm resume` is refused; `mm answer` (or a stored decision) resumes it. |
| `failed` | The worker's *current* session ended without a result. |
| `needs_recovery` | The runner process vanished without recording a result. |
| `delivered` | Pushed after an approved review, with its pull request open (or `--no-pr` said to deliver without one). A delivery that could not open the pull request it was asked for leaves the task where it was. |
| `closed` | The manager closed it (`mm task close`): over, with no delivery. |
| `cancelled` | Set by hand with `mm task set-status`, the repair hatch: over, abandoned. |

## Before a worker starts: the trust checks

About 40% of worker reflections in performance assessment 6 named a false start
`mm` could have caught in a second (issue #95): a gate command the worker's
allowlist denied, a `make` target missing at base, a lease cut at the wrong
commit, and a stale local origin that made a correct starting commit look missing.
`mm dispatch` now checks all four, and a worker never starts on a base, remote or
gate it cannot trust.

| Check | When | Refused when |
| --- | --- | --- |
| `remote` | Before any task exists | The base clone's `origin` is a forge URL naming a different repository than the registered forge (ssh and https spellings of one GitHub repo agree). A local-path origin is a supported registration and passes. Fix: `mm repo add <path> --forge-url ...`. |
| `base` | Before any task exists, after one `git fetch` of the repo's upstream remote (the forge remote when `origin` is a local path, so a stale checkout never supplies the base) | The brief's "you must see `<sha>`" commit is not on that remote, or the `--base` / `--stack-on` branch is on neither the remote, the base clone, nor the stack parent's worktree. |
| `gate` | Before any task exists; Claude dispatches only (Codex workers have a real shell) | A segment of the repo's recorded local gate (split on `&&` and `;`) opens with a `NAME=value` assignment, or is not covered by the worker's allowlist (the brief lint's matching), or runs `make` with a target that is not a rule in the Makefile at the intended base. Targets are **parsed** from the Makefile text (`git show <base>:Makefile`), never executed, so included makefiles are not read. |
| `lease` | After the lease exists and has been moved onto its starting branch, before the worker starts | The lease HEAD is not the intended base: the `--base` / `--stack-on` branch head or the remote default branch head must match exactly, and the brief's named commit must be HEAD or an ancestor of it. The task is marked `failed` with a `preflight_refused` event naming both SHAs, the lease is released, and no worker runs. Fix: `mm repo sync <repo>`. |

Two more checks decide whether this worker should start *now*, beside the work
already in flight (issue #97). Two briefs touched one server module concurrently
off a pinned starting commit, and a child was stacked on a parent that had not
committed yet, so it started from `main`. Both run in the supervisor before any
task row exists; a refusal creates nothing.

| Check | When | Refused when |
| --- | --- | --- |
| `overlap` | Before any task exists | An in-flight task in the same repository (a working status, a lease worktree on disk, activity in the last seven days) touches a path the brief touches: its `Touches:` list or its diff against its base. The `--stack-on` task and the stack under it, or the in-flight task whose lease branch `--base` names, are not counted. The refusal names each task, its paths, and the `--stack-on <id>` to use. Delivered, merged and closed tasks are never in flight. |
| `empty-parent` | Before any task exists | The `--stack-on` parent, or the in-flight task whose lease branch `--base` names, has no commits beyond its own `base_sha` wherever its branch is found: on the forge (`git ls-remote`), as the base clone's branch, or in its lease worktree. One commit anywhere, pushed or not, passes. Fix: wait for the parent's first push. |

`--accept-preflight <check>` (repeatable; `remote`, `base`, `lease`, `gate`,
`overlap` or `empty-parent`, nothing else) lets a dispatch through one check and
requires `--reason`. Each
accepted check is recorded on the task as a `preflight_accepted` event carrying
the reason and the refusal it waved through. There is no blanket skip.

A part of an approved plan (`mm plan`, see the runtime contract's "Work in several
parts") is dispatched by the heartbeat through exactly these checks, with
`--strict` and never with `--accept-preflight`. A refusal creates no task: the part
stays `ready` with the refusal recorded (a `plan_part_refused` event the first time
it says something new), and the next heartbeat tries again. An `empty-parent`
refusal is the usual one for a stacked part whose parent has not committed yet; it
clears on the parent's first commit. A part that starts is linked to its task, with
`task_deps` rows to the parts it waited on and `stacked_on_task` when it is stacked
(a `plan_part_started` event). A start with no answer (`mm dispatch`'s client
timeout, a connection broken after the request, an empty reply) is unknown, not
refused: the part stays `starting` (a `plan_part_unconfirmed` event), and if no task
appears within 15 minutes it goes back to `ready`, said once. Before any start, from
`ready`, from an unconfirmed `starting` or from a stale claim, the heartbeat looks for a live task in the part's repository,
made since the plan was approved and linked to no part, that is this part's: its
recorded brief file is the part's brief, or, when it has recorded none yet, its title
is the part's title. Such a task is linked instead of starting another; one that is
`failed` or `needs_recovery` is said so, with `mm resume <id>`. A live claim with no
note belongs to its claimer, which is inside `mm dispatch` and reports how it ends.
Every change to a part or step (claim, link, refusal, release, needs-brief, done, step
asked) is conditional on it still being where the caller left it, and only the caller
whose change landed announces it, so the heartbeat and the supervisor never say one
thing twice. Every plan event
carries the line the heartbeat relays, so news the supervisor's own tick produced is
relayed too.

Every fresh lease is moved onto its starting branch before the `lease` check:
the `--base` / `--stack-on` branch when one is named, and otherwise the repo's
default branch, fetched from its forge and `git reset --hard` onto. A reused pool
slot is parked wherever its last task left it; on 2026-09-18 a default dispatch
got a slot several commits behind a current base clone and was refused, because
only `--base` and `--stack-on` ever moved a lease. The task's `base_sha` records
the resulting HEAD. A repo with no forge on record keeps the lease where it was
cut.

## A turn ending is not the same as finishing

A Claude worker started the full backend suite, the tool's foreground cap pushed
it into the background, and the worker ended its turn to wait for it. The
backgrounded suite was killed with the session, the branch was never pushed, no
`done` note was ever filed — and the harness recorded `worker_done` (task 103,
2026-09-04; task 104 repeated it with browser smoke retries).

`mm dispatch --ends-at review|done` records the task's terminal phase (`done` by
default). `mm resume --ends-at ...` can override and persist it; otherwise resume
keeps the stored value. `mm progress --phase done` is refused without a state
change for a review-ending task.

A worker that needs a ruling files `mm progress <id> --phase blocked --note
"<question>"` and ends its turn. Claude and Codex report only a completed or failed
result, so that note is how a real worker asks: when the newest note of the turn is
`blocked`, the task lands `blocked` and a `question` event carries the note's text
word for word. A blocked note with no text is refused. The preamble tells workers
what the note holds: the question, the options they see, and what they will do with
each answer. The task becomes `blocked` only when the turn ends; until then it is
`in_progress` and nothing wakes the manager, which is why the worker is told to end
its turn. A turn that fails or stops after its blocked note keeps that status, since
it is how the turn ended, but its `question` event is still recorded and the
failure or stop line quotes it.

`mm answer <id> --answer ...` answers the unanswered question from the task's
newest turn (the turn boundary is the latest `resumed` event, the same one the turn
end uses) on a task that is `blocked`, `failed` or `worker_stopped`. It resumes the
worker with the answer and the question quoted, and only once that resume has
launched records the answer as a decision: a refused resume stores nothing. An
answer while the worker has filed its note but not ended its turn is refused and
stores nothing; so is a second answer, since the first answer's resume started a
new turn. A stored decision that matches answers it on its own and records
`auto_answered` with the decision's id. mm's placeholder for a note with no text is
never stored as a decision or answered from one. A question that comes back after
its stored answer was sent goes to the manager instead of looping; that check reads
the `auto_answered` events, so it holds across a supervisor restart. A bare `mm
resume` of a task with an unanswered question is refused and names `mm answer`;
`--message` still resumes it with something else.

Otherwise a completed turn is judged on evidence. Any of these means the task lands
in `worker_stopped` instead:

| Signal | What it means |
| --- | --- |
| The newest progress note of this turn is not the stored terminal phase | The worker never said it got to the agreed handoff. A turn starts at the task's latest resume, so a resumed turn that files no note does not inherit the `done` of the turn before it. |
| A `done` task's branch holds commits no remote has | The work was never pushed, so nobody but that worktree has it. Review-ending tasks deliberately leave this delivery step to the manager. |
| The session's last tool call was a backgrounded command | Whatever it was waiting on died with the session. |

"Commits no remote has" is asked by patch, not by SHA, so a branch that a stack
cascade rebased upstream reads as pushed rather than as a pile of unpushed work.
The check runs *before* the supervisor's end-of-task auto-commit, so the
supervisor's safety commit is never itself a reason to stop; it is pushed with the
rest when the turn's newest note is `done` (below). If git refuses that safety
commit or the staging before it (a pre-commit hook, a signing rule, a locked
index), the work is in nobody's history, so nothing is pushed, the turn lands on
`worker_stopped` with git's own words, and the `autocommit` event says it was
refused rather than committed.

`mm run` surfaces the reason next to the event, `mm task <id>` shows it, and
`mm resume <id>` **with no `--message`** sends the worker back in with what was cut
short (except after a plan note: a worker that stopped to wait for its plan review
hears only that review) — the unfinished gate, the unpushed commits, and the instruction to run the
suite in the foreground, commit, and file the done note. Workers do not push: mm
pushes the branch when the turn ends (below) and at delivery, through the
secret-file gate, and a worker's git refuses a push (its launch gets a git
configuration that sends every push to a refusing helper). At the end of every
turn a tip of the task's branch on the forge that mm did not push is fetched and
gated at once, whoever pushed it: a `worker_pushed` event when the commits are the
worker's own, `branch_moved_outside_mm` otherwise. A tip the gate cannot read is
not recorded: the check is owed, and mm's own push and delivery wait for it.
Every other ref of the forge is read in the same `ls-remote`, as the worker
launches and at the end of the turn. What moved during the turn and whose tip mm
did not push is judged from the forge (what the slot lacks is fetched into mm's
own refs, and history is read with the slot's graft and shallow files off); what
moved between turns, from what the slot holds. A turn whose end read failed is
compared at the next read that succeeds, as that turn. A refused file is a fact
about the repository, said once by its content (`forge_ref_moved_outside_mm`
and one rotation to-do), shown until acknowledged for the repository; it stops a
turn only when the commits were made in that worker's worktree (blame reads
HEAD's reflog only; a tag on a blob or a tree stops no turn). A ref the gate
cannot read (`forge_ref_unread`) and refs left unexamined (a failed fetch, or
the check's time budget spent) hold nothing and are tried again at every check
of the repository; a check judges in batches, batch after batch until its budget
runs out, and when the count rose at the end of three turns in a row, each check
spending its whole budget, one line says the check is not keeping up and names
`--forge-check-seconds` and `--forge-refs own`. The check at a turn's end and the
read at a launch each have one time budget (120 seconds by default, `mm repo
set <repo> --forge-check-seconds`), counted only while the check runs: the
task's branch is judged first, and only a branch it did not reach leaves the
check owed and holds mm's push and delivery of it. A push to another repository is not seen, nor a push between
turns of commits the slot does not hold, nor a secret pushed and then covered by
a clean force-push inside one turn; contents of 64 KiB or more are sized, not
read. The full list is in `docs/manager-runtime.md`. Claude workers are told the same thing up front in the injected command rules.

For repeatable proof, `mm receipt <task> -- <command>` runs in that task's clean,
resolved process environment, writes combined output to the task evidence directory
as `.txt`, appends the UTC/command/exit/elapsed/head result to `receipts.txt`, and
propagates failures.

### The push the harness finishes for the worker

Unpushed commits are the one signal that does not need a resume. On 2026-09-04
three of four workers filed a done note and still could not get their commits onto
the remote — a push hook failing on advisories already on the default branch, a
push held by the permission layer, a turn that ended first — and the manager
pushed each lease branch by hand. A lease branch is named after its task and
nothing else writes to it, so that push is always safe and the harness makes it.

When a completed turn's *newest* note is `done` and the branch still has commits
(counted after the auto-commit, so the safety commit is included, on top of a
branch the worker pushed itself if it did), the supervisor pushes the lease worktree's head to that branch itself (no force,
after the auto-commit so the safety commit goes up too), records it as a
`pushed_by_manager` event naming the branch and the SHA, judges the turn again on
what is true afterwards, and only then lands on `worker_done`. A turn that stopped
*before* `done` is missing more than a push, so nothing is pushed and it stays
`worker_stopped` exactly as before.

That post-turn push first proves the task's recorded lease is still active. If a
`lease_released` event returned the slot, the push is skipped and a
`push_skipped_no_live_lease` event records why; the stale task path is never used.

It also never pushes a branch that backs an open pull request: one `mm deliver`
opened or found, or one `mm watch` has seen for the branch, until a merge is
recorded or the watch sees it merge or close. A push there would land commits
nobody reviewed on that pull request, reset the approvals people already gave it,
and skip the review gate. Instead a `push_held_for_review` event names the pull
request and the commits wait for review: `mm review approve <id>`, then
`mm deliver <id>` pushes them. Waiting for review is not a stop, so the task lands
on `worker_done` unless something else cut the turn short. `mm task push <id>`
holds back the same way. A task delivered without a pull request is pushed as
before. The worker is told outright too: its command rules already say not to
push, and every `mm resume` of a task whose branch backs an open pull request
repeats it, saying why, so it only commits and reports.

If the remote refuses the push, the task stays `worker_stopped` and the reason
carries the last 20 lines of the push's stderr, so `mm task <id>` shows the hook's
own words rather than a guess. `mm task push <id>` is the same push run by hand —
for that task once the hook is fixed, or for any task whose lease worktree is
still on disk. It prints the SHA it pushed, or the refusal it got.

## A turn's time limit

A worker that hung held its slot until somebody noticed: nothing ever stopped it.
Each turn now has a time limit, counted from that turn's launch, so a resume is a
new turn with a new clock. It is 4 hours unless set: `mm config health
--turn-limit 6h` (`[health] turn_limit`, also `90m` or `45s`) for every task, and
`mm dispatch --time-limit ...` for one task and all its turns (kept as the task's
`turn_limit` fact, `mm task env`). 0 or nothing means the default, the task's
falling back to the configured one; only the word `none` means no limit.

At the limit the supervisor interrupts the worker, as a stop does, and kills its
process group if it has not exited 20 seconds later. The turn's ordinary end then
runs: the auto-commit commits the work so far to the task's own branch, the push
gate pushes it when the newest note is `done`, and the turn is judged. It lands
`worker_stopped` with "ran 4 h, over the limit" as its first reason, never
`failed`, and `mm resume` picks it up. The `worker_stopped` event carries that
reason as `over_limit`, and the heartbeat says it once ("over time: task N ran 4
h, over the limit"), on the tick that reads that event. A turn whose worker had
already finished when the limit came (it is committing, pushing or being judged)
is left to finish: the limit is about a worker that will not stop, not a slow
hook.

- **The result decides.** A worker that gave its result inside the limit and
  whose process was then slow to exit (a CLI flushing, a stop hook) is ended at
  the limit, but its turn is recorded as the result says: `worker_done`, never
  over the limit. Its `worker_done` event adds, in `ended_at_limit`, that the
  process was still running at the limit after its result and was ended. The
  exit code that ending causes is not read as the worker's.
- **Never in the middle of a merge.** When the worktree is in the middle of a
  merge, a cherry-pick, a revert or a rebase (`MERGE_HEAD`, `CHERRY_PICK_HEAD`,
  `REVERT_HEAD`, `rebase-merge` or `rebase-apply` exists), the auto-commit holds
  back: a commit then would conclude the merge with its conflict markers in it.
  Nothing is committed or pushed, the worktree is left as it is, and the
  `worker_stopped` event names the operation (`operation_in_progress`) in its
  reasons, which the default resume message passes to the worker with how to
  finish or abandon it.
- **A signal only with proof.** The limit, a stop and a steer signal a worker's
  process group only while its leader is the supervisor's own unreaped child,
  whose start time still reads as it did at launch: then its pid, the group's id,
  cannot have been given to anyone else. The group is signalled even when its
  leader has exited, since a child left in the group is still the worker. Each
  turn's watchdog ends when that turn's reading ends, however it ends (a crash of
  the runner thread included), so an old turn's watchdog never reaches the worker
  of a steer or a resume that replaced it.
- **Output held outside the group.** A process the worker started in a session of
  its own (`setsid`, a daemonising server) is outside the group the kill reaches,
  and may hold the worker's output open. Two seconds after the group's kill, the
  runner stops waiting for that output, closes its end, and records the turn:
  `worker_stopped`, over the limit, with `output_abandoned` naming the process
  (its pid, when `lsof` can find it). That process is not ended: it is not the
  worker's to end. The limit always ends the turn's bookkeeping.

Time spent waiting on the manager does not count. A worker with a question files
its blocked note and ends its turn, so the clock stops with that turn; `mm
answer` or a stored decision starts the next one.

## Steering a live worker

`mm steer <task> --message ...` picks its mode from the provider's proven
capabilities (the machine-local `.mm/provider-capabilities.json` if a local
probe wrote one for that provider, otherwise the tracked
`provider-capabilities.json`), and reports which one it used:

| Mode | When | What happens |
| --- | --- | --- |
| `interrupt_resume` | The provider proved resumable mid-work interrupts (Claude) **and** a turn is live | The live runner is retired, the turn is interrupted, and the session is auto-resumed with the steer text. **The task stays `in_progress` throughout.** |
| `checkpoint_pending` | The provider cannot take a mid-flight steer (Codex) and a turn is live | The message is queued and delivered by resuming the session the moment the current turn ends. Queued messages are **additive**: every message since the last delivery goes into that one resume, in the order sent, each labelled — a later message supplements the earlier ones. `mm steer --replace` queues a message that **supersedes** everything queued before it; superseded messages are named in the `steer_applied` event and never replayed. The response lists the queue and says which messages will be delivered and which superseded, so the CLI never promises delivery of a message that will not survive. |
| `resume` | No turn is live (finished, delivered, blocked, failed, or the process is gone) | The session is resumed immediately with the steer text, because there is no checkpoint coming. |

The interrupt path used to leave the task `failed`. The interrupted process exits
non-zero with no result event, which the adapter correctly reads as a failed
*session* — but a steer is a redirection, not a failure. So the runner is marked
**superseded** before the signal goes out; its exit is recorded as a
`runner_superseded` event against the retired session id and never touches the
task. A manual `mm resume` is no longer needed after a steer. A worker that has
not exited 60 seconds after the interrupt is killed, so the resume carrying the
steer can start. A worker that outlived a supervisor restart has only its
runner row: it is interrupted through its own process group, and the row is
closed out before the resume, so the steer is not refused as a duplicate. Only a process that provably is the worker its row started is ever signalled:
the runner row keeps the worker's start time from launch (read in UTC), and the
pid's start time must match it. A row naming a dead process, or a live one
whose start time reads and differs (the pid was reused), is closed without a
signal, and a live stranger is said in an `error` event. A live process that
cannot be compared — the row is from before start times were kept, or `ps`
could not read one — may be the worker, so nothing is signalled, the row is
kept and nothing runs beside it: the steer is queued as a checkpoint steer,
`mm resume` is refused (reason code `unproven`), and `mm task close` refuses.
Each names the pid and says to check it with `ps -p <pid>`. If it is the
worker, kill it and run the command again; if it is not, run the same command
(`mm resume`, `mm answer`, `mm steer` or `mm task close`) with
`--not-the-worker <pid>`, which closes the row without a signal and records
an `unproven_worker_cleared` event. `mm health` lists every such pid.

While the supervisor is stopping, a steer of a live turn is queued as a
checkpoint steer rather than interrupting it (the reply says so), and a steer of
a task with no live turn is refused and was not queued, so it must be sent
again.

## The supervisor's own bookkeeping

- **Stopping the supervisor** first stops it starting workers: from then on
  every launch is refused, the end of an interrupted turn starts nothing (a
  queued steer, a stored answer or a deferred continuation stays queued and the
  next supervisor delivers it on its first tick), and no worktree is removed. It
  then interrupts every running worker, waits up to 20 seconds in all, kills one
  that ignores the interrupt, and records each turn. A launch admitted just
  before the stop, still leasing or syncing its worktree, is waited for within
  that drain; its worker is never started, and the task is recorded
  `worker_stopped` ("the supervisor stopped before this worker started"). One
  still being prepared when the drain runs out is recorded `worker_stopped` as
  well, and `mm supervisor stop` names it with `mm resume <id>`. A cut-short turn lands
  `worker_stopped` ("the supervisor was stopped and interrupted this turn"), so
  `mm resume` picks it up. A stop commits nothing, so its `worker_stopped`
  event says what the cut turn left, read from git (no hook runs): the head
  (`head_sha`), the commits no remote holds (`unpushed`, also a reason) and the
  files with uncommitted work (`uncommitted_files`; the reason says
  "uncommitted work in the worktree: N files"). `mm task show` and `mm health`
  say that line for every stopped task whose worktree still holds such work,
  read afresh. `mm supervisor stop`, and Ctrl-C on `mm supervisor serve`, print
  the tasks interrupted, the ones killed, any whose output a process outside the
  worker's group still held (named, with its pid: the turn is recorded without
  it), and any turn still being recorded when the supervisor exited.
- **No command the supervisor started outlives it.** Its git, gh and treehouse
  commands run in process groups of their own, so they would run on after it
  exited with nobody enforcing their limit. A turn's end (its auto-commit, forge
  read and push) is waited for inside the drain; a command still running when the
  drain's time is up is stopped as a cut is (SIGTERM, then SIGKILL after the
  grace), and once more after the threads' last wait. A stopped push is recorded
  as not pushed (`worker_stopped`, naming the signal); its commits stay in the
  worktree for `mm resume`. A git command the stop ended comes back as a cut
  (exit 124, "stopped by the supervisor's stop"), so its caller records it as
  unknown. From that last sweep on nothing starts: a thread still alive gets a
  cut for any command it asks for, and its push is recorded as not started. The stop's summary and a `supervisor_stopped_commands`
  event name each command it stopped.
- **The drain looks at each worker's whole process group**, not only its leader.
  A leader that exited while a child in its group still holds the output is
  still running: the drain interrupts and kills that group, with the same proof
  every signal needs (see "A signal only with proof" above).
- **Every way of stopping the supervisor runs that one drain**, once: `mm
  supervisor stop`, Ctrl-C (SIGINT) on `mm supervisor serve`, and SIGTERM or
  SIGHUP (a closed terminal, `kill -HUP`) to either a `serve` in a terminal or a
  detached one (`mm supervisor start`, `serve --detach`). A SIGINT or SIGHUP
  ignored when the supervisor started (`nohup` ignores SIGHUP) stays ignored.
  SIGKILL cannot be caught by any process, so a supervisor killed with it runs
  no drain (see below). A detached supervisor used to take SIGTERM as "leave the serve
  loop": the socket and pid file went, the runner threads died with the process,
  and each worker kept running with no supervisor and a runner row nobody closed.
  Now the signal drains before the owner lock and socket are let go, so no second
  supervisor starts beside the workers being stopped, and a detached one writes
  the same summary to its log. A second signal while the drain runs is
  said ("already stopping") and changes nothing: the drain is already bounded,
  and cutting it short is what would leave turns unrecorded. Workers run in
  sessions of their own, so a terminal's Ctrl-C reaches them only through that
  drain, one interrupt each. A SIGINT ignored when the supervisor started stays
  ignored by the supervisor, but never by its workers: exec keeps an ignored
  signal, so a worker launched then is started through a short step that puts
  SIGINT back to its default, and the drain's interrupt stops it instead of the
  kill 20 seconds later.
- **A serve loop that crashes** (an exception, not a kill) records the thread's
  death as an `error` event and then runs the same drain before it exits, so its
  workers are recorded `worker_stopped` rather than left running with no
  supervisor. A detached one writes the drain's summary and then the failure
  ("supervisor stopped: its serve loop failed (...)", and the traceback) to its
  log before it exits. Once a detached supervisor or heartbeat has reported
  ready, nothing is ever written to the pipe it reported on: a failure after
  that goes to the log only. (Writing it to the pipe's closed descriptor, whose
  number the state database had been given by then, overwrote the database's
  header.) A supervisor killed outright (SIGKILL, a reboot) runs nothing, and
  the next start does not look back: what it left (open runner rows, workers
  still running) is found by `mm health` and `mm reconcile`, as before.
- **A worker that fails on its first instant** (a rejected model name, a launch
  that crashed) leaves a worktree with no edits and no commits beyond where the
  work started. Its lease is handed back so the pool does not fill with dead
  slots. "Where the work started" is the task's starting commit, after dispatch
  moved the worktree onto its starting branch, and the lease is read from the
  database, so a stacked or reused slot and a supervisor restart are covered. A
  worktree git cannot read (a corrupt index, a failed `git status`) is not known
  to be clean: its lease is kept, and an `error` event says why. Git runs
  outside the supervisor's admission lock, so a slow `git status` holds up no
  other dispatch or stop. A resume of that task asked for meanwhile waits up to
  10 seconds for the release and then rebuilds the worktree; past that it is
  refused with reason code `releasing` and a text that says to run it again (a
  continuation refused this way stays queued and is retried).
- **A turn being recorded is visible.** From the end of the worker's output,
  before its process is reaped, the runner row's phase is `finishing`, with the
  supervisor process recording it (its pid and start time) and a timestamp the
  runner refreshes every minute while it commits, pushes and judges the turn.
  Every command that asks "is a worker running?" reads it: `mm health` and `mm
  status` say "finishing its turn" (never DEAD), a resume is refused as a
  duplicate with "its turn is still being recorded; `mm wait <run id>`" (`mm
  wait` takes the task's run, which every such message names), `mm deliver`
  refuses until the turn is recorded, and a steer, even one that would
  interrupt, is queued: the worker has exited, so there is nothing left to
  interrupt, and the steer travels with the resume that follows the recorded
  turn.
- **The status comes with the slot and its record.** A turn's ending gives back
  its execution slot and then, in one transaction, writes the task's status
  (`blocked`, `worker_stopped`, `failed`, `worker_done`), closes its runner row
  and writes the events a reader of that status acts on (`worker_stopped`,
  `worker_done`, `question`, `error`), all under one hold of the supervisor's
  lock. A resume, an answer or a close sent the moment the task reads so is
  never refused as a duplicate of the turn that wrote it, and finds what it
  acts on: a bare resume the reasons the turn was cut short, an answer its
  question. A turn whose compare-and-set lost (the task was closed, delivered
  or resumed meanwhile) writes none of them.
- **`finishing` belongs to the supervisor running now.** A `finishing` row whose
  owner is gone (a supervisor killed or restarted while it recorded the turn)
  is an orphan at once, not finishing: `mm health` says DEAD, `mm reconcile`
  closes it and marks the task `needs_recovery`, and `mm resume`, `mm answer`,
  `mm steer` and `mm deliver` carry on as for any gone runner row. Inside the
  supervisor, a row is `finishing` only while one of its own runner threads is
  recording it. The 10-minute staleness bound is only for that thread being
  alive and stuck: a row nobody refreshed for 10 minutes is recoverable.
- **`mm reconcile`** leaves a runner alone while this supervisor's thread is still
  finishing it. Its process has exited, but the thread is still committing,
  pushing and judging the turn. A runner nobody here is finishing, whose process
  is gone, is marked `needs_recovery`, through the same compare-and-set as a
  turn's end, so a task closed, delivered or taken over meanwhile keeps its
  status. The supervisor's own once-a-minute mark and a launch of the same task
  happen in one order, under the lock admission takes: a resume admitted first
  (still leasing, no runner row of its own yet) means the mark writes nothing,
  and a resume whose checks straddled a mark written first is refused with "task
  N was just marked for recovery ... Run `mm reconcile`, then `mm resume N`",
  never started over it. Every git call at the end of a turn
  (commit, add, status, the worktree checks, the read of the task's branch on
  the forge, the shallow clone's fetch before a push, the push) gives up after
  5 minutes and reads as a failure; only the heartbeat's tick cuts its forge
  reads sooner, at 30 seconds. A read of the branch on the forge that failed or was cut is not
  "nothing unpushed": the turn tries mm's push all the same, and when that fails
  too it is `worker_stopped` with `unpushed_unknown` saying why it could not
  tell. The exception is a worktree whose head is still the task's recorded base:
  it has no commit of its own to put on the forge, so nothing is pushed (a push
  would only make an empty branch there), a `push_skipped_no_commits` event says
  so, and the turn is judged as one with nothing left to push. The turn's end reads the branch on the forge once: the push reuses that
  read, and after mm's own push the forge holds the commit it pushed. A `git
  status` that cannot list the new files commits nothing (the secret-file gate
  would have checked nothing) and stops the turn saying so. The check of the
  forge's other refs waits at most a minute for another check of the same
  repository (`forge_refs_lock_not_taken` records going on without it). The push is
  the exception where a repository's pre-push hook runs the full suite
  (`--push-hook-runs-full-suite yes`): it gets an hour. A push cut at its limit
  takes the hooks it started with it; its output is then waited for at most 2
  seconds more (a hook's child in a session of its own can still hold it), and
  a `push_cut` event says it was cut and whether something still held its
  output. The remote is then asked: if it holds
  the commit (a slow `post-receive` hook held only the reply), the push counts;
  if not, the turn is `worker_stopped` saying the push "did not finish". A
  runner still finishing 10 minutes after its worker exited is reported by
  reconcile as `stuck finishing for N min`, with one `error` event naming the
  task.
- **A supervisor thread that dies** (a runner thread after its turn, the resume
  after a steer's interrupt, the plan tick, a request handler) records an `error`
  event naming the thread and the error, once per thread, exception type and
  line, so a queued steer lost to a crash is never silent and a message that
  changes every time does not flood the log. A death with no run to report to
  (the plan tick, a request handler, the serve loop) is listed by `mm health`
  for a day. Two connections opening an older
  database at once both migrate it; a column the other one just added counts as
  added.

## Continuations that admission refuses

A worker ending releases its slot before its automatic continuation — a queued
checkpoint steer, a stored-decision answer, the resume after a steer's interrupt
— and a competing dispatch can take that slot, or the ceiling may have been
lowered since the worker launched. A continuation is **consumed only by the
launch that carries it**: the `resumed` event records the `steer_events` (and
the `superseded_steer_events` a replacing steer dropped) or the
`answered_question` it delivered, and `steer_applied` / `auto_answered` are
written after that launch, never before. A steer is delivered only when a
launch names its id; the position of a `resumed` event decides nothing, so of
two steers sent together, the one the first launch did not carry stays pending
and its deferral stays open. A refused resume therefore changes nothing about
what is pending. A steer queued for the end of a turn that ended as it was
written is looked at again once written: with no turn live or being recorded,
it is delivered there and then. It writes one `continuation_deferred` event
(actionable; repeated refusals for the same reason add nothing) and leaves the
task in a truthful status: `worker_done` or `worker_stopped` with the steer
still queued, `blocked` with the question still open, and — for an interrupted
worker whose resume was refused — `worker_stopped` rather than an `in_progress`
that no process backs. That `worker_stopped` is written only while no runner of
the task is live: a steer-resume refused because another resume's worker holds
the task (`duplicate`) writes no status and no error, and the steer rides that
worker's turn end.

Pending continuations are retried, each at most once per pass, whenever a
worker slot frees, at the end of `mm reconcile`, and on the supervisor's health
tick — which is how they survive a supervisor restart. Every retry goes through
ordinary admission and the ceiling; nothing is bypassed to make a continuation
land. A manual `mm resume --message` in the meantime supersedes nothing: queued
steers are still delivered at the next checkpoint.

## Superseded sessions

Every resume — an explicit `mm resume`, an auto-answer, a queued steer landing at
its checkpoint, or the auto-resume after a steer's interrupt — starts a *new*
provider session and retires the old one. Retired runners are recorded with
`superseded_at` and their session id, and at finalization they:

- do **not** set the task's status,
- do **not** raise an actionable `worker_done` / `question` / `error` event,
- record a `runner_superseded` event carrying the session id, exit code, and what
  the retired session's result would have been.

This closes the window where a superseded session's late `exit=1` overwrote
`in_progress` with `failed` while the resumed worker was alive and working. Every
terminal event now also carries the `session_id` it came from, so a late arrival
is attributable rather than anonymous.

## Closing a task, and statuses the manager sets

`mm task close` ends a task, so it first stops a worker that is still running.
A turn whose worker has exited and is still being recorded is waited for (up to
25 seconds) and not cut, so its own ending comes first; if it is still in its
last step (a commit hook, a push) after that, the close is refused, saying how
long it has been, and the task and its worktree are unchanged. A running worker
is stopped:
the supervisor marks the runner superseded, interrupts the worker, and kills its
process group if it has not exited after 20 seconds. The interrupted turn is
recorded as `runner_superseded`, never as `failed`. A worker that outlived a
supervisor restart has no runner in the new supervisor, only its runner row:
its process group (a worker runs in its own session, so that is its pid) is
interrupted and killed the same way, and the row is closed out. Only a process that provably is the worker its row started is ever signalled, and it is proven again before the kill: the runner row keeps the worker's start time from launch, and the pid's start time must match it. A row naming a dead process, or a live one whose start time differs (the pid was reused), is closed without a signal, and a live stranger is said in an `error` event. A live process that cannot be compared (no start time on the row, or `ps` unreadable) is not signalled and the close is refused, naming the pid; `mm task close --not-the-worker <pid>` goes through once a person has checked it. A row whose process is gone (a worker the person then killed, or one that died with an earlier supervisor) and that no live runner thread here holds, `finishing` or not, is closed by the next `mm resume`, `mm answer` or `mm steer`, which carry on; `--not-the-worker` naming such a gone pid says "pid N is gone; run `mm resume N`". With a worker running and no supervisor to stop it, the close
is refused and the task is unchanged.

A close can land while a launch is still leasing or starting its worker. The
launch reads the task just before it starts the worker and does not start it
for a `closed`, `cancelled` or `delivered` task, or for a runner already
stopped; it records `runner_superseded` with `started: false` and hands back
the slot it took. A close that lands as the worker starts stops it at once.

`closed` and `cancelled` stay put: nothing the runtime writes on its own (a
launch, a turn ending, a crash, a reconcile) moves a task out of them, checked
in the same statement as the write. A turn whose task was closed,
cancelled, delivered or resumed while it was being recorded is retired as a
superseded session: the task is read again before the auto-commit, before the
fetch and before the push, and from the first of those that finds it over, the
turn commits and pushes nothing more. Its status write is a compare-and-set
from the `in_progress` its launch set, made only while its runner is still the
task's session, and it closes the runner row in the same write; when it changes
nothing, the turn records one `runner_superseded` event with the reason and no
verdict. Its `reason_code` says what retired the runner: `task_over` (with the
status the task is at or going to) when the task was ended, by a close's stop,
a delivery, a cancel or a status set by hand, and `retired` only when a newer
session took the turn over (a steer's interrupt or a resume). It is recorded
once per runner, and a `task_over` one is not news for the heartbeat, because
the close or delivery already was. A delivery, close or cancel that lands while
the turn is recorded keeps its status (and a recorded merge its commit). A
runner that crashes writes `failed` through the same compare-and-set (and only
when no other runner of the task is live); a crash in a runner a close retired,
or whose task is over, is recorded as `runner_superseded` with `task_over`,
never as an `error`, and a crash after the turn was recorded keeps the status
it recorded. `mm resume` and `mm steer` refuse a
`closed` or `cancelled` task; `mm task set-status` reopens one on purpose.

Releasing a slot (`mm lease release`, or the release inside `mm task close`)
removes the worktree, so uncommitted edits are first committed to the lease
branch, which the release keeps. If the repository's hooks refuse that commit,
or `git status` cannot say what is uncommitted, the lease is kept and nothing is
removed. `mm lease release --remove-branch` discards both.

## Resume

`mm resume <task> [--message ...]` flips the task to `in_progress` **before** the
resumed process is started, so a task that was `failed`, `blocked`, or
`needs_recovery` stops reading as stalled the moment work resumes rather than
whenever the new worker happens to emit its first event. Because `in_progress` is
written first, the command then **verifies liveness**: it waits up to
`--verify-seconds` (default 10) for a runner with a live process, or a recorded
result, and prints `worker alive (pid …)` or `already finished`. Nothing appearing
is reported as an incident and the command exits 1 — on 2026-09-09 three resumes
went into a supervisor the harness had already killed, and nothing said so.

Every launch passes the same gates a dispatch does, in one function: a Claude
worker with an empty tool profile is refused, so is a launch below the disk
floor, and a launch that has to rebuild its worktree needs a free slot in a
Treehouse pool. That covers `mm resume`, `mm answer`, a steer that resumes, an
interrupt steer (checked before the turn is interrupted, so a refusal kills
nothing), and the supervisor's own continuations (queued steers, stored answers,
the resume after an interrupt).

The full disk floor applies only when a worktree must be created or rebuilt: the
standing value is `mm config health --min-free-gb` (default 5 GB), and
`MM_MIN_FREE_GB=<gb>` in front of one command overrides it for that command (the
CLI carries it to the supervisor with the request). A launch into a worktree that
exists checks nothing out and needs only 1 GB. A duplicate resume of a live task
is told so before any gate runs.

A refused `mm resume`, `mm answer` or `mm steer` changes nothing (a
`--force-unreviewed` reason is recorded only once the launch is admitted) and
names the remedy that works from where it was asked; a refused steer was not
queued. A refused continuation stays queued, is recorded as
`continuation_deferred` once per kind of refusal (its `reason_code`: `tools`,
`disk`, `pool`, `capacity`), not once per message, and is retried when a slot
frees, on reconcile, and every minute. Only the CLI measures what
`mm worktree prune` would reclaim; the supervisor's retries never walk the
worktrees.

A released lease identity and its old path are never reused. When that worktree is
gone, a resumable task gets a **new lease** on the same branch/base, then resume
proves the new lease owns the task and path before branch synchronization or worker
launch. If the old path still exists but the task's recorded lease is released,
mismatched, or owned by another task, resume refuses and names the
`lease_released` event; that is a recycled slot, not a rebuild candidate.

## Cascade: a worktree whose branch was rewritten upstream

A stack's upper branches are *rebased* when the layer below merges on its own, so a
task's worktree can be sitting on commits that no longer exist on its own branch.
(`mm stack merge` lands a whole stack in one atomic `gh stack merge`, so nothing is
left above to cascade; this is what happens when a layer merges alone — by hand,
or with `mm stack merge --layer-by-layer`.) Both `mm resume` and `mm deliver` check
for that first:

| What git says | What happens |
| --- | --- |
| The remote branch holds commits the worktree lacks, and the worktree holds nothing whose patch is not already upstream | The worktree is reset onto the remote branch and a `worktree_cascaded` event records both commits. |
| Both sides hold commits nothing upstream matches | The command is **refused**, naming both commits. Nothing is force-pushed: which commits survive is a judgement call, not a default. |
| The remote was rewritten, but the worktree holds uncommitted changes to tracked files (for example, work a refused auto-commit left behind), or untracked files whose paths the remote now tracks | The command is **refused**, naming the files. The move is a hard reset, which would throw them away or overwrite them. To keep them: commit them, then `git -C <worktree> rebase <remote>/<branch>` (it drops the commits the remote already holds), then resume. |
| Anything else | Nothing happens. |

"Holds commits the remote lacks" is a question about *patches*, not SHAs
(`git cherry`): a rebase gives every replayed commit a new SHA, so counting SHAs
would read a freshly cascaded branch as full of unpushed work and refuse the whole
stack. A cascade does move the head, so a review approved before it no longer
binds — the delivery gate asks for a re-review at the new commit.
