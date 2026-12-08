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

   What it does not see: a push to another branch name or a tag, a push to
   another repository, and a secret pushed and then covered by a clean force-push
   inside one turn (the forge is read once, at the turn's end).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from middle_manager import git_door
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

#: What `mm status` and `mm health` show until `mm task seen-push` (a clean move
#: of commits not in the worker's history is left to the heartbeat's one line).
REPORTED = (WORKER_PUSHED, BRANCH_MOVED, CONFIG_CHANGED, FORGE_ROUTE_CHANGED)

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
    for each in (path, digest_path(path), side_path(task_id)):
        with contextlib.suppress(OSError):
            each.unlink()
    task = store.get_task(conn, task_id)
    worktree = task["worktree_path"] if task is not None else None
    if worktree and os.path.isdir(worktree):
        with contextlib.suppress(Exception):
            for ref in (_forge_ref(task_id), f"{_forge_ref(task_id)}-default"):
                _git(worktree, "update-ref", "-d", ref)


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
                f"SELECT DISTINCT e.task_id FROM events e JOIN tasks t ON t.id = e.task_id "
                f"WHERE e.kind = ? AND t.status NOT IN ({marks})",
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
    """A tip of the task's branch on the forge that mm did not put there, gated."""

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

    @property
    def kind(self) -> str:
        return WORKER_PUSHED if self.by_worker else BRANCH_MOVED

    @property
    def stops_turn(self) -> bool:
        return self.gate != "clean"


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
    """Every task whose forge check is owed, for `mm status`, `mm health` and the heartbeat."""
    rows = conn.execute(
        "SELECT DISTINCT task_id FROM events WHERE kind = ? AND task_id IS NOT NULL",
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
    return out


def describe_owed(entry: dict) -> str:
    summary = entry["summary"].rstrip(". ")
    return f"forge check owed: {summary} (since {entry['since']})"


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
    try:
        return git_door.run([*args], cwd=worktree, timeout=_GIT_SECONDS, errors="replace")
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


def check(conn, task_id: int) -> Noticed | None:
    """Did the task's branch move on the forge outside mm? Gate it if so, whoever moved it.

    Reads the branch's tip from the forge (``ls-remote``, never a local ref), after
    comparing the slot's route to it with the forge mm recorded: a slot that
    resolves it elsewhere is not followed (one event, and the turn stops). A tip mm
    recorded in the database (its own push or the intent to make it, a delivery, a
    confirmed update, a cascade, one already gated) is nothing new. Any other tip
    is fetched and the secret and size gate runs over it. Once the gate has read
    it, one event records it, which makes it a recorded tip: it is not gated
    twice. The event is ``worker_pushed`` only when the commits are this worker's
    own (in its history, and not fetched from the forge after someone else pushed
    them), ``branch_moved_outside_mm`` otherwise; either way it states that the
    branch moved outside mm. A forge that cannot be read leaves the check owed and
    returns None; a tip the gate cannot read leaves it owed too, unrecorded, and
    stops the turn (:func:`before_push`).
    """
    from middle_manager import file_gate, repos, turn_end

    task = store.get_task(conn, task_id)
    if task is None:
        return None
    worktree, branch = task["worktree_path"], task["branch"]
    if not worktree or not branch or not os.path.isdir(worktree):
        return None
    remote, refused = remote_for(conn, task)
    if remote is None:
        return Noticed(
            task_id=task_id, branch=branch, remote="", tip="", gate="route", line=refused or ""
        )
    tip = turn_end._remote_tip(worktree, remote, branch)
    if tip is None:
        _owe(conn, task, remote, "ls-remote failed or timed out")
        return None
    was_owed = owed(conn, task_id)
    known = known_tips(conn, task_id)
    if not tip or tip in known:
        if was_owed:
            _settle(conn, task, tip)
        return None
    # The commits named are counted from the forge's default branch, read here
    # (only when the branch moved) and fetched with the tip when the slot lacks it.
    default = repos.recorded_default_branch(conn, task["repo_id"])
    default_tip = turn_end._remote_tip(worktree, remote, default) if default else None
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
    check_ = file_gate.check_task_push(conn, task, worktree=worktree, remote=remote, head=tip)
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
        noticed.todo_id = _rotation_todo(conn, task, where, tip, files)
        todo = f" (to-do #{noticed.todo_id})" if noticed.todo_id else ""
        noticed.line = (
            f"{moved}. It holds what the secret and size gate refuses ({files}), and that "
            f"content is already on the forge, in {where} at {tip[:8]}: treat any secret in "
            f"it as leaked and rotate it{todo}; removing the commit does not take it back"
            f"\n{check_.refusal}"
        )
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
        return noticed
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
            "todo_id": noticed.todo_id,
            "summary": noticed.line.split("\n", 1)[0],
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    return noticed


def notice(conn, task_id: int) -> Noticed | None:
    """Did this worker push its branch itself? :func:`check`, when the commits are its own.

    The check runs either way, and gates and records whatever moved the branch;
    only a move the worker's own history explains comes back.
    """
    checked = check(conn, task_id)
    return checked if checked is not None and checked.by_worker else None


def before_push(conn, task) -> Noticed | None:
    """Before mm pushes the task's branch: a check left owed is made first.

    Otherwise mm's push would move the branch over what the forge holds now, and
    that tip would never be compared with what mm recorded. A check that is still
    owed afterwards (the forge or its tip could not be read again) holds the push,
    however many times it fails: what comes back stops it.
    """
    task_id = int(task["id"])
    if not owed(conn, task_id):
        return None
    made = check(conn, task_id)
    if made is not None and made.stops_turn:
        return made
    held = _owed_row(conn, task_id)
    if held is None:
        return made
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


def _rotation_todo(conn, task, where: str, tip: str, files: str) -> int | None:
    from middle_manager import board

    text = (
        f"ROTATE: task {task['id']}'s branch {where} moved on the forge outside mm, to "
        f"{tip[:8]}, and it holds {files}, which the secret and size gate refuses. The "
        "content is on the forge: rotate every secret in it, then decide what happens to "
        "the branch."
    )
    try:
        return board.add(text, run_id=task["run_id"], task_id=task["id"], conn=conn)
    except Exception:  # noqa: BLE001 - the event and the stopped turn still say it
        return None


def _said_once(kind: str, payload: dict) -> bool:
    """A clean move of commits not in the worker's history (a cascade, a person's push):
    one event and one heartbeat line, nothing that waits for a person."""
    return kind == BRANCH_MOVED and payload.get("gate") == "clean" and not payload.get("in_history")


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
        tail = (
            "" if _said_once(row["kind"], payload) else f" (`mm task seen-push {row['task_id']}`)"
        )
        out.append(f"{heading}: {summary}{tail}")
    return out


def unseen(conn) -> list[dict]:
    """Every reported event no later ``worker_push_seen`` of its task covers."""
    marks = ",".join("?" for _ in REPORTED)
    rows = conn.execute(
        f"""
        SELECT e.id, e.kind, e.task_id, e.payload, e.created_at FROM events e
        WHERE e.kind IN ({marks})
          AND NOT EXISTS (
            SELECT 1 FROM events s
            WHERE s.kind = ? AND s.task_id = e.task_id AND s.id > e.id
          )
        ORDER BY e.id
        """,
        (*REPORTED, WORKER_PUSH_SEEN),
    ).fetchall()
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        if _said_once(row["kind"], payload):
            continue
        out.append(
            {
                "event_id": row["id"],
                "kind": row["kind"],
                "task_id": row["task_id"],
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
}


def describe_unseen(entry: dict) -> str:
    summary = entry["summary"].rstrip(". ")
    todo = entry.get("todo_id")
    rotate = f" Rotation: to-do #{todo}." if todo and f"to-do #{todo}" not in summary else ""
    heading = _HEADINGS.get(entry.get("kind") or WORKER_PUSHED, "worker push")
    return (
        f"{heading}: {summary}.{rotate} `mm task seen-push {entry['task_id']}` once you have looked"
    )


def mark_seen(conn, task_id: int) -> int:
    """Record that a person has seen the task's reported events; returns how many."""
    count = sum(1 for entry in unseen(conn) if entry["task_id"] == task_id)
    if count:
        task = store.get_task(conn, task_id)
        store.append_event(
            conn,
            kind=WORKER_PUSH_SEEN,
            payload={
                "task_id": task_id,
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
