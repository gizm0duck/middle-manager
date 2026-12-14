"""The PR URL `mm deliver` records is the pull request's, never the tool's last line.

Delivering #72 on 2026-09-07 printed `PR: Run gh-axi pr checks 72 -R ... to
monitor CI` and persisted that help line as ``pr_url`` (issue #73): ``gh-axi``
prints a structured record followed by suggestions, and delivery took stdout's
last line on faith. No live GitHub call is made here — the tool is a stub.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from middle_manager import delivery, repos
from middle_manager.cli import main
from middle_manager.delivery import PullRequestNotOpened, deliver, extract_pr_url
from middle_manager.review import record_review
from middle_manager.state import init_db
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer

PR = "https://github.com/gizm0duck/middle-manager/pull/72"

GH_AXI_CREATE = f"""created{{number,url}}:
  number: 72
  url: {PR}
help[1]:
  Run `gh-axi pr checks 72 -R gizm0duck/middle-manager` to monitor CI
"""

GH_ALREADY_EXISTS = f"""a pull request for branch "mm/task-1-x" into branch "main" already exists:
{PR}
"""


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


@pytest.fixture
def approved_task(server, source_repo) -> int:
    _srv, client = server
    added = repos.add_repo(source_repo)
    resp = client.dispatch_task(repo=added.name, title="do work", instructions="")
    deadline = time.monotonic() + 15
    while client.task_status(resp["task_id"])["task"]["status"] != "worker_done":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    record_review(resp["task_id"], "approved")
    return resp["task_id"]


def _stub_tool(monkeypatch, tool: str, responses: dict[str, tuple[int, str, str]]):
    """Answer `pr create` and `pr list` from a table; every other argv runs for real."""
    calls: list[list[str]] = []
    real_run = delivery._run

    def fake_run(argv, cwd=None):
        if argv and argv[0] == tool:
            calls.append(argv)
            rc, out, err = responses[argv[2]]
            return subprocess.CompletedProcess(argv, rc, out, err)
        return real_run(argv, cwd)

    monkeypatch.setattr(delivery, "_pr_tool", lambda: tool)
    monkeypatch.setattr(delivery, "_run", fake_run)
    return calls


def _delivered_event(task_id: int) -> dict:
    row = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = 'delivered' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        )
        .fetchone()
    )
    return json.loads(row["payload"])


def test_extract_pr_url_finds_the_url_and_nothing_else() -> None:
    assert extract_pr_url(PR + "\n") == PR
    assert extract_pr_url(GH_AXI_CREATE) == PR
    assert extract_pr_url(GH_ALREADY_EXISTS) == PR
    assert extract_pr_url(f"see `{PR}` now") == PR
    assert extract_pr_url("Run `gh-axi pr checks 72` to monitor CI") is None
    assert extract_pr_url("https://github.com/o/r/issues/5") is None
    assert extract_pr_url("") is None
    assert extract_pr_url(None) is None


@pytest.mark.integration
def test_plain_gh_output_is_the_url_itself(monkeypatch, approved_task) -> None:
    _stub_tool(monkeypatch, "/usr/bin/gh", {"create": (0, PR + "\n", "")})
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR
    assert result.pr_exists is True
    assert result.note == "pushed; PR opened"
    assert _delivered_event(approved_task)["pr_url"] == PR
    # Prune trusts only a head this harness pushed (see worktree.reclaim.merged_heads).
    assert _delivered_event(approved_task)["pushed"] is True


@pytest.mark.integration
def test_structured_output_with_trailing_help_yields_the_url_not_the_help(
    monkeypatch, approved_task
) -> None:
    calls = _stub_tool(monkeypatch, "/x/gh-axi", {"create": (0, GH_AXI_CREATE, "")})
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR
    assert "monitor CI" not in (result.pr_url or "")
    # The URL was in the output; no follow-up lookup was needed.
    assert [c[2] for c in calls] == ["create"]


@pytest.mark.integration
def test_success_without_a_readable_url_is_looked_up_by_branch(monkeypatch, approved_task):
    calls = _stub_tool(
        monkeypatch,
        "/usr/bin/gh",
        {"create": (0, "Creating pull request...\n", ""), "list": (0, PR + "\n", "")},
    )
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR
    assert result.pr_exists is True
    lookup = [c for c in calls if c[2] == "list"][0]
    assert lookup[3:7] == ["--head", result.branch, "--state", "open"]
    assert "--json" in lookup  # plain gh is asked for machine-readable output


@pytest.mark.integration
def test_success_and_a_failed_lookup_is_reported_as_created_with_unknown_url(
    monkeypatch, approved_task
) -> None:
    _stub_tool(
        monkeypatch,
        "/x/gh-axi",
        {"create": (0, "created but nothing parseable\n", ""), "list": (1, "", "boom")},
    )
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url is None
    assert result.pr_exists is True  # created: retrying creation would be a duplicate
    assert "could not be read" in result.note
    assert "do not create another" in result.note
    event = _delivered_event(approved_task)
    assert event["pr_url"] is None and event["pr_exists"] is True


@pytest.mark.integration
def test_retry_against_an_existing_pr_records_it_instead_of_failing(monkeypatch, approved_task):
    _stub_tool(monkeypatch, "/usr/bin/gh", {"create": (1, "", GH_ALREADY_EXISTS)})
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR
    assert result.pr_exists is True
    assert "already open" in result.note


def _status(task_id: int) -> str:
    return init_db().execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]


def _delivered_events(task_id: int) -> int:
    return (
        init_db()
        .execute("SELECT COUNT(*) FROM events WHERE task_id = ? AND kind = 'delivered'", (task_id,))
        .fetchone()[0]
    )


@pytest.mark.integration
def test_a_genuine_creation_failure_is_not_a_delivery(monkeypatch, approved_task) -> None:
    """No pull request means nothing a person can merge: the task stays where it was."""
    _stub_tool(monkeypatch, "/usr/bin/gh", {"create": (1, "", "GraphQL: something broke")})
    with pytest.raises(PullRequestNotOpened) as exc:
        deliver(approved_task, push=True, open_pr=True)
    assert "PR creation failed: GraphQL: something broke" in str(exc.value)
    assert f"mm deliver {approved_task}" in str(exc.value)
    assert _status(approved_task) == "worker_done"
    assert _delivered_events(approved_task) == 0

    # The same command is the retry, and it delivers once the pull request opens.
    _stub_tool(monkeypatch, "/usr/bin/gh", {"create": (0, PR + "\n", "")})
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR
    assert _status(approved_task) == "delivered"


@pytest.mark.integration
def test_no_pr_tool_is_not_a_delivery_and_the_cli_exits_non_zero(
    monkeypatch, approved_task, capsys
) -> None:
    monkeypatch.setattr(delivery, "_pr_tool", lambda: None)
    assert main(["deliver", str(approved_task)]) == 1
    err = capsys.readouterr().err
    assert "delivery incomplete" in err
    assert "no gh/gh-axi found, PR not opened" in err
    assert _status(approved_task) == "worker_done"
    assert _delivered_events(approved_task) == 0


@pytest.mark.integration
def test_no_pr_asked_for_is_still_a_delivery(monkeypatch, approved_task) -> None:
    monkeypatch.setattr(delivery, "_pr_tool", lambda: None)
    result = deliver(approved_task, push=True, open_pr=False)
    assert result.pr_url is None
    assert _status(approved_task) == "delivered"


GH_CUT = (delivery.git_door.CUT_EXIT, "", "gh did not answer within 300 seconds")


@pytest.mark.integration
def test_a_cut_create_whose_pull_request_opened_is_found_by_branch(monkeypatch, approved_task):
    """Cut at its limit, the forge may have opened the pull request all the same."""
    calls = _stub_tool(monkeypatch, "/usr/bin/gh", {"create": GH_CUT, "list": (0, PR + "\n", "")})
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR and result.pr_exists is True
    assert [c[2] for c in calls] == ["create", "list"]
    assert _delivered_events(approved_task) == 1


@pytest.mark.integration
def test_the_rerun_after_a_cut_create_finds_the_pull_request_and_opens_no_second(
    monkeypatch, approved_task
):
    """The forge did not answer the lookup either: the rerun records the one that opened."""
    _stub_tool(monkeypatch, "/usr/bin/gh", {"create": GH_CUT, "list": (0, "", "")})
    with pytest.raises(PullRequestNotOpened, match="did not answer"):
        deliver(approved_task, push=True, open_pr=True)
    assert _status(approved_task) == "worker_done"

    calls = _stub_tool(monkeypatch, "/usr/bin/gh", {"create": (1, "", GH_ALREADY_EXISTS)})
    result = deliver(approved_task, push=True, open_pr=True)
    assert result.pr_url == PR and result.pr_exists is True
    assert "already open" in result.note
    assert [c[2] for c in calls] == ["create"]
    assert _delivered_events(approved_task) == 1
