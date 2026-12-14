"""Worktree inventory and reclamation (``mm worktree list|prune``).

`mm dispatch` refuses below a 5 GB free-space floor, but nothing ever gave the
slots back: on 2026-09-02 twenty gigabytes sat in the worktrees of tasks that had
already been delivered (16 backend slots, 13 frontend), and the only way to see
or reclaim them was `du` plus a hand-written `git worktree remove`.

Reclamation is deliberately conservative. A worktree is removed only when its
task is over **and** the checkout holds nothing that exists nowhere else:

- no uncommitted changes (``git status --porcelain`` is empty, apart from
  untracked receipts in the task's own evidence directory), and
- no commits missing from a remote (``git rev-list HEAD --not --remotes`` is 0).

A ``delivered`` task is over only once its pull request is: merged (recorded on
the task) or last seen closed on the forge. Until then the review, stack and merge
commands still run in its checkout, and its git-ignored evidence (receipts,
captures) exists nowhere else, so the slot stays.

Anything else is skipped and listed with the reason, so a full disk never costs
work that was never pushed.

The leases table is not the whole inventory. On 2026-09-03 the first real prune
gave back 7.0 GB from nine backend slots while thirteen frontend slot directories
under ``~/.treehouse/web-app-bbcd55`` — about 10 GB, all clean,
all from delivered tasks — did not appear in ``mm worktree list`` at all: their
leases were released, or were created by an earlier mm instance whose database
this one never saw. So inventory also walks the pool directories themselves (the
treehouse pool roots for each registered repo, and the plain pool under
``.mm/worktree-pools/``) and labels any slot no active lease owns as
**orphaned**. Orphans are reclaimed under exactly the same safety rules — clean,
and every commit already on a remote — because nothing about being unowned makes
losing work cheaper.

A pool root is not proof of ownership, and that distinction is load-bearing: the
same treehouse home holds this instance's pools next to the user's own for the
same repositories (``acme-backend-58a49b`` is ours,
``acme-backend-e5cc8b`` is theirs), and both match the same name glob.
So a slot is a reclamation candidate only when its checkout's base clone is one
of this instance's, under ``.mm/repos/``. Everything else is listed as unmanaged
and is never removed, however clean and however pushed — a personal worktree is
not ours to reclaim, and being tidy is not consent.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

from middle_manager import git_door
from middle_manager.paths import repos_dir, treehouse_home, worktree_pools_dir
from middle_manager.state import init_db, store
from middle_manager.supervisor import autocommit
from middle_manager.worktree.lease import Lease, LeaseError, LeaseManager

# A task in one of these is over: nothing will run in its worktree again.
RECLAIMABLE_STATUSES = ("delivered", "closed", "cancelled")


@dataclass
class WorktreeEntry:
    """One leased slot, with everything needed to decide whether it can go."""

    lease_id: str
    path: str
    repo: str | None
    task_id: int | None
    task_status: str | None
    branch: str
    exists: bool = True
    dirty: bool = False
    unpushed_commits: int = 0
    #: None when ``du`` was cut at its limit: the size is unknown, never zero.
    size_bytes: int | None = 0
    reclaimable: bool = False
    reason: str = ""
    backend: str = "git"
    repo_path: str = ""
    orphaned: bool = False
    checkout_path: str = ""
    #: Whether this instance created the slot — i.e. its checkout belongs to one of
    #: our base clones. False means somebody else's worktree; never reclaimable.
    managed: bool = True
    #: Why a delivered task still needs this slot ("" when it does not): its pull
    #: request has neither merged nor closed, or it has none and no merge is recorded.
    awaiting_merge: str = ""
    #: Every unmerged delivered task that names this slot. A reused slot can name
    #: several, and the slot stays while any of their pull requests might be open.
    deliveries: tuple[int, ...] = ()
    #: Heads ``mm deliver`` pushed for a task whose merge is recorded. Their commits
    #: are held by that merge even after a squash and the branch's deletion.
    merged_heads: tuple[str, ...] = ()
    #: The task's receipt directory, worktree-relative: the value it was dispatched
    #: with, so it is the one the auto-commit used. Untracked files there are mm's
    #: receipts, not work.
    evidence_dir: str = ""
    #: How many such receipts the slot still has; they go with it.
    held_back: int = 0

    @property
    def slot(self) -> str:
        """The pool slot name — the last path segment, which is what `du` shows."""
        return Path(self.path).name

    @property
    def checkout(self) -> str:
        """Where git actually lives for this slot.

        For a leased slot that is the slot itself. A treehouse pool slot is a
        numbered directory holding the checkout one level down, and the size on
        disk belongs to the numbered directory while the git questions belong to
        the checkout, so the two are tracked separately.
        """
        return self.checkout_path or self.path


def _git(args: list[str], cwd: str) -> tuple[int, str]:
    """Run git in ``cwd`` through the door, under a ceiling at its parent.

    A read in a slot that has lost its ``.git`` is "not a git repository", never
    an answer from the repository above it (which would read "clean, every commit
    on a remote" and have prune delete files git never saw). The writes here are
    ``worktree remove`` and ``worktree prune`` in a base clone, so they get the base
    clone's proof (its own top level); a base clone that has lost its ``.git`` is
    refused, never the repository above it.
    """
    proc = git_door.run(args, cwd=cwd)
    return proc.returncode, proc.stdout.strip()


#: How long ``du`` may take over one slot. A ``du`` cut there leaves the size unknown.
DU_SECONDS = 300


def directory_size(path: str) -> int | None:
    """Bytes on disk under ``path``; None when ``du`` was cut at its limit.

    ``du`` that fails outright (not installed, say) falls back to a walk. One cut at
    :data:`DU_SECONDS` does not: a walk of the same tree would be slower than ``du``
    and have no limit at all, so the size is unknown instead.
    """
    try:
        proc = subprocess.run(
            ["du", "-sk", path], capture_output=True, text=True, check=False, timeout=DU_SECONDS
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            return int(proc.stdout.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def known_bytes(sizes) -> tuple[int, int]:
    """``(total of the sizes that are known, how many are unknown)``."""
    sizes = list(sizes)
    return sum(s for s in sizes if s is not None), sum(1 for s in sizes if s is None)


def human_total(sizes) -> str:
    """A total for people: "4.0 GB", or "at least 4.0 GB (2 sizes unknown)"."""
    return human_known(*known_bytes(sizes))


def human_known(total: int, unknown: int | None) -> str:
    """``total`` bytes for people, saying how many sizes it leaves out when any."""
    if not unknown:
        return human_bytes(total)
    return f"at least {human_bytes(total)} ({unknown} size{'' if unknown == 1 else 's'} unknown)"


def _inspect(entry: WorktreeEntry) -> WorktreeEntry:
    """Fill in the disk facts and decide whether this slot can be reclaimed."""
    if not Path(entry.path).exists():
        entry.exists = False
        entry.reclaimable = True
        entry.reason = "worktree directory is already gone; only the lease record remains"
        return entry

    if entry.orphaned and not entry.managed:
        # Somebody else's worktree. A pool root is shared: the same treehouse home
        # holds this instance's pools *and* the user's own for the same repository,
        # told apart only by the hash in the directory name. Ownership is settled by
        # the checkout's base clone, never by the directory it sits in. Not sized
        # either — walking someone else's pool with `du` buys nothing.
        entry.reason = "not managed by this instance, leaving it alone"
        return entry

    entry.size_bytes = directory_size(entry.path)
    work = autocommit.work_left_behind(entry.checkout, evidence_dir=entry.evidence_dir or None)
    if work is None:
        entry.reason = "not a readable git worktree; leaving it alone"
        return entry
    # Receipts stay untracked in the slot. They never belong on the branch, so
    # counting them as uncommitted work kept the slot for ever. Nothing else is
    # ignored: a file the user's own rule held back may exist nowhere else.
    entry.dirty = bool(work)
    entry.held_back = len(autocommit.changed_paths(entry.checkout)) - len(work)

    held = [
        sha
        for sha in entry.merged_heads
        if _git(["cat-file", "-e", f"{sha}^{{commit}}"], entry.checkout)[0] == 0
    ]
    rc, out = _git(["rev-list", "--count", "HEAD", "--not", "--remotes", *held], entry.checkout)
    entry.unpushed_commits = int(out) if rc == 0 and out.isdigit() else -1

    if (
        not entry.orphaned or entry.task_id is not None
    ) and entry.task_status not in RECLAIMABLE_STATUSES:
        entry.reason = f"task is {entry.task_status or 'unknown'}, not finished with"
        if entry.orphaned:
            entry.reason = (
                f"no active lease, but task {entry.task_id} ({entry.task_status}) still names "
                "this slot as its worktree and can be resumed into it"
            )
        return entry
    if entry.awaiting_merge:
        entry.reason = entry.awaiting_merge
        return entry
    if entry.dirty:
        entry.reason = "uncommitted changes in the worktree"
        links = [
            path
            for path in work
            if os.path.islink(os.path.join(entry.checkout, path))
            and autocommit.held_back_by_mm(
                path, worktree=entry.checkout, evidence_dir=entry.evidence_dir or None
            )
        ]
        if links:
            # The auto-commit held these back, but prune deletes only receipts:
            # name them, or the reason reads like work nobody can find.
            entry.reason += (
                f", including {len(links)} link(s) into scratch space outside it: "
                + ", ".join(links[:5])
                + (" …" if len(links) > 5 else "")
            )
        secrets = _secret_files(entry, work)
        if secrets:
            # Not evidence: the auto-commit held them back as secret-shaped or too
            # large, and the worktree holds the only copy. Name them and the way out.
            from middle_manager import file_gate

            entry.reason += (
                f", including {len(secrets)} file(s) the auto-commit held back as "
                f"secret-shaped or oversized: {file_gate.describe(secrets)}"
                + (
                    f"; `mm task close {entry.task_id}` gives the slot back, those files with it"
                    if entry.task_id
                    else ""
                )
            )
        return entry
    if entry.unpushed_commits != 0:
        count = "unknown" if entry.unpushed_commits < 0 else entry.unpushed_commits
        entry.reason = f"{count} commit(s) exist only here — nothing on a remote holds them"
        return entry
    entry.reclaimable = True
    entry.reason = (
        "no active lease owns this slot, clean, every commit is on a remote"
        if entry.orphaned
        else f"task {entry.task_status}, clean, every commit is on a remote"
    )
    if entry.held_back:
        entry.reason += (
            f"; {entry.held_back} receipt file(s) in {entry.evidence_dir or '.mm-evidence'}/"
            " go with it"
        )
    return entry


def merged_heads(conn: sqlite3.Connection, task_id: int | None) -> tuple[str, ...]:
    """The heads ``mm deliver`` pushed for a task whose merge is recorded.

    A squash merge lands the work under a new commit and the forge then deletes the
    branch, so the branch's own commits are on no remote any more and prune's
    "every commit is on a remote" test failed for that slot forever. Once the merge
    is recorded, what was delivered is held by it; anything committed after the
    last delivery still counts as unique. Only heads ``mm deliver`` pushed count:
    an event's ``pushed`` field says so, and an older event without the field
    counts when it records a pull request and is not ``merged_outside_mm``.
    """
    if task_id is None:
        return ()
    task = store.get_task(conn, task_id)
    if task is None or not (task["merged_sha"] or task["merged_at"]):
        return ()
    heads: list[str] = []
    for row in conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'delivered' ORDER BY id",
        (task_id,),
    ).fetchall():
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        # Only a head this harness actually pushed. A SHA typed into `mm deliver
        # --merged` is checked for shape alone, and `--no-push` pushed nothing, so
        # neither is proof the commits exist anywhere but here. A delivery recorded
        # before the event carried `pushed` counts when it records a pull request:
        # a pull request cannot exist without a push.
        if not isinstance(payload, dict) or payload.get("merged_outside_mm"):
            continue
        pushed = payload.get("pushed")
        if pushed is None:
            pushed = bool(payload.get("pr_url") or payload.get("pr_exists"))
        if pushed is not True:
            continue
        head = payload.get("head_sha")
        if isinstance(head, str) and head and head not in heads:
            heads.append(head)
    return tuple(heads)


def awaiting_merge(conn: sqlite3.Connection, task_id: int | None) -> str:
    """Why a delivered task still needs its slot, or "" when it does not.

    A delivery is over once the task records its merge (the heartbeat records one
    it sees on the forge; `mm deliver <id> --merged <sha>` records one by hand), or
    the heartbeat last saw its pull request closed without one. A delivery made
    without a pull request has nothing to watch, so only a recorded merge or
    `mm task close` ends it.
    """
    if task_id is None:
        return ""
    task = store.get_task(conn, task_id)
    if task is None or task["status"] != "delivered":
        return ""
    if task["merged_sha"] or task["merged_at"]:
        return ""
    from middle_manager import merge_card

    if merge_card.closed_unmerged(conn, int(task_id)):
        return ""
    ways_out = (
        f"the heartbeat records the merge when it sees it, `mm deliver {task_id} --merged "
        f"<sha>` records one by hand, and `mm task close {task_id}` gives the slot back"
    )
    last = merge_card._last_delivery(conn, int(task_id))
    try:
        had_pr = (
            json.loads(last["payload"] or "{}").get("pr_exists", True) is not False
            if last
            else True
        )
    except ValueError:
        had_pr = True
    if not had_pr:
        return (
            f"task {task_id} was delivered without a pull request and no merge is recorded; "
            f"{ways_out}"
        )
    return (
        f"task {task_id} is delivered but its pull request has not merged or closed; the "
        f"review, stack and merge commands still use this checkout ({ways_out})"
    )


# --------------------------------------------------------------------------- #
# Pool directories on disk — the slots no lease in this database owns
# --------------------------------------------------------------------------- #


def _resolved(path: str | Path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _pool_root_under(path: str, home: Path) -> Path | None:
    """The pool root a recorded worktree path sits in, if it is under ``home``."""
    try:
        rel = Path(path).relative_to(home)
    except ValueError:
        return None
    return home / rel.parts[0] if rel.parts else None


def pool_roots(conn: sqlite3.Connection | None = None) -> list[Path]:
    """Every directory that hands out worktree slots on this machine.

    Three sources, because no single one is complete: the plain pool this process
    creates, the treehouse pool root for each registered repo (treehouse names it
    ``<repo>-<hash>``, so it is matched by prefix), and the root implied by any
    worktree path this database has ever recorded — which is how slots left by an
    earlier mm instance are found at all.
    """
    conn = conn or init_db()
    home = treehouse_home()
    roots: list[Path] = []
    seen: set[str] = set()

    def offer(candidate: Path) -> None:
        key = _resolved(candidate)
        if key in seen:
            return
        seen.add(key)
        if candidate.is_dir():
            roots.append(candidate)

    offer(worktree_pools_dir())
    for repo_row in store.list_repos(conn):
        with contextlib.suppress(OSError):
            for match in sorted(home.glob(f"{repo_row['name']}-*")):
                offer(match)
    for row in conn.execute("SELECT worktree_path FROM leases").fetchall():
        root = _pool_root_under(row["worktree_path"] or "", home)
        if root is not None:
            offer(root)
    return roots


def _is_checkout(path: Path) -> bool:
    return (path / ".git").exists()


def _slot_checkout(slot: Path) -> Path | None:
    """The git checkout in a pool slot: the slot itself, or the one directory inside it."""
    if _is_checkout(slot):
        return slot
    try:
        children = sorted(p for p in slot.iterdir() if p.is_dir())
    except OSError:
        return None
    for child in children:
        if _is_checkout(child):
            return child
    return None


def _main_repo_of(checkout: str) -> str:
    """The base clone a linked worktree belongs to, or "" when it cannot be told."""
    rc, out = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], checkout)
    if rc != 0 or not out:
        rc, out = _git(["rev-parse", "--git-common-dir"], checkout)
        if rc != 0 or not out:
            return ""
        out = str((Path(checkout) / out).resolve()) if not Path(out).is_absolute() else out
    common = Path(out)
    return _resolved(common.parent if common.name == ".git" else common)


def _branch_of(checkout: str) -> str:
    rc, out = _git(["rev-parse", "--abbrev-ref", "HEAD"], checkout)
    return out if rc == 0 else ""


def managed_base_clones(conn: sqlite3.Connection) -> dict[str, str]:
    """Base clone path -> repo name, for the clones this instance actually owns.

    Only clones under ``.mm/repos/`` count, which is where ``mm repo add`` puts
    every one of them. This map is the whole ownership test for an orphan.
    """
    root = _resolved(repos_dir())
    out: dict[str, str] = {}
    for row in store.list_repos(conn):
        path = _resolved(row["local_path"])
        if path == root or path.startswith(root + os.sep):
            out[path] = row["name"]
    return out


def _secret_files(entry: WorktreeEntry, work: list[str]) -> dict[str, str]:
    """The new files in the slot the secret-file gate catches, with why."""
    from middle_manager import file_gate

    try:
        repo_row = store.get_repo(init_db(), entry.repo) if entry.repo else None
        caught = autocommit.gated_files(entry.checkout, file_gate.rules_for(repo_row))
    except Exception:  # noqa: BLE001 - naming them is a courtesy; the slot stays regardless
        return {}
    return {path: why for path, why in caught.items() if path in set(work)}


def _evidence_dir_for(
    conn: sqlite3.Connection, task_id: int | None, repo_value, checkout: str
) -> str:
    """The evidence directory the task was dispatched with, else the repository's,
    checked again against the slot's checkout: prune deletes what is under it."""
    from middle_manager import environment

    recorded = store.get_task_env(conn, task_id, environment.EVIDENCE_DIR_KEY) if task_id else None
    existing = checkout if checkout and os.path.isdir(checkout) else None
    return environment.usable_evidence_dir(recorded or repo_value, checkout=existing)


def orphan_slots(
    repo: str | None = None, *, conn: sqlite3.Connection | None = None
) -> list[WorktreeEntry]:
    """Slot directories on disk that no active lease owns, inspected like any other.

    A directory is only reported when it is recognisably a checkout, so an
    unrelated file someone dropped in a pool root is never a prune candidate.

    Sitting in a pool root does **not** make a slot ours. A treehouse home holds
    this instance's pools next to the user's own for the same repositories —
    ``acme-backend-58a49b`` beside ``acme-backend-e5cc8b`` —
    and both match the same name glob. So ownership is decided by the checkout's
    base clone: only a slot whose main repository is one of this instance's base
    clones under ``.mm/repos/`` is ever a candidate. Anything else is marked
    unmanaged and can never be reclaimed, however clean and however pushed.
    """
    conn = conn or init_db()
    owned = set()
    for row in conn.execute("SELECT worktree_path FROM leases WHERE status = 'active'").fetchall():
        path = row["worktree_path"] or ""
        owned.add(_resolved(path))
        owned.add(_resolved(Path(path).parent))
    # A slot no lease owns can still be the recorded worktree of a task that is
    # not over — a failed worker whose lease was handed back while its task is
    # still `mm resume`-able. Task 158 lost its checkout that way on 2026-09-06
    # (issue #58). Such a slot is listed, with the task named, and never taken.
    resumable: dict[str, tuple[int, str]] = {}
    for row in conn.execute(
        "SELECT id, status, worktree_path FROM tasks WHERE worktree_path IS NOT NULL "
        "AND status NOT IN (?, ?, ?)",
        RECLAIMABLE_STATUSES,
    ).fetchall():
        for key in (_resolved(row["worktree_path"]), _resolved(Path(row["worktree_path"]).parent)):
            resumable.setdefault(key, (int(row["id"]), row["status"]))
    # A delivered task's slot stays with it until its pull request merges or closes,
    # even when its lease was handed back early. Every unmerged delivery is named,
    # not only the ones still waiting: one last seen closed is reclaimable, but prune
    # asks the forge about it first, and that needs the task. A reused slot can be
    # named by several deliveries; each of them is asked about.
    deliveries: dict[str, list[int]] = {}
    for row in conn.execute(
        "SELECT id, status, worktree_path FROM tasks WHERE worktree_path IS NOT NULL "
        "AND status = 'delivered' AND (merged_sha IS NULL OR merged_sha = '') "
        "AND merged_at IS NULL ORDER BY id"
    ).fetchall():
        for key in (
            _resolved(row["worktree_path"]),
            _resolved(Path(row["worktree_path"]).parent),
        ):
            resumable.setdefault(key, (int(row["id"]), row["status"]))
            deliveries.setdefault(key, []).append(int(row["id"]))
    # A merged task's slot, handed back to its pool (a treehouse return keeps the
    # directory), still has its delivered heads held by the merge.
    held_heads: dict[str, tuple[str, ...]] = {}
    for row in conn.execute(
        "SELECT id, worktree_path FROM tasks WHERE worktree_path IS NOT NULL "
        "AND (merged_sha IS NOT NULL OR merged_at IS NOT NULL)"
    ).fetchall():
        heads = merged_heads(conn, int(row["id"]))
        if heads:
            # A reused slot can have held several merged tasks; all their heads count.
            for key in (
                _resolved(row["worktree_path"]),
                _resolved(Path(row["worktree_path"]).parent),
            ):
                held_heads[key] = (*held_heads.get(key, ()), *heads)
    repos_by_path = managed_base_clones(conn)
    evidence_dirs = {
        row["name"]: row["evidence_dir"] or ""
        for row in conn.execute("SELECT name, evidence_dir FROM repos").fetchall()
    }

    entries: list[WorktreeEntry] = []
    for root in pool_roots(conn):
        try:
            children = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for slot in children:
            if _resolved(slot) in owned:
                continue
            checkout = _slot_checkout(slot)
            if checkout is None or _resolved(checkout) in owned:
                continue
            owner = repos_by_path.get(_main_repo_of(str(checkout)))
            if repo is not None and owner != repo:
                continue
            named_by = resumable.get(_resolved(slot)) or resumable.get(_resolved(checkout))
            delivered_here = tuple(
                dict.fromkeys(
                    [
                        *deliveries.get(_resolved(slot), []),
                        *deliveries.get(_resolved(checkout), []),
                    ]
                )
            )
            waiting = next(
                (why for why in (awaiting_merge(conn, t) for t in delivered_here) if why), ""
            )
            entry = WorktreeEntry(
                lease_id="",
                path=str(slot),
                repo=owner,
                task_id=named_by[0] if named_by else None,
                task_status=named_by[1] if named_by else None,
                branch=_branch_of(str(checkout)),
                orphaned=True,
                checkout_path=str(checkout),
                managed=owner is not None,
                awaiting_merge=waiting,
                deliveries=delivered_here,
                merged_heads=(
                    held_heads.get(_resolved(slot)) or held_heads.get(_resolved(checkout)) or ()
                ),
                evidence_dir=_evidence_dir_for(
                    conn,
                    named_by[0] if named_by else None,
                    evidence_dirs.get(owner or "", ""),
                    str(checkout),
                ),
            )
            entries.append(_inspect(entry))
    return entries


def remove_orphan_slot(entry: WorktreeEntry) -> None:
    """Give an unowned slot back: unregister the worktree, then take the directory.

    The base clone is asked to drop the worktree first so its administrative files
    go too; the slot directory itself is removed afterwards because a treehouse
    slot is a numbered wrapper around the checkout and would otherwise stay.

    The ownership check is repeated here rather than trusted from the caller: this
    is the one function that deletes a directory nobody recorded, and the cost of
    being wrong is the user's own uncommitted-or-not work.
    """
    if not entry.managed:
        raise LeaseError(
            f"refusing to remove {entry.path}: it is not a worktree of a base clone "
            "this instance manages"
        )
    main = _main_repo_of(entry.checkout)
    if main:
        rc, _out = _git(["worktree", "remove", "--force", entry.checkout], main)
        if rc != 0:
            _git(["worktree", "prune"], main)
    if Path(entry.path).exists():
        shutil.rmtree(entry.path, ignore_errors=True)
    if Path(entry.path).exists():
        raise LeaseError(f"{entry.path} is still on disk")


def list_worktrees(repo: str | None = None, *, include_orphans: bool = True) -> list[WorktreeEntry]:
    """Every leased slot and every orphaned one, with task, cleanliness, and size.

    Leases come first (newest first), then the slots on disk that no active lease
    owns. A failure to walk the pools never costs the caller the lease inventory —
    ``mm dispatch`` asks this question before every dispatch.
    """
    conn = init_db()
    rows = conn.execute(
        """
        SELECT l.id AS lease_id, l.worktree_path, l.branch, l.task_id, l.backend,
               r.name AS repo_name, r.local_path AS repo_path, r.evidence_dir AS evidence_dir,
               t.status AS task_status
        FROM leases l
        LEFT JOIN repos r ON r.id = l.repo_id
        LEFT JOIN tasks t ON t.id = l.task_id
        WHERE l.status = 'active'
        ORDER BY l.created_at DESC
        """
    ).fetchall()
    entries = []
    for row in rows:
        if repo is not None and row["repo_name"] != repo:
            continue
        entries.append(
            _inspect(
                WorktreeEntry(
                    lease_id=row["lease_id"],
                    path=row["worktree_path"],
                    repo=row["repo_name"],
                    task_id=row["task_id"],
                    task_status=row["task_status"],
                    branch=row["branch"],
                    backend=row["backend"],
                    repo_path=row["repo_path"] or "",
                    awaiting_merge=awaiting_merge(conn, row["task_id"]),
                    merged_heads=merged_heads(conn, row["task_id"]),
                    evidence_dir=_evidence_dir_for(
                        conn, row["task_id"], row["evidence_dir"], row["worktree_path"] or ""
                    ),
                )
            )
        )
    if include_orphans:
        # A pool walk crosses directories nobody here owns; it must never cost the
        # caller the lease inventory it actually asked for.
        with contextlib.suppress(Exception):
            entries.extend(orphan_slots(repo, conn=conn))
    return entries


def reclaimable_bytes(repo: str | None = None) -> int:
    """How much `mm worktree prune` would free right now, counting known sizes. Never raises."""
    return reclaimable_space(repo)[0]


def reclaimable_space(repo: str | None = None) -> tuple[int, int]:
    """``(bytes prune would free, reclaimable slots whose size is unknown)``. Never raises."""
    try:
        return known_bytes(e.size_bytes for e in list_worktrees(repo) if e.reclaimable)
    except Exception:  # noqa: BLE001 - an inventory failure must not break a caller
        return 0, 0


def _reopened(conn: sqlite3.Connection, entry: WorktreeEntry, *, record: bool) -> str:
    """Why a delivered slot freed by a *closed* pull request must stay after all, or "".

    The heartbeat looks at a closed pull request again only now and then, so a
    reopened one (or a new one on the same branch) can still read as closed here.
    Prune asks the forge once more about every unmerged delivery that names the
    slot before it takes it, and records what it saw (not on a dry run). The slot
    stays if any of them is open, or if the forge does not answer (offline, signed
    out, no `gh`, or too slow): a pull request nobody could check might be open.
    """
    for task_id in entry.deliveries or ((entry.task_id,) if entry.task_id else ()):
        why = _reopened_one(conn, entry, int(task_id), record=record)
        if why:
            return why
    return ""


def _reopened_one(
    conn: sqlite3.Connection, entry: WorktreeEntry, task_id: int, *, record: bool
) -> str:
    task = store.get_task(conn, task_id)
    if task is None or task["status"] != "delivered" or task["merged_sha"] or task["merged_at"]:
        return ""
    if not task["branch"]:
        return ""
    from middle_manager import merge_card, repos, stacks

    slug = None
    repo_row = (
        conn.execute("SELECT * FROM repos WHERE id = ?", (task["repo_id"],)).fetchone()
        if task["repo_id"]
        else None
    )
    if repo_row is not None:
        slug = repos.forge_slug(repo_row["forge_url"])
    cwd = stacks.existing_dir(entry.checkout, repo_row["local_path"] if repo_row else None)
    unanswered = (
        f"the forge did not answer about task {task_id}'s pull request (offline, signed "
        "out, or no `gh`), so prune cannot confirm it is still closed; the slot stays and "
        f"the next prune asks again (`mm task close {task_id}` gives it back now)"
    )
    try:
        pr = stacks.pull_request_for(task["branch"], cwd=cwd, slug=slug)
    except Exception:  # noqa: BLE001 - a forge hiccup must not take prune down
        return unanswered
    if not pr:
        return unanswered
    state = str(pr.get("state") or "").upper()
    if record:
        merge_card.record_observation(conn, task_id, {"pr": pr.get("number"), "state": state})
    if state in ("CLOSED", "MERGED"):
        return ""
    return (
        f"task {task_id}'s pull request #{pr.get('number')} is open on the forge "
        "again; the slot stays until it merges or closes"
    )


def prune(repo: str | None = None, *, dry_run: bool = False) -> dict:
    """Remove the worktrees of finished tasks that hold nothing unique.

    Returns what went, what stayed and why, and the bytes involved. ``dry_run``
    changes nothing on disk or in the database.
    """
    from middle_manager import compose

    conn = init_db()
    entries = list_worktrees(repo)
    removed: list[dict] = []
    skipped: list[dict] = []
    stacks: list[dict] = []
    for entry in entries:
        record = {
            "lease": entry.lease_id,
            "task_id": entry.task_id,
            "task_status": "orphaned" if entry.orphaned else entry.task_status,
            "path": entry.path,
            "branch": entry.branch,
            "repo": entry.repo,
            "size_bytes": entry.size_bytes,
            "reason": entry.reason,
            "orphaned": entry.orphaned,
        }
        reopened = _reopened(conn, entry, record=not dry_run) if entry.reclaimable else ""
        if reopened:
            entry.reclaimable = False
            record["reason"] = reopened
        if not entry.reclaimable:
            record["dirty"] = entry.dirty
            record["unpushed_commits"] = entry.unpushed_commits
            skipped.append(record)
            continue
        if dry_run:
            removed.append(record)
            continue
        if entry.orphaned:
            # No lease to release and no task to stamp: the directory is the whole
            # record, so removing it is the whole operation.
            try:
                remove_orphan_slot(entry)
            except (LeaseError, OSError) as exc:
                record["reason"] = f"could not remove: {exc}"
                skipped.append(record)
                continue
            removed.append(record)
            store.append_event(conn, kind="worktree_pruned", payload=record)
            continue
        lease = Lease(
            id=entry.lease_id,
            repo_id=None,
            task_id=entry.task_id,
            branch=entry.branch,
            worktree_path=entry.path,
            base_sha=None,
            backend=entry.backend,
        )
        try:
            # The branch is kept: every commit on it is already on a remote, and a
            # kept branch costs nothing while a deleted one cannot be undone.
            LeaseManager(lease.backend).release(
                lease, repo_path=entry.repo_path, remove_branch=False
            )
        except LeaseError as exc:
            record["reason"] = f"could not remove: {exc}"
            skipped.append(record)
            continue
        kept = _sweep_returned_slot(entry, conn)
        if kept:
            record["kept_on_disk"] = kept
        removed.append(record)
        task = store.get_task(conn, entry.task_id) if entry.task_id else None
        store.append_event(
            conn,
            kind="worktree_pruned",
            payload=record,
            run_id=task["run_id"] if task else None,
            task_id=entry.task_id,
        )
        # The slot is gone, so the per-task database that ran alongside it has
        # nothing left to serve. Reclaiming disk and leaving the stack up was how
        # fifteen of them accumulated until Docker ran out of networks.
        torn_down = compose.teardown_for_task(entry.task_id, trigger="worktree prune", conn=conn)
        if torn_down:
            stacks.append(torn_down)

    reclaimed, reclaimed_unknown = known_bytes(
        r["size_bytes"] for r in removed if not r.get("kept_on_disk")
    )
    held, held_unknown = known_bytes(r["size_bytes"] for r in skipped)
    return {
        "dry_run": dry_run,
        "repo": repo,
        "removed": removed,
        "skipped": skipped,
        "compose": stacks,
        # Only what actually left the disk. A dry run reports what would.
        # Known sizes only; the ``*_unknown`` counts say how many slots ``du`` could
        # not size in time.
        "reclaimed_bytes": reclaimed,
        "reclaimed_unknown": reclaimed_unknown,
        "held_bytes": held,
        "held_unknown": held_unknown,
    }


def _sweep_returned_slot(entry: WorktreeEntry, conn: sqlite3.Connection) -> str | None:
    """Delete a slot its lease's release left on disk. Returns why it stayed, or None.

    A treehouse ``return`` hands the slot back to its pool, and the pool keeps the
    directory for the next lease. Prune exists to free disk, so before this a pass
    released the lease, counted the slot's bytes as reclaimed, and left the
    directory, which the next pass found as an orphan and only then deleted
    (issue #110). The slot now goes in the same pass, through
    :func:`remove_orphan_slot`. It is inspected afresh and has to meet the same
    rules any orphan meets (managed by this instance, clean, every commit on a
    remote).
    """
    if not Path(entry.path).exists():
        return None
    leftover = next(
        (
            orphan
            for orphan in orphan_slots(entry.repo, conn=conn)
            if entry.path in (orphan.path, orphan.checkout)
        ),
        None,
    )
    if leftover is None:
        return "the lease was released but its directory is still on disk"
    if not leftover.reclaimable:
        return f"the lease was released; the directory stays: {leftover.reason}"
    try:
        remove_orphan_slot(leftover)
    except (LeaseError, OSError) as exc:
        return f"the lease was released but the directory could not be removed: {exc}"
    return None


def human_bytes(n: int | None) -> str:
    if n is None:
        return "unknown"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"
