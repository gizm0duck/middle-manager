---
name: routines
description: >-
  Turn work the user asks for again and again into a routine: a local folder
  with scripts for the mechanical part, a SKILL.md for the judgment, incremental
  state, a view in the Command Center made for the decision it supports, and a
  history of every run. Use when the same kind of request or check has come up
  about three times (offer it once with `mm routine suggest`), when the user asks
  to "make this a routine", "run it every time", or "automate this check", when
  running one (`mm routine run`, `continue`, `finish`), when recurring work should
  run on a schedule (`mm routine due --start` from the heartbeat, `mm routine
  pause`), when an `app_routine_run` event arrives, and when a routine's trend
  shows it getting slower or dearer.
user-invocable: true
---

# routines

Some asks come back: every morning "what needs my review", every Monday "which
dependencies are behind", after every deploy "did the error rate move". Doing each
one from scratch costs the same tokens and the same minutes every time, and the
user never sees how it went last time. A routine is that ask made efficient,
inspectable and repeatable. It lives in `<MM_HOME>/routines/<name>/` on this machine
and **your copy is never committed**: `.mm/` is gitignored, and `mm hygiene check`
refuses a routine's files even under `git add -f`. The one exception is a routine
Middle Manager itself ships, as a template in the repository (see "Shipped
routines" below).

## Noticing: offer once, then respect the answer

Detecting repetition is your judgment. mm gives you only the mechanics.

- **Watch for the same kind of request or check about three times.** It counts
  when the same question shows up in different words, against different dates or
  repositories. One-off investigations don't count.
- **Then offer once,** with a concrete draft. Write the draft `routine.json` (see
  below) and run:

  ```bash
  mm routine suggest --title "Morning PR triage" \
    --why "You asked which pull requests to review first on three mornings this week" \
    --draft draft.json
  ```

  The card says what the user keeps doing, shows the draft's steps and view, and
  offers **Create it** (recommended), **Not now** and **Never for this**.
- **Never nag.** The same title revises the open card rather than adding one.
  "Not now" holds the offer back for 14 days. "Never for this" is a standing
  decision: `mm routine suggest` refuses it from then on, and so should you. Don't
  reword the title to get around it.
- **Create it** scaffolds the routine from your draft. The next step on the card
  tells you where. Then write its real scripts and `SKILL.md` before the first run.

## Building an efficient routine

**Always make routines as efficient as possible.** That is the point of them.

- **Scripts do everything that isn't judgment:** fetching, filtering, diffing,
  formatting, counting. A script is free next to a model call, and it is the same
  every time.
- **Keep incremental state** in `$MM_STATE_DIR` (a watermark, the ids already
  seen, the last result), so a run reads only what is new and nothing is read
  twice.
- **Judgment steps get the smallest possible input** (the script's filtered
  output, not the raw source) **and the cheapest model that can do them.** Set
  `efficiency.model_tier` to that tier and stick to it.
- **Measure every run.** Script steps are timed by mm. For judgment, pass
  `--tokens`, `--cost` and `--model` to `continue` or `finish`.
- **Design the view around the decision the user makes from the output,** not
  around the raw data. If they decide "what do I review first", lead with the
  queue sorted by urgency, not a table of every field.
- **Review the trend.** The Routines page draws each routine's duration (and cost)
  over its last 20 runs. A line in red is getting slower. Make it cheaper: cache,
  narrow the fetch, shrink the judgment input, drop a step.

### The folder

| Path | What it holds |
| --- | --- |
| `routine.json` | The manifest (below). Validated like a map spec: every problem at once, unknown fields refused |
| `SKILL.md` | The goal, what the scripts do, what only the model decides, what a good result looks like |
| `scripts/` | The mechanical steps |
| `state/` | What one run leaves for the next; mm keeps a schedule's paused or active state in `state/mm-schedule.json`, and a shipped routine's origin in `state/mm-template.json` |
| `runs/<run_id>/` | `inputs.json`, each step's `<step>.json`, `logs/<step>.stdout.txt` and `.stderr.txt`, judgment files, `output.json`, `summary.txt` |
| `view.html` (optional) | A fully custom view, shown in a frame that runs no script; `{{ path }}` placeholders are filled with escaped values |

### The manifest

```json
{
  "name": "morning-pr-triage",
  "title": "Morning PR triage",
  "goal": "Which pull requests to review first this morning, and why.",
  "inputs": [{"name": "limit", "type": "integer", "default": 10, "label": "At most"}],
  "steps": [
    {"id": "collect", "type": "script", "run": ["python3", "scripts/collect.py"], "timeout": 60},
    {"id": "triage", "type": "judgment", "prompt": "Give each a priority and one line why.",
     "input": "collect.json", "output": "triage.json"}
  ],
  "outputs": {"summary": "string", "queue": "list", "events": "list"},
  "view": {"sections": [
    {"type": "list", "title": "Review queue", "path": "queue",
     "item": {"title": "title", "meta": "meta", "body": "why", "link": "url", "tone": "priority"},
     "tones": {"now": "risk", "today": "warn", "later": "todo"}},
    {"type": "timeline", "path": "events", "item": {"when": "at", "title": "title", "body": "body"}}
  ]},
  "efficiency": {"expected_seconds": 90, "model_tier": "small"}
}
```

- Input types: `string`, `integer`, `number`, `boolean`, `choice` (with
  `choices`). An input without a default is required.
- A script step's `run` is an interpreter (`python3`, `python`, `sh`, `bash`,
  `node`) followed by a file in the routine folder, or that file alone. It runs
  with no shell, in the routine folder, killed at `timeout` seconds. It gets a
  small fixed environment plus `MM_ROUTINE_DIR`, `MM_RUN_ID`, `MM_RUN_DIR`,
  `MM_STATE_DIR`, `MM_INPUTS`, `MM_INPUT_<NAME>`, `MM_PREV_OUTPUT`,
  `MM_STEP_OUTPUT` (write the step's JSON here), `MM_OUTPUT` (the run's
  `output.json`) and, for a weekly schedule, `MM_PERIOD` (the week the run builds).
  Only a shipped routine's steps also get `MM_HOME` and a `PYTHONPATH` that makes
  `python -m middle_manager` the same Middle Manager on the same home (so its
  step can `mm doc add` or `mm watermark set`); your own routines keep the small
  environment. Tokens and other secrets in your own environment are not passed
  on, so a script never reaches the user's connected tools: reading those is a
  judgment step, in your session. A step that writes `"period": "YYYY-MM-DD"` in
  its output records the week its run built. A run's folder is private: folders
  0700, files 0600, whatever the umask.
- A judgment step's `input` is a file an earlier step wrote (the previous step's
  output by default); `output` is the file you write.
- `outputs` names the top-level fields of `output.json` with their types. The run
  fails if one is missing.
- View sections, each bound to a dotted path in the output: `stats` (`items` of
  label, path, tone, unit), `table` (`columns` of key, label, `tones` from value to
  tone, `link` naming the field with the URL), `list` (`item` fields title, meta,
  body, link, tone), `timeline` (`item` fields when, title, body), `text` (a
  Markdown string), `map` (a connected-map spec, at most one), and `compare` (this
  run against the previous one by `key`, with the `fields` that count as a
  change). Tones: good, active, todo, warn, risk, neutral.

`mm routine new NAME --title T --goal G` scaffolds a folder with a sample script,
a `SKILL.md` template and a default view to start from.

## Running one

- **From the command line:** `mm routine run NAME [--input k=v]`. A routine that
  is all scripts finishes there. At the first judgment step the run waits and the
  command prints exactly what to do: read the routine's `SKILL.md`, read the input
  file, decide, write the output file, then
  `mm routine continue RUN_ID --tokens N --cost USD --model M` (when steps remain)
  or `mm routine finish RUN_ID --output <file> --summary "<one sentence>" --tokens N
  --cost USD --model M` (when the judgment is the last step). The waiting run is
  also on `mm app pending`, so a turn that loses the printout still finds it.
- **From the app:** the Run button on a routine's page runs the scripts. For a
  routine with a judgment step it then raises `app_routine_run`; `mm app pending`
  lists it with the files to read and write and the command that finishes it.
  Finishing the run handles the request.
- **Respect the routine's own `SKILL.md`.** It is the judgment for that routine,
  written when it was built; follow it over your habits. When it is wrong, fix it
  there, not just this once.
- `mm routine list`, `mm routine show NAME`, and `mm routine runs NAME [--json]`
  show what exists and how its runs went. Point the user at
  `http://127.0.0.1:<port>/routines/<name>` for the view and the history.

## Running on a schedule

Routines used to run only when someone started them. Now a routine can also run
on a schedule. Recurring work belongs in a scheduled routine, not in a timer
inside your harness session: the user can't see a private timer, pause it or
look back at what it did. A scheduled routine shows its schedule, its next and
last run and a Pause button in the app, and every scheduled run lands in its
history like any other run.

A timer is never a note; recurring checks are routines or the heartbeat.

**When to give a routine a schedule:** when the user wants something checked on
a cadence ("watch that channel every 10 minutes", "an hourly check-in during the
workday", "every morning before standup"). Leave it unscheduled when it only
makes sense on request. Add to `routine.json`:

```json
"schedule": {
  "every": "10m",
  "between": {"start": "07:00", "end": "22:00", "tz": "America/Los_Angeles"},
  "inputs": {"limit": 5}
}
```

- `every` is an interval: minutes, hours or days (`10m`, `1h`, `1d`), at least
  `1m`.
- `between` (optional) is a daily window on the user's clock, in an IANA
  timezone. Always give the user's own timezone: the harness may run with a TZ
  that isn't theirs, so the process's local time is never used. The start counts
  and the end doesn't. A window like 22:00 to 06:00 runs overnight. `"days":
  ["mon", "tue", "wed", "thu", "fri"]` opens it only on those weekdays. With an
  `every` of whole weeks it runs once a week: each run records the week it built
  (the days from the first listed one; a day after the last listed one, a weekend
  for Monday to Friday, builds the week ahead), and the schedule is due for a
  week only when no run has built it. So a weekly routine missed on Monday runs
  on the first weekday after, and one run by hand on the weekend or early Monday
  is not run again at Monday's opening. Only a shipped routine, which cannot know
  its user's zone, says `"tz": "local"`: this machine's zone.
- Two heartbeats that both find a routine due start it once: a scheduled start
  claims its slot (the week, or the run it comes after) in the same write that
  records the run.
- `inputs` (optional) are the values a scheduled run uses. Every required input
  needs one here.

A routine is **due** when it isn't paused, its window is open, its interval has
passed since the last run started (scheduled or by hand), and no run is running
or waiting on you. A daily (or longer) schedule with a window counts from when the
window opened for its last run, so a late or by-hand run never skips the next
day. A run by hand before today's window opens counts toward yesterday's window,
so the scheduled run still fires today; that is intended, not a double run. A
scheduled run left waiting on you past its next run (at least an hour) is closed
as missed and the schedule starts a fresh one; a run the user started from the
app is never closed that way, only by your judgment or `mm app ack`. To drop a waiting run
yourself, `mm app ack <id> --note "<why>"` on its request closes it as failed.

**The heartbeat pattern.** The heartbeat drives every schedule (`mm watch
--detach`, with `mm watch --follow` armed in your harness so its ticks wake you: the
Monitor tool in Claude Code, never a background shell command, which reports only when
it exits).
When a tick names routines as due (`routines due: …`), run

```bash
mm routine due --start
```

It starts each due routine exactly like `mm routine run`, marks the run as
scheduled, and prints what you must do next for any run that stopped at a
judgment step (the same read, decide, write, `continue` or `finish` as a manual
run). `mm routine due` without `--start` only lists what is due; `--json` is for
machines. Never arm a timer of your own, let alone one per routine. Each call is recorded, so when nothing
has called it lately the app tells the user that schedules aren't running.
Schedules only run while a manager session is open.

**The user pauses from the app.** Each scheduled routine has Pause and Resume
buttons on the Routines page and its own page. `mm routine pause NAME` and
`mm routine resume NAME` do the same. Pausing writes only
`state/mm-schedule.json` in the routine folder and never edits `routine.json`, so
don't write that file from a script. Respect a pause: don't start a paused
routine on its schedule. Run it by hand only when the user asks.

**Describe schedules in plain words.** Tell the user "every 10 minutes, 7am to
10pm Pacific", never `10m` or cron syntax. The app and `mm routine show`,
`list` and `due` already do.

## Routines that watch conversations

Some routines watch a chat channel or a pull request and act on what people say.
How to read the conversation (from a watermark, a channel the user owns by its
history rather than by search, a reply thread by its id, the date-filter and
duplicate-link traps) is the `chat-research` skill; follow it, and keep the
routine's watermark in `$MM_STATE_DIR`. What is particular to a routine:

- **Never treat your own messages as commands.** Anything signed by the manager,
  or posted by the account the routine posts as, is skipped, even when it reads
  like a request. Otherwise the routine acts on its own reply.

**Watching a pull request until it is done.** A routine that looks after an open
pull request:

1. Reads each new review comment and weighs it against the code before changing
   anything: is it right, is it in scope, does the code already do it. A comment
   that is right gets fixed by a worker; one that is wrong gets a plain reply
   that says why.
2. Puts an ambiguous comment on the deck as a card (`mm card add`) rather than
   guessing what the reviewer meant.
3. Keeps the linked ticket's status in step with the pull request (in review,
   merged, verified) until the change is merged and verified.
4. Slows its schedule once the pull request merges (from minutes to hours) while
   it waits for verification, and pauses itself (`mm routine pause NAME`) when
   there is nothing left to watch.

## What the browser can and can't run

The Run button runs only the steps in a manifest already on disk. The request
names a routine and carries input values; values are checked against their
declared types and reach the scripts only as environment variables and
`inputs.json`, never in an argument list or through a shell. One run per routine
at a time. The browser never starts a model: the judgment is always yours.

## Shipped routines

Middle Manager can ship a routine everyone gets. It lives in the repository as a
template, `src/middle_manager/routine_templates/<name>/`, holding only
`routine.json`, `SKILL.md`, an optional `view.html` and `scripts/`: never `state/`
or `runs/` (not even under `scripts/`), no database, and nothing from anyone's
installation.

- **`mm setup` and `mm routine install` copy a template in once,** only when the
  home has no routine of that name and was never offered this one. They say one
  line per shipped routine: *installed*; *skipped* (offered before: installed and
  since removed by the user, left out because the user had their own routine of
  that name, an install that never finished, or a name that already has run
  history here); *left alone* (a routine of that name is there); or *not
  installed* (with why). `--dry-run` prints the same lines and creates nothing,
  not even the home.
- **What was offered is recorded** in `<MM_HOME>/routines/shipped.json`, replaced
  whole under a lock. A removed routine stays removed, and a routine of the
  user's own keeps the shipped one out even after they delete it. Every *skipped*
  line names `mm routine install NAME`, which adds it on purpose; never run that
  without the user asking. A record that cannot be read installs nothing and
  changes nothing, and the lines name the file: repair it, don't delete it. Every
  write is copied into the state database as well, so a deleted record never lets
  a removed routine back in.
- **`mm routine remove NAME`** takes any routine out of the home: its folder moves
  to `<MM_HOME>/removed-routines/NAME-<time>/`, its run history stays, a run
  waiting on you is closed as set aside, and a shipped one stays removed through
  every update. It is checked and done under the routines lock, refuses while a
  run is running its scripts, closes a waiting run only once the folder has
  moved, and calls a link a link (its target is left alone). Nothing is deleted:
  the moved folder is the user's to delete. Run it only when the user asks.
- **The user's copy is theirs.** Nothing is ever overwritten or merged into it, and
  a newer template is never applied by itself: the *left alone* line says when the
  template has changed since it was installed. Edit the copy like any routine.
- **A scheduled template runs unattended, so it never starts silently.** Only in
  a new home (the first `mm setup` in a home with no config, no database and no
  routines folder) is it installed active, and its line says the schedule and when
  it first runs. Everywhere else (`mm setup` again, `--reset`, an update,
  `mm routine install`) it is installed paused. Tell the user, and leave
  `mm routine resume NAME` to them. Every installed line names pause or resume
  and `mm routine remove NAME`; a new home's line also says when the first run
  starts and what the routine does.
- **A shipped routine runs only on a recorded "on".** Every template says
  `"shipped": true` in its `routine.json`, and its copy is active only when its
  `state/mm-schedule.json` says `"paused": false`, which only a new home's
  install and `mm routine resume` write. With nothing readable there it is paused,
  and `mm routine due` says once that its state was lost and names resume. Your
  own routines keep the other meaning (no file is active), and a routine made in
  the home never says `"shipped"`.
- **Nothing in this step ends `mm setup`.** A problem (a folder that can't be
  read, a broken template) is one plain line, and setup carries on. A leftover
  from an install that was cut short is removed with a line.
- **Where a copy came from** is in its `state/mm-template.json` (the template and
  the digest of its files when installed); `mm routine list` shows it.
- **What ships:** `weekly-brief`, the weekly priorities brief. Its judgment is the
  `weekly-brief` skill.

## Your routines are never committed

Your routine copies are local to this installation. Don't copy one into the
repository, a pull request, an issue or a skill, and never turn one into a
template by copying its folder: `mm hygiene check` refuses a `state/` or `runs/`
folder, a database, or any file a template doesn't hold, under the template root,
and a private host name in a template. A shipped routine is written for everyone, in
its own pull request, under the `improve-middle-manager` rules. Describe the
pattern generically if it is worth sharing.
