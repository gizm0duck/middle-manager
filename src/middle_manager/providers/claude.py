"""Claude Code worker adapter (`claude -p`, stream-json).

Interrupt steering is only offered when the committed capability matrix proves it
for the installed version (see providers/capability.py); otherwise the base class
falls back to checkpoint-at-completion steering via resume.
"""

from __future__ import annotations

import json
import os

from middle_manager.config import ConfigError, default_claude_allowed_tools, load_config
from middle_manager.providers.base import (
    ProviderAdapter,
    ProviderEvent,
    TaskSpec,
    UsageInfo,
    WorkerResult,
)
from middle_manager.providers.capability import (
    allows_interrupt_steer,
    capabilities_for,
    interrupt_steer_allowed,
)
from middle_manager.providers.command_rules import GATE_TIMEOUT_MS, command_rules

ALLOWED_TOOLS_ENV = "MM_CLAUDE_ALLOWED_TOOLS"


def effective_allowed_tools() -> tuple[list[str], str]:
    """The tool patterns a Claude worker will be launched with, and where they came from.

    ``MM_CLAUDE_ALLOWED_TOOLS`` (a comma-separated list) wins when it is set — the
    escape hatch for a one-off session — otherwise the persisted
    ``claude.allowed_tools`` config setting decides. Without a config file yet, the
    documented default profile applies: a worker with no shell is never the answer.

    An empty result is a real answer, not a fallback: a deliberately emptied env var
    or config list means "no tools", and dispatch refuses rather than quietly
    launching a worker that cannot run a command.
    """
    raw = os.environ.get(ALLOWED_TOOLS_ENV)
    if raw is not None:
        return [part.strip() for part in raw.split(",") if part.strip()], ALLOWED_TOOLS_ENV
    try:
        return list(load_config().claude.allowed_tools), "config claude.allowed_tools"
    except ConfigError:
        return list(default_claude_allowed_tools()), "built-in default profile"


def worker_permission_mode() -> str:
    """The `--permission-mode` Claude workers launch with (`claude.permission_mode`).

    Without a readable config the answer is the default, acceptEdits: a different
    mode is something a user chose, never something a broken config file implies.
    """
    try:
        return load_config().claude.permission_mode
    except ConfigError:
        return "acceptEdits"


#: Added to the command rules for an auto-mode worker. Auto mode is the answer to a
#: managed policy that ignores the allowlist, and such a policy can also keep Claude
#: Code's sandbox on whatever mm asks. The sandbox then blocks what a worker's job
#: needs (the SSH agent for a fetch, writes to the base clone's shared git objects
#: and to MM_HOME). A command it blocked is rerun once outside it, and the auto-mode
#: reviewer approves or refuses that run like any other. A worker never pushes: its
#: git refuses a push inside the sandbox or out of it (``worker_push``).
AUTO_MODE_RULES = """\
## Sandbox and approvals (auto mode)

An auto-mode reviewer approves or refuses each command you run. Claude Code's
sandbox may also be on. It blocks network credentials such as the SSH agent, writes
outside your worktree (the base clone's git objects, `MM_HOME`) and some system
calls. When a command fails because the sandbox blocked it, rerun that same command
once with `dangerouslyDisableSandbox: true`, and the reviewer judges that run too.
Typical signs are "Operation not permitted" and "Permission denied (publickey)".
Never disable the sandbox for a command that has not failed in it. If the reviewer
refuses the rerun, record it under "Flagged, not done" as for any denied command.
"""


class ClaudeAdapter(ProviderAdapter):
    name = "claude"

    def child_env(self) -> dict[str, str]:
        """The worker's environment, with Bash allowed to run as long as the rules say.

        Claude Code caps a Bash command at 10 minutes unless ``BASH_MAX_TIMEOUT_MS``
        raises it. The command rules tell a worker to run its suite with a
        ``GATE_TIMEOUT_MS`` timeout. A user's own higher cap is kept.
        """
        env = dict(os.environ)
        try:
            current = int(env.get("BASH_MAX_TIMEOUT_MS", "0"))
        except ValueError:
            current = 0
        env["BASH_MAX_TIMEOUT_MS"] = str(max(current, GATE_TIMEOUT_MS))
        return env

    def probe(self) -> dict:
        return capabilities_for("claude")

    def worker_prompt(self, spec: TaskSpec) -> str:
        """The command rules come first, then the memory preamble and the brief.

        Briefs used to repeat these rules by hand. They are the environment's
        rules, not the task's, so the runtime states them — once, identically,
        every time.
        """
        rules = command_rules(self.name, spec.branch, environment=spec.environment)
        if worker_permission_mode() == "auto":
            rules = f"{rules}\n{AUTO_MODE_RULES}"
        return f"{rules}\n---\n\n{super().worker_prompt(spec)}"

    def _common(self, argv: list[str], spec: TaskSpec) -> list[str]:
        if spec.model:
            argv += ["--model", spec.model]
        if spec.reasoning:
            argv += ["--effort", spec.reasoning]
        # acceptEdits auto-accepts file edits without a full permission bypass; auto
        # hands each command to Claude Code's auto-mode reviewer. Never a bypass mode.
        argv += ["--permission-mode", worker_permission_mode()]
        allowed, _source = effective_allowed_tools()
        if allowed:
            argv += ["--allowedTools", ",".join(allowed)]
        return argv

    def start(self, spec: TaskSpec) -> list[str]:
        argv = [
            "claude",
            "-p",
            self.worker_prompt(spec),
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        return self._common(argv, spec)

    def resume(self, spec: TaskSpec) -> list[str]:
        prompt = spec.steer_message or spec.instructions or "Continue the task."
        argv = [
            "claude",
            "-p",
            "--resume",
            spec.resume_session_id or "",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        return self._common(argv, spec)

    def supports_interrupt_steer(self, *, check_version: bool = True) -> bool:
        # Checked against the installed CLI: a record probed on another version
        # falls back to checkpoint steering, as docs/provider-capabilities.md says.
        # ``check_version=False`` asks only what the record proves, for the
        # manager's explicit override (`mm steer --interrupt --reason`).
        if not check_version:
            return allows_interrupt_steer("claude")
        return interrupt_steer_allowed("claude")

    def reconcile(self, spec: TaskSpec) -> dict:
        caps = capabilities_for("claude")
        return {
            "provider": "claude",
            "resume_session_id": spec.resume_session_id,
            "resumable": caps["resume_after_sigkill"],
            "note": "resume by session id from the leased worktree",
        }

    def parse_event(self, line: str) -> ProviderEvent | None:
        line = line.strip()
        if not line.startswith("{"):
            return None
        try:
            obj = json.loads(line)
        except ValueError:
            return None
        return ProviderEvent(
            kind=obj.get("type", "progress"),
            raw=obj,
            session_id=_find(obj, "session_id"),
            text=obj.get("result") if obj.get("type") == "result" else None,
        )

    def parse_usage(self, events: list[ProviderEvent]) -> UsageInfo | None:
        for ev in reversed(events):
            usage = _find_dict(ev.raw, "usage")
            if usage:
                return UsageInfo(
                    provider="claude",
                    input_tokens=int(usage.get("input_tokens", 0)),
                    output_tokens=int(usage.get("output_tokens", 0)),
                )
        return None

    def result(self, events: list[ProviderEvent], exit_code: int | None) -> WorkerResult:
        session_id = None
        result_ev = None
        for ev in events:
            if ev.session_id:
                session_id = ev.session_id
            if ev.raw.get("type") == "result":
                result_ev = ev
        usage = self.parse_usage(events)
        # Fail-closed: no result event or a nonzero exit is not a success.
        if result_ev is None:
            return WorkerResult(
                status="failed",
                summary=f"no result event (exit={exit_code})",
                session_id=session_id,
                usage=usage,
            )
        raw = result_ev.raw
        if raw.get("is_error") or raw.get("subtype") not in (None, "success"):
            return WorkerResult(
                status="failed",
                summary=str(raw.get("result", "claude reported an error"))[:500],
                session_id=session_id,
                usage=usage,
            )
        return WorkerResult(
            status="completed",
            summary=str(raw.get("result", ""))[:500],
            session_id=session_id,
            usage=usage,
        )


def _find(obj: object, key: str) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, str) and v:
                return v
            found = _find(v, key)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find(item, key)
            if found:
                return found
    return None


def _find_dict(obj: object, key: str) -> dict | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, dict):
                return v
            found = _find_dict(v, key)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_dict(item, key)
            if found:
                return found
    return None
