"""Lifecycle hook ingestion.

Provider harnesses can be configured to call ``mm hook <event>`` at turn
boundaries (e.g. Claude Code Stop / SessionStart). The hook reads a JSON payload
on stdin, records a durable lifecycle event against the task/run, and prints a
JSON acknowledgement. This is the supervision seam for interactive managers; the
per-task runner already normalizes worker streams without hooks.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from typing import Any

from middle_manager.state import init_db, store

LIFECYCLE_EVENTS = (
    "session_start",
    "stop",
    "session_end",
    "notification",
    "pre_tool",
    "post_tool",
    "post_tool_use",
    "user_prompt_submit",
    "pre_compact",
)

#: Events that fire on every tool call or prompt. They only check the context left
#: (``context_window.nudge``) and record nothing: their payloads carry tool output and
#: the user's prompt, and one database row per tool call is noise.
CONTEXT_EVENTS = {"post_tool_use": "PostToolUse", "user_prompt_submit": "UserPromptSubmit"}


def _normalize(event: str) -> str:
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", event.strip())
    return snake.lower().replace("-", "_")


def handle_hook(event: str, payload: dict[str, Any]) -> dict:
    """Record a lifecycle hook and return provider-compatible steering."""
    normalized = _normalize(event)
    if normalized in CONTEXT_EVENTS:
        notice = None
        with contextlib.suppress(Exception):  # a hook must never break the harness
            from middle_manager import context_window

            notice = context_window.nudge(payload)
        if not notice:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": CONTEXT_EVENTS[normalized],
                "additionalContext": notice,
            }
        }
    conn = init_db()
    task_id = payload.get("task_id")
    run_id = payload.get("run_id")
    if task_id is not None and run_id is None:
        task = store.get_task(conn, int(task_id))
        run_id = task["run_id"] if task else None
    store.append_event(
        conn,
        kind=f"hook_{normalized}",
        payload={"event": normalized, **payload},
        run_id=int(run_id) if run_id is not None else None,
        task_id=int(task_id) if task_id is not None else None,
    )
    # Hook stdout is a provider-facing protocol, not an acknowledgement channel.
    # Keep the durable event metadata in the database, but emit only fields that
    # Claude Code and Codex both understand. Unknown top-level keys make both
    # harnesses report the hook result as invalid JSON output.
    result: dict[str, Any] = {}

    # Codex and Claude both accept additional context at session start and a
    # blocking continuation at Stop. The stop-active guard is supplied by the
    # harness and prevents the continuation from recursively triggering itself.
    if normalized == "session_start":
        context = session_start_context(conn, payload)
        if context:
            result["hookSpecificOutput"] = {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
    elif normalized == "stop" and not payload.get("stop_hook_active", False):
        reason = stop_block_reason(conn, payload)
        if reason:
            result.update({"decision": "block", "reason": reason})
    return result


def session_start_context(conn, payload: dict[str, Any] | None = None) -> str | None:
    """What a (re)starting manager needs to know before its first reply.

    Fires on a fresh session *and* after a compaction, so it carries the durable
    pickup context: open todos, live work, team health — plus any due assessment.
    After a compaction or a ``/clear`` (``payload["source"]``) it leads with this
    session's pickup file and the three steps to resume from it
    (``context_window.resume_context``).

    The whole context stays within ``handoff.SESSION_CONTEXT_BUDGET`` characters. Live
    state (open runs, a due assessment, what the user asked for in the Command Center)
    is kept longest; the to-do backlog is trimmed first, and a last line names what was
    left out and the command that shows it.
    """
    from middle_manager import assessments, handoff

    parts: list[handoff.ContextPart] = []
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager import context_window

        resume = context_window.resume_context(payload or {})
        if resume:
            parts.append(
                handoff.ContextPart(
                    resume.splitlines(),
                    handoff.PRIORITY_LIVE,
                    "resume steps",
                    "mm context show",
                    block="resume",
                )
            )
    with contextlib.suppress(Exception):  # a hook must never break the harness
        parts.extend(handoff.session_parts(handoff.collect(conn)))
    assessment = assessments.hook_context(conn, evidence_limit=handoff.SESSION_EVIDENCE_CHARS)
    if assessment:
        parts.append(
            handoff.ContextPart(
                [assessment],
                handoff.PRIORITY_LIVE,
                "assessment instructions",
                "mm assessment show",
                block="assessment",
            )
        )
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager.command_center import wake

        requests = wake.session_context(conn)
        if requests:
            parts.append(
                handoff.ContextPart(
                    requests.splitlines(),
                    handoff.PRIORITY_LIVE,
                    "Command Center requests",
                    "mm app pending",
                    header=1,
                    block="command-center",
                )
            )
    # Installation learnings and active notes, bounded by memory_items (issue #153).
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager import memory_items

        parts.extend(memory_items.session_parts(conn))
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager import memory_triage

        reminder = memory_triage.untriaged_reminder(conn)
        if reminder:
            parts.append(
                handoff.ContextPart(
                    [reminder],
                    handoff.PRIORITY_WARNINGS,
                    "memory triage reminder",
                    "mm memory triage",
                    block="memory",
                )
            )
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager import health

        drift = health.drift_session_lines()
        if drift:
            parts.append(
                handoff.ContextPart(
                    ["Capability drift (stands until re-probed):", *drift],
                    handoff.PRIORITY_WARNINGS,
                    "capability drift",
                    "mm health",
                    header=1,
                    block="capability",
                )
            )
    with contextlib.suppress(Exception):  # a hook must never break the harness
        return handoff.fit_to_budget(parts, handoff.SESSION_CONTEXT_BUDGET)
    return None


def stop_block_reason(conn, payload: dict[str, Any] | None = None) -> str | None:
    """Refuse to stop while work is open and no next step is recorded, or while the
    reply about to go out refers to things by internal label.

    These are the places a prompt-level habit becomes a hard rule. With tasks in
    flight or waiting on the manager, an empty todo ledger means "what's next" would
    be lost to the next compaction. And a reply full of "1B", "§5", "rev3" offloads
    the reader's context onto the user — the harness hands the reply back once, with
    the labels named, so it goes out described plainly. A needs-me item nobody has
    acted on for two heartbeat intervals is named once (:func:`unseen.stop_reason`):
    on 2026-12-17 a plan waited 20 minutes because the ticks naming it never woke
    the manager. All three are skipped for framework-development sessions
    (``MM_DEV``); the ledger gate also when nothing is open. All reasons found are
    returned together so one bounce covers everything.
    """
    from middle_manager import assessments, board, plain_language

    assessment = assessments.hook_context(conn)
    cycle = assessments.latest_cycle(conn)
    if assessment and cycle is not None and cycle["status"] == "ready":
        return assessment
    if os.environ.get("MM_DEV"):
        return None
    reasons: list[str] = []
    open_tasks = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status IN "
        "('requested','in_progress','worker_done','worker_stopped','blocked',"
        "'needs_recovery','failed')"
    ).fetchone()[0]
    if open_tasks and not board.open_todos(conn):
        reasons.append(
            f"{open_tasks} task(s) are open but no next step is recorded. Before stopping, "
            'write down what happens next so it survives compaction: `mm todo add "..."` '
            "for each next step (use `--blocked-on user|review|task:<id>` for anything "
            "waiting on someone). Then reply to the user as you were going to."
        )
    with contextlib.suppress(Exception):  # a hook must never break the harness
        plain = plain_language.stop_reason_for(payload or {})
        if plain:
            reasons.append(plain)
    with contextlib.suppress(Exception):  # a hook that cannot read state stays quiet
        from middle_manager import unseen

        missed = unseen.stop_reason(conn)
        if missed:
            reasons.append(missed)
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager.command_center import wake

        browser = wake.stop_reason(conn)
        if browser:
            reasons.append(browser)
    return "\n\n".join(reasons) or None


def _payload(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {"_raw": raw[:2000]}
    if not isinstance(payload, dict):
        payload = {"_raw": raw[:2000]}
    return payload


def handle_hook_stdin(event: str, raw: str) -> dict:
    return handle_hook(event, _payload(raw))


def hook_stdout(event: str, raw: str) -> str:
    """What ``mm hook <event>`` prints.

    JSON for every event but ``PreCompact``, whose plain stdout becomes instructions
    for the compaction summary (JSON there would be read as instructions too).
    """
    if _normalize(event) != "pre_compact":
        return json.dumps(handle_hook_stdin(event, raw))
    payload = _payload(raw)
    with contextlib.suppress(Exception):  # a hook must never break the harness
        store.append_event(
            init_db(),
            kind="hook_pre_compact",
            payload={
                "event": "pre_compact",
                "session_id": payload.get("session_id"),
                "trigger": payload.get("trigger"),
            },
        )
    text = ""
    with contextlib.suppress(Exception):  # a hook must never break the harness
        from middle_manager import context_window

        text = context_window.pre_compact_text(payload)
    return text
