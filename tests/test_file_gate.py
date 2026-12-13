"""Secret-shaped and oversized files never ride an auto-commit or an mm push.

The auto-commit used to stage every new file a worker left, so an un-ignored
``.env`` or private key went into the safety commit and the rescue push sent it
to the forge with nobody looking. Two gates now stand in the way: the auto-commit
holds such a file back and says so, and every push mm makes refuses a branch
that adds one. A file the repository already tracks is never caught.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import delivery, file_gate, repos, turn_end
from middle_manager.config import MMConfig, save_config
from middle_manager.providers.base import TaskSpec
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.runner import _finalize_worktree
from middle_manager.supervisor.server import SupervisorServer

# Built at run time so no scanner mistakes this file for one holding a key.
KEY_LINE = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"


def _git(path, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(path, message: str = "work") -> None:
    _git(path, "add", "-A")
    _git(path, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", message)


def _write(root, rel: str, text: str = "x\n") -> Path:
    target = Path(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return target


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
# What counts
# --------------------------------------------------------------------------- #

RULES = file_gate.FileRules()


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.local",
        "services/api/.env.production",
        "certs/server.pem",
        "tls.key",
        "signing.p12",
        "client.pfx",
        "id_rsa",
        "deploy/id_ed25519",
        "id_ecdsa.old",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "config/credentials.json",
        "android/release.keystore",
    ],
)
def test_the_default_names_catch_secret_shaped_files(path) -> None:
    assert file_gate.name_is_secret(path, RULES.names), path


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
        "services/api/.env.production.example",
        "README.md",
        "src/keys.py",
        "src/environment.ts",
        "docs/keyboard.md",
        "credentials.json.md",
    ],
)
def test_env_templates_and_ordinary_files_are_not_caught(path) -> None:
    assert not file_gate.name_is_secret(path, RULES.names), path


def test_a_private_key_block_is_caught_by_content_whatever_the_name() -> None:
    def read(text: str):
        return lambda: text.encode()

    body = f"{KEY_LINE}\nAAAA\n"
    assert "private key" in file_gate.why_caught(
        "notes.txt", size=len(body), read=read(body), rules=RULES
    )
    quoted = f"see the docs: {KEY_LINE}\n"
    assert file_gate.why_caught("notes.txt", size=len(quoted), read=read(quoted), rules=RULES), (
        "the header anywhere counts, quoted in prose too: that is what --allow-file is for"
    )
    pgp = "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----\n\nlQOYBF\n"
    assert "private key" in file_gate.why_caught(
        "notes.txt", size=len(pgp), read=read(pgp), rules=RULES
    ), "a PGP private key block is a private key too"
    for public in (
        "-----BEGIN PUBLIC KEY-----\nAAAA\n",
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nmQINBF\n",
    ):
        assert (
            file_gate.why_caught("notes.txt", size=len(public), read=read(public), rules=RULES)
            is None
        ), public
    assert (
        file_gate.why_caught(
            "big.txt", size=file_gate.CONTENT_SCAN_BYTES, read=read(body), rules=RULES
        )
        is None
    ), "a file of 64 KB or more is not read"


def test_the_size_cap_defaults_to_5_mb_and_is_named() -> None:
    assert file_gate.DEFAULT_MAX_FILE_BYTES == 5 * 1024 * 1024
    why = file_gate.why_caught("data/dump.sql", size=6 * 1024 * 1024, read=None, rules=RULES)
    assert why == "it is 6.0 MB, over the 5.0 MB cap"
    assert file_gate.why_caught("data/ok.sql", size=5 * 1024 * 1024, read=None, rules=RULES) is None


def test_the_config_holds_the_defaults_and_can_change_them(mm_home) -> None:
    cfg = MMConfig()
    assert cfg.files.secret_names == list(file_gate.DEFAULT_SECRET_NAMES)
    assert cfg.files.max_file_bytes == file_gate.DEFAULT_MAX_FILE_BYTES
    assert "files" not in cfg.to_dict(), "the defaults are not written out"

    cfg.files.secret_names = [*cfg.files.secret_names, "*.vault"]
    cfg.files.max_file_bytes = 1000
    save_config(cfg)
    rules = file_gate.rules_for()
    assert rules.max_bytes == 1000
    assert file_gate.name_is_secret("prod.vault", rules.names)


def test_a_repository_adds_and_removes_names(mm_home, source_repo) -> None:
    from middle_manager.cli import main

    added = repos.add_repo(source_repo)
    assert main(["repo", "set", added.name, "--secret-names", "*.secret, !.npmrc"]) == 0
    row = store.get_repo(init_db(), added.name)
    rules = file_gate.rules_for(row)
    assert file_gate.name_is_secret("app.secret", rules.names)
    assert not file_gate.name_is_secret(".npmrc", rules.names)
    assert file_gate.name_is_secret(".env", rules.names), "the other defaults stand"

    assert main(["repo", "set", added.name, "--secret-names", ""]) == 0
    rules = file_gate.rules_for(store.get_repo(init_db(), added.name))
    assert file_gate.name_is_secret(".npmrc", rules.names)


# --------------------------------------------------------------------------- #
# Gate 1: the auto-commit holds them back and commits the rest
# --------------------------------------------------------------------------- #


@pytest.fixture
def worktree(tmp_path, mm_home):
    from conftest import make_git_repo

    return Path(make_git_repo(tmp_path / "wt"))


def _spec(worktree, **kw) -> TaskSpec:
    return TaskSpec(
        task_id=7,
        title="wire the client",
        instructions="",
        worktree_path=str(worktree),
        base_sha="",
        provider="fake",
        run_id=1,
        **kw,
    )


def test_the_autocommit_holds_back_secret_and_oversized_files_and_commits_the_rest(
    worktree,
) -> None:
    cfg = MMConfig()
    cfg.files.max_file_bytes = 1000
    save_config(cfg)
    _write(worktree, "src/client.py", "print('hi')\n")
    _write(worktree, ".env", "TOKEN=1\n")
    _write(worktree, "certs/dev.pem", "cert\n")
    _write(worktree, "notes/handoff.txt", f"{KEY_LINE}\nAAAA\n")
    _write(worktree, "fixtures/dump.bin", "0" * 2000)
    _write(worktree, ".env.example", "TOKEN=\n")

    finalized = _finalize_worktree(_spec(worktree), "wired the client")

    assert not finalized.refused, "a held file never refuses the turn"
    assert finalized.committed == [".env.example", "src/client.py"]
    assert set(finalized.held) == {
        ".env",
        "certs/dev.pem",
        "notes/handoff.txt",
        "fixtures/dump.bin",
    }
    assert "name (.env)" in finalized.held[".env"]
    assert "private key" in finalized.held["notes/handoff.txt"]
    assert "over the" in finalized.held["fixtures/dump.bin"]
    committed = set(_git(worktree, "show", "--name-only", "--pretty=format:", "HEAD").split())
    assert committed == {".env.example", "src/client.py"}
    assert Path(worktree, ".env").exists(), "held back, never deleted"
    sentence = finalized.held_sentence()
    assert sentence.count(".") >= 1 and ".env (its name" in sentence


def test_a_repository_name_reaches_the_autocommit(worktree) -> None:
    _write(worktree, "app.secret", "s\n")
    _write(worktree, "src/a.py", "a\n")
    finalized = _finalize_worktree(_spec(worktree, secret_names=("*.secret",)), "")
    assert finalized.committed == ["src/a.py"]
    assert list(finalized.held) == ["app.secret"]


def test_a_tracked_secret_shaped_fixture_is_committed(worktree) -> None:
    """A file the repository already tracks is the repository's call, not mm's."""
    _write(worktree, "tests/fixtures/server.pem", f"{KEY_LINE}\nold\n")
    _commit(worktree, "fixture")
    _write(worktree, "tests/fixtures/server.pem", f"{KEY_LINE}\nnew\n")

    finalized = _finalize_worktree(_spec(worktree), "")
    assert finalized.committed == ["tests/fixtures/server.pem"]
    assert finalized.held == {}


# --------------------------------------------------------------------------- #
# Gate 2: the files a push would add
# --------------------------------------------------------------------------- #


def test_the_range_check_skips_files_the_default_branch_already_tracks(tmp_path) -> None:
    """A branch that merged a newer main 'adds' main's files; it does not own them."""
    from conftest import make_git_repo

    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feature")
    _write(repo, "src/feature.py")
    _commit(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    _write(repo, "tests/fixtures/ca.pem", "fixture\n")
    _commit(repo, "fixture on main")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "merge", "-q", "main")
    head = _git(repo, "rev-parse", "HEAD")

    caught = file_gate.check_range(str(repo), base, head, RULES)
    assert file_gate.by_path(caught) == {
        "tests/fixtures/ca.pem": "its name (ca.pem) is one that usually holds a secret"
    }
    assert file_gate.check_range(str(repo), base, head, RULES, tracked_refs=["main"]) == {}


def test_a_secret_added_and_deleted_later_in_the_range_is_still_caught(tmp_path) -> None:
    """The push sends the history, not just the head's tree."""
    from conftest import make_git_repo

    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, ".env", "TOKEN=1\n")
    _commit(repo, "oops")
    _git(repo, "rm", "-q", ".env")
    _write(repo, "src/app.py")
    _commit(repo, "remove it again")
    head = _git(repo, "rev-parse", "HEAD")
    assert _git(repo, "diff", "--name-only", base, head) == "src/app.py", "gone from the tree"

    caught = file_gate.check_range(str(repo), base, head, RULES)
    assert file_gate.by_path(caught) == {
        ".env": "its name (.env) is one that usually holds a secret"
    }


def test_every_content_an_added_path_takes_is_checked(tmp_path) -> None:
    """An override covers one content; a later change to the file is a new one."""
    from conftest import make_git_repo

    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, ".env", "TOKEN=1\n")
    _commit(repo, "first")
    first = _git(repo, "rev-parse", "HEAD:.env")
    _write(repo, ".env", "TOKEN=2\n")
    _commit(repo, "second")
    second = _git(repo, "rev-parse", "HEAD:.env")
    head = _git(repo, "rev-parse", "HEAD")

    caught = file_gate.check_range(str(repo), base, head, RULES)
    assert {item.blob for item in caught} == {first, second}


def test_the_range_check_reads_size_and_content_from_the_commits(tmp_path) -> None:
    from conftest import make_git_repo

    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "docs/hand off.txt", f"{KEY_LINE}\nAAAA\n")
    _write(repo, "data/dump.bin", "0" * 2000)
    _write(repo, "src/ok.py", "print(1)\n")
    _commit(repo, "adds")
    head = _git(repo, "rev-parse", "HEAD")

    caught = file_gate.by_path(
        file_gate.check_range(str(repo), base, head, file_gate.FileRules(max_bytes=1000))
    )
    assert set(caught) == {"docs/hand off.txt", "data/dump.bin"}
    assert "private key" in caught["docs/hand off.txt"]
    assert caught["data/dump.bin"] == "it is 2.0 KB, over the 1000 bytes cap"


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


def _run_task(client, source_repo, instructions: str, wanted: set[str]) -> int:
    added = repos.add_repo(source_repo)
    task_id = client.dispatch_task(repo=added.name, title="wire it", instructions=instructions)[
        "task_id"
    ]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if client.task_status(task_id)["task"]["status"] in wanted:
            return task_id
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached {wanted}")


def _remote_has(source_repo, branch: str, path: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", source_repo, "cat-file", "-e", f"refs/heads/{branch}:{path}"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _remote_branch(source_repo, branch: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", source_repo, "rev-parse", "--verify", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


@pytest.mark.integration
def test_the_autocommit_names_the_held_file_and_the_turn_still_finishes(server, source_repo):
    srv, client = server
    task_id = _run_task(
        client, source_repo, "SECRETFILE NOCOMMIT NOPUSH", {"worker_done", turn_end.WORKER_STOPPED}
    )
    task = store.get_task(init_db(), task_id)
    assert task["status"] == "worker_done", "a held file never stops the turn"

    recorded = _events(task_id, "autocommit")[-1]
    assert recorded["held_files"] == [
        {"path": ".env", "reason": "its name (.env) is one that usually holds a secret"}
    ]
    assert ".env" in recorded["excluded"] and not recorded["refused"]
    assert "Held back from the commit as secret-shaped or oversized" in recorded["summary"]
    done = _events(task_id, "worker_done")[-1]
    assert "Held back from the commit" in done["summary"] and ".env" in done["summary"]
    assert done["held_from_commit"][0]["path"] == ".env"

    assert _events(task_id, turn_end.PUSHED_BY_MANAGER), "the rest of the work went up"
    assert not _remote_has(source_repo, task["branch"], ".env")
    assert Path(task["worktree_path"], ".env").exists()


@pytest.mark.integration
def test_the_rescue_push_refuses_a_branch_that_adds_a_secret_and_the_turn_stops(
    server, source_repo
):
    from middle_manager.cli import main

    srv, client = server
    task_id = _run_task(
        client, source_repo, "SECRETFILE NOPUSH", {"worker_done", turn_end.WORKER_STOPPED}
    )
    task = store.get_task(init_db(), task_id)
    assert task["status"] == turn_end.WORKER_STOPPED
    stopped = _events(task_id, turn_end.WORKER_STOPPED)[-1]
    assert "refusing to push" in stopped["summary"] and ".env (its name" in stopped["summary"]
    assert "--allow-file" in stopped["summary"], "the way through is named"
    assert not _events(task_id, turn_end.PUSHED_BY_MANAGER)
    assert _remote_branch(source_repo, task["branch"]) is None, "nothing was pushed"

    assert main(["task", "push", str(task_id)]) == 1, "the hand push refuses too"
    assert _remote_branch(source_repo, task["branch"]) is None


@pytest.mark.integration
def test_deliver_refuses_and_the_override_is_recorded(server, source_repo, monkeypatch):
    from middle_manager.cli import main

    srv, client = server
    task_id = _run_task(
        client, source_repo, "SECRETFILE NOPUSH", {"worker_done", turn_end.WORKER_STOPPED}
    )
    task = store.get_task(init_db(), task_id)
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))

    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(task_id, open_pr=False)
    assert ".env (its name" in str(refused.value)
    assert "Already on the forge" not in str(refused.value)
    assert _remote_branch(source_repo, task["branch"]) is None, "nothing was pushed"

    assert main(["deliver", str(task_id), "--no-pr", "--allow-file", ".env"]) == 1, (
        "an override needs a reason"
    )
    assert not _events(task_id, file_gate.OVERRIDE_EVENT)

    reason = "the e2e suite reads this throwaway token"
    assert (
        main(["deliver", str(task_id), "--no-pr", "--allow-file", ".env", "--reason", reason]) == 0
    )
    worktree = task["worktree_path"]
    blob = _git(worktree, "rev-parse", "HEAD:.env")
    override = _events(task_id, file_gate.OVERRIDE_EVENT)
    assert len(override) == 1
    assert override[0]["files"] == [
        {
            "path": ".env",
            "blob": blob,
            "reason": "its name (.env) is one that usually holds a secret",
        }
    ]
    assert override[0]["reason"] == reason
    assert _remote_has(source_repo, task["branch"], ".env")

    # The decision covers that content on every later push, with no new override.
    _write(worktree, "src/later.py")
    _commit(worktree, "more work")
    assert main(["deliver", str(task_id), "--no-pr"]) == 0
    assert len(_events(task_id, file_gate.OVERRIDE_EVENT)) == 1

    # Different content at the same path needs a new decision.
    _write(worktree, ".env", "API_TOKEN=a-different-one\n")
    _commit(worktree, "new token")
    with pytest.raises(delivery.DeliveryError) as again:
        delivery.deliver(task_id, open_pr=False)
    assert ".env (its name" in str(again.value)
    assert "Already on the forge" not in str(again.value), "that content never left"


@pytest.mark.integration
def test_deliver_refuses_a_branch_the_worker_already_pushed_and_says_to_rotate(
    server, source_repo, monkeypatch
):
    """A worker that pushes around its git's refusal is caught when its turn ends.

    The gate runs over what it pushed then and there, and the turn stops saying the
    file is on the forge; delivery still refuses it, before any merge.
    """
    from middle_manager import worker_push

    srv, client = server
    task_id = _run_task(
        client, source_repo, "SECRETFILE BYPASSPUSH", {"worker_done", turn_end.WORKER_STOPPED}
    )
    task = store.get_task(init_db(), task_id)
    assert _remote_has(source_repo, task["branch"], ".env"), "the worker pushed it itself"
    assert task["status"] == turn_end.WORKER_STOPPED, "the end of the turn caught it"
    [pushed] = _events(task_id, worker_push.WORKER_PUSHED)
    assert pushed["gate"] == "refused" and pushed["todo_id"]
    assert "already on the forge" in _events(task_id, turn_end.WORKER_STOPPED)[-1]["summary"]
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))

    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(task_id, open_pr=False)
    said = str(refused.value)
    assert ".env (its name" in said
    assert f"Already on the forge (origin/{task['branch']}): .env" in said
    assert "rotate it" in said
    assert not _events(task_id, "delivered")


@pytest.mark.integration
def test_an_override_on_a_lower_layer_covers_the_same_content_above_it(
    server, source_repo, monkeypatch
):
    """A parent's caught file counts for the layers above; its decision rides with it."""
    srv, client = server
    lower = _run_task(
        client, source_repo, "SECRETFILE NOPUSH", {"worker_done", turn_end.WORKER_STOPPED}
    )
    conn = init_db()
    lower_wt = store.get_task(conn, lower)["worktree_path"]
    blob = _git(lower_wt, "rev-parse", "HEAD:.env")

    # Before any decision, the layer above carries the parent's .env and is refused.
    upper_row = dict(store.get_task(conn, lower))
    upper_row.update(id=lower + 1000, stacked_on_task=lower)
    refused = file_gate.check_task_push(conn, upper_row, worktree=lower_wt, remote="origin").refusal
    assert refused and ".env (its name" in refused

    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    delivery.deliver(lower, open_pr=False, allow_files=[".env"], allow_reason="test token")

    upper = client.dispatch_task(
        repo=Path(source_repo).name,
        title="the layer above",
        instructions="NOPUSH",
        stack_on=lower,
    )["task_id"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if client.task_status(upper)["task"]["status"] in {"worker_done", turn_end.WORKER_STOPPED}:
            break
        time.sleep(0.05)
    task = store.get_task(init_db(), upper)
    assert task["status"] == "worker_done", _events(upper, turn_end.WORKER_STOPPED)
    assert _git(task["worktree_path"], "rev-parse", "HEAD:.env") == blob
    assert _remote_branch(source_repo, task["branch"]), "the rescue pushed the layer"

    _write(task["worktree_path"], ".env", "API_TOKEN=changed-in-the-layer-above\n")
    _commit(task["worktree_path"], "change the token")
    refused = file_gate.check_task_push(
        init_db(), task, worktree=task["worktree_path"], remote="origin"
    ).refusal
    assert refused and ".env (its name" in refused, "new content needs a new decision"


def test_prune_keeps_the_slot_and_names_the_held_files(mm_home, source_repo) -> None:
    from middle_manager.worktree.lease import LeaseManager
    from middle_manager.worktree.reclaim import list_worktrees

    added = repos.add_repo(source_repo)
    conn = init_db()
    repo_row = store.get_repo(conn, added.name)
    task_id = store.add_task(
        conn, run_id=store.create_run(conn, "t"), title="t", repo_id=repo_row["id"]
    )
    lease = LeaseManager("git").acquire(
        repo_path=repo_row["local_path"], repo_id=repo_row["id"], task_id=task_id
    )
    store.update_task_fields(
        conn,
        task_id,
        branch=lease.branch,
        worktree_path=lease.worktree_path,
        lease_id=lease.id,
        base_sha=lease.base_sha,
    )
    store.set_task_status(conn, task_id, "closed")
    _write(lease.worktree_path, ".env", "TOKEN=1\n")

    entry = next(e for e in list_worktrees() if e.task_id == task_id)
    assert not entry.reclaimable
    assert ".env (its name (.env) is one that usually holds a secret)" in entry.reason
    assert f"mm task close {task_id}" in entry.reason
