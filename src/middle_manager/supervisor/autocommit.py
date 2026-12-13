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
2. the user's own rules, ``MM_AUTOCOMMIT_EXCLUDE`` (comma-separated, read from
   the supervisor's environment), with exactly ``.gitignore`` meaning because git
   itself applies them (``git ls-files --exclude-from``). mm ships no rules of its
   own in that list; and
3. mm's built-ins, which no user rule can undo (:func:`held_back_by_mm`): an
   untracked file in the task's evidence directory at the worktree root, and a
   path whose real location is scratch space outside the worktree.

The old defaults matched by name anywhere — any ``evidence/`` or ``receipts/``
directory and every ``*.png`` outside ``docs/`` — which held back a user's
``src/receipts/model.py`` and ``static/logo.png`` as if they were screenshots. A
file of the user's is work whatever it is called.

Whatever is held back is reported, not silently dropped: it stays in the worktree
and is named in the task's ``autocommit`` event. ``mm worktree prune`` ignores
only untracked files in the task's evidence directory (:func:`work_left_behind`);
anything else held back, a user's rule included, still keeps the slot, because the
worktree may hold the only copy.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
from collections.abc import Iterable

from middle_manager import git_door

EXCLUDE_ENV = "MM_AUTOCOMMIT_EXCLUDE"

# The same value as environment.DEFAULT_EVIDENCE_DIR (a test holds them equal).
DEFAULT_EVIDENCE_DIR = ".mm-evidence"

UNTRACKED = "??"

# Long enough for a large repository's ls-files; short enough that a hung git
# cannot stall the turn end.
RULES_TIMEOUT_SECONDS = 120


class RulesError(RuntimeError):
    """The user's rules could not be applied, so nobody knows what they hold back."""


def exclude_rules() -> list[str]:
    """The user's exclusion rules from ``MM_AUTOCOMMIT_EXCLUDE``; none by default."""
    raw = os.environ.get(EXCLUDE_ENV) or ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _held_by_rules(worktree: str, paths: list[str], rules: list[str]) -> set[str]:
    """Which of ``paths`` the gitignore-style ``rules`` exclude, as git decides it.

    Only these rules count — not the repository's ``.gitignore`` — and they apply to
    tracked changes (``-c``) as well as untracked files (``-o``).
    """
    if not rules or not paths:
        return set()
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".exclude", delete=False) as fh:
            fh.write("\n".join(rules) + "\n")
            exclude_file = fh.name
    except OSError as exc:
        raise RulesError(f"could not write the exclusion rules for git: {exc}") from exc
    try:
        proc = git_door.run(
            [
                "--literal-pathspecs",
                "ls-files",
                "-z",
                "--ignored",
                "--others",
                "--cached",
                f"--exclude-from={exclude_file}",
                "--",
                *paths,
            ],
            cwd=worktree,
            timeout=RULES_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RulesError(f"git could not apply {EXCLUDE_ENV}: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            os.unlink(exclude_file)
    if proc.returncode != 0:
        # Treating a failure as "nothing matched" committed every file the user's
        # rules exist to keep off the branch, and said nothing.
        said = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
        raise RulesError(
            f"git could not apply {EXCLUDE_ENV} (exit {proc.returncode})"
            + (": " + " ".join(said) if said else "")
        )
    return {p for p in proc.stdout.split("\0") if p} & set(paths)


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


def _evidence_root(evidence_dir: str | None) -> str:
    return (evidence_dir or DEFAULT_EVIDENCE_DIR).strip().strip("/")


def in_evidence_dir(path: str, code: str, *, evidence_dir: str | None = None) -> bool:
    """An untracked file in the task's evidence directory at the worktree root.

    A tracked file there is the repository's own and is work like any other.
    """
    own = _evidence_root(evidence_dir)
    return code == UNTRACKED and bool(own) and (path == own or path.startswith(own + "/"))


def held_back_by_mm(
    path: str, *, worktree: str, evidence_dir: str | None = None, code: str = UNTRACKED
) -> bool:
    """Is ``path`` held back by mm's own built-ins, whatever the user's rules say?

    Two things are: an untracked file in the task's evidence directory at the
    worktree root (``evidence_dir``, default ``.mm-evidence``), and a path whose real
    location, symlinks followed, is outside the worktree and under one of
    :func:`scratch_roots`. The worktree's own files are never scratch, even when the
    worktree itself lives under the temp directory (tests, a scratch MM_HOME).
    """
    if in_evidence_dir(path, code, evidence_dir=evidence_dir):
        return True
    home = os.path.realpath(worktree)
    resolved = os.path.realpath(os.path.join(worktree, path))
    if _within(resolved, home):
        return False
    return any(_within(resolved, root) for root in scratch_roots())


#: How long one git call at the end of a turn may take. A commit or push hook
#: that never returns used to hold the runner thread, and the task, for good.
GIT_TIMEOUT_SECONDS = 300


def held_back(
    worktree: str,
    entries: list[tuple[str, str]],
    *,
    rules: list[str] | None = None,
    evidence_dir: str | None = None,
) -> set[str]:
    """Which ``(code, path)`` entries the auto-commit holds back."""
    rules = exclude_rules() if rules is None else rules
    held = _held_by_rules(worktree, [path for _code, path in entries], rules)
    held.update(
        path
        for code, path in entries
        if held_back_by_mm(path, worktree=worktree, evidence_dir=evidence_dir, code=code)
    )
    return held


def is_excluded(
    path: str,
    *,
    worktree: str,
    rules: list[str] | None = None,
    evidence_dir: str | None = None,
) -> bool:
    """Should ``path`` (repo-relative) be held back from the auto-commit?"""
    codes = dict((p, c) for c, p in _status(worktree) or [])
    entry = (codes.get(path, UNTRACKED), path)
    return path in held_back(worktree, [entry], rules=rules, evidence_dir=evidence_dir)


def _status(worktree: str) -> list[tuple[str, str]] | None:
    """``(code, path)`` for every path git would offer to a commit; None if git cannot read.

    ``-uall`` expands untracked directories so an exclusion can name a single file;
    ``-z`` avoids git's quoting so a path with a space or a newline survives intact.
    """
    try:
        proc = git_door.run(
            ["status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=worktree,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None  # a status that hangs is one git cannot read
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

    Everything git reports counts except an untracked file in the task's evidence
    directory at the worktree root: that is mm's receipt, which never belongs on the
    branch, so it must not keep a finished task's slot "dirty" for ever. Nothing
    else is ignored — not a file the user's own rule held back (the worktree may
    hold its only copy), and not ``MM_AUTOCOMMIT_EXCLUDE`` at all, which is the
    supervisor's to read, not the CLI's.
    """
    entries = _status(worktree)
    if entries is None:
        return None
    return [
        path for code, path in entries if not in_evidence_dir(path, code, evidence_dir=evidence_dir)
    ]


class Unreadable(OSError):
    """git could not list the worktree's changes, so nothing may be staged from it.

    An ``OSError``: the end of a turn already takes one as "the auto-commit could
    not run" and commits nothing.
    """


class StageError(RuntimeError):
    """``git add`` refused, so the eligible paths are not (all) staged."""

    def __init__(self, staged: list[str], excluded: list[str], error: str) -> None:
        super().__init__(error)
        self.staged = staged
        self.excluded = excluded
        self.error = error


def _tracked(worktree: str, paths: list[str]) -> set[str]:
    try:
        proc = git_door.run(
            ["ls-files", "-z", "--", *paths], cwd=worktree, timeout=GIT_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired:
        return set()
    return {p for p in proc.stdout.split("\0") if p} if proc.returncode == 0 else set()


def gated_files(worktree: str, file_rules) -> dict[str, str]:
    """``{path: reason}`` for the new files the secret-file gate keeps off the branch.

    Only files git does not track yet count (untracked, or staged as added): a file
    the repository already tracks is never caught. See :mod:`middle_manager.file_gate`.
    """
    from middle_manager import file_gate

    return file_gate.check_worktree(worktree, new_files(worktree), file_rules)


def new_files(worktree: str) -> list[str]:
    """The files git does not track yet: untracked, staged as added, or intent-to-add.

    Rename detection is off, so ``git mv .env.example .env`` reads as a new
    ``.env`` (and a deleted template), not as a rename of a tracked file.

    Raises :class:`Unreadable` when git cannot list them (it failed, or was cut at
    :data:`GIT_TIMEOUT_SECONDS`): that is not "no new files", and the secret-file
    gate would then check nothing.
    """
    try:
        proc = git_door.run(
            ["status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"],
            cwd=worktree,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise Unreadable(
            f"git status did not answer within {GIT_TIMEOUT_SECONDS} seconds, so the new files "
            "the secret-file gate checks could not be listed"
        ) from None
    if proc.returncode != 0:
        said = (proc.stderr or proc.stdout).strip().splitlines()
        raise Unreadable(
            "git could not list the new files the secret-file gate checks"
            + (f" ({said[-1]})" if said else f" (git status exited {proc.returncode})")
        )
    found: list[str] = []
    for record in proc.stdout.split("\0"):
        if len(record) < 4:
            continue
        code, path = record[:2], record[3:]
        # "??" untracked, "A?" staged as added, " A" intent-to-add (`git add -N`).
        if code[0] in ("?", "A") or code[1] == "A":
            found.append(path)
    return found


def stage(
    worktree: str,
    *,
    rules: list[str] | None = None,
    evidence_dir: str | None = None,
    also_hold: Iterable[str] = (),
) -> tuple[list[str], list[str]]:
    """Stage everything eligible; return ``(staged, excluded)``, both repo-relative.

    Raises :class:`StageError` when the user's rules cannot be applied or git
    refuses to stage: a commit made anyway would hold only part of the work, or
    files the rules exist to keep out, and read as all of it.

    A held path the worker had already staged is unstaged here, so the commit
    really leaves it out, as the report says.
    """
    entries = _status(worktree)
    if entries is None:
        # Not knowing what changed is not "nothing changed": nothing is staged.
        raise Unreadable("git could not list the worktree's changes, so nothing was staged")
    try:
        held = held_back(worktree, entries, rules=rules, evidence_dir=evidence_dir)
    except RulesError as exc:
        raise StageError([path for _code, path in entries], [], str(exc)) from exc
    held.update(set(also_hold) & {path for _code, path in entries})
    # A rename or copy is one change: hold both its paths or neither. Its record is
    # the destination followed by the source, both carrying the same code.
    index = 0
    while index < len(entries):
        code, path = entries[index]
        if code[0] in ("R", "C") and index + 1 < len(entries):
            source = entries[index + 1][1]
            if path in held or source in held:
                held.update((path, source))
            index += 2
            continue
        index += 1
    staged: list[str] = []
    excluded: list[str] = []
    for _code, path in entries:
        (excluded if path in held else staged).append(path)
    # An intent-to-add entry (" A", from `git add -N`) is in the index too.
    in_index = [
        path
        for code, path in entries
        if path in held and (code[0] not in (" ", "?") or code[1] == "A")
    ]
    if in_index:
        try:
            proc = git_door.run(
                ["restore", "--staged", "--", *in_index], cwd=worktree, timeout=GIT_TIMEOUT_SECONDS
            )
        except subprocess.TimeoutExpired:
            proc = subprocess.CompletedProcess(
                [], 124, "", f"git restore --staged did not finish in {GIT_TIMEOUT_SECONDS} s"
            )
        if proc.returncode != 0:
            lines = [ln for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
            raise StageError(
                staged,
                excluded,
                "\n".join(lines[-20:]) or f"git restore --staged exited {proc.returncode}",
            )
    if staged:
        # `add --` also stages deletions, so a removed tracked file is still
        # committed. A path that is neither on disk nor in the index — the source
        # of a rename the worker staged with `git mv` — is already staged, and
        # naming it makes `git add` refuse every other path with it.
        tracked = _tracked(worktree, staged)
        to_add = [p for p in staged if os.path.lexists(os.path.join(worktree, p)) or p in tracked]
        if to_add:
            try:
                proc = git_door.run(
                    ["add", "--", *to_add], cwd=worktree, timeout=GIT_TIMEOUT_SECONDS
                )
            except subprocess.TimeoutExpired as exc:
                raise StageError(
                    staged, excluded, f"git add did not finish in {GIT_TIMEOUT_SECONDS} s"
                ) from exc
            if proc.returncode != 0:
                lines = [ln for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
                raise StageError(
                    staged, excluded, "\n".join(lines[-20:]) or f"git add exited {proc.returncode}"
                )
    return staged, excluded
