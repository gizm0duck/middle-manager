"""The end-of-turn forge check reads each batch of moved tips with a few git processes.

After the check learned to judge every moved ref in growing batches, each tip was
still read by starting git several times (``rev-list``, ``diff-tree``, ``ls-tree``,
two ``cat-file``), about 85 ms a tip: on a made forge where 300 refs move each turn,
a local turn's end took about 27 s, and 1,000 moved refs about 89 s. A batch is now
read with one process per kind of read (``worker_push._read_tips``), whatever its
size. Because the risk is a tip judged with its neighbour's data, each answer is
tied to its request by id and counted, and the per-tip reader (``_read_ref``)
stays here as the oracle: the batched reader must say exactly what it says.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from middle_manager import (
    file_gate,
    git_door,
    process_group,
    repos,
    time_budget,
    turn_end,
    worker_push,
)
from middle_manager.state import init_db
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer

KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n"
RULES = file_gate.rules_for(None)


def _git(path, *args, input=None) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True, input=input
    ).stdout.strip()


def _repo(path: Path) -> tuple[Path, str]:
    """A repository with one commit on main: ``(its folder, that commit)``."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("# fixture\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    return path, _git(path, "rev-parse", "HEAD")


def _branches(repo: Path, files: list[dict[str, str]], prefix: str = "n") -> list[str]:
    """One branch per item of ``files`` (``{path: text}``), each one commit on main."""
    main = _git(repo, "rev-parse", "main")
    out = []
    for i, added in enumerate(files):
        msg = f"teammate {i}\n"
        out.append(f"commit refs/heads/{prefix}{i}\ncommitter T <t@example.com> 1700000000 +0000")
        out.append(f"data {len(msg)}\n{msg}from {main}")
        for path, text in added.items():
            data = text.encode()
            out.append(f"M 100644 inline {path}\ndata {len(data)}\n{text}")
        out.append("")
    _git(repo, "fast-import", "--quiet", input="\n".join(out) + "\n")
    return [_git(repo, "rev-parse", f"refs/heads/{prefix}{i}") for i in range(len(files))]


def _oracle(repo, wanted, held, tracked, allowed=frozenset()):
    return [
        worker_push._read_ref(str(repo), tip, kind, ref, held, tracked, RULES, allowed)
        for tip, kind, ref in wanted
    ]


def _read(repo, wanted, held, tracked, allowed=frozenset()):
    return worker_push._read_tips(str(repo), wanted, held, tracked, RULES, allowed)


def _same(got, want) -> bool:
    """Equal, and a refusal's items in the same order (the order an event lists them)."""
    return got == want and all(
        list(g.refused.items()) == list(w.refused.items())
        for g, w in zip(got, want, strict=True)
        if isinstance(w, worker_push._Read)
    )


def _commits(tips, prefix="n"):
    return [(tip, "commit", f"refs/heads/{prefix}{i}") for i, tip in enumerate(tips)]


# --------------------------------------------------------------------------- #
# Each answer is its own tip's
# --------------------------------------------------------------------------- #


def test_a_secret_between_two_clean_tips_refuses_exactly_that_tip(tmp_path):
    """The same path on every tip, a private key only in the middle one's content."""
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{"notes.txt": "a\n"}, {"notes.txt": KEY}, {"notes.txt": "c\n"}])

    got = _read(repo, _commits(tips), {base}, base)

    assert [isinstance(r, worker_push._Read) for r in got] == [True, True, True]
    assert [bool(r.refused) for r in got] == [False, True, False]
    [(item, why)] = got[1].refused.items()
    assert item.path == "notes.txt" and "private key" in why
    assert _same(got, _oracle(repo, _commits(tips), {base}, base))


def _tamper(monkeypatch, verb: str, change) -> None:
    """Pass every batched read through, but ``change(out)`` the answer of ``verb``'s."""
    real = worker_push._store_batch

    def store_batch(worktree, args, feed):
        answer = real(worktree, args, feed)
        if f"{' '.join(args)} ".startswith(f"{verb} "):
            answer.out = change(answer.out)
        return answer

    monkeypatch.setattr(worker_push, "_store_batch", store_batch)


def _swap_lines(out: bytes) -> bytes:
    lines = out.split(b"\n")
    lines[0], lines[1] = lines[1], lines[0]
    return b"\n".join(lines)


def _drop_last_commit(out: bytes) -> bytes:
    tokens = out.split(b"\0")
    headers = [i for i, t in enumerate(tokens) if t and not t.startswith(b":") and len(t) >= 40]
    return b"\0".join(tokens[: headers[-1]]) + b"\0"


def _one_more(out: bytes) -> bytes:
    first = out.split(b"\n", 1)[0].split(b" ")
    size = int(first[2])
    return out + out[: len(out.split(b"\n", 1)[0]) + 1 + size + 1]


@pytest.mark.parametrize(
    ("verb", "change"),
    [
        ("cat-file --batch-check", _swap_lines),  # right count, wrong order
        ("cat-file --batch-check", lambda out: out.rsplit(b"\n", 2)[0] + b"\n"),  # one short
        ("cat-file --batch", _one_more),  # one too many
        ("diff-tree", _drop_last_commit),  # one commit unanswered
        ("rev-list", lambda out: out + b"0 not-an-id\n"),  # something not asked
    ],
    ids=["order", "short", "extra", "diff-tree-short", "rev-list-garbage"],
)
def test_answers_that_do_not_match_by_id_and_count_leave_the_whole_batch_unread(
    tmp_path, monkeypatch, verb, change
):
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{f"f{i}.txt": f"{i}\n"} for i in range(4)])
    _tamper(monkeypatch, verb, change)

    got = _read(repo, [*_commits(tips), (base, None, "refs/heads/gone")], {base}, base)

    assert [r.why for r in got[:4]] == [worker_push._UNMATCHED] * 4, "never clean"
    assert got[4].tip_absent, "a tip the store lacks keeps its meaning"


# --------------------------------------------------------------------------- #
# A batch cut at its limit
# --------------------------------------------------------------------------- #


def _cut(monkeypatch, verb: str, keep) -> None:
    """``verb``'s read is cut at its limit after writing ``keep(out)`` of its answer."""
    real = worker_push._store_batch

    def store_batch(worktree, args, feed):
        answer = real(worktree, args, feed)
        if f"{' '.join(args)} ".startswith(f"{verb} "):
            return worker_push._Answer(keep(answer.out), "cut")
        return answer

    monkeypatch.setattr(worker_push, "_store_batch", store_batch)


def _first_answer_and_half(out: bytes) -> bytes:
    """``cat-file --batch``: the first answer whole, then half of the second's bytes."""
    header = out.split(b"\n", 1)[0]
    first = len(header) + 1 + int(header.split(b" ")[2]) + 1
    second = out[first:].split(b"\n", 1)[0]
    return out[: first + len(second) + 1 + int(second.split(b" ")[2]) // 2]


def test_a_cut_contents_read_keeps_the_tips_it_answered_and_leaves_the_rest_unread(
    tmp_path, monkeypatch
):
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{"a.txt": "one\n" * 50}, {"b.txt": "two\n" * 50}, {"c.txt": KEY}])
    wanted = _commits(tips)
    oracle = _oracle(repo, wanted, {base}, base)
    blobs = [
        _git(repo, "rev-parse", f"{tip}:{name}.txt") for tip, name in zip(tips, "abc", strict=True)
    ]
    _cut(monkeypatch, "cat-file --batch", _first_answer_and_half)

    got = _read(repo, wanted, {base}, base)

    for blob, result, want in zip(blobs, got, oracle, strict=True):
        if blob == min(blobs):  # asked first: its answer is whole
            assert _same([result], [want]), "answered in full: judged"
        else:
            # The half-written answer counts as not answered, as does the one never begun.
            assert result == worker_push._Lacking(worker_push._UNANSWERED)


def _first_commit_and_half(out: bytes) -> bytes:
    """``diff-tree``: the first commit's answer, the second's id and half its record."""
    tokens = out.split(b"\0")
    return b"\0".join(tokens[:4]) + b"\0" + tokens[4][:20]


def test_a_cut_diff_tree_keeps_each_commit_the_next_one_closes(tmp_path, monkeypatch):
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{"a.txt": "a\n"}, {"b.txt": "b\n"}, {"c.txt": "c\n"}])
    wanted = _commits(tips)
    oracle = _oracle(repo, wanted, {base}, base)
    _cut(monkeypatch, "diff-tree", _first_commit_and_half)

    got = _read(repo, wanted, {base}, base)

    assert _same(got[:1], oracle[:1]), "the first commit asked, closed by the second's id"
    assert got[1:] == [worker_push._Lacking(worker_push._UNANSWERED)] * 2


def test_a_cut_commit_list_finishes_no_tips_range(tmp_path, monkeypatch):
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{"a.txt": "a\n"}, {"b.txt": "b\n"}])
    _cut(monkeypatch, "rev-list", lambda out: out[: len(out) // 2])

    got = _read(repo, _commits(tips), {base}, base)

    assert got == [worker_push._Lacking(worker_push._UNANSWERED)] * 2


# --------------------------------------------------------------------------- #
# What the store lacks keeps its meaning
# --------------------------------------------------------------------------- #


def _loose(repo: Path, sha: str) -> Path:
    return repo / ".git" / "objects" / sha[:2] / sha[2:]


def _commit_on(repo: Path, branch: str, start: str, files: dict[str, str]) -> str:
    """A commit made the ordinary way, so its objects are loose (deletable one by one)."""
    _git(repo, "checkout", "-q", "-b", branch, start)
    for path, text in files.items():
        (repo / path).write_text(text)
        _git(repo, "add", "-f", path)
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", branch)
    _git(repo, "checkout", "-q", "main")
    return _git(repo, "rev-parse", branch)


def test_what_the_store_lacks_means_what_it_meant_tip_by_tip(tmp_path):
    """A tip absent and a content deleted, read in the batch; then a commit deleted from
    a range, which git refuses to list for the batch, so each tip is read on its own."""
    repo, base = _repo(tmp_path / "r")
    tips = [
        _commit_on(repo, "n0", "main", {"a.txt": "a\n"}),
        _commit_on(repo, "n1", "main", {".env": "TOKEN=x\n"}),
        _commit_on(repo, "n2", "main", {"c.txt": "c\n"}),
    ]
    _loose(repo, _git(repo, "rev-parse", f"{tips[0]}:a.txt")).unlink()  # a content gone
    absent = "0123456789abcdef0123456789abcdef01234567"
    wanted = [*_commits(tips), (absent, None, "refs/heads/absent")]

    got = _read(repo, wanted, {base}, base)

    assert _same(got, _oracle(repo, wanted, {base}, base))
    assert isinstance(got[0], worker_push._Lacking) and got[0].missing, "fetch it by id"
    assert got[1].refused and got[2].refused == {}
    assert got[3].tip_absent, "fetch it by name"

    deep = _commit_on(repo, "deep", "main", {"d.txt": "d\n"})
    on_top = _commit_on(repo, "on-top", "deep", {"e.txt": "e\n"})
    _loose(repo, deep).unlink()  # a commit in the middle of a range gone
    wanted.append((on_top, "commit", "refs/heads/on-top"))

    got = _read(repo, wanted, {base}, base)

    assert _same(got, _oracle(repo, wanted, {base}, base))
    assert isinstance(got[4], worker_push._Lacking), "never 'nothing to check'"
    assert got[1].refused and got[3].tip_absent


def test_a_range_that_reaches_the_shallow_boundary_is_still_deepened(tmp_path):
    forge, _base = _repo(tmp_path / "forge")
    for n in range(3):
        (forge / f"h{n}.txt").write_text(f"{n}\n")
        _git(forge, "add", ".")
        _git(forge, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "h")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth=1", f"file://{forge}", str(clone))
    tip = _git(clone, "rev-parse", "HEAD")
    wanted = [(tip, "commit", "refs/heads/main")]

    got = _read(clone, wanted, set(), None)

    assert _same(got, _oracle(clone, wanted, set(), None)) and got[0].shallow


# --------------------------------------------------------------------------- #
# A few processes a batch, and no pipe that stalls
# --------------------------------------------------------------------------- #


def test_a_thousand_tips_take_six_git_processes_and_answers_past_any_pipe_buffer(
    tmp_path, monkeypatch
):
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{f"dir/file-{i:04d}.txt": f"{i}\n" * 20} for i in range(1000)])
    wanted = _commits(tips)
    started: list[str] = []
    sizes: dict[str, int] = {}
    real_run = process_group.run

    def run(argv, **kwargs):
        verb, _rest = git_door.command_of(argv[1:])
        started.append(verb)
        done = real_run(argv, **kwargs)
        sizes[verb] = sizes.get(verb, 0) + len(done.stdout)
        return done

    monkeypatch.setattr(process_group, "run", run)
    began = time.monotonic()

    got = _read(repo, wanted, {base}, base)

    assert time.monotonic() - began < 60
    # Sizes and contents from cat-file; the paths already tracked, 500 a call.
    assert started == ["rev-list", "diff-tree", "ls-tree", "ls-tree", "cat-file", "cat-file"]
    assert max(sizes.values()) > 64 * 1024, "past a pipe buffer: read as it is written"
    monkeypatch.setattr(process_group, "run", real_run)
    sample = list(range(0, 1000, 50))
    assert _same([got[i] for i in sample], _oracle(repo, [wanted[i] for i in sample], {base}, base))
    assert all(isinstance(r, worker_push._Read) and not r.refused for r in got)


def test_tags_on_blobs_and_trees_refs_sharing_a_tip_and_merges_read_as_tip_by_tip(tmp_path):
    repo, base = _repo(tmp_path / "r")
    tips = _branches(repo, [{"x.txt": "x\n"}, {"id_rsa": "k\n"}, {"y.txt": KEY}])
    _git(repo, "checkout", "-q", "n0")
    _git(
        repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "merge", "-q", "n1", "-m", "m"
    )
    merge = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    blob = _git(repo, "rev-parse", f"{tips[2]}:y.txt")
    tree = _git(repo, "rev-parse", f"{tips[1]}^{{tree}}")
    allowed = {file_gate.Added(path="id_rsa", blob=_git(repo, "rev-parse", f"{tips[1]}:id_rsa"))}
    wanted = [
        *_commits(tips),
        (merge, "commit", "refs/heads/merged"),
        (blob, "blob", "refs/tags/key.pem"),
        (blob, "blob", "refs/tags/plain"),
        (tree, "tree", "refs/tags/a-tree"),
        (base, "commit", "refs/heads/held"),
        (tips[0], "tag", "refs/tags/odd"),
    ]

    for allowed_now in (frozenset(), allowed):
        got = _read(repo, wanted, {base}, base, allowed_now)
        assert _same(got, _oracle(repo, wanted, {base}, base, allowed_now))
    assert got[4].refused and got[5].refused, "a blob is gated under each ref's name"
    assert got[3].new[0] == merge and tips[1] in got[3].new, "a merge's range is its own"
    assert got[7] == worker_push._Read("commit", [], {}), "a tip the held tips have: nothing new"
    assert "does not read" in got[8].why


# --------------------------------------------------------------------------- #
# The whole check: the oracle beside every batched read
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


def _first_turn(client, name):
    task_id = client.dispatch_task(repo=name, title="t", instructions="NODONE")["task_id"]
    deadline = time.monotonic() + 60
    while client.task_status(task_id)["task"]["status"] not in {
        "worker_done",
        turn_end.WORKER_STOPPED,
        "failed",
        "blocked",
    }:
        assert time.monotonic() < deadline, "the first turn never ended"
        time.sleep(0.05)
    return task_id


def _events(kind):
    rows = init_db().execute("SELECT payload FROM events WHERE kind = ? ORDER BY id", (kind,))
    return [json.loads(r["payload"]) for r in rows.fetchall()]


def _with_oracle(monkeypatch) -> list:
    """Run the per-tip reader beside every batched read; the differences, if any."""
    real = worker_push._read_tips
    seen: list = []

    def both(worktree, wanted, held, tracked, rules, allowed):
        got = real(worktree, wanted, held, tracked, rules, allowed)
        want = [
            worker_push._read_ref(worktree, tip, kind, ref, held, tracked, rules, allowed)
            for tip, kind, ref in wanted
        ]
        seen.append(
            (len(wanted), [] if _same(got, want) else list(zip(wanted, got, want, strict=True)))
        )
        return got

    monkeypatch.setattr(worker_push, "_read_tips", both)
    return seen


def _made_forge(forge: Path, count: int) -> list[str]:
    """``count`` moved refs, as a busy forge moves them: mostly clean, a few secrets."""
    files = []
    for i in range(count):
        if i % 50 == 7:
            files.append({f"keys/k{i}.txt": KEY})
        elif i % 50 == 21:
            files.append({f"conf/{i}/.env": f"TOKEN={i}\n"})
        else:
            files.append({f"d{i % 10}/f{i}.txt": f"{i}\n"})
    return _branches(forge, files, prefix=f"busy-{time.monotonic_ns()}/n")


@pytest.mark.integration
@pytest.mark.parametrize("slow", [0.0, 0.3], ids=["local", "slow"])
def test_the_check_judges_a_busy_forge_exactly_as_tip_by_tip(
    server, source_repo, tmp_path, monkeypatch, slow
):
    """A shallow, blob-less clone of a forge where 100 refs moved: every batched read
    (before a fetch by name, before a fetch by id, after both) says what the per-tip
    reader says, and the check finishes with each secret refused. (The same oracle
    beside 100, 300 and 1,000 moved refs takes minutes a run, so it stays out of the
    suite; the pull request that brought the batched reader says what it found.)"""
    count = 100
    _srv, client = server
    _git(source_repo, "config", "uploadpack.allowFilter", "true")
    _git(source_repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    url = f"file://{source_repo}"
    monkeypatch.setattr(repos, "_resolve_source", lambda source: source)
    added = repos.add_repo(url, name="busy", forge_url=url, sparse=[], depth=1)
    task_id = _first_turn(client, added.name)
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    if slow:
        script = tmp_path / "upload-pack"
        script.write_text(f'#!/bin/sh\nsleep {slow}\nexec git upload-pack "$@"\n')
        script.chmod(0o755)
        for remote in ("origin", repos.FORGE_REMOTE):
            _git(added.local_path, "config", f"remote.{remote}.uploadpack", str(script))
    tips = _made_forge(Path(source_repo), count)
    seen = _with_oracle(monkeypatch)

    worker_push.check_all(
        conn, task_id, launch_refs=launch, during_turn=True, budget=time_budget.Budget(600)
    )

    assert sum(n for n, _ in seen) >= 2 * count, "read before and after the fetches"
    assert [diff for _n, diff in seen if diff] == []
    assert sum(e["refs"] for e in _events(worker_push.REFS_GATED)) == count
    refused = {e["tip"] for e in _events(worker_push.REF_MOVED) if e["gate"] == "refused"}
    assert refused == {tip for i, tip in enumerate(tips) if i % 50 in (7, 21)}


@pytest.mark.integration
def test_a_read_cut_with_the_budget_keeps_what_it_answered_and_earlier_batches(
    server, source_repo, monkeypatch
):
    """The second batch's contents read is cut as the budget runs out: the first batch
    stays judged, the second's tips git answered in full stay judged, the rest of it
    and the batch never started are left unexamined for the next check."""
    _srv, client = server
    monkeypatch.setattr(worker_push, "FETCH_CAP", 5)
    monkeypatch.setattr(worker_push, "BATCH_MAX", 5)
    added = repos.add_repo(source_repo)
    task_id = _first_turn(client, added.name)
    conn = init_db()
    launch, _found = worker_push.read_at_launch(conn, task_id)
    _branches(Path(source_repo), [{f"f{i}.txt": f"{i}\n" * 30} for i in range(12)], "cut/n")
    clock = [0.0]
    budget = time_budget.Budget(60, clock=lambda: clock[0])
    real = worker_push._store_batch
    reads: list[list[str]] = []

    def store_batch(worktree, args, feed):
        answer = real(worktree, args, feed)
        if args[:2] == ["cat-file", "--batch"]:
            reads.append(feed.split())
            if len(reads) == 2:  # the second batch's: cut, the budget spent with it
                clock[0] = 61.0
                return worker_push._Answer(_first_answer_and_half(answer.out), "cut")
        return answer

    monkeypatch.setattr(worker_push, "_store_batch", store_batch)

    worker_push.check_all(conn, task_id, launch_refs=launch, during_turn=True, budget=budget)

    [gated] = _events(worker_push.REFS_GATED)
    [line] = _events(worker_push.REFS_UNEXAMINED)
    assert gated["refs"] == 5 + 1, "the first batch, and the one tip answered in the second"
    assert line["count"] == 12 - 6 and line["reasons"] == [worker_push.TIME_RAN_OUT]
    assert not set(line["refs"]) & {g["ref"] for g in gated["gated"]}
