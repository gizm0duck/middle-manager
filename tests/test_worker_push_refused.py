"""A worker's git refuses to push, and the end of every turn reads the forge.

The suite's forge is a local repository (``source_repo``): every push form here
is exercised without a network, and a refused push is proved by the forge's refs
staying as they were.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import delivery, repos, turn_end, worker_push
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.runner import worker_env
from middle_manager.supervisor.server import SupervisorServer

REFUSED = "mm: a worker does not push"


def _git(path, *args, env=None, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=check, env=env
    )


def _refs(repo) -> str:
    return _git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout


def _events(task_id, kind):
    rows = (
        init_db()
        .execute(
            "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id", (task_id, kind)
        )
        .fetchall()
    )
    return [json.loads(r["payload"]) for r in rows]


# --------------------------------------------------------------------------- #
# The configuration itself, against a local forge
# --------------------------------------------------------------------------- #


@pytest.fixture
def slot(tmp_path, mm_home):
    """A bare "forge", a clone of it with one new commit, and a home of the user's own."""
    forge = tmp_path / "forge.git"
    subprocess.run(["git", "init", "-q", "--bare", str(forge)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(forge), str(work)], check=True, capture_output=True)
    _git(
        work,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "base",
    )
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(
        work,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "the worker's work",
    )
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Somebody Example\n\temail = somebody@example.com\n"
        '[url "ssh://git@example.test/"]\n\tpushInsteadOf = https://example.test/\n'
    )
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
    base.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
    env = worker_env(base, task_id=7, worktree=str(work))
    return forge, work, env


@pytest.mark.parametrize(
    "form",
    [
        ["push", "origin", "HEAD:refs/heads/by-name"],
        ["push", "{forge}", "HEAD:refs/heads/by-path"],
        ["push", "file://{forge}", "HEAD:refs/heads/by-file-url"],
        ["push", "../forge.git", "HEAD:refs/heads/by-relative-path"],
        ["push", "https://example.test/acme/widgets.git", "HEAD:refs/heads/by-https"],
        ["push", "ssh://git@example.test/acme/widgets.git", "HEAD:refs/heads/by-ssh"],
        ["push", "git@example.test:acme/widgets.git", "HEAD:refs/heads/by-scp"],
        ["push", "--mirror", "origin"],
        ["push", "-u", "origin", "HEAD"],
    ],
)
def test_every_push_form_from_a_worker_is_refused_and_the_forge_is_unchanged(slot, form):
    forge, work, env = slot
    before = _refs(forge)
    argv = [part.format(forge=forge) for part in form]

    proc = _git(work, *argv, env=env, check=False)

    assert proc.returncode != 0
    assert REFUSED in proc.stderr, proc.stderr
    assert "mm checks the" in proc.stderr and "pushes it when your turn ends" in proc.stderr
    assert _refs(forge) == before


def test_git_dash_c_from_elsewhere_is_refused_too(slot, tmp_path):
    forge, work, env = slot
    before = _refs(forge)
    proc = subprocess.run(
        ["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/x"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode != 0 and REFUSED in proc.stderr
    assert _refs(forge) == before


def test_fetch_and_the_users_identity_still_work_for_a_worker(slot):
    forge, work, env = slot
    fetched = _git(work, "fetch", "origin", env=env, check=False)
    assert fetched.returncode == 0, fetched.stderr
    assert _git(work, "config", "user.name", env=env).stdout.strip() == "Somebody Example"


def test_the_same_push_without_the_worker_configuration_lands(slot):
    """The refusal is the configuration's doing: the supervisor's own push goes through."""
    forge, work, env = slot
    plain = {k: v for k, v in env.items() if k != "GIT_CONFIG_GLOBAL"}
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/by-the-supervisor", env=plain)
    assert "refs/heads/by-the-supervisor" in _refs(forge)


def test_a_users_own_push_rewrite_does_not_win_over_the_refusal(slot):
    forge, work, env = slot
    proc = _git(
        work, "push", "https://example.test/acme/widgets.git", "HEAD:x", env=env, check=False
    )
    assert REFUSED in proc.stderr, "the user's longer pushInsteadOf would otherwise win"


def test_the_configuration_includes_the_users_global_files_and_lives_under_the_home(slot, mm_home):
    _forge, _work, env = slot
    path = Path(env["GIT_CONFIG_GLOBAL"])
    assert path == worker_push.config_path(7)
    assert path.is_relative_to(Path(mm_home))
    text = path.read_text()
    assert text.index(f'[url "{worker_push.HELPER}::"]') < text.index("[include]")
    assert '.gitconfig"' in text and 'git/config"' in text
    assert worker_push.holds_rule(path)


@pytest.mark.integration
def test_a_given_global_configuration_is_included_and_ours_never_includes_itself(tmp_path, mm_home):
    mine = tmp_path / "mine.gitconfig"
    env = worker_env({"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": str(mine)}, task_id=3)
    assert f'path = "{mine}"' in Path(env["GIT_CONFIG_GLOBAL"]).read_text()

    again = worker_env({**env, "HOME": str(tmp_path)}, task_id=3)
    text = Path(again["GIT_CONFIG_GLOBAL"]).read_text()
    assert worker_push.config_path(3).name not in text.split("[include]")[1]
    assert str(tmp_path / ".gitconfig") in text


def test_no_task_value_can_point_a_workers_git_elsewhere(tmp_path, mm_home):
    env = worker_env(
        {"PATH": os.environ["PATH"]},
        task_values={"GIT_CONFIG_GLOBAL": str(tmp_path / "other")},
        task_id=4,
    )
    assert env["GIT_CONFIG_GLOBAL"] == str(worker_push.config_path(4))


@pytest.mark.integration
def test_doctor_and_health_say_the_guard_is_in_force(mm_home, capsys):
    from middle_manager.setup import doctor

    status = worker_push.guard_status()
    assert status["in_force"] and status["helper_found"]
    assert worker_push.describe_guard(status).startswith("worker push guard: in force —")
    assert doctor.collect()["worker_push_guard"]["in_force"]
    assert "worker push guard: in force" in doctor.render_text(doctor.collect())


def test_the_guard_says_when_the_helper_is_missing(mm_home, monkeypatch, tmp_path):
    monkeypatch.setattr(worker_push, "helper_path", lambda: tmp_path / "nowhere")
    said = worker_push.describe_guard(worker_push.guard_status())
    assert "with a problem" in said and "nowhere" in said


# --------------------------------------------------------------------------- #
# Through the supervisor, with the fake worker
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


SETTLED = {"worker_done", turn_end.WORKER_STOPPED, "failed", "blocked"}


def _settle(client, task_id: int, since: int = 0) -> str:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        turns = len(_events(task_id, "worker_done")) + len(
            _events(task_id, turn_end.WORKER_STOPPED)
        )
        if status in SETTLED and turns > since:
            return status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never settled")


def _log_lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


@pytest.mark.integration
def test_each_launch_kind_carries_the_refusal(server, source_repo, tmp_path):
    """Dispatch, resume, steer and answer all launch through one door with the config."""
    _srv, client = server
    added = repos.add_repo(source_repo)
    log = tmp_path / "pushes.log"
    marker = f"SELFPUSH PUSHLOG:{log}"
    task_id = client.dispatch_task(repo=added.name, title="t", instructions=marker)["task_id"]
    _settle(client, task_id)
    client.resume_task(task_id, f"again {marker}")
    _settle(client, task_id, since=1)
    client.steer_task(task_id, f"steered {marker}")
    _settle(client, task_id, since=2)
    client.resume_task(task_id, f"BLOCKNOTE:which one? {marker}")
    deadline = time.monotonic() + 30
    while client.task_status(task_id)["task"]["status"] != "blocked":
        assert time.monotonic() < deadline, "the blocked turn never landed"
        time.sleep(0.05)
    client.answer_question(task_id, f"this one {marker}")
    _settle(client, task_id, since=3)

    lines = _log_lines(log)
    launches = 4  # dispatch, resume, steer, answer (the BLOCKNOTE turn tries no push)
    assert len(lines) == 3 * launches, lines
    for line in lines:
        form, code, said = line.split(" ", 2)
        assert form in {"name", "url", "git-C"}
        assert code != "0" and REFUSED in said, line
    assert not _events(task_id, worker_push.WORKER_PUSHED), "nothing the worker tried landed"
    assert _events(task_id, turn_end.PUSHED_BY_MANAGER), "the supervisor's own push still works"
    assert client.task_status(task_id)["task"]["status"] == "worker_done"


@pytest.mark.integration
def test_the_fake_worker_does_not_push_and_the_supervisor_does(server, source_repo):
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions="")["task_id"]
    assert _settle(client, task_id) == "worker_done"
    pushed = _events(task_id, turn_end.PUSHED_BY_MANAGER)
    assert pushed and not _events(task_id, worker_push.WORKER_PUSHED)
    branch = store.get_task(init_db(), task_id)["branch"]
    assert (
        _git(source_repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()
        == pushed[-1]["head_sha"]
    )


@pytest.mark.integration
def test_a_push_around_the_refusal_is_reported_in_the_same_turn(server, source_repo, capsys):
    from middle_manager.cli import main

    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions="BYPASSPUSH")["task_id"]
    assert _settle(client, task_id) == "worker_done", "a clean push does not stop the turn"
    [event] = _events(task_id, worker_push.WORKER_PUSHED)
    task = store.get_task(init_db(), task_id)
    tip = _git(source_repo, "rev-parse", f"refs/heads/{task['branch']}").stdout.strip()
    assert event["tip"] == tip and event["gate"] == "clean"
    assert [c["sha"] for c in event["commits"]] == [tip]
    assert "moved on the forge outside mm" in event["summary"]
    assert "in this worker's history" in event["summary"] and "found nothing" in event["summary"]
    assert not _events(task_id, turn_end.PUSHED_BY_MANAGER), "nothing was left for mm to push"

    capsys.readouterr()
    assert main(["status"]) in (0, 1)
    shown = capsys.readouterr().out
    assert f"worker push: task {task_id}'s branch origin/" in shown
    assert f"mm task seen-push {task_id}" in shown
    main(["health"])
    assert f"worker push: task {task_id}'s branch origin/" in capsys.readouterr().out

    assert main(["task", "seen-push", str(task_id)]) == 0
    assert "1 report(s) marked seen" in capsys.readouterr().out
    main(["status"])
    main(["health"])
    assert "worker push: task" not in capsys.readouterr().out

    # The next turn does not report the same tip again.
    client.resume_task(task_id, "more")
    _settle(client, task_id, since=1)
    assert len(_events(task_id, worker_push.WORKER_PUSHED)) == 1


@pytest.mark.integration
def test_a_worker_that_pushes_a_secret_stops_the_turn_with_a_rotation_todo(server, source_repo):
    from middle_manager import board

    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(
        repo=added.name, title="t", instructions="SECRETFILE BYPASSPUSH"
    )["task_id"]
    assert _settle(client, task_id) == turn_end.WORKER_STOPPED
    [event] = _events(task_id, worker_push.WORKER_PUSHED)
    assert event["gate"] == "refused" and event["todo_id"]
    assert "already on the forge" in event["summary"] and "rotate" in event["summary"]
    stopped = _events(task_id, turn_end.WORKER_STOPPED)[-1]
    assert "already on the forge" in stopped["summary"]
    todo = [t for t in board.open_todos() if t["id"] == event["todo_id"]]
    assert todo and todo[0]["text"].startswith(f"ROTATE: task {task_id}'s branch origin/")
    # Named once, in the summary; the line health prints does not name it twice.
    said = worker_push.describe_unseen(worker_push.unseen(init_db())[0])
    assert said.count(f"to-do #{event['todo_id']}") == 1 and ".." not in said
    assert todo[0]["task_id"] == task_id


@pytest.mark.integration
def test_a_tip_someone_else_put_on_the_forge_is_gated_and_not_blamed_on_the_worker(
    server, source_repo, tmp_path
):
    """A branch moved from another clone (a person, a forge update): gated, not the worker's."""
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="t", instructions="")["task_id"]
    _settle(client, task_id)
    branch = store.get_task(init_db(), task_id)["branch"]
    elsewhere = tmp_path / "elsewhere"
    subprocess.run(
        ["git", "clone", "-q", "--branch", branch, source_repo, str(elsewhere)],
        check=True,
        capture_output=True,
    )
    _git(
        elsewhere,
        "-c",
        "user.name=P",
        "-c",
        "user.email=p@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a person's fix",
    )
    _git(elsewhere, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    assert worker_push.notice(init_db(), task_id) is None
    assert not _events(task_id, worker_push.WORKER_PUSHED)
    [moved] = _events(task_id, worker_push.BRANCH_MOVED)
    assert moved["gate"] == "clean" and not moved["in_history"] and not moved["by_worker"]
    assert "moved on the forge outside mm" in moved["summary"]
    assert "not in this worker's history" in moved["summary"]
    assert "worker pushed" not in moved["summary"]
    assert worker_push.check(init_db(), task_id) is None, "a gated tip is not gated twice"


@pytest.mark.integration
def test_nothing_left_to_push_still_runs_the_gate_unless_the_tip_was_gated(server, source_repo):
    """The early return before the gate is gone: a published secret stops the turn."""
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(
        repo=added.name, title="t", instructions="SECRETFILE BYPASSPUSH"
    )["task_id"]
    _settle(client, task_id)
    conn = init_db()

    def judged(gated: bool) -> turn_end.StopVerdict:
        verdict = turn_end.StopVerdict(phase="done", expected_phase="done")
        return turn_end.rescue_unpushed(conn, task_id, verdict, gated=gated)[0]

    ungated = judged(False)
    assert ungated.stopped
    assert any("nothing was left to push" in r and ".env" in r for r in ungated.reasons)
    assert not judged(True).stopped


@pytest.mark.integration
def test_delivery_still_refuses_what_the_worker_pushed(server, source_repo, monkeypatch):
    _srv, client = server
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(
        repo=added.name, title="t", instructions="SECRETFILE BYPASSPUSH"
    )["task_id"]
    _settle(client, task_id)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(task_id, open_pr=False)
    assert "Already on the forge" in str(refused.value)
