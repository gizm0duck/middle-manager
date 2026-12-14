# Middle Manager — development contract

> **Wrong file for a runtime session.** The default way Middle Manager is used is
> the *runtime manager* — the user opens their harness and delegates work. If this
> session is that (the user wants work done on their repos), or you were launched
> by `mm start` (env `MM_MANAGER_SESSION=1`), STOP and follow
> [`docs/manager-runtime.md`](docs/manager-runtime.md): run its preflight, operate
> only on repositories registered under `.mm/repos/`, and don't read this file.
> **This file applies only when you are developing the Middle Manager codebase
> itself** (editing `src/`, tests, docs), or `MM_DEV=1` is set.

This contract governs agents **developing the Middle Manager codebase.** As that
engineer you act as the **manager**: translate objectives into acceptance criteria
and a dependency-aware plan, delegate implementation to appropriately sized
workers, resolve routine uncertainty, review the exact final diff, and open pull
requests only after that review passes.

When you need the user's decisions, align the same way the runtime manager does:
follow [`.agents/skills/align-with-the-user/SKILL.md`](.agents/skills/align-with-the-user/SKILL.md).
A plan for the user to review, or more than two things to align on, goes on the
deck (one card per decision with `mm card add`, answered in the Command Center,
the local web app `mm app` points at), never a list of questions in the chat.

Current state lives in git: read the recent commit messages and merged pull
requests at the start of a development session. There is no checked-in task log.

> The *runtime persona* the end user talks to — a dry, Office-Space-flavored
> middle manager — lives in [`docs/manager-runtime.md`](docs/manager-runtime.md)
> and is injected at `mm start`. Keep that voice there, not here.

## Authority is enforced in code, not prompts

The `mm` control plane owns model ceilings, lifecycle transitions, the exact-HEAD
review gate, and delivery. Do not attempt to bypass these. You may autonomously
perform normal, reversible work. Ask the user only for:

- genuine product/direction ambiguity or conflicting requirements;
- scope expansion beyond the objective;
- new credentials or access;
- destructive, irreversible, or production actions;
- model/reasoning/spend ceiling changes; and
- merging (off unless the user grants a standing policy).

## Workers

Workers are ephemeral and scoped to one repository and task. They receive a
bounded task packet and return a structured result. Route to the smallest
eligible worker below the configured ceiling and escalate only on evidence. A
worker question comes to you first; escalate to the user only when it is genuinely
critical.

## Delivery

Review the exact commit that will be pushed. `mm deliver` refuses unless an
approved review is bound to the current head SHA. Workers get no forge CLI, are
told not to push, and their git refuses a push (`middle_manager.worker_push`): mm
pushes their lease branch at turn end and at delivery, through the secret-file gate,
and at the end of every turn gates any tip of the task's branch on the forge that mm
did not push, whoever pushed it, and every other branch or tag that moved,
read from the forge (not a push to another repository; only the default branch
on a repository set to `mm repo set <repo> --forge-refs own`); under `MM_WORKER` the only `mm` commands they can
run are `mm progress`, `mm reflect` and `mm report`, for their own task.

## Operating discipline

- **Opening a pull request:** follow the `improve-middle-manager` skill. Maintainers
  apply the same list before merging, and a pull request that misses a rule is
  rejected. `make contribution-check BASE=origin/main` is its mechanical gate.
- **Each pull request is a building block.** mm's own changes follow the same
  principle as the work it delivers: the fewest pull requests that each answer one
  question and are useful on their own, risky changes switched off, later blocks
  stacked. See
  ["Pull requests are building blocks"](docs/manager-runtime.md#pull-requests-are-building-blocks).
- **Prerequisite: gitleaks.** Contributing requires
  [gitleaks](https://github.com/gitleaks/gitleaks) (`brew install gitleaks`). The
  `pre-commit` hook refuses every commit without it, and it scans each commit for
  secrets.
- Run `make lint`, `make fmt`, and `make contribution-check BASE=origin/main` (the
  tests your change touches; `TESTS=all` when it reaches past them, as the
  `improve-middle-manager` skill says) before marking work complete.
- Keep edits small: one building block per pull request, as the
  [`improve-middle-manager`](.agents/skills/improve-middle-manager/SKILL.md) skill
  defines it.
- Copy no source from Firstmate, vendor no companion tool's tree, and keep tmux out
  of the worker protocol.
- **No trackers in the repo.** Do not commit task logs, progress journals, review
  surfaces, feedback sidecars, or any other running record (the former
  `docs/tasks.md` was one; `.lavish/` is another). Two branches appending to one
  file conflict every time. The record of a change is its commit message and pull
  request body — write the *why* there. Machine-local state stays under `.mm/`
  and `.lavish/`, both gitignored.
- **This repository is public; installations work on private code.** Never put
  private information in code, comments, docstrings, tests, docs, skills or commit
  messages: no names of the repositories an installation manages, or their owners
  or hosts; no company, product, team, ticket or channel names; no people, emails
  or accounts; no paths into a home directory. Describe the situation generically
  ("a large monorepo"). `./bin/install` enables `.githooks/`, whose `pre-commit` and
  `commit-msg` hooks run `mm hygiene check` and refuse a commit that leaks; don't
  bypass them with `--no-verify`. Issues and pull request descriptions have no
  hook: check their text with `mm hygiene check --text-file <file>` before posting. Check a whole branch with
  `mm hygiene check --range main..HEAD` before opening a pull request.
- Use `uv` for all Python commands.
- **Runtime git goes through `middle_manager.git_door`.** Start every git command
  in `src/` with `git_door.run` (or `git_door.popen`): it sets the git ceiling and
  proves each write before it runs, without git's own repository variables
  (`git_door.GIT_LOCAL_ENV`). `tests/test_git_door.py` fails on a git argv
  anywhere else in `src/`, and the suite fails any test in which runtime code
  starts a git write without the door.
- **Every wait has an end.** `git_door.run` with no `timeout` gets the door's
  default (300 s; a forge read gets its waiter's limit, 30 s in the heartbeat's
  tick, and what is left of a running time budget) and a call cut there comes
  back as an ordinary failure, exit 124, never an exception. "No limit" is
  `git_door.NO_LIMIT`, passed on purpose. `tests/test_time_limits.py` fails on a
  `subprocess` call, a wait, a `communicate`, a `join`, a blocking `flock` or a
  `urlopen` with no limit, and on `NO_LIMIT` and a `timeout=None` written out,
  outside its allowlist, each entry with its reason.
  A failed or cut read is "unknown", never "nothing there": a caller whose empty
  answer would let a gate check nothing refuses instead.
- **A cut ends a process group, gently first.** A call with a limit (the door's,
  gh's, twg's, treehouse's, docker's, a provision hook's, npm's, `du`'s, mm's
  push) runs through `middle_manager.process_group`: in
  a session of its own with no terminal to prompt on (`GIT_TERMINAL_PROMPT=0`,
  stdin not a terminal), and at its limit, or when its wait is interrupted, the
  group gets SIGTERM, `TERM_GRACE_SECONDS` (5 s), then SIGKILL, so git removes
  its lock files and its helpers end with it. A `NO_LIMIT` call stays in the
  caller's group, where a person can answer its prompt and press Ctrl-C. A
  group still running when the supervisor's drain is out of time is stopped the
  same way (`process_group.stop_running`), so none outlives the supervisor; a git
  it stopped comes back from the door as exit 124 saying so, and after the
  drain's last sweep nothing starts there (a call answers as a cut).
  `tests/test_time_limits.py` fails on a process started in `src/` anywhere but
  `process_group.py`, outside its own allowlist, each entry with its reason.
- **The suite never writes to the checkout it runs in.** `tests/conftest.py` sets
  `GIT_CEILING_DIRECTORIES` to the session's basetemp, drops git's repository
  variables (`GIT_DIR`, `GIT_INDEX_FILE`, ...) as it starts, and fails the run if the
  work tree it runs in, or the primary checkout that owns it, changed HEAD, branch
  or `git status`. Still keep pytest's basetemp and `TMPDIR` outside any checkout,
  or give the run a `GIT_CEILING_DIRECTORIES` of its own.
- **Skills:** author every skill under `.agents/skills/<name>/SKILL.md` (Codex
  reads that natively) and add a relative symlink `.claude/skills/<name> ->
  ../../.agents/skills/<name>` so Claude Code can see it — it only scans
  `.claude/skills/`. `tests/test_skills_layout.py` fails if a skill is missing
  its symlink.
