"""The second round of attacks on the secret-file gates, from the re-check of PR 183.

Each attack that worked is now a test that it fails: signed commits under
``log.showSignature`` and a root commit under ``log.showRoot false`` (the range is
listed with plumbing, and output the parser does not read refuses), one
``--allow-file`` letting every content of a path through (it covers the head's
content; ``--allow-history`` the rest), a commit made between the check and the
push (the checked commit is pushed), and a shallow clone that read its own
boundary as the task's work (never; it deepens, then refuses).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import make_git_repo
from middle_manager import delivery, file_gate, process_group, repos, turn_end
from middle_manager.state import init_db, store

KEY_LINE = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
KEY_BODY = f"{KEY_LINE}\nAAAAnot-a-real-key\n-----END OPENSSH PRIVATE KEY-----\n"
RULES = file_gate.FileRules()
ID = ["-c", "user.name=T", "-c", "user.email=t@example.com"]


def _git(path, *args, check=True, stdin: bytes | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(path), *args], check=False, capture_output=True, input=stdin
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args}: {proc.stderr.decode()}")
    return proc.stdout.decode().strip()


def _commit(path, message: str = "work") -> str:
    _git(path, "add", "-A")
    _git(path, *ID, "commit", "-qm", message)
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


def _forge_has(source_repo, branch: str, needle: str) -> bool:
    """Is ``needle`` in any blob of any commit the forge now holds for ``branch``?

    Replace refs are ignored: this reads what the forge really stores.
    """
    proc = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-C",
            source_repo,
            "log",
            "-p",
            f"-S{needle}",
            "--format=%H",
            branch,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return needle in proc.stdout


def _lease_task(source_repo, title: str = "t", **add_kw):
    """A task with a live lease worktree, as dispatch leaves it (no worker run)."""
    from middle_manager.worktree.lease import LeaseManager

    conn = init_db()
    row = conn.execute("SELECT name FROM repos LIMIT 1").fetchone()
    name = row["name"] if row else repos.add_repo(source_repo, **add_kw).name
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


def _approve(monkeypatch):
    monkeypatch.setattr(delivery, "is_approved_at_head", lambda tid: (True, ""))


# --------------------------------------------------------------------------- #
# Listing: plumbing, which reads none of the user's log settings
# --------------------------------------------------------------------------- #


@pytest.fixture
def signing_user(tmp_path, monkeypatch):
    """The user's own ~/.gitconfig: commits are signed (ssh) and `git log` shows it."""
    if not shutil.which("ssh-keygen"):
        pytest.skip("no ssh-keygen")
    key = tmp_path / "signing_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    allowed = tmp_path / "allowed_signers"
    allowed.write_text(f"t@example.com {Path(str(key) + '.pub').read_text()}")
    config = tmp_path / "user.gitconfig"
    config.write_text(
        "[user]\n\tname = T\n\temail = t@example.com\n"
        f"\tsigningkey = {key}.pub\n"
        "[gpg]\n\tformat = ssh\n"
        f'[gpg "ssh"]\n\tallowedSignersFile = {allowed}\n'
        "[commit]\n\tgpgsign = true\n"
        "[log]\n\tshowSignature = true\n"
        "[init]\n\tdefaultBranch = main\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    return config


def test_signed_commits_under_log_show_signature_hide_no_file(signing_user, mm_home, source_repo):
    """`git log` printed the signature before each commit's first record and the
    parser skipped it with the path after it: a root `.env` went out unseen."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "API_TOKEN=sk-live-SIGNED\n")
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "work")
    assert "Good" in _git(wt, "log", "-1", "--format=", "--raw")  # the signature line is there

    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and ".env" in result.stderr
    assert not _forge_has(source_repo, branch, "sk-live-SIGNED")


def test_signed_commits_are_refused_by_mm_deliver_too(
    signing_user, mm_home, source_repo, monkeypatch
):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "API_TOKEN=sk-live-SIGNEDDELIVER\n")
    _commit(wt, "work")
    _approve(monkeypatch)
    with pytest.raises(delivery.DeliveryError, match=r"\.env"):
        delivery.deliver(task_id, open_pr=False)
    assert not _forge_has(source_repo, branch, "sk-live-SIGNEDDELIVER")
    assert not _events(task_id, file_gate.OVERRIDE_EVENT)


def test_every_record_of_a_signed_commit_is_read(signing_user, tmp_path):
    repo = Path(make_git_repo(tmp_path / "r"))
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, ".env", "T=1\n")
    _write(repo, "zz/server.pem", "k\n")
    head = _commit(repo, "signed")
    caught = {a.path for a in file_gate.check_range(str(repo), base, head, RULES)}
    assert caught == {".env", "zz/server.pem"}


def test_log_show_root_false_does_not_hide_a_root_commit(mm_home, source_repo):
    """A parentless commit merged in, under `log.showRoot false`, is still read."""
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "src/a.py", "a\n")
    work = _commit(wt, "work")
    _write(wt, ".env", "API_TOKEN=sk-live-SHOWROOT\n")
    _git(wt, "add", "-A")
    tree = _git(wt, "write-tree")
    root = _git(wt, *ID, "commit-tree", tree, "-m", "root")
    merge = _git(wt, *ID, "commit-tree", tree, "-p", root, "-p", work, "-m", "merge")
    _git(wt, "reset", "-q", "--hard", merge)
    _git(wt, "config", "log.showRoot", "false")
    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed and ".env" in result.stderr
    assert not _forge_has(source_repo, branch, "sk-live-SHOWROOT")


@pytest.mark.parametrize(
    "out",
    [
        b"tree 1234\0",  # a stray header line
        b"gpg: Good signature\n:000000 100644 " + b"0" * 40 + b" " + b"1" * 40 + b" A\0.env\0",
        b":000000 100644 " + b"0" * 40 + b" A\0.env\0",  # too few fields
        b":000000 100644 " + b"0" * 40 + b" " + b"1" * 40 + b" A\0",  # no path
        b":000000 100644 " + b"0" * 40 + b" " + b"1" * 40 + b" A\0.env\0\0",  # an empty token
    ],
)
def test_output_the_parser_does_not_read_refuses(out):
    with pytest.raises(file_gate.GateError, match="does not read"):
        list(file_gate._raw_records(out))


def test_well_formed_output_parses():
    blob = "1" * 40
    record = b":000000 100644 " + b"0" * 40 + b" " + blob.encode() + b" A\0.env\0"
    assert list(file_gate._raw_records(record)) == [file_gate.Added(".env", blob)]
    assert list(file_gate._raw_records(b"")) == []


# --------------------------------------------------------------------------- #
# Overrides are per content: --allow-file is the head's, --allow-history the rest
# --------------------------------------------------------------------------- #


def _placeholder_over_token(source_repo):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "API_TOKEN=sk-live-FIRSTVERSION\n")
    _commit(wt, "work")
    _write(wt, ".env", "API_TOKEN=changeme\n")
    _commit(wt, "placeholder")
    return conn, task_id, wt, branch


def test_allow_file_covers_only_the_content_at_the_head(mm_home, source_repo, monkeypatch):
    """`.env` committed with a real token, then overwritten with placeholders. The
    refusal says there are two contents and where; `--allow-file .env` alone lets
    neither through, because the token is not the head's content."""
    conn, task_id, wt, branch = _placeholder_over_token(source_repo)
    _approve(monkeypatch)
    with pytest.raises(delivery.DeliveryError) as err:
        delivery.deliver(task_id, open_pr=False)
    text = str(err.value)
    assert "2 contents: 1 at the head, 1 only in history" in text
    assert "--allow-history" in text
    assert "Gone from the head" not in text

    with pytest.raises(delivery.DeliveryError) as err:
        delivery.deliver(task_id, open_pr=False, allow_files=[".env"], allow_reason="placeholders")
    assert ".env" in str(err.value) and "; only in history" in str(err.value)
    assert not _events(task_id, file_gate.OVERRIDE_EVENT)
    assert not _forge_has(source_repo, branch, "sk-live-FIRSTVERSION")


def test_allow_history_with_allow_file_lets_both_contents_through(
    mm_home, source_repo, monkeypatch
):
    conn, task_id, wt, branch = _placeholder_over_token(source_repo)
    _approve(monkeypatch)
    delivery.deliver(
        task_id,
        open_pr=False,
        allow_files=[".env"],
        allow_history=[".env"],
        allow_reason="a revoked test token",
    )
    files = _events(task_id, file_gate.OVERRIDE_EVENT)[0]["files"]
    assert len(files) == 2 and {f["path"] for f in files} == {".env"}
    assert _forge_has(source_repo, branch, "sk-live-FIRSTVERSION")


def test_allow_history_alone_leaves_the_head_content_refused(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _placeholder_over_token(source_repo)
    _approve(monkeypatch)
    with pytest.raises(delivery.DeliveryError) as err:
        delivery.deliver(task_id, open_pr=False, allow_history=[".env"], allow_reason="r")
    assert "; at the head" in str(err.value)
    assert _remote_sha(source_repo, branch) is None


@pytest.mark.integration
def test_allow_file_covers_the_one_content_of_a_file_gone_from_the_head(
    mm_home, source_repo, monkeypatch
):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "certs/test-ca.pem", "public\n")
    _commit(wt, "add")
    _git(wt, "rm", "-q", "certs/test-ca.pem")
    _commit(wt, "drop")
    _approve(monkeypatch)
    with pytest.raises(delivery.DeliveryError, match="; only in history"):
        delivery.deliver(task_id, open_pr=False)
    delivery.deliver(
        task_id, open_pr=False, allow_files=["certs/test-ca.pem"], allow_reason="public test CA"
    )
    assert _remote_sha(source_repo, branch)


@pytest.mark.integration
def test_two_contents_gone_from_the_head_need_allow_history(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "A=1\n")
    _commit(wt, "one")
    _write(wt, ".env", "A=2\n")
    _commit(wt, "two")
    _git(wt, "rm", "-q", ".env")
    _commit(wt, "gone")
    _approve(monkeypatch)
    with pytest.raises(
        delivery.DeliveryError, match="2 contents: 0 at the head, 2 only in history"
    ):
        delivery.deliver(task_id, open_pr=False, allow_files=[".env"], allow_reason="r")
    assert _remote_sha(source_repo, branch) is None
    delivery.deliver(task_id, open_pr=False, allow_history=[".env"], allow_reason="r")
    assert len(_events(task_id, file_gate.OVERRIDE_EVENT)[0]["files"]) == 2


def test_allow_history_naming_nothing_in_history_refuses(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, ".env", "A=1\n")
    _commit(wt, "one")
    _approve(monkeypatch)
    with pytest.raises(delivery.DeliveryError, match="--allow-history .env names no"):
        delivery.deliver(
            task_id, open_pr=False, allow_files=[".env"], allow_history=[".env"], allow_reason="r"
        )
    assert not _events(task_id, file_gate.OVERRIDE_EVENT)
    assert _remote_sha(source_repo, branch) is None


def test_allow_history_needs_a_reason(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _placeholder_over_token(source_repo)
    _approve(monkeypatch)
    with pytest.raises(delivery.DeliveryError, match="need --reason"):
        delivery.deliver(task_id, open_pr=False, allow_history=[".env"])


# --------------------------------------------------------------------------- #
# The push sends the commit that was checked
# --------------------------------------------------------------------------- #


def _commit_as_the_gate_returns(monkeypatch, wt, needle):
    real = file_gate.check_task_push

    def check_then_worker_commits(*args, **kwargs):
        verdict = real(*args, **kwargs)
        _write(wt, ".env", f"API_TOKEN={needle}\n")
        _commit(wt, "late commit")
        return verdict

    monkeypatch.setattr(file_gate, "check_task_push", check_then_worker_commits)


def test_the_rescue_push_sends_the_commit_that_was_checked(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "src/a.py", "a\n")
    checked = _commit(wt, "work")
    _commit_as_the_gate_returns(monkeypatch, wt, "sk-live-AFTERCHECK")
    result = turn_end.push_lease_branch(conn, task_id)
    assert result.pushed, result.stderr
    assert _remote_sha(source_repo, branch) == checked
    assert not _forge_has(source_repo, branch, "sk-live-AFTERCHECK")


def test_mm_deliver_sends_the_commit_that_was_checked(mm_home, source_repo, monkeypatch):
    conn, task_id, wt, branch = _lease_task(source_repo)
    _write(wt, "src/a.py", "a\n")
    checked = _commit(wt, "work")
    _approve(monkeypatch)
    _commit_as_the_gate_returns(monkeypatch, wt, "sk-live-AFTERDELIVERCHECK")
    delivery.deliver(task_id, open_pr=False)
    assert _remote_sha(source_repo, branch) == checked
    assert not _forge_has(source_repo, branch, "sk-live-AFTERDELIVERCHECK")


# --------------------------------------------------------------------------- #
# Shallow clones: the boundary is the forge's, never the task's
# --------------------------------------------------------------------------- #


def _shallow_task(tmp_path, *, ahead: int, files: int = 300):
    source = Path(make_git_repo(tmp_path / "source"))
    _write(source, "tests/fixtures/legacy.pem", "public fixture\n")
    for i in range(files):
        _write(source, f"pkg/mod_{i:03d}.py", "x\n")
    _commit(source, "tree")
    _write(source, "more.txt", "x\n")
    _commit(source, "tip at clone time")
    conn, task_id, wt, branch = _lease_task(f"file://{source}", depth=1)
    assert repos.is_shallow(wt)
    _write(wt, "src/a.py", "a\n")
    _commit(wt, "work")
    _git(source, "rm", "-q", "tests/fixtures/legacy.pem")
    _commit(source, "main drops the legacy fixture")
    for n in range(ahead - 1):
        _write(source, f"later_{n}.txt", "x\n")
        _commit(source, f"main moves {n}")
    return conn, task_id, wt, branch, source


@pytest.mark.integration
def test_a_shallow_clone_two_behind_the_forge_pushes_a_one_file_task(mm_home, tmp_path):
    """The forge's tip came in with --depth 1, so the task's base read as a
    parentless commit and its whole tree as added: 304 records, and the fixture
    key main had since deleted refused the push. mm now deepens until they meet."""
    conn, task_id, wt, branch, source = _shallow_task(tmp_path, ahead=2)
    result = turn_end.push_lease_branch(conn, task_id)
    assert result.pushed, result.stderr
    head = _git(wt, "rev-parse", "HEAD")
    tip = _remote_sha(str(source), "main")
    assert file_gate.added_blobs(wt, head, [tip]) == [
        file_gate.Added("src/a.py", _git(wt, "rev-parse", "HEAD:src/a.py"))
    ]


def test_a_shallow_boundary_commit_is_never_read_as_adding_its_tree(mm_home, tmp_path):
    conn, task_id, wt, branch, source = _shallow_task(tmp_path, ahead=1, files=3)
    head = _git(wt, "rev-parse", "HEAD")
    with pytest.raises(file_gate.Unconnected):
        file_gate.added_blobs(wt, head, [])  # the range runs into the clone's boundary


def test_a_shallow_clone_too_far_behind_refuses_and_names_unshallow(mm_home, tmp_path, monkeypatch):
    monkeypatch.setattr(file_gate, "SHALLOW_DEEPEN_STEPS", (1,))
    conn, task_id, wt, branch, source = _shallow_task(tmp_path, ahead=4, files=3)
    result = turn_end.push_lease_branch(conn, task_id)
    assert not result.pushed
    assert "cannot be listed" in result.stderr and "git fetch --unshallow" in result.stderr
    assert _remote_sha(str(source), branch) is None


def test_a_shallow_clone_one_behind_the_forge_still_pushes(mm_home, tmp_path):
    conn, task_id, wt, branch, source = _shallow_task(tmp_path, ahead=1, files=3)
    result = turn_end.push_lease_branch(conn, task_id)
    assert result.pushed, result.stderr


# --------------------------------------------------------------------------- #
# A credential prompt never waits inside the supervisor
# --------------------------------------------------------------------------- #


def test_the_gates_git_calls_never_prompt_for_credentials(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["env"] = kwargs.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(file_gate.subprocess, "run", fake_run)
    # Every call with a limit runs in a process group of its own.
    monkeypatch.setattr(process_group, "run", fake_run)
    file_gate._git(str(tmp_path), "ls-remote", "origin")
    assert seen["env"].get("GIT_TERMINAL_PROMPT") == "0"
