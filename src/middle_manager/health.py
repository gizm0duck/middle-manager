"""Worker health: is every in-flight team member alive, and have we heard from them?

The runner already records everything a worker says (every stream event lands in the
``events`` table) and the pid of its process. Health turns that into a verdict per
in-flight task without a model call:

- ``alive``  — process up and it spoke within the quiet threshold;
- ``quiet``  — process up but silent for longer than the threshold (probably stuck:
  a hung tool, a wedged prompt, a worker waiting on something nobody will give it).
  Silence is awake time: a machine's sleep is not silence (see ``awake.py``);
- ``dead``   — no live runner process for an in-flight task (crash, kill, machine
  restart) — ``mm reconcile`` turns this into ``needs_recovery``.

The supervisor polls this on its maintenance tick and raises an actionable
``worker_quiet`` event the first time a worker goes quiet (and again only after it
has been heard from and gone quiet a second time), so ``mm run`` / ``mm wait`` surface
it like any other actionable moment. ``mm health`` prints the same view on demand.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import tomllib
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from middle_manager import compose, git_door, process_group
from middle_manager.companions import companion_bin
from middle_manager.state import init_db, store

IN_FLIGHT = ("requested", "in_progress")
DEFAULT_QUIET_MINUTES = 15
DEFAULT_PLAN_MINUTES = 10
TREEHOUSE_DEFAULT_MAX_TREES = 16


class DispatchHealthError(Exception):
    """A dispatch was refused before a task or lease was created."""


def _health_policy():
    from middle_manager.config import HealthPolicy, load_config

    try:
        return load_config().health
    except Exception:  # noqa: BLE001 - health also runs before setup
        return HealthPolicy()


def _usage_policy():
    from middle_manager.config import UsagePolicy, load_config

    try:
        return load_config().usage
    except Exception:  # noqa: BLE001 - advisories also run before setup
        return UsagePolicy()


#: How long ``treehouse status`` may take when a dispatch or ``mm health`` reads the pool.
TREEHOUSE_STATUS_SECONDS = 30


def _run_treehouse_status(cwd: str | None) -> tuple[int, str]:
    tool = companion_bin("treehouse")
    if tool is None:
        return 127, ""
    try:
        # treehouse runs git: in a group of its own, stopped whole at the limit.
        proc = process_group.run(
            [tool, "status", "--json"], cwd=cwd, timeout=TREEHOUSE_STATUS_SECONDS
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return proc.returncode, proc.stdout


def _treehouse_max_trees(cwd: str | None) -> int | None:
    """Load the same repo/user config precedence used by Treehouse itself.

    Treehouse finds the repository root with ``git rev-parse --show-toplevel``.
    A repo-local ``treehouse.toml`` owns ``max_trees`` when present; otherwise
    ``~/.config/treehouse/config.toml`` may supply it. Both files decode over
    Treehouse's built-in default of 16. An unreadable or malformed selected
    config is unknown rather than a reason to close the dispatch gate.
    """
    if not cwd:
        return None
    # Finding the top level from wherever ``cwd`` is, as treehouse itself does.
    root = git_door.run(["rev-parse", "--show-toplevel"], cwd=cwd, ceiling=False)
    if root.returncode != 0 or not root.stdout.strip():
        return None
    repo_config = Path(root.stdout.strip()) / "treehouse.toml"
    user_config = Path.home() / ".config" / "treehouse" / "config.toml"
    selected = repo_config if repo_config.exists() else user_config
    if not selected.exists():
        return TREEHOUSE_DEFAULT_MAX_TREES
    try:
        data = tomllib.loads(selected.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    value = data.get("max_trees", TREEHOUSE_DEFAULT_MAX_TREES)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def pool_capacity(repo: str | None = None, *, conn: sqlite3.Connection | None = None) -> dict:
    """The selected Treehouse pool's free slots, or an explicit unknown result.

    The git backend creates worktrees on demand and therefore has no fixed slot
    ceiling. Treehouse reports every slot and its state; only literal idle/free
    states count as capacity, so malformed scalar lookalikes cannot open the gate.
    """
    from middle_manager.worktree.lease import resolve_backend

    backend = resolve_backend(None)
    if backend != "treehouse":
        return {"backend": backend, "known": False, "free_slots": None, "total_slots": None}
    conn = conn or init_db()
    cwd = None
    if repo:
        row = store.get_repo(conn, repo)
        cwd = row["local_path"] if row is not None else None
    code, output = _run_treehouse_status(cwd)
    try:
        slots = json.loads(output)
    except (TypeError, ValueError):
        slots = None
    if code != 0 or not isinstance(slots, list):
        return {"backend": backend, "known": False, "free_slots": None, "total_slots": None}
    if any(not isinstance(slot, dict) for slot in slots):
        return {"backend": backend, "known": False, "free_slots": None, "total_slots": None}
    states = [slot.get("status") for slot in slots]
    if any(not isinstance(state, str) for state in states):
        return {"backend": backend, "known": False, "free_slots": None, "total_slots": None}
    max_trees = _treehouse_max_trees(cwd)
    if max_trees is None:
        return {"backend": backend, "known": False, "free_slots": None, "total_slots": None}
    reusable = sum(state.lower() in {"idle", "free", "available"} for state in states)
    growable = max(0, max_trees - len(states))
    return {
        "backend": backend,
        "known": True,
        "free_slots": reusable + growable,
        "total_slots": max_trees,
    }


def _repo_uses_compose(conn: sqlite3.Connection, repo: str | None) -> bool | None:
    if repo is None:
        return None
    row = store.get_repo(conn, repo)
    if row is None:
        return False
    return bool(row["compose_stack"])


def dispatch_snapshot(
    repo: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    stacks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Capacity facts used by both ``mm health`` and the dispatch refusal.

    ``stacks`` is :func:`compose.prunable_stacks` when the caller already asked
    docker (``mm health`` does), so docker is asked once.
    """
    conn = conn or init_db()
    uses_compose = _repo_uses_compose(conn, repo)
    if uses_compose is False:
        stale = None
    else:
        stale = len(stacks if stacks is not None else compose.prunable_stacks(conn))
    return {
        "pool": pool_capacity(repo, conn=conn),
        "stale_stacks": stale,
        "max_stale_stacks": _health_policy().max_stale_stacks,
    }


def require_dispatch_capacity(repo: str | None = None) -> dict[str, Any]:
    """Refuse a dispatch before it creates state when a recoverable resource is full."""
    snapshot = dispatch_snapshot(repo)
    pool = snapshot["pool"]
    if pool["known"] and pool["free_slots"] == 0:
        raise DispatchHealthError(
            "the worktree pool has no free slot; run `mm worktree prune` to reclaim finished "
            "or orphaned worktrees before dispatching"
        )
    stale = snapshot["stale_stacks"]
    ceiling = snapshot["max_stale_stacks"]
    if stale is not None and stale > ceiling:
        raise DispatchHealthError(
            f"{stale} stale compose stacks exceed health.max_stale_stacks={ceiling}; run "
            "`mm task close` for abandoned tasks or `mm worktree prune` to tear finished "
            "task stacks down"
        )
    return snapshot


#: A task whose work is over: an advisory about it is history, not something to act on.
FINISHED_SQL = (
    "(t.status IN ('closed', 'cancelled') OR (t.merged_sha IS NOT NULL AND t.merged_sha != ''))"
)


def usage_advisories(
    conn: sqlite3.Connection | None = None,
    *,
    task_id: int | None = None,
    unfinished: bool = False,
) -> list[dict[str, Any]]:
    """Tasks above the configured task/reviewer input ceiling.

    ``unfinished`` leaves out a closed, cancelled or merged task: the heartbeat and
    ``mm health`` speak about work still open; ``mm status`` lists every one.
    """
    conn = conn or init_db()
    clauses = (["t.id = ?"] if task_id is not None else []) + (
        [f"NOT {FINISHED_SQL}"] if unfinished else []
    )
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params = (task_id,) if task_id is not None else ()
    rows = conn.execute(
        f"""
        SELECT t.id, t.title, t.role, COALESCE(SUM(u.input_tokens), 0) AS input_tokens
        FROM tasks t LEFT JOIN usage u ON u.task_id = t.id
        {where}
        GROUP BY t.id, t.title, t.role ORDER BY t.id
        """,
        params,
    ).fetchall()
    policy = _usage_policy()
    out = []
    for row in rows:
        review = row["role"] == "reviewer"
        ceiling = policy.input_ceiling_per_review if review else policy.input_ceiling_per_task
        used = int(row["input_tokens"])
        if used > ceiling:
            out.append(
                {
                    "task_id": int(row["id"]),
                    "title": row["title"],
                    "role": row["role"],
                    "input_tokens": used,
                    "ceiling": ceiling,
                    "kind": "review" if review else "task",
                }
            )
    return out


#: How many over-ceiling tasks ``mm health`` names, largest first.
HEALTH_ADVISORIES_SHOWN = 5


def describe_usage_summary(advisories: list[dict[str, Any]]) -> list[str]:
    """``mm health``'s usage lines: one count, then the largest few by name."""
    if not advisories:
        return []
    count = len(advisories)
    tasks = "1 unfinished task is" if count == 1 else f"{count} unfinished tasks are"
    largest = sorted(advisories, key=lambda a: -int(a["input_tokens"]))[:HEALTH_ADVISORIES_SHOWN]
    shown = "" if count <= len(largest) else f"; the {len(largest)} largest below"
    lines = [f"usage: {tasks} over the input ceiling{shown} (`mm status` lists them all)"]
    return lines + [describe_usage_advisory(item) for item in largest]


def describe_usage_advisory(entry: dict[str, Any]) -> str:
    return (
        f'usage advisory: task {entry["task_id"]} "{entry["title"]}" used '
        f"{entry['input_tokens']:,} input tokens, above the {entry['kind']} ceiling of "
        f"{entry['ceiling']:,}"
    )


def forge_less_waiting(conn: sqlite3.Connection, repo_id: int) -> list[int]:
    """Delivered tasks of a repository with no merge on record, oldest first."""
    rows = conn.execute(
        "SELECT t.id FROM tasks t WHERE t.repo_id = ? "
        "AND (t.merged_sha IS NULL OR t.merged_sha = '') "
        "AND t.status NOT IN ('closed', 'cancelled') AND (t.status = 'delivered' OR EXISTS "
        "(SELECT 1 FROM events e WHERE e.task_id = t.id AND e.kind = 'delivered')) "
        "ORDER BY t.id",
        (repo_id,),
    ).fetchall()
    return [int(r["id"]) for r in rows]


def repos_without_forge(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Registered repositories with no forge to ask (see ``repos.has_no_forge``).

    Each names its remotes, the delivered tasks that cannot have a merge recorded
    from the forge, and another registration of the same repository that has one.
    """
    from middle_manager import repos

    conn = conn or init_db()
    out = []
    for row in store.list_repos(conn):
        if repos.has_no_forge(row["local_path"], row["forge_url"]):
            out.append(
                {
                    "name": row["name"],
                    "remotes": repos.remote_urls(row["local_path"]),
                    "waiting": forge_less_waiting(conn, int(row["id"])),
                    "registered_as": repos.forge_registration_of(conn, row["name"], row["origin"]),
                }
            )
    return out


#: The most task numbers a forge-less repository's line names.
FORGE_LESS_TASKS_NAMED = 5


def describe_repo_without_forge(
    name: str, waiting: list[int] | None = None, registered_as: str | None = None
) -> str:
    """The cause, what it costs and the fix, for a repository whose pull requests are unread."""
    from middle_manager import repos

    line = f"{name}: origin is a local path, its pull requests cannot be read"
    if waiting:
        named = ", ".join(f"t{t}" for t in waiting[:FORGE_LESS_TASKS_NAMED])
        more = "" if len(waiting) <= FORGE_LESS_TASKS_NAMED else ", ..."
        tasks = "1 delivered task" if len(waiting) == 1 else f"{len(waiting)} delivered tasks"
        line += (
            f"; {tasks} ({named}{more}) cannot have a merge recorded from the forge: "
            "`mm deliver <id> --merged <sha>` records one by hand"
        )
    if registered_as:
        line += f"; {registered_as} registers the same repository from its forge"
    else:
        line += f"; register it from its forge URL (`{repos.REGISTER_FROM_FORGE}`)"
    return line


#: The most task numbers the line about branches waiting on a person names.
UNSETTLED_TASKS_NAMED = 10


def describe_unsettled(task_ids: list[int]) -> str | None:
    """One plain line for tracked branches no tick moves (``watch.unsettled_branches``).

    Never loud: each waits on a person, not on the heartbeat. It says how many, names
    the oldest, and how each is settled. No command lists them, so the ids are named.
    """
    if not task_ids:
        return None
    named = ", ".join(f"t{t}" for t in task_ids[:UNSETTLED_TASKS_NAMED])
    if len(task_ids) > UNSETTLED_TASKS_NAMED:
        named += f" and {len(task_ids) - UNSETTLED_TASKS_NAMED} more"
    count = (
        "1 tracked branch waits" if len(task_ids) == 1 else f"{len(task_ids)} tracked branches wait"
    )
    return (
        f"{count} on a person, not on a tick ({named}): settle each with "
        "`mm deliver <id> --merged <sha>` once it has merged, or "
        '`mm task close <id> --reason "..."`; '
        "a running heartbeat still asks the forge about each"
    )


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def last_heard(conn: sqlite3.Connection, task_id: int) -> datetime | None:
    """When the worker last produced anything — its newest event, else the task row."""
    row = conn.execute(
        "SELECT MAX(created_at) AS at FROM events WHERE task_id = ?", (task_id,)
    ).fetchone()
    heard = _parse(row["at"] if row else None)
    if heard is None:
        task = store.get_task(conn, task_id)
        heard = _parse(task["updated_at"]) if task else None
    return heard


def _latest_runner(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM runners WHERE task_id = ? ORDER BY started_at DESC LIMIT 1", (task_id,)
    ).fetchone()


def check(
    conn: sqlite3.Connection | None = None,
    *,
    quiet_after: timedelta | None = None,
    now: datetime | None = None,
    mono: float | None = None,
) -> list[dict[str, Any]]:
    """One health entry per in-flight task, oldest silence first.

    Silence is awake time: it is counted from the later of the worker's last event
    and the machine's last wake (``awake.last_wake``), so a sleep never makes a
    worker quiet. ``mono`` is the monotonic clock read with ``now``; read here when
    ``now`` is not given, it lets a sleep no pass has recorded yet count as well.
    """
    from middle_manager import awake

    conn = conn or init_db()
    quiet_after = quiet_after or timedelta(minutes=DEFAULT_QUIET_MINUTES)
    if now is None:
        wall, mono = awake.clocks()
        now = datetime.fromtimestamp(wall, UTC)
    woke = awake.last_wake(conn, now=now, mono=mono)
    repos = {r["id"]: r["name"] for r in store.list_repos(conn)}
    marks = ",".join("?" for _ in IN_FLIGHT)
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY id", IN_FLIGHT
    ).fetchall()

    out: list[dict[str, Any]] = []
    for task in rows:
        runner = _latest_runner(conn, task["id"])
        pid = runner["pid"] if runner else None
        alive = _pid_alive(pid)
        heard = last_heard(conn, task["id"])
        since = max(heard, woke) if heard and woke else heard
        silent = max(now - since, timedelta(0)) if since else None
        finishing = store.finishing_since(runner, now=now)
        if finishing is not None:
            # The worker exited and its runner is recording the turn (commit,
            # push, verdict). The pid is gone by design; nothing is dead.
            verdict = "finishing"
        elif not alive:
            verdict = "dead"
        elif silent is not None and silent > quiet_after:
            verdict = "quiet"
        else:
            verdict = "alive"
        out.append(
            {
                "task_id": task["id"],
                "title": task["title"],
                "repo": repos.get(task["repo_id"]),
                "status": task["status"],
                "provider": task["provider"],
                "run_id": task["run_id"],
                "pid": pid,
                "process_alive": alive,
                "last_heard": heard.isoformat(timespec="seconds") if heard else None,
                "silent_seconds": int(silent.total_seconds()) if silent is not None else None,
                "finishing_since": (
                    runner["phase_at"] if finishing is not None and runner is not None else None
                ),
                "verdict": verdict,
            }
        )
    out.sort(key=lambda e: -(e["silent_seconds"] or 0))
    return out


#: A supervisor maintenance pass running longer than this is named by `mm health`.
LONG_MAINTENANCE_PASS_SECONDS = 300


def long_maintenance_pass(ping: dict[str, Any] | None) -> str | None:
    """The line naming the supervisor's maintenance pass once it has run past five minutes.

    From the ping's ``maintenance`` (how long the present pass has run and its
    step). None when no pass runs, one is younger than that, or the supervisor did
    not say (it did not answer, or it is too old to report one).
    """
    current = (ping or {}).get("maintenance")
    if not isinstance(current, dict):
        return None
    try:
        seconds = float(current.get("seconds") or 0)
    except (TypeError, ValueError):
        return None
    if seconds <= LONG_MAINTENANCE_PASS_SECONDS:
        return None
    return (
        f"supervisor: its maintenance pass has run {humanize(int(seconds))}, still "
        f"{current.get('step') or 'in an unnamed step'}; commands are answered meanwhile, "
        "but orphans, pending continuations and due reviews wait for the next pass"
    )


def supervisor_thread_deaths(
    conn: sqlite3.Connection | None = None, *, within: timedelta = timedelta(days=1)
) -> list[dict[str, Any]]:
    """Supervisor threads that died with no run to report to, newest first.

    A plan tick, a request handler or the serve loop belongs to no run, so its
    death event reaches no run's actionable events; this is where it is read.
    """
    conn = conn or init_db()
    since = (datetime.now(UTC) - within).isoformat()
    rows = conn.execute(
        "SELECT payload, created_at FROM events WHERE kind = 'error' AND run_id IS NULL "
        "AND json_extract(payload, '$.thread') IS NOT NULL AND created_at >= ? "
        "ORDER BY id DESC",
        (since,),
    ).fetchall()
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        out.append({**payload, "at": row["created_at"]})
    return out


def unproven_workers(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Live runner rows whose pid is alive but cannot be proven to be the worker.

    The supervisor neither signals such a process nor runs anything beside it,
    so its task waits until a person has checked the pid.
    """
    from middle_manager.supervisor import procs

    conn = conn or init_db()
    rows = conn.execute(
        "SELECT * FROM runners WHERE status IN ('starting', 'running') AND pid IS NOT NULL "
        "ORDER BY task_id, started_at"
    ).fetchall()
    return [
        {"task_id": row["task_id"], "runner": row["id"], "pid": row["pid"]}
        for row in rows
        if procs.row_identity(row) == procs.UNKNOWN
    ]


def stopped_with_uncommitted_work(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Stopped tasks whose worktree holds uncommitted work, read from git (no hook runs).

    A supervisor stop commits nothing, so this is where that work is said until
    the task is resumed.
    """
    from middle_manager import turn_end

    conn = conn or init_db()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status = ? ORDER BY id", (turn_end.WORKER_STOPPED,)
    ).fetchall()
    out: list[dict[str, Any]] = []
    for task in rows:
        count = turn_end.uncommitted_count(conn, task)
        if count:
            out.append({"task_id": task["id"], "title": task["title"], "uncommitted_files": count})
    return out


def _disk_spellings() -> Callable[[str | os.PathLike], str]:
    """:func:`git_door.on_disk`, remembered per path for one check and no longer.

    One look at the pools resolved every recorded lease's path again for each pool
    root (7,560 resolutions for 24 slots on 2026-12-13). A path is resolved once
    per check now; never across checks, because the disk changes between them.
    """
    spelled: dict[str, str] = {}

    def on_disk(path: str | os.PathLike) -> str:
        key = os.fspath(path)
        if key not in spelled:
            spelled[key] = git_door.on_disk(key)
        return spelled[key]

    return on_disk


def _pool_base_clone(
    root: Path,
    conn: sqlite3.Connection,
    on_disk: Callable[[str | os.PathLike], str] | None = None,
) -> str | None:
    """The registered base clone a treehouse pool serves, when Middle Manager made it.

    A treehouse home also holds the user's own pools, for the same repository too.
    A pool is Middle Manager's when one of its slots is a linked worktree of a
    registered base clone (read from the slot's ``.git``, no git run), or when a
    lease Middle Manager recorded sits in it. Anything else is left out.
    """
    on_disk = on_disk or git_door.on_disk
    clones = {
        on_disk(row["local_path"]): row["local_path"]
        for row in store.list_repos(conn)
        if row["local_path"]
    }
    try:
        slots = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return None
    for slot in slots:
        try:
            candidates = [slot, *sorted(p for p in slot.iterdir() if p.is_dir())]
        except OSError:
            continue
        for candidate in candidates:
            common = git_door.common_dir_of(str(candidate))
            if common and Path(common).name == ".git":
                owner = clones.get(on_disk(Path(common).parent))
                if owner:
                    return owner
    rows = conn.execute(
        "SELECT l.worktree_path, r.local_path FROM leases l JOIN repos r ON r.id = l.repo_id"
    ).fetchall()
    for row in rows:
        path = row["worktree_path"] or ""
        if path and row["local_path"] and on_disk(path).startswith(on_disk(root) + os.sep):
            return row["local_path"]
    return None


def _lease_holding(slot: Path, folder: Path, leases: list[sqlite3.Row]) -> sqlite3.Row | None:
    """The active lease whose worktree is this slot (or the checkout inside it)."""
    for lease in leases:
        path = lease["worktree_path"] or ""
        if path and (git_door.same_folder(path, folder) or git_door.same_folder(path, slot)):
            return lease
    return None


def unusable_slots(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Pool slots that are not a repository of their own, so no lease will hand them out.

    A slot like this (one that lost its ``.git`` and kept only leftovers such as a
    ``docker/`` folder) is skipped at lease time with an event, and would make any
    git command run in it reach the repository above. It is reported here with
    what it holds and, unless a lease holds it, the command that rebuilds it;
    nothing removes it unasked. Only pools Middle Manager made are scanned: its
    own git-backend pool, and the treehouse pools that serve a registered base
    clone. Read only.

    ``rebuild`` holds a command and nothing else, every path in it quoted. It is
    empty for a slot a lease holds (``held_by`` names the task): what is left in
    that folder may be the task's only copy of its work.

    A slot the disk proves is its own repository (:func:`git_door.own_repository_on_disk`)
    starts no git; any other gets one ``git rev-parse``, whose words name what is
    wrong as before. Each path is resolved once per call. This is a display only:
    a lease and a write still prove the slot with git (:func:`git_door.slot_problem`,
    :func:`git_door.prove`).
    """
    from middle_manager.paths import worktree_pools_dir
    from middle_manager.worktree import reclaim

    conn = conn or init_db()
    on_disk = _disk_spellings()
    git_pool = worktree_pools_dir()
    leases = store.active_leases(conn)
    found: list[dict[str, Any]] = []
    for root in reclaim.pool_roots(conn):
        backend = "git" if git_door.same_folder(root, git_pool) else "treehouse"
        base_clone = None
        if backend == "treehouse":
            base_clone = _pool_base_clone(root, conn, on_disk)
            if base_clone is None:
                continue
        try:
            slots = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for slot in slots:
            folder = slot
            if backend == "treehouse":
                try:
                    children = sorted(p for p in slot.iterdir() if p.is_dir())
                except OSError:
                    continue
                inner = [c for c in children if (c / ".git").exists()]
                folder = inner[0] if inner else (children[0] if len(children) == 1 else slot)
            if git_door.own_repository_on_disk(folder):
                continue  # the disk proves it is its own repository: no git to start
            top, _why = git_door.toplevel(folder)
            if top is not None and git_door.same_folder(top, folder):
                continue
            what = git_door.describe_folder(folder)
            if top is not None:
                what += f"; git's top level for it is {top}"
            lease = _lease_holding(slot, folder, leases)
            if lease is not None:
                rebuild = ""
            elif backend == "git":
                # Run against a scratch slot of this shape: it removes the folder, and
                # the next lease builds a fresh slot under another name.
                rebuild = f"rm -rf {shlex.quote(str(slot))}"
            else:
                # Run against a scratch treehouse pool: `treehouse destroy` skips a
                # slot with no .git ("unverified", even with --include-unlanded
                # --yes); removing the folder and pruning the base clone's record of
                # it lets treehouse build the slot again on its next lease.
                rebuild = (
                    f"rm -rf {shlex.quote(str(slot))} && "
                    f"git -C {shlex.quote(str(base_clone))} worktree prune"
                )
            found.append(
                {
                    "slot": slot.name,
                    "pool": str(root),
                    "path": str(folder),
                    "backend": backend,
                    "found": what,
                    "held_by": lease["task_id"] if lease is not None else None,
                    "lease": lease["id"] if lease is not None else None,
                    "rebuild": rebuild,
                }
            )
    return found


def describe_unusable_slot(entry: dict[str, Any]) -> str:
    """One line per unusable slot: which, what it holds, and what to do about it."""
    where = f"worktree slot {entry['slot']} in {entry['pool']}: {entry['found']}."
    if entry.get("held_by") is not None or entry.get("lease"):
        task = entry.get("held_by")
        holder = f"task {task}" if task is not None else "a lease with no task"
        return (
            f"{where} {holder} holds it (lease {entry.get('lease')}), so what is left there "
            "may be that task's only copy of its work; nothing removes it unasked. "
            + (f"`mm task show {task}` shows the task." if task is not None else "")
        ).rstrip()
    fresh = (
        "mm builds a fresh slot for every lease"
        if entry["backend"] == "git"
        else "treehouse builds the slot again on its next lease"
    )
    return (
        f"{where} It is never leased and nothing removes it unasked; once you agree, "
        f"rebuild it with `{entry['rebuild']}` ({fresh})"
    )


#: How old a git lock file must be before ``mm health`` names it. The door gives a
#: git command 5 minutes unless its caller names a limit (``git_door.DEFAULT_TIMEOUT_SECONDS``)
#: and stops a cut one within seconds, and the commands that may run longer (a push)
#: hold no lock for long, so a lock a running mm git holds is younger than this. Twice
#: the door's default also leaves room for a git a person started by hand, and the
#: lock is named only when no git runs in that repository at all.
STALE_LOCK_MINUTES = 10


def git_folders_in_use() -> list[str] | None:
    """The working folders of the git processes running now; None when they cannot be read.

    Read with ``ps`` and, for each git process, ``/proc/<pid>/cwd`` where there is a
    ``/proc`` and ``lsof`` elsewhere. ``git fsmonitor--daemon`` is left out: it runs
    for as long as a repository is watched and holds none of these locks.
    """
    import shutil

    try:
        listed = subprocess.run(
            ["ps", "-axo", "pid=,args="], capture_output=True, text=True, check=False, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode != 0:
        return None
    pids: list[int] = []
    for line in listed.stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        argv = args.split()
        program = os.path.basename(argv[0]) if argv else ""
        if not (program == "git" or program.startswith("git-")) or not pid.isdigit():
            continue
        if "fsmonitor--daemon" in argv:
            continue
        pids.append(int(pid))
    if not pids:
        return []
    if os.path.isdir("/proc/self"):
        folders = []
        for pid in pids:
            try:
                folders.append(os.readlink(f"/proc/{pid}/cwd"))
            except FileNotFoundError:
                continue  # it ended since ps listed it
            except OSError:
                return None
        return folders
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    try:
        found = subprocess.run(
            [lsof, "-a", "-d", "cwd", "-Fn", "-p", ",".join(str(pid) for pid in pids)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [line[1:] for line in found.stdout.splitlines() if line.startswith("n")]


def _repository_git_dirs(base: str, leases: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """``(git dir, what it is)`` for a base clone and its live worktrees, and their folders.

    The base clone's own git dir, each linked worktree's (``<base>/.git/worktrees/<name>``)
    whose folder still exists, and the git dir of each active lease of the repository
    that is a clone of its own. Read from disk; no git runs.
    """
    dirs: dict[str, tuple[str, str]] = {}
    folders = [base]
    for git_dir in git_door.dirs_on_disk(base):
        dirs.setdefault(os.path.realpath(git_dir), (git_dir, "its base clone"))
    common = os.path.join(base, ".git")
    try:
        linked = sorted(os.scandir(os.path.join(common, "worktrees")), key=lambda e: e.name)
    except OSError:
        linked = []
    for entry in linked:
        try:
            with open(os.path.join(entry.path, "gitdir"), encoding="utf-8") as handle:
                folder = os.path.dirname(handle.readline().strip())
        except (OSError, UnicodeDecodeError):
            continue
        if folder and os.path.isdir(folder):
            folders.append(folder)
            dirs.setdefault(os.path.realpath(entry.path), (entry.path, f"its worktree {folder}"))
    for folder in leases:
        if not os.path.isdir(folder):
            continue
        folders.append(folder)
        for git_dir in git_door.dirs_on_disk(folder):
            dirs.setdefault(os.path.realpath(git_dir), (git_dir, f"its worktree {folder}"))
    return list(dirs.values()), folders


def stale_git_locks(
    conn: sqlite3.Connection | None = None, *, now: float | None = None
) -> list[dict[str, Any]]:
    """Lock files older than :data:`STALE_LOCK_MINUTES` in a registered repository.

    Each registered repository's base clone and its live worktrees are looked at
    (``git_door.LOCK_FILES`` and ``refs/**/*.lock``), reading only files. A lock is
    named only when no git process runs in any of that repository's folders: one
    that does may hold it. The running processes (``ps``, and ``lsof`` on a Mac)
    are read only when an old lock was found, so a health check with none costs no
    process listing. When they cannot be read, the lock is named and says so. Read
    only: nothing here removes a lock.
    """
    import time

    conn = conn or init_db()
    now = time.time() if now is None else now
    leases: dict[int, list[str]] = {}
    for lease in store.active_leases(conn):
        if lease["repo_id"] is not None and lease["worktree_path"]:
            leases.setdefault(lease["repo_id"], []).append(lease["worktree_path"])
    old: list[tuple[list[str], dict[str, Any]]] = []
    for repo in store.list_repos(conn):
        base = repo["local_path"]
        if not base or not os.path.isdir(base):
            continue
        dirs, folders = _repository_git_dirs(base, leases.get(repo["id"], []))
        for git_dir, where in dirs:
            for lock in git_door.lock_files(git_dir):
                try:
                    age = now - lock.stat().st_mtime
                except OSError:
                    continue
                if age < STALE_LOCK_MINUTES * 60:
                    continue
                entry = {
                    "repo": repo["name"],
                    "where": where,
                    "lock": str(lock),
                    "age_minutes": int(age // 60),
                    "git_running": None,
                    "remove": f"rm {shlex.quote(str(lock))}",
                }
                old.append((folders, entry))
    if not old:
        return []
    in_use = git_folders_in_use()
    if in_use is None:
        return [entry for _folders, entry in old]
    running = [os.path.realpath(f) for f in in_use]
    found: list[dict[str, Any]] = []
    for folders, entry in old:
        roots = [os.path.realpath(f) for f in folders]
        if any(r == root or r.startswith(root + os.sep) for r in running for root in roots):
            continue
        found.append({**entry, "git_running": False})
    return found


#: How long ``mm health`` keeps asking about a slot a cut ``treehouse get`` may have
#: left leased. A slot still held after that is an orphan ``mm worktree list`` shows.
MAYBE_HELD_DAYS = 7

#: How long ``mm health`` waits for each ``treehouse status`` it asks about such a
#: slot. Health is a quick look; past this it says it could not ask.
MAYBE_HELD_ASK_SECONDS = 10


def slots_maybe_held(
    conn: sqlite3.Connection | None = None,
    *,
    now: datetime | None = None,
    launching: Collection[int] | None = None,
) -> list[dict[str, Any]]:
    """Slots a cut ``treehouse get`` may have left leased, as treehouse sees them now.

    Each holder the lease could not settle after its cut (treehouse did not answer,
    or a slot would not go back) is asked about again here, one ``treehouse status``
    per base clone within :data:`MAYBE_HELD_ASK_SECONDS`, only while such a record is
    newer than :data:`MAYBE_HELD_DAYS`: a slot still leased to that holder that no
    lease row records is named with the command that hands it back, and a holder
    treehouse cannot be asked about is named with how to look. Nothing is returned
    from here.

    ``launching`` is the tasks whose launch the supervisor is preparing now (its
    ping says). Such a launch holds the slot treehouse just gave it, with no lease
    row yet, so its holder is left out: a return command for that slot would take it
    from the launch. ``None`` (the supervisor did not say) names each entry with a
    task as ``launch_unknown``, and its line says to check first.
    """
    from middle_manager.worktree import lease

    conn = conn or init_db()
    since = ((now or datetime.now(UTC)) - timedelta(days=MAYBE_HELD_DAYS)).isoformat()
    rows = conn.execute(
        "SELECT payload FROM events WHERE kind = ? AND created_at >= ? ORDER BY id",
        (lease.SLOT_MAYBE_HELD_EVENT, since),
    ).fetchall()
    asked: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        repo_path, holder = payload.get("repo_path"), payload.get("holder")
        if isinstance(repo_path, str) and isinstance(holder, str):
            task_id = payload.get("task_id")
            if launching is not None and task_id in launching:
                continue  # its launch holds the slot now; asked again next time
            asked.setdefault(repo_path, {})[holder] = task_id
    found: list[dict[str, Any]] = []
    for repo_path, holders in asked.items():
        try:
            held = lease.held_unrecorded(repo_path, set(holders), timeout=MAYBE_HELD_ASK_SECONDS)
        except lease.TreehouseCut:
            why = f"mm could not ask treehouse within {MAYBE_HELD_ASK_SECONDS:g} s"
            found.extend(
                {"task_id": task, "holder": holder, "repo_path": repo_path, "why": why}
                for holder, task in holders.items()
            )
            continue
        except lease.LeaseError as exc:
            found.extend(
                {"task_id": task, "holder": holder, "repo_path": repo_path, "why": str(exc)}
                for holder, task in holders.items()
            )
            continue
        for slot in held:
            found.append(
                {
                    "task_id": holders.get(slot["lease_holder"]),
                    "holder": slot["lease_holder"],
                    "repo_path": repo_path,
                    "path": slot["path"],
                    "lease_id": slot["lease_id"],
                    "return": shlex.join(
                        [
                            "treehouse",
                            "return",
                            slot["path"],
                            "--force",
                            "--if-lease-id",
                            slot["lease_id"],
                        ]
                    ),
                }
            )
    if launching is None:
        for entry in found:
            if isinstance(entry.get("task_id"), int):
                entry["launch_unknown"] = True
    return found


def describe_slot_maybe_held(entry: dict[str, Any]) -> str:
    """One line per slot a cut ``treehouse get`` left leased, or may have."""
    task = entry.get("task_id")
    first = (
        f"; first check that task {task} is not being launched or resumed now "
        f"(`mm task show {task}`): mm could not ask the supervisor, and a launch holds "
        "its new slot with no lease until the lease is recorded"
        if entry.get("launch_unknown")
        else ""
    )
    if entry.get("return"):
        return (
            f"worktree slot {entry['path']} is leased to {entry['holder']} by a `treehouse get` "
            "that was cut, and no lease records it; hand it back with "
            f"`{entry['return']}` (run in {entry['repo_path']}){first}"
        )
    return (
        f"a `treehouse get` for {entry['holder']} was cut, and treehouse cannot say now "
        f"whether it left a slot leased ({entry['why']}); look with `treehouse status` in "
        f"{entry['repo_path']}, and hand back a slot leased to {entry['holder']} that "
        "`mm worktree list` does not show with `treehouse return <path> --force "
        f"--if-lease-id <lease id>`{first}"
    )


def describe_stale_git_lock(entry: dict[str, Any]) -> str:
    """One line per stale lock: where, how old, and the command that removes it."""
    seen = (
        "mm could not read which git processes are running"
        if entry.get("git_running") is None
        else "no git is running in that repository now"
    )
    return (
        f"git lock in {entry['repo']} ({entry['where']}): {entry['lock']} is "
        f"{entry['age_minutes']} minutes old and {seen}; every git command that needs it "
        "fails until it is removed. Check first that no git is running there "
        f"(`ps -ax | grep git`), then remove it with `{entry['remove']}`; nothing removes "
        "it unasked."
    )


def describe_stopped_work(entry: dict[str, Any]) -> str:
    from middle_manager import turn_end

    return (
        f'task {entry["task_id"]} "{entry["title"]}": stopped; '
        f"{turn_end.uncommitted_line(entry['uncommitted_files'])} "
        f"(`mm resume {entry['task_id']}` picks it up)"
    )


def describe_unproven_worker(entry: dict[str, Any], *, supervisor_outdated: bool = False) -> str:
    """One line per unproven worker; no kill advice while the supervisor runs older code.

    A supervisor started before an update keeps no start time on the rows it
    writes, so every worker it runs reads as unproven to the new code, although
    it is tracking them correctly. Killing them then would cut short healthy
    turns; restarting the supervisor records each one for `mm resume`.
    """
    from middle_manager.supervisor import procs

    head = (
        f"task {entry['task_id']}: pid {entry['pid']} on its runner row is alive but cannot be "
        "proven to be its worker, so nothing signals it or runs beside it; "
    )
    if supervisor_outdated:
        return (
            head + "the running supervisor is older code and may be tracking it: do not kill "
            "it; restart the supervisor first, then check again"
        )
    return head + procs.how_to_check(entry["pid"])


def describe_thread_death(entry: dict[str, Any]) -> str:
    return (
        f"supervisor thread {entry.get('thread')} died at {entry.get('at')}: "
        f"{entry.get('error')} ({entry.get('site') or 'site unknown'}); the supervisor log "
        "has the traceback"
    )


def _providers_in_use() -> list[str]:
    """The harnesses this installation runs: its manager and its workers."""
    from middle_manager.config import ConfigError, load_config

    try:
        cfg = load_config()
    except ConfigError:
        return ["claude", "codex"]
    return sorted({cfg.manager.provider, cfg.worker.provider} & {"claude", "codex"})


def capability_drift() -> list[dict[str, Any]]:
    """Providers in use whose installed CLI isn't the version the record was probed on.

    The same comparison `mm doctor` prints as DRIFT, here so the health check the
    manager runs while work is in flight says it too. A harness this installation
    doesn't use is left out, so a machine without Codex isn't told about Codex.
    """
    from middle_manager.providers.capability import drift

    return [d for d in (drift(p) for p in _providers_in_use()) if d is not None]


def describe_drift(entry: dict[str, Any]) -> str:
    from middle_manager.providers.capability import describe_drift as describe

    return describe(entry)


#: The event a change in capability drift leaves (it appears, changes or clears). The
#: heartbeat says it by its own cursor, like every other piece of news.
DRIFT_EVENT = "capability_drift"

#: What the heartbeat says when drift that it named has cleared.
DRIFT_CLEARED = "Capability drift cleared: every installed CLI matches its probed record."


def note_drift(conn: sqlite3.Connection) -> None:
    """Leave a ``capability_drift`` event when the drift differs from the last one left.

    Called by the heartbeat's own tick. Whether a line has been *said* is the
    heartbeat's cursor's business, not this record's: a manager session that starts
    later is told by the session-start context while the drift stands.
    """
    entries = capability_drift()
    signature = ";".join(
        f"{e['provider']}:{e['recorded']}:{e.get('installed') or '?'}" for e in entries
    )
    last = conn.execute(
        "SELECT payload FROM events WHERE kind = ? ORDER BY id DESC LIMIT 1", (DRIFT_EVENT,)
    ).fetchone()
    try:
        previous = json.loads(last["payload"]).get("signature", "") if last else ""
    except (ValueError, TypeError, AttributeError):
        previous = None
    if previous == signature:
        return
    said = [describe_drift(e) for e in entries] or [DRIFT_CLEARED]
    store.append_event(conn, kind=DRIFT_EVENT, payload={"signature": signature, "said": said})


def drift_news_since(
    conn: sqlite3.Connection, after_event_id: int, *, upto: int | None = None
) -> list[str]:
    """The drift lines left after ``after_event_id`` (through ``upto``), oldest first."""
    rows = conn.execute(
        "SELECT payload FROM events WHERE id > ? AND id <= ? AND kind = ? ORDER BY id",
        (after_event_id, upto if upto is not None else 2**62, DRIFT_EVENT),
    ).fetchall()
    lines: list[str] = []
    for row in rows:
        try:
            lines.extend(str(line) for line in json.loads(row["payload"]).get("said") or [])
        except (ValueError, TypeError, AttributeError):
            continue
    return lines


def drift_session_lines() -> list[str]:
    """One line per standing drift, for a manager session that is just starting."""
    return [f"- {describe_drift(e)}" for e in capability_drift()]


def claude_tool_profile() -> dict[str, Any]:
    """The tool profile a Claude worker would be launched with right now.

    A Claude worker with no allowed tools has no shell, and that used to be
    invisible until a dispatch produced a worker that could not run a command.
    Health answers it before anyone dispatches.
    """
    from middle_manager.providers.claude import effective_allowed_tools

    tools, source = effective_allowed_tools()
    return {
        "tools": tools,
        "count": len(tools),
        "source": source,
        "ok": bool(tools),
    }


def describe_claude_tools(profile: dict[str, Any]) -> str:
    if not profile["ok"]:
        return (
            f"claude worker tools: NONE ({profile['source']} is empty) — a dispatch would be "
            "refused; run `mm config claude --reset`"
        )
    shown = ", ".join(profile["tools"][:6])
    more = f", +{profile['count'] - 6} more" if profile["count"] > 6 else ""
    return (
        f"claude worker tools: {profile['count']} patterns from {profile['source']} — {shown}{more}"
    )


def humanize(seconds: int | None) -> str:
    if seconds is None:
        return "never heard from"
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 120:
        return f"{minutes}m"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def describe(entry: dict[str, Any]) -> str:
    where = f" ({entry['repo']})" if entry.get("repo") else ""
    silence = humanize(entry["silent_seconds"])
    head = f'task {entry["task_id"]} "{entry["title"]}"{where}'
    if entry["verdict"] == "finishing":
        return (
            f"{head}: finishing its turn — the worker exited and its runner is committing, "
            f"pushing and recording it; `mm wait {entry['run_id']}` (its run)"
        )
    if entry["verdict"] == "dead":
        return f"{head}: DEAD — no runner process; run `mm reconcile`, then `mm resume`"
    if entry["verdict"] == "quiet":
        return (
            f"{head}: QUIET for {silence} — process up but silent; peek at its progress "
            "log, then `mm steer`/`mm resume` or `mm reconcile` if it's wedged"
        )
    return f"{head}: alive (heard {silence} ago)"


def flag_quiet_workers(
    conn: sqlite3.Connection,
    *,
    quiet_after: timedelta,
    already_flagged: set[int],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Raise one actionable ``worker_quiet`` event per quiet episode.

    ``already_flagged`` is the caller's memory of which tasks were flagged; a task is
    removed from it as soon as it is heard from again so a relapse is flagged anew.
    Returns the entries flagged on this call.
    """
    flagged: list[dict[str, Any]] = []
    entries = check(conn, quiet_after=quiet_after, now=now)
    seen = {e["task_id"] for e in entries}
    for stale in [t for t in already_flagged if t not in seen]:
        already_flagged.discard(stale)  # task left in-flight; forget it
    for e in entries:
        if e["verdict"] != "quiet":
            already_flagged.discard(e["task_id"])
            continue
        if e["task_id"] in already_flagged:
            continue
        already_flagged.add(e["task_id"])
        store.append_event(
            conn,
            kind="worker_quiet",
            payload={
                "task_id": e["task_id"],
                "silent_seconds": e["silent_seconds"],
                "last_heard": e["last_heard"],
                "summary": (
                    f"no output from the worker for {humanize(e['silent_seconds'])}; "
                    "it may be stuck — check its progress log and steer, resume, or reconcile"
                ),
            },
            run_id=e["run_id"],
            task_id=e["task_id"],
        )
        flagged.append(e)
    return flagged


def quiet_threshold() -> timedelta:
    """The configured quiet threshold, defaulting when there is no config yet."""
    try:
        from middle_manager.config import load_config

        minutes = load_config().health.quiet_minutes
    except Exception:  # noqa: BLE001 - health must work before setup
        minutes = DEFAULT_QUIET_MINUTES
    return timedelta(minutes=minutes)


def plan_grace() -> timedelta:
    """How long a worker may run before a missing plan report is flagged."""
    try:
        from middle_manager.config import load_config

        minutes = load_config().health.plan_minutes
    except Exception:  # noqa: BLE001 - health must work before setup
        minutes = DEFAULT_PLAN_MINUTES
    return timedelta(minutes=minutes)


def flag_missing_plans(
    conn: sqlite3.Connection,
    *,
    grace: timedelta,
    already_flagged: set[int],
    now: datetime | None = None,
) -> list[int]:
    """Raise one actionable ``plan_missing`` event per task that never posted a plan.

    Workers are told to report ``mm progress <id> --phase plan`` before implementing.
    A task that has been ``in_progress`` longer than ``grace`` with no plan report is
    flagged once so the manager peeks and steers early instead of reviewing a finished
    diff that went the wrong way.
    """
    now = now or datetime.now(UTC)
    flagged: list[int] = []
    rows = conn.execute("SELECT * FROM tasks WHERE status = 'in_progress' ORDER BY id").fetchall()
    live = {row["id"] for row in rows}
    for stale in [t for t in already_flagged if t not in live]:
        already_flagged.discard(stale)
    for task in rows:
        if task["id"] in already_flagged:
            continue
        if store.has_progress_phase(conn, task["id"], "plan"):
            already_flagged.add(task["id"])  # satisfied; never flag
            continue
        started = _parse(task["updated_at"])
        runner = _latest_runner(conn, task["id"])
        if runner is not None and _parse(runner["started_at"]):
            started = _parse(runner["started_at"])
        if started is None or now - started < grace:
            continue
        already_flagged.add(task["id"])
        store.append_event(
            conn,
            kind="plan_missing",
            payload={
                "task_id": task["id"],
                "running_seconds": int((now - started).total_seconds()),
                "summary": (
                    f"worker has run {humanize(int((now - started).total_seconds()))} without "
                    "posting a plan (`mm progress --phase plan`); peek at it and steer early"
                ),
            },
            run_id=task["run_id"],
            task_id=task["id"],
        )
        flagged.append(task["id"])
    return flagged
