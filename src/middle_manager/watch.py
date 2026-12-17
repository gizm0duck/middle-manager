"""A heartbeat for the manager: one line of team state on a cadence.

The runtime contract asks the manager to check on every in-flight worker every
5–10 minutes and relay what it sees — even when nothing changed. This command is
the mechanism. Each tick prints one digest line: the in-flight tasks with their
liveness and current phase, the tasks waiting on the manager, the pull requests
the finished work is sitting in (with their CI verdict), the events that arrived
since the previous tick, and the size of the open ledger. A harness monitor wakes
the manager on every line, and the manager relays it. ``--once`` prints a single
tick for scripts and tests.

It exists because on 2026-08-31 a finished worker sat unpushed and a steer went
undelivered while the manager waited, silently, on completion watchers that had
nothing to say — and the user had to ask whether anyone was watching. The pull
request segment exists for the other half of that wait: once work is delivered,
what the manager is actually waiting on is CI, and hand-arming one watcher per
pull request is the same silent failure in a different costume.

The heartbeat is loud while there is something to watch and silent when there is
not. After two consecutive idle ticks it says so once and then prints nothing
until the team has news again — because on 2026-09-04 a finished run left the
watch announcing "no workers in flight" every five minutes for over an hour, and
every one of those ticks woke the manager to relay nothing.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from middle_manager import awake, board, companions, git_door, health, process_group, unseen
from middle_manager.paths import mm_home, run_dir
from middle_manager.state import init_db

DEFAULT_INTERVAL_SECONDS = 300.0

#: How the listener is armed so each tick wakes the manager. On 2026-12-17 it was a
#: background shell command, which wakes the session only when it exits, and every
#: tick went unread.
LISTENER_HOW = (
    "in Claude Code, with the Monitor tool, so each tick line is a notification; "
    "never a background Bash command, which reports only when it exits"
)

# Statuses that mean "the manager owes this task an action" right now.
# A failed task is one too: its worker ended without a result, and only a resume
# or a close moves it on. The board and the pickup context list it the same way.
NEEDS_ME = ("worker_done", "worker_stopped", "blocked", "needs_recovery", "failed")

# Statuses whose work has left the worktree, so a pull request may exist for it.
PR_TRACKED = ("worker_done", "delivered")

# A task in one of these is over: its pull request is no longer the heartbeat's.
PR_ABANDONED = ("closed", "cancelled")

#: The tasks whose branch the heartbeat asks the forge about: any task with a
#: recorded pull request (a `delivered` event that opened or found one), whatever
#: its status now, and a finished task's branch, until a merge is on the record. A
#: delivered task resumed for a follow-up turn ends `worker_stopped` or `blocked`
#: as easily as `worker_done`, and its pull request can merge on the forge
#: meanwhile; tracking by status alone dropped it, so the merge was never recorded.
TRACKED_SQL = (
    "(t.status IN ({tracked}) OR EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id "
    "AND e.kind = 'delivered' AND (json_extract(e.payload, '$.pr_url') IS NOT NULL "
    "OR json_extract(e.payload, '$.pr_exists') = 1))) AND t.status NOT IN ({abandoned}) "
    "AND t.branch IS NOT NULL AND t.branch != '' "
    "AND (t.merged_sha IS NULL OR t.merged_sha = '')"
).format(tracked=",".join("?" for _ in PR_TRACKED), abandoned=",".join("?" for _ in PR_ABANDONED))

# Event kinds that are provider chatter, not news the manager relays.
NOISE_PREFIXES = ("worker_item.", "worker_thread.", "worker_turn.", "hook_")

# A heartbeat must not hang on a slow forge; an unanswered query is "unknown".
GH_TIMEOUT_SECONDS = 30.0

# The `gh pr checks --json bucket` values that mean the run is not green.
CI_BAD_BUCKETS = ("fail", "cancel")

#: What :func:`_run_gh` returns when ``gh`` is not there to run (no forge tool at all).
NO_TOOL = 127
#: What :func:`_run_gh` returns when ``gh`` ran past :data:`GH_TIMEOUT_SECONDS`.
TIMED_OUT = 124
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}\Z")


def _latest_phase(conn: sqlite3.Connection, task_id: int) -> str | None:
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'worker_progress' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload"]).get("phase")
    except (TypeError, ValueError):
        return None


def max_event_id(conn: sqlite3.Connection | None = None) -> int:
    conn = conn or init_db()
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM events").fetchone()
    return int(row["m"])


def _run_gh(args: list[str], cwd: str | None = None) -> tuple[int, str]:
    """Run one read-only ``gh`` query. Returns (exit code, stdout).

    The single seam every pull-request lookup goes through, so tests fake the
    forge by replacing this function and never shell out. A missing, broken, or
    slow ``gh`` is not an error here: it returns a non-zero code and the caller
    reports the pull request state as unknown rather than failing the tick.
    :data:`NO_TOOL` means there is no ``gh`` to ask; :data:`TIMED_OUT` means it did
    not answer in time, which the heartbeat treats as an unreachable forge.
    """
    # Plain ``gh`` only: ``gh-axi`` is a different command surface (``--fields``
    # instead of ``--json``, no ``checks --json``), and on 2026-09-04 the first
    # live tick showed every historical branch as ``ci: unknown`` because the
    # resolver had preferred the wrapper.
    tool = companions.companion_bin("gh")
    if tool is None:
        return (127, "")
    try:
        # In a process group of its own: at the limit gh and the helpers it started
        # are stopped together, not gh alone.
        proc = process_group.run([tool, *args], cwd=cwd, timeout=GH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # A forge that did not answer in time is unreachable, not absent: the
        # heartbeat says so once and backs off (see ForgeLooks).
        return (TIMED_OUT, "")
    except (OSError, subprocess.SubprocessError):
        return (127, "")
    # `gh pr checks` exits non-zero when checks are failing or pending, so the
    # exit code is advice, not a verdict: the caller judges the payload.
    return (proc.returncode, proc.stdout)


def _load_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _ci_verdict(checks: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Summarise `gh pr checks` rows as pass/fail/pending/none, naming what failed."""
    if not checks:
        return ("none", [])
    buckets = {str(c.get("bucket") or "").lower() for c in checks}
    failing = sorted(
        str(c.get("name") or "a check")
        for c in checks
        if str(c.get("bucket") or "").lower() in CI_BAD_BUCKETS
    )
    if failing or buckets & set(CI_BAD_BUCKETS):
        return ("fail", failing)
    if "pending" in buckets:
        return ("pending", [])
    # Everything else — green, or skipped, which blocks nothing — reads as pass.
    return ("pass", [])


def _lookup_pr(branch: str, cwd: str | None) -> dict[str, Any]:
    """The forge's view of one branch: its pull request, mergeability, and CI."""
    unknown = {"known": False, "pr": None, "ci": "unknown", "failing": []}
    if cwd is None:
        return unknown
    from middle_manager import forge

    if forge.is_bitbucket():
        return forge.lookup(branch, cwd)
    code, out = _run_gh(
        [
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "all",
            "--json",
            "number,state,mergeable,mergeStateStatus,baseRefName,mergedAt,mergeCommit,headRefOid",
        ],
        cwd=cwd,
    )
    rows = _load_json(out)
    if code != 0 or not isinstance(rows, list):
        return unknown
    if not rows:
        return {"known": True, "pr": None, "ci": "none", "failing": []}
    found = _pr_entry(rows[0])
    if found is None:
        return unknown
    if found["state"] != "OPEN":
        return found  # a merged or closed pull request has nothing left to run
    code, out = _run_gh(["pr", "checks", str(found["pr"]), "--json", "name,bucket"], cwd=cwd)
    checks = _load_json(out)
    if isinstance(checks, list):
        found["ci"], found["failing"] = _ci_verdict(checks)
    return found


def _pr_entry(row: object) -> dict[str, Any] | None:
    """The heartbeat's entry for one forge row (``gh pr list --json`` or GraphQL), CI unread."""
    if not isinstance(row, dict):
        return None
    merge_commit = row.get("mergeCommit")
    merge_oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
    state = str(row.get("state") or "").upper()
    found = {
        "known": True,
        "pr": row.get("number"),
        "base": row.get("baseRefName"),
        "state": state,
        "mergeable": str(row.get("mergeable") or "UNKNOWN").upper(),
        "merge_state": str(row.get("mergeStateStatus") or "UNKNOWN").upper(),
        "ci": "unknown",
        "failing": [],
        # Keep this an actual bool. Reconciliation below uses ``is True`` so a
        # fake or malformed forge payload such as "true"/1 cannot record a merge.
        "merged": bool(
            state == "MERGED"
            and isinstance(row.get("mergedAt"), str)
            and row.get("mergedAt")
            and isinstance(merge_oid, str)
            and _SHA_RE.fullmatch(merge_oid)
        ),
        "merge_commit": merge_oid if isinstance(merge_oid, str) else None,
        # The head the pull request is at, or merged at: compared with the reviewed
        # head before a merge is recorded.
        "head": row.get("headRefOid") if isinstance(row.get("headRefOid"), str) else None,
    }
    return found


#: The most branches one query names; a repository with more is asked in parts.
PRS_PER_QUERY = 100

#: Everything the heartbeat reads about one pull request, CI included, in one node.
#: A check run carries its workflow and event, so two runs of one name are told
#: apart as ``gh pr checks`` tells them apart; ``pageInfo`` says whether the first
#: hundred contexts were all of them.
_PR_FRAGMENT = """
fragment pr on PullRequest {
  number state mergeable mergeStateStatus baseRefName mergedAt headRefOid
  mergeCommit { oid }
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) {
    pageInfo { hasNextPage }
    nodes {
      __typename
      ... on CheckRun {
        name status conclusion startedAt
        checkSuite { workflowRun { event workflow { name } } }
      }
      ... on StatusContext { context state createdAt }
    }
  } } } } }
}
"""


def _prs_query(branches: list[str]) -> list[str]:
    """The ``gh`` arguments for one GraphQL query that reads every branch of one repository.

    Each branch is a variable (``-f`` sends it as a raw string, never parsed), so a
    branch name cannot change the query. ``{owner}`` and ``{repo}`` are filled by
    ``gh`` from the folder the query runs in, as ``gh pr list`` does. The newest pull
    request per branch, in any state, as ``gh pr list --head B --state all`` returns.
    """
    names = [f"b{i}" for i in range(len(branches))]
    params = "".join(f", ${n}: String!" for n in names)
    fields = " ".join(
        f"{n}: pullRequests(headRefName: ${n}, first: 1, states: [OPEN, MERGED, CLOSED], "
        "orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...pr } }"
        for n in names
    )
    query = (
        f"query($owner: String!, $repo: String!{params}) {{ rateLimit {{ remaining resetAt }} "
        f"repository(owner: $owner, name: $repo) {{ {fields} }} }}" + _PR_FRAGMENT
    )
    args = ["api", "graphql", "-F", "owner={owner}", "-F", "repo={repo}"]
    for name, branch in zip(names, branches, strict=True):
        args += ["-f", f"{name}={branch}"]
    return [*args, "-f", f"query={query}"]


def _check_bucket(node: dict[str, Any]) -> str:
    """A rollup context's bucket, as ``gh pr checks --json bucket`` names it."""
    state = node.get("state")  # a commit status
    if not state:
        state = node.get("status")  # a check run: its conclusion once it completed
        if str(state or "").upper() == "COMPLETED":
            state = node.get("conclusion")
    state = str(state or "").upper()
    if state == "SUCCESS":
        return "pass"
    if state in ("SKIPPED", "NEUTRAL"):
        return "skipping"
    if state in ("ERROR", "FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"):
        return "fail"
    if state == "CANCELLED":
        return "cancel"
    return "pending"


class _Unreadable(Exception):
    """A forge answer that does not have the shape the query asks for."""


def _dict_or_none(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Unreadable(f"expected an object, got {type(value).__name__}")
    return value


def _list_or_empty(value: object) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _Unreadable(f"expected a list, got {type(value).__name__}")
    return value


def _same_check(context: dict[str, Any]) -> tuple | None:
    """What makes two rollup contexts the same check, or None when it cannot be told.

    A check run is the same check as another only with the same name, workflow and
    event, as ``gh pr checks`` counts them; a run whose workflow or event is not
    reported is never taken for another. A commit status is one per context.
    """
    if context.get("__typename") == "StatusContext" or "context" in context:
        return ("status", str(context.get("context") or ""))
    suite = _dict_or_none(context.get("checkSuite")) or {}
    run = _dict_or_none(suite.get("workflowRun")) or {}
    workflow = (_dict_or_none(run.get("workflow")) or {}).get("name")
    event = run.get("event")
    if not workflow or not event:
        return None
    return ("run", str(context.get("name") or ""), str(workflow), str(event))


def _rollup_checks(node: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The head commit's checks as ``gh pr checks`` rows, or None when they are not all here.

    A newer run replaces an older one only when it is the same check (see
    :func:`_same_check`); every other run counts on its own, so a failure is never
    hidden behind a pass of the same bare name. A rollup with more contexts than
    were read is None (unknown), never a pass from part of the list. An answer of
    the wrong shape raises :class:`_Unreadable`.
    """
    commits = _list_or_empty((_dict_or_none(node.get("commits")) or {}).get("nodes"))
    if not commits:
        return []
    commit = _dict_or_none((_dict_or_none(commits[-1]) or {}).get("commit")) or {}
    rollup = _dict_or_none(commit.get("statusCheckRollup")) or {}
    contexts = _dict_or_none(rollup.get("contexts")) or {}
    if (_dict_or_none(contexts.get("pageInfo")) or {}).get("hasNextPage"):
        return None
    rows: list[dict[str, Any]] = []
    newest: dict[tuple, tuple[str, int]] = {}
    for context in _list_or_empty(contexts.get("nodes")):
        if not isinstance(context, dict):
            raise _Unreadable("a check that is not an object")
        name = str(context.get("name") or context.get("context") or "a check")
        when = str(context.get("startedAt") or context.get("createdAt") or "")
        row = {"name": name, "bucket": _check_bucket(context)}
        key = _same_check(context)
        if key is None:
            rows.append(row)
        elif key not in newest:
            newest[key] = (when, len(rows))
            rows.append(row)
        elif when >= newest[key][0]:
            rows[newest[key][1]] = row
            newest[key] = (when, newest[key][1])
    return rows


def _rate_limited(payload: object) -> bool:
    """Does a forge answer say the account's rate limit is spent?"""
    if not isinstance(payload, dict):
        return False
    errors = payload.get("errors") if isinstance(payload.get("errors"), list) else []
    said = [str(payload.get("message") or "")]
    for error in errors:
        if isinstance(error, dict):
            if str(error.get("type") or "").upper() == "RATE_LIMITED":
                return True
            said.append(str(error.get("message") or ""))
    return any("rate limit" in text.lower() for text in said)


def _error_scopes(errors: list[Any]) -> tuple[set[str], set[str], bool]:
    """Which aliases an answer's errors name: whole pull requests, check rollups only, or
    none in particular (then every rollup in the answer is in doubt)."""
    nodes: set[str] = set()
    rollups: set[str] = set()
    anywhere = False
    for error in errors:
        path = error.get("path") if isinstance(error, dict) else None
        if not isinstance(path, list) or len(path) < 2 or path[0] != "repository":
            anywhere = True
            continue
        alias = str(path[1])
        if "commits" in path[2:]:
            rollups.add(alias)
        else:
            nodes.add(alias)
    return nodes, rollups, anywhere


def _usable(entry: dict[str, Any]) -> bool:
    """Did the forge report this pull request's own number and state?"""
    pr = entry.get("pr")
    return (
        isinstance(pr, int)
        and not isinstance(pr, bool)
        and entry.get("state") in ("OPEN", "MERGED", "CLOSED")
    )


def _read_part(
    part: list[str], repository: dict[str, Any], errors: list[Any]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each branch's entry from one answer, and the branches it gave nothing usable for.

    An error is scoped to what it names: a pull request the error names is held, a
    check rollup it names makes only that pull request's CI unknown, and every other
    pull request is read as answered.
    """
    bad_nodes, bad_rollups, anywhere = _error_scopes(errors)
    entries: dict[str, dict[str, Any]] = {}
    held: list[str] = []
    for i, branch in enumerate(part):
        alias = f"b{i}"
        found = _dict_or_none(repository.get(alias))
        if found is None or alias in bad_nodes:
            held.append(branch)
            continue
        nodes = _list_or_empty(found.get("nodes"))
        if not nodes:
            entries[branch] = {"known": True, "pr": None, "ci": "none", "failing": []}
            continue
        node = _dict_or_none(nodes[0])
        entry = _pr_entry(node) if node is not None else None
        if entry is None or not _usable(entry):
            held.append(branch)
            continue
        if entry["state"] == "OPEN":
            checks = None if alias in bad_rollups or anywhere else _rollup_checks(node)
            if checks is not None:
                entry["ci"], entry["failing"] = _ci_verdict(checks)
        entries[branch] = entry
    return entries, held


def _lookup_prs(branches: list[str], cwd: str | None) -> dict[str, Any]:
    """The forge's view of every branch of one repository, in one call.

    Returns ``{"entries": {branch: entry}, "held": [branch], "trouble": None |
    "rate_limited" | "unreachable" | "unreadable", "rate": {...}}``. A branch the
    answer gave nothing usable for is ``held``: the caller keeps what it last saw.
    Only an answer with no usable data at all (a failed call, a rate limit, an answer
    of the wrong shape) is trouble, and then nothing is returned: nothing is read
    into a failure. A machine with no ``gh`` is not trouble; its branches are
    simply unknown.
    """
    unknown = {"known": False, "pr": None, "ci": "unknown", "failing": []}
    all_unknown = {
        "entries": {b: dict(unknown) for b in branches},
        "held": [],
        "trouble": None,
        "rate": {},
    }
    if cwd is None:
        return all_unknown
    entries: dict[str, dict[str, Any]] = {}
    held: list[str] = []
    rate: dict[str, Any] = {}

    def failed(kind: str) -> dict[str, Any]:
        return {"entries": {}, "held": list(branches), "trouble": kind, "rate": {}}

    for start in range(0, len(branches), PRS_PER_QUERY):
        part = branches[start : start + PRS_PER_QUERY]
        code, out = _run_gh(_prs_query(part), cwd=cwd)
        if code == NO_TOOL:
            return all_unknown
        payload = _load_json(out)
        if _rate_limited(payload):
            return failed("rate_limited")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or data.get("repository") is None:
            return failed("unreachable")
        try:
            repository = _dict_or_none(data["repository"]) or {}
            errors = _list_or_empty(payload.get("errors"))
            part_entries, part_held = _read_part(part, repository, errors)
        except _Unreadable:
            return failed("unreadable")
        if not part_entries:
            # Nothing usable in this part: a failed lookup for the repository.
            return failed("unreachable" if code != 0 or errors else "unreadable")
        entries.update(part_entries)
        held += part_held
        if isinstance(data.get("rateLimit"), dict):
            rate = data["rateLimit"]
    return {"entries": entries, "held": held, "trouble": None, "rate": rate}


def _first_existing(*paths: str | None) -> str | None:
    for path in paths:
        if path and os.path.isdir(path):
            return path
    return None


#: A closed pull request can be reopened, or a new one opened on the same branch,
#: so a closed branch is asked about again this often instead of never.
CLOSED_RECHECK_SECONDS = 1800.0

#: How many closed branches may come due for a fresh look in one tick.
CLOSED_RECHECKS_PER_TICK = 5


def is_settled(entry: dict[str, Any]) -> bool:
    """Has this pull request stopped moving for now? Merged is final; closed is rechecked.

    Only a complete answer settles: a merge with its merge commit and its head. The
    forge fills the merge commit a moment after the state flips, so a half answer is
    read again on the next tick instead of being kept for the life of the process.
    """
    if not entry.get("known"):
        return False
    if entry.get("state") == "CLOSED":
        return True
    if entry.get("state") != "MERGED" or entry.get("merged") is not True:
        return False
    merged_sha, head = entry.get("merge_commit"), entry.get("head")
    return (
        isinstance(merged_sha, str)
        and _SHA_RE.fullmatch(merged_sha) is not None
        and isinstance(head, str)
        and re.fullmatch(r"[0-9a-fA-F]{12,40}", head) is not None
    )


#: How long an unchanged pull request's last look stands before the heartbeat asks
#: the forge again. ``[forge] pr_recheck_minutes`` in the config sets it.
DEFAULT_PR_RECHECK_SECONDS = 300.0

#: How soon a pull request is asked about again when it was delivered within
#: :data:`FRESH_WINDOW_SECONDS`, or when its last look changed something.
FRESH_PR_RECHECK_SECONDS = 60.0
FRESH_WINDOW_SECONDS = 1800.0

#: The first wait after the forge fails to answer; it doubles up to the cap.
FORGE_BACKOFF_SECONDS = 60.0
FORGE_BACKOFF_MAX_SECONDS = 1800.0

#: Below this many GraphQL points left in the hour, the heartbeat stops asking
#: until the window resets, so the user's own ``gh`` keeps working.
RATE_LIMIT_FLOOR = 250

#: The back-off scope a spent rate limit sets: the limit is the account's, not a repository's.
_ACCOUNT = "*"


#: What a look is kept under: the repository's key (``repo:<id>``, or ``dir:<folder>``
#: for a task with no registered repository) and the branch.
LookId = tuple[str, str]


def _complete(entry: dict[str, Any]) -> bool:
    """Is this a whole answer? A merge needs its merge commit and its head."""
    if entry.get("state") == "MERGED":
        return is_settled(entry)
    return True


class ForgeLooks:
    """What the long-running heartbeat last saw on the forge, and when to ask again.

    On 2026-12-04 the heartbeat asked ``gh`` about each of 26 open pull requests on
    every tick, two calls apiece: about 1,560 calls an hour at a tick a minute,
    against 5,000 an hour for the whole account, and a tick took about 11 s. So:

    - one query per repository reads every due branch (:func:`_lookup_prs`);
    - an unchanged pull request is asked about again only after ``recheck``
      seconds; one delivered in the last :data:`FRESH_WINDOW_SECONDS`, or whose
      last look changed something, after :data:`FRESH_PR_RECHECK_SECONDS`. A
      heartbeat that ticks no faster than that asks on every tick;
    - a forge that is rate-limited or does not answer is said once, backed off
      (doubling, capped), and nothing is read into it: each branch keeps its last
      look, marked ``cached`` and ``held`` so nothing is recorded or settled from it;
    - only a complete answer is kept as a look: a merge reported without its merge
      commit or its head is asked about again on the next tick.

    Every look is keyed by repository and branch (a :data:`LookId`), so the same
    branch name in two repositories is two questions. A look (``mm watch --once``)
    has none of this: it asks about every branch.
    """

    def __init__(
        self,
        *,
        recheck: float = DEFAULT_PR_RECHECK_SECONDS,
        tick_interval: float = 0.0,
        clock=None,
    ) -> None:
        self.recheck = float(recheck)
        self.tick_interval = float(tick_interval)
        self._clock = clock
        self.seen: dict[LookId, dict[str, Any]] = {}
        self.hold: dict[str, float] = {}
        self.backoff: dict[str, float] = {}
        self.trouble: dict[str, str] = {}
        # When each standing line was last said (see _pace_daily): the heartbeat
        # hands in the record it keeps on disk, so a restart repeats none.
        self.said: dict[str, float] = {}
        # Whether each repository has no forge, and when its remotes were read: once
        # per heartbeat process, then again at most daily.
        self.remotes_read: dict[str, tuple[float, bool]] = {}

    def now(self) -> float:
        return self._clock() if self._clock else time.monotonic()

    def due(self, look: LookId, clock: float, *, fresh: bool) -> bool:
        last = self.seen.get(look)
        if last is None:
            return True
        needed = self.recheck
        if fresh or last.get("moving"):
            needed = min(needed, FRESH_PR_RECHECK_SECONDS)
        return self.tick_interval >= needed or clock - float(last["at"]) >= needed

    def last(self, look: LookId) -> dict[str, Any] | None:
        found = self.seen.get(look)
        return dict(found["entry"]) if found else None

    def saw(self, look: LookId, entry: dict[str, Any], clock: float) -> None:
        if not entry.get("known"):
            return  # nothing learned: ask again next tick
        if not _complete(entry):
            # A half answer is no look: it neither stands as the last one nor starts
            # the re-check clock, so the next tick asks again.
            self.seen.pop(look, None)
            return
        before = self.seen.get(look)
        moving = before is not None and _look_key(before["entry"]) != _look_key(entry)
        self.seen[look] = {"entry": dict(entry), "at": clock, "moving": moving}

    def forget_all_but(self, looks: set[LookId]) -> None:
        for look in [found for found in self.seen if found not in looks]:
            del self.seen[look]

    def holding(self, key: str, clock: float) -> bool:
        return clock < max(self.hold.get(key, 0.0), self.hold.get(_ACCOUNT, 0.0))

    def failed(self, key: str, label: str, kind: str, clock: float) -> list[str]:
        """Back off after a failed call; the words to say, once per spell of trouble."""
        step = self.backoff.get(key, 0.0) * 2 or FORGE_BACKOFF_SECONDS
        step = min(step, FORGE_BACKOFF_MAX_SECONDS)
        self.backoff[key] = step
        scope = _ACCOUNT if kind == "rate_limited" else key
        self.hold[scope] = clock + step
        if scope in self.trouble:
            return []
        self.trouble[scope] = kind
        return [describe_forge_trouble(kind, label, wait=step)]

    def answered(
        self, key: str, label: str, rate: dict[str, Any], clock: float, wall: datetime
    ) -> list[str]:
        """The forge answered: clear the back-off, and stop early if the limit runs low."""
        news: list[str] = []
        self.backoff.pop(key, None)
        self.hold.pop(key, None)
        if self.trouble.pop(key, None):
            news.append(f"the forge answers again for {label}: pull request state is current")
        remaining = rate.get("remaining")
        counted = isinstance(remaining, int) and not isinstance(remaining, bool)
        if counted and remaining < RATE_LIMIT_FLOOR:
            wait = _seconds_until(rate.get("resetAt"), wall) or FORGE_BACKOFF_MAX_SECONDS
            self.hold[_ACCOUNT] = clock + wait
            if self.trouble.get(_ACCOUNT) != "rate_low":
                self.trouble[_ACCOUNT] = "rate_low"
                news.append(
                    f"GitHub's rate limit is nearly spent ({remaining} left this hour): "
                    "pull request state held from the last look, asking again in "
                    f"{_describe_wait(wait)}"
                )
            return news
        if self.trouble.pop(_ACCOUNT, None):
            news.append("GitHub answers again: pull request state is current")
        return news


def _forge_less(looks: ForgeLooks | None, key: str, row: sqlite3.Row) -> bool:
    """Has this tracked task's repository no forge to ask? (``repos.has_no_forge``)

    The heartbeat reads a repository's remotes once per process and again at most
    daily, not every tick; a look reads them each time.
    """
    from middle_manager import repos

    if looks is None:
        return repos.has_no_forge(row["local_path"], row["forge_url"])
    now = looks.now()
    read = looks.remotes_read.get(key)
    if read is None or not 0 <= now - read[0] < STANDING_LINE_SECONDS:
        read = (now, repos.has_no_forge(row["local_path"], row["forge_url"]))
        looks.remotes_read[key] = read
    return read[1]


def _look_key(entry: dict[str, Any]) -> tuple:
    return (
        entry.get("pr"),
        entry.get("state"),
        entry.get("ci"),
        tuple(entry.get("failing") or ()),
        _mergeability(entry),
        entry.get("head"),
    )


def _seconds_until(when: object, wall: datetime) -> float | None:
    try:
        then = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = (then - wall).total_seconds()
    return min(max(seconds, FORGE_BACKOFF_SECONDS), 3600.0)


def _describe_wait(seconds: float) -> str:
    from middle_manager.config import describe_duration

    return describe_duration(seconds)


def describe_forge_trouble(kind: str, label: str, *, wait: float | None) -> str:
    """One line for a forge that would not answer; ``wait`` is None for a look."""
    held = (
        f"pull request state held from the last look, asking again in {_describe_wait(wait)}"
        if wait is not None
        else "pull request state unknown on this look"
    )
    if kind == "rate_limited":
        return f"GitHub's rate limit is spent: {held}"
    if kind == "unreadable":
        return f"the forge's answer for {label} could not be read: {held}"
    return f"the forge did not answer for {label}: {held}"


def _recently_delivered(
    delivered_at: object, wall: datetime, within: float = FRESH_WINDOW_SECONDS
) -> bool:
    """Was this delivered less than ``within`` seconds before ``wall``? Unknown is not."""
    if not delivered_at:
        return False
    try:
        then = datetime.fromisoformat(str(delivered_at))
    except ValueError:
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return (wall - then).total_seconds() < within


def pr_states(
    conn: sqlite3.Connection,
    *,
    settled: dict[str, dict[str, Any]] | None = None,
    looks: ForgeLooks | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """One entry per delivered/finished task whose branch could still be on the forge.

    Four things keep the forge traffic proportional to live work rather than to
    the length of the history or the number of pull requests:

    - a task whose merge is on the record (``mm deliver --merged``) is never
      asked about again — a ``delivered`` task stays delivered forever, so
      without this every task ever shipped would cost a query every tick;
    - a pull request already observed merged in this process is served from
      ``settled``, and so is a closed one until :data:`CLOSED_RECHECK_SECONDS` have
      passed (a closed pull request can be reopened). A served entry is marked
      ``cached`` so it is not recorded again as a fresh look;
    - the branches still due are read with one query per repository, and a
      branch two tasks share is asked about once;
    - the heartbeat's ``looks`` serve a branch inside its re-check interval, and
      hold every branch of a repository whose forge is backing off (see
      :class:`ForgeLooks`).
    """
    return _pr_states(conn, settled=settled, looks=looks, now=now)[0]


def _pr_states(
    conn: sqlite3.Connection,
    *,
    settled: dict[str, dict[str, Any]] | None,
    looks: ForgeLooks | None,
    now: datetime | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """:func:`pr_states`, with what this tick has to say about the forge itself.

    No transaction is open and no lock is held while the forge is asked: every
    query runs before the tick writes anything. Every question, look and held mark
    is keyed by repository and branch, so one branch name in two repositories is two
    questions with two answers.
    """
    rows = conn.execute(
        "SELECT t.id AS task_id, t.status, t.branch, t.worktree_path, t.repo_id, "
        "r.local_path, r.name AS repo_name, r.forge_url, r.origin AS repo_origin, "
        "(SELECT MAX(e.created_at) FROM events e "
        "WHERE e.task_id = t.id AND e.kind = 'delivered') AS delivered_at "
        f"FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id WHERE {TRACKED_SQL} ORDER BY t.id",
        (*PR_TRACKED, *PR_ABANDONED),
    ).fetchall()
    settled = settled or {}
    clock = looks.now() if looks is not None else 0.0
    wall = now or datetime.now(UTC)

    def where(row: sqlite3.Row) -> tuple[str, str | None]:
        """The repository's key, and the folder its one query runs from."""
        if row["repo_id"] is not None:
            return f"repo:{row['repo_id']}", _first_existing(
                row["local_path"], row["worktree_path"]
            )
        cwd = _first_existing(row["worktree_path"], row["local_path"])
        return f"dir:{cwd}", cwd

    keyed = [(row, *where(row)) for row in rows]
    repo_of = {int(row["task_id"]): key for row, key, _cwd in keyed}

    def settled_for(key: str, branch: str) -> dict[str, Any] | None:
        """The settled look for this branch, only if it was taken in this repository."""
        found = settled.get(branch)
        if found is None or "task_id" not in found:
            return found
        if repo_of.get(int(found["task_id"])) != key:
            return None  # another repository's pull request, or one no longer tracked
        return found

    from middle_manager import repos

    groups: dict[str, dict[str, Any]] = {}
    asked: set[LookId] = set()
    news: list[str] = []
    forgeless: dict[str, bool] = {}
    for row, key, cwd in keyed:
        branch = str(row["branch"])
        if settled_for(key, branch) is not None or (key, branch) in asked:
            continue
        if row["repo_id"] is not None and key not in forgeless:
            # A repository with no forge is never asked: the answer would be a
            # failure that reads as an unreachable forge. It is said, with what it
            # costs, only while a delivered task waits on it: once, then daily.
            forgeless[key] = _forge_less(looks, key, row)
            waiting = health.forge_less_waiting(conn, int(row["repo_id"])) if forgeless[key] else []
            if waiting and (looks is None or _pace_daily(looks.said, f"forge:{key}", looks.now())):
                name = str(row["repo_name"])
                other = repos.forge_registration_of(conn, name, row["repo_origin"])
                news.append(health.describe_repo_without_forge(name, waiting, other))
        if forgeless.get(key):
            continue
        fresh = _recently_delivered(row["delivered_at"], wall)
        if looks is not None and not looks.due((key, branch), clock, fresh=fresh):
            continue
        asked.add((key, branch))
        label = row["repo_name"] or os.path.basename(cwd or "") or "a repository"
        group = groups.setdefault(key, {"cwd": cwd, "label": label, "branches": []})
        group["cwd"] = group["cwd"] or cwd
        group["branches"].append(branch)
    from middle_manager import forge

    bitbucket = forge.is_bitbucket()
    fetched: dict[LookId, dict[str, Any]] = {}
    held: set[LookId] = set()
    limited = False  # a look stops at the first rate limit: the limit is the account's
    for key, group in groups.items():
        if bitbucket:
            # Bitbucket has no query that reads many branches at once: each due
            # branch is still one lookup, but only when its re-check comes due.
            for branch in group["branches"]:
                fetched[(key, branch)] = forge.lookup(branch, group["cwd"])
            continue
        if limited or (looks is not None and looks.holding(key, clock)):
            held.update((key, branch) for branch in group["branches"])
            continue
        answer = _lookup_prs(group["branches"], group["cwd"])
        held.update((key, branch) for branch in answer.get("held", ()))
        if answer["trouble"]:
            if looks is not None:
                news += looks.failed(key, group["label"], answer["trouble"], clock)
            else:
                news.append(describe_forge_trouble(answer["trouble"], group["label"], wait=None))
                limited = answer["trouble"] == "rate_limited"
            continue
        if looks is not None:
            news += looks.answered(key, group["label"], answer["rate"], clock, wall)
        fetched.update(((key, branch), entry) for branch, entry in answer["entries"].items())
    if looks is not None:
        for look, entry in fetched.items():
            looks.saw(look, entry, clock)
    unknown = {"known": False, "pr": None, "ci": "unknown", "failing": []}
    states: list[dict[str, Any]] = []
    for row, key, _cwd in keyed:
        branch = str(row["branch"])
        found = settled_for(key, branch)
        if found is not None:
            entry = {**found, "cached": True}
        elif (key, branch) in fetched:
            entry = dict(fetched[(key, branch)])
        else:
            last = looks.last((key, branch)) if looks is not None else None
            if last is None:
                entry = dict(unknown)
            else:
                # Not asked this tick: inside its re-check interval, or held while the
                # forge backs off. Either way it is not a new look.
                entry = {**last, "cached": True}
                if (key, branch) in held:
                    entry["held"] = True
        entry["task_id"] = int(row["task_id"])
        entry["branch"] = branch
        entry["status"] = str(row["status"])
        states.append(entry)
    if looks is not None:
        looks.forget_all_but({(key, str(row["branch"])) for row, key, _cwd in keyed})
    return states, news


def settled_index(
    previous: dict[str, dict[str, Any]] | None,
    states: list[dict[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """The by-branch record of pull requests that stopped moving, for the next tick.

    A merged pull request stays for the life of the process. A closed one is kept
    for :data:`CLOSED_RECHECK_SECONDS` and then dropped, so the next tick asks the
    forge again: a reopened pull request gets its merge card back, and the
    heartbeat stops writing a stale CLOSED over a fresher look (prune asks the
    forge before it takes a slot, and records what it saw).

    At most :data:`CLOSED_RECHECKS_PER_TICK` expire in one call, oldest first, so
    a batch that closed together is asked about a few at a time. An entry this
    tick served from the cache is not a new look and never re-settles: re-adding
    it with a fresh time was how a dropped branch came straight back unasked.
    """
    now = time.monotonic() if now is None else now
    index = dict(previous or {})
    expired = sorted(
        (
            (float(entry.get("settled_at", now)), branch)
            for branch, entry in index.items()
            if entry.get("state") == "CLOSED"
            and now - float(entry.get("settled_at", now)) >= CLOSED_RECHECK_SECONDS
        ),
    )
    for _settled_at, branch in expired[:CLOSED_RECHECKS_PER_TICK]:
        del index[branch]
    for entry in states:
        branch = str(entry["branch"])
        if is_settled(entry) and not entry.get("cached") and branch not in index:
            index[branch] = {**entry, "settled_at": now}
    return index


def _mergeability(entry: dict[str, Any]) -> str:
    if entry.get("mergeable") == "CONFLICTING" or entry.get("merge_state") == "DIRTY":
        return "conflicts"
    if entry.get("merge_state") == "BEHIND":
        return "behind base"
    if entry.get("mergeable") == "MERGEABLE":
        return "mergeable"
    return "mergeability unknown"


def describe_pr(entry: dict[str, Any]) -> str | None:
    """The compact segment for one pull request, or ``None`` when there is nothing to say.

    Only *open* pull requests earn a standing segment. A merged or closed one is
    news exactly once, on the tick it flips, and the change list carries that;
    keeping it on the line forever would bury the live work behind the history.
    """
    if not entry.get("known"):
        # Nothing to relay: an unreadable forge is not news, and one line per
        # historical branch buried the live pull requests on the first live tick.
        return None
    if entry.get("pr") is None:
        return None  # branch has no pull request yet; the task line already says so
    if entry.get("state", "OPEN") != "OPEN":
        return None
    head = f"PR #{entry['pr']}"
    if entry.get("base"):
        head += f" -> {entry['base']}"
    ci = entry.get("ci", "unknown")
    if ci == "fail" and entry.get("failing"):
        ci = f"fail ({', '.join(entry['failing'])})"
    elif ci == "none":
        ci = "no checks"
    return f"{head}: ci {ci}, {_mergeability(entry)}"


def pr_index(states: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Keyed by pull request when there is one, else by branch, so ticks compare like with like."""
    index: dict[str, dict[str, Any]] = {}
    for entry in states:
        if not entry.get("known"):
            continue
        key = f"PR #{entry['pr']}" if entry.get("pr") else f"branch {entry['branch']}"
        index[key] = entry
    return index


def pr_changes(
    previous: dict[str, dict[str, Any]] | None, current: dict[str, dict[str, Any]]
) -> list[str]:
    """What flipped on the forge since the last tick, in words the manager can relay.

    ``previous`` is ``None`` on the very first tick — there is no "since" yet, so
    nothing has changed. An empty mapping is different: the last tick genuinely
    saw no pull requests, and one showing up now is news.
    """
    if previous is None:
        return []
    changes: list[str] = []
    for key, now in current.items():
        was = previous.get(key)
        if was is None:
            changes.append(f"{key} appeared")
            continue
        if was.get("state") != now.get("state") and now.get("state"):
            old_state = str(was.get("state", "unknown")).lower()
            changes.append(f"{key} {old_state} -> {str(now['state']).lower()}")
        if was.get("ci") != now.get("ci"):
            changes.append(f"{key} ci {was.get('ci', 'unknown')} -> {now.get('ci', 'unknown')}")
        if _mergeability(was) != _mergeability(now):
            changes.append(f"{key} {_mergeability(was)} -> {_mergeability(now)}")
    return changes


def tick(
    conn: sqlite3.Connection | None = None,
    *,
    since_event_id: int = 0,
    now: datetime | None = None,
    previous_prs: dict[str, dict[str, Any]] | None = None,
    settled_prs: dict[str, dict[str, Any]] | None = None,
    announce: bool = True,
    looks: ForgeLooks | None = None,
    step: Callable[[str], None] | None = None,
    interval: float | None = None,
) -> dict[str, Any]:
    """One snapshot of team state, plus the events that arrived since ``since_event_id``.

    ``announce`` is the heartbeat's own tick: it does the tick-driven work whose
    news is said once (recording merges the forge reports, starting plan parts,
    retiring notes, sweeping memory) and marks an expired note as said. Only the one
    long-running watch passes it, because only its log is the announcement channel.
    Without it the tick is a look (`--once`): it reports state and takes no news
    away from the heartbeat. ``looks`` is the long-running heartbeat's memory of the
    forge (:class:`ForgeLooks`); without it every branch is asked about. ``step`` is
    told the name of each step as it starts (:class:`TickSteps`), so a slow tick
    names the step that was slow and a stuck one the step it is stuck in.
    ``interval`` is the heartbeat's own, which sets when a needs-me item nobody has
    acted on is marked unseen (:mod:`middle_manager.unseen`); a look uses the running
    heartbeat's.
    """
    step = step or (lambda name: None)
    conn = conn or init_db()
    mono = None  # read with the wall clock, so a sleep no pass has recorded is not silence
    if now is None:
        wall, mono = awake.clocks()
        now = datetime.fromtimestamp(wall, UTC)
    step("reading worker health")
    in_flight = health.check(conn, now=now, mono=mono)
    for entry in in_flight:
        entry["phase"] = _latest_phase(conn, entry["task_id"])
    step("asking the forge about pull requests")
    prs, forge_news = _pr_states(conn, settled=settled_prs, looks=looks, now=now)
    step("recording merges")
    # The deck's merge card reads the last look at each pull request (its checks,
    # and whether it has merged or closed) from state, never from the forge.
    from middle_manager import merge_card

    for entry in prs if announce else []:
        # A look (`--once`) writes nothing: what it saw is said, and the heartbeat's
        # own tick is what records it. A served-from-cache entry is not a new look;
        # recording it would write an old CLOSED over a newer observation another
        # process made.
        if entry.get("known") and entry.get("pr") is not None and not entry.get("cached"):
            merge_card.record_observation(conn, int(entry["task_id"]), entry)
    recorded_merges: list[dict[str, Any]] = []
    unrecorded: list[dict[str, Any]] = []
    for entry in prs:
        if entry.get("state") != "MERGED" or entry.get("merged") is not True:
            continue
        merged_sha = entry.get("merge_commit")
        if not isinstance(merged_sha, str) or not _SHA_RE.fullmatch(merged_sha):
            continue
        if not announce:
            # Merged on the forge and not on the record: a duty until it is recorded. A
            # look compares too, reading only, so it says what the heartbeat will do.
            if _head_accepted(conn, entry):
                unrecorded.append(
                    {"task_id": int(entry["task_id"]), "pr": entry.get("pr"), "unchecked": False}
                )
            else:
                unrecorded.append(_unchecked_item(conn, entry, merged_sha))
            continue
        # Compared before it is recorded: the head that merged must be one that was
        # reviewed (or checked by the merge call's intent). A merge of anything else
        # is said loudly, once, and the task is not marked delivered.
        unchecked = _unchecked(conn, entry, merged_sha)
        if unchecked is not None:
            unrecorded.append(_unchecked_item(conn, entry, merged_sha))
            continue
        from middle_manager.delivery import DeliveryError, record_merged

        try:
            result = record_merged(
                int(entry["task_id"]),
                merged_sha,
                note=f"mm watch observed pull request #{entry.get('pr')} merged",
            )
        except DeliveryError:
            continue
        recorded_merges.append(
            {
                "task_id": result.task_id,
                "pr": entry.get("pr"),
                "merge_commit": result.head_sha,
                "compose": result.compose,
                "note": result.note,
            }
        )
    # Parts of an approved plan start themselves here, through `mm dispatch`'s own
    # path, once what they wait on has happened (see plan_parts.py). The supervisor
    # advances plans on its own tick too, so the news is read from the events either
    # call left (below, with the event scan), not from this call's return value.
    step("starting plan parts")
    try:
        from middle_manager import plan_parts

        if announce:
            plan_parts.advance(conn)
    except Exception:  # noqa: BLE001 - a plan must never take the heartbeat down
        pass
    # Notes whose work has ended retire here, and to-dos tied to that work close.
    # The supervisor retires on its own tick too, so what retired is read from the
    # events either left, not from this call's return value. A note that merely
    # expired is named once, so the manager can renew it.
    step("retiring notes")
    expired: list[dict[str, Any]] = []
    try:
        from middle_manager import memory_items

        if announce:
            memory_items.retire_due(conn, now=now)
        expired = memory_items.unannounced_expiries(conn, mark=announce)
    except Exception:  # noqa: BLE001 - memory upkeep must never take the heartbeat down
        expired = []
    # Memory is swept for stale notes and conflicting learnings at most once every
    # SWEEP_DAYS; what it finds goes on the deck (see memory_sweep.py).
    step("sweeping memory")
    memory_news: list[str] = []
    try:
        from middle_manager import memory_sweep

        memory_news = memory_sweep.maybe_sweep(conn, now=now) if announce else []
    except Exception:  # noqa: BLE001 - a sweep must never take the heartbeat down
        memory_news = []
    # A change in capability drift leaves an event, said below by this watch's cursor;
    # a look (`--once`) reports the drift that stands instead.
    step("probing harness versions")
    capability_news: list[str] = []
    try:
        if announce:
            health.note_drift(conn)
        else:
            capability_news = [health.describe_drift(e) for e in health.capability_drift()]
    except Exception:  # noqa: BLE001 - a version probe must never take the heartbeat down
        capability_news = []
    # A worktree removed under a task is noted once, before the events are read, so
    # this tick says it; a look says each one that stands.
    step("looking for missing worktrees")
    missing: list[dict[str, Any]] = []
    try:
        missing = missing_worktrees(conn)
        if announce:
            note_worktrees_back(conn, missing)
            note_missing_worktrees(conn, missing)
    except Exception:  # noqa: BLE001 - a missing folder must never take the heartbeat down
        missing = []
    step("reading events and news")
    # A plan awaiting review is owed the manager too: resume and steer refuse until
    # it is reviewed, so it is named and paced like a task that needs a decision.
    plans: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):  # a plan must never take the heartbeat down
        plans = _plans_awaiting(conn)
    needs_me = needs_me_rows(needs_me_statuses(conn), plans, now)
    # One the manager has not acted on for two intervals is marked, so the miss is
    # said on the line itself (2026-12-17: a plan named for 20 minutes, never heard).
    with contextlib.suppress(Exception):  # a mark must never take the heartbeat down
        unseen.mark(conn, needs_me, now, interval)
    new_events: dict[str, int] = {}
    last_id = since_event_id
    for row in conn.execute(
        "SELECT id, kind, json_extract(payload, '$.reason_code') AS reason_code "
        "FROM events WHERE id > ? ORDER BY id",
        (since_event_id,),
    ).fetchall():
        last_id = int(row["id"])
        kind = str(row["kind"])
        if kind.startswith(NOISE_PREFIXES) or kind in (
            health.DRIFT_EVENT,
            WORKTREE_MISSING_EVENT,
            awake.SLEPT_EVENT,
        ):
            continue  # each has its own line, so it isn't counted twice
        if kind == "runner_superseded" and row["reason_code"] == "task_over":
            # The close, delivery or cancel that ended the task was the news.
            continue
        new_events[kind] = new_events.get(kind, 0) + 1
    # Plan news and what retired are read over exactly the events this tick counted,
    # so a line that lands mid-tick is said on the next tick rather than passed by
    # the cursor, and never said twice.
    plan_news: list[str] = []
    try:
        from middle_manager import plan_parts

        plan_news = plan_parts.news_since(conn, since_event_id, upto=last_id)
    except Exception:  # noqa: BLE001 - a plan must never take the heartbeat down
        plan_news = []
    retired: list[str] = []
    try:
        from middle_manager import memory_items

        retired = memory_items.retirement_news_since(conn, since_event_id, upto=last_id)
    except Exception:  # noqa: BLE001 - memory upkeep must never take the heartbeat down
        retired = []
    try:
        over_limit = _over_limit_news(conn, since_event_id, upto=last_id)
    except Exception:  # noqa: BLE001 - a news line must never take the heartbeat down
        over_limit = []
    try:
        from middle_manager import worker_push

        branch_moves = worker_push.news_since(conn, since_event_id, upto=last_id)
        forge_owed = worker_push.owed_checks(conn)
    except Exception:  # noqa: BLE001 - a news line must never take the heartbeat down
        branch_moves, forge_owed = [], []
    if announce:
        try:
            capability_news = health.drift_news_since(conn, since_event_id, upto=last_id)
        except Exception:  # noqa: BLE001 - drift news must never take the heartbeat down
            capability_news = []
    if announce:
        try:
            gone = _worktree_news(conn, since_event_id, upto=last_id)
        except Exception:  # noqa: BLE001 - a news line must never take the heartbeat down
            gone = []
    else:
        gone = [describe_missing_worktree(item) for item in missing]
    try:
        slept = awake.news_since(conn, since_event_id, upto=last_id)
    except sqlite3.Error:  # a news line must never take the heartbeat down
        slept = []
    step("asking whether the supervisor answers")
    supervisor = supervisor_down()
    step("reading usage, requests and routines")
    snapshot = {
        "at": now.isoformat(timespec="seconds"),
        "in_flight": in_flight,
        "needs_me": needs_me,
        "new_events": new_events,
        "last_event_id": last_id,
        "open_todos": len(board.open_todos(conn)),
        "prs": prs,
        "recorded_merges": recorded_merges,
        "unrecorded_merges": unrecorded,
        "worktrees_gone": gone,
        "supervisor": supervisor,
        "slept": slept,
        "plans": plan_news,
        "over_limit": over_limit,
        "branch_moves": branch_moves,
        "forge_owed": forge_owed,
        "retired": retired,
        "notes_expired": expired,
        "memory": memory_news,
        "capability": capability_news,
        "usage_advisories": health.usage_advisories(conn, unfinished=True),
        "pr_changes": pr_changes(previous_prs, pr_index(prs)),
        "forge": forge_news,
        "browser": _browser_pending(conn),
        "routines_due": _routines_due(conn, now),
    }
    snapshot["idle"] = is_idle(snapshot)
    return snapshot


def _head_accepted(conn: sqlite3.Connection, entry: dict[str, Any]) -> bool:
    """Did this pull request merge at a head mm accepted? Reads only."""
    from middle_manager import stack_merge

    accepted = stack_merge.accepted_heads(conn, int(entry["task_id"]))
    return stack_merge.landed_on_accepted(entry.get("head"), accepted)


def _unchecked_item(conn: sqlite3.Connection, entry: dict[str, Any], merged_sha: str) -> dict:
    """What a line says about a merge at a head nobody reviewed, with when it was first said."""
    from middle_manager import stack_merge

    task_id = int(entry["task_id"])
    return {
        "task_id": task_id,
        "pr": entry.get("pr"),
        "unchecked": True,
        "merged_head": entry.get("head"),
        "merge_commit": merged_sha,
        "since": stack_merge.unchecked_since(conn, task_id, entry.get("pr"), entry.get("head")),
    }


def _unchecked(conn: sqlite3.Connection, entry: dict[str, Any], merged_sha: str) -> str | None:
    """Why the head this pull request merged at was never checked, or None when it was.

    The head that merged is the forge's head for the merged pull request. It must
    be a head mm accepted: the one the newest review approved (or one mm's own
    update-branch made from it), or the one a merge call wrote down before it ran.
    That catches a commit that landed during a merge queue's wait, Bitbucket's
    unpinned merge, and a merge whose own comparison never ran because the process
    was killed. A mismatch, or a head the forge did not report, is recorded once as
    an actionable event and a to-do, and the merge is not recorded.
    """
    from middle_manager import stack_merge

    task_id = int(entry["task_id"])
    if _head_accepted(conn, entry):
        return None
    return stack_merge.unchecked_merge(
        task_id,
        entry.get("pr"),
        stack_merge.expected_head(conn, task_id),
        entry.get("head"),
        merge_commit=merged_sha,
        seen_by="the heartbeat",
    )


#: The event the heartbeat leaves, once, for a task whose worktree was removed under it.
WORKTREE_MISSING_EVENT = "worktree_missing"


def missing_worktrees(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Tasks still being worked whose leased worktree directory no longer exists.

    Someone removed it outside mm (by hand, a cleanup script, a disk tidy). Nothing
    mm runs crashes on it, but nothing says it either, until a review or a resume
    meets it. A delivered, closed or cancelled task's worktree is prune's business.
    """
    rows = conn.execute(
        "SELECT t.id, t.status, t.title, t.worktree_path FROM tasks t "
        "JOIN leases l ON l.id = t.lease_id WHERE l.status = 'active' AND l.task_id = t.id "
        "AND t.worktree_path IS NOT NULL AND t.worktree_path != '' "
        "AND t.status NOT IN ('delivered', 'closed', 'cancelled') ORDER BY t.id"
    ).fetchall()
    return [
        {"task_id": int(r["id"]), "status": r["status"], "path": r["worktree_path"]}
        for r in rows
        if not os.path.isdir(r["worktree_path"])
    ]


def describe_missing_worktree(item: dict[str, Any]) -> str:
    task_id = item["task_id"]
    if item.get("status") == "blocked":
        # A blocked task waits on an answer: a bare resume is refused, the answer is not.
        rebuild = (
            f'`mm answer {task_id} --answer "..."` rebuilds it from its branch and gives '
            "the worker your answer"
        )
    else:
        rebuild = f"`mm resume {task_id}` rebuilds it from its branch and starts the worker"
    return (
        f"task {task_id}'s worktree {item['path']} is gone (removed outside mm): "
        f'{rebuild}, or `mm task close {task_id} --reason "..."` lets the task go'
    )


def note_missing_worktrees(conn: sqlite3.Connection, missing: list[dict[str, Any]]) -> None:
    """Record each missing worktree once (per task and path), for the heartbeat to say."""
    from middle_manager.state import store

    for item in missing:
        if _absence_said(conn, item["task_id"], item["path"]):
            continue
        task = store.get_task(conn, item["task_id"])
        store.append_event(
            conn,
            kind=WORKTREE_MISSING_EVENT,
            payload={**item, "summary": describe_missing_worktree(item)},
            run_id=task["run_id"] if task is not None else None,
            task_id=item["task_id"],
        )


def standing_unchecked_merges(conn: sqlite3.Connection) -> list[str]:
    """Every merge refused as unchecked whose task's merge is still not recorded, said whole.

    Read from the events the refusal wrote once, so `mm status` and `mm health` say each
    one on every look, with how long it has stood, until `mm deliver N --merged` records it.
    """
    rows = conn.execute(
        "SELECT e.task_id, e.payload, e.created_at FROM events e JOIN tasks t ON t.id = e.task_id "
        "WHERE e.kind = 'merged_unchecked_head' AND COALESCE(t.merged_sha, '') = '' "
        "AND t.status NOT IN ('closed', 'cancelled') ORDER BY e.id"
    ).fetchall()
    said: list[str] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}") or {}
        except (TypeError, ValueError):
            continue
        item = {
            "task_id": int(row["task_id"]),
            "pr": payload.get("pr"),
            "unchecked": True,
            "merged_head": payload.get("merged_head"),
            "merge_commit": payload.get("merge_commit"),
            "since": row["created_at"],
        }
        said.append(_describe_unchecked(item))
    return said


def _describe_unchecked(item: dict[str, Any]) -> str:
    commit = item.get("merge_commit") or "<merge sha>"
    stood = _stood(item.get("since"))
    return (
        f"NOT RECORDED{f' (standing {stood})' if stood else ''}: "
        f"task {item['task_id']} PR #{item['pr']} merged at "
        f"{str(item.get('merged_head') or 'a head the forge did not report')[:12]}, "
        f"not a reviewed head; review what merged, then `mm deliver {item['task_id']} "
        f"--merged {commit}`"
    )


#: Written once when a folder said missing is back at its path, so a later removal
#: of it is said again.
WORKTREE_BACK_EVENT = "worktree_back"


def _absence_said(conn: sqlite3.Connection, task_id: int, path: str) -> bool:
    """Is the current absence of this task's worktree at ``path`` already said?"""
    rows = conn.execute(
        "SELECT kind FROM events WHERE task_id = ? AND kind IN (?, ?) "
        "AND json_extract(payload, '$.path') = ? ORDER BY id DESC LIMIT 1",
        (task_id, WORKTREE_MISSING_EVENT, WORKTREE_BACK_EVENT, path),
    ).fetchone()
    return rows is not None and rows["kind"] == WORKTREE_MISSING_EVENT


def note_worktrees_back(conn: sqlite3.Connection, missing: list[dict[str, Any]]) -> None:
    """Close each said absence whose folder is back, so the next removal is said again."""
    from middle_manager.state import store

    gone = {(item["task_id"], item["path"]) for item in missing}
    rows = conn.execute(
        "SELECT task_id, json_extract(payload, '$.path') AS path FROM events "
        "WHERE kind = ? GROUP BY task_id, path ORDER BY MIN(id)",
        (WORKTREE_MISSING_EVENT,),
    ).fetchall()
    for row in rows:
        task_id, path = int(row["task_id"]), row["path"]
        if not path or (task_id, path) in gone or not os.path.isdir(path):
            continue
        if not _absence_said(conn, task_id, path):
            continue
        store.append_event(
            conn,
            kind=WORKTREE_BACK_EVENT,
            payload={"task_id": task_id, "path": path},
            task_id=task_id,
        )


def _worktree_news(conn: sqlite3.Connection, since: int, *, upto: int) -> list[str]:
    rows = conn.execute(
        "SELECT json_extract(payload, '$.summary') AS summary FROM events "
        "WHERE id > ? AND id <= ? AND kind = ? ORDER BY id",
        (since, upto, WORKTREE_MISSING_EVENT),
    ).fetchall()
    return [str(row["summary"]) for row in rows if row["summary"]]


def supervisor_down() -> str | None:
    """The first-line sentence when no supervisor answers for this home, else None."""
    try:
        from middle_manager.supervisor import version

        return version.supervisor_down()
    except Exception:  # noqa: BLE001 - this check must never take the heartbeat down
        return None


def _over_limit_news(conn: sqlite3.Connection, since: int, *, upto: int) -> list[str]:
    """Turns the supervisor stopped at their time limit, read over this tick's events.

    One ``worker_stopped`` event is written per stopped turn, so each is said on
    exactly one tick, never again while the task waits for its resume.
    """
    rows = conn.execute(
        "SELECT task_id, json_extract(payload, '$.over_limit') AS reason FROM events "
        "WHERE id > ? AND id <= ? AND kind = 'worker_stopped' "
        "AND json_extract(payload, '$.over_limit') IS NOT NULL ORDER BY id",
        (since, upto),
    ).fetchall()
    return [
        f"task {row['task_id']} {row['reason']}, so its turn was stopped "
        f"(`mm resume {row['task_id']}`)"
        for row in rows
    ]


def _browser_pending(conn: sqlite3.Connection) -> int:
    """How many things the user asked for in the Command Center are still unhandled."""
    try:
        from middle_manager.command_center import wake

        return len(wake.pending(conn))
    except sqlite3.Error:
        return 0


def _routines_due(conn: sqlite3.Connection, now: datetime) -> list[str]:
    """The scheduled routines due now: the manager starts them with `mm routine due --start`."""
    try:
        from middle_manager.command_center import routines

        return [status["name"] for status in routines.due_now(conn, now)]
    except Exception:  # noqa: BLE001 - a broken routine must never take the heartbeat down
        return []


def is_idle(snapshot: dict[str, Any]) -> bool:
    """Is there nothing for the manager to watch right now?

    Idle is the conjunction of every reason a tick could matter: no worker in
    flight, nothing waiting on the manager, no pull request whose checks are
    still running or already failing, and nothing new — no event, no pull request
    that flipped — since the last tick. An open ledger is *not* a reason to keep
    ticking: a todo waits on the manager's next move, not on the team.

    A pull request whose state is ``unknown`` (no ``gh``, or a query that failed)
    does not hold the watch open; a machine that cannot see the forge would
    otherwise never fall quiet.
    """
    if snapshot["in_flight"]:
        return False
    # A task that needs the user holds the watch open for a day; older ones only on
    # the tick their daily count line is said (see _pace_needs_me).
    older = [r for r in snapshot["needs_me"] if not r.get("recent", True)]
    if len(older) < len(snapshot["needs_me"]):
        return False
    if older and snapshot.get("needs_me_older_due", True):
        return False
    if snapshot.get("forge"):
        return False
    if snapshot["new_events"] or snapshot["pr_changes"] or snapshot.get("recorded_merges"):
        return False
    if snapshot.get("unrecorded_merges") or snapshot.get("worktrees_gone"):
        return False  # said when due (the heartbeat paces a standing merge to hourly)
    if snapshot.get("supervisor_news"):
        return False
    if snapshot.get("plans") or snapshot.get("notes_expired") or snapshot.get("memory"):
        return False
    if snapshot.get("capability"):
        return False
    if snapshot.get("branch_moves") or snapshot.get("forge_owed"):
        return False  # an owed check is said once, then daily (see _pace_owed)
    if snapshot.get("routines_due"):  # a schedule runs only when a tick says so
        return False
    if snapshot.get("usage_due"):  # an advisory or its daily count line is due
        return False
    # A held entry is the last look while the forge backs off: it says nothing new.
    return not any(
        entry.get("ci") in ("pending", "fail") and not entry.get("held")
        for entry in snapshot["prs"]
    )


#: How long a task that needs the user is named on the heartbeat's line. After that
#: it joins one count line, said at most once a day; nothing is closed or hidden.
NEEDS_ME_NAMED_SECONDS = 86400.0

#: The command that lists every task waiting on the user, whatever its age.
NEEDS_ME_COMMAND = "mm status --needs-me"

#: The command that lists every usage advisory.
USAGE_COMMAND = "mm status"


def _needs_me_recent(since: object, now: datetime) -> bool:
    """Did this task start needing the user within the last day? Unknown counts as recent."""
    if not since:
        return True
    try:
        then = datetime.fromisoformat(str(since))
    except ValueError:
        return True
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return (now - then).total_seconds() < NEEDS_ME_NAMED_SECONDS


#: How a needs-me row names a task whose only wait is a plan awaiting review.
PLAN_AWAITING = "plan awaiting review"


def needs_me_statuses(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every task whose status waits on the manager, since its status last changed."""
    marks = ",".join("?" for _ in NEEDS_ME)
    return [
        dict(r)
        for r in conn.execute(
            f"SELECT id, status, title, updated_at AS since FROM tasks WHERE status IN ({marks}) "
            "ORDER BY id",
            NEEDS_ME,
        ).fetchall()
    ]


def _plans_awaiting(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    from middle_manager import plan_review

    return plan_review.all_awaiting(conn)


def needs_me_rows(
    statuses: list[dict[str, Any]], plans: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """One needs-me row per task: what its status waits on, its unreviewed plan, or both.

    On 2026-12-17 two plans waited for review while every tick said "needs me: none
    new": the line counted only task statuses, so the manager, who reads the ticks,
    never heard a review was owed. ``plans`` are :func:`plan_review.all_awaiting`'s
    entries, so a reviewed plan, a task that ended, or a newer note drops out.

    A worker that posts a blocking plan and ends its turn waits on both, and is
    still one task: its row keeps its status, notes the plan in ``plan_since``, and
    is recent while either wait is, so it is never named and counted older at once.
    A task waiting only on its plan reads as :data:`PLAN_AWAITING`.
    """
    rows: dict[int, dict[str, Any]] = {
        int(r["id"]): {**r, "plan_since": None, "recent": _needs_me_recent(r["since"], now)}
        for r in statuses
    }
    for plan in plans:
        task_id = int(plan["task_id"])
        recent = _needs_me_recent(plan["at"], now)
        row = rows.get(task_id)
        if row is None:
            rows[task_id] = {
                "id": task_id,
                "status": PLAN_AWAITING,
                "title": plan["title"],
                "since": plan["at"],
                "plan_since": plan["at"],
                "recent": recent,
            }
        else:
            row["plan_since"] = plan["at"]
            row["recent"] = row["recent"] or recent
    return [rows[task_id] for task_id in sorted(rows)]


def _needs_piece(row: dict[str, Any]) -> str:
    piece = f"t{row['id']} {row['status']}"
    if row.get("title"):
        piece += f' "{_short(row["title"], 40)}"'
    if row.get("plan_since") is not None:
        if row["status"] != PLAN_AWAITING:
            piece += f" with a {PLAN_AWAITING}"
        piece += f" (`mm review plan {row['id']}`)"
    if row.get("unseen_seconds") is not None:
        piece += f" ({unseen.words(row['unseen_seconds'])})"
    return piece


def _needs_words(snapshot: dict[str, Any]) -> str:
    """The needs-me segment: recent tasks by name, older ones as one count when it is due."""
    rows = snapshot["needs_me"]
    named = [_needs_piece(r) for r in rows if r.get("recent", True)]
    older = sum(1 for r in rows if not r.get("recent", True))
    if older and snapshot.get("needs_me_older_due", True):
        tasks = "1 older task needs" if older == 1 else f"{older} older tasks need"
        named.append(f"{tasks} a decision: `{NEEDS_ME_COMMAND}`")
    if named:
        return ", ".join(named)
    return "none new" if older else "none"


#: How often a line that stands (the older needs-me count, the count of tasks over
#: their usage ceiling, a repository with no forge to ask) is said again.
STANDING_LINE_SECONDS = NEEDS_ME_NAMED_SECONDS


def _pace_daily(said: dict[Any, float], key: Any, now: float) -> bool:
    """Is a standing line under ``key`` due on this tick? Marks it said when it is.

    The heartbeat's one pacing rule for a line that stays true: said the first
    time, then again only once :data:`STANDING_LINE_SECONDS` have passed. The clock
    is monotonic, so a machine asleep does not count; one that went back (a
    reboot since the mark was kept) makes the line due.
    """
    last = said.get(key)
    if last is not None and 0 <= now - last < STANDING_LINE_SECONDS:
        return False
    said[key] = now
    return True


def _pace_owed(snapshot: dict[str, Any], said: dict[str, float], now: float) -> None:
    """Keep in this tick's line only the owed forge checks due: said once, then daily."""
    snapshot["forge_owed"] = [
        entry
        for entry in snapshot.get("forge_owed") or []
        if _pace_daily(said, f"owed:{entry['task_id']}", now)
    ]
    snapshot["idle"] = is_idle(snapshot)


def _pace_needs_me(snapshot: dict[str, Any], said: dict[str, float], now: float) -> None:
    """Say the older-tasks count line on this tick only if a day has passed since it was said."""
    older = sum(1 for r in snapshot["needs_me"] if not r.get("recent", True))
    snapshot["needs_me_older_due"] = bool(older) and _pace_daily(said, "older", now)
    snapshot["idle"] = is_idle(snapshot)


class UsagePacing:
    """Which whole multiple of its ceiling each unfinished task over it was last named at.

    On 2026-12-05 the heartbeat repeated every advisory on every tick, about 900
    characters each time for tasks long finished. Now each new whole multiple of a
    task's ceiling is named once, on the first tick after its usage is recorded (a
    worker's usage is written as its turn ends), whether or not a worker is running
    then, and never again. A changed ceiling re-bases a task already named without
    naming it again. The tasks not named in the last day are one count line, said at
    most once a day (:func:`_pace_daily`); ``mm status`` lists every one.

    ``marks`` is the record the heartbeat keeps beside its cursor, so a restart
    neither repeats a naming nor loses one. With no record at all (the first
    heartbeat of this code, after one that named every advisory on every tick), a
    task already over its ceiling with no worker joins the count line unnamed.
    """

    def __init__(self, marks: dict[str, dict[str, Any]] | None = None) -> None:
        self.seed = marks is None
        self.marks: dict[str, dict[str, Any]] = dict(marks or {})


def _pace_usage(
    snapshot: dict[str, Any], pacing: UsagePacing, said: dict[Any, float], now: float
) -> None:
    """Keep in ``usage_advisories`` only the advisories due on this tick."""
    standing = snapshot.get("usage_advisories") or []
    running = {int(e["task_id"]) for e in snapshot.get("in_flight") or []}
    due: list[dict[str, Any]] = []
    for item in standing:
        task = str(item["task_id"])
        ceiling = max(int(item["ceiling"]), 1)
        multiple = int(item["input_tokens"]) // ceiling
        mark = pacing.marks.get(task)
        if mark is None and pacing.seed and int(item["task_id"]) not in running:
            pacing.marks[task] = {"multiple": multiple, "ceiling": ceiling, "named": None}
        elif mark is None or (mark.get("ceiling") == ceiling and multiple > mark["multiple"]):
            pacing.marks[task] = {"multiple": multiple, "ceiling": ceiling, "named": now}
            due.append(item)
        elif mark.get("ceiling") != ceiling:
            mark.update(multiple=multiple, ceiling=ceiling)
    pacing.seed = False
    over = {str(item["task_id"]) for item in standing}
    pacing.marks = {t: m for t, m in pacing.marks.items() if t in over}

    def named_lately(item: dict[str, Any]) -> bool:
        named = pacing.marks[str(item["task_id"])].get("named")
        return named is not None and 0 <= now - float(named) < STANDING_LINE_SECONDS

    unsaid = sum(1 for item in standing if item not in due and not named_lately(item))
    snapshot["usage_standing"] = standing
    snapshot["usage_advisories"] = due
    snapshot["usage_count"] = unsaid if unsaid and _pace_daily(said, "usage", now) else 0
    snapshot["usage_due"] = bool(due or snapshot["usage_count"])
    snapshot["idle"] = is_idle(snapshot)


def said_path() -> Path:
    """What the heartbeat has said and when, kept beside its cursor (:func:`cursor_path`)."""
    return run_dir() / "watch.said"


def _read_said() -> dict[str, Any] | None:
    """The said-marks an earlier heartbeat kept, or None when there are none to trust."""
    try:
        record = json.loads(said_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    daily, usage = record.get("daily"), record.get("usage")
    if not isinstance(daily, dict) or not isinstance(usage, dict):
        return None
    try:
        return {
            "daily": {str(k): float(v) for k, v in daily.items()},
            "usage": {
                str(task): {
                    "multiple": int(mark["multiple"]),
                    "ceiling": int(mark["ceiling"]),
                    "named": None if mark.get("named") is None else float(mark["named"]),
                }
                for task, mark in usage.items()
            },
        }
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _write_said(daily: dict[str, float], usage: UsagePacing) -> None:
    path = said_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"daily": daily, "usage": usage.marks}), encoding="utf-8")
        tmp.replace(path)


def _short(text: str, limit: int = 60) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def _when(snapshot: dict[str, Any]) -> str:
    return snapshot["at"][11:16] + " UTC"


def render(snapshot: dict[str, Any]) -> str:
    """The one line a harness monitor relays: what is running, what is owed, what is new."""
    when = _when(snapshot)
    first = f"{snapshot['supervisor_news']} | " if snapshot.get("supervisor_news") else ""
    if snapshot["in_flight"]:
        parts = []
        for e in snapshot["in_flight"]:
            piece = f"t{e['task_id']} {e.get('phase') or e['status']} {e['verdict']}"
            if e["verdict"] == "quiet" and e.get("silent_seconds"):
                piece += f" ({health.humanize(e['silent_seconds'])} silent)"
            parts.append(piece)
        in_flight = f"in flight {len(parts)}: " + "; ".join(parts)
    else:
        in_flight = "no workers in flight"
    needs = _needs_words(snapshot)
    new = ", ".join(f"{k}×{v}" for k, v in sorted(snapshot["new_events"].items())) or "none"
    line = f"TEAM {when} — {first}{in_flight} | needs me: {needs}"
    if snapshot.get("slept"):
        line += " | " + "; ".join(snapshot["slept"])
    segments = [s for s in (describe_pr(e) for e in snapshot.get("prs", [])) if s]
    if segments:
        line += " | prs: " + "; ".join(segments)
    line += f" | new since last tick: {new}"
    if snapshot.get("pr_changes"):
        line += " | changed: " + "; ".join(snapshot["pr_changes"])
    if snapshot.get("recorded_merges"):
        landed = "; ".join(
            f"task {m['task_id']} PR #{m['pr']} recorded merged at {m['merge_commit'][:8]}"
            for m in snapshot["recorded_merges"]
        )
        line += " | merged: " + landed
    for item in snapshot.get("unrecorded_merges") or []:
        if item.get("unchecked"):
            line += " | " + _describe_unchecked(item)
        else:
            line += (
                f" | merged on the forge, not recorded in mm: task {item['task_id']} "
                f"PR #{item['pr']} (it merged at the reviewed head; the heartbeat records "
                "it at its next tick)"
            )
    if snapshot.get("worktrees_gone"):
        line += " | " + "; ".join(snapshot["worktrees_gone"])
    if snapshot.get("plans"):
        line += " | plans: " + "; ".join(snapshot["plans"])
    if snapshot.get("over_limit"):
        line += " | over time: " + "; ".join(snapshot["over_limit"])
    if snapshot.get("branch_moves"):
        line += " | " + "; ".join(snapshot["branch_moves"])
    if snapshot.get("forge_owed"):
        from middle_manager import worker_push

        line += " | " + "; ".join(worker_push.describe_owed(e) for e in snapshot["forge_owed"])
    if snapshot.get("notes_expired"):
        named = "; ".join(f'#{n["id"]} "{_short(n["text"])}"' for n in snapshot["notes_expired"])
        line += f" | notes expired: {named} (`mm note renew ID` keeps one)"
    if snapshot.get("retired"):
        line += " | " + "; ".join(snapshot["retired"])
    if snapshot.get("memory"):
        line += " | " + "; ".join(snapshot["memory"])
    if snapshot.get("capability"):
        line += " | " + "; ".join(snapshot["capability"])
    if snapshot.get("forge"):
        line += " | forge: " + "; ".join(snapshot["forge"])
    if snapshot.get("browser"):
        line += f" | browser: {snapshot['browser']} waiting (`mm app pending`)"
    if snapshot.get("routines_due"):
        due = ", ".join(snapshot["routines_due"])
        line += f" | routines due: {due} (`mm routine due --start`)"
    if snapshot.get("usage_advisories"):
        line += " | " + "; ".join(
            health.describe_usage_advisory(item) for item in snapshot["usage_advisories"]
        )
    if snapshot.get("usage_count"):
        count = snapshot["usage_count"]
        tasks = "1 task is" if count == 1 else f"{count} tasks are"
        line += f" | usage: {tasks} over the input ceiling (`{USAGE_COMMAND}` lists them)"
    return line + f" | open todos: {snapshot['open_todos']}"


# --------------------------------------------------------------------------- #
# One heartbeat per MM_HOME, and the listener that wakes the manager
# --------------------------------------------------------------------------- #

#: The name a listener (`mm watch --follow`) records its pid under in ``run/``.
FOLLOWER = "watch-follow"


#: What a look says when no heartbeat is running to do the work it does not do.
NOT_RUNNING_NOTE = (
    "heartbeat not running: this look recorded no merge, started no plan part and "
    "retired nothing, and nothing else will until it runs; `mm watch --follow` starts "
    "it and wakes you on its ticks"
)


class WatchOwned(Exception):
    """Another long-running watch already serves this ``MM_HOME``."""


def owner_lock_path() -> Path:
    return run_dir() / "watch.lock"


def cursor_path() -> Path:
    """The newest event the heartbeat has printed, so a restart says nothing twice."""
    return run_dir() / "watch.cursor"


def acquire_owner_lock() -> int:
    """Become the one long-running watch for this ``MM_HOME``, or refuse.

    The same OS lock the supervisor holds for its home: ``flock`` on
    ``run/watch.lock`` for the life of the process, released by the kernel when it
    exits however it exits. Two watches would split the news between them, and a
    line the manager never reads is a line that was never said.
    """
    path = owner_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from middle_manager import daemon

    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    if not daemon.take_owner_lock(fd):
        owner = None
        with contextlib.suppress(OSError, ValueError):
            owner = int(path.read_text(encoding="utf-8").strip() or 0) or None
        os.close(fd)
        raise WatchOwned(
            f"a watch already runs for {mm_home()}"
            + (f" (pid {owner})" if owner else "")
            + "; follow it with `mm watch --follow`, or stop it with `mm watch --stop`"
        )
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


# --------------------------------------------------------------------------- #
# The tick record: when the heartbeat last ticked, so a hung one is named
# --------------------------------------------------------------------------- #

#: Between ticks, how many intervals of awake time since the last finished tick make
#: a live heartbeat stale (and never less than an interval and a minute,
#: :data:`BETWEEN_TICKS_MARGIN_SECONDS`): it sleeps one interval between ticks, so
#: anything past that is a heartbeat that is not waking up.
STALE_INTERVALS = 3
BETWEEN_TICKS_MARGIN_SECONDS = 60.0

#: The longest time limit any call a tick makes runs under (a local git read through
#: the door's default). Inside a tick, progress made with no outside call under way
#: is given this long before it is called hung. Tied to the limits themselves by
#: :func:`tick_call_limits` and its test, so a longer one added later fails a test.
LONGEST_TICK_CALL_SECONDS = 300.0

#: Inside a tick, how long past a call's own limit before the heartbeat is hung: a
#: cut command takes up to this long to stop (``process_group.stop``), and the
#: margin covers what a tick does between calls.
CUT_GRACE_SECONDS = process_group.TERM_GRACE_SECONDS + 2 * process_group.OUTPUT_SECONDS
IN_TICK_MARGIN_SECONDS = 60.0

#: How long a stop (`--stop`, or `--detach` replacing a hung heartbeat) waits before it
#: kills the heartbeat: long enough for it to stop the tool groups it started
#: (``process_group.stop`` sends SIGKILL to a group within its grace), so none is left
#: running on after it.
REPLACE_GRACE_SECONDS = CUT_GRACE_SECONDS + 1.0

#: A tick shorter than this is never called slow, whatever its interval: a script
#: or a test that ticks every fraction of a second is not told so on every tick.
SLOW_TICK_FLOOR_SECONDS = 5.0


def tick_call_limits() -> dict[str, float]:
    """The time limit of each kind of outside call a tick can make, by what it is.

    :data:`LONGEST_TICK_CALL_SECONDS` must be the largest of these (a test says so).
    """
    from middle_manager import compose, delivery, forge, repos, worker_push
    from middle_manager.supervisor import version

    return {
        "gh (pull requests)": float(GH_TIMEOUT_SECONDS),
        "git through the door, no limit named": float(git_door.DEFAULT_TIMEOUT_SECONDS),
        "git write proof": float(git_door.PROOF_TIMEOUT_SECONDS),
        "git fetch inside a tick": float(git_door.FORGE_READ_SECONDS),
        "git remote read": float(repos.REMOTE_READ_SECONDS),
        "git ref update on a merge": float(worker_push._GIT_SECONDS),
        "twg (Bitbucket)": float(forge.TWG_TIMEOUT_SECONDS),
        "merge commit lookup (Bitbucket)": float(forge.EXPAND_SECONDS),
        "forge tool on a delivery": float(delivery.FORGE_TOOL_SECONDS),
        "docker compose": float(compose.COMPOSE_TIMEOUT),
        "treehouse status": float(health.TREEHOUSE_STATUS_SECONDS),
        "supervisor ping": float(version.PING_TIMEOUT_SECONDS),
    }


def between_ticks_window(interval: float) -> float:
    """How long after its last finished tick a heartbeat with no tick under way is hung."""
    return max(STALE_INTERVALS * interval, interval + BETWEEN_TICKS_MARGIN_SECONDS)


def _mono() -> float:
    """The monotonic clock staleness is judged by (a seam for tests)."""
    return time.monotonic()


def tick_path() -> Path:
    """When the heartbeat last finished a tick, and how far the tick under way has got.

    Kept beside the cursor and written on every tick, quiet or not: a quiet
    heartbeat prints nothing, so its log cannot tell quiet from hung (issue #103).
    """
    return run_dir() / "watch.tick"


def _write_tick_record(record: dict[str, Any]) -> None:
    path = tick_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        tmp.replace(path)


def read_tick_record() -> dict[str, Any] | None:
    """The heartbeat's tick record, or None when there is none to trust."""
    try:
        record = json.loads(tick_path().read_text(encoding="utf-8"))
        pid, interval = int(record["pid"]), float(record["interval"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if interval <= 0:
        return None

    def pair(value: object) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        try:
            return {**value, "wall": float(value["wall"]), "mono": float(value["mono"])}
        except (ValueError, TypeError, KeyError):
            return None

    return {
        "pid": pid,
        "interval": interval,
        "last": pair(record.get("last")),
        "current": pair(record.get("current")),
    }


class TickSteps:
    """The steps of the heartbeat's ticks: how long each took, and how far it has got.

    Each step start, and each outside call's start and end (:meth:`mark`, told by
    ``process_group``), is written to the tick record (:func:`tick_path`) as the
    tick's newest progress, with the time limit it runs under; so a tick that never
    ends is named with the step it is stuck in, and a slow tick that is still inside
    its limits is not taken for a hung one. Each finished tick is written there
    too. ``mono`` and ``wall`` are the clocks (passed in by tests).
    """

    def __init__(self, *, interval: float, mono=time.monotonic, wall=time.time) -> None:
        self.interval = float(interval)
        self._mono, self._wall = mono, wall
        self.pid = os.getpid()
        self.last: dict[str, float] | None = None
        self.began: float | None = None
        self.taken: dict[str, float] = {}
        self._step: tuple[str, float] | None = None
        self._mark: dict[str, Any] | None = None

    def _record(self) -> None:
        current = None
        if self._step is not None:
            name, began = self._step
            current = {
                "wall": self._wall(),
                "mono": began,
                "began": self.began,
                "step": name,
                "mark": self._mark,
            }
        _write_tick_record(
            {"pid": self.pid, "interval": self.interval, "last": self.last, "current": current}
        )

    def start(self) -> None:
        self.taken = {}
        self.began = self._mono()
        self._step = None
        self("starting")

    def __call__(self, name: str) -> None:
        mono = self._mono()
        self._close(mono)
        self._step = (name, mono)
        self._mark = {"mono": mono, "limit": None, "call": None}
        self._record()

    def mark(self, argv: list[str] | None, timeout: float | None) -> None:
        """An outside call starts under ``timeout`` (``argv``), or one has ended (None)."""
        if self._step is None:
            return  # between ticks: nothing to say
        call = None
        if argv:
            call = " ".join([os.path.basename(str(argv[0])), *map(str, argv[1:2])])
        self._mark = {"mono": self._mono(), "limit": timeout, "call": call}
        self._record()

    def _close(self, mono: float) -> None:
        if self._step is not None:
            name, began = self._step
            self.taken[name] = self.taken.get(name, 0.0) + max(0.0, mono - began)
            self._step = None
            self._mark = None

    def finish(self) -> float:
        """End the tick: record it as the last one, and return how long it took."""
        mono = self._mono()
        self._close(mono)
        self.last = {"wall": self._wall(), "mono": mono}
        self._record()
        return max(0.0, mono - (self.began if self.began is not None else mono))

    def slow_line(self, seconds: float) -> str | None:
        """One line naming the slowest step, when the tick ran past its interval."""
        if seconds <= max(self.interval, SLOW_TICK_FLOOR_SECONDS) or not self.taken:
            return None
        name, slowest = max(self.taken.items(), key=lambda item: item[1])
        return (
            f"slow tick: this tick took {_duration(seconds)}, over its "
            f"{_duration(self.interval)} interval; the slow step was {name} "
            f"({_duration(slowest)})"
        )


def _duration(seconds: float) -> str:
    """``40 s``, ``6 min 10 s``, ``2 h 3 min``."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {rest} s" if rest else f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _progress(current: dict[str, Any]) -> tuple[float, float, str | None]:
    """The tick's newest progress: when (monotonic), the limit it runs under, the call."""
    mark = current.get("mark")
    try:
        limit = mark.get("limit") if isinstance(mark, dict) else None
        return (
            float(mark["mono"]) if isinstance(mark, dict) else float(current["mono"]),
            float(limit) if limit is not None else LONGEST_TICK_CALL_SECONDS,
            mark.get("call") if isinstance(mark, dict) else None,
        )
    except (KeyError, TypeError, ValueError):
        return float(current["mono"]), LONGEST_TICK_CALL_SECONDS, None


def staleness(pid: int, *, mono: float | None = None) -> dict[str, Any] | None:
    """Whether the live heartbeat ``pid`` is hung, and how; None when it is not.

    All in awake time (the monotonic clock, which stands still while the machine
    sleeps), so a sleep never makes a heartbeat stale:

    - in a tick, it is hung only when its newest progress (the start of a step, or
      of an outside call or its end) is older than the limit that progress runs
      under, plus :data:`CUT_GRACE_SECONDS` and :data:`IN_TICK_MARGIN_SECONDS`;
      progress with no outside call under way runs under
      :data:`LONGEST_TICK_CALL_SECONDS`. A slow tick inside its limits is not hung,
      however many intervals it has run;
    - between ticks, it is hung when its last tick ended at least
      max(:data:`STALE_INTERVALS` intervals, an interval and
      :data:`BETWEEN_TICKS_MARGIN_SECONDS`) ago.

    None too when it cannot be judged: no record, or one another process left (a
    heartbeat from older code writes none), or one from before a restart of the
    machine. Reads one file and calls nothing outside this process.
    """
    record = read_tick_record()
    if record is None or record["pid"] != pid:
        return None
    mono = _mono() if mono is None else mono
    interval, last, current = record["interval"], record["last"], record["current"]
    since = last or (
        {"mono": float(current.get("began") or current["mono"]), "wall": None} if current else None
    )
    if since is None:
        return None
    quiet = mono - since["mono"]
    found: dict[str, Any] = {"pid": pid}
    if current is not None:
        at, limit, call = _progress(current)
        still = mono - at
        if still < 0 or still <= limit + CUT_GRACE_SECONDS + IN_TICK_MARGIN_SECONDS:
            return None
        found.update(
            step=current.get("step"),
            still_seconds=int(still),
            limit_seconds=int(limit),
            call=call,
        )
    elif quiet < between_ticks_window(interval):
        return None
    found.update(
        intervals=int(max(0.0, quiet) / interval),
        awake_seconds=int(max(0.0, quiet)),
        last_tick=(
            datetime.fromtimestamp(since["wall"], UTC).isoformat(timespec="seconds")
            if since.get("wall") is not None
            else None
        ),
    )
    return found


def slow_tick(pid: int, *, mono: float | None = None) -> dict[str, Any] | None:
    """The tick under way, when it has run past its interval: its step and how long."""
    record = read_tick_record()
    if record is None or record["pid"] != pid or record["current"] is None:
        return None
    current = record["current"]
    try:
        began = float(current.get("began") or current["mono"])
    except (TypeError, ValueError):
        return None
    running = (_mono() if mono is None else mono) - began
    if running <= record["interval"]:
        return None
    return {
        "step": current.get("step"),
        "running_seconds": int(running),
        "interval": record["interval"],
    }


def describe_slow(slow: dict[str, Any]) -> str:
    """``in a slow tick: 6 min so far, ...``: running past its interval, inside its limits."""
    return (
        f"in a slow tick: {awake.span(slow['running_seconds'])} so far, past its "
        f'{_duration(slow["interval"])} interval, in step "{slow.get("step")}"; '
        "each call is still inside its time limit, so it is not hung"
    )


def describe_stale(stale: dict[str, Any]) -> str:
    """``alive but no tick for 4 intervals (pid 4242; ...)``: the heartbeat that hung."""
    detail = [f"pid {stale['pid']}", f"{awake.span(stale['awake_seconds'])} awake"]
    if stale.get("last_tick"):
        detail[-1] += f" since its last tick at {stale['last_tick'][11:16]} UTC"
    else:
        detail[-1] += " and it has not finished a tick"
    if stale.get("step"):
        call = f"{stale['call']}, " if stale.get("call") else ""
        detail.append(
            f"no progress for {awake.span(stale['still_seconds'])} in step "
            f'"{stale["step"]}" ({call}limited to {_duration(stale["limit_seconds"])})'
        )
    return f"alive but no tick for {stale['intervals']} intervals ({'; '.join(detail)})"


@dataclass(frozen=True)
class Owed:
    """What this home's state owes the heartbeat's ticks (see :func:`ticks_owed`)."""

    in_flight: bool = False
    duties: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self.in_flight or bool(self.duties)


def ticks_owed(conn: sqlite3.Connection) -> Owed:
    """Is anything owed a tick right now? The one test the line and the heartbeat share.

    Owed is a worker in flight (only a tick records its finished turn or its death)
    or a duty only a tick moves (:func:`duties`: a merge to record, a pull request
    with its checks running, a delivery not yet looked at, an approved plan with parts
    to start, a scheduled routine). A task that waits on a person (``NEEDS_ME``) is
    owed nothing by itself: a tick cannot answer it, and `mm status` lists it whether
    a heartbeat runs or not. When it has something a tick moves, :func:`duties` names
    that. Nor is a branch that waits on a person (:func:`unsettled_branches`): `mm
    health` names those plainly.

    `mm status`, `mm health` and `mm doctor` call it to decide whether a missing
    heartbeat, or one nobody listens to, is said loudly; a heartbeat run with
    ``--exit-when-idle`` calls it before it exits. So a state in which a running
    heartbeat would exit as idle never reads as work waiting on a missing one.

    It is not :func:`is_idle`, which asks whether a tick has anything to *say* and
    keeps the heartbeat talking or quiet: that one is false for a day after a task
    starts needing a person and true while a branch waits to merge with its checks
    green, so it would count needs-me tasks and hide a duty.
    """
    marks = ",".join("?" for _ in board.IN_FLIGHT)
    in_flight = conn.execute(
        f"SELECT 1 FROM tasks WHERE status IN ({marks}) LIMIT 1", board.IN_FLIGHT
    ).fetchone()
    return Owed(in_flight=in_flight is not None, duties=tuple(duties(conn)))


def heartbeat_line(*, owed: Owed) -> str:
    """Is the heartbeat running and ticking, and is anything listening to it?

    Loud only when something is owed a tick (:func:`ticks_owed`): then a missing or
    hung heartbeat, or one nobody listens to, is a stall. Otherwise a heartbeat that
    is not running is said plainly: nothing in flight or owed is missed. Every case
    without a ticking heartbeat names `mm watch --detach`, which starts one (and
    replaces one that has stopped ticking).
    """
    from middle_manager import daemon

    # Only a pid proven to be the watch (or the listener) is reported; a stale
    # pid file is removed and said, never reported as running (see daemon.recorded).
    found = daemon.recorded("watch")
    listener = daemon.recorded(FOLLOWER)
    if found.unproven is not None:
        # Neither running nor not running can be said of a pid nothing can prove.
        extra = f"; {listener.note()}" if listener.note() else ""
        return f"heartbeat: unknown — {found.note()}{extra}"
    notes = "".join(f"; {n}" for n in (found.note(), listener.note()) if n)
    beat = found.pid
    why = f" ({'; '.join(owed.duties)})" if owed.duties and not owed.in_flight else ""
    fix = f"arm `mm watch --follow` in your harness so its ticks wake you ({LISTENER_HOW})"
    if beat is None:
        if listener.pid is not None:
            # A listener with no heartbeat refuses a second `--follow`; it is already
            # armed, and only the heartbeat it follows needs starting.
            return (
                f"heartbeat: not running{why} — `mm watch --detach` starts it; the listener "
                f"(pid {listener.pid}) is already armed and wakes you on its ticks{notes}"
            )
        if owed:
            return (
                f"heartbeat: NOT RUNNING while work waits on its ticks{why}: no merge, "
                "finished turn or dead worker is recorded until it runs — "
                f"`mm watch --detach` starts it; {fix}{notes}"
            )
        return (
            "heartbeat: not running, and nothing is in flight, so nothing is missed "
            f"(`mm watch --detach` starts it){notes}"
        )
    stale = staleness(beat)
    if stale is not None:
        return f"heartbeat: {describe_stale(stale)} — `mm watch --detach` replaces it{notes}"
    # A tick past its interval that is still inside its limits is slow, not hung:
    # said, with nothing to replace.
    slow = slow_tick(beat)
    running = f"heartbeat: running (pid {beat})" + (f", {describe_slow(slow)}" if slow else "")
    if listener.pid is not None:
        return f"{running}, listener armed{notes}"
    if owed:
        return f"{running}, but nothing is listening to the heartbeat{why} — {fix}{notes}"
    return f"{running}, no listener{notes}"


def heartbeat_report(conn: sqlite3.Connection) -> str:
    """:func:`heartbeat_line` for this home's state: what `mm status`, `mm health` and `mm
    doctor` say."""
    return heartbeat_line(owed=ticks_owed(conn))


def _read_cursor() -> int | None:
    try:
        return int(cursor_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _write_cursor(event_id: int) -> None:
    path = cursor_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(str(event_id), encoding="utf-8")
        tmp.replace(path)


#: The most a listener replays when it comes back, so a week away is not a flood.
REPLAY_CAP_BYTES = 64 * 1024


def follow_offset_path() -> Path:
    """Where the listener keeps how far into the heartbeat's log it has printed."""
    return run_dir() / "watch.follow.offset"


def follow_start(log: Path) -> tuple[int, int]:
    """Where a listener starts reading ``log``, and how many bytes it skips to get there.

    The skipped range is ``[start - skipped, start)``; the listener names it, with the
    log's path, so the manager can read what was cut there.

    A listener the harness dropped (at a compaction, at task cleanup) must not lose
    what the heartbeat said while it was gone: the heartbeat says each item once, so
    a line printed with nobody listening is otherwise never read. It resumes from the
    offset it saved, as long as the log is the same file (same inode, not shorter);
    a first listener starts at the end, and a replaced log is read from its start.
    At most ``REPLAY_CAP_BYTES`` are replayed; the rest is skipped and counted.
    """
    try:
        info = log.stat()
    except OSError:
        return 0, 0
    try:
        saved = json.loads(follow_offset_path().read_text(encoding="utf-8"))
        inode, offset = int(saved["inode"]), int(saved["offset"])
    except (OSError, ValueError, TypeError, KeyError):
        return info.st_size, 0
    start = offset if inode == info.st_ino and offset <= info.st_size else 0
    skipped = max(0, info.st_size - start - REPLAY_CAP_BYTES)
    return start + skipped, skipped


def save_follow_offset(log: Path, offset: int) -> None:
    with contextlib.suppress(OSError):
        inode = log.stat().st_ino
        path = follow_offset_path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"inode": inode, "offset": offset}), encoding="utf-8")
        tmp.replace(path)


#: How long a delivered branch no look has seen yet is owed its first look: a day, as
#: a task that needs the user is named for a day (:data:`NEEDS_ME_NAMED_SECONDS`). A
#: delivery older than that which no look ever saw waits on a person, not a tick.
FIRST_LOOK_OWED_SECONDS = 86400.0

#: What a tick can still do for a tracked branch (:func:`branch_motions`).
MOTION_MERGED = "merged"  # seen merged on the forge, not on the record: a tick records it
MOTION_CHECKS = "checks"  # seen open with its checks still running
MOTION_FIRST_LOOK = "first look"  # delivered in the last day, not yet looked at once


def branch_motions(
    conn: sqlite3.Connection, *, now: datetime | None = None
) -> dict[int, str | None]:
    """Every branch the heartbeat tracks (:data:`TRACKED_SQL`), by task, with what a
    tick can still do for it, or None when nothing a tick does moves it.

    Read from the last look (``merge_card.observed``: state, ci, checked_at) and the
    delivery event, never from the forge. A branch is in motion when:

    - it was delivered within :data:`FIRST_LOOK_OWED_SECONDS` and no look has been
      taken since that delivery (none at all, or only one older than it: a follow-up
      delivered to an open pull request starts a new run the old look never saw).
      This is asked before the old look's state is read;
    - it was seen merged and the merge is not on the record, unless a tick has
      already said it cannot record it (a ``merged_unchecked_head`` event: the head
      that merged was never reviewed, so a person records it);
    - it was last seen open with its checks still running: ``ci`` is ``pending``, or
      it is ``none`` or ``unknown`` while the delivery is within
      :data:`FRESH_WINDOW_SECONDS` (checks a forge has not registered yet). Past that
      window, a pull request with no checks waits on a person.

    All three hold only on a forge a tick can read: a repository whose remotes
    are all on this machine (``repos.has_no_forge``) is never asked. Everything else
    waits on a person: a pull request seen open with its checks finished, green or
    red, waits on its merge; one seen closed, on a close; an undelivered finished
    branch, on a delivery; an old delivery no look ever saw, on whoever knows what
    became of it. A running heartbeat still asks the forge about all of them.
    """
    from middle_manager import merge_card, repos, stack_merge

    wall = now or datetime.now(UTC)
    rows = conn.execute(
        "SELECT t.id, t.repo_id, r.local_path, r.forge_url, "
        "(SELECT MAX(e.created_at) FROM events e "
        "WHERE e.task_id = t.id AND e.kind = 'delivered') AS delivered_at, "
        "EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id AND e.kind = ?) AS refused "
        f"FROM tasks t LEFT JOIN repos r ON r.id = t.repo_id WHERE {TRACKED_SQL} ORDER BY t.id",
        (stack_merge.UNCHECKED_MERGE_EVENT, *PR_TRACKED, *PR_ABANDONED),
    ).fetchall()
    forge_less: dict[int, bool] = {}

    def readable(row: sqlite3.Row) -> bool:
        if row["repo_id"] is None:
            return True  # asked from its own folder; when in doubt, the forge is asked
        repo_id = int(row["repo_id"])
        if repo_id not in forge_less:
            forge_less[repo_id] = repos.has_no_forge(row["local_path"], row["forge_url"])
        return not forge_less[repo_id]

    motions: dict[int, str | None] = {}
    for row in rows:
        task_id = int(row["id"])
        seen = merge_card.observed(conn, task_id)
        state = str(seen.get("state") or "").upper()
        ci = str(seen.get("ci") or "")
        motion: str | None = None
        if not _looked_since(seen.get("checked_at"), row["delivered_at"]) and (
            _recently_delivered(row["delivered_at"], wall, FIRST_LOOK_OWED_SECONDS)
        ):
            motion = MOTION_FIRST_LOOK
        elif state == "MERGED":
            motion = None if row["refused"] else MOTION_MERGED
        elif state == "OPEN" and (
            ci == "pending"
            or (ci in ("none", "unknown") and _recently_delivered(row["delivered_at"], wall))
        ):
            motion = MOTION_CHECKS
        motions[task_id] = motion if motion is not None and readable(row) else None
    return motions


def _looked_since(checked_at: object, delivered_at: object) -> bool:
    """Was a look taken at or after the delivery? No look is not; no delivery is any look."""
    if not checked_at:
        return False
    if not delivered_at:
        return True
    try:
        looked = datetime.fromisoformat(str(checked_at))
        delivered = datetime.fromisoformat(str(delivered_at))
    except ValueError:
        return True  # unreadable: the look stands, as before a follow-up was known
    if looked.tzinfo is None:
        looked = looked.replace(tzinfo=UTC)
    if delivered.tzinfo is None:
        delivered = delivered.replace(tzinfo=UTC)
    # A look is kept to the second (``record_observation``): one in the delivery's own
    # second is after it.
    return looked >= delivered.replace(microsecond=0)


def unsettled_branches(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[int]:
    """Tracked branches no tick moves (:func:`branch_motions`), oldest task first.

    Not settled either: no merge is on their record and their task is not over. Each
    waits on a person, who records its merge (``mm deliver <id> --merged <sha>``) or
    closes the task; `mm health` names them in one plain line.
    """
    return sorted(t for t, motion in branch_motions(conn, now=now).items() if motion is None)


def duties(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[str]:
    """Work that only moves when the heartbeat ticks, even with no worker in flight.

    A branch in motion (:func:`branch_motions`) waits for the tick that records its
    merge, reads its checks or takes its first look; an approved plan for the tick
    that starts its next part; and a scheduled routine for the tick that says it is
    due. While any of these exist, a heartbeat nobody listens to is a stall, just as
    it is with a worker in flight. A branch that waits on a person is not a duty:
    counted here, it kept the line loud forever over deliveries months old.
    """
    found: list[str] = []
    motions = branch_motions(conn, now=now)
    unrecorded = sorted(t for t, motion in motions.items() if motion == MOTION_MERGED)
    if unrecorded:
        named = ", ".join(f"task {task_id}" for task_id in unrecorded)
        found.append(f"merged on the forge, not recorded in mm: {named}")
    checks = sum(1 for motion in motions.values() if motion == MOTION_CHECKS)
    if checks:
        found.append(f"{checks} pull request(s) with checks running")
    first = sum(1 for motion in motions.values() if motion == MOTION_FIRST_LOOK)
    if first:
        found.append(f"{first} branch(es) delivered in the last day, not yet looked at")
    with contextlib.suppress(sqlite3.Error):
        # Plans never leave `approved`: count one only while a part is still to finish.
        plans = conn.execute(
            "SELECT COUNT(DISTINCT p.id) FROM plans p JOIN plan_parts pp ON pp.plan_id = p.id "
            "WHERE p.status = 'approved' AND pp.state != 'done'"
        ).fetchone()[0]
        if plans:
            found.append(f"{plans} plan(s) with parts to start or finish")
    with contextlib.suppress(Exception):
        from middle_manager.command_center import routines

        scheduled = sum(1 for r in routines.scheduled() if not routines.schedule_state(r)["paused"])
        if scheduled:
            found.append(f"{scheduled} scheduled routine(s)")
    return found


def heartbeat_running() -> bool:
    """Does a long-running watch hold this ``MM_HOME``'s lock right now?

    Asked of the lock, which the kernel keeps honest, not of a pid file; the
    question writes nothing into the lock, so the pid its holder wrote there stays.
    """
    from middle_manager import daemon

    return daemon.lock_held(owner_lock_path())


def listening() -> bool:
    """Is a listener (`mm watch --follow`) proven alive to wake the manager on a tick?"""
    from middle_manager import daemon

    return daemon.running_pid(FOLLOWER) is not None


def run(
    interval: float = DEFAULT_INTERVAL_SECONDS,
    *,
    once: bool = False,
    as_json: bool = False,
    exit_when_idle: bool = False,
    out: TextIO | None = None,
    sleep=time.sleep,
    clock=None,
    detached: bool = False,
    mono=None,
) -> int:
    """Print a tick now and then every ``interval`` seconds until interrupted.

    The watch keeps ticking, but it stops talking. After two consecutive idle
    ticks it says so once and then prints nothing at all until something changes
    — a dispatch, a resume, an event, a check flipping, a worker going quiet —
    at which point the normal line and the five-minute cadence resume on their
    own. The process stays alive through all of it, deliberately: the manager
    runs this under a persistent monitor, and a silent process keeps that monitor
    armed with nothing to re-arm. ``--exit-when-idle`` is the opt-out for scripts
    that want a process that ends; it ends only when nothing is owed a tick
    (:func:`ticks_owed`).

    A long-running watch is the only one for its ``MM_HOME`` (``acquire_owner_lock``;
    ``detached`` when the detached launcher already took it and its stdout is the
    log) and keeps a cursor of the newest event it printed, so a restarted
    heartbeat picks up what happened while it was down instead of losing it. A
    watch in a terminal is the same heartbeat: it records its pid and appends its
    ticks to the same log, so `mm status`, `--detach`, `--stop` and `--follow` all
    find it. ``--once`` is a look: it takes no lock, moves no cursor, does none of
    the tick-driven work and marks nothing said.

    Every tick of a long-running watch is recorded in :func:`tick_path`, quiet or
    not, so a heartbeat that is alive but has stopped ticking is named by `mm
    status`, `mm health` and `mm doctor` and replaced by `mm watch --detach`. A tick
    that runs past its interval says so in one line naming its slow step. Each tick
    also looks at the clocks (``awake.note``) and says once when the machine slept.
    ``clock`` (the wall time, as a datetime) and ``mono`` (the monotonic clock) are
    for tests.
    """
    out = out or sys.stdout  # resolved per call so harness capture sees the ticks
    if once:
        return _run(interval, once, as_json, exit_when_idle, out, sleep, clock, None, mono)
    from middle_manager import daemon

    if not detached:
        # A heartbeat from older code holds no lock, so the lock cannot refuse a
        # second one beside it; the pid file it left can.
        found = daemon.recorded("watch")
        if found.unproven is not None:
            raise WatchOwned(found.note() or "a heartbeat may already be running")
    lock_fd = None if detached else acquire_owner_lock()
    me = os.getpid()
    tee: TextIO | None = None
    # A stop (`--stop`, or `--detach` replacing a hung heartbeat) is SIGTERM. Read as
    # Ctrl-C, it ends the command a tick waits on through `process_group.run`, which
    # stops that command's whole group: nothing the heartbeat started runs on after it.
    import signal

    def _terminate(*_args) -> None:
        raise KeyboardInterrupt

    previous_term = None
    with contextlib.suppress(ValueError):  # not the main thread: leave signals alone
        previous_term = signal.signal(signal.SIGTERM, _terminate)
    try:
        daemon.write_pid_file("watch")
        if not detached:
            tee = open(daemon.log_path("watch"), "a", encoding="utf-8")  # noqa: SIM115
        return _run(interval, once, as_json, exit_when_idle, out, sleep, clock, tee, mono)
    finally:
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)
        if tee is not None:
            tee.close()
        if daemon.running_pid("watch") == me:
            with contextlib.suppress(OSError):
                daemon.pid_path("watch").unlink()
        if lock_fd is not None:
            os.close(lock_fd)  # closing drops the flock


#: How often the heartbeat says again a merge it would not record, while it stands.
UNRECORDED_REMINDER_SECONDS = 3600.0


def _pace_unrecorded(snapshot: dict[str, Any], said: dict[tuple, float], now: float) -> None:
    """Keep in this tick's line only the unrecorded merges due to be said.

    The event and the to-do are written once; the heartbeat's line says a merge it
    would not record when it first sees it, then at most once an hour while it stands,
    with how long it has stood. A line every tick trains the reader to stop reading.
    `mm watch --once`, `mm status` and `mm health` say it every time.
    """
    standing = snapshot.get("unrecorded_merges") or []
    due: list[dict[str, Any]] = []
    for item in standing:
        key = (item.get("task_id"), item.get("pr"), item.get("merged_head"), item.get("unchecked"))
        last = said.get(key)
        if last is None or now - last >= UNRECORDED_REMINDER_SECONDS:
            said[key] = now
            due.append(item)
    snapshot["unrecorded_standing"] = standing
    snapshot["unrecorded_merges"] = due
    snapshot["idle"] = is_idle(snapshot)


def _idle_words(snapshot: dict[str, Any]) -> str:
    """ "idle", naming any merge that stands NOT RECORDED while its hourly line is not due.

    The pacing keeps the heartbeat quiet between reminders, but a quiet line (or an
    exit) that says plain "idle" would claim nothing is owed while one stands.
    """
    owed: list[str] = []
    standing = sum(1 for item in snapshot.get("unrecorded_standing") or [] if item.get("unchecked"))
    if standing:
        merges = (
            "1 merge stands not recorded"
            if standing == 1
            else (f"{standing} merges stand not recorded")
        )
        owed.append(f"{merges}, see `mm status`")
    # Tasks that still need a decision let the heartbeat go quiet once their daily
    # line is said, but the quiet (or exit) line still says they wait.
    waiting = len(snapshot.get("needs_me") or [])
    if waiting:
        tasks = "1 task still needs" if waiting == 1 else f"{waiting} tasks still need"
        owed.append(f"{tasks} a decision, see `{NEEDS_ME_COMMAND}`")
    return "; ".join(["idle", *owed])


def _stood(since: object) -> str | None:
    """How long something said at ``since`` (ISO time) has stood, or None under a minute."""
    if not since:
        return None
    try:
        then = datetime.fromisoformat(str(since))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    minutes = int((datetime.now(UTC) - then).total_seconds() // 60)
    if minutes < 1:
        return None
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def pr_recheck_seconds() -> float:
    """The configured re-check interval for an unchanged pull request (the default without one)."""
    try:
        from middle_manager.config import load_config

        return float(load_config().forge.pr_recheck_minutes) * 60.0
    except Exception:  # noqa: BLE001 - a config problem must never take the heartbeat down
        return DEFAULT_PR_RECHECK_SECONDS


def _run(interval, once, as_json, exit_when_idle, out, sleep, clock, tee, mono=None) -> int:
    conn = init_db()
    newest = max_event_id(conn)
    # A first heartbeat reports the current state, not the whole event history; a
    # restarted one resumes after the last event it printed (never past the newest,
    # in case the database was replaced).
    cursor = None if once else _read_cursor()
    since = newest if cursor is None else min(cursor, newest)
    previous: dict[str, dict[str, Any]] | None = None
    settled: dict[str, dict[str, Any]] = {}
    idle_ticks = 0
    down_said = False
    # When this heartbeat last said each merge it would not record (monotonic seconds).
    unrecorded_said: dict[tuple, float] = {}
    # What has been said, kept beside the cursor so a restart neither repeats a
    # naming nor loses one: when each standing line was last said (the older
    # needs-me count, the usage count, each repository with no forge), and which
    # multiple of its ceiling each task over it was named at.
    said = None if once else _read_said()
    standing_said: dict[str, float] = dict(said["daily"]) if said else {}
    usage = UsagePacing(said["usage"] if said else None)
    # The heartbeat remembers what the forge said, so it asks no more than it must;
    # a look asks about everything once.
    looks = None if once else ForgeLooks(recheck=pr_recheck_seconds(), tick_interval=interval)
    if looks is not None:
        looks.said = standing_said
    mono = mono or time.monotonic
    # The wall time of the tick under way: the clock is read once a tick (a test's
    # clock advances on every read), and the real one is read when it is not given.
    now: list[datetime | None] = [None]

    def wall() -> float:
        return now[0].timestamp() if now[0] is not None else time.time()

    # A look records no tick: only the heartbeat's ticks say it is alive.
    steps = None if once else TickSteps(interval=interval, mono=mono, wall=wall)

    def emit(snapshot: dict[str, Any], text: str) -> None:
        line = json.dumps(snapshot, default=str) if as_json else text
        for stream in (out, tee):
            if stream is not None:
                print(line, file=stream)
                stream.flush()

    while True:
        now[0] = clock() if clock else None
        if steps is not None:
            steps.start()
            # The machine's sleep is looked for first, so this tick's health already
            # counts a worker's silence from the wake, and says the sleep once.
            steps("noticing whether the machine slept")
            with contextlib.suppress(sqlite3.Error):
                awake.note(conn, by="heartbeat", wall=wall(), mono=mono())
        # A forge read the tick waits on gets 30 s, not the door's 300: a pull
        # request it could not read is looked at again at the next re-check, and a
        # tick that waits five minutes on one read is a heartbeat that is not ticking.
        progress = (
            process_group.progress(steps.mark) if steps is not None else contextlib.nullcontext()
        )
        with git_door.forge_reads_within(git_door.FORGE_READ_SECONDS), progress:
            snapshot = tick(
                conn,
                since_event_id=since,
                previous_prs=previous,
                settled_prs=settled,
                now=now[0],
                announce=not once,
                looks=looks,
                step=steps,
                interval=None if once else interval,
            )
        if steps is not None:
            steps("pacing and saying the line")
        since = snapshot["last_event_id"]
        previous = pr_index(snapshot["prs"])
        settled = settled_index(settled, snapshot["prs"])
        if not once:
            _pace_unrecorded(snapshot, unrecorded_said, time.monotonic())
            _pace_needs_me(snapshot, standing_said, time.monotonic())
            _pace_owed(snapshot, standing_said, time.monotonic())
            _pace_usage(snapshot, usage, standing_said, time.monotonic())
        # A supervisor that is not running is said first: by a look every time, by
        # the heartbeat once each time it goes down (said again if it comes back and
        # goes down again).
        down = snapshot.get("supervisor")
        if down and (once or not down_said):
            snapshot["supervisor_news"] = down
            snapshot["idle"] = False
        down_said = bool(down)
        if once:  # a single tick is always spoken, idle or not
            line = render(snapshot)
            if not heartbeat_running():
                # A look moves nothing; with no heartbeat, nothing else does either.
                snapshot["heartbeat"] = "not running"
                line += " | " + NOT_RUNNING_NOTE
            emit(snapshot, line)
            return 0
        idle_ticks = idle_ticks + 1 if snapshot["idle"] else 0
        # Quiet is not done: a duty only a tick moves keeps a script's heartbeat
        # running, by the same test that makes its absence loud.
        if idle_ticks >= 2 and exit_when_idle and not ticks_owed(conn):
            emit(
                snapshot,
                f"TEAM {_when(snapshot)} — {_idle_words(snapshot)}; watch exiting "
                "(--exit-when-idle)",
            )
            _write_cursor(since)
            _write_said(standing_said, usage)
            return 0
        if idle_ticks < 2:
            emit(snapshot, render(snapshot))
        elif idle_ticks == 2:
            emit(
                snapshot,
                f"TEAM {_when(snapshot)} — {_idle_words(snapshot)}; watch quiet until "
                "something changes",
            )
        # Past that, an idle tick says nothing at all: silence is the report.
        # Only after the line is out is its news counted as said.
        _write_cursor(since)
        _write_said(standing_said, usage)
        if steps is not None:
            # Recorded quiet or not, so a quiet heartbeat is never taken for a hung one.
            took = steps.finish()
            slow = steps.slow_line(took)
            if slow:
                emit({"at": snapshot["at"], "slow_tick": slow}, f"TEAM {_when(snapshot)} — {slow}")
        sleep(interval)
