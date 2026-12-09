"""A worker turn has a time limit; a hung worker no longer holds its slot forever.

To-do 932 (B12): nothing ever stopped a worker that hung, so it held a slot until
someone noticed. The ruling: the limit is per turn, counted from that turn's
launch; 4 hours by default, set in config (`[health] turn_limit`) and per dispatch
(`mm dispatch --time-limit`); 0 or missing means the default and only "none" means
no limit. At the limit the worker is interrupted (and killed if it will not stop),
the turn's ordinary end runs (auto-commit, push gate, verdict), and the task lands
`worker_stopped` with "ran N h, over the limit": resumable, never `failed`, said
once by the heartbeat.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import cli, config, repos, turn_end, watch
from middle_manager.state import init_db, store
from middle_manager.supervisor import runner
from middle_manager.supervisor.core import Supervisor, SupervisorError


def _wait_for(predicate, timeout: float = 30.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _status(task_id: int) -> str:
    return store.get_task(init_db(), task_id)["status"]


def _events(task_id: int, kind: str) -> list[dict]:
    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id",
            (task_id, kind),
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


#: The events a turn's end writes, one per turn, after its status.
_TURN_ENDS = ("worker_done", turn_end.WORKER_STOPPED, "question", "error")


def _settled(task_id: int, turns: int = 1) -> bool:
    """``turns`` turns of the task have ended and been said, and no runner is live."""
    conn = init_db()
    marks = ",".join("?" for _ in _TURN_ENDS)
    ended = conn.execute(
        f"SELECT COUNT(*) FROM events WHERE task_id = ? AND kind IN ({marks})",
        (task_id, *_TURN_ENDS),
    ).fetchone()[0]
    live = conn.execute(
        "SELECT COUNT(*) FROM runners WHERE task_id = ? AND status IN ('starting','running')",
        (task_id,),
    ).fetchone()[0]
    return ended >= turns and not live and _status(task_id) not in ("requested", "in_progress")


def _save_config(**health) -> None:
    cfg = config.MMConfig()
    for key, value in health.items():
        setattr(cfg.health, key, value)
    config.save_config(cfg)


@pytest.fixture
def repo(mm_home, source_repo) -> str:
    return repos.add_repo(source_repo).name


# --------------------------------------------------------------------------- #
# What a limit is
# --------------------------------------------------------------------------- #


def test_a_limit_is_a_duration_zero_or_nothing_is_the_default_and_only_none_is_no_limit() -> None:
    four_hours = 4 * 3600.0
    for default in (None, "", 0, 0.0, "0", "0h", "0m"):
        assert config.parse_turn_limit(default) == four_hours
    assert config.parse_turn_limit(6) == 6 * 3600
    assert config.parse_turn_limit(1.5) == 1.5 * 3600
    assert config.parse_turn_limit("6h") == 6 * 3600
    assert config.parse_turn_limit("2") == 2 * 3600
    assert config.parse_turn_limit("90m") == 90 * 60
    assert config.parse_turn_limit("90min") == 90 * 60
    assert config.parse_turn_limit("45s") == 45
    assert config.parse_turn_limit("none") is None
    assert config.parse_turn_limit(" None ") is None
    for nonsense in ("off", "never", "-1", -1, "soon", "4d", True, "inf", float("nan"), [4]):
        with pytest.raises(config.ConfigError):
            config.parse_turn_limit(nonsense)
    # A task's own 0 falls back to whatever the caller says is configured.
    assert config.parse_turn_limit("0", default=None) is None
    assert config.parse_turn_limit("0", default=60.0) == 60.0
    assert config.describe_duration(4 * 3600) == "4 h"
    assert config.describe_duration(5400) == "1.5 h"
    assert config.describe_duration(90) == "1.5 min"
    assert config.describe_duration(2) == "2 s"


def test_the_configured_limit_defaults_to_four_hours_and_is_validated(mm_home) -> None:
    assert config.turn_limit_seconds() == 4 * 3600  # no config at all
    _save_config()
    assert config.load_config().health.turn_limit == "4h"
    assert config.turn_limit_seconds() == 4 * 3600
    _save_config(turn_limit=0)
    assert config.turn_limit_seconds() == 4 * 3600
    _save_config(turn_limit="none")
    assert config.turn_limit_seconds() is None
    bad = config.MMConfig()
    bad.health.turn_limit = "off"
    with pytest.raises(config.ConfigError, match="health.turn_limit"):
        bad.validate()


def test_mm_config_health_sets_the_turn_limit_and_refuses_nonsense(mm_home, capsys) -> None:
    _save_config()
    assert cli.main(["config", "health", "--turn-limit", "90m"]) == 0
    assert "stop a worker turn after 1.5 h" in capsys.readouterr().out
    assert config.turn_limit_seconds() == 90 * 60
    assert cli.main(["config", "health", "--turn-limit", "none"]) == 0
    assert "stop a worker turn after no limit (none)" in capsys.readouterr().out
    with pytest.raises(SystemExit) as refused:
        cli.main(["config", "health", "--turn-limit", "forever"])
    assert refused.value.code == 2
    assert config.turn_limit_seconds() is None  # unchanged


@pytest.mark.integration
def test_dispatch_takes_a_limit_of_its_own_and_refuses_nonsense_creating_nothing(
    repo, capsys
) -> None:
    from middle_manager.supervisor.server import SupervisorServer

    supervisor = Supervisor()
    with pytest.raises(SupervisorError, match="--time-limit"):
        supervisor.dispatch_task(repo=repo, title="t", instructions="HOLD:1", time_limit="soon")
    assert init_db().execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0

    server = SupervisorServer(socket_path="/tmp/mm-unused.sock")
    resp = server._dispatch(
        {
            "cmd": "dispatch_task",
            "repo": repo,
            "title": "t",
            "instructions": "quick",
            "provider": "fake",
            "time_limit": "6h",
        }
    )
    assert resp["ok"], resp
    assert store.get_task_env(init_db(), resp["task_id"], runner.TURN_LIMIT_KEY) == "6h"
    assert runner.turn_limit_for(init_db(), resp["task_id"]) == 6 * 3600
    _wait_for(lambda: _settled(resp["task_id"]), what="the turn to end")

    with pytest.raises(SystemExit) as refused:
        cli.main(["dispatch", "--repo", repo, "--title", "t", "--time-limit", "forever"])
    assert refused.value.code == 2
    err = capsys.readouterr().err
    assert "argument --time-limit" in err and "none" in err


# --------------------------------------------------------------------------- #
# A turn over its limit
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_turn_over_its_limit_is_stopped_committed_and_resumable_and_said_once(
    repo, monkeypatch
) -> None:
    monkeypatch.setattr(watch, "_run_gh", lambda *a, **k: (127, ""))
    supervisor = Supervisor()
    launched = time.monotonic()
    task_id = supervisor.dispatch_task(
        repo=repo, title="hangs", instructions="PARTIAL HOLD:60", time_limit="2s"
    )["task_id"]
    _wait_for(lambda: _settled(task_id), what="the limit to stop the turn")
    assert time.monotonic() - launched >= 2.0

    assert _status(task_id) == turn_end.WORKER_STOPPED
    stopped = _events(task_id, turn_end.WORKER_STOPPED)
    assert len(stopped) == 1
    assert stopped[0]["over_limit"] == "ran 2 s, over the limit"
    assert stopped[0]["reasons"][0] == "ran 2 s, over the limit"
    assert "ran 2 s, over the limit" in stopped[0]["summary"]
    assert "ran 2 s, over the limit" in stopped[0]["resume_message"]
    assert not _events(task_id, "error")  # a stop, not a failure
    # The end of turn still ran: the work so far is committed on the task's branch.
    autocommit = _events(task_id, "autocommit")
    assert len(autocommit) == 1 and autocommit[0]["committed"] == ["mm-fake-partial.txt"]
    task = store.get_task(init_db(), task_id)
    shown = subprocess.run(
        ["git", "-C", task["worktree_path"], "show", "--stat", "--format=%s", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "mm-fake-partial.txt" in shown and "over the limit" in shown

    # The heartbeat says it on one tick, and not on the next.
    first = watch.tick(init_db(), since_event_id=0, announce=False)
    assert first["over_limit"] == [
        f"task {task_id} ran 2 s, over the limit, so its turn was stopped (`mm resume {task_id}`)"
    ]
    assert "over time: task" in watch.render(first)
    again = watch.tick(init_db(), since_event_id=first["last_event_id"], announce=False)
    assert again["over_limit"] == []
    assert "over time" not in watch.render(again)

    # Resumable: a resume is a new turn with a new clock.
    supervisor.resume_task(task_id, "finish it")
    _wait_for(lambda: _settled(task_id, turns=2), what="the resumed turn to end")
    assert _status(task_id) == "worker_done"


@pytest.mark.integration
def test_the_configured_limit_applies_and_none_by_name_turns_it_off(repo) -> None:
    _save_config(turn_limit="1s", min_free_gb=0.0)
    supervisor = Supervisor()
    limited = supervisor.dispatch_task(repo=repo, title="hangs", instructions="HOLD:60")
    unlimited = supervisor.dispatch_task(
        repo=repo, title="slow but fine", instructions="HOLD:3", time_limit="none"
    )
    _wait_for(lambda: _settled(limited["task_id"]), what="the limited turn to stop")
    _wait_for(lambda: _settled(unlimited["task_id"]), what="the unlimited turn to finish")
    assert _status(limited["task_id"]) == turn_end.WORKER_STOPPED
    assert _events(limited["task_id"], turn_end.WORKER_STOPPED)[0]["over_limit"] == (
        "ran 1 s, over the limit"
    )
    assert _status(unlimited["task_id"]) == "worker_done"


@pytest.mark.integration
def test_each_turn_has_its_own_clock_from_its_launch(repo) -> None:
    """Two turns that each fit the limit pass, though together they run past it."""
    supervisor = Supervisor()
    launched = time.monotonic()
    task_id = supervisor.dispatch_task(
        repo=repo, title="two turns", instructions="HOLD:2.5", time_limit="4s"
    )["task_id"]
    _wait_for(lambda: _settled(task_id), what="the first turn to end")
    assert _status(task_id) == "worker_done"
    supervisor.resume_task(task_id, "HOLD:2.5")
    _wait_for(lambda: _settled(task_id, turns=2), what="the second turn to end")
    assert time.monotonic() - launched > 4.0
    assert _status(task_id) == "worker_done"
    assert not _events(task_id, turn_end.WORKER_STOPPED)


@pytest.mark.integration
def test_a_worker_that_ignores_the_interrupt_at_its_limit_is_killed(repo, monkeypatch) -> None:
    monkeypatch.setattr(runner, "TURN_LIMIT_GRACE_SECONDS", 1.0)
    supervisor = Supervisor()
    task_id = supervisor.dispatch_task(
        repo=repo, title="hung", instructions="HOLD:60 IGNOREINT", time_limit="1s"
    )["task_id"]
    _wait_for(lambda: _settled(task_id), timeout=20, what="the kill to end the turn")
    assert _status(task_id) == turn_end.WORKER_STOPPED
    assert _events(task_id, turn_end.WORKER_STOPPED)[0]["over_limit"] == "ran 1 s, over the limit"
    assert not _events(task_id, "error")


@pytest.mark.integration
def test_a_turn_already_finishing_at_its_limit_is_left_to_finish(repo) -> None:
    """The worker is done inside the limit; a slow commit hook crosses it. No stop."""
    local = store.get_repo(init_db(), repo)["local_path"]
    hooks = subprocess.run(
        ["git", "-C", local, "rev-parse", "--git-path", "hooks"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    hook = Path(local, hooks)  # an absolute `hooks` stands on its own
    hook.mkdir(parents=True, exist_ok=True)
    (hook / "pre-commit").write_text("#!/bin/sh\nsleep 4\n")
    (hook / "pre-commit").chmod(0o755)

    supervisor = Supervisor()
    task_id = supervisor.dispatch_task(
        repo=repo, title="slow hook", instructions="NOCOMMIT", time_limit="2s"
    )["task_id"]
    _wait_for(lambda: _settled(task_id), what="the turn to be recorded")
    autocommit = _events(task_id, "autocommit")
    assert autocommit and autocommit[0]["committed"], autocommit  # the hook ran, and passed
    assert _status(task_id) == "worker_done"
    assert not _events(task_id, turn_end.WORKER_STOPPED)
