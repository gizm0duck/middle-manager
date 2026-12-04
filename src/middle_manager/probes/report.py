"""Render probe results into the human-readable capability matrix."""

from __future__ import annotations

from middle_manager.probes.capability import CAPABILITY_FIELDS, CapabilityRecord

_FLAG_DOC = {
    "session_id_in_stream": "Durable session/thread id emitted in the event stream",
    "usage_in_stream": "Token/usage accounting in the event stream",
    "resume_after_clean_exit": "Resume by id after a clean completion",
    "session_survives_process_exit": "Session transcript persists after exit",
    "resume_after_sigint_model_turn": "Resume after SIGINT during a model turn",
    "resume_after_sigint_tool": "Resume after SIGINT during a long tool command",
    "resume_after_sigkill": "Resume after the process group was SIGKILLed",
    "worktree_resume": "Resume by id from a linked git worktree",
    "duplicate_resume_ok": "Resuming the same id twice both succeed",
    "mid_process_steer": "Accepts a follow-up into the same running process",
    "requires_resume_prompt": "Resume requires a prompt (no promptless follow)",
    "orphan_tool_process": "A tool child survives a process-group SIGINT",
}


#: How drift is handled at runtime. Rendered here so a published matrix keeps it.
DRIFT_PARAGRAPH = (
    "A record applies only to the CLI version it was probed on. When a steer is asked"
    " for, the adapter reads the installed CLI's version (`claude --version`, `codex "
    "--version`; one process keeps the answer for five minutes). If it differs from "
    "the record, or can't be read, the record is "
    "treated as unproven and the steer waits for the turn to end; `mm steer` says so "
    "and why. `mm doctor`, `mm health`, the heartbeat and the session-start context "
    "name the drift with the one "
    'remedy, a local re-probe: `make probe ARGS="--provider <name>"`. A running '
    "supervisor reads the new record on its next steer, with no restart. To interrupt"
    ' anyway, the manager runs `mm steer <id> --interrupt --reason "..."`, which is '
    "recorded and works only when the record proves interrupt steering."
)

#: What is and isn't known about the Codex sandbox on resume.
CODEX_SANDBOX_PARAGRAPH = (
    "**Codex sandbox.** A Codex worker starts with `codex exec -C <worktree> -s "
    "workspace-write`. `codex exec resume` accepts neither `-C` nor `-s` (checked on "
    "codex-cli 0.167.0), so resume keeps the same sandbox through the config override"
    ' `-c sandbox_mode="workspace-write"`, and the runner starts the resumed process '
    "in the worktree. It is **unverified** whether that override takes effect on a "
    "resumed session, and whether `workspace-write` lets a worker reach everything "
    "the worker protocol touches outside the worktree: `mm progress` and `mm report` "
    "write the state database under `.mm/`, commits land in the base clone's git "
    "directory, and the push goes to the forge. Treat a Codex worker that can't "
    "record progress, commit or push as this limit, not as a worker error, until "
    "someone checks it."
)


def _mark(value: bool) -> str:
    return "yes" if value else "no"


def render_markdown(records: list[CapabilityRecord]) -> str:
    lines: list[str] = []
    lines.append("# Provider capability matrix")
    lines.append("")
    lines.append(
        "Fail-closed record of the installed Claude/Codex CLIs' interrupt and "
        "resume behavior, produced by the milestone M0 probe harness "
        "(`python -m middle_manager.probes`). Every capability defaults to "
        "`no` and is set `yes` only by a passing live probe."
    )
    lines.append("")
    lines.append(
        "Adapters (milestone M3) may claim mid-flight interrupt steering only "
        "when the matching flag is `yes`. Otherwise they must fall back to "
        "checkpoint-at-completion steering plus a fresh-session recovery packet."
    )
    lines.append("")
    lines.append(DRIFT_PARAGRAPH)
    lines.append("")
    lines.append(CODEX_SANDBOX_PARAGRAPH)
    lines.append("")
    lines.append(
        "How to read interrupt timing: `resume_after_sigint_tool` is the "
        "strongest mid-work proof because it interrupts a real long-running tool "
        "command (`sleep 20`, observed `in_progress`). `resume_after_sigkill` "
        "uses an uncatchable signal, so it proves crash recovery. "
        "`resume_after_sigint_model_turn` only proves that a SIGINT delivered "
        "during an active (not yet completed) turn is still resumable; the exact "
        "interrupt instant is racy and per-provider, so read each scenario's "
        "`base exit`/`dur` detail rather than assuming a mid-generation kill."
    )
    lines.append("")

    if not records:
        lines.append("_No providers were detected or probed._")
        lines.append("")
        return "\n".join(lines)

    header = "| Capability | " + " | ".join(f"{r.provider} {r.cli_version}" for r in records) + " |"
    sep = "| --- | " + " | ".join("---" for _ in records) + " |"
    lines.append(header)
    lines.append(sep)
    for flag in CAPABILITY_FIELDS:
        doc = _FLAG_DOC.get(flag, flag)
        cells = " | ".join(_mark(getattr(r.capabilities, flag)) for r in records)
        lines.append(f"| {doc} (`{flag}`) | {cells} |")
    lines.append("")

    for r in records:
        lines.append(f"## {r.provider} {r.cli_version}")
        lines.append("")
        lines.append(f"- Model: `{r.model or 'CLI default'}`")
        lines.append(f"- Probed at: {r.probed_at}")
        lines.append(f"- Probe harness: {r.probe_tool_version}")
        lines.append("")
        lines.append("| Scenario | Status | Detail |")
        lines.append("| --- | --- | --- |")
        for s in r.scenarios:
            detail = s.detail.replace("|", "\\|")
            lines.append(f"| {s.name} | {s.status} | {detail} |")
        lines.append("")

    return "\n".join(lines)
