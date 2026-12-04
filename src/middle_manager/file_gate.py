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
   when one is caught. ``mm deliver N --allow-file PATH --reason "..."`` lets that
   path's content through and records it; the record holds for every later push
   of the task and of the layers above it. The rescue push makes no decision.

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

Two limits, stated where the refusal is: a worker that runs ``git push`` itself is
not stopped at push time (``mm deliver`` still refuses, so a person hears before
any merge), and a file that is already on the forge has leaked — the refusal says
so and says to rotate the secret.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import posixpath
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass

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


@dataclass(frozen=True)
class Added:
    """One content a commit in the range gave a file: its path and its blob id."""

    path: str
    blob: str


def _git(worktree: str, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "--literal-pathspecs", "-C", worktree, *args],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GateError(f"git could not list the files this push adds: {exc}") from exc


def _chunks(items: list[str], size: int = 500):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _tree_blobs(worktree: str, commit: str, paths: list[str]) -> dict[str, str]:
    """``{path: blob}`` for those of ``paths`` the tree of ``commit`` holds.

    500 paths per call, so a branch that adds thousands of files never overruns
    the argument limit.
    """
    found: dict[str, str] = {}
    for chunk in _chunks(sorted(set(paths))):
        proc = _git(worktree, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *chunk)
        if proc.returncode != 0:
            raise GateError(f"git could not read the tree of {commit[:12]}")
        for record in proc.stdout.split(b"\0"):
            meta, _, name = record.partition(b"\t")
            fields = meta.split()
            if len(fields) == 3:
                found[name.decode("utf-8", "surrogateescape")] = fields[2].decode()
    return found


def _commit_exists(worktree: str, ref: str) -> bool:
    return _git(worktree, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}").returncode == 0


def added_blobs(
    worktree: str, head: str, exclude: Iterable[str], *, tracked: str | None = None
) -> list[Added]:
    """Every content any commit in ``head --not exclude`` gave a file ``tracked`` lacks.

    The commits count, not the head's tree: a secret added in one commit and
    deleted in the next is still in what the push sends, and so is each later
    version of an added file (an override covers one content). Rename detection is
    off, so `git mv .env.example .env` adds ``.env``. A path the forge's default
    branch (``tracked``) holds is never caught: the repository already tracks it.
    """
    proc = _git(
        worktree,
        "log",
        "--no-renames",
        "--diff-merges=first-parent",
        "--diff-filter=AMT",
        "--raw",
        "-z",
        "--no-abbrev",
        "--format=",
        head,
        "--not",
        *[ref for ref in exclude if ref],
        "--",
    )
    if proc.returncode != 0:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise GateError(
            f"git could not list the files {head[:12]} adds"
            + (": " + " ".join(said) if said else "")
        )
    found: list[Added] = []
    seen: set[Added] = set()
    tokens = proc.stdout.split(b"\0")
    i = 0
    while i < len(tokens):
        meta = tokens[i].lstrip(b"\n")
        i += 1
        if not meta.startswith(b":") or i >= len(tokens):
            continue
        path = tokens[i].decode("utf-8", "surrogateescape")
        i += 1
        fields = meta[1:].split()
        if len(fields) < 5 or fields[1] == b"160000":
            continue  # malformed, or a submodule: a commit, not a file
        added = Added(path=path, blob=fields[3].decode())
        if added not in seen:
            seen.add(added)
            found.append(added)
    if tracked and found:
        known = _tree_blobs(worktree, tracked, [a.path for a in found])
        found = [a for a in found if a.path not in known]
    return found


def _batch(worktree: str, blobs: list[str], *, contents: bool) -> dict:
    """Sizes (``contents=False``) or bytes of ``blobs``, through one ``cat-file`` call."""
    if not blobs:
        return {}
    mode = "--batch" if contents else "--batch-check"
    proc = _git(worktree, "cat-file", mode, stdin="".join(f"{b}\n" for b in blobs).encode())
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


def check_added(added: list[Added], worktree: str, rules: FileRules) -> dict[Added, str]:
    """``{added: reason}`` for each content the rules catch, read by blob id."""
    blobs = sorted({a.blob for a in added})
    sizes = _batch(worktree, blobs, contents=False)
    small = [b for b in blobs if 0 < sizes.get(b, 0) < CONTENT_SCAN_BYTES]
    data = _batch(worktree, small, contents=True)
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
    history_only: set[str] = frozenset(),
) -> str:
    """The words a refused push says: what, why, what is already out, what to do."""
    text = f"refusing to push: this branch adds {len(caught)} file(s) mm will not push: " + (
        describe(caught)
    )
    if history_only:
        text += (
            f". Gone from the head but still in the branch's history, which a push sends: "
            f"{', '.join(sorted(history_only))}"
        )
    if leaked:
        text += (
            f". Already on the forge ({remote_ref}): {', '.join(sorted(leaked))} — treat "
            "any secret in it as leaked and rotate it; removing the file now does not "
            "unpublish it"
        )
    text += f". Rewrite the branch's history without it, or {override}"
    return text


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


def forge_tips(worktree: str, remote: str, branches: Iterable[str]) -> dict[str, str]:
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
        missing = [b for b, sha in tips.items() if not _commit_exists(worktree, sha)]
        if not missing:
            return tips
        shallow = repos.is_shallow(worktree)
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


def check_task_push(
    conn, task, *, worktree: str, remote: str, allow_paths: Iterable[str] = ()
) -> PushCheck:
    """Check the commits a push of ``task``'s branch would carry.

    The range is every commit reachable from the head that the forge's default
    branch does not hold, as the forge reports it now (never a local branch, never
    the recorded base). That covers commits the forge has nowhere, the layers below
    a stacked task, and a branch the worker already pushed itself, which delivery
    must still refuse. A plain starting branch (not a task) the forge holds is left
    out too. A caught content is let through only by a recorded override for that
    path and content, on this task or a layer below, or, for the caller to record,
    by a path in ``allow_paths``. A range that cannot be read refuses.
    """
    from middle_manager import repos

    head_proc = _git(worktree, "rev-parse", "HEAD")
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    default_branch = repos.recorded_default_branch(conn, task["repo_id"])
    plain_base = task["stacked_on"] if not task["stacked_on_task"] else None
    if not head or not default_branch:
        return PushCheck({}, {}, _unlistable("no head or no default branch on record"))
    try:
        tips = forge_tips(worktree, remote, [default_branch, plain_base or "", task["branch"]])
        if default_branch not in tips:
            raise GateError(f"the forge ({remote}) has no {default_branch} to compare with")
        exclude = [tips[default_branch]] + ([tips[plain_base]] if plain_base in tips else [])
        added = added_blobs(worktree, head, exclude, tracked=tips[default_branch])
        repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        caught = check_added(added, worktree, rules_for(repo_row))
        decided = recorded_overrides(conn, task)
        undecided = {item: why for item, why in caught.items() if item not in decided}
        allow = set(allow_paths)
        blocking = {item: why for item, why in undecided.items() if item.path not in allow}
        if not blocking:
            return PushCheck(caught, undecided, None)
        at_head = _tree_blobs(worktree, head, [item.path for item in blocking])
        history_only = {item.path for item in blocking if at_head.get(item.path) != item.blob}
        leaked: set[str] = set()
        published = tips.get(task["branch"])
        if published:
            out = set(added_blobs(worktree, published, exclude))
            leaked = {item.path for item in blocking if item in out}
    except GateError as exc:
        return PushCheck({}, {}, _unlistable(str(exc)))
    override = (
        f"if it truly belongs on the branch, `mm deliver {task['id']} --allow-file <path> "
        '--reason "..."` lets that content through and records that you did'
    )
    return PushCheck(
        caught,
        undecided,
        refusal(
            by_path(blocking),
            leaked=leaked,
            remote_ref=f"{remote}/{task['branch']}",
            override=override,
            history_only=history_only,
        ),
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
