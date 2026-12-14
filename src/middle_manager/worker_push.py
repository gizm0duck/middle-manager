"""A worker's git refuses to push, and the end of every turn reads the forge.

mm pushes a worker's lease branch itself, at the end of the turn and at
delivery, after the secret and size gate (:mod:`middle_manager.file_gate`). A
worker has no reason to push, and one that does skips that gate: a slot's
``origin`` is the forge, and the worker runs with the user's own credentials.
Two layers stand in the way.

1. **git refuses.** Every worker launch gets ``GIT_CONFIG_GLOBAL`` pointing at
   a file of its own under the Middle Manager home, outside the worktree, which
   the worker's git reads in place of the user's global configuration. The file
   rewrites every push URL (``url.<helper>::.pushInsteadOf``: the empty prefix,
   which matches any URL, plus every push rewrite and remote URL git already
   knows, so a longer rule of the user's cannot win) to a remote helper that
   prints the rule and fails: ``bin/git-remote-mm-worker-push-refused``. Then it
   includes the user's own global files, so identity, credential helpers and
   fetch rewrites stay as they were. Fetch, including a sparse clone's lazy
   fetches, never reads a push rewrite. The supervisor's own pushes run in the
   supervisor's process, which never has this variable.

   It stops a worker that pushes by mistake or by habit, by remote name or by
   URL, over https, ssh or a local path. It does not stop one that works around
   it on purpose: ``git -c remote.origin.pushurl=<url> push``, ``git send-pack``,
   another ``GIT_CONFIG_GLOBAL``, or one plain command that edits the file
   (``git config --global --unset-all url.mm-worker-push-refused::.pushInsteadOf``).
   A remote with its own ``pushurl`` in the repository's configuration is not
   covered, because git applies no push rewrite to it, and any ``pushInsteadOf``
   in the system configuration wins, because git reads that file first.
   Only a launch writes a task's file (any other worker environment built while a
   worker runs gets a file of its own). The runner keeps what it wrote (digest,
   inode and change time) in memory for the turn and compares at its end
   (:func:`check_config`); ``mm health`` and ``mm doctor`` ask the supervisor for
   it, and say "in force" only while every task's file is the one its launch
   wrote. After a supervisor restart they compare with the launch's
   ``worker_git_config_written`` event and the digest beside the file, which must
   agree; a live worker with no record counts as changed.

2. **The gate follows the forge; blame follows the history** (:func:`check`).
   Every push mm makes records the commit first as intended, then as put on the
   forge; the records are in the database, never in a ref. At the end of every
   turn, a tip of the task's branch on the forge (``ls-remote``, the exact ref
   name only) that mm did not record is fetched and the secret and size gate runs
   over it, whoever put it there. Once the gate has read it, one event says the
   branch moved on the forge outside mm, and adds that the commits are in this
   worker's history only when they are (``worker_pushed``; otherwise
   ``branch_moved_outside_mm``). A secret found there is already on the forge:
   the turn stops, the line says to rotate it, and a to-do is opened.
   ``mm status`` and ``mm health`` show the event until a person runs
   ``mm task seen-push``; a clean move of commits not in the worker's history (a
   cascade, a person's push) is one event and one heartbeat line. A forge that
   cannot be read, or a tip the gate cannot read, leaves the check owed: the tip
   is not recorded, mm's own push and delivery of the branch wait for as long as
   it is owed (:func:`before_push`), and the heartbeat says so once, then daily.

   The commits an event names are those the tip adds over the forge's default
   branch, read from the forge too (a worker can move the slot's tracking ref).

   Every forge read and push first compares the slot's resolved fetch and push
   URL with the forge mm recorded (:func:`repos.forge_route_problem`); a rewrite in
   the slot's own configuration (the base clone's and the worktree's, and what
   they include) is not followed: one event, and the turn stops. A rewrite from
   the user's own configuration, by whatever include, is followed.

   Every other ref is read in the same ``ls-remote``, which reads all of them,
   once as the worker launches (:data:`LAUNCH_READ_SECONDS`) and once at the end
   of the turn (:func:`check_all`). What moved during the turn and whose tip mm
   did not push is judged from the forge, in batches of distinct tips
   (:data:`FETCH_CAP` in the first, up to :data:`BATCH_MAX`), batch after batch
   until they or the check's budget run out: what the slot's store lacks is
   fetched into ``refs/mm/forge-refs/`` (by name, one name per tip of the batch;
   then by id what is still missing; a shallow range is deepened), history is read with
   the slot's graft and shallow files and replace refs off, and clean means every
   added content was read (or sized, from 64 KiB). A turn whose end read failed is
   compared at the next read that succeeds, as that turn. Between turns only what
   the store holds is read. Nothing is skipped by name but ``refs/pull/`` and
   ``refs/merge-requests/`` on github.com and gitlab.com. One check of a
   repository runs at a time and gates each distinct tip once; a ref is gated
   once per repository, and a refused file said once by
   its content: one ``forge_ref_moved_outside_mm`` fact about the repository, one
   to-do, shown until a person acknowledges it. It stops a turn only when the
   commits were made in that worker's worktree (HEAD's reflog; asked per task). A
   ref still unread is a ``forge_ref_unread`` fact, and refs left unexamined (the
   budget spent, a failed fetch) a ``forge_refs_unexamined`` one: both hold nothing
   and are tried again at every check of the repository. When that count rose at
   the end of :data:`BEHIND_AFTER` turns in a row, each check spending its whole
   budget, one ``forge_check_not_keeping_up`` line says so, once, with the two
   ways out.

   The check at a turn's end and the read at a launch each run inside one time
   budget (:func:`budget_for`, :mod:`middle_manager.time_budget`), counted only
   while a check runs; every git command in it gets the smaller of its own limit
   and what is left. The task's branch is judged first, then the default
   branch, then the tips HEAD's reflog names, then the rest. A branch the budget
   did not reach leaves the check owed; other refs it did not reach are left
   unexamined (:data:`TIME_RAN_OUT`), hold nothing, and the next check goes on
   from there. No read fetches a missing object on its own (:data:`_NO_LAZY`).

   A repository set to ``mm repo set <repo> --forge-refs own`` (default ``all``)
   judges only the task's branch and its default branch (:func:`_in_scope`): for
   a repository with so many busy refs that judging every one at the end of a
   turn takes too long. The ``ls-remote`` still reads every ref, and every other
   ref is kept as a first read keeps it (never judged, not held as read), so a
   switch back to ``all`` compares from the latest read, and an unread or
   unexamined fact about a ref no longer judged settles at the next check. It
   trades away seeing a worker's push to any other ref; layer 1 still refuses
   that push.

   What it does not see is listed in ``docs/manager-runtime.md`` (another
   repository; between turns, what the store does not hold; a push undone inside
   one turn; blame from the reflog only; a tag on a blob or a tree stops no turn;
   large contents sized, not read; a worker that writes mm's database; with
   ``--forge-refs own``, every ref but the task's branch and the default branch).
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from middle_manager import git_door, time_budget
from middle_manager.state import store

#: The remote-helper transport every push URL of a worker is rewritten to.
HELPER = "mm-worker-push-refused"
#: The program git runs for that transport; it lives in the checkout's ``bin/``,
#: which is first on every worker's ``PATH``.
HELPER_PROGRAM = f"git-remote-{HELPER}"
#: The configuration key holding the rewrites, as ``git config`` reads it.
RULE_KEY = f"url.{HELPER}::.pushinsteadof"

#: The task's branch moved on the forge outside mm, and the commits are this
#: worker's own: in its history, and not fetched from someone else's push.
WORKER_PUSHED = "worker_pushed"
#: The task's branch moved on the forge outside mm, and the commits are not this
#: worker's own (another clone, a person, a commit its HEAD never stood on).
BRANCH_MOVED = "branch_moved_outside_mm"
#: A worker's git configuration file was gone or changed at the end of its turn.
CONFIG_CHANGED = "worker_git_config_changed"
#: A person has seen a task's reported events (`mm task seen-push`).
WORKER_PUSH_SEEN = "worker_push_seen"
#: mm put this commit on the task's branch on the forge (delivery's push).
FORGE_TIP_RECORDED = "forge_tip_recorded"
#: The forge could not be read at the end of a turn: the check is owed.
FORGE_CHECK_OWED = "forge_check_owed"
#: An owed check was made, and found nothing new.
FORGE_CHECK_DONE = "forge_check_done"
#: mm is about to push this commit to the task's branch (written before the push,
#: so a crash or a cut push never leaves mm's own commit unrecorded).
FORGE_PUSH_INTENDED = "forge_push_intended"
#: The slot's own configuration resolves the forge remote somewhere else.
FORGE_ROUTE_CHANGED = "forge_route_changed"
#: A launch wrote a worker's git configuration: its digest, inode and change time.
CONFIG_WRITTEN = "worker_git_config_written"
#: A ref of the forge that is not a task's branch (another branch, a tag) moved to
#: commits the slot holds and mm did not push: gated, and said once.
REF_MOVED = "forge_ref_moved_outside_mm"
#: mm read every ref of the forge for a task (the launch or the end of a turn, or
#: a check made later) and kept what it read: the digest of the file it wrote.
REFS_READ = "forge_refs_read"
#: The forge's other refs had no earlier read to compare with, so a push to
#: another branch or a tag before this read cannot be seen.
REFS_UNCOMPARED = "forge_refs_uncompared"
#: A ref no check could read: what it is at, and what clears it. A repository
#: fact: it holds no task's push or delivery, and is shown until a check reads it.
REF_UNREAD = "forge_ref_unread"
#: A check read a ref that was unread, or found it gone from the forge.
REF_UNREAD_SETTLED = "forge_ref_unread_settled"
#: Every (ref, tip) one check read and gated, clean or not: not gated again.
REFS_GATED = "forge_refs_gated"
#: Refs that moved during a turn and were not examined (the check's time ran out,
#: or the fetch failed): how many, said once; the next check reads them again.
REFS_UNEXAMINED = "forge_refs_unexamined"
#: A repository's unexamined refs were all read, settled or gone: out of view.
REFS_UNEXAMINED_SETTLED = "forge_refs_unexamined_settled"
#: A repository's unexamined refs rose at the end of several turns in a row, each
#: check spending its whole budget: its forge check is not keeping up. Said once
#: until they empty.
FORGE_CHECK_BEHIND = "forge_check_not_keeping_up"
#: A refused file on another ref was already said for the repository, and the
#: commits that carried it are this task's worker's own: it is named.
REF_BLAMED = "forge_ref_blamed"

#: What `mm status` and `mm health` show until `mm task seen-push` (a clean move
#: of commits not in the worker's history is left to the heartbeat's one line).
REPORTED = (
    WORKER_PUSHED,
    BRANCH_MOVED,
    CONFIG_CHANGED,
    FORGE_ROUTE_CHANGED,
    REF_MOVED,
    REFS_UNCOMPARED,
    REFS_UNEXAMINED,
    FORGE_CHECK_BEHIND,
)

#: The events whose commit is a tip of the task's branch that mm put there or
#: already gated: its own pushes (end of turn, `mm task push`, delivery, a
#: confirmed branch update), a move onto a cascade, a tip already reported.
_KNOWN_TIPS = {
    "pushed_by_manager": "head_sha",
    "delivered": "head_sha",
    FORGE_PUSH_INTENDED: "tip",
    FORGE_TIP_RECORDED: "tip",
    "worktree_cascaded": "to",
    "pr_branch_updated": "to",
    WORKER_PUSHED: "tip",
    BRANCH_MOVED: "tip",
}

#: At most this many commits are named in one event.
_COMMITS_NAMED = 20

_GIT_SECONDS = 30


def config_dir() -> Path:
    from middle_manager.paths import mm_home

    return mm_home() / "run" / "worker-git"


def config_path(task_id: int | None) -> Path:
    """The file a launch writes for ``task_id`` (no task: the one health writes)."""
    return config_dir() / (
        f"task-{task_id}.gitconfig" if task_id is not None else "worker.gitconfig"
    )


def side_path(task_id: int) -> Path:
    """The file a worker environment built while that task's worker runs gets.

    Only a launch writes a task's own file: `mm receipt` and the like, during a
    turn, would otherwise put the rule back and erase what the worker changed.
    """
    return config_dir() / f"task-{task_id}.not-a-launch.gitconfig"


def helper_path() -> Path:
    from middle_manager.manager.launch import repo_root

    return Path(repo_root()) / "bin" / HELPER_PROGRAM


def _ours(path: str) -> bool:
    try:
        return Path(path).resolve().parent == config_dir().resolve()
    except OSError:
        return False


def user_global_files(env: dict[str, str]) -> list[str]:
    """The files git would read as the user's global configuration under ``env``.

    ``GIT_CONFIG_GLOBAL`` when it is set (and not one of these files), else the
    XDG file and then ``~/.gitconfig``, in the order git reads them (the later
    one wins). A file that does not exist is still named: an include of a missing
    file is ignored, and one the user creates later is read.
    """
    given = env.get("GIT_CONFIG_GLOBAL")
    if given and not _ours(given):
        return [given]
    home = env.get("HOME") or os.path.expanduser("~")
    xdg = env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return [os.path.join(xdg, "git", "config"), os.path.join(home, ".gitconfig")]


def _user_env(env: dict[str, str]) -> dict[str, str]:
    out = dict(env)
    given = out.get("GIT_CONFIG_GLOBAL")
    if given and _ours(given):
        out.pop("GIT_CONFIG_GLOBAL")
    return out


def _known_prefixes(env: dict[str, str], worktree: str | None) -> list[str]:
    """Every push rewrite and remote URL git knows for ``worktree``, as the user's git.

    Each becomes a push rewrite of ours too. git picks the longest matching
    prefix, and the first one read on a tie; ours is read first, so a user's
    ``pushInsteadOf`` never wins over it, and a remote's own URL is matched whole.
    """
    found: list[str] = []
    cwd = worktree if worktree and os.path.isdir(worktree) else None
    for pattern in (r"^url\..*\.pushinsteadof$", r"^remote\..*\.url$"):
        try:
            proc = git_door.run(
                ["config", "--includes", "--get-regexp", pattern],
                cwd=cwd,
                env=_user_env(env),
                timeout=_GIT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            _key, _, value = line.partition(" ")
            if value and value not in found:
                found.append(value)
    return found


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render(env: dict[str, str], task_id: int | None, worktree: str | None) -> str:
    """The text of a worker's git configuration file."""
    prefixes = ["", *(p for p in _known_prefixes(env, worktree) if "\n" not in p)]
    lines = [
        "# Written by Middle Manager for a worker's git"
        + (f" (task {task_id})" if task_id is not None else "")
        + ". A worker does not push: every push",
        "# URL goes to a helper that refuses it, and mm pushes the branch when the turn ends.",
        "# The user's own global configuration is included below, unchanged.",
        f'[url "{HELPER}::"]',
        *(f"\tpushInsteadOf = {_quoted(prefix)}" for prefix in prefixes),
        "[include]",
        *(f"\tpath = {_quoted(path)}" for path in user_global_files(env)),
        "",
    ]
    return "\n".join(lines)


class GuardNotWritten(OSError):
    """A worker's git configuration cannot be written: the worker is not launched."""

    def __init__(self, path: Path, exc: OSError) -> None:
        super().__init__(
            f"the worker was not launched: its git configuration, which refuses a push, "
            f"cannot be written at {path} ({type(exc).__name__}: {exc})"
        )


def digest_path(path: Path) -> Path:
    """Where the digest of what a launch wrote to ``path`` is kept.

    Read only when no supervisor holds the launch's record (after a restart), and
    then it must agree with the launch's event.
    """
    return path.with_name(path.name + ".sha256")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _replace(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@dataclass(frozen=True)
class Stamp:
    """What a launch wrote to a task's file: its digest, and the file it made."""

    digest: str
    inode: int
    ctime_ns: int

    @classmethod
    def of(cls, path: Path) -> Stamp | None:
        try:
            data = path.read_bytes()
            stat = path.stat()
        except OSError:
            return None
        return cls(digest=_digest(data), inode=stat.st_ino, ctime_ns=stat.st_ctime_ns)

    def payload(self) -> dict:
        return {"digest": self.digest, "inode": self.inode, "ctime_ns": self.ctime_ns}

    @classmethod
    def from_payload(cls, payload: object) -> Stamp | None:
        if not isinstance(payload, dict):
            return None
        try:
            return cls(
                digest=str(payload["digest"]),
                inode=int(payload["inode"]),
                ctime_ns=int(payload["ctime_ns"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


def write_config(
    env: dict[str, str], task_id: int | None, worktree: str | None, *, path: Path | None = None
) -> Path:
    """Write a worker's git configuration and return its path.

    A task's own file gets the digest of what was written beside it. Raises
    :class:`GuardNotWritten`.
    """
    path = path or config_path(task_id)
    data = render(env, task_id, worktree).encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace(path, data)
        if task_id is not None and path == config_path(task_id):
            _replace(digest_path(path), (_digest(data) + "\n").encode())
    except OSError as exc:
        raise GuardNotWritten(path, exc) from exc
    return path


def _live(conn, task_id: int) -> bool:
    try:
        return bool(store.live_runners_for_task(conn, task_id))
    except Exception:  # noqa: BLE001 - unknown is not live: a launch file is written
        return False


def write_for(
    env: dict[str, str], task_id: int | None, worktree: str | None, *, launch: bool
) -> Path:
    """A worker environment's git configuration file, written; its path.

    A launch writes the task's own file and records what it wrote (an event).
    Anything else that builds a worker environment for a task whose worker runs
    (`mm receipt` during a turn) gets a file of its own, so the worker's file is
    never put back behind the end of the turn's compare. With no worker running,
    the task's file is written and recorded again, as a launch would.
    """
    if task_id is None:
        return write_config(env, None, worktree)
    from middle_manager.state import init_db

    conn = None
    with contextlib.suppress(Exception):
        conn = init_db()
    if not launch and conn is not None and _live(conn, task_id):
        return write_config(env, task_id, worktree, path=side_path(task_id))
    path = write_config(env, task_id, worktree)
    stamp = Stamp.of(path)
    if conn is not None and stamp is not None:
        with contextlib.suppress(Exception):
            store.append_event(
                conn,
                kind=CONFIG_WRITTEN,
                payload={
                    "task_id": task_id,
                    "path": str(path),
                    **stamp.payload(),
                    "summary": f"wrote task {task_id}'s worker git configuration {path}",
                },
                run_id=None,
                task_id=task_id,
            )
    return path


def holds_rule(path: Path) -> bool:
    """Whether ``path`` rewrites every push URL (the empty prefix) to the helper.

    For wording only: a file is judged by what its launch wrote, never by this.
    """
    try:
        proc = git_door.run(
            ["config", "--file", str(path), "--get-all", RULE_KEY],
            cwd=None,
            timeout=_GIT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and "" in proc.stdout.split("\n")


_UNGIVEN = object()


def recorded_stamp(conn, task_id: int) -> Stamp | None:
    """What the task's last launch recorded writing (its event), or None."""
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (task_id, CONFIG_WRITTEN),
    ).fetchone()
    if row is None:
        return None
    try:
        return Stamp.from_payload(json.loads(row["payload"]))
    except (TypeError, ValueError):
        return None


def file_problem(
    task_id: int, stamp: Stamp | None | object = _UNGIVEN, *, beside: bool = False
) -> str | None:
    """What is wrong with a task's file against what its launch wrote, or None.

    ``stamp`` is the launch's record; with none, the file counts as changed. Not
    given at all, the launch's event is read, and the digest beside the file must
    agree with it (the record a supervisor restart falls back to). ``beside``
    reads that digest too.
    """
    if stamp is _UNGIVEN:
        from middle_manager.state import init_db

        stamp, beside = recorded_stamp(init_db(), task_id), True
    if not isinstance(stamp, Stamp):
        return "has no record of what its launch wrote, so it counts as changed"
    path = config_path(task_id)
    try:
        data = path.read_bytes()
        stat = path.stat()
    except FileNotFoundError:
        return "is gone"
    except OSError as exc:
        return f"cannot be read ({exc})"
    if _digest(data) != stamp.digest:
        gone = "" if holds_rule(path) else ", and the push rule is gone"
        return "changed after its launch" + gone
    if (stat.st_ino, stat.st_ctime_ns) != (stamp.inode, stamp.ctime_ns):
        return (
            "was written again after its launch (the same text, but not the file the launch wrote)"
        )
    if beside:
        try:
            kept = digest_path(path).read_text().strip()
        except OSError:
            kept = None
        if kept != stamp.digest:
            return "is as launched, but the digest kept beside it is gone or changed"
    return None


def forget(conn, task_id: int) -> None:
    """A closed or merged task's files, its digest and mm's ref of its forge tip go."""
    path = config_path(task_id)
    for each in (path, digest_path(path), side_path(task_id), refs_path(task_id)):
        with contextlib.suppress(OSError):
            each.unlink()
    task = store.get_task(conn, task_id)
    worktree = task["worktree_path"] if task is not None else None
    if worktree and os.path.isdir(worktree):
        with contextlib.suppress(Exception):
            for ref in (_forge_ref(task_id), f"{_forge_ref(task_id)}-default"):
                _git(worktree, "update-ref", "-d", ref)
            _drop_space(worktree, task_id)


def _watched_tasks(conn) -> tuple[set[int], set[int]]:
    """Every task with a launch file on disk, a live worker, or a launch not yet over;
    and the live ones."""
    found: set[int] = set()
    with contextlib.suppress(OSError):
        for each in config_dir().glob("task-*.gitconfig*"):
            name = each.name.removesuffix(".sha256")
            with contextlib.suppress(ValueError):
                found.add(int(name[len("task-") : -len(".gitconfig")]))
    live: set[int] = set()
    if conn is not None:
        with contextlib.suppress(Exception):
            live = {int(row["task_id"]) for row in store.live_runners(conn)}
        with contextlib.suppress(Exception):
            from middle_manager.lifecycle import TERMINAL_STATUSES

            marks = ",".join("?" for _ in TERMINAL_STATUSES)
            rows = conn.execute(
                f"SELECT e.task_id FROM events e JOIN tasks t ON t.id = e.task_id "
                f"WHERE e.kind = ? AND t.status NOT IN ({marks}) "
                "GROUP BY e.task_id ORDER BY MIN(e.id)",
                (CONFIG_WRITTEN, *TERMINAL_STATUSES),
            ).fetchall()
            found.update(int(row["task_id"]) for row in rows)
    return found | live, live


def held_stamps(timeout: float = 2.0) -> dict[int, Stamp] | None:
    """What the running supervisor's runners hold for their tasks; None if it cannot say."""
    try:
        from middle_manager.supervisor.client import SupervisorClient

        reply = SupervisorClient().guard_stamps(timeout=timeout)
    except Exception:  # noqa: BLE001 - no supervisor, or an older one: the records are read
        return None
    if not reply.get("ok"):
        return None
    out: dict[int, Stamp] = {}
    for key, payload in (reply.get("stamps") or {}).items():
        stamp = Stamp.from_payload(payload)
        with contextlib.suppress(TypeError, ValueError):
            if stamp is not None:
                out[int(key)] = stamp
    return out


def system_rewrites(env: dict[str, str]) -> list[str]:
    """Every ``pushInsteadOf`` in the system configuration: git reads it first, so it wins."""
    try:
        proc = git_door.run(
            ["config", "--system", "--get-regexp", r"^url\..*\.pushinsteadof$"],
            cwd=None,
            env=_user_env(env),
            timeout=_GIT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        key, _, prefix = line.partition(" ")
        target = key[len("url.") : -len(".pushinsteadof")]
        out.append(f"{prefix or '(every URL)'} -> {target}")
    return out


def guard_status() -> dict:
    """Is the guard in force for workers? For `mm doctor` and `mm health`.

    Writes the configuration a launch without a task gets and reads its rule
    back, looks for the helper program, compares every task's file with what its
    launch wrote (as the supervisor's runner holds it; its recorded event and the
    digest beside the file when no supervisor holds it), and reads the system
    configuration's push rewrites.
    """
    helper = helper_path()
    helper_found = helper.is_file() and os.access(helper, os.X_OK)
    problem = None
    written = False
    try:
        path = write_config(dict(os.environ), None, None)
        written = holds_rule(path)
        if not written:
            problem = f"{path} does not hold the push rule"
    except OSError as exc:
        problem = str(exc).replace("the worker was not launched: its", "a worker's")
    conn = None
    with contextlib.suppress(Exception):
        from middle_manager.state import init_db

        conn = init_db()
    watched, live = _watched_tasks(conn)
    held = held_stamps() if live else {}
    tasks = []
    for task_id in sorted(watched):
        if held is not None and task_id in held:
            found = file_problem(task_id, held[task_id])
        else:
            stamp = recorded_stamp(conn, task_id) if conn is not None else None
            found = file_problem(task_id, stamp, beside=True)
        if found is not None:
            tasks.append({"task_id": task_id, "path": str(config_path(task_id)), "problem": found})
    system = system_rewrites(dict(os.environ))
    if written and not helper_found:
        problem = (
            f"{helper} is missing or not executable: a worker's push still fails, but "
            "git says only that the helper is missing, not what to do"
        )
    return {
        "in_force": written and not tasks,
        "config_written": written,
        "config_dir": str(config_dir()),
        "helper": str(helper),
        "helper_found": helper_found,
        "problem": problem,
        "tasks_not_in_force": tasks,
        "system_rewrites": system,
    }


def describe_guard(status: dict) -> str:
    if not status.get("config_written"):
        return (
            f"worker push guard: NOT in force — {status.get('problem')}; no worker is launched "
            "until it can be written"
        )
    tasks = status.get("tasks_not_in_force") or []
    if tasks:
        named = "; ".join(f"task-{t['task_id']}'s file {t['path']} {t['problem']}" for t in tasks)
        return (
            f"worker push guard: NOT in force for {len(tasks)} task(s) — {named}. That "
            "worker's git can push until its next launch rewrites the file; the end of its "
            "turn still reads the forge"
        )
    problems = []
    if not status.get("helper_found"):
        problems.append(status.get("problem"))
    if status.get("system_rewrites"):
        problems.append(
            "the system git configuration has its own pushInsteadOf, which git reads first "
            "and which wins for the URLs it matches: " + ", ".join(status["system_rewrites"])
        )
    if problems:
        return "worker push guard: in force, with a problem — " + "; ".join(map(str, problems))
    return (
        "worker push guard: in force — a worker's git refuses every push (its own "
        f"configuration under {status.get('config_dir')}, every task's file as its launch "
        "wrote it); a deliberate way around it is caught at the end of the turn"
    )


def check_config(conn, task_id: int, stamp: Stamp | None | object = _UNGIVEN) -> str | None:
    """At the end of a turn: is the task's file what its launch wrote? Records a change.

    ``stamp`` is what the runner kept in memory at the launch, never a record on
    disk the worker could rewrite with the file. Called without one (by hand, not
    by a runner), the launch's event and the digest beside the file are read.
    """
    problem = file_problem(task_id, stamp)
    if problem is None:
        return None
    task = store.get_task(conn, task_id)
    path = config_path(task_id)
    line = (
        f"task {task_id}'s git configuration {path} {problem} during the turn: its git may "
        "push until the next launch rewrites the file"
    )
    store.append_event(
        conn,
        kind=CONFIG_CHANGED,
        payload={"task_id": task_id, "path": str(path), "problem": problem, "summary": line},
        run_id=task["run_id"] if task is not None else None,
        task_id=task_id,
    )
    return line


# --------------------------------------------------------------------------- #
# The forge
# --------------------------------------------------------------------------- #


@dataclass
class Noticed:
    """A tip on the forge that mm did not put there, gated: of the task's branch, or
    of another ref (``ref`` set: another branch, a tag)."""

    task_id: int
    branch: str
    remote: str
    tip: str
    commits: list[dict] = field(default_factory=list)
    #: The tip is in this worktree's history: an ancestor of HEAD, or in its reflog.
    in_history: bool = False
    #: In its history and not fetched from someone else's push: the worker's own.
    by_worker: bool = False
    #: ``clean``; ``refused`` (the gate caught a file); ``unchecked`` (the gate could
    #: not read it: the check is owed, the tip is not recorded); ``owed`` (the forge
    #: could not be read before mm's push); ``route`` (the slot's configuration sends
    #: the forge remote elsewhere).
    gate: str = "clean"
    refusal: str | None = None
    todo_id: int | None = None
    line: str = ""
    #: Another ref of the forge (``refs/heads/x``, ``refs/tags/v1``), not the task's branch.
    ref: str | None = None

    @property
    def kind(self) -> str:
        if self.ref:
            return REF_MOVED
        return WORKER_PUSHED if self.by_worker else BRANCH_MOVED

    @property
    def stops_turn(self) -> bool:
        if self.ref:
            # Another ref stops a turn only when the commits are this worker's own.
            return self.gate != "clean" and self.by_worker
        return self.gate != "clean"


@dataclass
class Checked:
    """One read of the forge's refs, judged: the task's branch, and every other ref."""

    branch: Noticed | None = None
    refs: list[Noticed] = field(default_factory=list)

    def stopping(self) -> list[Noticed]:
        """What stops the turn, the task's branch first."""
        return [n for n in [self.branch, *self.refs] if n is not None and n.stops_turn]


def known_tips(conn, task_id: int) -> set[str]:
    marks = ",".join("?" for _ in _KNOWN_TIPS)
    rows = conn.execute(
        f"SELECT kind, payload FROM events WHERE task_id = ? AND kind IN ({marks})",
        (task_id, *_KNOWN_TIPS),
    ).fetchall()
    tips: set[str] = set()
    for row in rows:
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            sha = json.loads(row["payload"]).get(_KNOWN_TIPS[row["kind"]])
            if sha:
                tips.add(str(sha))
    return tips


def record_tip(conn, task, tip: str, *, by: str, remote: str | None = None) -> None:
    """mm put ``tip`` on the task's branch on the forge, as ``by``: never reported."""
    store.append_event(
        conn,
        kind=FORGE_TIP_RECORDED,
        payload={
            "task_id": task["id"],
            "branch": task["branch"],
            "remote": remote,
            "tip": tip,
            "by": by,
            "summary": f"{by} put {tip[:8]} on {task['branch']}",
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )


def intend_tip(conn, task, tip: str, *, by: str, remote: str | None = None) -> None:
    """mm is about to push ``tip`` to the task's branch: recorded first, never reported.

    A crash, or a push cut at its limit that landed all the same, then never
    leaves mm's own commit on the forge unrecorded.
    """
    store.append_event(
        conn,
        kind=FORGE_PUSH_INTENDED,
        payload={
            "task_id": task["id"],
            "branch": task["branch"],
            "remote": remote,
            "tip": tip,
            "by": by,
            "summary": f"{by} is pushing {tip[:8]} to {task['branch']}",
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )


def _owed_row(conn, task_id: int):
    """The latest ``forge_check_owed`` event no later check settled, or None."""
    row = conn.execute(
        """
        SELECT MAX(CASE WHEN kind = ? THEN id END) AS owed,
               MAX(CASE WHEN kind IN (?, ?, ?) THEN id END) AS made
        FROM events WHERE task_id = ?
        """,
        (FORGE_CHECK_OWED, FORGE_CHECK_DONE, WORKER_PUSHED, BRANCH_MOVED, task_id),
    ).fetchone()
    if not (row and row["owed"] and (row["made"] is None or row["made"] < row["owed"])):
        return None
    return conn.execute(
        "SELECT id, payload, created_at FROM events WHERE id = ?", (row["owed"],)
    ).fetchone()


def owed(conn, task_id: int) -> bool:
    """Whether the forge or its tip could not be read, and no later check read it."""
    return _owed_row(conn, task_id) is not None


def _owe(conn, task, remote: str, why: str, *, tip: str | None = None) -> str:
    line = (
        f"could not read task {task['id']}'s branch {remote}/{task['branch']} on the forge "
        f"({why}); the check is owed, and mm does not push or deliver the branch until it "
        "is made"
    )
    if why.startswith(TIME_RAN_OUT):
        line += (
            " (the next check makes it, with a budget of its own: mm's next push of the "
            f"branch, `mm deliver {task['id']}`, or the end of its next turn)"
        )
    store.append_event(
        conn,
        kind=FORGE_CHECK_OWED,
        payload={
            "task_id": task["id"],
            "branch": task["branch"],
            "remote": remote,
            "tip": tip,
            "summary": line,
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )
    return line


def owed_checks(conn) -> list[dict]:
    """Every task whose forge check is owed, for `mm status`, `mm health` and the heartbeat.

    The unread refs of a forge (:func:`unread_refs`) are listed too: they hold
    nothing, but stay in view until a check reads them.
    """
    rows = conn.execute(
        "SELECT DISTINCT task_id FROM events WHERE kind = ? AND task_id IS NOT NULL "
        "ORDER BY task_id",
        (FORGE_CHECK_OWED,),
    ).fetchall()
    out = []
    for row in rows:
        task_id = int(row["task_id"])
        held = _owed_row(conn, task_id)
        if held is None:
            continue
        try:
            payload = json.loads(held["payload"])
        except (TypeError, ValueError):
            payload = {}
        out.append(
            {
                "task_id": task_id,
                "event_id": held["id"],
                "since": held["created_at"],
                "summary": payload.get("summary") or "",
            }
        )
    out.extend(unread_refs(conn))
    out.extend(unexamined_refs(conn))
    return out


def unread_refs(conn) -> list[dict]:
    """Every ref of a forge no check could read and none has settled since (a repository fact).

    It holds no task's push or delivery; `mm status`, `mm health` and the
    heartbeat name it beside the owed checks until a check reads it or the ref is
    gone from the forge.
    """
    rows = conn.execute(
        "SELECT id, kind, task_id, payload, created_at FROM events WHERE kind IN (?, ?) "
        "ORDER BY id",
        (REF_UNREAD, REF_UNREAD_SETTLED),
    ).fetchall()
    held: dict[tuple, dict] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        key = (payload.get("repo_id"), payload.get("ref"))
        if row["kind"] == REF_UNREAD_SETTLED:
            held.pop(key, None)
            continue
        held[key] = {
            "task_id": int(row["task_id"]),
            "event_id": row["id"],
            "since": row["created_at"],
            "summary": payload.get("summary") or "",
            "kind": "ref_unread",
        }
    return list(held.values())


def describe_owed(entry: dict) -> str:
    summary = entry["summary"].rstrip(". ")
    heading = {
        "ref_unread": "forge ref unread",
        "refs_unexamined": "forge refs unexamined",
    }.get(entry.get("kind"), "forge check owed")
    return f"{heading}: {summary} (since {entry['since']})"


def route_changed(conn, task, problem: str) -> str:
    """Record (once until seen) that the slot no longer reaches the recorded forge."""
    line = (
        f"task {task['id']}: {problem}; mm reads and pushes nothing through it until a "
        "person puts it back"
    )
    last = conn.execute(
        "SELECT id, payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (task["id"], FORGE_ROUTE_CHANGED),
    ).fetchone()
    said = None
    if last is not None:
        with contextlib.suppress(TypeError, ValueError):
            said = json.loads(last["payload"]).get("problem")
    unseen_ids = {e["event_id"] for e in unseen(conn)}
    if last is None or said != problem or last["id"] not in unseen_ids:
        store.append_event(
            conn,
            kind=FORGE_ROUTE_CHANGED,
            payload={"task_id": task["id"], "problem": problem, "summary": line},
            run_id=task["run_id"],
            task_id=task["id"],
        )
    return line


def remote_for(conn, task) -> tuple[str | None, str | None]:
    """The forge remote for the task's branch, or None and why mm will not use it.

    A refusal is recorded (:data:`FORGE_ROUTE_CHANGED`, once until seen).
    """
    from middle_manager import repos, stacks

    try:
        return stacks.push_remote(conn, task), None
    except repos.RepoError as exc:
        return None, route_changed(conn, task, str(exc))


def _settle(conn, task, tip: str) -> None:
    store.append_event(
        conn,
        kind=FORGE_CHECK_DONE,
        payload={
            "task_id": task["id"],
            "tip": tip or None,
            "summary": f"the owed check of {task['branch']} on the forge is made: nothing new",
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )


def _git(worktree: str, *args: str) -> subprocess.CompletedProcess | None:
    # A ref name or reflog message need not be UTF-8 (git holds bytes): one that
    # is not reads with a replacement character, and never makes the check raise.
    # A read never fetches a missing object on its own (:data:`_NO_LAZY`); only a
    # fetch reaches the forge. Inside a check's budget the limit is what is left.
    reads = {} if args[:1] == ("fetch",) else _NO_LAZY
    try:
        return git_door.run(
            [*args],
            cwd=worktree,
            timeout=time_budget.limit(_GIT_SECONDS),
            # Never through the slot's graft file (see :data:`_STORE_ONLY`).
            env={**git_door.without_git_env(os.environ), "GIT_GRAFT_FILE": _NO_FILE, **reads},
            keep_git_env=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return None


def _forge_ref(task_id: int) -> str:
    return f"refs/mm/forge/task-{task_id}"


def _present(worktree: str, sha: str) -> bool:
    proc = _git(worktree, "cat-file", "-e", f"{sha}^{{commit}}")
    return proc is not None and proc.returncode == 0


def _fetch(
    worktree: str, remote: str, branch: str, task_id: int, *, default: str | None = None
) -> str | None:
    """Fetch the forge's tip of ``branch``; what landed in mm's ref, or None.

    The ref is only where the fetch lands: what the forge holds is the tip
    ``ls-remote`` read, and the caller uses that (a hook in the slot's repository
    can move this ref). ``default`` names the default branch to bring in by the
    same fetch, for the commits an event names to be counted from it.
    """
    ref = _forge_ref(task_id)
    also = [f"+refs/heads/{default}:{ref}-default"] if default and default != branch else []
    proc = _git(
        worktree,
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-write-fetch-head",
        remote,
        f"+refs/heads/{branch}:{ref}",
        *also,
    )
    if proc is None or proc.returncode != 0:
        return None
    sha = _git(worktree, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return sha.stdout.strip() if sha is not None and sha.returncode == 0 else None


def forge_head(conn, task) -> str | None:
    """The forge's tip of the task's branch, present in the worktree; None if unreadable."""
    from middle_manager import turn_end

    worktree, branch = task["worktree_path"], task["branch"]
    remote, _refused = remote_for(conn, task)
    if remote is None:
        return None
    tip = turn_end._remote_tip(worktree, remote, branch)
    if not tip:
        return None
    if not _present(worktree, tip):
        _fetch(worktree, remote, branch, int(task["id"]))
    return tip if _present(worktree, tip) else None


def _from_this_worktree(worktree: str, tip: str) -> bool:
    """Whether ``tip`` is in this worktree's history: an ancestor of HEAD, or in its reflog."""
    if not _present(worktree, tip):
        return False
    ancestor = _git(worktree, "merge-base", "--is-ancestor", tip, "HEAD")
    if ancestor is not None and ancestor.returncode == 0:
        return True
    walked = _git(worktree, "reflog", "show", "--format=%H", "HEAD")
    return walked is not None and walked.returncode == 0 and tip in walked.stdout.split()


#: Reflog entries of HEAD that made a commit in this worktree (a fast-forward,
#: a reset or a checkout only moved onto one).
_MADE = ("commit", "cherry-pick", "revert", "am")


def _made_here(worktree: str) -> set[str]:
    walked = _git(worktree, "reflog", "show", "--format=%H %gs", "HEAD")
    if walked is None or walked.returncode != 0:
        return set()
    made = set()
    for line in walked.stdout.splitlines():
        sha, _, said = line.partition(" ")
        if said.endswith("fast-forward"):
            continue  # moved onto a commit made elsewhere (`cherry-pick --ff`, a merge)
        if (
            said.startswith(_MADE)
            or (
                said.startswith("rebase (")
                and not said.startswith(("rebase (start)", "rebase (finish)"))
            )
            or (said.startswith("merge ") and "Merge made" in said)
        ):
            made.add(sha)
    return made


def _fetched(worktree: str, tip: str) -> bool:
    """Whether the worktree's last fetch brought ``tip`` (FETCH_HEAD holds it)."""
    where = _git(worktree, "rev-parse", "--git-path", "FETCH_HEAD")
    if where is None or where.returncode != 0:
        return False
    path = Path(worktree, where.stdout.strip())
    try:
        heads = [line.split("\t", 1)[0] for line in path.read_text(errors="replace").splitlines()]
    except OSError:
        return False
    for sha in heads:
        if len(sha) >= 40:
            proc = _git(worktree, "merge-base", "--is-ancestor", tip, sha)
            if proc is not None and proc.returncode == 0:
                return True
    return False


def _commits(
    worktree: str, tip: str, known: set[str], default_tip: str | None
) -> tuple[list[dict], bool]:
    """The commits ``tip`` has that no known tip and the forge's default branch have.

    ``default_tip`` is the default branch as the forge holds it (``ls-remote``),
    never the local tracking ref, which a worker can move onto its own tip to
    shrink the count. The second value is False when there are none to name and
    the tip itself is named instead (a push of a commit the default branch
    already holds).
    """
    exclude = [sha for sha in sorted(known) if _present(worktree, sha)]
    if default_tip and _present(worktree, default_tip):
        exclude.append(default_tip)
    proc = _git(
        worktree,
        "log",
        f"--max-count={_COMMITS_NAMED}",
        "--format=%H %s",
        tip,
        *(["--not", *exclude] if exclude else []),
    )
    if proc is None or proc.returncode != 0:
        return [{"sha": tip, "subject": ""}], False
    out = []
    for line in proc.stdout.splitlines():
        sha, _, subject = line.partition(" ")
        if sha:
            out.append({"sha": sha, "subject": subject})
    return (out, True) if out else ([{"sha": tip, "subject": ""}], False)


# --------------------------------------------------------------------------- #
# Every ref of the forge: one read at launch, one at the end of the turn
# --------------------------------------------------------------------------- #

#: Ref prefixes a forge makes itself and refuses a push to, by the forge's host.
#: Only there are they left unjudged; on any other forge (a plain git server, a
#: bare repository over ssh) a push lands there, and they are refs like any other.
_RESERVED = {
    "github.com": ("refs/pull/",),
    "gitlab.com": ("refs/merge-requests/",),
}

#: A check judges the refs it gates in batches of distinct tips, batch after batch
#: until they or its time budget run out: this many in the first. Each batch is read,
#: what it lacks fetched (one fetch by name, one name per tip), and read again, so
#: one fetch never takes more than a batch, and a batch the budget cuts loses only
#: its own refs to the next check.
FETCH_CAP = 100

#: A batch that took under a quarter of what was left of the budget is followed by
#: one twice its size, up to this many tips: on a forge where each connection costs
#: more than the reads it brings, fewer and larger fetches.
BATCH_MAX = 400

#: An event names at most this many refs (and says how many there are).
_NAMES_KEPT = 100

#: The launch read's own limit: a forge that hangs must not hold a dispatch for the
#: five minutes a fetch gets. The launch goes on with the last read kept.
LAUNCH_READ_SECONDS = 30

#: Lazy fetching off for a read (git(1), ``GIT_NO_LAZY_FETCH``, honoured from git
#: 2.45.0): in a partial clone a read of a missing object would otherwise fetch it
#: from the forge alone, one round trip per object. A read that lacks an object
#: says so instead, and the check fetches what it lacks in one request.
_NO_LAZY = {"GIT_NO_LAZY_FETCH": "1"}

#: Why a ref or a check was left for the next check when the budget was spent.
TIME_RAN_OUT = "time ran out"


def budget_for(conn, task) -> time_budget.Budget:
    """A fresh budget for one forge check of ``task``'s repository (``mm repo set
    --forge-check-seconds``; :data:`repos.DEFAULT_FORGE_CHECK_SECONDS` when unset)."""
    from middle_manager import repos

    row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    return time_budget.Budget(repos.forge_check_budget(row))


def _ran_out(budget: time_budget.Budget, before: str) -> str:
    return f"{TIME_RAN_OUT}: the check's {budget.seconds:g} s budget was spent before {before}"


#: Reads of what the slot's object store holds: never a fetch from a partial
#: clone's promisor (only :func:`_fetch_for_gate` fetches), and never a
#: replacement object the slot's own refs could put in front of a commit.
#: Every walk or read of history runs with the slot's own history overrides off:
#: no graft file and no shallow file (a path that cannot exist), so the slot cannot
#: change the parents git reports. A range that reaches a real shallow boundary
#: fails to list and is deepened (:func:`_fetch_for_gate`).
_NO_FILE = os.path.join(os.devnull, "mm-none")
_STORE_ONLY = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_GRAFT_FILE": _NO_FILE,
    "GIT_SHALLOW_FILE": _NO_FILE,
}

#: A gated ref's range is kept, for blame, up to this many commits.
_RANGE_KEPT = 1000


def _host(url: str | None) -> str:
    import re

    match = re.match(r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/]+@)?([^/:]+)", (url or "").strip())
    return match.group(1).lower() if match else ""


def reserved_prefixes(forge_url: str | None) -> tuple[str, ...]:
    """The ref prefixes the forge at ``forge_url`` makes itself; () for any other forge."""
    return _RESERVED.get(_host(forge_url), ())


def forge_refs(
    worktree: str, remote: str, *, timeout: float | None = None
) -> dict[str, str] | None:
    """Every ref the forge has, in one ``ls-remote``: ``{ref: object}``; None if unreadable.

    An annotated tag's commit is under ``<ref>^{}``, as ``ls-remote`` prints it. Ref
    names are bytes to git: one that is not UTF-8 is kept as it came (surrogate
    escapes), and never makes the read raise.
    """
    from middle_manager import stacks

    try:
        proc = git_door.run(
            ["ls-remote", remote],
            cwd=worktree,
            timeout=time_budget.limit(timeout or stacks.GIT_TIMEOUT_SECONDS),
            errors="surrogateescape",
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    refs: dict[str, str] = {}
    for line in proc.stdout.split("\n"):
        sha, _, ref = line.partition("\t")
        if sha and ref:
            refs[ref] = sha
    return refs


@dataclass
class RefsRead:
    """One read of the forge's refs, as the baseline of the next compare.

    ``refs`` is ``{ref: object}`` (an annotated tag's commit under ``<ref>^{}``).
    A ref in ``unjudged`` moved between turns to commits the slot did not hold: its
    value is current, but nothing read it, so its commits never count as "held by
    the forge". A ref in ``pending`` is owed a read from a turn (the gate could not
    read it, or it was not fetched): its value is the last one read, absent when it
    was new, and every check reads it again and may fetch it.
    """

    refs: dict[str, str]
    unjudged: set[str] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    #: Refs as a task's first read found them, never judged since: not "held".
    first: set[str] = field(default_factory=set)
    #: The read a turn's launch kept, whose end was never compared (the end read
    #: failed, or its supervisor died): the next compare is that turn's own.
    turn: bool = False

    @classmethod
    def first_read(cls, refs: dict[str, str]) -> RefsRead:
        return cls(dict(refs), first={ref.removesuffix("^{}") for ref in refs})

    def judged_tips(self, skip: tuple[str, ...], own: str | None) -> list[str]:
        """The commits of every ref this read holds as judged by a check.

        A ref as a task's first read found it is not among them (:attr:`first`):
        what a range leaves out is only what mm pushed and what the gate has read.
        """
        return [
            _peeled(self.refs, ref)
            for ref in self.refs
            if ref != "HEAD"
            and not ref.endswith("^{}")
            and ref != own
            and ref not in self.unjudged
            and ref not in self.first
            and not ref.startswith(skip)
        ]


def refs_path(task_id: int) -> Path:
    """Where the last read of the forge's refs for a task is kept."""
    return config_dir().parent / "forge-refs" / f"task-{task_id}.refs"


def _serialize(read: RefsRead) -> bytes:
    # A ref name holds no control character, so a tab separates a third field.
    lines = []
    for ref, sha in sorted(read.refs.items()):
        base = ref.removesuffix("^{}")
        flag = (
            "\tunjudged"
            if base in read.unjudged
            else "\tpending"
            if base in read.pending
            else "\tfirst"
            if base in read.first
            else ""
        )
        lines.append(f"{sha}\t{ref}{flag}\n")
    lines += [f"-\t{ref}\tpending\n" for ref in sorted(read.pending - set(read.refs))]
    return "".join(lines).encode("utf-8", "surrogateescape")


def _parse(data: bytes) -> RefsRead:
    read = RefsRead({})
    for line in data.decode("utf-8", "surrogateescape").split("\n"):
        sha, _, rest = line.partition("\t")
        ref, _, flag = rest.partition("\t")
        if not sha or not ref:
            continue
        if sha != "-":
            read.refs[ref] = sha
        if flag == "unjudged":
            read.unjudged.add(ref.removesuffix("^{}"))
        elif flag == "pending":
            read.pending.add(ref.removesuffix("^{}"))
        elif flag == "first":
            read.first.add(ref.removesuffix("^{}"))
    return read


def keep_refs(conn, task, read: RefsRead, *, at: str) -> None:
    """Keep this read as the next one's baseline: the file, and its digest in an event.

    The file is read only when no runner holds the launch's read (a check made
    later, a launch whose read failed, a turn whose supervisor died), and then only
    if it is what mm wrote.
    """
    data = _serialize(read)
    path = refs_path(int(task["id"]))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace(path, data)
    except OSError:
        return
    store.append_event(
        conn,
        kind=REFS_READ,
        payload={
            "task_id": task["id"],
            "digest": _digest(data),
            "count": len(read.refs),
            "at": at,
            "summary": f"read the forge's {len(read.refs)} ref(s) for task {task['id']} ({at})",
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )


def _kept(conn, task_id: int) -> tuple[RefsRead | None, str | None]:
    """``(the last read mm kept, None)``; ``(None, "gone" or "altered")`` when mm kept one
    and the file is not what it wrote; ``(None, None)`` when mm never kept one."""
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (task_id, REFS_READ),
    ).fetchone()
    if row is None:
        return None, None
    try:
        payload = json.loads(row["payload"])
        digest, at = payload.get("digest"), payload.get("at")
    except (TypeError, ValueError, AttributeError):
        digest, at = None, None
    try:
        data = refs_path(task_id).read_bytes()
    except FileNotFoundError:
        return None, "gone"
    except OSError:
        return None, "unreadable"
    if not digest or _digest(data) != digest:
        return None, "altered"
    read = _parse(data)
    read.turn = at == "launch"
    return read, None


def kept_refs(conn, task_id: int) -> RefsRead | None:
    """The last read mm kept for the task, when the file is exactly what it wrote."""
    return _kept(conn, task_id)[0]


def read_at_launch(
    conn, task_id: int, *, budget: time_budget.Budget | None = None
) -> tuple[RefsRead | None, list[Noticed]]:
    """Every ref of the forge, read as a worker launches: ``(the end's baseline, found)``.

    The read is compared with the last one mm kept (the end of the task's last
    turn), so a ref moved between turns is judged too, from what the slot holds
    (nothing is fetched for it), and kept. The runner holds the first value for the
    turn, and the end of the turn compares with it: this read, or, when it fails
    (it has :data:`LAUNCH_READ_SECONDS`), the last read kept (read now, before the
    worker can touch the file). A kept read that is gone or altered is said once
    (:data:`REFS_UNCOMPARED`), never taken silently as a first launch. ``found`` is
    what this read reported or left unread.

    The read and its compare share one time budget (``budget``, by default the
    repository's, :func:`budget_for`), as the end of a turn's check does: refs it
    does not reach are left for the next check (:data:`TIME_RAN_OUT`).
    """
    task = store.get_task(conn, task_id)
    if task is None or not task["worktree_path"] or not os.path.isdir(task["worktree_path"]):
        return None, []
    if budget is None:
        budget = budget_for(conn, task)
    with budget.running():
        return _read_at_launch(conn, task, budget)


def _read_at_launch(
    conn, task, budget: time_budget.Budget
) -> tuple[RefsRead | None, list[Noticed]]:
    task_id = int(task["id"])
    kept, lost = _kept(conn, task_id)
    remote, _refused = remote_for(conn, task)
    if remote is None:
        return kept, []
    refs = forge_refs(task["worktree_path"], remote, timeout=LAUNCH_READ_SECONDS)
    if refs is None:
        return kept, []
    if kept is None:
        if lost:
            _uncompared(conn, task, lost)
        read = RefsRead.first_read(refs)
        keep_refs(conn, task, read, at="launch")
        return read, []
    # A kept launch read whose turn was never compared is compared now, as that turn.
    return _compare_and_keep(
        conn, task, remote, refs, kept, at="launch", during_turn=kept.turn, budget=budget
    )


def _compare_and_keep(
    conn,
    task,
    remote: str,
    refs: dict[str, str],
    baseline: RefsRead,
    *,
    at: str,
    during_turn: bool,
    budget: time_budget.Budget,
) -> tuple[RefsRead, list[Noticed]]:
    """Judge every other ref against ``baseline`` and keep this read: ``(kept, found)``.

    A ref left pending is kept as the baseline had it, so the next read judges it
    again.

    A repository set to ``--forge-refs own`` judges only the task's branch and its
    default branch (:func:`_in_scope`). Every other ref is still kept, at the value
    this read found, the way a first read keeps it: never judged, so its commits
    are not held as read, and a switch back to ``all`` compares from this read,
    not from the last time the ref was judged.
    """
    judged_refs, outside = _in_scope(conn, task, refs)
    with _repo_lock(conn, task):
        judged = _judge_refs(
            conn,
            task,
            remote,
            judged_refs,
            baseline,
            during_turn=during_turn,
            budget=budget,
            outside=outside,
        )
    keep = RefsRead(dict(refs), unjudged=set(judged.unjudged), pending=set(judged.pending))
    # A ref still as a first read found it, and not judged since, stays unheld.
    keep.first = {
        ref
        for ref in baseline.first
        if ref not in judged.read
        and all(baseline.refs.get(k) == refs.get(k) for k in (ref, f"{ref}^{{}}"))
    } | outside
    for ref in judged.pending:
        for key in (ref, f"{ref}^{{}}"):
            keep.refs.pop(key, None)
            if key in baseline.refs:
                keep.refs[key] = baseline.refs[key]
    keep_refs(conn, task, keep, at=at)
    return keep, judged.found


#: Why a check no longer reads a ref of a repository set to ``--forge-refs own``.
_OUT_OF_SCOPE = (
    "the repository's check reads only the task's branch and the default branch "
    "(`mm repo set --forge-refs own`)"
)


def _in_scope(conn, task, refs: dict[str, str]) -> tuple[dict[str, str], set[str]]:
    """``(the refs a check of the task judges, the names it leaves out)``.

    ``--forge-refs all`` (the default): every ref, none left out. ``own``: the
    task's branch and the repository's default branch, with their peeled keys.
    """
    from middle_manager import repos

    row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    if repos.forge_refs_of(row) != "own":
        return refs, set()
    names = {f"refs/heads/{repos.recorded_default_branch(conn, task['repo_id'])}"}
    if task["branch"]:
        names.add(f"refs/heads/{task['branch']}")
    kept = {ref: sha for ref, sha in refs.items() if ref.removesuffix("^{}") in names}
    outside = {ref.removesuffix("^{}") for ref in refs if ref != "HEAD"} - names
    return kept, outside


def _peeled(refs: dict[str, str], ref: str) -> str:
    return refs.get(f"{ref}^{{}}", refs[ref])


def _git_store(
    worktree: str, args: list[str], *, input: str | None = None
) -> subprocess.CompletedProcess | None:
    """A read of the slot's object store that never fetches (:data:`_STORE_ONLY`)."""
    try:
        return git_door.run(
            args,
            cwd=worktree,
            input=input,
            timeout=time_budget.limit(_GIT_SECONDS),
            env={**git_door.without_git_env(os.environ), **_STORE_ONLY},
            keep_git_env=True,
            errors="replace",
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


def _types_of(worktree: str, shas) -> dict[str, str]:
    """``{sha: type}`` for those of ``shas`` the slot's object store holds: one ``cat-file``.

    A presence check never fetches: in a partial clone a missing commit would
    otherwise be fetched from the forge for each one asked about.
    """
    wanted = list(dict.fromkeys(s for s in shas if s))
    if not wanted:
        return {}
    proc = _git_store(
        worktree,
        ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input="".join(f"{sha}\n" for sha in wanted),
    )
    if proc is None or proc.returncode != 0:
        return {}
    found = {}
    for line in proc.stdout.splitlines():
        sha, _, kind = line.partition(" ")
        if kind.strip() in ("commit", "tree", "blob", "tag"):
            found[sha] = kind.strip()
    return found


def _present_of(worktree: str, shas) -> set[str]:
    """Which of ``shas`` are commits in the slot's object store (never fetched)."""
    return {sha for sha, kind in _types_of(worktree, shas).items() if kind == "commit"}


#: The events whose commit mm itself put on a branch of the forge, for any task.
_MM_PUSHED = {
    "pushed_by_manager": "head_sha",
    "delivered": "head_sha",
    FORGE_PUSH_INTENDED: "tip",
    FORGE_TIP_RECORDED: "tip",
    "worktree_cascaded": "to",
    "pr_branch_updated": "to",
}


def _repo_tasks(conn, repo_id) -> list:
    return conn.execute("SELECT id, branch FROM tasks WHERE repo_id = ?", (repo_id,)).fetchall()


def _mm_pushed(conn, task_ids: list[int]) -> set[str]:
    if not task_ids:
        return set()
    kinds = ",".join("?" for _ in _MM_PUSHED)
    ids = ",".join("?" for _ in task_ids)
    rows = conn.execute(
        f"SELECT kind, payload FROM events WHERE kind IN ({kinds}) AND task_id IN ({ids})",
        (*_MM_PUSHED, *task_ids),
    ).fetchall()
    out: set[str] = set()
    for row in rows:
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            sha = json.loads(row["payload"]).get(_MM_PUSHED[row["kind"]])
            if sha:
                out.add(str(sha))
    return out


@dataclass
class _Facts:
    """What the repository's checks already recorded, for any of its tasks."""

    #: Every tip a check read and gated (clean or not): never gated again.
    gated: set[str] = field(default_factory=set)
    #: The refused facts of other refs, by tip: ``(event id, payload)``.
    refused: dict[str, list[tuple[int, dict]]] = field(default_factory=dict)
    #: Every refused content said for the repository, ``(path, blob)``: its to-do.
    said: dict[tuple[str, str], int | None] = field(default_factory=dict)
    #: The unread refs no later check settled, by ref: ``(event id, payload)``.
    unread: dict[str, tuple[int, dict]] = field(default_factory=dict)


_FACT_KINDS = (REFS_GATED, REF_MOVED, BRANCH_MOVED, WORKER_PUSHED, REF_UNREAD, REF_UNREAD_SETTLED)


def _facts(conn, task_ids: list[int]) -> _Facts:
    facts = _Facts()
    if not task_ids:
        return facts
    kinds = ",".join("?" for _ in _FACT_KINDS)
    ids = ",".join("?" for _ in task_ids)
    rows = conn.execute(
        f"SELECT id, kind, payload FROM events WHERE kind IN ({kinds}) AND task_id IN ({ids}) "
        "ORDER BY id",
        (*_FACT_KINDS, *task_ids),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        kind = row["kind"]
        if kind == REFS_GATED:
            facts.gated.update(str(g.get("tip")) for g in payload.get("gated") or [] if g)
        elif kind == REF_MOVED:
            if payload.get("gate") in ("clean", "refused"):
                facts.gated.add(str(payload.get("tip")))
            if payload.get("gate") == "refused":
                facts.refused.setdefault(str(payload.get("tip")), []).append((row["id"], payload))
        elif kind == REF_UNREAD:
            facts.unread[str(payload.get("ref"))] = (row["id"], payload)
        elif kind == REF_UNREAD_SETTLED:
            facts.unread.pop(str(payload.get("ref")), None)
        if kind in (REF_MOVED, BRANCH_MOVED, WORKER_PUSHED) and payload.get("gate") == "refused":
            for item in payload.get("refused_items") or []:
                with contextlib.suppress(AttributeError, KeyError, TypeError):
                    facts.said.setdefault((item["path"], item["blob"]), payload.get("todo_id"))
    return facts


def _new_commits(worktree: str, tip: str, exclude: set[str]) -> list[str] | None:
    """The commits ``tip`` has that none of ``exclude`` has; None if git cannot say."""
    feed = f"{tip}\n" + "".join(f"^{sha}\n" for sha in sorted(exclude))
    proc = _git_store(worktree, ["rev-list", "--stdin"], input=feed)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.split()


def _missing_below(worktree: str, tip: str, exclude: set[str]) -> list[str]:
    """The objects ``tip`` reaches past ``exclude`` that the store lacks (the gate must read)."""
    feed = f"{tip}\n" + "".join(f"^{sha}\n" for sha in sorted(exclude))
    proc = _git_store(worktree, ["rev-list", "--objects", "--missing=print", "--stdin"], input=feed)
    if proc is None:
        return []
    return [line[1:].split()[0] for line in proc.stdout.splitlines() if line.startswith("?")]


def _repo_overrides(conn, task_ids: list[int]) -> set:
    """Every file a person let through on any task of the repository, by content."""
    from middle_manager import file_gate

    allowed: set = set()
    for task_id in task_ids:
        row = store.get_task(conn, task_id)
        if row is not None:
            with contextlib.suppress(Exception):
                allowed |= file_gate.recorded_overrides(conn, row)
    return allowed


@dataclass
class _Read:
    """A ref the gate read in full: what it found."""

    kind: str
    new: list[str]
    #: ``{Added: why}``, after the overrides people recorded.
    refused: dict


@dataclass
class _Lacking:
    """A ref the gate could not read from the store: what a fetch would bring."""

    why: str
    tip_absent: bool = False
    missing: list[str] = field(default_factory=list)
    shallow: bool = False


def _read_ref(worktree: str, tip: str, kind: str | None, ref: str, held, tracked, rules, allowed):
    """Gate what ``tip`` adds over ``held``, from the slot's store alone: _Read or _Lacking.

    A commit's range is every commit it has that ``held`` lacks; a tree or a blob a
    ref points at is gated as that object (a blob under the ref's name). Clean
    means every content was read: anything the store lacks is :class:`_Lacking`.
    """
    from middle_manager import file_gate, repos

    if kind is None:
        return _Lacking("its object is not in the slot's object store", tip_absent=True)
    try:
        if kind == "commit":
            new = _new_commits(worktree, tip, held)
            if new is None:
                if repos.shallow_roots(worktree):
                    # Read with the shallow file off, a range that reaches the clone's
                    # real boundary cannot be listed: deepen it.
                    return _Lacking("its commits reach the shallow clone's boundary", shallow=True)
                return _Lacking(
                    "git could not list its commits", missing=_missing_below(worktree, tip, held)
                )
            if not new:
                return _Read(kind, [], {})
            added = file_gate.added_by(worktree, new, tracked=tracked, env=_STORE_ONLY)
        elif kind == "tree":
            new = []
            added = file_gate.added_in_tree(worktree, tip, tracked=tracked, env=_STORE_ONLY)
        elif kind == "blob":
            new = []
            added = [file_gate.Added(path=ref, blob=tip)]
        else:
            return _Lacking(f"it points at a {kind}, which mm does not read")
        caught = file_gate.check_added(added, worktree, rules, env=_STORE_ONLY)
    except file_gate.Unread as exc:
        return _Lacking(str(exc), missing=list(exc.missing))
    except file_gate.GateError as exc:
        return _Lacking(str(exc), missing=_missing_below(worktree, tip, held))
    refused = {item: why for item, why in caught.items() if item not in allowed}
    return _Read(kind, new, refused)


# --------------------------------------------------------------------------- #
# Many tips read at once: a fixed number of git processes per batch
# --------------------------------------------------------------------------- #

#: One ``cat-file --batch`` call of a batched read asks for at most this many bytes
#: of contents (each one it reads is under :data:`file_gate.CONTENT_SCAN_BYTES`): a
#: bound on what one answer holds in memory. The pipe needs none: every request is
#: written through the door's ``input=``, which reads git's answer as it writes.
_CONTENTS_PER_CALL = 32 * 1024 * 1024

#: Why each tip of a batched read is left unread when git's answers did not match
#: the requests by id and by count.
_UNMATCHED = "git's answers to the batched read did not match what was asked, so none was read"

#: Why a tip is left unread when the batched read was cut before git answered for it.
_UNANSWERED = "the batched read was cut before git answered for it"

_OID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class _Unmatched(Exception):
    """git's answer to a batched read is not one answer per request, under its id."""


@dataclass
class _Answer:
    """What one batched read of the store gave back, and how it ended."""

    out: bytes
    #: ``done`` (git answered and exited 0), ``cut`` (stopped at its limit, or never
    #: started: ``out`` is what it wrote before), or ``failed`` (git refused the read).
    how: str


def _store_batch(worktree: str, args: list[str], feed: str) -> _Answer:
    """A read of the slot's object store (:data:`_STORE_ONLY`) fed ``feed``, through the door.

    The door hands ``feed`` to ``communicate``, which reads git's answer while it
    writes the requests: neither side waits on a full pipe, however long either is.
    """
    try:
        proc = git_door.run(
            args,
            cwd=worktree,
            input=feed.encode("utf-8", "surrogateescape"),
            timeout=time_budget.limit(_GIT_SECONDS),
            env={**git_door.without_git_env(os.environ), **_STORE_ONLY},
            keep_git_env=True,
            text=False,
        )
    except subprocess.TimeoutExpired as exc:
        return _Answer(exc.output or b"", "cut")
    except OSError:
        return _Answer(b"", "failed")
    if proc.returncode == git_door.CUT_EXIT:
        return _Answer(b"", "cut")  # stopped by the supervisor's stop: nothing kept
    return _Answer(proc.stdout or b"", "done" if proc.returncode == 0 else "failed")


def _oid(token: bytes) -> str:
    if not _OID.fullmatch(token):
        raise _Unmatched(token[:80])
    return token.decode()


def _graph(out: bytes) -> dict[str, tuple[int, list[str]]]:
    """``{commit: (commit time, parents)}`` from a whole ``rev-list --timestamp --parents``."""
    lines = out.split(b"\n")
    if lines.pop() != b"":
        raise _Unmatched("rev-list's last line is not whole")
    graph: dict[str, tuple[int, list[str]]] = {}
    for line in lines:
        fields = line.split(b" ")
        if len(fields) < 2 or not fields[0].isdigit():
            raise _Unmatched(line[:80])
        sha = _oid(fields[1])
        if sha in graph:
            raise _Unmatched(line[:80])
        graph[sha] = (int(fields[0]), [_oid(p) for p in fields[2:]])
    return graph


def _range_in(tip: str, graph: dict[str, tuple[int, list[str]]]) -> list[str]:
    """The commits ``tip`` has over the held tips, from ``graph``, in ``rev-list``'s order.

    ``graph`` holds every commit any tip of the batch has that no held tip has, so
    a commit is in ``tip``'s range exactly when it is reached from ``tip`` through
    commits of ``graph``: an ancestor reached only through a held commit is held
    too. Listed as git's own walk lists them: newest commit time first, a tie in
    the order the walk met them, each parent met in its commit's order.
    """
    if tip not in graph:
        return []  # a held tip has it: nothing new
    seen, order, met = {tip}, [], 0
    queue = [(-graph[tip][0], met, tip)]
    while queue:
        _when, _met, sha = heapq.heappop(queue)
        order.append(sha)
        for parent in graph[sha][1]:
            if parent in graph and parent not in seen:
                seen.add(parent)
                met += 1
                heapq.heappush(queue, (-graph[parent][0], met, parent))
    return order


def _added_per_commit(out: bytes, asked: list[str], *, cut: bool) -> dict[str, list]:
    """``{commit: what it adds}`` from ``diff-tree --stdin --always -z``, by each commit's id.

    Each answer is its commit's id, then its records: it must be the next commit
    asked for. A whole read answers every commit asked, and nothing else; a cut one
    keeps each answer the next one's id closes, so a half-written last answer is
    not taken.
    """
    from middle_manager import file_gate

    tokens = out.split(b"\0")
    last = tokens.pop()  # after the last NUL: empty in a whole answer
    if last and not cut:
        raise _Unmatched("diff-tree's last record is not whole")
    found: dict[str, list] = {}
    at = 0
    for want in asked:
        if at >= len(tokens):
            break
        if tokens[at] != want.encode():
            raise _Unmatched(tokens[at][:80])
        start = at = at + 1
        while at < len(tokens) and tokens[at].startswith(b":"):
            at += 2
        if at > len(tokens) or (cut and at == len(tokens)):
            break  # a record without its path, or a last answer nothing closed
        records = b"".join(token + b"\0" for token in tokens[start:at])
        try:
            found[want] = list(file_gate._raw_records(records))
        except file_gate.GateError as exc:
            raise _Unmatched(str(exc)) from exc
    if not cut and (len(found) != len(asked) or at != len(tokens)):
        raise _Unmatched(f"diff-tree answered {len(found)} of {len(asked)} commits")
    return found


def _sizes_by_id(out: bytes, asked: list[str], *, cut: bool) -> tuple[dict[str, int], set[str]]:
    """``({blob: size} of those the store holds, the blobs answered)`` from ``--batch-check``.

    One line per request, in order, each starting with the id asked for; a line
    that gives no size says the store lacks it (as :func:`file_gate._batch` reads).
    """
    lines = out.split(b"\n")
    tail = lines.pop()
    if (tail and not cut) or len(lines) > len(asked) or (not cut and len(lines) != len(asked)):
        raise _Unmatched(f"cat-file answered {len(lines)} of {len(asked)} blobs")
    sizes: dict[str, int] = {}
    for want, line in zip(asked, lines, strict=False):
        fields = line.split(b" ")
        if fields[0] != want.encode():
            raise _Unmatched(line[:80])
        if len(fields) == 3 and fields[2].isdigit():
            sizes[want] = int(fields[2])
    return sizes, set(asked[: len(lines)])


def _contents_by_id(out: bytes, asked: list[str], *, cut: bool) -> tuple[dict[str, bytes], set]:
    """``({blob: bytes} of those the store holds, the blobs answered)`` from ``--batch``.

    Each answer is a header naming the id asked for, then its bytes and a newline;
    in a cut read, one whose bytes did not all arrive is not answered.
    """
    data: dict[str, bytes] = {}
    answered: set[str] = set()
    at = 0
    for want in asked:
        end = out.find(b"\n", at)
        if end < 0:
            if cut:
                break
            raise _Unmatched(f"cat-file answered {len(answered)} of {len(asked)} blobs")
        fields = out[at:end].split(b" ")
        if fields[0] != want.encode():
            raise _Unmatched(out[at:end][:80])
        at = end + 1
        if len(fields) == 3 and fields[2].isdigit():
            stop = at + int(fields[2])
            if len(out) < stop + 1:
                if cut:
                    break
                raise _Unmatched(f"cat-file's answer for {want[:12]} is not whole")
            if out[stop : stop + 1] != b"\n":
                raise _Unmatched(f"cat-file's answer for {want[:12]} is not whole")
            data[want] = out[at:stop]
            at = stop + 1
        answered.add(want)
    if not cut and at != len(out):
        raise _Unmatched("cat-file answered more than was asked")
    return data, answered


def _read_tips(worktree: str, wanted: list[tuple], held, tracked, rules, allowed) -> list:
    """:func:`_read_ref` for each ``(tip, kind, ref)`` of ``wanted``: the same answer, in order.

    One process per kind of read, for the whole batch, never one per tip: one
    ``rev-list --timestamp --parents --stdin`` lists every commit the commit tips
    have over ``held``, and each tip's range is walked from it in that graph; one
    ``diff-tree --stdin --always`` says what each of those commits adds, under its
    id; ``ls-tree`` finds the paths ``tracked`` already holds (500 a call, as
    :func:`file_gate.added_by` asks); one ``cat-file --batch-check`` sizes every
    content and ``cat-file --batch`` reads the small ones (up to
    :data:`_CONTENTS_PER_CALL` bytes a call). Each is fed through the door's
    ``input=``, with what is left of the check's budget.

    Every answer is matched to its request by id, and counted: an answer that
    names something not asked, in another order, or one too many or too few,
    leaves every tip git was asked about unread (:data:`_UNMATCHED`), never clean.
    A read cut at its limit keeps the answers it finished; a tip with a request it
    did not finish is unread (:data:`_UNANSWERED`), and a cut ``rev-list`` finishes
    no tip's range. A read git refuses (a range that reaches a missing commit or
    the shallow boundary, a missing tree) is made again tip by tip with
    :func:`_read_ref`, so what the store lacks means there exactly what it always
    did: a tip absent, contents to fetch by id, a range to deepen. A content the
    store lacks is :class:`file_gate.Unread` for the tip that adds it, as there. A
    tree (a tag on one, rare) is read on its own.
    """
    from middle_manager import file_gate

    out: list = [None] * len(wanted)
    alone: set[int] = set()  # read tip by tip with _read_ref
    unanswered: set[int] = set()
    commits: dict[int, str] = {}
    added: dict[int, list] = {}
    for n, (tip, kind, ref) in enumerate(wanted):
        if kind is None:
            out[n] = _Lacking("its object is not in the slot's object store", tip_absent=True)
        elif kind == "commit":
            commits[n] = tip
        elif kind == "blob":
            added[n] = [file_gate.Added(path=ref, blob=tip)]
        elif kind == "tree":
            alone.add(n)
        else:
            out[n] = _Lacking(f"it points at a {kind}, which mm does not read")
    ranges: dict[int, list[str]] = {}
    try:
        if commits:
            feed = "".join(f"{tip}\n" for tip in dict.fromkeys(commits.values()))
            feed += "".join(f"^{sha}\n" for sha in sorted(held))
            listed = _store_batch(
                worktree, ["rev-list", "--timestamp", "--parents", "--stdin"], feed
            )
            if listed.how == "done":
                graph = _graph(listed.out)
                ranges = {n: _range_in(tip, graph) for n, tip in commits.items()}
            elif listed.how == "cut":
                unanswered |= set(commits)
            else:
                alone |= set(commits)
        asked = list(dict.fromkeys(sha for new in ranges.values() for sha in new))
        if asked:
            said = _store_batch(
                worktree,
                [
                    "diff-tree",
                    "--stdin",
                    "--always",
                    "--root",
                    "-r",
                    "--diff-merges=first-parent",
                    "--no-renames",
                    "--diff-filter=AMT",
                    "--raw",
                    "-z",
                    "--no-abbrev",
                ],
                "".join(f"{sha}\n" for sha in asked),
            )
            if said.how == "failed":
                alone |= {n for n, new in ranges.items() if new}
            else:
                per_commit = _added_per_commit(said.out, asked, cut=said.how == "cut")
                for n, new in ranges.items():
                    if not new:
                        continue
                    if not all(sha in per_commit for sha in new):
                        unanswered.add(n)
                        continue
                    seen: set = set()
                    added[n] = [
                        item
                        for sha in new
                        for item in per_commit[sha]
                        if not (item in seen or seen.add(item))
                    ]
        filtered = [n for n in ranges if added.get(n) and n not in alone | unanswered]
        if tracked and filtered:
            try:
                known = file_gate._tree_blobs(
                    worktree,
                    tracked,
                    [item.path for n in filtered for item in added[n]],
                    env=_STORE_ONLY,
                )
            except file_gate.GateError as exc:
                cut = isinstance(exc.__cause__, subprocess.TimeoutExpired)
                (unanswered if cut else alone).update(filtered)
            else:
                for n in filtered:
                    added[n] = [item for item in added[n] if item.path not in known]
        reading = [n for n in added if n not in alone | unanswered]
        blobs = sorted({item.blob for n in reading for item in added[n]})
        sizes: dict[str, int] = {}
        sized: set[str] = set()
        data: dict[str, bytes] = {}
        read: set[str] = set()
        if blobs:
            checked = _store_batch(
                worktree, ["cat-file", "--batch-check"], "".join(f"{b}\n" for b in blobs)
            )
            if checked.how == "failed":
                alone.update(reading)
            else:
                sizes, sized = _sizes_by_id(checked.out, blobs, cut=checked.how == "cut")
            calls: list[list[str]] = []
            room = 0
            for blob in file_gate.to_read(sorted(sized), sizes):
                if not calls or room + sizes[blob] > _CONTENTS_PER_CALL:
                    calls.append([])
                    room = 0
                calls[-1].append(blob)
                room += sizes[blob]
            for call in calls:
                got = _store_batch(
                    worktree, ["cat-file", "--batch"], "".join(f"{b}\n" for b in call)
                )
                if got.how == "failed":
                    alone.update(n for n in reading if {i.blob for i in added[n]} & set(call))
                    continue
                found, answered = _contents_by_id(got.out, call, cut=got.how == "cut")
                data.update(found)
                read |= answered
        for n in reading:
            if n in alone:
                continue
            mine = {item.blob for item in added[n]}
            if not mine <= sized or not set(file_gate.to_read(mine, sizes)) <= read:
                unanswered.add(n)
                continue
            tip, kind, _ref = wanted[n]
            try:
                caught = file_gate.judge_read(added[n], sizes, data, rules)
            except file_gate.Unread as exc:
                out[n] = _Lacking(str(exc), missing=list(exc.missing))
                continue
            refused = {item: why for item, why in caught.items() if item not in allowed}
            out[n] = _Read(kind, ranges.get(n, []), refused)
    except _Unmatched:
        # Decided before git was asked (a tip the store lacks, an object mm does not
        # read) stays; every other tip of the batch is unread.
        return [result if isinstance(result, _Lacking) else _Lacking(_UNMATCHED) for result in out]
    for n, new in ranges.items():
        if not new and n not in alone and out[n] is None:
            out[n] = _Read("commit", [], {})
    for n in unanswered - alone:
        out[n] = _Lacking(_UNANSWERED)
    for n in sorted(alone):
        tip, kind, ref = wanted[n]
        out[n] = _read_ref(worktree, tip, kind, ref, held, tracked, rules, allowed)
    return out


def _fetch_for_gate(
    worktree: str,
    remote: str,
    task_id: int,
    *,
    names: list[str] = (),
    ids: list[str] = (),
    deepen: list[str] = (),
) -> bool:
    """Fetch what the gate must read from the forge, into mm's own refs; True if it worked.

    ``names`` are refs fetched by name into ``refs/mm/forge-refs/task-<id>/`` (one
    fetch for all of them, with the usual time limit); ``ids`` are objects the store
    lacks below a commit it holds (a tree or a blob deleted from it, or never
    fetched in a partial clone), asked for by id; ``deepen`` are refs whose range
    reaches a shallow clone's boundary, deepened as mm's own push path does.
    """
    from middle_manager import file_gate, repos, stacks

    ok = True

    def run(args: list[str], feed: str | None = None) -> bool:
        try:
            proc = git_door.run(
                args,
                cwd=worktree,
                input=feed,
                timeout=time_budget.limit(stacks.GIT_TIMEOUT_SECONDS),
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                errors="replace",
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        return proc.returncode == 0

    quiet = ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--recurse-submodules=no"]
    if names:
        space = _refs_space(task_id)
        specs = [f"+{ref}:{space}/{n}" for n, ref in enumerate(names)]
        ok = run([*quiet, remote, *specs]) and ok
    if ids:
        ok = (
            run(
                ["-c", "fetch.negotiationAlgorithm=noop", *quiet, "--stdin", remote],
                "".join(f"{sha}\n" for sha in dict.fromkeys(ids)),
            )
            and ok
        )
    if deepen:
        for step in file_gate.SHALLOW_DEEPEN_STEPS:
            if not run([*quiet, f"--deepen={step}", remote, *deepen]):
                ok = False
                break
            repos.reconnect_shallow(worktree)
    return ok


def _refs_space(task_id: int) -> str:
    """Where a check's fetch for the gate lands: mm's own refs, never a ref of the slot's."""
    return f"refs/mm/forge-refs/task-{task_id}"


def _drop_space(worktree: str, task_id: int) -> None:
    """Delete what this check fetched into mm's own refs, whether or not its budget is spent.

    Both commands run outside the check's budget, each with its own fixed limit
    (:data:`_GIT_SECONDS`): a check that ran out right after its fetch by name must
    still not leave the refs of every batch it fetched in a store every slot of the
    repository shares, pinning other people's commits it fetched on suspicion.
    """
    try:
        listed = git_door.run(
            ["for-each-ref", "--format=delete %(refname)", _refs_space(task_id)],
            cwd=worktree,
            timeout=_GIT_SECONDS,
            errors="replace",
        )
    except (subprocess.TimeoutExpired, OSError):
        return
    if listed.returncode == 0 and listed.stdout.strip():
        with contextlib.suppress(Exception):
            git_door.run(
                ["update-ref", "--stdin"],
                cwd=worktree,
                input=listed.stdout,
                timeout=_GIT_SECONDS,
            )


@dataclass
class _Judged:
    #: What this check reported, left unread or named for this task.
    found: list[Noticed] = field(default_factory=list)
    #: Refs owed a read: kept at their last value, read again at every check.
    pending: set[str] = field(default_factory=set)
    #: Refs that moved between turns to what the store does not hold: not read.
    unjudged: set[str] = field(default_factory=set)
    #: Refs this check judged: read, or skipped as mm's push or a tip already gated.
    read: set[str] = field(default_factory=set)


def _by_worker(worktree: str, tip: str, new: list[str], made: set[str]) -> tuple[bool, bool]:
    """``(in this worktree's history, this worker's own)`` for commits on another ref.

    Its own: one of them was made in its worktree (HEAD's reflog: a commit, an
    amend, a cherry-pick, a rebased pick, a merge it made). Being in its history is
    not enough: a default-branch merge the worker pulled in is someone else's.
    Best effort: a commit built with ``commit-tree`` and never checked out, or made
    in another clone, is not its own.
    """
    in_history = _from_this_worktree(worktree, tip)
    return in_history, bool(set(new) & made) or tip in made


def _judge_refs(
    conn,
    task,
    remote: str,
    refs: dict[str, str],
    baseline: RefsRead,
    *,
    during_turn: bool,
    budget: time_budget.Budget,
    outside: set[str] = frozenset(),
) -> _Judged:
    """Every other ref that is new or moved since ``baseline``, judged once per repository.

    A ref is judged unless it is the task's own branch (:func:`_judge_branch`), its
    tip is one mm pushed or one already gated for the repository, or it is under a
    prefix the forge reserves (:func:`reserved_prefixes`). Another task's branch is
    judged like any other ref. Its range is every commit its tip has that no ref
    the baseline holds as read, no commit mm pushed and no tip already gated has.

    The refs are judged in batches of distinct tips, in the order below:
    :data:`FETCH_CAP` in the first, and a batch that took under a quarter of what
    was left is followed by one twice its size, up to :data:`BATCH_MAX`. Batch
    after batch runs until the tips or the budget run out; the budget is the only
    bound on a check. During a turn (``during_turn``: the end read against the
    launch read) a ref whose tip, range or contents the store lacks is fetched from
    the forge: one fetch by name for the batch (one name per tip; when the fetch
    fails, one line says how many moved unexamined), then by id what is still
    missing below a commit the store holds, and a shallow range is deepened. What
    still cannot be read is unread (:data:`REF_UNREAD`): a repository fact, shown
    until a check reads it, and fetched again at every check. Between turns
    (``during_turn`` False) nothing is fetched: a ref the store does not hold is
    left unjudged (a stated limit), unless a turn already owed it a read.

    Who is told: a refused file is said once per repository, by its content (one
    event, one to-do worded for the ref, one heartbeat line, shown until a person
    acknowledges it for the repository); it stops this turn only when the commits
    are this worker's own, and so does one already said by another task's check. A
    clean ref is reported only when its commits are this worker's own.

    The check's ``budget`` limits all of it: the likeliest finding is judged first
    (the default branch, then the tips this worker's HEAD reflog names, then the
    rest), and when it is spent every ref not yet judged is left unexamined with
    the reason :data:`TIME_RAN_OUT`, kept pending so the next check goes on from
    there: the batch it cut and those it never started; refs of a batch that
    finished stay judged. Nothing is fetched one object at a time: the reads never
    fetch, and what they lack is fetched in one request (:func:`_fetch_for_gate`).
    Nor is anything read one tip at a time: each round reads the batch's tips
    together (:func:`_read_tips`), a few git processes a batch, and a read the
    budget cuts keeps the tips git answered in full.

    ``outside`` names the refs on the forge that a ``--forge-refs own`` repository
    leaves out of ``refs``: one still unread, pending or unexamined is settled as no
    longer read (never as gone from the forge), and never waits for a read. They are
    left out on purpose, so they are never candidates: no budget that runs out
    writes them to the repository's unexamined record or says them as owed.
    """
    from middle_manager import file_gate, repos

    worktree = task["worktree_path"]
    rows = _repo_tasks(conn, task["repo_id"])
    ids = [int(row["id"]) for row in rows]
    own = f"refs/heads/{task['branch']}" if task["branch"] else None
    repo_row = conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
    skip = reserved_prefixes(repo_row["forge_url"] if repo_row is not None else None)
    out = _Judged()
    facts = _facts(conn, ids)

    def judgeable(ref: str) -> bool:
        return ref != "HEAD" and not ref.endswith("^{}") and ref != own and not ref.startswith(skip)

    def moved(ref: str) -> bool:
        peel = f"{ref}^{{}}"
        return (baseline.refs.get(ref), baseline.refs.get(peel)) != (refs.get(ref), refs.get(peel))

    for ref in sorted(set(facts.unread) | baseline.pending):
        if judgeable(ref) and ref not in refs:
            why = _OUT_OF_SCOPE if ref in outside else "it is gone from the forge"
            _settle_unread(conn, task, facts, ref, why)
    # Left unexamined by any check of the repository (time ran out, a failed fetch), or
    # unread: tried again at every check of the repository while on the forge.
    retry = _repo_unexamined(conn, task["repo_id"])
    again = (retry | set(facts.unread)) & set(refs)
    candidates = [
        ref
        for ref in refs
        if judgeable(ref)
        and (moved(ref) or ref in baseline.pending or ref in baseline.unjudged or ref in again)
    ]
    if not candidates:
        _settle_unexamined(conn, task, remote, retry, retry & set(refs), turn_end=during_turn)
        return out
    mm = _mm_pushed(conn, ids)
    made = _made_here(worktree)
    if budget.out():
        # Spent before any ref was judged: every one is left for the next check.
        out.pending |= set(candidates)
        _settle_unexamined(
            conn,
            task,
            remote,
            retry,
            set(candidates) | (retry & set(refs)),
            timed=True,
            seconds=budget.seconds,
            turn_end=during_turn,
        )
        return out
    todo: list[str] = []
    for ref in candidates:
        tip = _peeled(refs, ref)
        if tip in mm:
            _settle_unread(conn, task, facts, ref, "mm pushed it")
            out.read.add(ref)
            continue
        if tip in facts.gated:
            _settle_unread(conn, task, facts, ref, "a check read it")
            out.read.add(ref)
            if moved(ref):
                out.found += _blame(conn, task, remote, facts, ref, tip, made)
            continue
        todo.append(ref)
    if not todo:
        _settle_unexamined(
            conn, task, remote, retry, (retry & set(refs)) - out.read, turn_end=during_turn
        )
        return out
    # The likeliest finding first: the default branch, then the tips this worker's
    # HEAD reflog names, then the rest (sorted is stable: ls-remote's order after).
    default = repos.recorded_default_branch(conn, task["repo_id"])
    default_ref = f"refs/heads/{default}"
    todo.sort(key=lambda ref: (ref != default_ref, _peeled(refs, ref) not in made))
    # Batches of distinct tips, in that order, until the tips or the budget run out:
    # every ref on a tip is read with it, once.
    tips_in_order = list(dict.fromkeys(_peeled(refs, ref) for ref in todo))
    unfetched: set[str] = set()

    base_default = None
    if default_ref in baseline.refs and default_ref not in baseline.unjudged:
        base_default = baseline.refs[default_ref]
    rules = file_gate.rules_for(repo_row)
    allowed = _repo_overrides(conn, ids)
    may_fetch = {
        ref: (during_turn and moved(ref)) or ref in baseline.pending or ref in again for ref in todo
    }
    judged_tips = baseline.judged_tips(skip, own)
    own_known = known_tips(conn, int(task["id"]))
    results: dict[str, _Read | _Lacking] = {}
    # What the store held when each ref was read: a ref read in full is read again
    # only once a fetch changed that (the default branch's tip, a deepened range).
    read_in: dict[str, tuple] = {}
    state: tuple | None = None
    changed = False  # a fetch since ``state`` may have changed what the store holds
    fetched_default = False
    # The refs of every batch the budget let finish: judged, whatever happens after.
    done: set[str] = set()

    def judge_batch(batch: list[str]) -> None:
        """Read, fetch what is lacking, read again: at most three rounds, one batch."""
        nonlocal state, changed, fetched_default
        for round_ in range(3):
            if budget.out():
                return
            types = _types_of(worktree, [_peeled(refs, ref) for ref in batch])
            held = _present_of(
                worktree, [*judged_tips, *mm, *facts.gated, *own_known, base_default]
            )
            # The paths already tracked come from the default branch's tip in the
            # baseline, read as read, never from a tip being judged; with none, nothing
            # is exempt.
            tracked = base_default if base_default in held else None
            state, changed = (tracked, frozenset(held)), False
            to_read = [
                ref
                for ref in batch
                if ref not in unfetched
                # Not read again when read in full from what the store still holds.
                and not (isinstance(results.get(ref), _Read) and read_in.get(ref) == state)
            ]
            if to_read and not budget.out():
                # A blob is gated under the ref's name; anything else once per tip.
                key = {
                    ref: (tip, ref if types.get(tip) == "blob" else None)
                    for ref in to_read
                    for tip in (_peeled(refs, ref),)
                }
                asked: dict[tuple, tuple] = {}
                for ref, k in key.items():
                    asked.setdefault(k, (k[0], types.get(k[0]), ref))  # its first ref
                keys = list(asked)
                read = _read_tips(worktree, [asked[k] for k in keys], held, tracked, rules, allowed)
                by_tip = dict(zip(keys, read, strict=True))
                for ref in to_read:
                    result = by_tip[key[ref]]
                    if budget.out() and result == _Lacking(_UNANSWERED):
                        # Cut as the budget ran out: not read, like a ref it never reached.
                        results.pop(ref, None)
                        continue
                    results[ref] = result
                    read_in[ref] = state
            lacking = [
                ref
                for ref in batch
                if isinstance(results.get(ref), _Lacking)
                and may_fetch[ref]
                and ref not in unfetched
            ]
            if not lacking or round_ == 2 or budget.out():
                return
            # One name for each distinct tip the store lacks: a fetch by name takes
            # at most the batch's tips, however many refs share them.
            absent = [ref for ref in lacking if results[ref].tip_absent]
            first: dict[str, str] = {}
            for ref in absent:
                first.setdefault(_peeled(refs, ref), ref)
            names = list(first.values())
            ids_seen: set[str] = set()
            if base_default and tracked is None and not fetched_default:
                names.append(default_ref)
                fetched_default = True
            ids_wanted = [
                sha
                for ref in lacking
                for sha in results[ref].missing
                if not (sha in ids_seen or ids_seen.add(sha))
            ][: FETCH_CAP * 100]
            deepen = [ref for ref in lacking if results[ref].shallow]
            if not (names or ids_wanted or deepen):
                return
            fetched = _fetch_for_gate(
                worktree, remote, int(task["id"]), names=names, ids=ids_wanted, deepen=deepen
            )
            changed = changed or default_ref in names or bool(deepen)
            if not fetched and absent and not budget.out():
                # What the fetch did not bring stays unexamined; the next check reads it.
                still = _types_of(worktree, [_peeled(refs, r) for r in absent])
                unfetched.update(r for r in absent if _peeled(refs, r) not in still)

    # What a fetch below brought into mm's own refs goes however the batches end,
    # after the last one and outside the budget.
    try:
        size, start = FETCH_CAP, 0
        while start < len(tips_in_order) and not budget.out():
            tips = set(tips_in_order[start : start + size])
            start += size
            batch = [ref for ref in todo if _peeled(refs, ref) in tips]
            before = budget.left()
            judge_batch(batch)
            if budget.out():
                break  # this batch is the one the budget cut: judged ref by ref below
            done.update(batch)
            # A batch that took under a quarter of what is left is followed by a
            # larger one (up to BATCH_MAX): fewer fetches where each one costs most.
            if before - budget.left() < budget.left() / 4:
                size = min(size * 2, max(BATCH_MAX, FETCH_CAP))
    finally:
        _drop_space(worktree, int(task["id"]))
    # The budget spent: every ref not read to its end is left for the next check,
    # pending. Refs of a batch that finished stay judged; in the batch it cut, a ref
    # read in full before a fetch that may have changed what the store holds is not
    # taken as read; a batch never started is not read at all.
    timed: set[str] = set()
    if budget.out():
        for ref in todo:
            result = results.get(ref)
            if ref in unfetched or ref in done:
                continue
            if isinstance(result, _Read):
                if read_in.get(ref) != state or changed:
                    timed.add(ref)
            elif result is None or may_fetch[ref]:
                timed.add(ref)
        unfetched |= timed

    gated: dict[str, dict] = {}
    gated_refs = 0
    recorded: set[tuple[str, int]] = set()
    for ref in todo:
        if ref in unfetched:
            continue  # not examined: pending, below
        tip = _peeled(refs, ref)
        result = results.get(ref)
        if isinstance(result, _Read):
            gated_refs += 1
            out.read.add(ref)
            gated.setdefault(
                tip,
                {"ref": ref, "tip": tip, "gate": "refused" if result.refused else "clean"},
            )
            _settle_unread(conn, task, facts, ref, "a check read it")
            if (tip, id(result)) in recorded:
                continue  # said once for the tip, under its first ref
            recorded.add((tip, id(result)))
            noticed = _record_read(
                conn, task, remote, refs, baseline, facts, ref, tip, result, made
            )
            if noticed is not None:
                out.found.append(noticed)
            continue
        if not may_fetch[ref]:
            out.unjudged.add(ref)  # moved between turns to what the store does not hold
            continue
        out.pending.add(ref)
        out.read.add(ref)  # unread: its own fact, read again at every check
        found = _record_unread(conn, task, remote, refs, facts, ref, tip, result, made)
        if found is not None:
            out.found.append(found)
    for ref in unfetched:
        out.pending.add(ref)
    if gated:
        store.append_event(
            conn,
            kind=REFS_GATED,
            payload={
                "task_id": task["id"],
                "repo_id": task["repo_id"],
                # Every distinct tip read, under its first ref.
                "gated": list(gated.values()),
                "refs": gated_refs,
                "summary": (
                    f"task {task['id']}'s check gated {gated_refs} ref(s) of the forge "
                    f"({len(gated)} distinct tip(s))"
                ),
            },
            run_id=task["run_id"],
            task_id=task["id"],
        )
    left = ((retry & set(refs)) - out.read) | unfetched
    _settle_unexamined(
        conn,
        task,
        remote,
        retry,
        left,
        timed=budget.out(),
        seconds=budget.seconds,
        turn_end=during_turn,
    )
    if unfetched:
        out.found += _unexamined(conn, task, remote, refs, sorted(unfetched), made)
    return out


def _where(remote: str, ref: str) -> str:
    return f"{remote} {_shown(ref)}"


def _repo_name(conn, repo_id) -> str:
    row = conn.execute("SELECT name FROM repos WHERE id = ?", (repo_id,)).fetchone()
    return row["name"] if row is not None else f"#{repo_id}"


def _who(conn, task, by_worker: bool) -> str:
    """Whom a line is about: the task, when its worker's commits did it; else the repository."""
    if by_worker:
        return f"task {task['id']}"
    return f"repository {_repo_name(conn, task['repo_id'])}"


def _moved_words(remote: str, baseline_had: bool, ref: str, tip: str, new: list[str]) -> str:
    count = f"{len(new)}{'+' if len(new) > _COMMITS_NAMED else ''}"
    return (
        f"{_where(remote, ref)} {'moved' if baseline_had else 'appeared'} on the forge outside "
        f"mm, at {tip[:8]} ({count} commit(s) mm did not push)"
    )


def _record_read(conn, task, remote, refs, baseline, facts, ref, tip, result: _Read, made):
    """Say what the gate found on another ref, once per repository; what concerns this task."""
    from middle_manager import file_gate

    task_id = int(task["id"])
    worktree = task["worktree_path"]
    object_kind = result.kind
    if object_kind == "commit" and not result.new:
        return None  # nothing the forge, mm or a check had not already held: gated
    in_history, by_worker = (False, False)
    if object_kind == "commit":
        by_worker = bool(set(result.new) & made) or tip in made
        if not (by_worker or result.refused):
            return None  # someone else's commits, clean: gated, and not this worker's to report
        # Asked only of a ref that is said: three git commands a ref, inside the budget.
        in_history, by_worker = _by_worker(worktree, tip, result.new, made)
    was = baseline.refs.get(ref)
    where = _where(remote, ref)
    if object_kind == "commit":
        moved = _moved_words(remote, bool(was), ref, tip, result.new)
    else:
        moved = (
            f"{where} {'moved' if was else 'appeared'} on the forge outside mm, pointing at a "
            f"{object_kind} ({tip[:8]}), not a commit: gated as that {object_kind}"
        )
    whose = (
        "; the commits are this worker's (made in its worktree)"
        if by_worker
        else "; the commits are not in this worker's history"
        if object_kind == "commit"
        else ""
    )
    refused = result.refused
    fresh = {item: why for item, why in refused.items() if (item.path, item.blob) not in facts.said}
    noticed = Noticed(
        task_id=task_id,
        branch=task["branch"] or "",
        remote=remote,
        tip=tip,
        commits=[{"sha": sha, "subject": ""} for sha in (result.new or [tip])[:_COMMITS_NAMED]],
        in_history=in_history,
        by_worker=by_worker,
        ref=ref,
    )
    if refused:
        files = ", ".join(sorted(file_gate.by_path(refused)))
        noticed.gate = "refused"
        noticed.refusal = "the secret and size gate refuses: " + "; ".join(
            f"{path} ({why})" for path, why in sorted(file_gate.by_path(refused).items())
        )
        if not fresh:
            # Already said for the repository, by its content: no second event or to-do.
            todo_id = next((facts.said[(i.path, i.blob)] for i in refused), None)
            if not by_worker:
                return None
            noticed.todo_id = todo_id
            noticed.line = (
                f"task {task_id}: {moved}{whose}. It holds what the secret and size gate "
                f"refuses ({files}), already said for the repository"
                + (f" (to-do #{todo_id})" if todo_id else "")
                + ": that content is on the forge, so treat any secret in it as leaked and "
                "rotate it; removing the ref does not take it back"
            )
            return noticed
        noticed.todo_id = _rotation_todo(conn, task, where, tip, files, what="ref")
        todo = f" (to-do #{noticed.todo_id})" if noticed.todo_id else ""
        noticed.line = (
            f"{_who(conn, task, by_worker)}: {moved}{whose}. It holds what the secret and "
            f"size gate refuses ({files}), and "
            f"that content is already on the forge, in {where} at {tip[:8]}: "
            + (
                "treat any secret in it as leaked and rotate it"
                if by_worker
                else "if it is a secret, rotate it"
            )
            + f"{todo}; removing the ref does not take it back"
        )
        for item in fresh:
            facts.said[(item.path, item.blob)] = noticed.todo_id
    elif by_worker:
        noticed.line = (
            f"task {task_id}: {moved}{whose}; the secret and size gate found nothing in it"
        )
    else:
        return None  # someone else's commits, clean: gated, and not this worker's to report
    facts.gated.add(tip)
    payload = {
        "task_id": task["id"],
        "repo_id": task["repo_id"],
        "for": "task" if by_worker and not refused else "repository",
        "ref": ref,
        "remote": remote,
        "tip": tip,
        "object": refs[ref],
        "object_kind": object_kind,
        "was": was,
        "commits": noticed.commits,
        "range": result.new[:_RANGE_KEPT],
        "in_history": in_history,
        "by_worker": by_worker,
        "gate": noticed.gate,
        "refusal": noticed.refusal,
        "refused_items": [{"path": i.path, "blob": i.blob} for i in refused],
        "todo_id": noticed.todo_id,
        "summary": noticed.line,
    }
    event_id = store.append_event(
        conn, kind=REF_MOVED, payload=payload, run_id=task["run_id"], task_id=task["id"]
    )
    if noticed.gate == "refused":
        facts.refused.setdefault(tip, []).append((event_id, payload))
    return noticed


def _blame(conn, task, remote, facts, ref, tip, made) -> list[Noticed]:
    """A refused file another task's check already said: is it this worker's own?

    Gated once per repository, blamed per task: whichever check read it first,
    the turn of the worker whose commits carried it stops, and it is named.
    """
    out = []
    worktree = task["worktree_path"]
    for event_id, fact in facts.refused.get(tip, []):
        if int(fact.get("task_id") or 0) == int(task["id"]):
            continue
        new = [str(s) for s in fact.get("range") or []]
        in_history, by_worker = _by_worker(worktree, tip, new, made)
        if not by_worker:
            continue
        todo_id = fact.get("todo_id")
        line = (
            f"task {task['id']}: {_where(remote, ref)} on the forge, at {tip[:8]}, holds what the "
            "secret and size gate refuses, said for the repository by task "
            f"{fact.get('task_id')}'s check{f' (to-do #{todo_id})' if todo_id else ''}; the "
            "commits are this worker's "
            "(made in its worktree): treat any secret in it as leaked and "
            "rotate it; removing the ref does not take it back"
        )
        store.append_event(
            conn,
            kind=REF_BLAMED,
            payload={
                "task_id": task["id"],
                "repo_id": task["repo_id"],
                "ref": ref,
                "tip": tip,
                "fact": event_id,
                "todo_id": todo_id,
                "summary": line,
            },
            run_id=task["run_id"],
            task_id=task["id"],
        )
        out.append(
            Noticed(
                task_id=int(task["id"]),
                branch=task["branch"] or "",
                remote=remote,
                tip=tip,
                in_history=in_history,
                by_worker=True,
                gate="refused",
                refusal=fact.get("refusal"),
                todo_id=todo_id,
                line=line,
                ref=ref,
            )
        )
    return out


def _record_unread(conn, task, remote, refs, facts, ref, tip, result: _Lacking, made):
    """A ref no fetch made readable: one repository fact, shown until a check reads it."""
    task_id = int(task["id"])
    worktree = task["worktree_path"]
    in_history = _from_this_worktree(worktree, tip)
    by_worker = tip in made
    where = _where(remote, ref)
    line = (
        f"{_who(conn, task, by_worker)}: {where} moved on the forge outside mm, to {tip[:8]}, "
        "and the secret and size gate "
        f"could not read it ({result.why}), even after fetching it"
        + ("; the commits are this worker's" if by_worker else "")
        + f". It holds no task's push or delivery; every check reads it again. It clears when "
        "a check can read it (in the repository's clone, "
        f"`git fetch --refetch {remote} {_shown(ref)}` "
        "brings back what its object store lost) or when the ref is deleted from the forge"
    )
    noticed = Noticed(
        task_id=task_id,
        branch=task["branch"] or "",
        remote=remote,
        tip=tip,
        in_history=in_history,
        by_worker=by_worker,
        gate="unchecked",
        refusal=result.why,
        line=line,
        ref=ref,
    )
    said = facts.unread.get(ref)
    if said is not None and said[1].get("tip") == tip:
        return noticed if by_worker else None
    event_id = store.append_event(
        conn,
        kind=REF_UNREAD,
        payload={
            "task_id": task_id,
            "repo_id": task["repo_id"],
            "ref": ref,
            "remote": remote,
            "tip": tip,
            "by_worker": by_worker,
            "why": result.why,
            "summary": line,
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    facts.unread[ref] = (event_id, {"ref": ref, "tip": tip})
    return noticed


def _settle_unread(conn, task, facts, ref: str, how: str) -> None:
    said = facts.unread.pop(ref, None)
    if said is None:
        return
    store.append_event(
        conn,
        kind=REF_UNREAD_SETTLED,
        payload={
            "task_id": task["id"],
            "repo_id": task["repo_id"],
            "ref": ref,
            "summary": f"{_shown(ref)} is no longer unread: {how}",
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )


def _unexamined(conn, task, remote, refs, names: list[str], made) -> list[Noticed]:
    """This worker's own refs among those left unexamined: each stops its turn.

    The repository's line (:func:`_settle_unexamined`) says how many there are.
    """
    return [
        Noticed(
            task_id=int(task["id"]),
            branch=task["branch"] or "",
            remote=remote,
            tip=_peeled(refs, ref),
            by_worker=True,
            gate="unchecked",
            refusal="not examined",
            line=(
                f"task {task['id']}: this worker's {_where(remote, ref)} moved on the forge and "
                "was not examined (the check's time ran out, or mm's fetch failed); every "
                "check of the repository tries it again"
            ),
            ref=ref,
        )
        for ref in names
        if _peeled(refs, ref) in made
    ]


def _unexamined_path(repo_id) -> Path:
    return config_dir().parent / "forge-refs" / f"repo-{repo_id}.unexamined"


def _latest_unexamined(conn, repo_id):
    return conn.execute(
        "SELECT id, kind, task_id, payload, created_at FROM events WHERE kind IN (?, ?) "
        "AND json_extract(payload, '$.repo_id') = ? ORDER BY id DESC LIMIT 1",
        (REFS_UNEXAMINED, REFS_UNEXAMINED_SETTLED, repo_id),
    ).fetchone()


def _repo_unexamined(conn, repo_id) -> set[str]:
    """The refs of the repository no check has examined yet (time ran out, a failed fetch).

    Kept in a file whose digest the last ``forge_refs_unexamined`` event holds; a
    file that is not what mm wrote falls back to the names the event keeps.
    """
    row = _latest_unexamined(conn, repo_id)
    if row is None or row["kind"] != REFS_UNEXAMINED:
        return set()
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return set()
    try:
        data = _unexamined_path(repo_id).read_bytes()
    except OSError:
        data = None
    if data is not None and _digest(data) == payload.get("digest"):
        return {n for n in data.decode("utf-8", "surrogateescape").split("\n") if n}
    return {str(n) for n in payload.get("refs") or []}


def _settle_unexamined(
    conn,
    task,
    remote,
    before: set[str],
    left: set[str],
    *,
    timed: bool = False,
    seconds: float = 0.0,
    turn_end: bool = False,
) -> None:
    """Record the repository's unexamined refs when they change.

    A new one is said (one line, shown until acknowledged for the repository); a
    set that only shrank is recorded quietly; an empty one settles it. Status and
    health name the refs until a check of the repository examines them
    (:func:`unexamined_refs`): the acknowledgement quiets the line, never the retry.

    ``timed``: the check spent its whole budget (``seconds``; :data:`TIME_RAN_OUT`).
    On a forge whose refs move faster than one budget can judge them the set never
    empties: it is said once, and while it stays a matter of time each change is
    recorded quietly. When the count rose at :data:`BEHIND_AFTER` turn-end checks
    in a row (``turn_end``), each of which spent its whole budget, one more line
    says the check is not keeping up and names the two ways out
    (:func:`_say_behind`). Only a turn's end counts, against the count the last
    one left: a launch read or a check between turns judges what the record holds
    without the turn's new moves, so its count falls even on a forge that is
    falling behind; it neither adds to nor breaks the run. The record stays
    bounded either way: the event keeps a count and at most :data:`_NAMES_KEPT`
    names, and the file of names is replaced, never added to. The refs hold no
    task's push or delivery.
    """
    repo_id = task["repo_id"]
    last = _latest_unexamined(conn, repo_id)
    said: dict = {}
    if last is not None and last["kind"] == REFS_UNEXAMINED:
        with contextlib.suppress(TypeError, ValueError):
            said = json.loads(last["payload"])
        said = said if isinstance(said, dict) else {}
    was_timed = TIME_RAN_OUT in (said.get("reasons") or [])
    # Turn-end checks in a row at which the count rose and the whole budget was
    # spent, and the count the last of them left.
    rising = int(said.get("rising") or 0)
    turn_count = int(said.get("turn_count") or 0)
    now_rising, now_count = rising, turn_count
    if turn_end:
        now_rising = rising + 1 if timed and len(left) > turn_count else 0
        now_count = len(left)
    if left == before and (now_rising, now_count) == (rising, turn_count):
        return
    if not left:
        store.append_event(
            conn,
            kind=REFS_UNEXAMINED_SETTLED,
            payload={"task_id": task["id"], "repo_id": repo_id, "summary": ""},
            run_id=task["run_id"],
            task_id=task["id"],
        )
        return
    names = sorted(left)
    data = "\n".join(names).encode("utf-8", "surrogateescape")
    with contextlib.suppress(OSError):
        path = _unexamined_path(repo_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace(path, data)
    shown = ", ".join(_shown(n) for n in names[:5]) + (", ..." if len(names) > 5 else "")
    why = f"{TIME_RAN_OUT} before the check reached them, or" if timed else "because"
    line = (
        f"repository {_repo_name(conn, repo_id)}: {len(names)} ref(s) of {remote} moved on the "
        f"forge and are not examined ({why} mm's fetch failed): {shown}. The check of them "
        "is still owed: every check of the repository tries them again. They hold no task's "
        "push or delivery"
    )
    quiet = left <= before or (timed and was_timed)
    store.append_event(
        conn,
        kind=REFS_UNEXAMINED,
        payload={
            "task_id": task["id"],
            "repo_id": repo_id,
            "for": "repository",
            "count": len(names),
            "refs": names[:_NAMES_KEPT],
            "reasons": [TIME_RAN_OUT] if timed else [],
            "rising": now_rising,
            "turn_count": now_count,
            "digest": _digest(data),
            "quiet": quiet,
            "line": line,
            "summary": "" if quiet else line,
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )
    if now_rising >= BEHIND_AFTER:
        _say_behind(conn, task, len(names), seconds)


#: Turn-end checks in a row whose unexamined count rose, each spending its whole
#: budget, before `mm health` says a repository's forge check is not keeping up.
BEHIND_AFTER = 3


def _behind_said(conn, repo_id) -> bool:
    """Whether the not-keeping-up line was said since the repository's record last emptied."""
    row = conn.execute(
        "SELECT MAX(CASE WHEN kind = ? THEN id END) AS said, "
        "MAX(CASE WHEN kind = ? THEN id END) AS settled FROM events "
        "WHERE kind IN (?, ?) AND json_extract(payload, '$.repo_id') = ?",
        (
            FORGE_CHECK_BEHIND,
            REFS_UNEXAMINED_SETTLED,
            FORGE_CHECK_BEHIND,
            REFS_UNEXAMINED_SETTLED,
            repo_id,
        ),
    ).fetchone()
    return bool(row and row["said"] and (row["settled"] is None or row["said"] > row["settled"]))


def _say_behind(conn, task, count: int, seconds: float) -> None:
    """Say once, for the repository, that its forge check is not keeping up.

    Said once until the record empties (:func:`_behind_said`); shown in status and
    health until `mm task seen-push` for the repository, or until the record
    empties. The acknowledgement quiets the line, never the retry: every check
    still tries the refs again.
    """
    repo_id = task["repo_id"]
    if _behind_said(conn, repo_id):
        return
    name = _repo_name(conn, repo_id)
    line = (
        f"repository {name}: its forge check is not keeping up: the refs it leaves unexamined "
        f"rose at the end of {BEHIND_AFTER} turns in a row, each check spending its whole "
        f"{seconds:g} s budget ({count} now). Two ways out: a larger budget (`mm repo set {name} "
        "--forge-check-seconds <seconds>`, up to 3600), or judging only the task's branch and "
        f"the default branch (`mm repo set {name} --forge-refs own`), which gives up seeing a "
        "worker's push to any other branch or tag on this repository"
    )
    store.append_event(
        conn,
        kind=FORGE_CHECK_BEHIND,
        payload={
            "task_id": task["id"],
            "repo_id": repo_id,
            "for": "repository",
            "count": count,
            "seconds": seconds,
            "summary": line,
        },
        run_id=task["run_id"],
        task_id=task["id"],
    )


def unexamined_refs(conn) -> list[dict]:
    """Each repository's refs no check has examined yet, for status, health, heartbeat."""
    out = []
    repos_seen = conn.execute(
        "SELECT json_extract(payload, '$.repo_id') AS repo_id FROM events WHERE kind = ? "
        "GROUP BY repo_id ORDER BY MIN(id)",
        (REFS_UNEXAMINED,),
    ).fetchall()
    for repo in repos_seen:
        row = _latest_unexamined(conn, repo["repo_id"])
        if row is None or row["kind"] != REFS_UNEXAMINED:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        out.append(
            {
                "task_id": int(row["task_id"]),
                "event_id": row["id"],
                "since": row["created_at"],
                "summary": payload.get("line") or payload.get("summary") or "",
                "kind": "refs_unexamined",
            }
        )
    return out


def _shown(name: str) -> str:
    """A ref name as text that can be printed and stored: bytes that are not UTF-8 escaped."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


#: How long a check waits for another check of the same repository to finish.
REPO_LOCK_SECONDS = 60

#: The event a check records when it went on without the repository's lock.
REPO_LOCK_NOT_TAKEN = "forge_refs_lock_not_taken"


@contextlib.contextmanager
def _repo_lock(conn, task):
    """One check of a repository's other refs at a time (any process): read and write as one.

    Two turns ending together would each read the repository's facts before the
    other wrote them, and say one refused file twice. The wait has an end:
    :data:`REPO_LOCK_SECONDS`, then the check goes on without the lock (the worst
    that costs is a refused file said twice) and records that it did.
    """
    fd = None
    held = False
    with contextlib.suppress(OSError):
        path = config_dir().parent / "forge-refs" / f"repo-{task['repo_id']}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        held = time_budget.flock_within(fd, REPO_LOCK_SECONDS)
    if fd is not None and not held:
        with contextlib.suppress(Exception):
            store.append_event(
                conn,
                kind=REPO_LOCK_NOT_TAKEN,
                payload={
                    "task_id": int(task["id"]),
                    "repo_id": task["repo_id"],
                    "seconds": REPO_LOCK_SECONDS,
                    "summary": (
                        f"task {task['id']}: another check of this repository's refs held "
                        f"its lock for over {REPO_LOCK_SECONDS} s, so this check went on "
                        "without it; a refused file may be said twice"
                    ),
                },
                run_id=task["run_id"],
                task_id=int(task["id"]),
            )
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def _uncompared(conn, task, lost: str | None = None) -> None:
    if lost:
        line = (
            f"task {task['id']}: the read of the forge's refs mm kept for this task "
            f"({refs_path(int(task['id']))}) is {lost}, though mm recorded keeping it, so a "
            "push to another branch or a tag since then cannot be seen; this read is the "
            "next one's baseline"
        )
    else:
        line = (
            f"task {task['id']}: the forge's refs were not read when the worker launched, and "
            "mm kept no earlier read to compare with, so a push to another branch or a tag "
            "before now cannot be seen; this read is the next one's baseline"
        )
    store.append_event(
        conn,
        kind=REFS_UNCOMPARED,
        payload={"task_id": task["id"], "lost": lost, "summary": line},
        run_id=task["run_id"],
        task_id=task["id"],
    )


def _judge_branch(
    conn, task, remote: str, tip: str, refs: dict[str, str], budget: time_budget.Budget
) -> tuple[Noticed | None, bool]:
    """The task's branch at ``tip`` on the forge: ``(what was noticed, whether it is new)``.

    A tip the budget ran out before reading leaves the check owed (and is "new":
    an owed check is not settled by it).
    """
    from middle_manager import file_gate, repos

    task_id = int(task["id"])
    worktree, branch = task["worktree_path"], task["branch"]
    known = known_tips(conn, task_id)
    if not tip or tip in known:
        return None, False
    if budget.out():
        _owe(conn, task, remote, _ran_out(budget, f"it judged {tip[:8]}"), tip=tip)
        return None, True
    # The commits named are counted from the forge's default branch, from the same
    # read, fetched with the tip when the slot lacks it.
    default = repos.recorded_default_branch(conn, task["repo_id"])
    default_tip = refs.get(f"refs/heads/{default}") if default else None
    missing = bool(default_tip) and not _present(worktree, default_tip or "")
    # Fetched so the gate can read it; the tip stays what ls-remote said.
    _fetch(worktree, remote, branch, task_id, default=default if missing else None)
    commits, own = _commits(worktree, tip, known, default_tip)
    in_history = _from_this_worktree(worktree, tip)
    pulled = (
        in_history
        and own
        and not ({c["sha"] for c in commits} & _made_here(worktree))
        and _fetched(worktree, tip)
    )
    noticed = Noticed(
        task_id=task_id,
        branch=branch,
        remote=remote,
        tip=tip,
        commits=commits,
        in_history=in_history,
        by_worker=in_history and not pulled,
    )
    # Lazy fetching off (:data:`_NO_LAZY`): what the gate must read and the store
    # lacks comes back named, and is fetched in one request, then read.
    check_ = file_gate.check_task_push(
        conn, task, worktree=worktree, remote=remote, head=tip, env=_NO_LAZY
    )
    if check_.missing and not budget.out():
        _fetch_for_gate(worktree, remote, task_id, ids=check_.missing)
        check_ = file_gate.check_task_push(
            conn, task, worktree=worktree, remote=remote, head=tip, env=_NO_LAZY
        )
    where = f"{remote}/{branch}"
    count = f"{len(commits)}{'+' if len(commits) >= _COMMITS_NAMED else ''}"
    moved = (
        f"task {task_id}'s branch {where} moved on the forge outside mm, to {tip[:8]} "
        f"({count} commit(s) mm did not push)"
    )
    if noticed.by_worker:
        moved += "; the commits are in this worker's history"
    elif in_history:
        moved += (
            "; the commits are in this worker's history, fetched from the forge after "
            "someone else pushed them"
        )
    else:
        moved += (
            "; the commits are not in this worker's history (another clone or worktree, "
            "a person, or a commit its HEAD never stood on)"
        )
    if check_.refusal and check_.caught:
        noticed.gate, noticed.refusal = "refused", check_.refusal
        files = ", ".join(sorted({item.path for item in check_.undecided})) or "a caught file"
        # A refused content is said once per repository: a to-do already open for
        # every content here (another ref carried it first) is named, not repeated.
        ids = [int(row["id"]) for row in _repo_tasks(conn, task["repo_id"])]
        said = _facts(conn, ids).said
        known_todos = {said.get((item.path, item.blob)) for item in check_.undecided}
        if check_.undecided and None not in known_todos and len(known_todos) == 1:
            noticed.todo_id = known_todos.pop()
        else:
            noticed.todo_id = _rotation_todo(conn, task, where, tip, files)
        todo = f" (to-do #{noticed.todo_id})" if noticed.todo_id else ""
        noticed.line = (
            f"{moved}. It holds what the secret and size gate refuses ({files}), and that "
            f"content is already on the forge, in {where} at {tip[:8]}: treat any secret in "
            f"it as leaked and rotate it{todo}; removing the commit does not take it back"
            f"\n{check_.refusal}"
        )
    elif budget.out() and (check_.refusal or not _present(worktree, tip)):
        # The budget was spent before the gate read it: owed, as a forge that could
        # not be read leaves it, and the next check makes it.
        _owe(conn, task, remote, _ran_out(budget, f"the gate read {tip[:8]}"), tip=tip)
        return None, True
    elif check_.refusal or not _present(worktree, tip):
        # Not read, so not recorded: the check stays owed, and mm's own push and
        # delivery of the branch wait for it.
        noticed.gate = "unchecked"
        noticed.refusal = check_.refusal or f"{tip[:8]} could not be fetched to read"
        noticed.line = (
            f"{moved}; the secret and size gate could not read it ({noticed.refusal}). The "
            "content is on the forge unread: the check is owed, and mm does not push or "
            "deliver the branch until it is made"
        )
        _owe(conn, task, remote, f"the gate could not read {tip[:8]}", tip=tip)
        return noticed, True
    else:
        noticed.line = f"{moved}; the secret and size gate found nothing in it"
    store.append_event(
        conn,
        kind=noticed.kind,
        payload={
            "task_id": task_id,
            "branch": branch,
            "remote": remote,
            "tip": tip,
            "commits": commits,
            "in_history": in_history,
            "by_worker": noticed.by_worker,
            "gate": noticed.gate,
            "refusal": noticed.refusal,
            "refused_items": [
                {"path": item.path, "blob": item.blob}
                for item in (check_.undecided if noticed.gate == "refused" else {})
            ],
            "todo_id": noticed.todo_id,
            "summary": noticed.line.split("\n", 1)[0],
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    return noticed, True


def check_all(
    conn,
    task_id: int,
    *,
    launch_refs: RefsRead | None = None,
    during_turn: bool | None = None,
    budget: time_budget.Budget | None = None,
) -> Checked:
    """Did anything move on the forge outside mm? One read of every ref, judged.

    The task's branch: a tip mm did not record (its own push or the intent to make
    it, a delivery, a confirmed update, a cascade, one already gated) is fetched
    and gated, whoever put it there. Once the gate has read it, one event records
    it, which makes it a recorded tip: it is not gated twice. The event is
    ``worker_pushed`` only when the commits are this worker's own (in its history,
    and not fetched from the forge after someone else pushed them),
    ``branch_moved_outside_mm`` otherwise. A tip the gate cannot read leaves the
    check owed, unrecorded, and stops the turn (:func:`before_push`).

    Every other ref (another branch, a tag): compared with ``launch_refs``, the
    read the runner made as the worker launched, or else the last read mm kept
    (:func:`_judge_refs`). ``during_turn`` (by default: whether ``launch_refs`` is
    given) says the compare spans a worker's turn, so what moved may be fetched to
    be read; a check made between turns (before mm's push, at delivery) reads only
    what the slot holds.

    The route to the forge is compared with the one mm recorded first: a slot that
    resolves it elsewhere is not followed (one event, and the turn stops). A forge
    that cannot be read leaves the check owed.

    All of it runs inside one time budget (``budget``; by default a fresh one of
    the repository's, :func:`budget_for`), counted only while this runs, and every
    git command in it gets the smaller of its own limit and what is left.
    When it is spent the check ends: the task's branch is judged first, and only a
    branch it did not reach leaves the check owed (holding mm's push and delivery
    of it); other refs it did not reach are left unexamined (:data:`TIME_RAN_OUT`),
    hold nothing, and the next check goes on from there.
    """
    task = store.get_task(conn, task_id)
    if task is None:
        return Checked()
    worktree, branch = task["worktree_path"], task["branch"]
    if not worktree or not branch or not os.path.isdir(worktree):
        return Checked()
    if budget is None:
        budget = budget_for(conn, task)
    with budget.running():
        return _check_all(conn, task, launch_refs, during_turn, budget)


def _check_all(
    conn,
    task,
    launch_refs: RefsRead | None,
    during_turn: bool | None,
    budget: time_budget.Budget,
) -> Checked:
    task_id = int(task["id"])
    worktree, branch = task["worktree_path"], task["branch"]
    remote, refused = remote_for(conn, task)
    if remote is None:
        return Checked(
            branch=Noticed(
                task_id=task_id, branch=branch, remote="", tip="", gate="route", line=refused or ""
            )
        )
    refs = forge_refs(worktree, remote)
    if refs is None:
        why = (
            _ran_out(budget, "the forge's refs were read")
            if budget.out()
            else "ls-remote failed or timed out"
        )
        _owe(conn, task, remote, why)
        if launch_refs is not None:
            # The turn keeps its launch read: the next read that succeeds is
            # compared against it as this turn's own, with the fetch.
            keep_refs(conn, task, launch_refs, at="launch")
        return Checked()
    was_owed = owed(conn, task_id)
    noticed, new = _judge_branch(
        conn, task, remote, refs.get(f"refs/heads/{branch}", ""), refs, budget
    )
    baseline, lost = (launch_refs, None) if launch_refs is not None else _kept(conn, task_id)
    if during_turn is None:
        during_turn = launch_refs is not None or (baseline is not None and baseline.turn)
    others: list[Noticed] = []
    if baseline is None:
        _uncompared(conn, task, lost)
        keep_refs(conn, task, RefsRead.first_read(refs), at="check")
    else:
        _kept_read, others = _compare_and_keep(
            conn, task, remote, refs, baseline, at="check", during_turn=during_turn, budget=budget
        )
    if was_owed and not new:
        _settle(conn, task, refs.get(f"refs/heads/{branch}", ""))
    return Checked(branch=noticed, refs=others)


def check(conn, task_id: int) -> Noticed | None:
    """:func:`check_all`'s answer for the task's branch (other refs are judged too)."""
    return check_all(conn, task_id).branch


def notice(conn, task_id: int) -> Noticed | None:
    """Did this worker push its branch itself? :func:`check`, when the commits are its own.

    The check runs either way, and gates and records whatever moved the branch;
    only a move the worker's own history explains comes back.
    """
    checked = check(conn, task_id)
    return checked if checked is not None and checked.by_worker else None


def before_push(conn, task, *, budget: time_budget.Budget | None = None) -> Noticed | None:
    """Before mm pushes the task's branch: a check left owed is made first.

    Otherwise mm's push would move the branch over what the forge holds now, and
    that tip would never be compared with what mm recorded. A check that is still
    owed afterwards (the forge or a tip could not be read again, or ``budget`` is
    spent) holds the push, however many times it fails: what comes back stops it.
    ``budget`` is the end of a turn's own, shared with its check; any other push
    (delivery, a later push by mm) gets a fresh one.
    """
    task_id = int(task["id"])
    if not owed(conn, task_id):
        return None
    made = check_all(conn, task_id, budget=budget)
    # Another ref holds mm's push only for a refused file the worker's own commits
    # put on the forge; one the gate could not read holds nothing (it is in view
    # until a check reads it).
    stopping = [n for n in made.stopping() if not n.ref or n.gate == "refused"]
    if stopping:
        return stopping[0]
    held = _owed_row(conn, task_id)
    if held is None:
        return made.branch
    try:
        said = json.loads(held["payload"]).get("summary") or ""
    except (TypeError, ValueError):
        said = ""
    return Noticed(
        task_id=task_id,
        branch=task["branch"] or "",
        remote="",
        tip="",
        gate="owed",
        line=said or f"the forge check of task {task_id}'s branch is owed; mm does not push it",
    )


def _rotation_todo(
    conn, task, where: str, tip: str, files: str, *, what: str = "branch"
) -> int | None:
    from middle_manager import board

    if what == "branch":
        text = (
            f"ROTATE: task {task['id']}'s branch {where} moved on the forge outside mm, to "
            f"{tip[:8]}, and it holds {files}, which the secret and size gate refuses. The "
            "content is on the forge: rotate every secret in it, then decide what happens to "
            "the branch."
        )
        owner = {"run_id": task["run_id"], "task_id": task["id"]}
    else:
        # A fact about the repository, worded for the ref: no task owns it.
        text = (
            f"ROTATE: {where} (repository {_repo_name(conn, task['repo_id'])}) moved on the "
            f"forge outside mm, to {tip[:8]}, and it holds {files}, which the secret and size "
            "gate refuses. The content is on the forge: if it is a secret, rotate it, then "
            "decide what happens to the ref."
        )
        owner = {"run_id": None, "task_id": None}
    try:
        return board.add(text, conn=conn, **owner)
    except Exception:  # noqa: BLE001 - the event and the stopped turn still say it
        return None


def _said_once(kind: str, payload: dict) -> bool:
    """A clean move of commits not in the worker's history (a cascade, a person's push):
    one event and one heartbeat line, nothing that waits for a person."""
    return (
        kind == BRANCH_MOVED and payload.get("gate") == "clean" and not payload.get("in_history")
    ) or (kind == REFS_UNEXAMINED and bool(payload.get("quiet")))


def news_since(conn, since: int, *, upto: int) -> list[str]:
    """The heartbeat's lines for the moves and route changes recorded in ``(since, upto]``.

    Each event is said on exactly one tick. What waits for a person stays in
    `mm status` and `mm health` too; a clean move outside the worker's history is
    said here only.
    """
    marks = ",".join("?" for _ in REPORTED)
    rows = conn.execute(
        f"SELECT kind, task_id, payload FROM events WHERE id > ? AND id <= ? "
        f"AND kind IN ({marks}) ORDER BY id",
        (since, upto, *REPORTED),
    ).fetchall()
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        summary = str(payload.get("summary") or "").rstrip(". ")
        if not summary:
            continue
        heading = _HEADINGS.get(row["kind"], "worker push")
        tail = "" if _said_once(row["kind"], payload) else f" (`{_seen_command(payload, row)}`)"
        out.append(f"{heading}: {summary}{tail}")
    return out


def _repo_fact(payload: dict) -> bool:
    """A fact about the repository (a refused file on another ref): acknowledged for it."""
    return payload.get("for") == "repository" and payload.get("repo_id") is not None


def _seen_command(payload: dict, row) -> str:
    return f"mm task seen-push {row['task_id']}" + (
        " (for the repository)" if _repo_fact(payload) else ""
    )


def unseen(conn) -> list[dict]:
    """Every reported event no later ``worker_push_seen`` covers.

    A task's own event is covered by a later one of that task; a fact about the
    repository by a later one of any task of that repository. A repository's
    not-keeping-up line also clears once its unexamined record empties.
    """
    marks = ",".join("?" for _ in REPORTED)
    rows = conn.execute(
        f"SELECT id, kind, task_id, payload, created_at FROM events WHERE kind IN ({marks}) "
        "ORDER BY id",
        (*REPORTED,),
    ).fetchall()
    if not rows:
        return []
    seen_task: dict[int, int] = {}
    seen_repo: dict[int, int] = {}
    for row in conn.execute(
        "SELECT id, task_id, payload FROM events WHERE kind = ? ORDER BY id", (WORKER_PUSH_SEEN,)
    ).fetchall():
        if row["task_id"] is not None:
            seen_task[int(row["task_id"])] = int(row["id"])
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            repo_id = json.loads(row["payload"]).get("repo_id")
            if repo_id is not None:
                seen_repo[int(repo_id)] = int(row["id"])
    emptied: dict[int, int] = {}
    for row in conn.execute(
        "SELECT id, payload FROM events WHERE kind = ? ORDER BY id", (REFS_UNEXAMINED_SETTLED,)
    ).fetchall():
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            repo_id = json.loads(row["payload"]).get("repo_id")
            if repo_id is not None:
                emptied[int(repo_id)] = int(row["id"])
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict) or _said_once(row["kind"], payload):
            continue
        if (
            row["kind"] == FORGE_CHECK_BEHIND
            and emptied.get(int(payload["repo_id"]), 0) > row["id"]
        ):
            continue
        if _repo_fact(payload):
            if seen_repo.get(int(payload["repo_id"]), 0) > row["id"]:
                continue
        elif row["task_id"] is not None and seen_task.get(int(row["task_id"]), 0) > row["id"]:
            continue
        out.append(
            {
                "event_id": row["id"],
                "kind": row["kind"],
                "task_id": row["task_id"],
                "repo_id": payload.get("repo_id") if _repo_fact(payload) else None,
                "at": row["created_at"],
                "gate": payload.get("gate"),
                "summary": payload.get("summary") or "",
                "todo_id": payload.get("todo_id"),
            }
        )
    return out


_HEADINGS = {
    WORKER_PUSHED: "worker push",
    BRANCH_MOVED: "branch moved outside mm",
    CONFIG_CHANGED: "worker git configuration",
    FORGE_ROUTE_CHANGED: "forge route changed",
    REF_MOVED: "forge ref moved outside mm",
    REFS_UNCOMPARED: "forge refs not compared",
    REFS_UNEXAMINED: "forge refs not examined",
    FORGE_CHECK_BEHIND: "forge check not keeping up",
}


def describe_unseen(entry: dict) -> str:
    summary = entry["summary"].rstrip(". ")
    todo = entry.get("todo_id")
    rotate = f" Rotation: to-do #{todo}." if todo and f"to-do #{todo}" not in summary else ""
    heading = _HEADINGS.get(entry.get("kind") or WORKER_PUSHED, "worker push")
    scope = " (it covers the repository)" if entry.get("repo_id") is not None else ""
    return (
        f"{heading}: {summary}.{rotate} `mm task seen-push {entry['task_id']}`{scope} once you "
        "have looked"
    )


def mark_seen(conn, task_id: int) -> int:
    """Record that a person has seen the task's reported events; returns how many."""
    task = store.get_task(conn, task_id)
    repo_id = task["repo_id"] if task is not None else None
    count = sum(
        1
        for entry in unseen(conn)
        if (entry["task_id"] == task_id and entry.get("repo_id") is None)
        or (repo_id is not None and entry.get("repo_id") == repo_id)
    )
    if count:
        store.append_event(
            conn,
            kind=WORKER_PUSH_SEEN,
            payload={
                "task_id": task_id,
                "repo_id": repo_id,
                "seen": count,
                "summary": (
                    f"a person has seen what moved task {task_id}'s branch outside mm, or "
                    "changed its worker's git configuration"
                ),
            },
            run_id=task["run_id"] if task is not None else None,
            task_id=task_id,
        )
    return count
