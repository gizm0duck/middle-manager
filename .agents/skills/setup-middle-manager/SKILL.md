---
name: setup-middle-manager
description: >-
  Shared first-run setup and repair guidance for Middle Manager, visible to both
  Codex and Claude. Use when installing, configuring, diagnosing, or repairing a
  Middle Manager agent home. The deterministic install/version/auth probes live
  in `mm`; this skill owns guidance and judgment, not shell mechanics.
user-invocable: true
---

# setup-middle-manager

Middle Manager separates mechanics from judgment. The `mm` control plane owns the
deterministic install, version, and auth probes. This skill interprets their
output, explains exactly what will change, asks for approval when required, and
hands authentication steps back to the user.

## First run

1. Run `./bin/install`. It verifies Git, uv, Python 3.12+, and warns about Node
   and `gh`. It is idempotent and safe to rerun after a partial failure.
2. Run `mm doctor` (or `mm doctor --json`). Read the harness, requirement, and
   companion-tool sections.
3. If a harness is installed but unauthenticated, hand the exact login step to
   the user: `claude auth login` or `codex login`. Never authenticate on their
   behalf.
4. When at least one harness is authenticated, run `mm setup --non-interactive`
   with the user's choices as flags. Offer only the
   harnesses `mm doctor` reports as usable. When Claude is usable, recommend
   Claude Opus as the manager and Claude Sonnet as the worker default under an
   Opus ceiling; with only Codex, recommend Codex. That is what `mm setup` writes
   when no provider is named, and workers stay on the manager's harness unless
   the user asks to mix. Setup collects the manager profile
   and the hard worker ceiling and writes `.mm/config.toml`. It also asks for the
   code host: `github` (`gh`, the default) or `bitbucket` (Atlassian's `twg bb`).
   Choose Bitbucket only when the user asks for it (`--forge bitbucket`, plus
   `--twg-path` when `twg` is not on `PATH` or in `~/.local/bin`); then `mm doctor`
   shows whether Bitbucket access is ready, and if not, hand the user `twg login`
   and `twg setup bitbucket`. Never handle their tokens.
   Setup also wires the low-context handoff: it adds any `mm hook` entry the
   harness settings lack (merged in, never replacing the user's own hooks). With no
   status line at any level it sets mm's own in `.claude/settings.local.json`. A
   status line the user has is left alone, and the context figure is estimated from
   the transcript; `mm doctor` shows the one line that would record it exactly,
   under "Low-context handoff". Add it with `mm setup --statusline` (it edits the
   user's script and keeps the original as `<script>.mm-backup`) only when the user
   agrees: that script is theirs and serves every project. Without an exact figure,
   setting the window (`mm config context --window-tokens N`) makes the estimate's
   notices exact too. Setup writes these settings only into this checkout (where
   `bin/mm` is), names each file it changes, and refuses when that folder is the
   user's home folder; a file it cannot write is named and left alone.
5. Register work with `mm repo add <url-or-path>`, then confirm with
   `mm repo list` and `mm status`.

## Repair

- Missing requirement: name it, explain what installs it, and ask before running
  anything that changes the system.
- Invalid config: `mm doctor` reports the validation error. Fix that setting with
  the `mm config` command that owns it (`models`, `authority`, `forge`, `claude`,
  `health` or `assessments`); each one loads an invalid file, changes its field and
  saves only a valid result. Re-running `mm setup` keeps an existing config and
  changes only the flags you pass. `mm setup --reset` rebuilds it from defaults
  (the old file is kept as `config.toml.bak`), so reach for it only when no
  field-level fix applies.
- Settings this version doesn't know (left by an older version, or a typo) are
  skipped, not fatal: `mm doctor` names them, and the next `mm config` command
  rewrites the file without them.
- A harness that disappeared or lost auth: `mm doctor` shows it as unavailable.
  Guide re-authentication rather than silently switching providers.

## Boundaries

- Deterministic probes and state changes belong to `mm`, not to shell commands
  you type by hand.
- Do not enable dangerous permission-bypass modes.
- Merge authority stays off unless the user grants it in their own words; then
  record those words with `mm config authority --allow-merge --quote "..."`
  (refused without the quote). Never turn it on from your own judgment or a card
  answer. While it is off, the user merges on the forge and the heartbeat
  records the merge.
