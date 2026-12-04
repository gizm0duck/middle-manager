"""What the supervisor's end-of-task auto-commit is allowed to stage.

A worker that finishes without committing gets its work committed for it, so the
manager always has a reviewable head. That commit used to be a blanket
``git add -A``, which swept in whatever else happened to be lying in the
worktree: on 2026-09-02 a task's evidence directory — screenshots and receipts
written for the review, never meant for the branch — landed in the commit and the
commit had to be rebuilt clean before it could ship.

Three filters now decide what is staged:

1. anything ``.gitignore`` ignores is never a candidate (``git status`` does not
   offer ignored paths, and we never use ``add -f``);
2. an ordered exclusion list with gitignore meaning (``name/`` is a directory at
   any depth, a leading ``/`` anchors a rule at the worktree root, ``!`` keeps a
   path an earlier rule excluded, last match wins). ``MM_AUTOCOMMIT_EXCLUDE``
   replaces it; mm's default holds back only ``/.mm-evidence/``; and
3. mm's built-ins, applied after the list so no ``!`` rule can undo them: the
   task's evidence directory, and anything that really lives in scratch space
   outside the worktree (:func:`held_back_by_mm`).

The defaults used to match by name anywhere — any ``evidence/`` or ``receipts/``
directory and every ``*.png`` outside ``docs/`` — which held back a user's
``src/receipts/model.py`` and ``static/logo.png`` as if they were screenshots. A
file of the user's is work whatever it is called.

Whatever is held back is reported, not silently dropped: it stays in the worktree
and is named in the task's ``autocommit`` event. What the built-ins hold back is
mm's own, so :func:`work_left_behind` does not count it when ``mm worktree
prune`` decides whether a finished task's slot still holds anything. What a
user's rule holds back is counted: the worktree may hold the only copy.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
import tempfile

EXCLUDE_ENV = "MM_AUTOCOMMIT_EXCLUDE"

# The same value as environment.DEFAULT_EVIDENCE_DIR (a test holds them equal).
DEFAULT_EVIDENCE_DIR = ".mm-evidence"

# Ordered, gitignore meaning; later rules win. Written anchored, so mm's own
# default can never match a user's directory of the same name deeper down.
DEFAULT_EXCLUDES: tuple[str, ...] = (f"/{DEFAULT_EVIDENCE_DIR}/",)


def exclude_rules() -> list[str]:
    """The user-facing exclusion list. ``MM_AUTOCOMMIT_EXCLUDE`` replaces the defaults."""
    raw = os.environ.get(EXCLUDE_ENV)
    if raw is None:
        return list(DEFAULT_EXCLUDES)
    return [part.strip() for part in raw.split(",") if part.strip()]


def _segments_match(names: list[str], patterns: list[str]) -> bool:
    return len(names) == len(patterns) and all(
        fnmatch.fnmatchcase(name, pattern) for name, pattern in zip(names, patterns, strict=True)
    )


def _matches(path: str, pattern: str) -> bool:
    """Does the gitignore-style ``pattern`` exclude repo-relative file ``path``?

    A rule that matches a parent directory excludes everything beneath it. A
    trailing ``/`` matches directories only. A rule with a leading or inner ``/``
    is anchored at the worktree root; a bare name matches at any depth.
    """
    directory_only = pattern.endswith("/")
    body = pattern.rstrip("/")
    anchored = body.startswith("/") or "/" in body
    wanted = [segment for segment in body.lstrip("/").split("/") if segment]
    if not wanted:
        return False
    parts = path.split("/")
    # Every prefix of the path is a candidate: its parent directories, and the
    # file itself unless the rule names directories only.
    last = len(parts) - 1 if directory_only else len(parts)
    for end in range(1, last + 1):
        if anchored:
            if _segments_match(parts[:end], wanted):
                return True
        elif len(wanted) == 1 and fnmatch.fnmatchcase(parts[end - 1], wanted[0]):
            return True
    return False


def scratch_roots() -> list[str]:
    """Where scratch space really lives: ``/private/tmp`` (``/tmp`` on macOS) and the
    platform temp directory (``tempfile.gettempdir()``, ``/private/var/folders/…``
    on macOS), each with symlinks resolved."""
    roots: list[str] = []
    for root in ("/private/tmp", "/tmp", tempfile.gettempdir()):
        real = os.path.realpath(root)
        if real not in roots:
            roots.append(real)
    return roots


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def held_back_by_mm(path: str, *, worktree: str, evidence_dir: str | None = None) -> bool:
    """Is ``path`` held back by mm's own built-ins, whatever the user's list says?

    Two things are: the task's evidence directory at the worktree root
    (``evidence_dir``, default ``.mm-evidence``), and a path whose real location,
    symlinks followed, is outside the worktree and under one of
    :func:`scratch_roots`. The worktree's own files are never scratch, even when the
    worktree itself lives under the temp directory (tests, a scratch MM_HOME).
    """
    own = (evidence_dir or DEFAULT_EVIDENCE_DIR).strip().strip("/")
    if own and _matches(path, f"/{own}/"):
        return True
    home = os.path.realpath(worktree)
    resolved = os.path.realpath(os.path.join(worktree, path))
    if _within(resolved, home):
        return False
    return any(_within(resolved, root) for root in scratch_roots())


def is_excluded(
    path: str,
    *,
    worktree: str,
    rules: list[str] | None = None,
    evidence_dir: str | None = None,
) -> bool:
    """Should ``path`` (repo-relative) be held back from the auto-commit?

    The user's list first, last match wins; then mm's built-ins, which no ``!``
    rule undoes.
    """
    rules = exclude_rules() if rules is None else rules
    excluded = False
    for rule in rules:
        negated = rule.startswith("!")
        pattern = rule[1:] if negated else rule
        if pattern and _matches(path, pattern):
            excluded = not negated
    return excluded or held_back_by_mm(path, worktree=worktree, evidence_dir=evidence_dir)


def _status(worktree: str) -> list[tuple[str, str]] | None:
    """``(code, path)`` for every path git would offer to a commit; None if git cannot read.

    ``-uall`` expands untracked directories so an exclusion can name a single file;
    ``-z`` avoids git's quoting so a path with a space or a newline survives intact.
    """
    proc = subprocess.run(
        ["git", "-C", worktree, "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    records = [r for r in proc.stdout.split("\0") if r]
    entries: list[tuple[str, str]] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        code, path = record[:2], record[3:]
        entries.append((code, path))
        if code[0] in ("R", "C") and index < len(records):
            # A rename/copy record is followed by its source path; both belong to
            # the same change and must be staged together.
            entries.append((code, records[index]))
            index += 1
    return entries


def changed_paths(worktree: str) -> list[str]:
    """Every path git would offer to a commit, one file per entry, ignored files absent."""
    return [path for _code, path in _status(worktree) or []]


def work_left_behind(worktree: str, *, evidence_dir: str | None = None) -> list[str] | None:
    """What in ``worktree`` is uncommitted work; None when git cannot read it.

    Everything git reports counts except an untracked file mm's own built-ins hold
    back (:func:`held_back_by_mm`): that is mm's leftover, which never belongs on
    the branch, so it must not keep a finished task's slot "dirty" for ever. A file
    held back by a rule the user wrote still counts — the worktree may hold the
    only copy — and a tracked change always counts.
    """
    entries = _status(worktree)
    if entries is None:
        return None
    return [
        path
        for code, path in entries
        if code != "??" or not held_back_by_mm(path, worktree=worktree, evidence_dir=evidence_dir)
    ]


class StageError(RuntimeError):
    """``git add`` refused, so the eligible paths are not (all) staged."""

    def __init__(self, staged: list[str], excluded: list[str], error: str) -> None:
        super().__init__(error)
        self.staged = staged
        self.excluded = excluded
        self.error = error


def _tracked(worktree: str, paths: list[str]) -> set[str]:
    proc = subprocess.run(
        ["git", "-C", worktree, "ls-files", "-z", "--", *paths],
        capture_output=True,
        text=True,
        check=False,
    )
    return {p for p in proc.stdout.split("\0") if p} if proc.returncode == 0 else set()


def stage(
    worktree: str, *, rules: list[str] | None = None, evidence_dir: str | None = None
) -> tuple[list[str], list[str]]:
    """Stage everything eligible; return ``(staged, excluded)``, both repo-relative.

    Raises :class:`StageError` when ``git add`` refuses: a commit made anyway would
    hold only part of the work and read as all of it.
    """
    staged: list[str] = []
    excluded: list[str] = []
    for path in changed_paths(worktree):
        if is_excluded(path, worktree=worktree, rules=rules, evidence_dir=evidence_dir):
            excluded.append(path)
        else:
            staged.append(path)
    if staged:
        # `add --` also stages deletions, so a removed tracked file is still
        # committed. A path that is neither on disk nor in the index — the source
        # of a rename the worker staged with `git mv` — is already staged, and
        # naming it makes `git add` refuse every other path with it.
        tracked = _tracked(worktree, staged)
        to_add = [p for p in staged if os.path.lexists(os.path.join(worktree, p)) or p in tracked]
        if to_add:
            proc = subprocess.run(
                ["git", "-C", worktree, "add", "--", *to_add],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                lines = [ln for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
                raise StageError(
                    staged, excluded, "\n".join(lines[-20:]) or f"git add exited {proc.returncode}"
                )
    return staged, excluded
