"""The one door every git process the runtime starts goes through.

On 2026-12-04 a test run released a lease whose worktree had lost its ``.git``.
git found no repository in that folder, walked up into the Middle Manager
checkout the folder sat in, and committed the user's uncommitted edit onto its
``main``. Nothing between the runtime and git asked which repository a write
would land in.

Every git command the runtime runs is started here, by :func:`run`, and nowhere
else (``tests/test_git_door.py`` fails on a git command started anywhere else in
``src/``). Two things hold for each one:

- **A ceiling.** The command runs with ``GIT_CEILING_DIRECTORIES`` set to the
  parent of the folder it runs in, so a folder with no ``.git`` of its own is
  "not a git repository" instead of the first repository above it. Reads get it
  too: a read that walks up reports on the wrong repository.
- **A proof before every write.** :func:`prove` refuses a write unless git's top
  level for the folder *is* the folder, the folder is not the Middle Manager
  checkout or the repository its code lives in, and, for a base clone under
  ``.mm/repos/`` (a primary checkout every task's worktree branches from), the
  write is one a base clone allows. A refusal names the folder and what was
  found there, and runs no git write.

The proof does not ask which backend made a folder: a linked worktree (both
backends today) and a clone with its own ``.git`` both pass when their top level
is the folder itself.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

#: Commands that only read. Anything not listed here, or listed in
#: ``_READ_SUBCOMMANDS`` with a subcommand that is not, is treated as a write.
READ_VERBS = frozenset(
    {
        "blame",
        "cat-file",
        "check-attr",
        "check-ignore",
        "cherry",
        "count-objects",
        "describe",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "for-each-ref",
        "grep",
        "help",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "name-rev",
        "patch-id",
        "range-diff",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "show-ref",
        "status",
        "var",
        "version",
    }
)

#: Commands that read or write depending on their first argument.
_READ_SUBCOMMANDS = {
    "remote": {None, "get-url", "show", "-v", "--verbose"},
    "worktree": {"list"},
    "sparse-checkout": {"list"},
    "stash": {"list", "show"},
    "notes": {"list", "show"},
}

_CONFIG_READS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l", "--show-origin"}
)
_BRANCH_WRITES = frozenset(
    {
        "-d",
        "-D",
        "--delete",
        "-m",
        "-M",
        "--move",
        "-c",
        "-C",
        "--copy",
        "-f",
        "--force",
        "-u",
        "--set-upstream-to",
        "--unset-upstream",
        "--edit-description",
    }
)
_BRANCH_LISTS = frozenset(
    {
        "--list",
        "-l",
        "-a",
        "--all",
        "-r",
        "--remotes",
        "--show-current",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
        "-v",
        "-vv",
        "--verbose",
    }
)

#: A base clone is a primary checkout: tasks branch from it and nobody works in
#: it. These are the writes it allows; every other write (commit, reset, switch,
#: checkout, clean, restore, stash, merge without ``--ff-only``, rebase, ...) is
#: refused there. Fetch and the worktree commands are what the base clone is
#: for. The rest keep registration and sync working without touching a commit
#: or a file that is not the remote's: its remotes and config, deleting a lease
#: branch, a sparse checkout's shape, and the sync's fast-forward of the default
#: branch to the remote: ``merge --ff-only``, or, in a shallow clone where git
#: cannot see that the move is a fast-forward, ``read-tree -m -u`` from the old
#: tip's tree to the new one (which refuses rather than overwrites a file changed
#: by hand) followed by ``update-ref`` from the old tip only.
BASE_CLONE_WRITES = frozenset(
    {
        "fetch",
        "worktree add",
        "worktree remove",
        "worktree prune",
        "remote add",
        "remote set-url",
        "remote set-head",
        "config",
        "branch delete",
        "sparse-checkout set",
        "sparse-checkout add",
        "sparse-checkout disable",
        "sparse-checkout reapply",
        "update-ref",
        "merge --ff-only",
        "read-tree two-tree",
        # Writes objects only (no ref, index or file): the stack merge's own check
        # that a forge-made merge commit is the clean merge of what it accepted.
        "merge-tree",
    }
)

#: The event a refused write is recorded as, wherever the caller keeps a record.
REFUSED_EVENT = "git_write_refused"

#: The exit status :func:`run` gives a refused write, as git gives a fatal error.
REFUSED_EXIT = 128

#: Commands that make a repository rather than write into one.
_CREATES = frozenset({"init", "clone"})


class GitWriteRefused(Exception):
    """A git write was refused before it ran: the folder is not the one it claims to be."""

    def __init__(self, path: str, found: str, command: str) -> None:
        self.path = path
        self.found = found
        self.command = command
        super().__init__(f"refusing git {command} in {path}: {found}")


@dataclass(frozen=True)
class Proof:
    """What the proof established about a folder before a write ran in it."""

    path: str
    toplevel: str
    base_clone: bool


def _global_options_end(args: Sequence[str]) -> int:
    """The index of git's command in ``args``, after its global options."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-c", "-C", "--git-dir", "--work-tree", "--namespace"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return i
    return i


def command_of(args: Sequence[str]) -> tuple[str | None, list[str]]:
    """git's command in ``args`` and the arguments after it."""
    i = _global_options_end(args)
    if i >= len(args):
        return None, []
    return args[i], list(args[i + 1 :])


def write_kind(args: Sequence[str]) -> str | None:
    """What kind of write ``args`` is (``"commit"``, ``"worktree add"``, ...); None for a read."""
    verb, rest = command_of(args)
    if verb is None or verb in READ_VERBS:
        return None
    if verb in _READ_SUBCOMMANDS:
        sub = rest[0] if rest else None
        if sub in _READ_SUBCOMMANDS[verb]:
            return None
        return f"{verb} {sub}" if sub else verb
    if verb == "config":
        return None if _CONFIG_READS.intersection(rest) else "config"
    if verb == "branch":
        if _BRANCH_WRITES.intersection(rest):
            return "branch delete" if {"-d", "-D", "--delete"} & set(rest) else "branch"
        positional = [a for a in rest if not a.startswith("-")]
        if not positional or _BRANCH_LISTS.intersection(rest):
            return None
        return "branch"
    if verb == "symbolic-ref":
        positional = [a for a in rest if not a.startswith("-")]
        return "symbolic-ref" if len(positional) > 1 or "-d" in rest else None
    if verb == "tag":
        positional = [a for a in rest if not a.startswith("-")]
        if not positional or {"-l", "--list", "--contains", "--points-at"} & set(rest):
            return None
        return "tag"
    if verb == "hash-object":
        return "hash-object" if "-w" in rest else None
    if verb == "merge" and "--ff-only" in rest:
        return "merge --ff-only"
    if verb == "read-tree":
        trees = [a for a in rest if not a.startswith("-")]
        if {"-m", "-u"} <= set(rest) and len(trees) == 2:
            return "read-tree two-tree"
        return "read-tree"
    return verb


def _realpath(path: str | os.PathLike) -> str:
    return os.path.realpath(os.fspath(path))


def _code_repository() -> str | None:
    """The top level of the repository this package's own code lives in, if any."""
    here = Path(__file__).resolve().parent
    for folder in (here, *here.parents):
        if (folder / ".git").exists():
            return str(folder)
    return None


def protected_paths() -> set[str]:
    """Folders no runtime git write may land in: the manager's checkout and its code's repo."""
    from middle_manager.paths import checkout

    found = {_realpath(checkout())}
    code = _code_repository()
    if code:
        found.add(_realpath(code))
    return found


def is_base_clone(path: str | os.PathLike) -> bool:
    """True for a folder under ``.mm/repos/``: a registered repository's base clone."""
    from middle_manager.paths import repos_dir

    real = Path(_realpath(path))
    root = Path(_realpath(repos_dir()))
    return real != root and root in real.parents


def ceiling_env(path: str | os.PathLike, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``env`` (default: this process's) with the parent of ``path`` first in the git ceiling."""
    out = dict(os.environ if env is None else env)
    parent = os.path.dirname(_realpath(path))
    existing = out.get("GIT_CEILING_DIRECTORIES", "")
    entries = [parent, *(e for e in existing.split(os.pathsep) if e and e != parent)]
    out["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(entries)
    return out


def describe_folder(path: str | os.PathLike) -> str:
    """What a folder holds, as a refusal says it: ``no .git; contains docker/``."""
    folder = Path(path)
    if not folder.exists():
        return "the folder does not exist"
    if not folder.is_dir():
        return "it is not a folder"
    try:
        names = sorted(entry.name + ("/" if entry.is_dir() else "") for entry in folder.iterdir())
    except OSError as exc:
        return f"it cannot be read: {exc}"
    git = "a .git" if (folder / ".git").exists() else "no .git"
    if not names:
        return f"{git}; it is empty"
    shown = ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    return f"{git}; contains {shown}"


PROOF_TIMEOUT_SECONDS = 60


def toplevel(path: str | os.PathLike, *, timeout: float | None = None) -> tuple[str | None, str]:
    """git's top level for ``path`` under the ceiling, and git's words when there is none.

    With ``timeout`` (the command being proved has one), a hung git raises
    ``TimeoutExpired`` as that command would; without one, a probe that does not
    answer in :data:`PROOF_TIMEOUT_SECONDS` counts as no top level.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=os.fspath(path),
            capture_output=True,
            text=True,
            check=False,
            env=ceiling_env(path),
            timeout=timeout or PROOF_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        if timeout:
            raise
        return None, f"git rev-parse did not answer in {PROOF_TIMEOUT_SECONDS}s"
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        return None, lines[0] if lines else f"git rev-parse exited {proc.returncode}"
    return proc.stdout.strip(), ""


def prove(
    path: str | os.PathLike | None, args: Sequence[str], *, timeout: float | None = None
) -> Proof | None:
    """Prove a git write in ``path`` lands in that folder's own repository, or refuse.

    The one check every runtime git write passes before it runs (:func:`run`
    calls it). Refuses, with :class:`GitWriteRefused` naming the folder and what
    it holds, when:

    - git's top level for the folder is not the folder itself (no ``.git`` of its
      own, so a write would land in a repository above it);
    - the folder is the Middle Manager checkout, or the repository its code is in;
    - the folder is a base clone and the write is not one a base clone allows
      (:data:`BASE_CLONE_WRITES`): a commit, reset, switch or clean there is
      refused.

    A command that makes a repository (``init``, ``clone``) is proved by where
    it puts it instead: that folder must not already hold a repository other
    than its own. Returns None for a read, which needs no proof.
    """
    kind = write_kind(args)
    if kind is None:
        return None
    verb, rest = command_of(args)
    if verb in _CREATES:
        return _prove_create(path, verb, rest)
    if path is None:
        raise GitWriteRefused("(no folder)", "a git write needs the folder it writes in", kind)
    folder = os.fspath(path)
    real = _realpath(folder)
    if not os.path.isdir(real):
        raise GitWriteRefused(folder, describe_folder(folder), kind)
    top, why = toplevel(real, timeout=timeout)
    if top is None:
        raise GitWriteRefused(folder, f"{describe_folder(real)} ({why})", kind)
    if _realpath(top) != real:
        raise GitWriteRefused(
            folder, f"{describe_folder(real)}; git's top level for it is {top}", kind
        )
    if real in protected_paths():
        raise GitWriteRefused(folder, "it is the Middle Manager checkout itself", kind)
    base = is_base_clone(real)
    if base:
        _prove_base_clone_write(folder, real, kind, rest)
    return Proof(path=real, toplevel=_realpath(top), base_clone=base)


def slot_problem(path: str | os.PathLike, base_clone: str | os.PathLike) -> str | None:
    """Why ``path`` is not a linked worktree of ``base_clone``; None when it is one.

    The proof a slot passes before it is leased: git's top level for it is the
    folder itself, it is a linked worktree (its git dir is not its common dir),
    and its common dir is ``base_clone``'s. Both lease backends hand out exactly
    that, so a slot that fails holds something else (no ``.git`` and leftovers,
    usually), described as :func:`describe_folder` says it.
    """
    folder = os.fspath(path)
    real = _realpath(folder)
    if not os.path.isdir(real):
        return describe_folder(folder)
    top, why = toplevel(real)
    if top is None:
        return f"{describe_folder(real)} ({why})"
    if _realpath(top) != real:
        return f"{describe_folder(real)}; git's top level for it is {top}"
    dirs = git_dirs(real)
    base_dirs = git_dirs(_realpath(base_clone))
    if dirs is None or base_dirs is None:
        return f"git could not name the git directories of {folder} and {base_clone}"
    git_dir, common = dirs
    if git_dir == common:
        return f"a repository of its own ({common}), not a linked worktree of {base_clone}"
    if common != base_dirs[1]:
        return f"a linked worktree of {common}, not of {base_clone}"
    return None


def git_dirs(path: str | os.PathLike) -> tuple[str, str] | None:
    """``path``'s git dir and common dir, real and absolute, read under the ceiling."""
    proc = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
        cwd=os.fspath(path),
        capture_output=True,
        text=True,
        check=False,
        env=ceiling_env(path),
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or len(lines) < 2:
        return None
    return _realpath(lines[0]), _realpath(lines[1])


def _prove_base_clone_write(folder: str, real: str, kind: str, rest: list[str]) -> None:
    if kind not in BASE_CLONE_WRITES:
        raise GitWriteRefused(
            folder,
            "it is a base clone, a primary checkout that every task's worktree branches "
            "from; a base clone takes only fetch, worktree add/remove/prune and its own "
            f"settings, never {kind}",
            kind,
        )


def _prove_create(path: str | os.PathLike | None, verb: str, rest: list[str]) -> Proof:
    if verb == "clone":
        # The folder a clone makes is its last argument (every runtime clone names
        # one); options before it may take values (``--depth 1``).
        positional = [a for a in rest if not a.startswith("-")]
        target = rest[-1] if len(positional) > 1 and not rest[-1].startswith("-") else None
        if target is None:
            raise GitWriteRefused(
                os.fspath(path or "."), "a clone needs the folder to make", "clone"
            )
        if path is not None and not os.path.isabs(target):
            target = os.path.join(os.fspath(path), target)
    else:
        positional, skip = [], False
        for arg in rest:
            if skip:
                skip = False
            elif arg in ("-b", "--initial-branch", "--template", "--separate-git-dir"):
                skip = True
            elif not arg.startswith("-"):
                positional.append(arg)
        target = os.fspath(path) if path is not None else os.getcwd()
        if positional:
            target = os.path.join(target, positional[0])
    real = _realpath(target)
    if real in protected_paths():
        raise GitWriteRefused(target, "it is the Middle Manager checkout itself", verb)
    if os.path.isdir(real) and verb == "clone" and any(os.scandir(real)):
        raise GitWriteRefused(target, f"{describe_folder(real)}; a clone needs an empty one", verb)
    return Proof(path=real, toplevel=real, base_clone=is_base_clone(real))


def run(
    args: Sequence[str],
    *,
    cwd: str | os.PathLike | None,
    ceiling: bool = True,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    input: str | bytes | None = None,
    text: bool = True,
    errors: str | None = None,
    capture_output: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``git <args>`` in ``cwd``: proved first when it writes, under the ceiling always.

    ``ceiling=False`` is for the few reads whose folder may sit below its
    repository's top level on purpose (a hygiene check run from anywhere in a
    checkout); a write always runs under the ceiling. Everything else is
    ``subprocess.run``'s, and so are its exceptions (``TimeoutExpired``).

    A refused write runs nothing. It comes back the way a failed git command does
    (exit 128, the refusal in stderr), so every caller's existing failure path
    handles it and says why; with ``check=True`` it raises :class:`GitWriteRefused`.
    """
    try:
        proof = prove(cwd, args, timeout=timeout)
    except GitWriteRefused as exc:
        if check:
            raise
        message = f"{exc}\n"
        return subprocess.CompletedProcess(
            ["git", *args],
            REFUSED_EXIT,
            "" if text else b"",
            message if text else message.encode(),
        )
    base_env = dict(os.environ if env is None else env)
    if cwd is not None and (ceiling or proof is not None):
        base_env = ceiling_env(cwd, base_env)
    return subprocess.run(
        ["git", *args],
        cwd=None if cwd is None else os.fspath(cwd),
        capture_output=capture_output,
        text=text,
        check=check,
        timeout=timeout,
        input=input,
        errors=errors,
        env=base_env,
    )


def popen(args: Sequence[str], *, cwd: str | os.PathLike, **kwargs) -> subprocess.Popen:
    """:func:`run`'s proof and ceiling for a git process the caller waits on itself."""
    prove(cwd, args)
    kwargs["env"] = ceiling_env(cwd, kwargs.get("env"))
    return subprocess.Popen(["git", *args], cwd=os.fspath(cwd), **kwargs)
