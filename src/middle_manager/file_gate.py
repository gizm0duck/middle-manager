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


def _git(worktree: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "--literal-pathspecs", "-C", worktree, *args],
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


def added_files(
    worktree: str, base: str, head: str, *, tracked_refs: Iterable[str] = ()
) -> list[str]:
    """Files added from ``base`` to ``head``, less any a ``tracked_refs`` tree has.

    ``tracked_refs`` is the repository's default branch: a branch rebased onto a
    newer main "adds" main's files, but the repository already tracks them.
    """
    proc = _git(worktree, "diff", "--name-only", "--diff-filter=A", "-z", base, head)
    if proc.returncode != 0:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise GateError(
            f"git could not list the files {base[:12]}..{head[:12]} adds"
            + (": " + " ".join(said) if said else "")
        )
    added = _paths(proc.stdout)
    for ref in tracked_refs:
        if ref and added:
            known = _present_in(worktree, ref, added)
            added = [path for path in added if path not in known]
    return added


def _chunks(items: list[str], size: int = 500):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _sizes(worktree: str, head: str, paths: list[str]) -> dict[str, int | None]:
    """Each path's blob size at ``head``, in one ``ls-tree`` per 500 paths.

    A submodule (no size) reads as None: it is a commit, not a file.
    """
    sizes: dict[str, int | None] = {}
    for chunk in _chunks(paths):
        proc = _git(worktree, "ls-tree", "-r", "-l", "-z", head, "--", *chunk)
        if proc.returncode != 0:
            raise GateError(f"git could not read the sizes of the files {head[:12]} adds")
        for record in proc.stdout.split(b"\0"):
            meta, _, name = record.partition(b"\t")
            fields = meta.split()
            if len(fields) != 4:
                continue
            path = name.decode("utf-8", "surrogateescape")
            sizes[path] = int(fields[3]) if fields[1] == b"blob" and fields[3].isdigit() else None
    return sizes


def _contents(worktree: str, head: str, paths: list[str]) -> dict[str, bytes]:
    """The blobs of ``paths`` at ``head``, read through one ``cat-file --batch``."""
    readable = [p for p in paths if "\n" not in p]
    if not readable:
        return {}
    request = b"".join(f"{head}:{p}\n".encode("utf-8", "surrogateescape") for p in readable)
    try:
        proc = subprocess.run(
            ["git", "-C", worktree, "cat-file", "--batch"],
            input=request,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GateError(f"git could not read the files this push adds: {exc}") from exc
    out, pos, found = proc.stdout, 0, {}
    for path in readable:
        line_end = out.find(b"\n", pos)
        if line_end < 0:
            break
        header = out[pos:line_end].split()
        pos = line_end + 1
        if len(header) != 3 or not header[2].isdigit():
            continue  # "<spec> missing": nothing to read
        size = int(header[2])
        found[path] = out[pos : pos + size]
        pos += size + 1
    return found


def check_range(
    worktree: str,
    base: str,
    head: str,
    rules: FileRules,
    *,
    tracked_refs: Iterable[str] = (),
    allowed: Iterable[str] = (),
) -> dict[str, str]:
    """``{path: reason}`` for the files ``base..head`` adds that may not be pushed."""
    allow = set(allowed)
    added = [
        p for p in added_files(worktree, base, head, tracked_refs=tracked_refs) if p not in allow
    ]
    sizes = _sizes(worktree, head, added)
    small = [p for p in added if 0 < (sizes.get(p) or 0) < CONTENT_SCAN_BYTES]
    contents = _contents(worktree, head, small)
    caught: dict[str, str] = {}
    for path in added:
        blob = contents.get(path)
        reason = why_caught(
            path,
            size=sizes.get(path),
            read=(lambda blob=blob: blob) if blob is not None else None,
            rules=rules,
        )
        if reason:
            caught[path] = reason
    return caught


def already_on(worktree: str, ref: str, paths: Iterable[str]) -> set[str]:
    """Which of ``paths`` the remote-tracking ``ref`` already holds: they have leaked."""
    try:
        return _present_in(worktree, ref, list(paths))
    except GateError:
        return set()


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


def check_task_push(
    conn, task, *, worktree: str, remote: str, allowed: Iterable[str] = ()
) -> tuple[dict[str, str], str | None]:
    """``(caught, refusal)`` for pushing ``task``'s branch from ``worktree`` to ``remote``.

    ``caught`` is every file the range adds that the rules catch, before ``allowed``
    is applied; ``refusal`` is the message to refuse with, or None when the push may
    go (nothing caught, or everything caught is ``allowed``). A range git cannot
    read is a refusal too: nobody knows what it adds.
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
    base = (task["base_sha"] or "").strip()
    if base and _git(worktree, "cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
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
    blocking = {path: why for path, why in caught.items() if path not in set(allowed)}
    if not blocking:
        return caught, None
    remote_ref = f"{remote}/{task['branch']}"
    leaked = already_on(worktree, f"refs/remotes/{remote_ref}", blocking)
    override = (
        f"if it truly belongs on the branch, `mm deliver {task['id']} --allow-file <path> "
        '--reason "..."` lets it through and records that you did'
    )
    return caught, refusal(blocking, leaked=leaked, remote_ref=remote_ref, override=override)
