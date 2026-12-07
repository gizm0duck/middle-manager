"""Provider-specific command rules, prepended to a fresh worker's prompt.

A Claude worker runs under an explicit tool allowlist, and the allowlist matches
*one plain command per call*. Compound shell — pipes, ``&&``, ``;``, an inline
env assignment, a redirection — does not match any pattern and is denied; ``cd``
has to be its own call; and there is no ``gh``, so the worker cannot open a pull
request even if it wanted to.

Every brief was carrying a hand-written "Worker command rules (Claude provider)"
section to say all of that. Hand-copied rules drift and get forgotten, and a
worker that hits a denial with nowhere to record it either retries blindly or
goes quiet. So the rules live here, in one place, and the runtime prepends them
at dispatch. Codex workers run in their own sandbox with a real shell and get
none of the shell rules, but every provider gets the one rule that is not about
the shell: do not push (:data:`PUSH_RULE`).
"""

from __future__ import annotations

HEADING = "Command rules for this environment"

#: The timeout a worker gives its verification suite. Claude Code's Bash tool caps a
#: command at 10 minutes unless ``BASH_MAX_TIMEOUT_MS`` raises it, so the Claude
#: adapter launches workers with this as that cap (see ``ClaudeAdapter.child_env``).
#: Before that, the rule asked for 20 minutes and the tool quietly cut the suite at 10.
GATE_TIMEOUT_MS = 1_200_000

#: The heading of the block a provider without shell rules gets.
PUSH_HEADING = "Pushing"

#: Every provider's worker reads this: a worker's own push goes around the
#: secret-file gate (:mod:`middle_manager.file_gate`), so every push is mm's.
PUSH_RULE = (
    "- **Do not push.** Commit your work on `{branch}` and file your report; mm checks\n"
    "  the branch and pushes it for you when your turn ends and again at delivery."
)

_CLAUDE_RULES = """\
## Command rules for this environment

Your shell runs under an allowlist that matches **one plain command per call**.
These are not style preferences — anything else is denied before it runs.

- One command per call. No pipes (`|`), no `&&`, no `;`, no command substitution.
  If you need the output of one command in another, run them separately and read
  the output yourself.
- No inline environment assignments (`FOO=1 cmd`). Export is not available
  either; if a command needs an environment variable, say so in your report
  instead of working around it.
- No redirection (`>`, `>>`, `<`, `2>&1`). To write a file, use the file-writing
  tool, not a shell redirect.
- `cd` is its own call. Never prefix another command with it.
- Run the authoritative verification suite **in the foreground**, with a timeout of
  {timeout_ms} ms ({timeout_minutes} minutes) — never as a background task. A backgrounded
  command is killed when your turn ends, so a suite you left running in the
  background never finished and its result is worthless.
{push_rule}
- **Do not try to open a pull request.** You have no `gh`, and your git refuses a
  push. Commit and stop; the manager opens the PR from your branch.
- Your `--phase plan` note ends with **Claims:** — each load-bearing fact the plan
  rests on, with its source (`path:line`, or the command you ran and its result).
  The manager checks every one before approving. A question asking the manager to
  rule must state the evidence for its premise the same way.

If a command is denied, do not retry it in a different shape and do not silently
skip the work it was for. Record it verbatim in your final report under a
heading:

## Flagged, not done

- `<the exact command that was denied>` — what it was for, and what it means for
  the task.
"""


def command_rules(provider: str, branch: str | None = None, environment: str | None = None) -> str:
    """The command-rules block for ``provider``, or "" when it needs none.

    Single source of truth: the dispatch path, the docs, and the tests all read
    this. ``branch`` names the lease branch the worker commits on; without one it
    is told to use its own branch, which it can read from git. Workers never push:
    every push of a task's branch is mm's, so it passes the secret-file gate
    (:mod:`middle_manager.file_gate`).

    ``environment`` is the per-repository environment block dispatch rendered
    (:mod:`middle_manager.environment`): the evidence directory, the local gate,
    the private database stack, the push-hook policy. It is appended after the
    command rules for a Claude worker. A Codex worker's sandbox has a real shell
    and needs no command rules, so it gets the push rule alone, then the same
    environment block — the environment facts are the repository's, not the
    provider's.
    """
    block = (environment or "").strip()
    push_rule = PUSH_RULE.format(branch=branch or "<your task branch>")
    if provider != "claude":
        lead = f"## {PUSH_HEADING}\n\n{push_rule}\n"
        return f"{lead}\n{block}\n" if block else lead
    rules = _CLAUDE_RULES.format(
        branch=branch or "<your task branch>",
        push_rule=push_rule,
        timeout_ms=GATE_TIMEOUT_MS,
        timeout_minutes=GATE_TIMEOUT_MS // 60_000,
    )
    return f"{rules}\n{block}\n" if block else rules
