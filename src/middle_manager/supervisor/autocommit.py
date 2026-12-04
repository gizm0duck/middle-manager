"""What the supervisor's end-of-task auto-commit is allowed to stage.

A worker that finishes without committing gets its work committed for it, so the
manager always has a reviewable head. That commit used to be a blanket
``git add -A``, which swept in whatever else happened to be lying in the
worktree: on 2026-09-02 a task's evidence directory — screenshots and receipts
written for the review, never meant for the branch — landed in the commit and the
commit had to be rebuilt clean before it could ship.

Two filters now decide what is staged:

1. anything ``.gitignore`` ignores is never a candidate (``git status`` does not
   offer ignored paths, and we never use ``add -f``); and
2. an ordered exclusion list, last match wins, with ``!`` negating.

The list names only what mm itself writes into a worktree: the task's evidence
directory at the worktree root (``.mm-evidence/``, or the repository's
``--evidence-dir``). It used to match by name anywhere — any ``evidence/`` or
``receipts/`` directory and every ``*.png`` outside ``docs/`` — which held back a
user's ``src/receipts/model.py`` and ``static/logo.png`` as if they were
screenshots. A directory rule now names a directory from the worktree root, and
a file of the user's is work whatever it is called.

Whatever is held back is reported, not silently dropped: it stays in the worktree
and is named in the task's ``autocommit`` event. It is not work, so
:func:`work_left_behind` does not count it when ``mm worktree prune`` decides
whether a finished task's slot still holds anything.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess

EXCLUDE_ENV = "MM_AUTOCOMMIT_EXCLUDE"

# Ordered; later rules win. A leading "!" keeps a path the earlier rules excluded.
DEFAULT_EXCLUDES: tuple[str, ...] = (
    # The receipt directory the environment block pins (environment.DEFAULT_EVIDENCE_DIR).
    ".mm-evidence/",
    "/private/tmp/",  # anything actually living in scratch space
)


def exclude_rules(evidence_dir: str | None = None) -> list[str]:
    """The active exclusion rules. ``MM_AUTOCOMMIT_EXCLUDE`` replaces the defaults.

    ``evidence_dir`` is the task's own receipt directory (the repository's
    ``--evidence-dir``). It is held back whatever the list says, and last, so no
    ``!`` rule can sweep mm's receipts onto the branch.
    """
    raw = os.environ.get(EXCLUDE_ENV)
    if raw is None:
        rules = list(DEFAULT_EXCLUDES)
    else:
        rules = [part.strip() for part in raw.split(",") if part.strip()]
    own = (evidence_dir or "").strip().strip("/")
    if own:
        rules.append(f"{own}/")
    return rules


def _matches(path: str, resolved: str, pattern: str) -> bool:
    if pattern.startswith("/"):
        # A location rule: where the path really lives, symlinks resolved.
        root = pattern.rstrip("/")
        return resolved == root or resolved.startswith(root + os.sep)
    if pattern.endswith("/"):
        # A directory named from the worktree root, never by name at any depth:
        # `receipts/` is mm's, `src/receipts/` is the user's.
        directory = pattern.rstrip("/")
        return path == directory or path.startswith(directory + "/")
    return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(os.path.basename(path), pattern)


def is_excluded(
    path: str,
    *,
    worktree: str,
    rules: list[str] | None = None,
    evidence_dir: str | None = None,
) -> bool:
    """Should ``path`` (repo-relative) be held back from the auto-commit?"""
    rules = exclude_rules(evidence_dir) if rules is None else rules
    resolved = os.path.realpath(os.path.join(worktree, path))
    excluded = False
    for rule in rules:
        negated = rule.startswith("!")
        pattern = rule[1:] if negated else rule
        if pattern and _matches(path, resolved, pattern):
            excluded = not negated
    return excluded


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

    Everything git reports counts except an untracked file the auto-commit holds
    back: that is mm's own leftover, which the auto-commit has already decided does
    not belong on the branch, so it must not keep a finished task's slot "dirty"
    for ever. A tracked file is always work, whatever the rules say.
    """
    entries = _status(worktree)
    if entries is None:
        return None
    return [
        path
        for code, path in entries
        if code != "??" or not is_excluded(path, worktree=worktree, evidence_dir=evidence_dir)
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
