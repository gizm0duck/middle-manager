"""A worker's git refuses to push, and a push that gets through is seen in the same turn.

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
   or another ``GIT_CONFIG_GLOBAL``. A remote with its own ``pushurl`` in the
   repository's configuration is not covered either, because git applies no push
   rewrite to it.

2. **The end of every turn reads the branch on the forge** (:func:`notice`). A
   tip mm did not push and that came from the worker's own worktree is recorded
   as a ``worker_pushed`` event naming the commits, the secret and size gate runs
   over it then and there, and ``mm status`` and ``mm health`` show it until a
   person runs ``mm task seen-push``. A secret found there is already on the
   forge: the turn stops, the line says to rotate it, and a to-do is opened.
"""

from __future__ import annotations

import contextlib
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

#: A worker pushed its branch itself (:func:`notice`).
WORKER_PUSHED = "worker_pushed"
#: A person has seen a task's ``worker_pushed`` events (`mm task seen-push`).
WORKER_PUSH_SEEN = "worker_push_seen"

#: The events whose commit is a tip of the task's branch that mm knows how it got
#: there: its own push, a delivery, a move onto a cascade, a push already reported.
_KNOWN_TIPS = {
    "pushed_by_manager": "head_sha",
    "delivered": "head_sha",
    "worktree_cascaded": "to",
    WORKER_PUSHED: "tip",
}

#: At most this many commits are named in one event.
_COMMITS_NAMED = 20

_GIT_SECONDS = 30


def config_dir() -> Path:
    from middle_manager.paths import mm_home

    return mm_home() / "run" / "worker-git"


def config_path(task_id: int | None) -> Path:
    return config_dir() / (
        f"task-{task_id}.gitconfig" if task_id is not None else "worker.gitconfig"
    )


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


def write_config(env: dict[str, str], task_id: int | None, worktree: str | None) -> Path:
    """Write a worker's git configuration and return its path. Raises ``OSError``."""
    path = config_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(render(env, task_id, worktree), encoding="utf-8")
    os.replace(tmp, path)
    return path


def holds_rule(path: Path) -> bool:
    """Whether ``path`` rewrites every push URL (the empty prefix) to the helper."""
    try:
        proc = git_door.run(
            ["config", "--file", str(path), "--get-all", RULE_KEY],
            cwd=None,
            timeout=_GIT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and "" in proc.stdout.split("\n")


def guard_status() -> dict:
    """Is the guard in force for workers? For `mm doctor` and `mm health`.

    Writes the configuration a launch without a task gets, reads its rule back,
    and looks for the helper program.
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
        problem = f"the configuration cannot be written under {config_dir()}: {exc}"
    if written and not helper_found:
        problem = (
            f"{helper} is missing or not executable: a worker's push still fails, but "
            "git says only that the helper is missing, not what to do"
        )
    return {
        "in_force": written,
        "config_written": written,
        "config_dir": str(config_dir()),
        "helper": str(helper),
        "helper_found": helper_found,
        "problem": problem,
    }


def describe_guard(status: dict) -> str:
    if status["in_force"] and status["helper_found"]:
        return (
            "worker push guard: in force — a worker's git refuses every push (its own "
            f"configuration under {status['config_dir']}); a deliberate way around it is "
            "caught at the end of the turn"
        )
    if status["in_force"]:
        return f"worker push guard: in force, with a problem — {status['problem']}"
    return (
        f"worker push guard: NOT in force — {status['problem']}; a worker's own push is "
        "caught only at the end of its turn"
    )


# --------------------------------------------------------------------------- #
# The end of a turn
# --------------------------------------------------------------------------- #


@dataclass
class Noticed:
    """A tip of the task's branch on the forge that the worker pushed itself."""

    task_id: int
    branch: str
    remote: str
    tip: str
    commits: list[dict] = field(default_factory=list)
    #: ``clean``, ``refused`` (the gate caught a file) or ``unchecked``.
    gate: str = "clean"
    refusal: str | None = None
    todo_id: int | None = None
    line: str = ""

    @property
    def stops_turn(self) -> bool:
        return self.gate == "refused"


def known_tips(conn, task_id: int) -> set[str]:
    marks = ",".join("?" for _ in _KNOWN_TIPS)
    rows = conn.execute(
        f"SELECT kind, payload FROM events WHERE task_id = ? AND kind IN ({marks})",
        (task_id, *_KNOWN_TIPS),
    ).fetchall()
    import json

    tips: set[str] = set()
    for row in rows:
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            sha = json.loads(row["payload"]).get(_KNOWN_TIPS[row["kind"]])
            if sha:
                tips.add(str(sha))
    return tips


def _git(worktree: str, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return git_door.run([*args], cwd=worktree, timeout=_GIT_SECONDS)
    except subprocess.TimeoutExpired:
        return None


def _from_this_worktree(worktree: str, tip: str) -> bool:
    """Whether ``tip`` is a commit this worktree made or stood on: the worker's push.

    A tip someone else put there (a stack cascade, a branch update on the forge,
    a person) is not in this worktree's history: a cascade mm moved the worktree
    onto is a known tip already.
    """
    present = _git(worktree, "cat-file", "-e", f"{tip}^{{commit}}")
    if present is None or present.returncode != 0:
        return False
    ancestor = _git(worktree, "merge-base", "--is-ancestor", tip, "HEAD")
    if ancestor is not None and ancestor.returncode == 0:
        return True
    walked = _git(worktree, "reflog", "show", "--format=%H", "HEAD")
    return walked is not None and walked.returncode == 0 and tip in walked.stdout.split()


def _commits(worktree: str, tip: str, known: set[str], remote: str, default: str) -> list[dict]:
    exclude = [
        sha
        for sha in sorted(known)
        if (p := _git(worktree, "cat-file", "-e", sha)) and p.returncode == 0
    ]
    tracking = f"refs/remotes/{remote}/{default}"
    has = _git(worktree, "rev-parse", "--verify", "--quiet", tracking)
    if has is not None and has.returncode == 0:
        exclude.append(tracking)
    proc = _git(
        worktree,
        "log",
        f"--max-count={_COMMITS_NAMED}",
        "--format=%H %s",
        tip,
        *(["--not", *exclude] if exclude else []),
    )
    if proc is None or proc.returncode != 0:
        return [{"sha": tip, "subject": ""}]
    out = []
    for line in proc.stdout.splitlines():
        sha, _, subject = line.partition(" ")
        if sha:
            out.append({"sha": sha, "subject": subject})
    return out or [{"sha": tip, "subject": ""}]


def notice(conn, task_id: int) -> Noticed | None:
    """At the end of a turn: did the worker push its branch itself? Gate it if so.

    Reads the branch's tip from the forge (``ls-remote``, never a local ref). A
    tip mm knows (its own push, a delivery, a cascade, one already reported) is
    nothing new. Any other tip that the worktree made or stood on is the worker's
    push: one ``worker_pushed`` event names its commits, and the secret and size
    gate runs over it now. A forge that cannot be read, or a branch it does not
    have, says nothing here; the next push and delivery ask again.
    """
    from middle_manager import file_gate, repos, stacks, turn_end

    task = store.get_task(conn, task_id)
    if task is None:
        return None
    worktree, branch = task["worktree_path"], task["branch"]
    if not worktree or not branch or not os.path.isdir(worktree):
        return None
    remote = stacks.push_remote(conn, task)
    tip = turn_end._remote_tip(worktree, remote, branch)
    if not tip:
        return None
    known = known_tips(conn, task_id)
    if tip in known or not _from_this_worktree(worktree, tip):
        return None
    default = repos.recorded_default_branch(conn, task["repo_id"])
    commits = _commits(worktree, tip, known, remote, default)
    check = file_gate.check_task_push(conn, task, worktree=worktree, remote=remote, head=tip)
    noticed = Noticed(task_id=task_id, branch=branch, remote=remote, tip=tip, commits=commits)
    where = f"{remote}/{branch}"
    pushed = (
        f"task {task_id}'s worker pushed {where} itself, to {tip[:8]} "
        f"({len(commits)}{'+' if len(commits) >= _COMMITS_NAMED else ''} commit(s) mm did not "
        "push)"
    )
    if check.refusal and check.caught:
        noticed.gate, noticed.refusal = "refused", check.refusal
        files = ", ".join(sorted({item.path for item in check.undecided})) or "a caught file"
        noticed.todo_id = _rotation_todo(conn, task, where, tip, files)
        noticed.line = (
            f"{pushed}, and it holds what the secret and size gate refuses ({files}). That "
            f"content is already on the forge, in {where} at {tip[:8]}: treat any secret in it "
            f"as leaked and rotate it (to-do #{noticed.todo_id}); removing the commit does not "
            f"take it back.\n{check.refusal}"
        )
    elif check.refusal:
        noticed.gate, noticed.refusal = "unchecked", check.refusal
        noticed.line = (
            f"{pushed}; the secret and size gate could not check it ({check.refusal}), and "
            "delivery checks it again"
        )
    else:
        noticed.line = f"{pushed}; the secret and size gate found nothing in it"
    store.append_event(
        conn,
        kind=WORKER_PUSHED,
        payload={
            "task_id": task_id,
            "branch": branch,
            "remote": remote,
            "tip": tip,
            "commits": commits,
            "gate": noticed.gate,
            "refusal": noticed.refusal,
            "todo_id": noticed.todo_id,
            "summary": noticed.line.split("\n", 1)[0],
        },
        run_id=task["run_id"],
        task_id=task_id,
    )
    return noticed


def _rotation_todo(conn, task, where: str, tip: str, files: str) -> int | None:
    from middle_manager import board

    text = (
        f"ROTATE: task {task['id']}'s worker pushed {where} itself, at {tip[:8]}, and it holds "
        f"{files}, which the secret and size gate refuses. The content is on the forge: "
        "rotate every secret in it, then decide what happens to the branch."
    )
    try:
        return board.add(text, run_id=task["run_id"], task_id=task["id"], conn=conn)
    except Exception:  # noqa: BLE001 - the event and the stopped turn still say it
        return None


def unseen(conn) -> list[dict]:
    """Every ``worker_pushed`` event no later ``worker_push_seen`` of its task covers."""
    import json

    rows = conn.execute(
        """
        SELECT e.id, e.task_id, e.payload, e.created_at FROM events e
        WHERE e.kind = ?
          AND NOT EXISTS (
            SELECT 1 FROM events s
            WHERE s.kind = ? AND s.task_id = e.task_id AND s.id > e.id
          )
        ORDER BY e.id
        """,
        (WORKER_PUSHED, WORKER_PUSH_SEEN),
    ).fetchall()
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        out.append(
            {
                "event_id": row["id"],
                "task_id": row["task_id"],
                "at": row["created_at"],
                "gate": payload.get("gate"),
                "summary": payload.get("summary") or "",
                "todo_id": payload.get("todo_id"),
            }
        )
    return out


def describe_unseen(entry: dict) -> str:
    rotate = f" Rotation: to-do #{entry['todo_id']}." if entry.get("todo_id") else ""
    return (
        f"worker push: {entry['summary']}.{rotate} `mm task seen-push {entry['task_id']}` "
        "once you have looked"
    )


def mark_seen(conn, task_id: int) -> int:
    """Record that a person has seen the task's worker pushes; returns how many."""
    count = sum(1 for entry in unseen(conn) if entry["task_id"] == task_id)
    if count:
        task = store.get_task(conn, task_id)
        store.append_event(
            conn,
            kind=WORKER_PUSH_SEEN,
            payload={
                "task_id": task_id,
                "seen": count,
                "summary": f"a person has seen what task {task_id}'s worker pushed itself",
            },
            run_id=task["run_id"] if task is not None else None,
            task_id=task_id,
        )
    return count
