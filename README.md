# Middle Manager

![Middle Manager](docs/MiddleManager.png)

*Hi. I'm your Middle Manager.* You bring the work; I run it to done. You talk to
me like you'd talk to a direct report who's been here a while and knows where
everything is — plain language, no ceremony — and I turn it into shipped software
across your repositories. You don't operate a fleet of terminals. You delegate to
one person who happens to be very good at delegating.

That's the whole pitch: **make multi-agent development feel like handing work to a
capable engineering org, not babysitting a rack of robots.** You describe the
outcome; I handle the machinery and report back in results, not process. (Yes, I
have a personality — dry, unbothered, quietly certain I'm the most competent thing
in the building, and *deeply* invested in my performance review. But that's in
service of shipping your work, not instead of it.)

## Get started in three steps

```bash
# 1. Clone me and step inside.
git clone https://github.com/gizm0duck/middle-manager.git && cd middle-manager

# 2. Open your coding agent right here.
claude          # or: codex
```

**3. Say "let's get going."**

That's it. I take it from there, in plain conversation:

- **I check the machine.** I install my own Python environment and the pinned
  helper tools. If something only you can do is missing (Git, uv, Node, `gh`, or a
  signed-in Claude Code or Codex), I name that one thing and wait for you.
- **I see what you've got.** I detect which coding agents are installed and signed
  in on this machine and recommend a setup from them. With Claude Code, that's
  **Claude Opus as your manager** and **Claude Sonnet for the workers**: routine
  tasks run on Sonnet, and the heavy ones move up to Opus. Those names always mean
  the newest Opus and Sonnet your Claude Code knows. With only Codex, I run on
  Codex.
- **I ask how you work.** Where your code lives (GitHub or Bitbucket), which
  repositories I should work on, how many workers may run at once, how careful to
  be with spend, and whether I may merge pull requests myself or always hand them
  to you.
- **I set it all up.** I write my configuration, register your repositories, and
  confirm in one line. You never type an install or setup command.

Then you tell me what to build. Already set up? Same three steps: I skip the
onboarding and ask what we're shipping.

## The reporting structure

Three lines, because you're busy and so am I:

- **You → me.** You state intent, like a boss handing off a ticket. That's the
  entire interface. One conversation.
- **Me → the team.** I decompose the work, spin up isolated worktrees, and route
  each bounded task to the *cheapest worker who can actually do it* — escalating to
  a bigger model only when the evidence says so. I don't pay senior rates for
  junior work; your budget is my budget.
- **Me → you.** I answer the routine questions myself, review the exact final diff
  with my own eyes, and come back with a pull request that's already been looked
  at. I only interrupt you for the things that genuinely need a human with
  authority — which, let's be honest, is you.

The fine print for the curious: [`docs/manager-runtime.md`](docs/manager-runtime.md)
is the contract I actually run on (persona and all).

## What I can actually do (no vaporware, I checked)

I'm functional today and still getting better — good, not *finished*. Here's what
works end to end right now:

- **Your harness is the front door.** Open Claude Code or Codex in this repo and
  start talking. No launch step, no setup homework — I bootstrap myself (more on
  that below).
- **Real Claude & Codex workers, on a leash.** Smallest-eligible-worker routing
  with a hard, code-enforced cost ceiling you set. Workers run on the worker
  provider you configured (by default the same harness as the manager); change it
  with `mm config models`.
- **I don't do one thing at a time — and I never make you wait on me.** Workers run
  in parallel in a background daemon, each in its own isolated worktree, across the
  same repo *and* across different repos. Nobody steps on anybody. I check their
  status without freezing: I glance at a live snapshot and hand the conversation
  right back to you. The only thing I ever block on is talking to you.
- **Steering that actually works.** Interrupt and resume, validated live against
  both CLIs ([`docs/provider-capabilities.md`](docs/provider-capabilities.md)).
- **Autonomous completion.** Durable, scoped decisions (answer me once, I remember
  it), automatic question routing, an exact-HEAD review gate, and PR delivery via
  `gh`/`gh-axi`.
- **I don't lose things.** SQLite source of truth, append-only event logs, and
  restart / replay / reconcile recovery. Pull the plug; I pick up where I left off.
- **I fix my own messes.** Drift, a stalled runner, a companion that wandered off — I
  repair it and keep going, and I hunt for cheaper, faster ways to do what you asked
  as I work. What I *won't* do is rewire my own guardrails or loosen a ceiling to
  save a minute; those aren't mine to move, and you'd be right not to trust a manager
  who thought otherwise.
- **I review my own performance.** I collect evidence while I work and periodically
  bring you a short, measurable improvement plan without waiting to be asked. We
  agree on one to three experiments; I remember the decision and check whether the
  next cycle actually got better. If I want to change a model ceiling, config,
  authority, or another structural boundary, it remains a proposal until you approve
  it. Performance reviews. Apparently management applies to management too.
- **I remember what lasts, and I forget what's done.** I keep two kinds of memory
  and tell them apart when you tell me something. A **learning** changes how I work
  from now on, for you, one repository or one workflow (`mm learn`). It comes only
  from your own corrections, quoted and dated, or from a problem I solved with the
  evidence to show for it. A **note** serves one piece of work and retires itself
  when that work is over (`mm note`): "finish what's running, then stop" doesn't
  haunt me next month. I say in one line which one I picked, so you can correct me.
  Once a week I sweep for stale notes and learnings that contradict each other, and
  put them on your desk to settle; nothing is deleted, only archived. Each repo
  also has a reference sheet (`repos/<name>/` with the build/test incantations, key
  paths, and a progress log), and I keep a board of what's delegated and done.
  Learn it once and I've got it; I don't make you re-explain your own codebase every
  session, and my session start stays small. The per-repo files
  double as a back channel — my workers post their plan up front and log progress there,
  so I can review the approach *early*, catch a wrong turn while it's still cheap to fix,
  and nudge them back on course — all without breaking their concentration or bugging you
  for a status update. (Machine-local and gitignored — your business stays yours.)
- **A compaction doesn't make me forget.** When my own context drops to 40%, a hook
  tells me: I take on nothing new, let what's running finish, and write a pickup
  file for this session, which I keep current from then on. When the conversation
  is compacted, I'm handed that file and pick up where I was. If you have no
  status line, setup gives me one that records how much context is left. If you
  have one, I leave it alone and estimate from the transcript (an estimate only
  ever tells me to save early and keep working, unless the window is known); `mm
  setup --statusline` adds one line to your script for an exact figure (backed up
  first; its output doesn't change).
- **Cross-repo aware.** Multi-repo runs are modeled as one run of dependency-linked
  tasks, and I can compute a rollout order (`mm plan rollout`) so shared-contract
  changes ship in a sane sequence.
- **One approval for work in several parts.** When a change needs several pull
  requests, you approve the whole plan once on a single card that shows when each
  part starts and pulls the steps only you can do to the top. Each part is a building
  block that works on its own. I start the next one once the one below passes review,
  and I ask you again if the outline changes.
- **A Command Center for you.** One local web page (`mm app` prints the address,
  `http://127.0.0.1:7717/`) with everything I need from you: every piece of work
  we're on as a workstream, active ones first, each with its tasks, a summary, every
  link I found, and a box to message me without the terminal (I group the work
  myself; you never set them up); the calls waiting on
  you, one card at a time; Slack mentions waiting on your reply, with a draft I
  write when you ask and send only when you click Send; maps of how many pieces
  connect, to explore and comment on piece by piece; routines, the things you ask
  for again and again made repeatable, each with a view of its latest run, a Run
  button and every past run (the first ships with me: a weekly brief each Monday
  that sets your priorities for the week and says where every item came from and
  why it is there); my proposals to comment
  on, section by section, and briefs to read as one page, commenting on any part you
  click; and the history of every run, task and decision. Answer
  there and I pick it up on my next check. You don't have to tell me in the chat.
  Click through the cards in any order: each answer stays a draft in your browser,
  shared by every tab, until you submit the finished ones (after a quick review of
  what will be sent) or send one card on its own.
  The Answered tab beside the deck shows every answer you gave, your note, and
  whether I've seen it yet or handled it, with what I did.
  An open page tells you when something new arrives since you loaded it (a banner,
  badges that update and a count in the tab title, with optional desktop
  notifications) and never reloads under you.
- **Pinned, verified companions.** treehouse (worktrees), gh-axi (delivery), and
  lavish-axi (a fallback review surface for where the Command Center can't run),
  downloaded, checksum-verified, and pinned during setup.

Want the milestone-by-milestone paper trail and the stuff I'm still building? It's
in the commit history and merged pull requests. I keep my own notes; occupational
hazard.

## Before I can start (the stuff I can't expense)

A few things have to exist on the machine — I'll install what I can, but I can't
conjure these:

- **macOS or Linux.** (Windows is out of scope for v1. Take it up with HR.)
- **Python 3.12+**, **Git**, and **[uv](https://docs.astral.sh/uv/)**.
- **Node 22+** and the official **`gh` CLI** — for companions and PR delivery.
- **Git that never asks for a password.** My git never prompts for a password or
  passphrase, so `mm repo sync` and `mm deliver` fail at once against a forge that
  would ask. Use a credential helper or an ssh agent. Only the first clone
  (`mm repo add`) can prompt.
- **A signed-in Claude Code and/or Codex CLI.** I never log you in — sign into your
  harness first (`claude`, or `codex`). One is enough; two lets you use one as the
  manager and cap workers at the other. If something's missing, that's the one
  thing I'll flag on day one.

## After onboarding

Once I'm set up ([three steps](#get-started-in-three-steps)), you delegate and I
disappear into the work: I register the repo,
dispatch the smallest capable worker, answer the routine questions from memory,
review the exact diff, and hand you a reviewed-at-head pull request — surfacing
only the calls that actually need you.

### Your first day (what it feels like)

```text
you    ▸ claude
mgr    ◂ Morning, boss. Everything's green and I'm ready. What are we shipping?
you    ▸ add a /healthz endpoint to github.com/me/my-service and open a PR
mgr    ◂ Consider it handled. Registering the repo and putting someone on it.
mgr    ◂ Shipped — PR's up. Reviewed the diff myself: returns 200, JSON body, no
         auth. Want a smoke test while I'm in there? Happy to overdeliver.
```

You never see the worktrees, the supervisor, the model routing, or a single `mm`
command — unless you ask, in which case I'll drop the act and show you everything.

> **Prefer to badge in the front door yourself?** `./bin/mm start` does the exact
> same thing, more directly — works from any directory, and lets you force a
> provider: `./bin/mm start --provider claude "add a health endpoint"`. Totally
> optional. Opening your harness is enough.

### What I'm running back there (only if you *want* to see the paperwork)

You don't type these — I do — but the control plane is an honest CLI, so nothing is
hidden. Peek behind the curtain anytime:

```bash
mm doctor                              # harnesses, capability-matrix drift, schema, unusable worktree slots
mm status --needs-me                   # every task and plan review waiting on you, oldest first
mm context show                        # how much of my context is left, and my pickup file
mm setup --non-interactive --manager-provider claude --worker-provider codex
mm config assessments --completed-runs 5 --max-days 14 --cooldown-days 7
mm config claude --reset                # restore the documented worker tool profile
mm config claude --permission-mode auto # when a managed policy ignores the worker tool allowlist
mm tools install                       # download/verify pinned companions (setup does this)
mm tools status                        # treehouse / lavish-axi / gh-axi availability
mm repo add https://github.com/you/your-repo
mm repo sync your-repo                 # catch up to the remote; says how far behind it was
mm repo rules your-repo                # the repo's own rule files, and which changed since you read them
mm supervisor start                    # per-task runners, durable state (detached)
mm worktree list                       # every leased slot: task, state, size
mm worktree prune --dry-run            # what finished work is still holding disk
mm dispatch --repo your-repo --title "add health endpoint" --provider claude
mm dispatch ... --accept-preflight gate --reason "target lands in the parent PR"   # wave one trust check through, on the record
mm wait <run_id> --timeout 0           # drain events without blocking (a blocking wait is for scripts)
mm answer <task_id> --answer "use /v2/health" --scope run   # recorded + reused
mm decision list                       # inspect / invalidate / forget my memory
mm report <task_id> --file report.md   # worker's final report: five headings, seven risk ratings
mm review show <task_id> && mm review approve <task_id> [--risk "undo=medium: needs a step"]
mm deliver <task_id>                   # refused unless approved and reported at current head
mm deliver <task_id> --merged <sha>    # PR merged on GitHub by hand: record it, push nothing
mm task close <task_id> --reason "superseded"   # end it, free the worktree slot
mm task set-status <task_id> in_progress --note "status was stale"
mm lease release <task_id>             # hand a stuck worktree slot back
mm app                                 # open the Command Center, no sign-in (the supervisor runs it)
mm app serve                           # or run it in the foreground
mm app pending                         # what you did in the browser that I still owe you
mm app ack <id> --note "…"             # done with one of those, and what I did
mm app reply <id> --text "…"           # my answer to a message you sent from the app
mm workstream sync --file ws.json      # how I keep the Workstreams page current
mm workstream list                     # every workstream, active first, and unfiled work
mm app demo --serve                    # a throwaway home full of sample state, to look around
mm card add --key K --title "Cap saved searches?" --option "a|A" --option "b|B" --recommend a
mm deck list                           # every call waiting on you, one card each (merges too)
mm deck answer K --answer a            # recorded as a durable decision (the app does this for you)
mm doc add --key K --title T --file proposal.md   # a write-up for you to comment on
mm doc comments K --unread             # your new comments
mm doc resolve K <comment id> --note "Done."      # my reply, shown under your comment
mm doc export K [--with-comments] [--no-maps]   # one standalone HTML file to share outside the app
mm map add --file map.json             # many connected pieces, drawn as a map you can explore
mm map comments K --unread             # your new comments on pieces of a map
mm map resolve K <comment id> --note "Done."      # my reply, shown under your comment
mm map export K                        # the map on its own, as a read-only HTML file
mm routine suggest --title T --why W --draft draft.json  # offer to make a recurring ask a routine
mm routine run NAME                    # run a routine's scripts; I do any judgment step after
mm routine finish <run> --output out.json --summary "..."  # close a run after its judgment step
mm routine runs NAME                   # every run, with its time, cost and summary
mm routine remove NAME                 # take a routine out; a shipped one stays out
mm inbox sync --file mentions.json     # Slack mentions waiting on your reply (I fetch, mm stores)
mm inbox status --state needs_auth     # whether I could reach Slack
mm inbox pending                       # drafts and sends you asked for
mm inbox draft <id> --file draft.txt   # the draft you asked for
mm inbox sent <id> --ts <slack ts>     # the reply you approved went out
mm artifact <run_id> --title "Design review" --sections '[...]'   # Lavish fallback only
mm plan add --key K --title T --file plan.json   # several PRs, approved once on one card
mm plan show K                         # each part's state and what it waits for
mm plan rollout <run_id>               # cross-repo rollout order (`mm plan <run_id>` works too)
mm usage <run_id>                      # model token accounting (I watch the bill)
mm assessment status                  # cadence and current performance-review cycle
```

### The Command Center as a Mac app (optional)

Rather have me in my own window than a browser tab? `desktop/` is a small Electron
app for macOS that opens the same Command Center, with a native menu, Command-1 to
Command-9 for the sections, Command-[ and Command-] for back and forward, and the
window remembered where you left it. Nothing else needs it: the Python install, the
tests and the contribution check never touch Node.

```bash
cd desktop
npm install
npm start          # run it from this checkout
npm run package    # build an unsigned Middle Manager.app under desktop/dist/
npm test           # its own tests (plain Node)
npm run icons      # redraw the app icon (macOS) from scripts/icon-svg.js
```

Its icon is the Command Center's favicon on the macOS app-icon grid: the same two Ms
and colors, on an 824-pixel rounded square with continuous corners and a soft shadow,
centred on a 1024 canvas. `npm run icons` draws it with Electron's own renderer and
packs it with `iconutil`, writing `icons/icon.svg`, `icons/icon.png` (the 1024 master,
which `npm start` puts in the Dock) and `icons/icon.icns` (which the packaged app
carries). If the favicon in `command_center/web.py` changes, change
`scripts/icon-svg.js` to match and run it again; `npm test` fails until they agree.

On launch it finds `mm` in this order: `$MM_BIN`; `mmPath` in its settings file
(`~/Library/Application Support/Middle Manager/settings.json`, which Help > Open the
Settings File shows you); the `bin/mm` of the checkout the app sits in; then `mm` on
your login shell's PATH. `MM_HOME` comes from the app's environment, then `mmHome` in
that settings file, then your login shell, else mm's own default. If the Command
Center is already up (the supervisor runs it), the app uses it. Otherwise it starts
`mm app serve` itself and stops it when you quit. It never starts or stops the
supervisor. It loads the plain address: there is no sign-in step. While it starts,
the window animates the two Ms and says which step it is on (finding `mm`, looking
for the Command Center, starting it); with Reduce Motion on, the mark holds still. If
any step fails, the animation stops, the window shows what went wrong, and an alert on it
tells you what to run, with Try Again; when it can't find `mm`, Locate mm lets you pick
your checkout's `bin/mm` and remembers it.

The app opens `middle-manager://` links. Wherever `mm` hands you a page (`mm doc add`,
`mm card add`, `mm map add`, a routine), it prints the browser URL on its
`show the user:` line and the app's link on the next, `in the desktop app:`; `mm status`
names it beside the Command Center's URL. `middle-manager://documents/brief` opens
`/documents/brief`, with any query and `#` part kept, in the app's window and brings it
forward, starting the app if it is not running. A link only ever opens a page on the
Command Center's own local address; one that tries to name another host is refused.
The packaged app declares the scheme in its Info.plist (`npm run package`) and
registers it when it starts. Run from the checkout, `npm start` registers it only on
Windows; on macOS and Linux it leaves the registration alone, because Electron there
would make the bare Electron the opener of every link. For links you click, use the
packaged app.

The package is unsigned, so the first time you open it, Control-click it and choose
Open. To sign and notarize it later, add `--osx-sign` and `--osx-notarize` (with
your Developer ID and an app-specific password or API key) to the `package` script.
See `@electron/packager`'s documentation for the options.

## Where I keep everything

All my working state lives under `.mm/` (gitignored — it's my desk, not the repo):

- `config.toml` — manager profile, worker defaults and ceiling, active-worker limit,
  cost posture, authority,
  self-assessment cadence, and the tool profile Claude workers launch with
  (`claude.allowed_tools`; `MM_CLAUDE_ALLOWED_TOOLS` overrides it for a session).
- `state.db` — SQLite source of truth (repos, runs, tasks, decisions, sessions,
  events, usage, reviews, and self-assessment cycles).
- `repos/` — read-only base clones. The only repositories that exist to me.
- `runs/` — per-run plans, task packets, results, and append-only event logs.
- `review-surfaces/` (optional) — your installation's look for the plans and
  decisions I put in front of you. Without it they use the house design; a
  `style.css` here is laid over the house stylesheet, and a `surface.html` replaces
  the house layout.
- `routines/` — the routines I built for the work you ask for again and again:
  each one's manifest, scripts, skill, state and every run. Local to this machine
  and never committed (`mm hygiene check` refuses them even under `git add -f`).
  Routines Middle Manager ships are templates in `src/middle_manager/routine_templates/`;
  `mm setup`, and `./bin/install` when it updates a home in use, copy each one in
  once (a scheduled one paused on an update), never over one you have and never
  back after you remove it (`shipped.json` remembers what was offered; `mm routine
  install NAME` adds one on purpose). The first is `weekly-brief`: each Monday, one page
  with your priorities and focus areas for the week, built from your work and the
  sources you connect, every item with its source and why it is there. I do its
  two judgment steps in my own session with no ceiling on their time or tokens;
  each run's folder (kept, private to you) holds what it collected. A shipped
  routine runs only while its state says it is on: lose that and it stays
  paused until you resume it.
- `memory/`: human-readable files beside the state, namely the generated work board
  (`tasks.md`), the latest handoff snapshot (`handoff.md`), the curated history of
  performance reviews (`improvements.md`), and the per-repo shared worker workspace
  (`repos/<name>/notes.md`, and `tasks.md` for the repo's durable follow-ups; live
  progress is `mm progress`, in state). Learnings and notes themselves live in the
  state database (`mm learn`, `mm note`); older `preferences.md` and
  `relationships.md` files are kept until `mm memory triage` sorts them.
- `tools/`, `worktree-pools/`, `run/` — companions, task worktrees, and supervisor
  sockets.
- `probes/` — raw provider-probe evidence.

## Who does what — me vs. the workers

You pick a manager profile (me), a deterministic worker default, and a hard worker
ceiling — provider, top model, and top reasoning. Omitted task choices use the
worker default; they never inherit the signed-in account's CLI defaults. Explicit
lower-cost task profiles are allowed below the ceiling. Without one, a task gets
the worker default, except a contract-heavy brief (a migration, new routes, a state
machine, or more than five scope items), which is routed to the ceiling. Nothing is
ever routed above the ceiling: an explicit choice above it is refused.

For the small Codex team profile — a future manager session on Astra/xhigh, workers
defaulting to Sol/high, a Sol/xhigh hard ceiling, and two active workers (a new installation
allows four) — configure:

```sh
mm config models \
  --manager-provider codex --manager-model gpt-6-astra --manager-reasoning xhigh \
  --worker-provider codex \
  --worker-default-model gpt-5.6-sol --worker-default-reasoning high \
  --worker-max-model gpt-5.6-sol --worker-max-reasoning xhigh \
  --worker-max-concurrent 2
```

Changing the manager profile affects the next manager launch; it cannot change the
model of an already-running chat. A task may explicitly request `gpt-5.6-terra` or
`gpt-5.6-luna` (and an allowed reasoning effort) for supporting work. The recognized
Codex safety order is Luna < Terra < Sol < Astra; an unknown custom name is accepted
only when it exactly matches the configured ceiling.

`worker.max_concurrent` is a basic admission cap for normal operation under one
manager-owned supervisor; it counts active provider executions, not completed
worktrees awaiting review. The manager should serialize dispatch and resume calls,
never issue a duplicate resume for a live task, and keep one writer per shared module.
If a launch failure leaves stale runner state, check worker health and reconcile it
before retrying. An automatic continuation refused at launch (a capacity race, or a
gate: no tools, low disk, a full pool) stays queued, is said once, and is retried when
a slot frees, on `mm reconcile` and every minute; you may also resume it by hand.

One supervisor per `.mm` home is enforced by an exclusive lock; a second one refuses
and changes nothing. There is no distributed scheduler. The cap is an operational
guardrail, not a hard dollar budget or a distributed-concurrency guarantee.

Codex workers receive their concrete model and `model_reasoning_effort` on both start
and resume. The Claude adapter forwards the task's reasoning as `--effort` on both start
and resume.

## What I won't do without checking with you first

I handle the normal, reversible work on my own authority: inspecting,
decomposing, worktrees, delegating, testing, bounded retries, commits, and opening
an already-reviewed PR. I come to you — the boss — only for the things that
warrant it:

- genuine product or direction calls, and conflicting requirements;
- scope creep beyond what you asked for;
- new credentials or access;
- destructive, irreversible, or production actions;
- changes to the model / reasoning / spend ceilings; and
- **merging** — which stays off unless you hand me a standing policy. I'll open the
  PR and review it; I won't pull the trigger on `main` without you saying so.

## Working on me, not with me

Building Middle Manager itself (rather than using it) follows the development
contract in [`AGENTS.md`](AGENTS.md). A harness opened here defaults to *runtime
manager* mode — that's me, on the job — so if you're hacking on the framework, edit
`src/`/tests/docs as usual or set `MM_DEV=1` to switch into development mode
explicitly.

```bash
make test        # hermetic tests in parallel, then the serial ones (no provider spawning)
make test-fast   # the same without integration tests (no real supervisor, worker or timeout)
make test-timing # per-test times and per-file totals, for before-and-after
make coverage    # line and branch coverage per module against tests/coverage-baseline.json
make coverage-ratchet # the committed baseline against the merge base's; lowering it needs tests/coverage-lowered.txt
make lint        # ruff check
make fmt         # ruff format
make test-live   # opt-in: spawn real Claude/Codex probes
make probe       # re-run the provider capability matrix
```

### Before you contribute

Contributing needs [gitleaks](https://github.com/gitleaks/gitleaks), the secret
scanner: install it with `brew install gitleaks` (or see its install guide). The
commit hooks refuse every commit while it's missing.

`./bin/install` points git at `.githooks/` (so does `make hooks`). On every commit:

- `pre-commit` runs gitleaks over the staged changes and refuses a commit that adds
  a secret, naming the file, line and rule. A false positive belongs in
  `.gitleaks.toml`, with a comment saying why it is safe.
- `pre-commit` and `commit-msg` run `mm hygiene check`. Middle Manager is public,
  and the repositories you manage with it usually aren't, so a commit that names
  one of them, its owner or host, a person, an email, or a path into your home
  directory is refused. Describe the situation instead ("a large monorepo"). Add
  your own private terms (a company name, a ticket prefix) to
  `.mm/hygiene/private-terms.txt`, one per line. That file never leaves your machine.

Don't skip the hooks with `git commit --no-verify`. Fix what they found instead.

Before opening a pull request, run `make contribution-check BASE=origin/main` and
follow the [`improve-middle-manager`](.agents/skills/improve-middle-manager/SKILL.md)
skill. Maintainers check every pull request against that same list before merging,
and one that misses a rule is sent back.

---

*Anyway. That's me. Clone the repo, open your harness, and tell me what you need.
I've got a review coming up, and honestly? I'd love to make you look good.*
