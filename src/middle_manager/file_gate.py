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
   including a delivery of a branch that is already pushed — lists the files
   *added* from the task's base to its head and refuses, pushing nothing, when one
   is caught. ``mm deliver N --allow-file PATH --reason "..."`` lets a named file
   through and records that it did; the rescue push has no override.

What counts, for an added file only (a file the repository already tracks is
never caught):

- its name (:data:`DEFAULT_SECRET_NAMES`, matched against the file's base name,
  last match wins, ``!`` exempts);
- its content: a file under :data:`CONTENT_SCAN_BYTES` with a line that starts
  with ``-----BEGIN`` and contains ``PRIVATE KEY``;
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
    base = posixpath.basename(path)
    caught = False
    for rule in names:
        negated = rule.startswith("!")
        pattern = rule[1:] if negated else rule
        if pattern and fnmatch.fnmatchcase(base, pattern):
            caught = not negated
    return caught


def _human(size: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size} bytes"


def holds_private_key(data: bytes) -> bool:
    for line in data.splitlines():
        if line.startswith(b"-----BEGIN") and b"PRIVATE KEY" in line:
            return True
    return False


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
    """One file a commit in the range added: its path and the content it added."""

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


def _paths(out: bytes) -> list[str]:
    return [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]


def _present_in(worktree: str, ref: str, paths: list[str]) -> set[str]:
    if not paths:
        return set()
    proc = _git(worktree, "ls-tree", "-r", "-z", "--name-only", ref, "--", *paths)
    return set(_paths(proc.stdout)) if proc.returncode == 0 else set()


def _ref_exists(worktree: str, ref: str) -> bool:
    return _git(worktree, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}").returncode == 0


def added_blobs(
    worktree: str, base: str, head: str, *, tracked_refs: Iterable[str] = ()
) -> list[Added]:
    """Every content any commit in ``base..head`` gave a file the repository lacks.

    The whole history counts, not the head's tree: a secret added in one commit
    and deleted in the next is still in what the push sends, and so is each later
    version of an added file (an override covers one content only). Commits the
    repository's default branch (``tracked_refs``) already holds are not the
    branch's, and a path that branch tracks is never caught: a branch rebased onto,
    or merged with, a newer main "adds" main's files, but it does not own them.
    """
    refs = [ref for ref in tracked_refs if ref and _ref_exists(worktree, ref)]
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
        f"^{base}",
        *(f"^{ref}" for ref in refs),
        "--",
    )
    if proc.returncode != 0:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise GateError(
            f"git could not list the files {base[:12]}..{head[:12]} adds"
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
    for ref in refs:
        if found:
            known = _present_in(worktree, ref, sorted({a.path for a in found}))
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


def check_range(
    worktree: str,
    base: str,
    head: str,
    rules: FileRules,
    *,
    tracked_refs: Iterable[str] = (),
) -> dict[Added, str]:
    """``{added: reason}`` for every file ``base..head`` adds that may not be pushed."""
    added = added_blobs(worktree, base, head, tracked_refs=tracked_refs)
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


def by_path(caught: dict[Added, str]) -> dict[str, str]:
    """One reason per path, for the words a person reads."""
    named: dict[str, str] = {}
    for item, why in caught.items():
        named.setdefault(item.path, why)
    return named


def describe(caught: dict[str, str]) -> str:
    return "; ".join(f"{path} ({reason})" for path, reason in sorted(caught.items()))


def refusal(caught: dict[str, str], *, leaked: set[str], remote_ref: str, override: str) -> str:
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
    text += f". Remove the file from the branch's history, or {override}"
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


def check_task_push(
    conn, task, *, worktree: str, remote: str, allow_paths: Iterable[str] = ()
) -> tuple[dict[Added, str], str | None]:
    """``(undecided, refusal)`` for pushing ``task``'s branch from ``worktree`` to ``remote``.

    ``undecided`` is every caught file no recorded override covers (see
    :func:`recorded_overrides`); ``refusal`` is the message to refuse with, or None
    when the push may go: nothing undecided, or every undecided file sits at a path
    in ``allow_paths`` (the caller records that decision). A range git cannot read
    is a refusal too: nobody knows what it adds.
    """
    from middle_manager import repos

    head_proc = _git(worktree, "rev-parse", "HEAD")
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    default_branch = repos.recorded_default_branch(conn, task["repo_id"])
    # What the repository already tracks: its default branch, on the forge and here.
    tracked = (
        [f"refs/remotes/{remote}/{default_branch}", f"refs/heads/{default_branch}"]
        if default_branch
        else []
    )
    # A stacked layer's push carries the layers below it, so its range starts where
    # the bottom layer left the default branch: a parent's caught file counts here too.
    base = (_layers(conn, task)[-1]["base_sha"] or "").strip()
    if base and not _ref_exists(worktree, base):
        base = ""  # recorded, but this clone does not have it (shallow, or collected)
    # A task with no usable base on record is checked from where it left the
    # default branch, however the clone names that branch.
    for ref in tracked if not base else []:
        merge_base = _git(worktree, "merge-base", "HEAD", ref)
        if merge_base.returncode == 0 and merge_base.stdout.strip():
            base = merge_base.stdout.decode().strip()
            break
    if not head or not base:
        return {}, (
            "refusing to push: the files this branch adds cannot be listed (no base commit "
            "on record), so they cannot be checked for secrets"
        )
    repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    try:
        caught = check_range(worktree, base, head, rules_for(repo_row), tracked_refs=tracked)
    except GateError as exc:
        return {}, f"refusing to push: {exc}"
    decided = recorded_overrides(conn, task)
    undecided = {item: why for item, why in caught.items() if item not in decided}
    allow = set(allow_paths)
    blocking = {item: why for item, why in undecided.items() if item.path not in allow}
    if not blocking:
        return undecided, None
    remote_ref = f"{remote}/{task['branch']}"
    leaked: set[str] = set()
    if _ref_exists(worktree, f"refs/remotes/{remote_ref}"):
        try:
            published = set(
                added_blobs(worktree, base, f"refs/remotes/{remote_ref}", tracked_refs=tracked)
            )
        except GateError:
            published = set()
        leaked = {item.path for item in blocking if item in published}
    override = (
        f"if it truly belongs on the branch, `mm deliver {task['id']} --allow-file <path> "
        '--reason "..."` lets that content through and records that you did'
    )
    return undecided, refusal(
        by_path(blocking), leaked=leaked, remote_ref=remote_ref, override=override
    )
