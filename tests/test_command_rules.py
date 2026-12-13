"""The environment's command rules are stated by the runtime, not copied into briefs.

Claude workers run under a tool allowlist that matches one plain command per
call: pipes, `&&`, `;`, inline env assignments and redirection are denied, `cd`
must stand alone, and there is no `gh` — so a Claude worker cannot open a pull
request. Every brief was restating that by hand. Hand-copied rules drift.
"""

from __future__ import annotations

import time

import pytest

from middle_manager import repos
from middle_manager.config import MMConfig, WorkerCeiling, save_config
from middle_manager.providers.base import TaskSpec
from middle_manager.providers.claude import ClaudeAdapter
from middle_manager.providers.codex import CodexAdapter
from middle_manager.providers.command_rules import HEADING, PUSH_HEADING, command_rules
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer


def _spec(provider="claude", **kwargs):
    return TaskSpec(
        task_id=7,
        title="add the endpoint",
        instructions="THE BRIEF BODY",
        worktree_path="/tmp/wt",
        base_sha="abc1234",
        provider=provider,
        **kwargs,
    )


def _prompt(argv: list[str]) -> str:
    """The prompt argument both real adapters place third (`claude -p X`, `codex exec X`)."""
    return argv[2]


# --------------------------------------------------------------------------- #
# One source of truth
# --------------------------------------------------------------------------- #


def test_the_block_states_every_rule():
    text = command_rules("claude", "mm/task-7-abc")
    assert HEADING in text
    for rule in ("|", "&&", ";", "FOO=1 cmd", ">", "cd", "Flagged, not done"):
        assert rule in text
    assert "**Do not push.** Commit your work on `mm/task-7-abc`" in text
    assert "Do not try to open a pull request" in text
    assert "the manager opens the PR from your branch" in text


def test_the_block_tells_the_worker_to_run_the_suite_in_the_foreground():
    """A backgrounded suite dies with the session — task 103 lost a whole turn to it."""
    text = command_rules("claude", "mm/task-7-abc")
    assert "in the foreground" in text
    assert "20 minutes" in text
    assert "never as a background task" in text


def test_the_block_falls_back_to_a_readable_branch_placeholder():
    assert "Commit your work on `<your task branch>`" in command_rules("claude")


def test_no_other_provider_gets_the_shell_rules_but_every_one_is_told_not_to_push():
    """A Codex worker has a real shell, so no shell rules; its own push would still
    go around the secret-file gate, so it reads the push rule (verdict 20, item 5)."""
    for provider in ("codex", "fake"):
        text = command_rules(provider, "mm/task-7")
        assert HEADING not in text
        assert "One command per call" not in text
        assert text.startswith("## " + PUSH_HEADING)
        assert "**Do not push.** Commit your work on `mm/task-7`" in text
        assert not _tells_to_push(text)
    assert "**Do not push.**" in command_rules("claude", "mm/task-7")


# --------------------------------------------------------------------------- #
# The dispatched prompt
# --------------------------------------------------------------------------- #


def test_a_claude_worker_prompt_leads_with_the_rules_then_the_brief():
    prompt = ClaudeAdapter().worker_prompt(_spec(branch="mm/task-7-abc"))
    assert prompt.startswith("## " + HEADING)
    assert "Commit your work on `mm/task-7-abc`" in prompt
    assert prompt.index(HEADING) < prompt.index("THE BRIEF BODY")


def test_the_rules_survive_the_memory_preamble():
    spec = _spec(branch="mm/task-7-abc")
    spec.memory_preamble = "REPO MEMORY"
    prompt = ClaudeAdapter().worker_prompt(spec)
    assert prompt.index(HEADING) < prompt.index("REPO MEMORY") < prompt.index("THE BRIEF BODY")


def test_the_dispatched_claude_argv_carries_the_block():
    argv = ClaudeAdapter().start(_spec(branch="mm/task-7-abc"))
    assert HEADING in _prompt(argv)


def test_the_dispatched_codex_argv_carries_only_the_push_rule():
    argv = CodexAdapter().start(_spec(provider="codex", branch="mm/task-7-abc"))
    prompt = _prompt(argv)
    assert HEADING not in prompt
    assert "Do not try to open a pull request" not in prompt
    assert prompt.startswith("## " + PUSH_HEADING)
    assert "**Do not push.** Commit your work on `mm/task-7-abc`" in prompt
    assert prompt.index(PUSH_HEADING) < prompt.index("THE BRIEF BODY")


def test_a_resumed_claude_turn_does_not_repeat_the_block():
    """The rules were established when the session started; a steer is not a re-brief."""
    spec = _spec(branch="mm/task-7-abc")
    spec.resume_session_id = "sess-1"
    spec.steer_message = "also update the changelog"
    assert HEADING not in " ".join(ClaudeAdapter().resume(spec))


# --------------------------------------------------------------------------- #
# End to end: the supervisor hands the adapter the branch to name
# --------------------------------------------------------------------------- #


@pytest.fixture
def server(mm_home):
    srv = SupervisorServer()
    srv.start_background()
    client = SupervisorClient(srv.socket_path)
    for _ in range(50):
        try:
            if client.ping().get("ok"):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    yield srv, client
    srv.stop()


def _capture_dispatch(server, source_repo, monkeypatch, provider):
    srv, _client = server
    model = "sonnet" if provider == "claude" else "gpt-5-codex"
    save_config(MMConfig(worker=WorkerCeiling(provider, model, "medium")))
    added = repos.add_repo(source_repo)
    captured: list[TaskSpec] = []
    monkeypatch.setattr(
        srv.supervisor, "_run_task", lambda runner, spec, **kw: captured.append(spec)
    )
    srv.supervisor.dispatch_task(
        repo=added.name, title="do it", instructions="THE BRIEF BODY", provider=provider
    )
    assert captured
    return captured[0]


@pytest.mark.integration
def test_dispatch_gives_a_claude_worker_the_rules_naming_its_real_branch(
    server, source_repo, monkeypatch
):
    spec = _capture_dispatch(server, source_repo, monkeypatch, "claude")
    assert spec.branch and spec.branch.startswith("mm/task-")
    prompt = ClaudeAdapter().worker_prompt(spec)
    assert HEADING in prompt
    assert f"Commit your work on `{spec.branch}`" in prompt


@pytest.mark.integration
def test_dispatch_gives_a_codex_worker_only_the_push_rule(server, source_repo, monkeypatch):
    spec = _capture_dispatch(server, source_repo, monkeypatch, "codex")
    prompt = CodexAdapter().worker_prompt(spec)
    assert HEADING not in prompt
    assert f"**Do not push.** Commit your work on `{spec.branch}`" in prompt


def test_the_suite_timeout_is_one_the_claude_tool_allows(monkeypatch) -> None:
    from middle_manager.providers.claude import ClaudeAdapter
    from middle_manager.providers.command_rules import GATE_TIMEOUT_MS

    assert f"{GATE_TIMEOUT_MS} ms" in command_rules("claude", "mm/task-1")
    monkeypatch.delenv("BASH_MAX_TIMEOUT_MS", raising=False)
    assert ClaudeAdapter().child_env()["BASH_MAX_TIMEOUT_MS"] == str(GATE_TIMEOUT_MS)
    monkeypatch.setenv("BASH_MAX_TIMEOUT_MS", str(GATE_TIMEOUT_MS * 2))
    assert ClaudeAdapter().child_env()["BASH_MAX_TIMEOUT_MS"] == str(GATE_TIMEOUT_MS * 2)


# --------------------------------------------------------------------------- #
# Workers never push: every push of a task's branch is mm's, through its gates
# --------------------------------------------------------------------------- #


def _tells_to_push(text: str) -> bool:
    lowered = text.lower()
    return "git push" in lowered or "head:" in lowered or "push your branch" in lowered


@pytest.mark.parametrize("push_hook", [False, True])
@pytest.mark.parametrize("ends_at", ["done", "review"])
def test_no_worker_facing_text_tells_a_worker_to_push(push_hook, ends_at):
    """A worker's own push goes around the secret-file gate; mm pushes instead."""
    from middle_manager import environment, turn_end

    block = environment.render(
        environment.RepoEnvironment(repo="widgets", push_hook_runs_full_suite=push_hook),
        task_id=7,
        evidence_path="/wt/7/.mm-evidence",
        branch="mm/task-7-abc",
        ends_at=ends_at,
    )
    rules = command_rules("claude", "mm/task-7-abc", environment=block)
    prompt = ClaudeAdapter().worker_prompt(_spec(branch="mm/task-7-abc"))
    verdict = turn_end.StopVerdict(stopped=True, reasons=["the turn ended"])
    resumes = [
        verdict.resume_message(),
        verdict.resume_message(pull_request="PR #7"),
        turn_end.hold_push_line("mm/task-7-abc", "PR #7"),
    ]
    for text in [rules, block, prompt, *resumes]:
        assert not _tells_to_push(text), text
    assert "**Do not push.**" in rules
