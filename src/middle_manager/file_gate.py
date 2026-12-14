"""Secret-shaped and oversized files never ride an auto-commit or an mm push.

A worker that writes an un-ignored ``.env`` or a private key and finishes
without committing got it committed by the supervisor's safety commit, and the
rescue push sent it to the forge with nobody looking. Two gates now stand in the
way, both reading the same rules:

1. **The auto-commit** holds such a file back, commits the rest, and names the
   file and why in the task's ``autocommit`` event and its end-of-turn line. It
   never refuses the turn over one. The file is not evidence, so ``mm worktree
   prune`` keeps the slot and names it; ``mm task close`` is the way out.
2. **Every push mm makes** — the rescue push, ``mm task push`` and ``mm deliver``,
   including a delivery of a branch that is already pushed — reads every commit
   the forge's default branch does not hold (asked of the forge, never a local
   ref) and each content those commits give a file, and refuses, pushing nothing,
   when one is caught, then pushes exactly the commit it checked.
   ``mm deliver N --allow-file PATH --reason "..."`` lets that path's content at
   the head through (``--allow-history PATH`` each content only in history) and
   records each by blob id; the record holds for every later push of the task and
   of the layers above it. The rescue push makes no decision.

What counts, for an added file only (a file the repository already tracks is
never caught):

- its name (:data:`DEFAULT_SECRET_NAMES`, matched against the file's base name in
  any letter case, last match wins, ``!`` exempts);
- its content: a file under :data:`CONTENT_SCAN_BYTES` holding ``-----BEGIN``
  followed by ``PRIVATE KEY-----`` anywhere (after a UTF-8 byte-order mark; UTF-16
  is not read);
- its size: over :data:`DEFAULT_MAX_FILE_BYTES`.

The names and the cap live in the ``[files]`` table of the config; a repository
adds names, or exempts one with ``!name``, through ``mm repo set --secret-names``.

Two limits, stated where the refusal is: a worker's git refuses a push
(:mod:`middle_manager.worker_push`), but one that works around that on purpose
is not stopped at push time; the end of its turn reads the forge, runs this gate
over what it pushed and stops the turn, and ``mm deliver`` still refuses. And a
file that is already on the forge has leaked — the refusal says so and says to
rotate the secret.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import posixpath
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from middle_manager import git_door, time_budget

#: Base-name patterns of files that usually hold a secret. Last match wins; a
#: leading ``!`` exempts (the ``.env`` templates people do commit).
DEFAULT_SECRET_NAMES: tuple[str, ...] = (
    ".env",
    ".env.*",
    "!.env*.example",
    "!.env*.sample",
    "!.env*.template",
    "!.env*.dist",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "*.keystore",
)

#: An added file larger than this is held back (auto-commit) or refused (push).
DEFAULT_MAX_FILE_BYTES = 5 * 1024 * 1024

#: Only files smaller than this are read for a private-key block.
CONTENT_SCAN_BYTES = 64 * 1024

#: How long one git call of the push gate may take.
GIT_TIMEOUT_SECONDS = 120

#: How far, in commits, a shallow clone's copy of the forge's default branch is
#: deepened, step by step, when the range reaches the clone's shallow boundary
#: before it reaches that branch. Past the last step the push is refused.
SHALLOW_DEEPEN_STEPS: tuple[int, ...] = (50, 500)


@dataclass(frozen=True)
class FileRules:
    """The names and the size cap one check applies."""

    names: tuple[str, ...] = DEFAULT_SECRET_NAMES
    max_bytes: int = DEFAULT_MAX_FILE_BYTES


def parse_names(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Comma-separated (or listed) name patterns, blanks dropped."""
    if value is None:
        return ()
    parts = value.split(",") if isinstance(value, str) else list(value)
    return tuple(part.strip() for part in parts if str(part).strip())


def rules_for(repo_row=None, *, extra_names: Iterable[str] = ()) -> FileRules:
    """The config's ``[files]`` rules, with the repository's own names after them.

    A repository's names come last, so ``!.npmrc`` there exempts a default and
    ``*.secret`` adds one. A config that cannot be read means the defaults: a broken
    config must never open this gate.
    """
    names: tuple[str, ...] = DEFAULT_SECRET_NAMES
    max_bytes = DEFAULT_MAX_FILE_BYTES
    try:
        from middle_manager.config import load_config

        policy = load_config(validate=False).files
        names = tuple(policy.secret_names)
        max_bytes = int(policy.max_file_bytes)
    except Exception:  # noqa: BLE001 - no or broken config: the defaults stand
        pass
    extra: tuple[str, ...] = tuple(extra_names)
    if repo_row is not None:
        with contextlib.suppress(IndexError, KeyError, TypeError):
            extra += parse_names(repo_row["secret_names"])
    return FileRules(names=names + extra, max_bytes=max_bytes)


def name_is_secret(path: str, names: Iterable[str]) -> bool:
    """Whether ``path``'s base name matches; letter case never matters.

    ``.ENV`` is the same file as ``.env`` on macOS and Windows, and a secret
    either way.
    """
    base = posixpath.basename(path).casefold()
    caught = False
    for rule in names:
        negated = rule.startswith("!")
        pattern = (rule[1:] if negated else rule).casefold()
        if pattern and fnmatch.fnmatchcase(base, pattern):
            caught = not negated
    return caught


def _human(size: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size} bytes"


#: A PEM or PGP private-key header anywhere in the file: indented, inside a YAML block,
#: or escaped inside JSON, as a cloud service-account file carries its key.
_KEY_HEADER = re.compile(rb"-----BEGIN[A-Z0-9 ]{0,40}PRIVATE KEY( BLOCK)?-----")
_BOM = b"\xef\xbb\xbf"


def holds_private_key(data: bytes) -> bool:
    """Whether ``data`` holds a private-key header, after any UTF-8 byte-order mark.

    UTF-16 text is not decoded: it is outside the rule.
    """
    return _KEY_HEADER.search(data.removeprefix(_BOM)) is not None


def why_caught(
    path: str, *, size: int | None, read: Callable[[], bytes] | None, rules: FileRules
) -> str | None:
    """Why ``path`` may not be committed or pushed, or None when it may.

    ``read`` returns the file's bytes; it is called only for a file under
    :data:`CONTENT_SCAN_BYTES`.
    """
    if name_is_secret(path, rules.names):
        return f"its name ({posixpath.basename(path)}) is one that usually holds a secret"
    if size is not None and size > rules.max_bytes:
        return f"it is {_human(size)}, over the {_human(rules.max_bytes)} cap"
    if size is not None and size < CONTENT_SCAN_BYTES and read is not None:
        try:
            data = read()
        except OSError:
            data = b""
        if data and holds_private_key(data):
            return "it holds a private key (a -----BEGIN … PRIVATE KEY----- block)"
    return None


# --------------------------------------------------------------------------- #
# Gate 1: files in a worktree, before the auto-commit
# --------------------------------------------------------------------------- #


def check_worktree(worktree: str, paths: Iterable[str], rules: FileRules) -> dict[str, str]:
    """``{path: reason}`` for the new files in ``worktree`` that must not be committed."""
    caught: dict[str, str] = {}
    for path in paths:
        full = os.path.join(worktree, path)
        size = None if os.path.islink(full) or not os.path.isfile(full) else os.path.getsize(full)

        def read(full: str = full) -> bytes:
            with open(full, "rb") as fh:
                return fh.read(CONTENT_SCAN_BYTES)

        reason = why_caught(path, size=size, read=read if size is not None else None, rules=rules)
        if reason:
            caught[path] = reason
    return caught


# --------------------------------------------------------------------------- #
# Gate 2: the files a push would add
# --------------------------------------------------------------------------- #


class GateError(RuntimeError):
    """The push gate could not read the range, so nothing may be pushed."""


class Unread(GateError):
    """Some content the range adds is not in the object store, so it was not read.

    The gate says clean only when it read every content it was asked about: a
    content it could not read is never judged by its name alone. ``missing`` names
    the objects, for a caller that can fetch them from the forge.
    """

    def __init__(self, message: str, missing: list[str]) -> None:
        super().__init__(message)
        self.missing = missing


class Unconnected(GateError):
    """The range reached the shallow clone's boundary before any excluded tip.

    A commit in the clone's shallow file is held without its parents, so its
    patch would be its whole tree. That boundary came from the forge, not from
    the task, so it is never read as adding anything.
    """


@dataclass(frozen=True)
class Added:
    """One content a commit in the range gave a file: its path and its blob id."""

    path: str
    blob: str


def _git(
    worktree: str, *args: str, stdin: bytes | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    try:
        return git_door.run(
            ["--literal-pathspecs", *args],
            cwd=worktree,
            input=stdin,
            # Inside a forge check's budget, what is left of it if that is less.
            timeout=time_budget.limit(GIT_TIMEOUT_SECONDS),
            # A credential prompt would wait out the timeout inside the supervisor.
            # ``env`` adds to it (a caller that must not fetch says so, or switches
            # the slot's graft and shallow files off: kept, as a read may).
            env={
                **git_door.without_git_env(os.environ),
                "GIT_TERMINAL_PROMPT": "0",
                # A graft file in the slot would change the parents git reports, and
                # hide a commit from every range: never read (replace refs are off
                # already, :func:`git_door.without_git_env`).
                "GIT_GRAFT_FILE": os.path.join(os.devnull, "mm-none"),
                **(env or {}),
            },
            keep_git_env=True,
            text=False,
        )
    except time_budget.OutOfTime as exc:
        raise GateError(str(exc)) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise GateError(f"git could not list the files this push adds: {exc}") from exc


def _chunks(items: list[str], size: int = 500):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _tree_blobs(
    worktree: str, commit: str, paths: list[str], *, env: dict[str, str] | None = None
) -> dict[str, str]:
    """``{path: blob}`` for those of ``paths`` the tree of ``commit`` holds.

    500 paths per call, so a branch that adds thousands of files never overruns
    the argument limit.
    """
    found: dict[str, str] = {}
    for chunk in _chunks(sorted(set(paths))):
        proc = _git(worktree, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *chunk, env=env)
        if proc.returncode != 0:
            raise GateError(f"git could not read the tree of {commit[:12]}")
        for record in proc.stdout.split(b"\0"):
            meta, _, name = record.partition(b"\t")
            fields = meta.split()
            if len(fields) == 3:
                found[name.decode("utf-8", "surrogateescape")] = fields[2].decode()
    return found


def _commit_exists(worktree: str, ref: str, *, env: dict[str, str] | None = None) -> bool:
    return (
        _git(worktree, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", env=env).returncode == 0
    )


def added_blobs(
    worktree: str,
    head: str,
    exclude: Iterable[str],
    *,
    tracked: str | None = None,
    env: dict[str, str] | None = None,
) -> list[Added]:
    """Every content any commit in ``head --not exclude`` gave a file ``tracked`` lacks.

    The commits count, not the head's tree: a secret added in one commit and
    deleted in the next is still in what the push sends, and so is each later
    version of an added file (an override covers one content). Rename detection is
    off, so `git mv .env.example .env` adds ``.env``. A path the forge's default
    branch (``tracked``) holds is never caught: the repository already tracks it.

    Listed with plumbing (``rev-list`` into ``diff-tree``), which reads none of
    the user's ``log.*`` settings: ``log.showSignature`` once put signature text
    in front of each commit's first file and hid it, and ``log.showRoot false``
    hid a root commit. Output the parser does not understand refuses. A range
    that reaches the shallow clone's boundary is :class:`Unconnected`.
    """
    from middle_manager import repos

    listed = _git(
        worktree, "rev-list", head, "--not", *[ref for ref in exclude if ref], "--", env=env
    )
    if listed.returncode != 0:
        said = listed.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise GateError(
            f"git could not list the commits {head[:12]} adds"
            + (": " + " ".join(said) if said else "")
        )
    commits = listed.stdout.decode().split()
    boundary = repos.shallow_roots(worktree).intersection(commits)
    if boundary:
        raise Unconnected(
            f"the range reaches the shallow clone's boundary at {sorted(boundary)[0][:12]} "
            "before the forge's branch"
        )
    return added_by(worktree, commits, tracked=tracked, env=env)


def added_by(
    worktree: str,
    commits: list[str],
    *,
    tracked: str | None = None,
    env: dict[str, str] | None = None,
) -> list[Added]:
    """Every content one of ``commits`` gave a file ``tracked`` lacks (:func:`added_blobs`).

    For a caller that listed the commits itself: the ones a ref on the forge gained
    that nothing mm pushed and nothing the forge held before holds
    (:mod:`middle_manager.worker_push`). ``env`` is added to git's environment.
    """
    if not commits:
        return []
    proc = _git(
        worktree,
        "diff-tree",
        "--stdin",
        "--root",
        "-r",
        # `-m --first-parent` diffs a merge against every parent in diff-tree.
        "--diff-merges=first-parent",
        "--no-renames",
        "--diff-filter=AMT",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-commit-id",
        stdin="".join(f"{sha}\n" for sha in commits).encode(),
        env=env,
    )
    if proc.returncode != 0:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise GateError(
            f"git could not list the files {commits[0][:12]} adds"
            + (": " + " ".join(said) if said else "")
        )
    found: list[Added] = []
    seen: set[Added] = set()
    for added in _raw_records(proc.stdout):
        if added not in seen:
            seen.add(added)
            found.append(added)
    if tracked and found:
        known = _tree_blobs(worktree, tracked, [a.path for a in found], env=env)
        found = [a for a in found if a.path not in known]
    return found


def added_in_tree(
    worktree: str, tree: str, *, tracked: str | None = None, env: dict[str, str] | None = None
) -> list[Added]:
    """Every file a tree holds that ``tracked`` lacks: a ref that points at a tree.

    A tag may name a tree rather than a commit; whatever it holds is on the forge
    under that name, so the tree is gated as if one commit added all of it.
    """
    proc = _git(worktree, "ls-tree", "-r", "-z", "--full-tree", tree, env=env)
    if proc.returncode != 0:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise GateError(
            f"git could not list the files of the tree {tree[:12]}"
            + (": " + " ".join(said) if said else "")
        )
    found: list[Added] = []
    for record in proc.stdout.split(b"\0"):
        meta, _, name = record.partition(b"\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == b"blob":
            found.append(
                Added(path=name.decode("utf-8", "surrogateescape"), blob=fields[2].decode())
            )
    if tracked and found:
        known = _tree_blobs(worktree, tracked, [a.path for a in found], env=env)
        found = [a for a in found if a.path not in known]
    return found


def _raw_records(out: bytes) -> Iterable[Added]:
    """The ``Added`` records of ``diff-tree --raw -z`` output, failing closed.

    Each record is ``:<mode> <mode> <blob> <blob> <status>`` then its path. Any
    other token (other than the empty one after the last NUL) is a
    :class:`GateError`: a skipped token once hid a file.
    """
    tokens = out.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    i = 0
    while i < len(tokens):
        meta = tokens[i]
        fields = meta[1:].split() if meta.startswith(b":") else []
        if len(fields) != 5 or i + 1 >= len(tokens):
            raise GateError(
                "git listed the files this push adds in a form mm does not read: "
                + meta[:80].decode("utf-8", "replace")
            )
        path = tokens[i + 1].decode("utf-8", "surrogateescape")
        i += 2
        if fields[1] == b"160000":
            continue  # a submodule: a commit, not a file
        yield Added(path=path, blob=fields[3].decode())


def _batch(
    worktree: str, blobs: list[str], *, contents: bool, env: dict[str, str] | None = None
) -> dict:
    """Sizes (``contents=False``) or bytes of ``blobs``, through one ``cat-file`` call."""
    if not blobs:
        return {}
    mode = "--batch" if contents else "--batch-check"
    proc = _git(
        worktree, "cat-file", mode, stdin="".join(f"{b}\n" for b in blobs).encode(), env=env
    )
    if proc.returncode != 0:
        raise GateError(f"git could not read the files this push adds (cat-file {mode})")
    out, pos, found = proc.stdout, 0, {}
    for blob in blobs:
        line_end = out.find(b"\n", pos)
        if line_end < 0:
            break
        header = out[pos:line_end].split()
        pos = line_end + 1
        if len(header) != 3 or not header[2].isdigit():
            continue  # "<id> missing"
        size = int(header[2])
        if contents:
            found[blob] = out[pos : pos + size]
            pos += size + 1
        else:
            found[blob] = size
    return found


def check_added(
    added: list[Added], worktree: str, rules: FileRules, *, env: dict[str, str] | None = None
) -> dict[Added, str]:
    """``{added: reason}`` for each content the rules catch, read by blob id.

    Every content is read, or none is judged: one the object store does not hold
    raises :class:`Unread` naming it, and is never passed on its name alone (a
    private key whose blob was deleted once read as clean).
    """
    blobs = sorted({a.blob for a in added})
    sizes = _batch(worktree, blobs, contents=False, env=env)
    data = _batch(worktree, to_read(blobs, sizes), contents=True, env=env)
    return judge_read(added, sizes, data, rules)


def to_read(blobs: Iterable[str], sizes: dict[str, int]) -> list[str]:
    """Those of ``blobs`` whose bytes the rules read: not empty, under the scan limit."""
    return [b for b in blobs if 0 < sizes.get(b, 0) < CONTENT_SCAN_BYTES]


def judge_read(
    added: list[Added], sizes: dict[str, int], data: dict[str, bytes], rules: FileRules
) -> dict[Added, str]:
    """:func:`check_added`'s verdict on contents already read: ``sizes`` and ``data`` by blob.

    A blob absent from ``sizes`` (or, read for its bytes, from ``data``) is one the
    object store does not hold: :class:`Unread` names it. A caller that read many
    refs' blobs at once judges each ref's own ``added`` here, so both paths say the
    same thing about the same content.
    """
    blobs = sorted({a.blob for a in added})
    small = to_read(blobs, sizes)
    missing = [b for b in blobs if b not in sizes] + [b for b in small if b not in data]
    if missing:
        raise Unread(
            f"{len(missing)} content(s) it adds are not in the object store "
            f"({', '.join(m[:12] for m in missing[:3])}{', ...' if len(missing) > 3 else ''})",
            missing,
        )
    caught: dict[Added, str] = {}
    for item in added:
        blob = data.get(item.blob)
        reason = why_caught(
            item.path,
            size=sizes.get(item.blob),
            read=(lambda blob=blob: blob) if blob is not None else None,
            rules=rules,
        )
        if reason:
            caught[item] = reason
    return caught


def check_range(
    worktree: str,
    base: str,
    head: str,
    rules: FileRules,
    *,
    tracked_refs: Iterable[str] = (),
) -> dict[Added, str]:
    """``{added: reason}`` for every content ``base..head`` adds that may not be pushed.

    ``tracked_refs`` are left out of the range too, and the first one is the tree
    whose paths count as already tracked.
    """
    refs = [ref for ref in tracked_refs if ref]
    added = added_blobs(worktree, head, [base, *refs], tracked=refs[0] if refs else None)
    return check_added(added, worktree, rules)


def by_path(caught: dict[Added, str]) -> dict[str, str]:
    """One reason per path, for the words a person reads."""
    named: dict[str, str] = {}
    for item, why in caught.items():
        named.setdefault(item.path, why)
    return named


def describe(caught: dict[str, str]) -> str:
    return "; ".join(f"{path} ({reason})" for path, reason in sorted(caught.items()))


def refusal(
    caught: dict[str, str],
    *,
    leaked: set[str],
    remote_ref: str,
    override: str,
) -> str:
    """The words a refused push says: what, why, what is already out, what to do."""
    text = f"refusing to push: this branch adds {len(caught)} file(s) mm will not push: " + (
        describe(caught)
    )
    if leaked:
        text += (
            f". Already on the forge ({remote_ref}): {', '.join(sorted(leaked))} — treat "
            "any secret in it as leaked and rotate it; removing the file now does not "
            "unpublish it"
        )
    text += f". Rewrite the branch's history without it, or {override}"
    return text


def _where(reason: str, *, at_head: int, in_history: int) -> str:
    """``reason`` plus how many contents of the file there are and where each one is.

    A push sends every content in the range, not just the head's, so a file with
    a placeholder at the head and a real token in history must say so.
    """
    if at_head + in_history == 1:
        return f"{reason}; {'at the head' if at_head else 'only in history'}"
    return (
        f"{reason}; {at_head + in_history} contents: {at_head} at the head, "
        f"{in_history} only in history"
    )


# --------------------------------------------------------------------------- #
# The push gate for a task's branch
# --------------------------------------------------------------------------- #

OVERRIDE_EVENT = "file_gate_override"


def _layers(conn, task) -> list:
    """The task's row and the row of every stack layer below it, bottom last."""
    rows: list = []
    current = task
    while current is not None and current["id"] not in {row["id"] for row in rows}:
        rows.append(current)
        below = current["stacked_on_task"]
        current = (
            conn.execute("SELECT * FROM tasks WHERE id = ?", (below,)).fetchone() if below else None
        )
    return rows


def recorded_overrides(conn, task) -> set[Added]:
    """The files a person already let through, on this task or a stack layer below it.

    An override is tied to the content it was given for: the same path with other
    content needs a new decision.
    """
    import json

    ids = [row["id"] for row in _layers(conn, task)]
    rows = conn.execute(
        f"SELECT payload FROM events WHERE kind = ? AND task_id IN ({','.join('?' * len(ids))})",
        (OVERRIDE_EVENT, *ids),
    ).fetchall()
    allowed: set[Added] = set()
    for row in rows:
        try:
            files = json.loads(row["payload"]).get("files") or []
        except (TypeError, ValueError, AttributeError):
            continue
        for entry in files:
            if isinstance(entry, dict) and entry.get("path") and entry.get("blob"):
                allowed.add(Added(path=entry["path"], blob=entry["blob"]))
    return allowed


def forge_tips(
    worktree: str, remote: str, branches: Iterable[str], *, env: dict[str, str] | None = None
) -> dict[str, str]:
    """``{branch: sha}`` as the forge reports them now, each commit fetched here.

    Asked of the forge itself (``ls-remote``), never read from a local ref: a
    worker shares the clone's refs and could move any of them. A branch the forge
    does not have is left out. A forge that cannot be asked is a :class:`GateError`.
    """
    from middle_manager import repos

    wanted = [b for b in dict.fromkeys(branches) if b]
    for _attempt in range(3):
        proc = _git(worktree, "ls-remote", remote, *(f"refs/heads/{b}" for b in wanted))
        if proc.returncode != 0:
            said = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-2:]
            raise GateError(
                f"the forge ({remote}) could not be asked for its branches"
                + (": " + " ".join(said) if said else "")
            )
        tips: dict[str, str] = {}
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            sha, _, ref = line.partition("\t")
            name = ref.removeprefix("refs/heads/")
            if ref.startswith("refs/heads/") and name in wanted:
                tips[name] = sha.strip()
        missing = [b for b, sha in tips.items() if not _commit_exists(worktree, sha, env=env)]
        if not missing:
            return tips
        shallow = repos.is_shallow(worktree)
        if shallow is None:
            # A depth in a full clone makes it shallow; none in a shallow one pulls in
            # history. Unknown is not guessed: the gate refuses, saying why.
            raise GateError(
                f"the forge's {', '.join(missing)} could not be fetched to compare: whether "
                "the worktree is a shallow clone could not be read"
            )
        fetched = _git(
            worktree,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            *(["--depth", "1"] if shallow else []),
            remote,
            *(f"refs/heads/{b}" for b in missing),
        )
        if fetched.returncode != 0:
            raise GateError(f"the forge's {', '.join(missing)} could not be fetched to compare")
        if shallow:
            repos.reconnect_shallow(worktree)
    raise GateError("the forge's branches kept moving while mm read them; try again")


@dataclass
class PushCheck:
    """What the gate found for one push of a task's branch."""

    #: Every content the rules catch in the range, decided or not.
    caught: dict[Added, str]
    #: The caught contents no recorded override covers.
    undecided: dict[Added, str]
    #: Why the push is refused, or None when it may go.
    refusal: str | None
    #: The undecided contents the caller's ``--allow-file`` and ``--allow-history``
    #: cover, for it to record with the override.
    let_through: dict[Added, str] = field(default_factory=dict)
    #: An allow flag that covers no caught content, in words, for the caller to refuse.
    unmatched: list[str] = field(default_factory=list)
    #: The objects the range adds that the store lacks, when that is why it was not
    #: read (a read with lazy fetching off): for the caller to fetch in one request.
    missing: list[str] = field(default_factory=list)
    #: The forge's tip of every branch the gate asked about, "" for one it has none
    #: of, read moments ago, each commit fetched here: a clean push's caller reuses
    #: it (``repos.prepare_shallow_push``) instead of asking the forge again.
    tips: dict[str, str] = field(default_factory=dict)


def _deepen(worktree: str, remote: str, branch: str, commits: int) -> None:
    """Fetch ``commits`` more of ``branch``'s history below the shallow boundary."""
    from middle_manager import repos

    fetched = _git(
        worktree,
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        f"--deepen={commits}",
        remote,
        f"refs/heads/{branch}",
    )
    if fetched.returncode != 0:
        raise GateError(f"the forge's {branch} could not be deepened to compare")
    repos.reconnect_shallow(worktree)


def _added_connected(
    worktree: str,
    remote: str,
    default_branch: str,
    head: str,
    exclude: list[str],
    tracked: str,
    *,
    env: dict[str, str] | None = None,
) -> list[Added]:
    """:func:`added_blobs`, deepening a shallow clone's default branch until it connects."""
    for step in (0, *SHALLOW_DEEPEN_STEPS):
        if step:
            _deepen(worktree, remote, default_branch, step)
        try:
            return added_blobs(worktree, head, exclude, tracked=tracked, env=env)
        except Unconnected as exc:
            why = str(exc)
    raise GateError(
        f"{why}, even {sum(SHALLOW_DEEPEN_STEPS)} commits deeper; run `git fetch "
        f"--unshallow {remote}` in the clone, or deliver from a full clone"
    )


def check_task_push(
    conn,
    task,
    *,
    worktree: str,
    remote: str,
    head: str | None = None,
    allow_paths: Iterable[str] = (),
    allow_history: Iterable[str] = (),
    env: dict[str, str] | None = None,
) -> PushCheck:
    """Check the commits a push of ``head`` (the worktree's HEAD by default) would carry.

    The caller pushes exactly ``head``, never ``HEAD`` resolved again: a commit
    made after the check would ride the push unchecked.

    The range is every commit reachable from the head that the forge's default
    branch does not hold, as the forge reports it now (never a local branch, never
    the recorded base). That covers commits the forge has nowhere, the layers below
    a stacked task, and a branch the worker already pushed itself, which delivery
    must still refuse. A plain starting branch (not a task) the forge holds is left
    out too. A caught content is let through only by a recorded override for that
    path and content, on this task or a layer below, or, for the caller to record:
    a path in ``allow_paths`` covers its content at the head (or its one content,
    when the head no longer has the file), and a path in ``allow_history`` covers
    each content of it that is not the head's. A range that cannot be read refuses.

    ``env`` is added to every read's environment: with lazy fetching off
    (``GIT_NO_LAZY_FETCH``), a content the store lacks is never fetched alone; the
    check refuses, naming it in :attr:`PushCheck.missing`, for the caller to fetch
    all of them in one request and check again.
    """
    from middle_manager import repos

    if head is None:
        head_proc = _git(worktree, "rev-parse", "HEAD")
        head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    default_branch = repos.recorded_default_branch(conn, task["repo_id"])
    plain_base = task["stacked_on"] if not task["stacked_on_task"] else None
    if not head or not default_branch:
        return PushCheck({}, {}, _unlistable("no head or no default branch on record"))
    allow_file, allow_old = set(allow_paths), set(allow_history)
    try:
        asked = [b for b in (default_branch, plain_base or "", task["branch"]) if b]
        tips = forge_tips(worktree, remote, asked, env=env)
        if default_branch not in tips:
            raise GateError(f"the forge ({remote}) has no {default_branch} to compare with")
        main_tip = tips[default_branch]
        exclude = [main_tip] + ([tips[plain_base]] if plain_base in tips else [])
        added = _added_connected(worktree, remote, default_branch, head, exclude, main_tip, env=env)
        repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        caught = check_added(added, worktree, rules_for(repo_row), env=env)
        decided = recorded_overrides(conn, task)
        undecided = {item: why for item, why in caught.items() if item not in decided}
        at_head = _tree_blobs(worktree, head, sorted({item.path for item in caught}), env=env)
        contents: dict[str, int] = {}
        for item in undecided:
            contents[item.path] = contents.get(item.path, 0) + 1

        def covered(item: Added) -> bool:
            head_blob = at_head.get(item.path)
            if item.blob == head_blob:
                return item.path in allow_file
            if head_blob is None and contents[item.path] == 1 and item.path in allow_file:
                return True
            return item.path in allow_old

        let_through = {item: why for item, why in undecided.items() if covered(item)}
        unmatched = [
            f"--allow-file {path} names no file the secret-file gate caught on this branch"
            for path in sorted(allow_file - {item.path for item in caught})
        ] + [
            f"--allow-history {path} names no caught file with a content only in history"
            for path in sorted(allow_old)
            if not any(i.path == path and i.blob != at_head.get(path) for i in caught)
        ]
        blocking = {item: why for item, why in undecided.items() if item not in let_through}
        if not blocking:
            read = {branch: tips.get(branch, "") for branch in asked}
            return PushCheck(caught, undecided, None, let_through, unmatched, tips=read)
        leaked: set[str] = set()
        published = tips.get(task["branch"])
        if published:
            out = set(
                _added_connected(worktree, remote, default_branch, published, exclude, "", env=env)
            )
            leaked = {item.path for item in blocking if item in out}
    except Unread as exc:
        return PushCheck({}, {}, _unlistable(str(exc)), missing=list(exc.missing))
    except GateError as exc:
        return PushCheck({}, {}, _unlistable(str(exc)))
    named: dict[str, str] = {}
    for path, why in by_path(blocking).items():
        here = sum(1 for i in blocking if i.path == path and i.blob == at_head.get(path))
        older = sum(1 for i in blocking if i.path == path) - here
        named[path] = _where(why, at_head=here, in_history=older)
    override = (
        f"if it truly belongs on the branch, `mm deliver {task['id']} --allow-file <path> "
        '--reason "..."` lets its content at the head through (or its one content, when '
        "the head no longer has it), `--allow-history <path>` each content only in "
        "history, and either records that you did"
    )
    return PushCheck(
        caught,
        undecided,
        refusal(named, leaked=leaked, remote_ref=f"{remote}/{task['branch']}", override=override),
        let_through,
        unmatched,
    )


def _unlistable(why: str) -> str:
    return (
        f"refusing to push: the files this branch adds cannot be listed ({why}), so they "
        "cannot be checked for secrets"
    )


#: One example per default name pattern: :func:`name_gate_off` asks whether the
#: rules still catch any of them.
_NAME_SAMPLES = (
    ".env",
    ".env.local",
    "server.pem",
    "tls.key",
    "a.p12",
    "a.pfx",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "release.keystore",
)


def name_gate_off(rules: FileRules) -> bool:
    """True when the names catch none of the default secret-file names any more."""
    return not any(name_is_secret(sample, rules.names) for sample in _NAME_SAMPLES)
