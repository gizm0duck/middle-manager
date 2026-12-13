"""Attacks on the secret-file gates, from the review of PR 183.

A second reader's job was to get a secret-shaped file onto the forge through mm
without an override. Each attack that worked is now a test that it fails; the
ones the gates already withstood stay as tests that they still do.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import delivery, file_gate, repos, turn_end
from middle_manager.providers.base import TaskSpec
from middle_manager.state import init_db, store
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.runner import _finalize_worktree
from middle_manager.supervisor.server import SupervisorServer

KEY_LINE = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
KEY_BODY = f"{KEY_LINE}\nAAAAnot-a-real-key\n-----END OPENSSH PRIVATE KEY-----\n"
RULES = file_gate.FileRules()


def _git(path, *args, check=True) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=check, capture_output=True, text=True
    ).stdout.strip()


def _commit(path, message: str = "work") -> str:
    _git(path, "add", "-A")
    _git(path, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", message)
    return _git(path, "rev-parse", "HEAD")


def _commit_staged(path, message: str = "work") -> str:
    _git(path, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", message)
    return _git(path, "rev-parse", "HEAD")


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


def _remote_sha(source_repo, branch: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", source_repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _remote_history_has(source_repo, branch: str, needle: str) -> bool:
    """Is ``needle`` in any blob of any commit the forge now holds for ``branch``?"""
    proc = subprocess.run(
        ["git", "-C", source_repo, "log", "-p", "--all", f"-S{needle}", "--format=%H", branch],
        capture_output=True,
        text=True,
        check=False,
    )
    return needle in proc.stdout


def _lease_task(source_repo, title: str = "t"):
    """A task with a live lease worktree, as dispatch leaves it (no worker run)."""
    from middle_manager.worktree.lease import LeaseManager

    try:
        added = repos.add_repo(source_repo)
        name = added.name
    except Exception:  # noqa: BLE001 - already registered by an earlier call in this test
        name = init_db().execute("SELECT name FROM repos LIMIT 1").fetchone()["name"]
    conn = init_db()
    repo_row = store.get_repo(conn, name)
    task_id = store.add_task(
        conn, run_id=store.create_run(conn, "t"), title=title, repo_id=repo_row["id"]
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
    return conn, task_id, lease.worktree_path, lease.branch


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


def _wait(client, task_id, wanted=("worker_done", turn_end.WORKER_STOPPED, "failed")):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = client.task_status(task_id)["task"]["status"]
        if status in wanted:
            return status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached {wanted}")


# --------------------------------------------------------------------------- #
# 1. Added in one commit, deleted (or overwritten) in a later one
# --------------------------------------------------------------------------- #


def test_a_secret_added_then_deleted_is_still_refused(mm_home, source_repo):
    """Every commit is pushed, so a file gone from the head is still sent.

    This is the natural sequence after a refusal: the refusal names `.env`, the
    worker runs `git rm .env`, commits, and pushes again.
    """
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "API_TOKEN=sk-live-THISISTHESECRET\n")
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "work, with .env by accident")

    refused = turn_end.push_lease_branch(conn, task_id)
    assert not refused.pushed and ".env" in refused.stderr, "first push is refused, as designed"
    assert _remote_sha(source_repo, branch) is None

    _git(wt, "rm", "-q", ".env")
    _commit(wt, "remove .env")

    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed
    assert ".env" in result.stderr and "only in history" in result.stderr
    assert "Rewrite the branch's history" in result.stderr and "--allow-file" in result.stderr
    assert _remote_sha(source_repo, branch) is None


def test_a_private_key_overwritten_later_is_still_refused(mm_home, source_repo):
    """The content check reads each blob a commit added, not only the head's."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "notes/handoff.txt", KEY_BODY)
    _commit(wt, "notes")
    _write(wt, "notes/handoff.txt", "redacted\n")
    _commit(wt, "redact")

    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed
    assert "notes/handoff.txt" in result.stderr and "private key" in result.stderr
    assert _remote_sha(source_repo, branch) is None


def test_deliver_refuses_the_same_history(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "deploy/id_rsa", KEY_BODY)
    _commit(wt, "key")
    _git(wt, "rm", "-q", "deploy/id_rsa")
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "remove key")
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))

    with pytest.raises(delivery.DeliveryError, match=r"deploy/id_rsa"):
        delivery.deliver(task_id, open_pr=False)
    assert _remote_sha(source_repo, branch) is None


# --------------------------------------------------------------------------- #
# 2. A stacked child pushes its parent's caught file
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_stacked_child_does_not_push_the_parents_secret(server, source_repo):
    """The parent's push is refused for `.env`. The child starts from the parent's
    unpushed head, so its push would carry the parent's commit: it is refused too."""
    srv, client = server
    added = repos.add_repo(source_repo)
    parent_id = client.dispatch_task(
        repo=added.name, title="parent", instructions="SECRETFILE NOPUSH"
    )["task_id"]
    assert _wait(client, parent_id) == turn_end.WORKER_STOPPED
    parent = store.get_task(init_db(), parent_id)
    assert _remote_sha(source_repo, parent["branch"]) is None, "the parent's push was refused"

    resp = client.dispatch_task(
        repo=added.name, title="child", instructions="NOPUSH", stack_on=parent_id
    )
    assert resp.get("ok"), resp
    child_id = resp["task_id"]
    status = _wait(client, child_id)
    child = store.get_task(init_db(), child_id)
    assert status == turn_end.WORKER_STOPPED
    assert not _events(child_id, turn_end.PUSHED_BY_MANAGER)
    stopped = _events(child_id, turn_end.WORKER_STOPPED)[-1]
    assert ".env (its name" in stopped["summary"]
    assert _remote_sha(source_repo, child["branch"]) is None


# --------------------------------------------------------------------------- #
# 3. Rename detection hides an added file from both gates
# --------------------------------------------------------------------------- #

TEMPLATE = "".join(f"SETTING_{i}=value-{i}\n" for i in range(30)) + "API_TOKEN=\n"
FILLED = TEMPLATE.replace("API_TOKEN=\n", "API_TOKEN=sk-live-RENAMEDSECRET\n")


def test_git_mv_of_the_template_to_dot_env_is_refused_by_the_push_gate(mm_home, source_repo):
    """`git mv .env.example .env`, fill the token in, commit: rename detection is off,
    so that is a new `.env`."""
    _write(source_repo, ".env.example", TEMPLATE)
    _commit(source_repo, "template")
    conn, task_id, wt, branch = _lease_task(source_repo)
    _git(wt, "mv", ".env.example", ".env")
    _write(wt, ".env", FILLED)
    _commit(wt, "configure")

    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and ".env (its name" in result.stderr
    assert _remote_sha(source_repo, branch) is None


def test_a_staged_rename_to_dot_env_is_held_by_the_autocommit(mm_home, tmp_path):
    """Gate 1 reads status with rename detection off: the rename is a new `.env`."""
    from conftest import make_git_repo

    wt = Path(make_git_repo(tmp_path / "wt"))
    _write(wt, ".env.example", TEMPLATE)
    _commit(wt, "template")
    _git(wt, "mv", ".env.example", ".env")
    _write(wt, ".env", FILLED)
    _git(wt, "add", ".env")

    finalized = _finalize_worktree(_spec(wt), "configure")
    assert ".env" in finalized.held
    assert ".env" not in finalized.committed
    assert ".env" not in _git(wt, "ls-tree", "-r", "--name-only", "HEAD").split()


def test_intent_to_add_is_held_by_the_autocommit(mm_home, tmp_path):
    """`git add -N .env` shows as ` A`; it is a new file, held back like any other."""
    from conftest import make_git_repo

    wt = Path(make_git_repo(tmp_path / "wt"))
    _write(wt, ".env", "API_TOKEN=x\n")
    _git(wt, "add", "-N", ".env")

    finalized = _finalize_worktree(_spec(wt), "work")
    assert ".env" in finalized.held
    assert ".env" not in finalized.committed
    assert Path(wt, ".env").exists()
    assert ".env" not in _git(wt, "ls-tree", "-r", "--name-only", "HEAD").split()


# --------------------------------------------------------------------------- #
# 4. Letter case
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path", [".ENV", ".Env.local", "ID_RSA", "certs/SERVER.PEM", "Credentials.json", "tls.KEY"]
)
def test_names_are_matched_whatever_the_letter_case(path):
    """On macOS and Windows these are the same file as the lower-case name."""
    assert file_gate.name_is_secret(path, RULES.names)


def test_an_upper_case_dot_env_is_refused(mm_home, source_repo):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".ENV", "API_TOKEN=sk-live-UPPERCASE\n")
    _commit(wt, "work")
    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and ".ENV" in result.stderr


# --------------------------------------------------------------------------- #
# 5. The local default-branch ref is trusted as "already tracked"
# --------------------------------------------------------------------------- #


def test_moving_a_local_ref_does_not_open_the_gate(mm_home, source_repo):
    """The worktree shares the clone's refs; the range is read from the forge."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "API_TOKEN=sk-live-LOCALMAIN\n")
    _commit(wt, "work")
    assert not turn_end.push_lease_branch(conn, task_id).pushed

    _git(wt, "update-ref", "refs/heads/main", "HEAD")
    _git(wt, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and ".env" in result.stderr
    assert _remote_sha(source_repo, branch) is None


# --------------------------------------------------------------------------- #
# 6. Content check skipped
# --------------------------------------------------------------------------- #


def test_a_newline_in_the_file_name_does_not_skip_the_content_check(tmp_path):
    from conftest import make_git_repo

    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "notes\nhandoff.txt", KEY_BODY)
    _write(repo, "plain.txt", KEY_BODY)
    head = _commit(repo, "keys")
    caught = file_gate.by_path(file_gate.check_range(str(repo), base, head, RULES))
    assert set(caught) == {"plain.txt", "notes\nhandoff.txt"}, caught


@pytest.mark.parametrize(
    "body",
    [
        b"\xef\xbb\xbf" + KEY_BODY.encode(),  # UTF-8 BOM, as Windows editors write
        b"  " + KEY_BODY.encode(),  # indented (YAML block scalar, heredoc)
        b'{"private_key": "' + KEY_BODY.encode().replace(b"\n", b"\\n") + b'"}',  # service account
    ],
)
def test_key_shapes_the_content_rule_catches(body):
    """The header anywhere in the file, after a byte-order mark: one rule covers the
    indented, BOM and JSON-escaped shapes."""
    assert "private key" in file_gate.why_caught(
        "notes.txt", size=len(body), read=lambda: body, rules=RULES
    )


def test_utf16_is_outside_the_content_rule():
    """UTF-16 text is not decoded; the docs say so."""
    body = KEY_BODY.encode("utf-16")
    assert file_gate.why_caught("notes.txt", size=len(body), read=lambda: body, rules=RULES) is None


# --------------------------------------------------------------------------- #
# 7. Honest work refused: a branch that adds many files
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_a_branch_that_adds_many_files_can_be_pushed(mm_home, source_repo):
    """Paths go to git in chunks, never past the OS argument limit."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    deep = "vendor/some-package-name/lib/components/generated/assets"
    Path(wt, deep).mkdir(parents=True)
    count = 14000
    for i in range(count):
        Path(wt, deep, f"generated_component_fixture_{i:06d}.snapshot.json").write_text("{}\n")
    _commit(wt, "vendor")
    listed = _git(wt, "diff", "--name-only", "--diff-filter=A", "HEAD~1", "HEAD")
    assert len(listed.splitlines()) == count
    print("argv bytes for the added paths:", len(listed))

    started = time.monotonic()
    result = turn_end.push_lease_branch(conn, task_id)
    print("gate took", round(time.monotonic() - started, 2), "s:", result.stderr[:200])
    assert result.pushed, result.stderr[:500]
    assert _remote_sha(source_repo, branch) == _git(wt, "rev-parse", "HEAD")


# --------------------------------------------------------------------------- #
# 8. Exemptions and the override
# --------------------------------------------------------------------------- #


def test_switching_every_name_off_is_allowed_and_doctor_says_so(mm_home, source_repo):
    """The manager's choice to make; doctor names it, since only content and size
    are checked then."""
    from middle_manager.cli import main
    from middle_manager.setup import doctor

    added = repos.add_repo(source_repo)
    assert main(["repo", "set", added.name, "--secret-names", "!*"]) == 0
    rules = file_gate.rules_for(store.get_repo(init_db(), added.name))
    for path in (".env", "id_rsa", "server.pem", ".netrc", "credentials.json"):
        assert not file_gate.name_is_secret(path, rules.names), path
    entry = next(r for r in doctor._repo_forges() if r["name"] == added.name)
    assert entry["secret_names_off"] is True
    assert main(["repo", "set", added.name, "--secret-names", ""]) == 0
    entry = next(r for r in doctor._repo_forges() if r["name"] == added.name)
    assert entry["secret_names_off"] is False


def test_an_empty_config_list_is_valid_and_switches_names_off(mm_home):
    from middle_manager.config import MMConfig, save_config

    cfg = MMConfig()
    cfg.files.secret_names = []
    cfg.validate()
    save_config(cfg)
    assert not file_gate.name_is_secret(".env", file_gate.rules_for().names)
    assert file_gate.name_gate_off(file_gate.rules_for())


def test_an_allow_file_that_matches_no_caught_file_is_refused(mm_home, source_repo, monkeypatch):
    """A typo, a directory or a glob in --allow-file is refused, naming it."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "work")
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    with pytest.raises(delivery.DeliveryError) as refused:
        delivery.deliver(
            task_id,
            open_pr=False,
            allow_files=["certs/", "*.pem", "no/such/file"],
            allow_reason="r",
        )
    for named in ("certs/", "*.pem", "no/such/file"):
        assert named in str(refused.value)
    assert not _events(task_id, file_gate.OVERRIDE_EVENT)
    assert _remote_sha(source_repo, branch) is None


@pytest.mark.integration
def test_an_override_holds_on_every_later_mm_push_of_the_task(mm_home, source_repo, monkeypatch):
    """The override is for that path and content, recorded, and every later push
    (rescue, `mm task push`, deliver) honours it."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "tests/fixtures/test-ca.pem", "public certificate\n")
    _commit(wt, "fixture")
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    delivery.deliver(
        task_id,
        open_pr=False,
        allow_files=["tests/fixtures/test-ca.pem"],
        allow_reason="public test certificate",
    )
    _write(wt, "src/b.py", "b\n")
    _commit(wt, "follow-up")
    result = turn_end.push_lease_branch(conn, task_id)
    assert result.pushed, result.stderr


# --------------------------------------------------------------------------- #
# Attacks the gates withstood
# --------------------------------------------------------------------------- #


def test_HOLDS_nested_new_directory_is_held_by_the_autocommit(mm_home, tmp_path):
    from conftest import make_git_repo

    wt = Path(make_git_repo(tmp_path / "wt"))
    _write(wt, "services/api/config/.env.production", "T=1\n")
    _write(wt, "services/api/app.py", "a\n")
    finalized = _finalize_worktree(_spec(wt), "work")
    assert list(finalized.held) == ["services/api/config/.env.production"]
    assert finalized.committed == ["services/api/app.py"]


@pytest.mark.integration
def test_HOLDS_worker_committed_secret_is_refused_by_task_push_and_deliver(
    mm_home, source_repo, monkeypatch
):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "deep/dir/.env", "T=1\n")
    _commit(wt, "work")
    assert not turn_end.push_lease_branch(conn, task_id).pushed
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    for kwargs in ({}, {"push": False}, {"allow_files": ["dir/.env"], "allow_reason": "r"}):
        with pytest.raises(delivery.DeliveryError, match="refusing to push"):
            delivery.deliver(task_id, open_pr=False, **kwargs)
    assert _remote_sha(source_repo, branch) is None


def test_HOLDS_merge_commit_bringing_a_secret_in_is_refused(mm_home, source_repo):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "work")
    _git(wt, "checkout", "-q", "-b", "side", "HEAD~1")
    _write(wt, "side/server.key", "k\n")
    _commit(wt, "side")
    _git(wt, "checkout", "-q", branch)
    _git(
        wt, "-c", "user.name=T", "-c", "user.email=t@example.com", "merge", "-q", "--no-ff", "side"
    )
    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and "side/server.key" in result.stderr


def test_HOLDS_symlink_boundaries_binary_and_modified_files(tmp_path):
    from conftest import make_git_repo

    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    secret = tmp_path / "outside_id_rsa"
    secret.write_text(KEY_BODY)
    Path(repo, "link-to-key").symlink_to(secret)  # commits the target path only
    Path(repo, ".env").symlink_to(secret)  # caught by name
    Path(repo, "bin.dat").write_bytes(b"\x00\xff\xfe" * 100 + b"\n" + KEY_BODY.encode())
    Path(repo, "latin1.txt").write_bytes(b"caf\xe9\n" + KEY_BODY.encode())
    pad = b"#" * (file_gate.CONTENT_SCAN_BYTES - len(KEY_BODY) - 1) + b"\n"
    Path(repo, "just-under-64k.txt").write_bytes(KEY_BODY.encode() + pad[:-1])
    Path(repo, "exactly-64k.txt").write_bytes(KEY_BODY.encode() + pad)
    Path(repo, "exactly-5mb.bin").write_bytes(b"0" * file_gate.DEFAULT_MAX_FILE_BYTES)
    Path(repo, "5mb-plus-1.bin").write_bytes(b"0" * (file_gate.DEFAULT_MAX_FILE_BYTES + 1))
    _commit(repo, "one")
    _write(repo, "later.txt", "plain\n")
    _commit(repo, "two")
    _write(repo, "later.txt", KEY_BODY)  # added in one commit, key written in a later one
    head = _commit(repo, "three")
    assert Path(repo, "just-under-64k.txt").stat().st_size == file_gate.CONTENT_SCAN_BYTES - 1
    assert Path(repo, "exactly-64k.txt").stat().st_size == file_gate.CONTENT_SCAN_BYTES

    caught = file_gate.by_path(file_gate.check_range(str(repo), base, head, RULES))
    assert set(caught) == {
        ".env",
        "bin.dat",
        "latin1.txt",
        "just-under-64k.txt",
        "5mb-plus-1.bin",
        "later.txt",
    }, caught
    held = file_gate.check_worktree(
        str(repo),
        ["link-to-key", ".env", "bin.dat", "exactly-64k.txt", "exactly-5mb.bin", "5mb-plus-1.bin"],
        RULES,
    )
    assert set(held) == {".env", "bin.dat", "5mb-plus-1.bin"}


def test_HOLDS_unlistable_range_refuses(mm_home, source_repo, monkeypatch):
    """The range is read from the forge; a forge that cannot be asked refuses."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "work")
    monkeypatch.setattr(
        file_gate,
        "forge_tips",
        lambda *a, **kw: (_ for _ in ()).throw(file_gate.GateError("the forge is unreachable")),
    )
    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and "cannot be listed" in result.stderr
    assert _remote_sha(source_repo, branch) is None


def test_HOLDS_a_worker_process_cannot_deliver_or_change_the_names(monkeypatch, mm_home):
    from middle_manager import worker_process

    monkeypatch.setenv("MM_WORKER", "1")
    monkeypatch.setenv("MM_TASK_ID", "1")
    for argv in (
        ["deliver", "1", "--allow-file", ".env", "--reason", "r"],
        ["repo", "set", "x", "--secret-names", "!*"],
        ["task", "push", "1"],
    ):
        assert worker_process.command_refusal(argv), argv


def test_HOLDS_the_override_is_by_exact_path_and_not_remembered(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "a/.env", "T=1\n")
    _write(wt, "b/.env", "T=2\n")
    _commit(wt, "work")
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))
    with pytest.raises(delivery.DeliveryError, match=r"b/\.env"):
        delivery.deliver(task_id, open_pr=False, allow_files=["a/.env"], allow_reason="r")
    assert not _events(task_id, file_gate.OVERRIDE_EVENT), "a refused delivery records no override"
    assert _remote_sha(source_repo, branch) is None
