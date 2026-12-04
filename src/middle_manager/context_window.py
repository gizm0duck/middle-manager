"""How much of the manager session's context is left, and the handoff it triggers.

Nothing can start a compaction: only the user's ``/compact`` or the harness itself
(when the window is nearly full) can. So the design is to save early, keep the
pickup current, and re-inject it after the compaction:

1. **The figure.** No hook input carries context usage. Claude Code gives it only
   to the status line command (``context_window.remaining_percentage``, measured
   against the auto-compact window). ``mm context record`` (run by mm's own status
   line, or by one line in the user's script when they opt in; see
   :mod:`middle_manager.setup.statusline`) writes it to a small per-session file,
   ``<MM_HOME>/sessions/<session id>/context.json``. With no record, the hooks
   estimate it from the session transcript's last usage (Claude Code's
   ``message.usage``, or a Codex rollout's ``token_count`` event, which carries
   ``model_context_window``) and say it is an estimate. The window an estimate
   divides by is known only when something states it: ``[context] window_tokens``,
   Claude Code's ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, this session's own status line
   record, a Codex rollout, or a model name that names its window. Otherwise it is
   assumed, and an assumed window only ever gives a save-early notice that says to
   keep working; usage above it gives no percentage at all ("window unknown").
2. **The nudge.** The ``PostToolUse`` and ``UserPromptSubmit`` hooks add one notice
   when the session is at or below ``[context] save_at`` percent left (default 40):
   start no new work, let in-flight work finish, hand off with
   ``mm handoff --session <id>`` and keep that pickup current. A second, stronger
   notice comes at ``pause_at`` (default 15), for a known window only. Each stage
   is said once per session; a marker file remembers which was said, and it resets
   when the session's context is back above ``save_at`` (after a compaction).
3. **Before the compaction,** ``PreCompact`` prints guidance for the summary: name
   this session's pickup file first. If the manager never handed off, the hook
   writes a pickup from durable state so there is always one to resume from.
4. **After it,** ``SessionStart`` with source ``compact`` or ``clear`` names this
   session's own pickup file and three steps: read it in full, send the resume
   notice (saying whether its own pause notice went out), continue. A session with
   no pickup of its own (always after a ``/clear``, which starts a new session id)
   gets no steps, only, at most, one line naming another session's pickup.

Everything is per session id, never global, so two manager sessions in one
installation never overwrite each other's figure, stage or pickup. A
framework-development session (``MM_DEV``) gets the same notices and resume steps,
with its files under ``<MM_HOME>/dev-sessions/`` and a pickup it writes itself;
nothing here writes the installation's manager state for it. Every function
here is quiet on missing or malformed input: a hook must never break the harness.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from middle_manager.paths import checkout, mm_home

#: The window assumed when nothing states it. An assumed window never gives the
#: pause notice or says to start no new work, only the save-early notice.
DEFAULT_WINDOW_TOKENS = 200_000
#: A status line record older than the transcript by more than this is stale: the
#: status line stopped running for the session, so the transcript's estimate wins.
STALE_RECORD_SECONDS = 10 * 60
#: The most of a transcript read from its end when looking for the last usage.
TRANSCRIPT_TAIL_BYTES = (256 * 1024, 4 * 1024 * 1024, 32 * 1024 * 1024)

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: How a figure from the transcript is labelled wherever it is shown.
ESTIMATED = "estimated from the session transcript; no status line has recorded it"

ESTIMATE = "estimate"  # the save-early notice from an assumed window
SAVE = "save"
PAUSE = "pause"


@dataclass(frozen=True)
class Reading:
    """Percent of the context left, where the figure came from, and when.

    ``left`` is ``None`` when the window is unknown and the usage is above the window
    assumed for it. ``window_from`` says what stated the window an estimate divides
    by; ``None`` means it was assumed.
    """

    left: float | None
    source: str  # "status line" or ESTIMATED
    recorded_at: str | None = None
    tokens: float | None = None
    window: int | None = None
    window_from: str | None = "status line"

    @property
    def window_known(self) -> bool:
        return self.window_from is not None


def development() -> bool:
    """A framework-development session (``MM_DEV``): it gets every notice, but its
    session files live apart, and nothing writes the installation's manager state."""
    return bool(os.environ.get("MM_DEV"))


def sessions_dir() -> Path:
    """Per-session files: ``<MM_HOME>/sessions``, or ``<MM_HOME>/dev-sessions`` under
    ``MM_DEV``, so a development session never mixes with the manager's."""
    return mm_home() / ("dev-sessions" if development() else "sessions")


def session_dir(session_id: object) -> Path | None:
    """The session's own directory, or ``None`` for an id that is not a safe name."""
    if not isinstance(session_id, str) or not _SESSION_ID.match(session_id):
        return None
    return sessions_dir() / session_id


def pickup_path(session_id: str) -> Path | None:
    d = session_dir(session_id)
    return d / "pickup.md" if d else None


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _within(path: str | None, root: Path) -> bool:
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


# --------------------------------------------------------------------------- #
# The figure: recorded by the status line, or estimated from the transcript


def record_status_line(payload: dict[str, Any]) -> Path | None:
    """Record the status line's context figure for its session; the file written.

    Only sessions working in this installation's directory are recorded (a status
    line command runs for every session on the machine). Quiet, and nothing written,
    when the payload has no session id or no figure yet (it is ``null`` early in a
    session and right after a compaction).
    """
    sid = payload.get("session_id")
    d = session_dir(sid)
    window = payload.get("context_window")
    if d is None or not isinstance(window, dict):
        return None
    workspace = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else {}
    where = workspace.get("project_dir") or workspace.get("current_dir") or payload.get("cwd")
    if not _within(where, checkout()):
        return None
    left = _number(window.get("remaining_percentage"))
    used = _number(window.get("used_percentage"))
    if left is None and used is not None:
        left = 100.0 - used
    if left is None:
        return None
    tokens = _number(window.get("total_input_tokens"))
    record: dict[str, Any] = {
        "session_id": sid,
        "source": "status line",
        "recorded_at": _now(),
        "remaining_percentage": left,
        "used_percentage": used if used is not None else 100.0 - left,
        "total_input_tokens": tokens,
        "context_window_size": _number(window.get("context_window_size")),
    }
    # The window the percentage is measured against (the auto-compact window, about
    # 400k on a 1M model): what a transcript estimate should divide by later.
    pct_used = record["used_percentage"]
    if tokens and pct_used and pct_used > 0:
        record["compact_window"] = round(tokens * 100 / pct_used)
    path = d / "context.json"
    try:
        _write_atomic(path, json.dumps(record))
    except OSError:
        return None
    return path


def recorded(session_id: str) -> dict[str, Any] | None:
    d = session_dir(session_id)
    return _read_json(d / "context.json") if d else None


def _parse_tokens(raw: str | None) -> int | None:
    """``200000``, ``200k`` or ``1M``, as Claude Code reads its auto-compact variable."""
    if not raw:
        return None
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*", raw)
    if not m:
        return None
    scale = {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2).lower()]
    value = int(float(m.group(1)) * scale)
    return value if value > 0 else None


def known_window(record: dict[str, Any] | None = None) -> tuple[int, str] | None:
    """The window an estimate divides by, and what states it; ``None`` if nothing does.

    ``[context] window_tokens`` first, then Claude Code's own
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, then the window this session's status line
    last measured against. Never another session's: sessions can run different models.
    """
    from middle_manager.config import context_policy

    configured = context_policy().window_tokens
    if configured:
        return configured, "[context] window_tokens"
    env = _parse_tokens(os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"))
    if env:
        return env, "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
    window = record.get("compact_window") if record else None
    if isinstance(window, int) and window > 0:
        return window, "this session's status line"
    return None


def _model_window(model: object) -> int | None:
    """The window a model name states (``claude-opus-4-6[1m]``), if it states one."""
    if not isinstance(model, str):
        return None
    m = re.search(r"\[(\d+(?:\.\d+)?[kKmM])\]\s*$", model)
    return _parse_tokens(m.group(1)) if m else None


def _tail_lines(path: Path, limit: int) -> list[str] | None:
    """The file's last ``limit`` bytes as lines, newest first; ``None`` if unreadable.

    The first line of a partial read is dropped: it may start mid-record.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - limit)
            fh.seek(start)
            chunk = fh.read()
    except OSError:
        return None
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    lines.reverse()
    return lines


def _usage_from_line(line: str) -> tuple[float, int | None, str | None] | None | bool:
    """Tokens in use from one transcript line, and the window it states, if any.

    ``False`` at a compaction boundary. Claude Code: an assistant entry's
    ``message.usage`` (input plus cache reads and writes is what sits in the window),
    with the window stated only by a model name that names one. Codex: a
    ``token_count`` event, whose ``last_token_usage.total_tokens`` is in a stated
    ``model_context_window``.
    """
    if '"usage"' not in line and "token_count" not in line and "compact" not in line:
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    if entry.get("subtype") == "compact_boundary" or entry.get("type") == "compacted":
        return False
    payload = entry.get("payload")
    if isinstance(payload, dict) and payload.get("type") == "token_count":
        info = payload.get("info")
        if not isinstance(info, dict):
            return None
        last = info.get("last_token_usage")
        size = _number(info.get("model_context_window"))
        used = _number(last.get("total_tokens")) if isinstance(last, dict) else None
        if used is None or not size:
            return None
        return used, int(size), "the Codex rollout"
    message = entry.get("message")
    if entry.get("isSidechain") or not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    used = sum(
        _number(usage.get(k)) or 0.0
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    if used <= 0:
        return None
    stated = _model_window(message.get("model"))
    return used, stated, "the model name" if stated else None


def transcript_reading(
    transcript_path: object, record: dict[str, Any] | None = None
) -> Reading | None:
    """Estimate the percent left from the newest usage in a session transcript.

    ``None`` when there is no usage after the last compaction (the transcript's
    figures from before it no longer describe the window). The window is the one
    :func:`known_window` finds, else the one the line states, else assumed
    (``window_from`` is ``None``); usage above an assumed window gives ``left=None``.
    """
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return None
    known = known_window(record)
    for limit in TRANSCRIPT_TAIL_BYTES:
        lines = _tail_lines(path, limit)
        if lines is None:
            return None
        for line in lines:
            found = _usage_from_line(line)
            if found is False:
                return None
            if found is None:
                continue
            used, stated, stated_by = found
            if known:
                window, window_from = known
            elif stated:
                window, window_from = stated, stated_by
            else:
                window, window_from = DEFAULT_WINDOW_TOKENS, None
            if window_from is None and used > window:
                left = None  # more than the assumed window: the assumption is wrong
            else:
                left = max(0.0, 100.0 - used * 100 / window)
            return Reading(
                left=left,
                source=ESTIMATED,
                tokens=used,
                window=window,
                window_from=window_from,
            )
        with contextlib.suppress(OSError):
            if path.stat().st_size <= limit:
                return None
    return None


def _stale(record: dict[str, Any], transcript_path: object) -> bool:
    """Whether the transcript moved on well after the record was written."""
    try:
        at = datetime.strptime(str(record.get("recorded_at")), "%Y-%m-%dT%H:%M:%SZ")
        changed = Path(str(transcript_path)).expanduser().stat().st_mtime
    except (OSError, ValueError):
        return False
    return changed - at.replace(tzinfo=UTC).timestamp() > STALE_RECORD_SECONDS


def reading(payload: dict[str, Any]) -> Reading | None:
    """The session's figure: the status line's record, else the transcript's estimate.

    A record the transcript has moved well past is stale (the status line stopped
    running for this session); the estimate then divides by the record's window.
    """
    sid = payload.get("session_id")
    record = recorded(sid) if isinstance(sid, str) else None
    transcript = payload.get("transcript_path")
    if record and not _stale(record, transcript):
        left = _number(record.get("remaining_percentage"))
        if left is not None:
            return Reading(left=left, source="status line", recorded_at=record.get("recorded_at"))
    return transcript_reading(transcript, record)


# --------------------------------------------------------------------------- #
# The nudge, said once per stage per session


def _stage_file(session_id: str) -> Path | None:
    d = session_dir(session_id)
    return d / "stage" if d else None


def _read_text(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _handoff_command(session_id: str) -> str:
    return f"./bin/mm handoff --session {session_id}"


def _where(r: Reading) -> str:
    if r.source != ESTIMATED:
        return f" ({r.source}" + (f", recorded {r.recorded_at}" if r.recorded_at else "") + ")"
    return (
        f" (estimated from the session transcript, of a {r.window:,}-token window stated "
        f"by {r.window_from}; no current status line record)"
    )


def _estimate_notice(sid: str, r: Reading) -> str:
    """The save-early notice from an assumed window: save, and keep working."""
    pickup = pickup_path(sid)
    tokens = f"about {(r.tokens or 0) / 1000:.0f}k tokens"
    if r.left is None:
        figure = (
            f"more than the {DEFAULT_WINDOW_TOKENS:,} assumed, so the window is unknown and "
            "no percentage is given"
        )
    else:
        figure = f"about {r.left:.0f}% left of an assumed {DEFAULT_WINDOW_TOKENS:,}-token window"
    if development():
        save = _dev_keep(pickup) + " Update it after each unit of work."
    else:
        handoff = _handoff_command(sid)
        save = (
            "run the handoff skill (learnings, then notes, then the to-do ledger), ending "
            f"with `{handoff}`, which writes this session's pickup file ({pickup}), and run "
            f"`{handoff}` again after each unit of work."
        )
    return (
        f"Context check, an estimate: this session's context holds {tokens} ({figure}). "
        "The window is not known: no status line records the figure and the transcript "
        "does not state it, so this is no reason to change course; carry on with your "
        f"work. Save now, so nothing is lost if a compaction comes: {save} For exact "
        "notices, set the window (`./bin/mm config context --window-tokens N`) or let a "
        "status line record it (`./bin/mm doctor` shows how)."
    )


def _notice(stage: str, left: float, sid: str, save_at: int, pause_at: int, r: Reading) -> str:
    pct = f"{left:.0f}%"
    pickup = pickup_path(sid)
    where = _where(r)
    if development():
        return _dev_notice(stage, pct, where, sid, pickup, save_at, pause_at)
    handoff = _handoff_command(sid)
    if stage == SAVE:
        return (
            f"Context check: about {pct} of this session's context is left{where}; the "
            f"line is {save_at}%. From now on: start no new work (no new dispatches, no new "
            "to-dos picked up, no new threads opened); let the work already in flight "
            "finish; and run the handoff skill now (learnings, then notes, then the to-do "
            f"ledger), ending with `{handoff}`, which writes this session's pickup file "
            f"({pickup}). Keep it current: run `{handoff}` again after each unit of "
            "work (a verdict sent, a message answered, a decision made). Nothing can start "
            "a compaction from here; when the user's /compact or the automatic one comes, "
            f"the pickup is put back in front of you. A second notice comes at {pause_at}%."
        )
    return (
        f"Context check: about {pct} of this session's context is left{where}; "
        "compaction is close. Make the pickup final now: `"
        f"{handoff}`. If other sessions send you messages, send each one a pause notice "
        "(hold messages to me until my resume notice; keep doing your own work as "
        "normal), then record that it went out with `./bin/mm context pause --session "
        f"{sid}`. If the user is here, tell them in one line that state is saved and "
        "/compact can run now. If the compaction does not come, say so to those sessions "
        f"and un-pause (`./bin/mm context unpause --session {sid}`)."
    )


def _dev_keep(pickup: Path | None) -> str:
    return (
        f"write everything needed to continue into your pickup file, {pickup}: the job in "
        "the user's words, who you talk to, files and links, decisions made, status, and "
        "what to do next, with a 'Last saved' line from `date` (newest update wins). This "
        "is a development session (MM_DEV): do not run `mm handoff`, which writes the "
        "installation's manager state."
    )


def _dev_notice(
    stage: str, pct: str, where: str, sid: str, pickup: Path | None, save_at: int, pause_at: int
) -> str:
    """The notices for a development session: its own pickup file, never `mm handoff`."""
    keep = _dev_keep(pickup)
    if stage == SAVE:
        return (
            f"Context check: about {pct} of this session's context is left{where}; the "
            f"line is {save_at}%. From now on: start no new work, let the work already in "
            f"flight finish, and {keep} Update it after each unit of work. Nothing can "
            "start a compaction from here; after one, the file is put back in front of "
            f"you. A second notice comes at {pause_at}%."
        )
    return (
        f"Context check: about {pct} of this session's context is left{where}; compaction "
        f"is close. Make the pickup final: {keep} If other sessions send you messages, send "
        "each one a pause notice (hold messages to me until my resume notice; keep doing "
        "your own work), then `./bin/mm context pause --session "
        f"{sid}`; if the compaction does not come, tell them and `./bin/mm context unpause "
        f"--session {sid}`."
    )


def nudge(payload: dict[str, Any]) -> str | None:
    """The one-time low-context notice for this hook call, or ``None``.

    Not for a subagent's tool calls: they carry the parent's session id and would be
    told to hand off the parent's work. A development session (``MM_DEV``) gets its
    own wording (see ``_dev_notice``). An estimate from an assumed window gives only
    the save-early notice (``ESTIMATE``), which says to keep working; a figure with a
    known window can still give the full notices after it.
    """
    if payload.get("agent_id"):
        return None
    sid = payload.get("session_id")
    stage_file = _stage_file(sid) if isinstance(sid, str) else None
    if stage_file is None:
        return None
    r = reading(payload)
    if r is None:
        return None
    from middle_manager.config import context_policy

    policy = context_policy()
    if r.left is not None and r.left > policy.save_at:
        with contextlib.suppress(OSError):
            stage_file.unlink(missing_ok=True)
        return None
    if r.left is None or not r.window_known:
        want = ESTIMATE
    else:
        want = PAUSE if r.left <= policy.pause_at else SAVE
    have = _read_text(stage_file)
    if have in (want, PAUSE) or (want == ESTIMATE and have == SAVE):
        return None
    try:
        _write_atomic(stage_file, want + "\n")
    except OSError:
        return None  # never say a stage we could not mark as said
    if want == ESTIMATE:
        return _estimate_notice(sid, r)
    assert r.left is not None
    return _notice(want, r.left, sid, policy.save_at, policy.pause_at, r)


# --------------------------------------------------------------------------- #
# The pickup, the pause marker, and what the compaction is told


def write_pickup(session_id: str, snapshot: str, prompt: str, *, note: str | None = None) -> Path:
    """Write this session's pickup file: the resume steps, then the snapshot.

    Replaced whole on every handoff, so the newest one always wins; its time is the
    clock's, never a guess.
    """
    path = pickup_path(session_id)
    if path is None:
        raise ValueError(f"not a session id: {session_id!r}")
    lines = [
        f"# Pickup for manager session {session_id}",
        "",
        f"Last saved: {_now()} (the clock at the handoff). Newest update wins: where this "
        "file, a note, a to-do or live state disagree, the most recently dated one is right.",
    ]
    if note:
        lines += ["", note]
    lines += ["", "## How to resume", "", prompt.strip(), "", "## Snapshot", "", snapshot.strip()]
    _write_atomic(path, "\n".join(lines) + "\n")
    return path


def mark_paused(session_id: str) -> Path:
    d = session_dir(session_id)
    if d is None:
        raise ValueError(f"not a session id: {session_id!r}")
    path = d / "paused"
    _write_atomic(path, _now() + "\n")
    return path


def clear_paused(session_id: str) -> bool:
    d = session_dir(session_id)
    if d is None:
        return False
    path = d / "paused"
    existed = path.exists()
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    return existed


def latest_session() -> str | None:
    """The session whose figure or pickup was written most recently."""
    newest: tuple[float, str] | None = None
    with contextlib.suppress(OSError):
        for d in sessions_dir().iterdir():
            if not d.is_dir() or session_dir(d.name) is None:
                continue
            for name in ("context.json", "pickup.md"):
                f = d / name
                if f.exists():
                    mtime = f.stat().st_mtime
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, d.name)
    return newest[1] if newest else None


def _newest_other_pickup(session_id: str) -> tuple[str, Path] | None:
    newest: tuple[float, str, Path] | None = None
    with contextlib.suppress(OSError):
        for path in sessions_dir().glob("*/pickup.md"):
            sid = path.parent.name
            if sid == session_id or session_dir(sid) is None:
                continue
            mtime = path.stat().st_mtime
            if newest is None or mtime > newest[0]:
                newest = (mtime, sid, path)
    return (newest[1], newest[2]) if newest else None


def ensure_pickup(session_id: str) -> Path | None:
    """The session's pickup file, written from durable state if it has none yet."""
    path = pickup_path(session_id)
    if path is None:
        return None
    if path.exists():
        return path
    from middle_manager import handoff
    from middle_manager.state import init_db

    data = handoff.collect(init_db())
    warnings = handoff.warnings_for(data)
    return write_pickup(
        session_id,
        handoff.render_snapshot(data, warnings),
        handoff.render_pickup_prompt(data, warnings),
        note=(
            "Written by the pre-compaction hook: no handoff was run in this session "
            "before the compaction, so this holds durable state only. What lived only in "
            "the conversation is in the compaction summary, if anywhere."
        ),
    )


def _age(path: Path) -> str:
    """How long ago the file was saved, by the clock."""
    try:
        seconds = datetime.now(UTC).timestamp() - path.stat().st_mtime
    except OSError:
        return "saved at an unknown time"
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 1:
        return "last saved less than a minute ago"
    if minutes < 120:
        return f"last saved {minutes} min ago"
    return f"last saved {minutes // 60} h {minutes % 60} min ago"


def pre_compact_text(payload: dict[str, Any]) -> str:
    """Guidance for the compaction summary (PreCompact's stdout).

    A pickup the session saved is named as it is, never refreshed, with its age. A
    manager session that saved none gets one written from durable state; a
    development session does not, since that state is not its work.
    """
    sid = payload.get("session_id")
    path: Path | None = None
    if isinstance(sid, str):
        with contextlib.suppress(Exception):  # a hook must never break the harness
            if development():
                found = pickup_path(sid)
                path = found if found and found.exists() else None
            else:
                path = ensure_pickup(sid)
    keep = (
        "Also keep, word for word: the address of every peer session, each piece of work "
        "in progress and each message not yet sent, whether a pause notice went out, and "
        "every standing instruction from the user with their words."
    )
    if path is None:
        return "Middle Manager: no pickup file was saved for this session. " + keep
    return (
        f"Middle Manager: the first line of the summary must name this session's pickup "
        f"file, {path} ({_age(path)}), as the first thing to read in full after this "
        f"compaction, before any other work. {keep}"
    )


def resume_context(payload: dict[str, Any]) -> str | None:
    """After a compaction or a /clear: what this session has to resume from.

    A session is only ever told to act on its own pickup: then it gets the three
    steps, with the pause sentence from its own marker. With none of its own (always
    the case after a /clear, which starts a new session id), it gets no steps: at
    most one line naming another session's pickup, as information. Resets the
    session's figure, stage and pause marker, which describe the window before.
    """
    sid = payload.get("session_id")
    source = payload.get("source")
    if source not in ("compact", "clear") or session_dir(sid) is None:
        return None
    assert isinstance(sid, str)
    d = session_dir(sid)
    assert d is not None
    paused_at = _read_text(d / "paused")
    for name in ("context.json", "stage", "paused"):
        with contextlib.suppress(OSError):
            (d / name).unlink(missing_ok=True)
    event = "compaction" if source == "compact" else "/clear"
    what = "compacted" if source == "compact" else "cleared"
    pause = (
        f"a pause notice went out at {paused_at}"
        if paused_at
        else f"no pause notice went out before this {event}"
    )
    own = pickup_path(sid)
    if own is not None and own.exists():
        return "\n".join(
            [
                f"Middle Manager: this session was just {what}. Before any other work:",
                f"1. Read this session's pickup file {own} ({_age(own)}) in full.",
                "2. Send every peer session it names the resume notice (send me things "
                f"again; nothing about your own work changes), saying that {pause}.",
                "3. Continue from its next steps, reconciling with live state (live state "
                "and the newest dated entry win).",
            ]
        )
    lines = [f"Middle Manager: this session was just {what} and has no pickup file of its own."]
    if paused_at:
        lines.append(
            f"Before it, this session sent a pause notice (at {paused_at}); the sessions "
            "it went to hold their messages until its resume notice."
        )
    other = _newest_other_pickup(sid)
    if other:
        other_sid, other_path = other
        lines.append(
            f"A pickup from session {other_sid}, {_age(other_path)}, is at {other_path}; "
            "read it only if you are continuing that work."
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# What `mm context show` and mm's own status line print


def status_text(payload: dict[str, Any]) -> str:
    """mm's own status line: the model and the context left, from the status line JSON."""
    model = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    window = payload.get("context_window")
    window = window if isinstance(window, dict) else {}
    left = _number(window.get("remaining_percentage"))
    used = _number(window.get("used_percentage"))
    if left is None and used is not None:
        left = 100.0 - used
    parts = [str(model.get("display_name") or "")]
    if left is not None:
        parts.append(f"context {left:.0f}% left")
    return "  ".join(p for p in parts if p) or "Middle Manager"


def describe(session_id: str) -> dict[str, Any]:
    from middle_manager.config import context_policy

    d = session_dir(session_id)
    record = recorded(session_id) or {}
    pickup = pickup_path(session_id)
    policy = context_policy()
    return {
        "session_id": session_id,
        "remaining_percentage": record.get("remaining_percentage"),
        "source": record.get("source"),
        "recorded_at": record.get("recorded_at"),
        "now": _now(),
        "stage": _read_text(d / "stage" if d else None) or None,
        "paused_at": _read_text(d / "paused" if d else None) or None,
        "pickup": str(pickup) if pickup and pickup.exists() else None,
        "save_at": policy.save_at,
        "pause_at": policy.pause_at,
    }


def render_description(info: dict[str, Any]) -> str:
    left = info["remaining_percentage"]
    figure = (
        f"{left:.0f}% left (status line, recorded {info['recorded_at']}; now {info['now']})"
        if isinstance(left, int | float)
        else f"no status line record for this session (the hooks use a figure {ESTIMATED})"
    )
    pickup = info["pickup"] or f"none yet (`mm handoff --session {info['session_id']}`)"
    paused = f"went out at {info['paused_at']}" if info["paused_at"] else "not sent"
    return "\n".join(
        [
            f"session {info['session_id']}: {figure}",
            f"lines: hand off at {info['save_at']}%, pause at {info['pause_at']}%; "
            f"said so far: {info['stage'] or 'nothing'}",
            f"pause notice: {paused}",
            f"pickup: {pickup}",
        ]
    )
