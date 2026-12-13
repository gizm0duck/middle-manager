"""The low-context handoff: the figure, the once-per-stage nudge, the compaction hooks,
and how `mm setup` wires the hooks and the status line without replacing anyone's."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from middle_manager import cli, context_window, handoff, hooks, paths
from middle_manager.config import ConfigError, ContextPolicy, MMConfig, load_config, save_config
from middle_manager.setup import doctor, harness_hooks, statusline, wizard
from middle_manager.state import init_db

ROOT = Path(__file__).resolve().parents[1]
SID = "0f3c2a9e-1111-4222-8333-944455556666"


@pytest.fixture
def home(mm_home, monkeypatch):
    monkeypatch.delenv("MM_DEV", raising=False)
    monkeypatch.delenv("MM_WORKER", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    monkeypatch.setattr(
        handoff, "supervisor_status", lambda: {"reachable": False, "socket": "/nowhere"}
    )
    _launcher(mm_home.parent)  # the checkout under test (MM_CHECKOUT, from conftest)
    return mm_home


def _status_line(left: float | None, *, sid: str = SID, where: Path | None = None) -> dict:
    window: dict = {"context_window_size": 1_000_000}
    if left is not None:
        used = 100 - left
        window.update(
            remaining_percentage=left,
            used_percentage=used,
            total_input_tokens=int(400_000 * used / 100),
        )
    return {
        "session_id": sid,
        "transcript_path": "/nowhere.jsonl",
        "workspace": {"project_dir": str(where) if where else None},
        "model": {"display_name": "Opus"},
        "context_window": window,
    }


def _record(home: Path, left: float, sid: str = SID) -> None:
    assert context_window.record_status_line(_status_line(left, sid=sid, where=home.parent))


def _tool_call(sid: str = SID, **extra) -> str:
    return json.dumps({"session_id": sid, "hook_event_name": "PostToolUse", **extra})


def _context(response: dict) -> str | None:
    return (response.get("hookSpecificOutput") or {}).get("additionalContext")


# --------------------------------------------------------------------------- #
# The figure


def test_the_status_line_records_the_figure_per_session(home) -> None:
    path = context_window.record_status_line(_status_line(62.5, where=home.parent))

    assert path == home / "sessions" / SID / "context.json"
    record = json.loads(path.read_text())
    assert record["remaining_percentage"] == 62.5
    assert record["source"] == "status line"
    # used 37.5% of 150,000 tokens: the auto-compact window is 400k, not the 1M model
    assert record["compact_window"] == 400_000


def test_the_status_line_records_nothing_without_a_figure_or_outside_the_installation(
    home,
) -> None:
    assert context_window.record_status_line(_status_line(None, where=home.parent)) is None
    elsewhere = Path("/elsewhere/another-project")  # a session in another project
    assert context_window.record_status_line(_status_line(50, where=elsewhere)) is None
    assert context_window.record_status_line({"context_window": {}}) is None
    bad = _status_line(50, sid="../../escape", where=home.parent)
    assert context_window.record_status_line(bad) is None
    assert not (home / "sessions").exists()


def test_mm_context_statusline_records_and_prints_a_short_line(home, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", _Stdin(json.dumps(_status_line(71, where=home.parent))))
    assert cli.main(["context", "statusline"]) == 0
    assert capsys.readouterr().out.strip() == "Opus  context 71% left"
    assert context_window.recorded(SID)["remaining_percentage"] == 71


class _Stdin:
    def __init__(self, text: str) -> None:
        self._text = text

    def read(self) -> str:
        return self._text

    def isatty(self) -> bool:
        return False


# --------------------------------------------------------------------------- #
# The nudge: each stage said once per session


def test_each_stage_is_said_once_per_session(home) -> None:
    _record(home, 55)
    assert hooks.handle_hook_stdin("PostToolUse", _tool_call()) == {}

    _record(home, 39)
    first = hooks.handle_hook_stdin("PostToolUse", _tool_call())
    assert first["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    save = _context(first)
    assert "about 39% of this session's context is left" in save
    assert "start no new work" in save and "let the work already in flight" in save
    assert f"./bin/mm handoff --session {SID}" in save
    assert str(home / "sessions" / SID / "pickup.md") in save

    _record(home, 30)
    assert hooks.handle_hook_stdin("PostToolUse", _tool_call()) == {}
    prompt = json.dumps({"session_id": SID, "hook_event_name": "UserPromptSubmit"})
    assert hooks.handle_hook_stdin("UserPromptSubmit", prompt) == {}

    _record(home, 14)
    second = hooks.handle_hook_stdin("UserPromptSubmit", prompt)
    assert second["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    pause = _context(second)
    assert "compaction is close" in pause and "pause notice" in pause
    assert f"./bin/mm context pause --session {SID}" in pause

    _record(home, 9)
    assert hooks.handle_hook_stdin("PostToolUse", _tool_call()) == {}


def test_a_session_back_above_the_line_is_told_again_next_time(home) -> None:
    _record(home, 35)
    assert _context(hooks.handle_hook_stdin("PostToolUse", _tool_call()))
    _record(home, 90)  # compacted
    assert hooks.handle_hook_stdin("PostToolUse", _tool_call()) == {}
    _record(home, 38)
    assert "38%" in _context(hooks.handle_hook_stdin("PostToolUse", _tool_call()))


def test_two_sessions_keep_their_own_stage(home) -> None:
    other = "aaaabbbb-cccc-dddd-eeee-ffff00001111"
    _record(home, 35)
    _record(home, 35, sid=other)
    assert _context(hooks.handle_hook_stdin("PostToolUse", _tool_call()))
    assert _context(hooks.handle_hook_stdin("PostToolUse", _tool_call(sid=other)))


def test_thresholds_come_from_the_config(home) -> None:
    cfg = MMConfig()
    cfg.context = ContextPolicy(save_at=60, pause_at=30)
    save_config(cfg)
    _record(home, 55)
    assert "the line is 60%" in _context(hooks.handle_hook_stdin("PostToolUse", _tool_call()))
    _record(home, 29)
    assert "compaction is close" in _context(hooks.handle_hook_stdin("PostToolUse", _tool_call()))


@pytest.mark.parametrize(
    ("save_at", "pause_at"), [(40, 40), (15, 40), (100, 15), (40, 0), (-1, 15)]
)
def test_thresholds_must_be_ordered_percentages(save_at, pause_at) -> None:
    cfg = MMConfig()
    cfg.context = ContextPolicy(save_at=save_at, pause_at=pause_at)
    with pytest.raises(ConfigError, match="context"):
        cfg.validate()


def test_mm_config_context_changes_the_thresholds(home, capsys) -> None:
    save_config(MMConfig())
    assert cli.main(["config", "context", "--save-at", "50", "--pause-at", "20"]) == 0
    assert "hand off at 50% left, pause at 20%" in capsys.readouterr().out
    assert load_config().context == ContextPolicy(save_at=50, pause_at=20)


def test_no_nudge_for_a_subagent_or_without_inputs(home) -> None:
    _record(home, 20)
    sub = _tool_call(agent_id="agent-1", agent_type="Explore")
    assert hooks.handle_hook_stdin("PostToolUse", sub) == {}
    assert hooks.handle_hook_stdin("PostToolUse", "{}") == {}
    assert hooks.handle_hook_stdin("PostToolUse", "not json") == {}
    assert hooks.handle_hook_stdin("PostToolUse", _tool_call(sid="../x")) == {}


def test_a_development_session_is_nudged_and_resumes_without_touching_manager_state(
    home, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("MM_DEV", "1")
    init_db()
    dev = home / "dev-sessions" / SID
    _record(home, 30)
    assert (dev / "context.json").exists() and not (home / "sessions").exists()

    save = _context(hooks.handle_hook_stdin("PostToolUse", _tool_call()))
    assert "start no new work" in save
    assert f"your pickup file, {dev / 'pickup.md'}" in save
    assert "do not run `mm handoff`" in save
    assert hooks.handle_hook_stdin("PostToolUse", _tool_call()) == {}  # said once
    assert cli.main(["handoff", "--session", SID]) == 2
    assert "development session" in capsys.readouterr().err

    # no pickup saved: PreCompact says so and writes none from manager state
    out = hooks.hook_stdout("PreCompact", json.dumps({"session_id": SID}))
    assert "no pickup file was saved" in out and not (dev / "pickup.md").exists()
    bare = _context(
        hooks.handle_hook_stdin(
            "SessionStart", json.dumps({"session_id": SID, "source": "compact"})
        )
    )
    assert "has no pickup file of its own" in bare
    assert "Read" not in bare and "pickup.md" not in bare  # names no file that is not there

    (dev / "pickup.md").write_text("# my dev pickup\n")
    assert str(dev / "pickup.md") in hooks.hook_stdout(
        "PreCompact", json.dumps({"session_id": SID})
    )
    resumed = _context(
        hooks.handle_hook_stdin(
            "SessionStart", json.dumps({"session_id": SID, "source": "compact"})
        )
    )
    assert f"1. Read this session's pickup file {dev / 'pickup.md'} (" in resumed
    assert not (home / "memory" / "handoff.md").exists()
    assert not (home / "sessions").exists()


def test_tool_calls_and_prompts_are_not_written_to_the_event_log(home) -> None:
    conn = init_db()
    before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    hooks.handle_hook_stdin("PostToolUse", _tool_call(tool_response={"stdout": "x" * 5000}))
    hooks.handle_hook_stdin("UserPromptSubmit", json.dumps({"prompt": "private words"}))
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before


def test_a_worker_never_runs_the_context_commands(home, monkeypatch, capsys) -> None:
    monkeypatch.setenv("MM_WORKER", "1")
    monkeypatch.setattr(sys, "stdin", _Stdin(json.dumps(_status_line(20, where=home.parent))))
    assert cli.main(["context", "record"]) == 0
    assert cli.main(["hook", "post-tool-use"]) == 0
    assert capsys.readouterr().out == ""
    assert not (home / "sessions").exists()


# --------------------------------------------------------------------------- #
# The transcript fallback


def _claude_transcript(path: Path, *entries: dict) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def _assistant(tokens: int, *, sidechain: bool = False) -> dict:
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        "message": {
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 1_000,
                "cache_read_input_tokens": tokens - 1_010,
                "output_tokens": 500,
            }
        },
    }


def test_the_transcript_stands_in_when_no_status_line_recorded(home, tmp_path) -> None:
    cfg = MMConfig()
    cfg.context = ContextPolicy(window_tokens=400_000)
    save_config(cfg)
    transcript = _claude_transcript(
        tmp_path / "t.jsonl",
        _assistant(100_000),
        _assistant(260_000),
        _assistant(390_000, sidechain=True),  # a subagent's usage is not the session's
        {"type": "user", "message": {"content": "hi"}},
    )
    reading = context_window.transcript_reading(str(transcript))
    assert reading is not None and reading.left == pytest.approx(35.0)
    assert reading.source.startswith("estimated from the session transcript")

    response = hooks.handle_hook_stdin("PostToolUse", _tool_call(transcript_path=str(transcript)))
    assert "about 35%" in _context(response) and "start no new work" in _context(response)
    assert (
        "(estimated from the session transcript, of a 400,000-token window stated by "
        "[context] window_tokens; no current status line record)"
    ) in _context(response)
    context_window.mark_paused(SID)  # the session exists now, with no figure recorded
    assert "estimated from the session transcript" in context_window.render_description(
        context_window.describe(SID)
    )


def test_the_transcript_says_nothing_after_a_compaction(home, tmp_path) -> None:
    transcript = _claude_transcript(
        tmp_path / "t.jsonl",
        _assistant(390_000),
        {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
    )
    assert context_window.transcript_reading(str(transcript)) is None
    assert context_window.transcript_reading("/no/such/file.jsonl") is None
    assert context_window.transcript_reading(None) is None


def test_the_transcript_window_is_known_only_when_something_states_it(
    home, tmp_path, monkeypatch
) -> None:
    transcript = _claude_transcript(tmp_path / "t.jsonl", _assistant(100_000))
    assumed = context_window.transcript_reading(str(transcript))
    assert assumed.left == pytest.approx(50.0) and not assumed.window_known

    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "1M")
    stated = context_window.transcript_reading(str(transcript))
    assert stated.left == pytest.approx(90.0)
    assert stated.window_from == "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW")

    # another session's window is not this one's: sessions can run different models
    _record(home, 80, sid="another-session")
    assert not context_window.transcript_reading(str(transcript)).window_known

    # this session's own record, once stale, still gives its window to the estimate
    _record(home, 80)  # 20% of 80,000 tokens: a 400k window
    record = home / "sessions" / SID / "context.json"
    data = json.loads(record.read_text())
    data["recorded_at"] = "2026-01-01T00:00:00Z"
    record.write_text(json.dumps(data))
    stale = context_window.reading({"session_id": SID, "transcript_path": str(transcript)})
    assert stale.source == context_window.ESTIMATED
    assert stale.left == pytest.approx(75.0)
    assert stale.window_from == "this session's status line"

    # a model name that names its window states it; the config overrides it
    named = _assistant(100_000)
    named["message"]["model"] = "claude-opus-4-6[1m]"
    transcript = _claude_transcript(tmp_path / "named.jsonl", named)
    by_name = context_window.transcript_reading(str(transcript))
    assert by_name.left == pytest.approx(90.0) and by_name.window_from == "the model name"
    cfg = MMConfig()
    cfg.context = ContextPolicy(window_tokens=500_000)
    save_config(cfg)
    configured = context_window.transcript_reading(str(transcript))
    assert configured.left == pytest.approx(80.0)
    assert configured.window_from == "[context] window_tokens"


def test_an_assumed_window_only_ever_says_save_and_keep_working(home, tmp_path) -> None:
    transcript = _claude_transcript(tmp_path / "t.jsonl", _assistant(130_000))
    call = _tool_call(transcript_path=str(transcript))
    notice = _context(hooks.handle_hook_stdin("PostToolUse", call))
    assert notice.startswith("Context check, an estimate:")
    assert "about 35% left of an assumed 200,000-token window" in notice
    assert "carry on with your work" in notice
    assert f"./bin/mm handoff --session {SID}" in notice
    assert "start no new work" not in notice and "compaction is close" not in notice
    assert (home / "sessions" / SID / "stage").read_text().strip() == "estimate"

    # far below the pause line by the assumed window: still no pause notice
    _claude_transcript(transcript, _assistant(190_000))
    assert hooks.handle_hook_stdin("PostToolUse", call) == {}

    # more than the assumed window: the assumption is wrong, so no percentage at all
    other = "aaaabbbb-cccc-dddd-eeee-ffff00002222"
    over = _claude_transcript(tmp_path / "over.jsonl", _assistant(250_000))
    assert context_window.transcript_reading(str(over)).left is None
    unknown = _context(
        hooks.handle_hook_stdin("PostToolUse", _tool_call(sid=other, transcript_path=str(over)))
    )
    assert "so the window is unknown and no percentage is given" in unknown
    assert "0%" not in unknown and "start no new work" not in unknown

    # a real figure from the status line still gives the full notices afterwards
    _record(home, 35)
    assert "start no new work" in _context(hooks.handle_hook_stdin("PostToolUse", call))
    _record(home, 14)
    assert "compaction is close" in _context(hooks.handle_hook_stdin("PostToolUse", call))


def test_a_codex_rollout_gives_its_own_window(home, tmp_path) -> None:
    def token_count(total: int) -> dict:
        return {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"total_tokens": total * 9},
                    "last_token_usage": {"total_tokens": total},
                    "model_context_window": 200_000,
                },
            },
        }

    rollout = _claude_transcript(
        tmp_path / "rollout.jsonl", token_count(50_000), token_count(150_000)
    )
    reading = context_window.transcript_reading(str(rollout))
    assert reading is not None and reading.left == pytest.approx(25.0)

    compacted = _claude_transcript(
        tmp_path / "rollout2.jsonl", token_count(150_000), {"type": "compacted", "payload": {}}
    )
    assert context_window.transcript_reading(str(compacted)) is None


# --------------------------------------------------------------------------- #
# Before and after the compaction


def test_mm_handoff_session_writes_this_sessions_pickup(home, capsys) -> None:
    init_db()
    assert cli.main(["handoff", "--session", "../../etc"]) == 2
    assert not (home / "memory" / "handoff.md").exists()  # refused before writing anything

    assert cli.main(["handoff", "--session", SID]) == 0
    pickup = home / "sessions" / SID / "pickup.md"
    text = pickup.read_text()
    assert text.startswith(f"# Pickup for manager session {SID}")
    assert "Last saved: 20" in text and "Newest update wins" in text
    assert "## How to resume" in text and "Pick up where we left off" in text
    assert "## Snapshot" in text
    assert str(pickup) in capsys.readouterr().err


def test_pre_compact_tells_the_summary_to_name_the_pickup_first(home) -> None:
    init_db()
    context_window.write_pickup(SID, "snapshot", "prompt")
    out = hooks.hook_stdout("PreCompact", json.dumps({"session_id": SID, "trigger": "auto"}))

    assert not out.startswith("{")  # plain text: PreCompact stdout is summary guidance
    pickup = home / "sessions" / SID / "pickup.md"
    assert f"the first line of the summary must name this session's pickup file, {pickup}" in out
    assert "(last saved less than a minute ago)" in out
    assert "whether a pause notice went out" in out

    # an existing pickup is never refreshed; its age is said instead
    old = pickup.stat().st_mtime - 47 * 60
    os.utime(pickup, (old, old))
    text = pickup.read_text()
    out = hooks.hook_stdout("PreCompact", json.dumps({"session_id": SID}))
    assert "(last saved 47 min ago)" in out
    assert pickup.read_text() == text


def test_pre_compact_writes_a_pickup_when_no_handoff_ran(home) -> None:
    init_db()
    out = hooks.hook_stdout("PreCompact", json.dumps({"session_id": SID, "trigger": "manual"}))
    pickup = home / "sessions" / SID / "pickup.md"
    assert pickup.exists()
    assert "Written by the pre-compaction hook" in pickup.read_text()
    assert str(pickup) in out

    assert "no pickup file was saved" in hooks.hook_stdout("PreCompact", "{}")


def test_session_start_after_a_compaction_leads_with_the_pickup(home) -> None:
    init_db()
    pickup = context_window.write_pickup(SID, "snapshot", "prompt")
    _record(home, 12)
    hooks.handle_hook_stdin("PostToolUse", _tool_call())
    context_window.mark_paused(SID)
    paused_at = (home / "sessions" / SID / "paused").read_text().strip()

    response = hooks.handle_hook_stdin(
        "SessionStart", json.dumps({"session_id": SID, "source": "compact"})
    )
    context = _context(response)
    assert context.startswith("Middle Manager: this session was just compacted.")
    assert (
        f"1. Read this session's pickup file {pickup} (last saved less than a minute ago) in full."
    ) in context
    assert f"a pause notice went out at {paused_at}" in context
    assert "3. Continue from its next steps" in context
    # the figure, stage and pause marker described the window before the compaction
    for name in ("context.json", "stage", "paused"):
        assert not (home / "sessions" / SID / name).exists()

    again = _context(
        hooks.handle_hook_stdin(
            "SessionStart", json.dumps({"session_id": SID, "source": "compact"})
        )
    )
    assert "no pause notice went out before this compaction" in again


def test_session_start_on_a_fresh_session_has_no_resume_steps(home) -> None:
    init_db()
    context_window.write_pickup(SID, "snapshot", "prompt")
    response = hooks.handle_hook_stdin(
        "SessionStart", json.dumps({"session_id": SID, "source": "startup"})
    )
    assert "just compacted" not in (_context(response) or "")


def test_a_session_is_never_told_to_act_on_another_sessions_pickup(home) -> None:
    init_db()
    old = "11111111-2222-3333-4444-555555555555"
    pickup = context_window.write_pickup(old, "snapshot", "prompt")
    context_window.mark_paused(old)
    context = _context(
        hooks.handle_hook_stdin("SessionStart", json.dumps({"session_id": SID, "source": "clear"}))
    )
    assert context.startswith(
        "Middle Manager: this session was just cleared and has no pickup file of its own."
    )
    assert (
        f"A pickup from session {old}, last saved less than a minute ago, is at {pickup}; "
        "read it only if you are continuing that work."
    ) in context
    for imperative in ("Before any other work", "Read", "resume notice", "Continue"):
        assert imperative not in context
    assert "pause notice" not in context  # the other session's marker is not this one's
    assert (home / "sessions" / old / "paused").exists()

    # a compaction with no pickup of its own: the same, and its own pause is reported
    third = "99999999-8888-7777-6666-555555555555"
    context_window.mark_paused(third)
    paused_at = (home / "sessions" / third / "paused").read_text().strip()
    context = _context(
        hooks.handle_hook_stdin(
            "SessionStart", json.dumps({"session_id": third, "source": "compact"})
        )
    )
    assert "this session was just compacted and has no pickup file of its own" in context
    assert f"this session sent a pause notice (at {paused_at})" in context
    assert "no pause notice went out" not in context
    assert "Before any other work" not in context and "Send" not in context


def test_mm_context_pause_show_and_unpause(home, capsys) -> None:
    _record(home, 14)
    assert cli.main(["context", "pause"]) == 0  # the most recently recorded session
    assert f"pause marker set for session {SID}" in capsys.readouterr().out
    assert cli.main(["context", "show", "--session", SID]) == 0
    shown = capsys.readouterr().out
    assert "14% left (status line" in shown and "pause notice: went out at" in shown
    assert cli.main(["context", "unpause", "--session", SID]) == 0
    assert "cleared" in capsys.readouterr().out
    assert not (home / "sessions" / SID / "paused").exists()


# --------------------------------------------------------------------------- #
# The status line: never taken over, a line added only on request


def _launcher(root: Path, *, started: Path | None = None) -> None:
    """A bin/mm for the installation under test that runs this checkout's mm.

    With ``started``, each start also appends a line to that file, so a test can tell
    whether the status line started mm at all.
    """
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = bin_dir / "mm"
    note = f'echo started >> "{started}"\n' if started else ""
    launcher.write_text(f'#!/bin/sh\n{note}exec "{sys.executable}" -m middle_manager "$@"\n')
    launcher.chmod(0o755)


def _user_settings(command: str) -> Path:
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"theme": "dark", "statusLine": {"type": "command", "command": command}})
    )
    return path


_SCRIPT = (
    "#!/usr/bin/env bash\n"
    "# the user's own status line\n"
    "input=$(cat)\n"
    "model=$(printf '%s' \"$input\" | python3 -c "
    '\'import json,sys; print(json.load(sys.stdin)["model"]["display_name"])\')\n'
    'echo "[$model] all mine"\n'
)


def _run(script: Path, payload: dict, home: Path) -> str:
    env = {**os.environ, "MM_HOME": str(home), "PYTHONPATH": str(ROOT / "src")}
    done = subprocess.run(
        ["bash", str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return done.stdout


def _wait_for(predicate, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_setup_leaves_the_users_status_line_alone_by_default(home, tmp_path) -> None:
    script = tmp_path / "status.sh"
    script.write_text(_SCRIPT)
    settings = _user_settings(f"bash {script}")
    before = settings.read_text()

    result = statusline.install()
    assert result.status == statusline.ADDABLE and not result.recording
    assert "is left as it is" in result.detail and "estimated" in result.detail
    assert "mm setup --statusline" in result.detail
    assert result.line == statusline.record_line("input")
    assert script.read_text() == _SCRIPT
    assert settings.read_text() == before
    # a user-level status line exists, so the local setting would hide it: none is set
    assert not (home.parent / ".claude" / "settings.local.json").exists()


def test_statusline_opt_in_adds_one_line_and_the_output_passes_through(home, tmp_path) -> None:
    _launcher(home.parent)
    script = tmp_path / "status.sh"
    script.write_text(_SCRIPT)
    settings = _user_settings(f"bash {script}")
    payload = _status_line(33, where=home.parent)
    before = _run(script, payload, home)

    result = statusline.install(edit_script=True)
    assert result.status == statusline.ADDED
    assert Path(result.backup).read_text() == _SCRIPT
    assert str(script) in result.detail and result.line
    lines = script.read_text().splitlines()
    assert lines[2] == "input=$(cat)"
    assert lines[3] == result.line
    assert lines[3].endswith(f"# {statusline.MARKER} {home.parent}")
    assert json.loads(settings.read_text())["statusLine"]["command"] == f"bash {script}"

    assert _run(script, payload, home) == before == "[Opus] all mine\n"
    assert _wait_for(lambda: context_window.recorded(SID) is not None)
    assert context_window.recorded(SID)["remaining_percentage"] == 33

    again = statusline.install(edit_script=True)
    assert again.status == statusline.RECORDING and again.recording
    assert script.read_text().count(statusline.MARKER) == 1


def test_the_added_line_starts_no_mm_for_a_session_outside_the_installation(home, tmp_path) -> None:
    started = tmp_path / "started.log"
    _launcher(home.parent, started=started)
    script = tmp_path / "status.sh"
    script.write_text(_SCRIPT)
    _user_settings(f"bash {script}")
    statusline.install(edit_script=True)

    outside = _status_line(33, where=Path("/elsewhere/another-project"))
    sibling = _status_line(33, where=Path(f"{home.parent}-sibling"))  # shares a prefix
    assert _run(script, outside, home) == "[Opus] all mine\n"
    assert _run(script, sibling, home) == "[Opus] all mine\n"
    time.sleep(0.5)
    assert not started.exists()

    inside = _status_line(33, where=home.parent / "sub" / "dir")
    assert _run(script, inside, home) == "[Opus] all mine\n"
    assert _wait_for(started.exists)


@pytest.mark.serial
def test_the_added_line_never_fails_or_delays_the_status_line(home, tmp_path) -> None:
    bin_dir = home.parent / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    slow = bin_dir / "mm"
    slow.write_text("#!/bin/sh\nsleep 5\nexit 3\n")  # a broken, slow mm
    slow.chmod(0o755)
    script = tmp_path / "status.sh"
    script.write_text("#!/usr/bin/env bash\nset -e\ninput=$(cat)\necho fine\n")
    _user_settings(f"bash {script}")
    statusline.install(edit_script=True)

    began = time.monotonic()
    assert _run(script, _status_line(33, where=home.parent), home) == "fine\n"
    assert time.monotonic() - began < 3


@pytest.mark.integration
def test_two_installations_each_add_and_recognise_their_own_line(
    home, tmp_path, monkeypatch
) -> None:
    script = tmp_path / "status.sh"
    script.write_text(_SCRIPT)
    _user_settings(f"bash {script}")
    first = statusline.install(edit_script=True)
    assert first.status == statusline.ADDED

    other = tmp_path / "second-install"
    _launcher(other)
    monkeypatch.setenv("MM_CHECKOUT", str(other))
    state = statusline.inspect()
    assert state.status == statusline.ADDABLE and not state.recording
    assert "[estimate only]" in doctor.render_text(doctor.collect())

    second = statusline.install(edit_script=True)
    assert second.status == statusline.ADDED
    text = script.read_text()
    assert f"# {statusline.MARKER} {home.parent}\n" in text
    assert f"# {statusline.MARKER} {other}\n" in text
    assert statusline.inspect().recording
    monkeypatch.setenv("MM_CHECKOUT", str(home.parent))
    assert statusline.inspect().recording


def test_a_status_line_mm_cannot_edit_is_left_alone_with_the_line_to_add(home, tmp_path) -> None:
    settings = _user_settings("jq -r '.model.display_name'")
    before = settings.read_text()
    result = statusline.install(edit_script=True)
    assert result.status == statusline.MANUAL
    assert "context record" in result.line and "estimated" in result.detail
    assert settings.read_text() == before

    script = tmp_path / "reads-differently.sh"
    script.write_text("#!/bin/sh\nread -r line\necho hi\n")
    _user_settings(f"sh {script}")
    assert statusline.install(edit_script=True).status == statusline.MANUAL
    assert script.read_text() == "#!/bin/sh\nread -r line\necho hi\n"

    _user_settings("/other/install/bin/mm context statusline")  # another installation's own
    assert statusline.install(edit_script=True).status == statusline.MANUAL


def test_with_no_status_line_anywhere_setup_sets_mms_own_and_keeps_local_settings(
    home,
) -> None:
    local = home.parent / ".claude" / "settings.local.json"
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}))

    result = statusline.install()
    assert result.status == statusline.INSTALLED
    data = json.loads(local.read_text())
    assert data["permissions"] == {"allow": ["Bash(ls:*)"]}
    assert data["statusLine"]["command"].endswith("bin/mm context statusline")
    assert statusline.inspect().recording

    local.write_text("{ not json")
    other = home.parent / ".claude" / "settings.json"
    other.write_text("{}")
    assert statusline.install().status == statusline.MANUAL
    assert local.read_text() == "{ not json"


def test_a_project_status_line_also_stops_mm_setting_its_own(home) -> None:
    project = home.parent / ".claude" / "settings.json"
    project.parent.mkdir(parents=True)
    project.write_text(json.dumps({"statusLine": {"type": "command", "command": "echo hi"}}))
    assert statusline.install().status == statusline.MANUAL
    assert not (home.parent / ".claude" / "settings.local.json").exists()


# --------------------------------------------------------------------------- #
# Install wiring


def _claude_only() -> dict:
    harness = {
        "name": "claude",
        "kind": "harness",
        "path": "/usr/bin/claude",
        "version": "1.0.0",
        "authenticated": True,
        "available": True,
        "detail": "",
    }
    return {"harnesses": [harness], "requirements": [], "companions": []}


def _committed(path: str, root: Path = ROOT) -> dict:
    """The file as the tree's HEAD commits it, whatever a local edit has made of it.

    `mm setup` writes a person's own status line into the checkout's
    .claude/settings.json, so the working copy is theirs; what the repository
    wires is what it commits. HEAD is read only when ``root`` is itself the top of
    a repository: git looks no higher than ``root`` (the ceiling is its parent), so
    a tree that is not a repository (an exported copy) never reads the file of a
    repository around it. Such a tree has only the file on disk, and that is read.
    """
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)}

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=False, env=env
        )

    top = git("rev-parse", "--show-toplevel")
    if top.returncode == 0 and Path(top.stdout.strip()).resolve() == root.resolve():
        shown = git("show", f"HEAD:{path}")
        shown.check_returncode()
        return json.loads(shown.stdout)
    return json.loads((root / path).read_text())


def test_the_committed_file_is_heads_in_a_repository_and_the_disks_anywhere_else(
    tmp_path,
) -> None:
    from conftest import make_git_repo

    def write(root: Path, value: str) -> None:
        (root / ".claude").mkdir(parents=True, exist_ok=True)
        (root / ".claude" / "settings.json").write_text(json.dumps({"from": value}))

    def git(root: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    # A repository: HEAD's version, not the local edit.
    repo = Path(make_git_repo(tmp_path / "repo"))
    write(repo, "head")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "settings")
    write(repo, "local edit")
    assert _committed(".claude/settings.json", repo) == {"from": "head"}

    # A plain folder: the file on disk.
    plain = tmp_path / "plain"
    write(plain, "disk")
    assert _committed(".claude/settings.json", plain) == {"from": "disk"}

    # A folder inside another repository: its own file, never the outer one's.
    inner = repo / "exported"
    write(inner, "inner disk")
    assert _committed(".claude/settings.json", inner) == {"from": "inner disk"}


def test_the_repository_wires_every_hook_for_both_harnesses() -> None:
    settings = _committed(".claude/settings.json")
    claude = settings["hooks"]
    for event, argument in harness_hooks.CLAUDE_EVENTS.items():
        commands = [h["command"] for e in claude[event] for h in e["hooks"]]
        assert f"./bin/mm hook {argument}" in commands, event
    assert "statusLine" not in settings
    codex = _committed(".codex/hooks.json")["hooks"]
    for event, argument in harness_hooks.CODEX_EVENTS.items():
        commands = [h["command"] for e in codex[event] for h in e["hooks"]]
        assert any(c.endswith(f'bin/mm" hook {argument}') for c in commands), event


def test_setup_merges_missing_hooks_and_keeps_the_users_own(home) -> None:
    settings = home.parent / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    own = {"type": "command", "command": "./scripts/lint-on-save.sh"}
    settings.write_text(
        json.dumps(
            {
                "model": "opus",
                "hooks": {
                    "PostToolUse": [{"matcher": "Write", "hooks": [own]}],
                    "SessionStart": [
                        {"hooks": [{"type": "command", "command": "./bin/mm hook session-start"}]}
                    ],
                },
            }
        )
    )
    results = {r["harness"]: r for r in harness_hooks.ensure()}
    assert set(results["claude"]["added"]) == {
        "Stop",
        "SessionEnd",
        "PostToolUse",
        "UserPromptSubmit",
        "PreCompact",
    }
    data = json.loads(settings.read_text())
    assert data["model"] == "opus"
    assert data["hooks"]["PostToolUse"][0] == {"matcher": "Write", "hooks": [own]}
    assert len(data["hooks"]["SessionStart"]) == 1
    assert all(r.get("added") == [] for r in harness_hooks.ensure())

    settings.write_text("{ broken")
    assert {r["harness"]: r for r in harness_hooks.ensure()}["claude"]["error"] == "unreadable"
    assert settings.read_text() == "{ broken"


@pytest.mark.integration
def test_mm_setup_wires_hooks_and_status_line_and_doctor_lists_them(
    home, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(wizard, "discover", _claude_only)
    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
    out = capsys.readouterr().out
    assert (
        "hooks: added SessionStart, Stop, SessionEnd, PostToolUse, UserPromptSubmit, PreCompact"
        in out
    )
    assert "status line: set mm's own status line" in out

    report = doctor.render_text(doctor.collect())
    assert "Low-context handoff:" in report
    assert "hand off at 40% of context left, pause at 15%" in report
    assert "claude   [ok] hooks: SessionStart, Stop, SessionEnd, PostToolUse" in report
    assert "status   [recording] mm's own status line" in report


@pytest.mark.integration
def test_setup_edits_a_users_status_line_only_with_statusline(
    home, monkeypatch, capsys, tmp_path
) -> None:
    monkeypatch.setattr(wizard, "discover", _claude_only)
    script = tmp_path / "status.sh"
    script.write_text("#!/bin/bash\ninput=$(cat)\necho hi\n")
    _user_settings(f"bash {script}")

    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
    out = capsys.readouterr().out
    assert "is left as it is" in out and statusline.record_line("input") in out
    assert script.read_text() == "#!/bin/bash\ninput=$(cat)\necho hi\n"
    report = doctor.render_text(doctor.collect())
    assert "status   [estimate only]" in report
    assert statusline.record_line("input") in report

    assert cli.main(["setup", "--non-interactive", "--skip-tools", "--statusline"]) == 0
    out = capsys.readouterr().out
    assert f"added one line to {script}" in out
    assert statusline.record_line("input") in out
    assert statusline.record_line("input") in script.read_text()
    assert "status   [recording]" in doctor.render_text(doctor.collect())


# --------------------------------------------------------------------------- #
# Where setup writes: the checkout, never the home folder


def _scratch_home(tmp_path: Path, monkeypatch) -> Path:
    """A scratch HOME with MM_HOME directly under it, and Claude Code's default
    config folder (``~/.claude``) in it: what an explicit ``MM_HOME=$HOME/.mm`` gives."""
    scratch = tmp_path / "home"
    scratch.mkdir()
    monkeypatch.setenv("HOME", str(scratch))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("MM_HOME", str(scratch / ".mm"))
    monkeypatch.setattr(wizard, "discover", _claude_only)
    assert Path.home() == scratch
    return scratch


def test_setup_writes_into_the_checkout_never_beside_mm_home(tmp_path, monkeypatch, capsys) -> None:
    scratch = _scratch_home(tmp_path, monkeypatch)
    checkout = tmp_path / "checkout"
    _launcher(checkout)
    monkeypatch.setenv("MM_CHECKOUT", str(checkout))

    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
    out = capsys.readouterr().out
    assert not (scratch / ".claude").exists() and not (scratch / ".codex").exists()
    for written in (
        checkout / ".claude" / "settings.json",
        checkout / ".codex" / "hooks.json",
        checkout / ".claude" / "settings.local.json",
    ):
        assert written.exists() and str(written) in out  # each file changed is named
    assert "hooks: added SessionStart" in out


def test_setup_refuses_when_the_checkout_is_the_home_folder(tmp_path, monkeypatch, capsys) -> None:
    scratch = _scratch_home(tmp_path, monkeypatch)
    _launcher(scratch)  # a bin/mm in the home folder does not make it a checkout
    monkeypatch.setenv("MM_CHECKOUT", str(scratch))

    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
    err = capsys.readouterr().err
    assert "hooks and status line: not set up:" in err and "home folder" in err
    assert not (scratch / ".claude").exists() and not (scratch / ".codex").exists()
    assert statusline.install().status == statusline.MANUAL
    assert not (scratch / ".claude").exists()


def test_setup_refuses_a_folder_without_bin_mm(home, tmp_path, monkeypatch) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("MM_CHECKOUT", str(plain))
    [result] = harness_hooks.ensure()
    assert result["error"] == "refused" and "holds no bin/mm" in result["detail"]
    assert statusline.install().status == statusline.MANUAL
    assert list(plain.iterdir()) == []


def test_the_checkout_is_found_from_the_package_not_from_mm_home(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("MM_CHECKOUT")
    monkeypatch.setenv("MM_HOME", str(tmp_path / "elsewhere" / ".mm"))
    assert paths.checkout() == ROOT
    assert harness_hooks.hook_files()[0].path == ROOT / ".claude" / "settings.json"
    assert statusline.launcher() == ROOT / "bin" / "mm"


def test_a_settings_file_setup_cannot_write_is_named_and_left_as_it_is(
    home, monkeypatch, capsys, tmp_path
) -> None:
    monkeypatch.setattr(wizard, "discover", _claude_only)
    claude = home.parent / ".claude"
    claude.mkdir()
    settings = claude / "settings.json"
    local = claude / "settings.local.json"
    for path in (settings, local):
        path.write_text("{}")
        path.chmod(0o444)
    try:
        assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0
        captured = capsys.readouterr()
        assert f"hooks: could not write {settings} (Permission denied)" in captured.err
        assert f"could not write {local} (Permission denied)" in captured.out
        assert settings.read_text() == "{}" and local.read_text() == "{}"
        assert (home.parent / ".codex" / "hooks.json").exists()  # the rest still set up
    finally:
        for path in (settings, local):
            path.chmod(0o644)


def test_a_status_line_script_in_a_read_only_folder_is_left_as_it_is(home, tmp_path) -> None:
    folder = tmp_path / "scripts"
    folder.mkdir()
    script = folder / "status.sh"
    script.write_text(_SCRIPT)
    _user_settings(f"bash {script}")
    folder.chmod(0o555)  # the backup cannot be made beside the script
    try:
        result = statusline.install(edit_script=True)
        assert result.status == statusline.MANUAL and not result.recording
        assert "could not write" in result.detail and "Permission denied" in result.detail
        assert result.line == statusline.record_line("input")
        assert script.read_text() == _SCRIPT
    finally:
        folder.chmod(0o755)
