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

Every command also has **a time limit**. A command whose caller names no
``timeout`` gets :data:`DEFAULT_TIMEOUT_SECONDS`, or, for a read of the forge
(``fetch``, ``ls-remote``), what its waiter allows (:func:`forge_reads_within`;
the heartbeat's tick allows 30 s) and what is left of a running
:mod:`~middle_manager.time_budget` budget. A command cut there comes back as an
ordinary failed one (exit :data:`CUT_EXIT`, a line saying git did not answer
within that many seconds), never as an exception its caller did not expect. A
caller that names its own ``timeout`` keeps ``subprocess.run``'s behaviour; one
that must have no limit at all says so with :data:`NO_LIMIT`, which the suite
allows only where its allowlist gives a reason (``tests/test_time_limits.py``).

A command with a limit runs in a process group of its own
(:mod:`~middle_manager.process_group`): at its limit the group gets SIGTERM, which
git cleans up after (its lock files go), then SIGKILL a few seconds later for
whatever is left, its helpers (ssh, ``git-remote-https``) included. It never
waits on a terminal: its stdin is not one and ``GIT_TERMINAL_PROMPT=0``. A lock it
still left behind is named in its cut line, with the command that removes it.
A :data:`NO_LIMIT` command stays in the caller's group, where a person can answer
its prompt and end it with Ctrl-C. A command the supervisor's stop ended, or one
asked for after the stop's last sweep (which is not run), comes back the way a cut
one does, exit :data:`CUT_EXIT`, with a line saying the supervisor stopped it.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import shlex
import subprocess
import time
from collections.abc import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Windows
    fcntl = None  # type: ignore[assignment]
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from middle_manager import process_group, time_budget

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

#: The limit of a git command whose caller names none: the one the end of a turn
#: already gives its own git commands (``stacks.GIT_TIMEOUT_SECONDS`` and the
#: lease's and the auto-commit's). Before it, such a command had no limit at all,
#: and one stalled forge connection held a turn at "finishing", or a dispatch's
#: admission slot, for good.
DEFAULT_TIMEOUT_SECONDS = 300

#: The limit of a forge read made from the heartbeat's tick (:func:`forge_reads_within`),
#: which looks at the forge again at its next tick. Nowhere else: a turn's end, a
#: dispatch or a delivery waits the default, or what is left of its budget, because a
#: read cut early is a stale answer there.
FORGE_READ_SECONDS = 30

#: The exit status of a command cut at the door's own limit (``timeout(1)``'s).
CUT_EXIT = 124

#: Commands that read the forge. Their default limit is their waiter's
#: (:func:`forge_reads_within`) and what is left of a running time budget; every
#: other command's is :data:`DEFAULT_TIMEOUT_SECONDS`, which no budget shortens, so a
#: local read never fails only because a budget ran out.
FORGE_READS = frozenset({"fetch", "ls-remote"})


class _NoLimit:
    """The type of :data:`NO_LIMIT`."""

    def __repr__(self) -> str:
        return "git_door.NO_LIMIT"


#: Pass as ``timeout`` for a command that must run with no time limit at all. Only
#: the sites ``tests/test_time_limits.py`` allows, each with its reason, may.
NO_LIMIT = _NoLimit()

_FORGE_READ_LIMIT: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "middle_manager_forge_read_limit", default=None
)


@contextlib.contextmanager
def forge_reads_within(seconds: float) -> Iterator[None]:
    """Give every forge read in this thread that names no limit at most ``seconds``.

    For a waiter that cannot wait as long as the default: the heartbeat's tick,
    whose pull requests are looked at again at the next tick anyway.
    """
    token = _FORGE_READ_LIMIT.set(float(seconds))
    try:
        yield
    finally:
        _FORGE_READ_LIMIT.reset(token)


def default_timeout(args: Sequence[str]) -> float:
    """The limit :func:`run` gives ``git <args>`` when its caller names none.

    Raises :class:`time_budget.OutOfTime` for a forge read once a running budget is
    spent: it is not started.
    """
    verb, _rest = command_of(args)
    if verb not in FORGE_READS:
        return float(DEFAULT_TIMEOUT_SECONDS)
    waiter = _FORGE_READ_LIMIT.get()
    return time_budget.limit(DEFAULT_TIMEOUT_SECONDS if waiter is None else waiter)


def did_not_answer(args: Sequence[str], seconds: float) -> str:
    """The line a command cut at ``seconds`` is reported with."""
    verb, _rest = command_of(args)
    return f"{'git ' + verb if verb else 'git'} did not answer within {seconds:g} seconds"


def stopped_by_supervisor(args: Sequence[str], *, started: bool = True) -> str:
    """The line a command the supervisor's stop ended (or never started) is reported with."""
    verb, _rest = command_of(args)
    name = "git " + verb if verb else "git"
    if started:
        return f"{name} was stopped by the supervisor's stop before it finished"
    return f"{name} was not started: the supervisor has stopped"


def _cut(args: Sequence[str], why: str, *, text: bool, check: bool) -> subprocess.CompletedProcess:
    """A command cut at the door's own limit, as an ordinary failed git command."""
    message = f"{why}\n"
    if check:
        raise subprocess.CalledProcessError(
            CUT_EXIT, ["git", *args], "" if text else b"", message if text else message.encode()
        )
    return subprocess.CompletedProcess(
        ["git", *args], CUT_EXIT, "" if text else b"", message if text else message.encode()
    )


class GitWriteRefused(Exception):
    """A git write was refused before it ran: the folder is not the one it claims to be."""

    def __init__(self, path: str, found: str, command: str) -> None:
        self.path = path
        self.found = found
        self.command = command
        super().__init__(f"refusing git {command} in {path}: {found}")


class ProofCut(GitWriteRefused):
    """The proof's own git did not answer in time, so the write was not run.

    Raised only for a caller that named no limit (a caller with one gets the
    ``TimeoutExpired`` its command would have raised); :func:`run` returns it as
    a command cut at its limit (:data:`CUT_EXIT`), not as a refusal.
    """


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


#: git's own variables that name a repository, its index, its objects or its
#: config (``git rev-parse --local-env-vars``, git 2.50.1). In the environment
#: they override the folder a command runs in and the ceiling: with ``GIT_DIR``
#: set, a folder with no ``.git`` is its own top level and a commit lands in the
#: repository ``GIT_DIR`` names. git sets ``GIT_INDEX_FILE`` (and, in a linked
#: worktree, ``GIT_DIR``) for its hooks, so a process started from a hook has
#: them. A fixed list, so dropping them starts no git.
GIT_LOCAL_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_OBJECT_DIRECTORY",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_GRAFT_FILE",
        "GIT_INDEX_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_REPLACE_REF_BASE",
        "GIT_PREFIX",
        "GIT_SHALLOW_FILE",
        "GIT_COMMON_DIR",
    }
)


def without_git_env(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` without :data:`GIT_LOCAL_ENV`: git finds its repository from the folder.

    ``GIT_NO_REPLACE_OBJECTS`` is in the list, so whatever value came in is dropped,
    and then set to ``1`` again: Middle Manager reads objects as they are, never
    through a replace ref (see ``middle_manager/__init__.py``).
    """
    out = {key: value for key, value in env.items() if key not in GIT_LOCAL_ENV}
    out["GIT_NO_REPLACE_OBJECTS"] = "1"
    return out


def _spelled_on_disk(path: str) -> str:
    """``path`` (which exists) as the file system spells it, letter case included.

    On macOS ``os.path.realpath`` keeps the letter case it was given, while git
    answers with the disk's; ``F_GETPATH`` on an open descriptor gives the disk's.
    Elsewhere (a case-sensitive file system) the resolved path is already it.
    """
    get = getattr(fcntl, "F_GETPATH", None) if fcntl is not None else None
    if get is None:
        return path
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return path
    try:
        buf = fcntl.fcntl(fd, get, bytes(1024))
    except OSError:
        return path
    finally:
        os.close(fd)
    return os.fsdecode(buf.split(b"\0", 1)[0]) or path


def on_disk(path: str | os.PathLike) -> str:
    """``path`` resolved and spelled as the disk spells it (the part that exists).

    Every folder the door uses as a working folder, compares, or makes a ceiling
    goes through this first.
    """
    real = os.path.realpath(os.fspath(path))
    head, tail = real, []
    while not os.path.lexists(head):
        parent = os.path.dirname(head)
        if parent == head:
            return real
        tail.append(os.path.basename(head))
        head = parent
    spelled = _spelled_on_disk(head)
    return os.path.join(spelled, *reversed(tail)) if tail else spelled


_realpath = on_disk


def same_folder(a: str | os.PathLike, b: str | os.PathLike) -> bool:
    """Whether ``a`` and ``b`` are one folder: the same file on disk, or (one is
    missing) the same disk spelling."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return on_disk(a) == on_disk(b)


def _inside(path: str | os.PathLike, root: str | os.PathLike) -> bool:
    """Whether ``path`` is strictly below ``root``."""
    real = Path(on_disk(path))
    return any(same_folder(parent, root) for parent in real.parents)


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

    found = {on_disk(checkout())}
    code = _code_repository()
    if code:
        found.add(on_disk(code))
    return found


def _is_protected(path: str | os.PathLike) -> bool:
    return any(same_folder(path, protected) for protected in protected_paths())


def common_dir_of(folder: str) -> str | None:
    """The git common dir of the checkout at ``folder``, read from its ``.git`` (no git run)."""
    dot_git = Path(folder) / ".git"
    if dot_git.is_dir():
        return on_disk(dot_git)
    try:
        text = dot_git.read_text(errors="replace")
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    git_dir = Path(folder, text[len("gitdir:") :].strip())
    try:
        common = (git_dir / "commondir").read_text(errors="replace").strip()
    except OSError:
        return on_disk(git_dir)
    return on_disk(git_dir / common)


def protected_git_dirs() -> set[str]:
    """The git directories of the protected checkouts: no write may land in one of them."""
    found = set()
    for folder in protected_paths():
        common = common_dir_of(folder)
        if common:
            found.add(common)
    return found


def is_base_clone(path: str | os.PathLike) -> bool:
    """True for a folder under ``.mm/repos/``: a registered repository's base clone."""
    from middle_manager.paths import repos_dir

    return _inside(path, repos_dir())


def ceiling_env(
    path: str | os.PathLike, env: Mapping[str, str] | None = None, *, keep_git_env: bool = False
) -> dict[str, str]:
    """``env`` (default: this process's) for a git in ``path``: the parent of ``path`` first
    in the git ceiling, and none of git's own repository variables (:data:`GIT_LOCAL_ENV`)
    unless ``keep_git_env`` (a read :func:`run` was asked to keep them for)."""
    source = os.environ if env is None else env
    out = dict(source) if keep_git_env else without_git_env(source)
    parent = os.path.dirname(on_disk(path))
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


class _Unanswered(str):
    """Why :func:`_locate` has no answer, when the reason is that git did not answer."""


@dataclass(frozen=True)
class _Where:
    """git's answer for a folder: its top level, git dir and common dir (disk spellings)."""

    toplevel: str
    git_dir: str
    common_dir: str


def _locate(path: str, *, timeout: float | None = None) -> tuple[_Where | None, str]:
    """One ``rev-parse`` for ``path`` under the ceiling: where git's repository for it is.

    With ``timeout`` (the command being proved has one), a hung git raises
    ``TimeoutExpired`` as that command would; without one, a git that does not
    answer in :data:`PROOF_TIMEOUT_SECONDS` counts as no answer.
    """
    if not os.path.isdir(path):
        return None, describe_folder(path)
    try:
        proc = process_group.run(
            [
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
            cwd=on_disk(path),
            capture_output=True,
            text=True,
            check=False,
            env=ceiling_env(path),
            timeout=timeout or PROOF_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        if timeout:
            raise
        if isinstance(exc, process_group.NotStarted):
            return None, _Unanswered(stopped_by_supervisor(["rev-parse"], started=False))
        return None, _Unanswered(
            f"git rev-parse did not answer within {PROOF_TIMEOUT_SECONDS:g} seconds"
        )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or len(lines) < 3:
        said = (proc.stderr or proc.stdout).strip().splitlines()
        return None, said[0] if said else f"git rev-parse exited {proc.returncode}"
    return _Where(on_disk(lines[0]), on_disk(lines[1]), on_disk(lines[2])), ""


def toplevel(path: str | os.PathLike, *, timeout: float | None = None) -> tuple[str | None, str]:
    """git's top level for ``path`` under the ceiling, and git's words when there is none."""
    where, why = _locate(os.fspath(path), timeout=timeout)
    return (where.toplevel, "") if where else (None, why)


def _whose_git(folder: str, real: str, where: _Where) -> str | None:
    """Why a folder whose top level is itself still writes elsewhere; None when it does not.

    A repository of its own keeps its git dir at ``<folder>/.git``. A linked
    worktree (git dir apart from its common dir) writes its commits into its common
    dir, which must not be a protected checkout's. A ``.git`` file naming another
    repository's git dir is neither.
    """
    if where.git_dir == where.common_dir:
        if same_folder(where.git_dir, os.path.join(real, ".git")):
            return None
        return (
            f"{describe_folder(real)}; its .git names the git directory {where.git_dir}, "
            "another repository's"
        )
    for protected in protected_git_dirs():
        if same_folder(where.common_dir, protected):
            return (
                f"{describe_folder(real)}; it is a linked worktree of {where.common_dir}, "
                "the Middle Manager checkout's own repository"
            )
    return None


def prove(
    path: str | os.PathLike | None, args: Sequence[str], *, timeout: float | None = None
) -> Proof | None:
    """Prove a git write in ``path`` lands in that folder's own repository, or refuse.

    The one check every runtime git write passes before it runs (:func:`run`
    calls it). One ``rev-parse`` asks git for the folder's top level, git dir and
    common dir. Refuses, with :class:`GitWriteRefused` naming the folder and what
    it holds, when:

    - git's top level for the folder is not the folder itself (no ``.git`` of its
      own, so a write would land in a repository above it);
    - the folder's git dir is not its own: a repository of its own keeps it at
      ``<folder>/.git``, and a linked worktree's common dir must not be the
      Middle Manager checkout's (or its code's) repository;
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
    real = on_disk(folder)
    if not os.path.isdir(real):
        raise GitWriteRefused(folder, describe_folder(folder), kind)
    where, why = _locate(real, timeout=timeout)
    if where is None and isinstance(why, _Unanswered):
        raise ProofCut(folder, f"{why}, so whether it is a repository of its own is unknown", kind)
    if where is None:
        raise GitWriteRefused(folder, f"{describe_folder(real)} ({why})", kind)
    if not same_folder(where.toplevel, real):
        raise GitWriteRefused(
            folder, f"{describe_folder(real)}; git's top level for it is {where.toplevel}", kind
        )
    if _is_protected(real):
        raise GitWriteRefused(folder, "it is the Middle Manager checkout itself", kind)
    elsewhere = _whose_git(folder, real, where)
    if elsewhere:
        raise GitWriteRefused(folder, elsewhere, kind)
    base = is_base_clone(real)
    if base:
        _prove_base_clone_write(folder, real, kind, rest)
    return Proof(path=real, toplevel=where.toplevel, base_clone=base)


def slot_problem(path: str | os.PathLike, base_clone: str | os.PathLike) -> str | None:
    """Why ``path`` is not a linked worktree of ``base_clone``; None when it is one.

    The proof a slot passes before it is leased: git's top level for it is the
    folder itself, it is a linked worktree (its git dir is not its common dir),
    and its common dir is ``base_clone``'s. Both lease backends hand out exactly
    that, so a slot that fails holds something else (no ``.git`` and leftovers,
    usually), described as :func:`describe_folder` says it.
    """
    folder = os.fspath(path)
    real = on_disk(folder)
    if not os.path.isdir(real):
        return describe_folder(folder)
    where, why = _locate(real)
    if where is None:
        return f"{describe_folder(real)} ({why})"
    if not same_folder(where.toplevel, real):
        return f"{describe_folder(real)}; git's top level for it is {where.toplevel}"
    base_dirs = git_dirs(base_clone)
    if base_dirs is None:
        return f"git could not name the git directories of {base_clone}"
    if where.git_dir == where.common_dir:
        return (
            f"a repository of its own ({where.common_dir}), not a linked worktree of {base_clone}"
        )
    if not same_folder(where.common_dir, base_dirs[1]):
        return f"a linked worktree of {where.common_dir}, not of {base_clone}"
    return None


def git_dirs(path: str | os.PathLike) -> tuple[str, str] | None:
    """``path``'s git dir and common dir, on disk and absolute, read under the ceiling.

    Bounded by :data:`PROOF_TIMEOUT_SECONDS`, as the proof is: a git that does not
    answer counts as none.
    """
    where, _why = _locate(os.fspath(path))
    return (where.git_dir, where.common_dir) if where else None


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
    real = on_disk(target)
    if _is_protected(real):
        raise GitWriteRefused(target, "it is the Middle Manager checkout itself", verb)
    if os.path.isdir(real) and verb == "clone" and any(os.scandir(real)):
        raise GitWriteRefused(target, f"{describe_folder(real)}; a clone needs an empty one", verb)
    return Proof(path=real, toplevel=real, base_clone=is_base_clone(real))


#: The lock files git leaves in a git dir when it is ended before it can clean up,
#: besides any ``*.lock`` under ``refs/``. Each makes every later git command that
#: needs it fail ("Unable to create '...lock': File exists") until it is removed.
LOCK_FILES = ("index.lock", "shallow.lock", "packed-refs.lock", "HEAD.lock", "config.lock")


def dirs_on_disk(folder: str | os.PathLike) -> list[str]:
    """``folder``'s git dir and, when it differs, its common dir, read from disk (no git run).

    A folder with a ``.git`` directory is its own; a ``.git`` file names a linked
    worktree's git dir, whose ``commondir`` names the repository's. Empty when
    ``folder`` has neither.
    """
    dot_git = os.path.join(os.fspath(folder), ".git")
    if os.path.isdir(dot_git):
        return [dot_git]
    try:
        with open(dot_git, encoding="utf-8") as handle:
            line = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        return []
    if not line.startswith("gitdir:"):
        return []
    git_dir = os.path.join(os.fspath(folder), line.split(":", 1)[1].strip())
    found = [os.path.normpath(git_dir)]
    try:
        with open(os.path.join(git_dir, "commondir"), encoding="utf-8") as handle:
            common = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        return found
    if common:
        found.append(os.path.normpath(os.path.join(git_dir, common)))
    return found


#: A ``HEAD`` git takes as one (``validate_headref``): a symbolic ref under
#: ``refs/``, or a full object id.
_HEAD = re.compile(r"ref:\s*refs/\S*|[0-9a-f]{40}|[0-9a-f]{64}")

#: A line of a repository's config that may move its top level away from the
#: folder or make it bare: a ``worktree`` key, a ``bare`` key not set to false, an
#: include. Matched as text, so a match only ever sends the folder to git.
_MOVES_TOP = re.compile(
    r"^\s*(?:worktree\b|bare\b(?!\s*=\s*false\s*(?:[#;].*)?$)|\[\s*include)",
    re.IGNORECASE | re.MULTILINE,
)


def own_repository_on_disk(folder: str | os.PathLike) -> bool:
    """Whether the disk alone proves git's top level for ``folder`` is ``folder``.

    For a display that would otherwise start one ``git rev-parse`` per folder
    (``mm health``'s look at the worktree pools): True only for what git's own test
    of a git directory (``is_git_directory``) accepts at ``folder/.git``, read from
    :func:`dirs_on_disk`. Either ``.git`` is a directory with a valid ``HEAD``,
    ``objects/`` and ``refs/``, or it is a file ``gitdir: X`` (that one line) whose
    ``X`` has a valid ``HEAD`` and whose common dir (``X``'s ``commondir``, or ``X``)
    has ``objects/`` and ``refs/``. Anything else is False: no ``.git``, a ``.git``
    naming a folder that is gone (a pruned worktree), an empty one, no ``HEAD``; a
    config that may move the top level (a ``worktree`` or ``bare`` key, an include,
    a ``config.worktree`` file); a folder or git directory another user owns (git's
    ``safe.directory`` check).

    False never means "not a repository": the caller asks git (:func:`toplevel`),
    so what this cannot prove is answered, in git's words, as before. Never used to
    prove a write or a lease (:func:`prove`, :func:`slot_problem` run git).
    """
    path = os.fspath(folder)
    dirs = dirs_on_disk(path)
    if not dirs:
        return False
    git_dir, common = dirs[0], dirs[-1]
    dot_git = os.path.join(path, ".git")
    if os.path.isdir(dot_git):
        if os.path.lexists(os.path.join(dot_git, "commondir")):
            return False  # git would take its common dir from there
    else:
        # A gitfile as git reads it: "gitdir: <path>", that one line, the path as is.
        try:
            with open(dot_git, encoding="utf-8") as handle:
                text = handle.read(4097)
        except (OSError, UnicodeDecodeError):
            return False
        target = text[len("gitdir: ") :].rstrip("\r\n")
        if (
            len(text) > 4096
            or not text.startswith("gitdir: ")
            or not target
            or target != target.strip()
            or "\n" in target
            or "\r" in target
        ):
            return False
    me = os.geteuid()
    for owned in (path, dot_git, git_dir, common):
        try:
            if os.stat(owned).st_uid != me:
                return False
        except OSError:
            return False
    head = os.path.join(git_dir, "HEAD")
    try:
        if os.path.islink(head) or not os.path.isfile(head):
            return False
        with open(head, encoding="utf-8") as handle:
            if not _HEAD.fullmatch(handle.read(200).strip()):
                return False
    except (OSError, UnicodeDecodeError):
        return False
    if not all(os.path.isdir(os.path.join(common, name)) for name in ("objects", "refs")):
        return False
    for where in dict.fromkeys((git_dir, common)):
        if os.path.lexists(os.path.join(where, "config.worktree")):
            return False
        try:
            with open(os.path.join(where, "config"), encoding="utf-8", errors="replace") as handle:
                if _MOVES_TOP.search(handle.read()):
                    return False
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return True


def lock_files(git_dir: str | os.PathLike) -> list[Path]:
    """The lock files present in one git dir: :data:`LOCK_FILES` and ``refs/**/*.lock``."""
    root = Path(git_dir)
    found = [root / name for name in LOCK_FILES if (root / name).is_file()]
    refs = root / "refs"
    if refs.is_dir():
        with contextlib.suppress(OSError):
            found += sorted(p for p in refs.rglob("*.lock") if p.is_file())
    return found


def locks_left_since(folder: str | os.PathLike, started: float) -> list[Path]:
    """Lock files in ``folder``'s git dirs made at or after ``started`` (a ``time.time()``)."""
    left: list[Path] = []
    for git_dir in dirs_on_disk(folder):
        for lock in lock_files(git_dir):
            with contextlib.suppress(OSError):
                if lock.stat().st_mtime >= started - 1:
                    left.append(lock)
    return left


def left_locks_line(locks: Sequence[Path]) -> str:
    """What a cut command's line adds when it left lock files behind despite SIGTERM."""
    if not locks:
        return ""
    names = ", ".join(str(lock) for lock in locks)
    remove = " ".join(shlex.quote(str(lock)) for lock in locks)
    return (
        f"; it left {names} behind, and git in that repository fails until it is "
        f"removed: once no git is running there, `rm {remove}` removes it"
    )


def _missing_folder(args: Sequence[str], cwd: str, *, text: bool) -> subprocess.CompletedProcess:
    """What ``git -C <cwd>`` gave for a folder that is gone: exit 128, naming it."""
    message = f"fatal: cannot change to '{cwd}': No such file or directory\n"
    return subprocess.CompletedProcess(
        ["git", *args], REFUSED_EXIT, "" if text else b"", message if text else message.encode()
    )


def run(
    args: Sequence[str],
    *,
    cwd: str | os.PathLike | None,
    ceiling: bool = True,
    keep_git_env: bool = False,
    env: Mapping[str, str] | None = None,
    timeout: float | _NoLimit | None = None,
    input: str | bytes | None = None,
    text: bool = True,
    errors: str | None = None,
    capture_output: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``git <args>`` in ``cwd``: proved first when it writes, under the ceiling always.

    ``ceiling=False`` is for the few reads whose folder may sit below its
    repository's top level on purpose (a hygiene check run from anywhere in a
    checkout); a write always runs under the ceiling. git's own repository
    variables (:data:`GIT_LOCAL_ENV`) are dropped from every git started here;
    ``keep_git_env=True`` keeps them for a read only, the hygiene check a commit
    hook runs, whose staged changes are in the index git names there. Everything
    else is ``subprocess.run``'s, and so are its exceptions (``TimeoutExpired``).

    ``timeout=None`` means the door's own limit (:func:`default_timeout`), not
    none: a command cut there, or a write whose proof's git did not answer, comes
    back the way a failed git command does (exit :data:`CUT_EXIT`, a line saying
    git did not answer within that many seconds), and with ``check=True`` raises
    what a failed command raises, except a write whose proof was cut: that raises
    :class:`ProofCut` (a :class:`GitWriteRefused`), not ``CalledProcessError``,
    because nothing ran. A ``timeout`` the caller names is honoured as
    ``subprocess.run`` honours it, ``TimeoutExpired`` and all. :data:`NO_LIMIT` is
    no limit at all.

    A command with a limit (the default or a named one) runs in a process group of
    its own with no terminal to prompt on, and is stopped there with SIGTERM, then
    SIGKILL (:func:`process_group.stop`), at its limit and whenever its wait is
    interrupted (Ctrl-C), which is then re-raised. A cut that left a lock file
    behind says so in its line. A :data:`NO_LIMIT` command runs in the caller's
    group, as a command run from a shell does.

    A folder that is gone fails the way ``git -C`` did (exit 128, naming it), and
    never raises. A refused write runs nothing. It comes back the way a failed git
    command does (exit 128, the refusal in stderr), so every caller's existing
    failure path handles it and says why; with ``check=True`` it raises
    :class:`GitWriteRefused`.
    """
    # The proof gets exactly what the caller named: with a limit of its own, a hung
    # proof raises as the command would; without one, it is a cut (below).
    named = None if timeout is None or isinstance(timeout, _NoLimit) else timeout
    try:
        proof = prove(cwd, args, timeout=named)
    except GitWriteRefused as exc:
        if check:
            raise
        if isinstance(exc, ProofCut):
            return _cut(args, f"{exc}", text=text, check=False)
        message = f"{exc}\n"
        return subprocess.CompletedProcess(
            ["git", *args],
            REFUSED_EXIT,
            "" if text else b"",
            message if text else message.encode(),
        )
    if cwd is not None and not os.path.isdir(cwd):
        gone = _missing_folder(args, os.fspath(cwd), text=text)
        if check:
            raise subprocess.CalledProcessError(
                gone.returncode, gone.args, gone.stdout, gone.stderr
            )
        return gone
    base_env = dict(os.environ if env is None else env)
    if proof is not None or not keep_git_env:
        base_env = without_git_env(base_env)
    if cwd is not None and (ceiling or proof is not None):
        base_env = ceiling_env(cwd, base_env, keep_git_env=proof is None and keep_git_env)
    folder = None if cwd is None else on_disk(cwd)
    if isinstance(timeout, _NoLimit):
        # No limit, so nothing to cut: the command stays in the caller's process
        # group, where a person running it in the foreground can answer a prompt
        # and end it with Ctrl-C (the first clone `mm repo add` makes).
        return subprocess.run(
            ["git", *args],
            cwd=folder,
            capture_output=capture_output,
            text=text,
            check=check,
            timeout=None,
            input=input,
            errors=errors,
            env=base_env,
        )
    limit = named
    started = time.time()
    try:
        if timeout is None:
            limit = default_timeout(args)
        done = process_group.run(
            ["git", *args],
            cwd=folder,
            capture_output=capture_output,
            text=text,
            check=False,
            timeout=limit,
            input=input,
            errors=errors,
            env=base_env,
        )
    except subprocess.TimeoutExpired as exc:
        if timeout is not None:
            raise
        if isinstance(exc, time_budget.OutOfTime):  # never started
            return _cut(args, str(exc), text=text, check=check)
        if isinstance(exc, process_group.NotStarted):
            return _cut(args, stopped_by_supervisor(args, started=False), text=text, check=check)
        why = did_not_answer(args, limit)
        if folder is not None:
            why += left_locks_line(locks_left_since(folder, started))
        return _cut(args, why, text=text, check=check)
    if isinstance(done, process_group.StoppedProcess):
        # Ended by the supervisor's stop: as unfinished as a cut, so each caller's
        # "unknown" path takes it, with one line saying who stopped it.
        return _cut(args, stopped_by_supervisor(args), text=text, check=check)
    if check and done.returncode:
        raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
    return done


def popen(args: Sequence[str], *, cwd: str | os.PathLike, **kwargs) -> subprocess.Popen:
    """:func:`run`'s proof and ceiling for a git process the caller waits on itself."""
    prove(cwd, args)
    kwargs["env"] = ceiling_env(cwd, kwargs.get("env"))
    if not os.path.isdir(cwd):
        # A read in a folder that is gone: git says so itself, as ``git -C`` did.
        return subprocess.Popen(["git", "-C", os.fspath(cwd), *args], **kwargs)
    return subprocess.Popen(["git", *args], cwd=on_disk(cwd), **kwargs)
