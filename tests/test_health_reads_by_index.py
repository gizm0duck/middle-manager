"""`mm health`, `mm status` and the heartbeat find rare events by index, not by scanning.

On 2026-12-13 a long-lived installation's state database was 1.8 GB with about
288,000 events, and `mm health` took 1.4 s. Six reads (the worker pushes no one has
seen, the owed forge checks, the unread and unexamined refs, the merges no one
recorded, and whether a repository's forge check was said to be falling behind)
each asked for a handful of rare event kinds, and each scanned every event to find
them: about 0.6 s together, paid again on every heartbeat tick. Schema 39 adds an
index on the event kind, in id order; the tests below read each query's plan, so a
query rewritten past the index, or the index dropped, fails here.

The look at the worktree pools resolved every recorded lease's path once per pool
root (7,560 resolutions for 24 slots); it now resolves each path once per look.
"""

from __future__ import annotations

import sqlite3
from collections import Counter

import pytest

from middle_manager import awake, git_door, health, repos, watch, worker_push
from middle_manager.state import db, init_db, store

REPO_ID = 1


def _seeded() -> sqlite3.Connection:
    """Each kind the reads look for, once, so every branch of every read runs."""
    conn = init_db()
    run_id = store.create_run(conn, "acmecorp work")
    task_id = store.add_task(conn, run_id=run_id, title="acmecorp work")
    repo = {"repo_id": REPO_ID, "for": "repository"}
    for kind, payload in (
        (worker_push.WORKER_PUSHED, {"summary": "a worker pushed"}),
        (worker_push.REFS_UNEXAMINED, {**repo, "summary": "refs not examined"}),
        (worker_push.FORGE_CHECK_BEHIND, {**repo, "summary": "not keeping up"}),
        (worker_push.WORKER_PUSH_SEEN, {"task_id": task_id, "repo_id": REPO_ID}),
        (worker_push.REFS_UNEXAMINED_SETTLED, {"repo_id": REPO_ID}),
        (worker_push.FORGE_CHECK_OWED, {"summary": "check owed"}),
        (worker_push.REF_UNREAD, {"repo_id": REPO_ID, "ref": "refs/heads/x"}),
        (worker_push.REF_UNREAD_SETTLED, {"repo_id": REPO_ID, "ref": "refs/heads/x"}),
        ("merged_unchecked_head", {"pr": 7, "merged_head": "a" * 40}),
        (awake.SLEPT_EVENT, {"until": "2026-12-10T08:36:00+00:00", "seconds": 60}),
    ):
        store.append_event(conn, kind=kind, payload=payload, run_id=run_id, task_id=task_id)
    # The rest of the history: the kinds a long-lived installation has most of.
    for n in range(50):
        store.append_event(
            conn, kind="worker_assistant", payload={"n": n}, run_id=run_id, task_id=task_id
        )
    return conn


READS = {
    "worker_push.unseen": worker_push.unseen,
    "worker_push.owed_checks": worker_push.owed_checks,
    "worker_push.unread_refs": worker_push.unread_refs,
    "worker_push.unexamined_refs": worker_push.unexamined_refs,
    "watch.standing_unchecked_merges": watch.standing_unchecked_merges,
    "worker_push._behind_said": lambda conn: worker_push._behind_said(conn, REPO_ID),
    "health.slots_maybe_held": health.slots_maybe_held,
    "awake.last_sleep": awake.last_sleep,
    "awake.news_since": lambda conn: awake.news_since(conn, 0, upto=2**62),
}


def _plans(conn: sqlite3.Connection, read) -> list[tuple[str, list[str]]]:
    """Each statement ``read`` ran against the events table, with its query plan."""
    ran: list[str] = []
    conn.set_trace_callback(ran.append)
    try:
        read(conn)
    finally:
        conn.set_trace_callback(None)
    return [
        (sql, [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")])
        for sql in dict.fromkeys(ran)
        if sql.lstrip().upper().startswith("SELECT") and "FROM events" in sql
    ]


@pytest.mark.parametrize("name", list(READS))
def test_each_read_finds_its_events_by_kind_and_scans_none(mm_home, name):
    conn = _seeded()
    plans = _plans(conn, READS[name])
    assert plans, f"{name} ran no query against the events"
    for sql, plan in plans:
        scans = [step for step in plan if step.startswith("SCAN")]
        assert not scans, f"{name} scans the events: {sql}\n{plan}"
    assert any("USING INDEX idx_events_kind" in step for _sql, plan in plans for step in plan), (
        f"{name} does not use the event-kind index: {plans}"
    )


def test_an_older_database_gains_the_event_kind_index(mm_home):
    conn = init_db()
    conn.execute("DROP INDEX idx_events_kind")
    conn.execute("PRAGMA user_version = 38")
    conn.commit()
    conn.close()

    migrated = init_db()

    assert db.schema_version(migrated) == db.SCHEMA_VERSION == 39
    columns = [
        (row["name"], row["desc"])
        for row in migrated.execute("PRAGMA index_xinfo(idx_events_kind)")
        if row["key"]
    ]
    assert columns == [("kind", 0), ("id", 0)], "kind, then id order (read backwards: newest)"


def test_one_kind_reads_oldest_first_unordered_and_newest_first_without_a_sort(mm_home):
    """Reads of one kind with no ORDER BY (a few in the runtime) still come back in id
    order, as the table scan returned them; newest first walks the index backwards."""
    conn = init_db()
    ids = [
        store.append_event(conn, kind=kind, payload={})
        for kind in ("worktree_missing", "worker_assistant", "worktree_missing", "worktree_missing")
    ]
    ids = [i for i, kind in zip(ids, "mamm", strict=True) if kind == "m"]

    unordered = "SELECT id FROM events WHERE kind = 'worktree_missing'"
    assert [row["id"] for row in conn.execute(unordered)] == ids
    newest = "SELECT id FROM events WHERE kind = 'worktree_missing' ORDER BY id DESC LIMIT 1"
    assert [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {newest}")] == [
        "SEARCH events USING COVERING INDEX idx_events_kind (kind=?)"
    ]


def test_owed_checks_are_listed_by_task_as_before(mm_home):
    """The owed checks came back in task order when their read scanned the task index."""
    conn = init_db()
    run_id = store.create_run(conn, "acmecorp work")
    first, second = (store.add_task(conn, run_id=run_id, title=t) for t in ("one", "two"))
    for task_id in (second, first):
        store.append_event(
            conn,
            kind=worker_push.FORGE_CHECK_OWED,
            payload={"summary": f"task {task_id} owed"},
            run_id=run_id,
            task_id=task_id,
        )

    assert [entry["task_id"] for entry in worker_push.owed_checks(conn)] == [first, second]


def test_unexamined_repositories_are_listed_in_the_order_first_recorded(mm_home):
    """Repository 2's record came first, so it is listed first, whatever the index order."""
    conn = init_db()
    run_id = store.create_run(conn, "acmecorp work")
    first, second = (store.add_task(conn, run_id=run_id, title=t) for t in ("one", "two"))
    for task_id, repo_id in ((second, 2), (first, 1)):
        store.append_event(
            conn,
            kind=worker_push.REFS_UNEXAMINED,
            payload={"repo_id": repo_id, "for": "repository", "summary": f"repo {repo_id}"},
            run_id=run_id,
            task_id=task_id,
        )

    assert [entry["task_id"] for entry in worker_push.unexamined_refs(conn)] == [second, first]


def test_worktrees_back_are_noted_in_the_order_their_absence_was_said(mm_home, tmp_path):
    conn = init_db()
    run_id = store.create_run(conn, "acmecorp work")
    first, second = (store.add_task(conn, run_id=run_id, title=t) for t in ("one", "two"))
    said = [(second, tmp_path / "b"), (first, tmp_path / "a")]
    for task_id, folder in said:
        folder.mkdir()
        store.append_event(
            conn,
            kind=watch.WORKTREE_MISSING_EVENT,
            payload={"task_id": task_id, "path": str(folder)},
            task_id=task_id,
        )

    watch.note_worktrees_back(conn, [])

    back = conn.execute(
        "SELECT task_id FROM events WHERE kind = ? ORDER BY id", (watch.WORKTREE_BACK_EVENT,)
    ).fetchall()
    assert [row["task_id"] for row in back] == [second, first]


def test_the_pool_look_resolves_each_path_once_and_asks_git_once_per_slot(
    mm_home, source_repo, tmp_path, monkeypatch
):
    """Many pool roots and many recorded leases: each lease path is resolved once, not
    once per root, and each slot gets one `git rev-parse`."""
    added = repos.add_repo(source_repo, name="acme-app")
    treehouse = tmp_path / "treehouse-home"
    for n in range(4):  # the user's own pools for the repository: none of mm's slots
        (treehouse / f"acme-app-{n:06x}" / "1" / "acme-app").mkdir(parents=True)
    pool = mm_home / "worktree-pools"
    slots = [pool / f"slot-{n}" for n in range(3)]
    for slot in slots:  # lost their .git: unusable
        (slot / "docker").mkdir(parents=True)
    conn = init_db()
    repo_id = store.get_repo(conn, added.name)["id"]
    leased = [str(tmp_path / "elsewhere" / f"slot-{n}") for n in range(20)]
    for n, path in enumerate(leased):
        conn.execute(
            "INSERT INTO leases (id, repo_id, branch, worktree_path, status, created_at) "
            "VALUES (?, ?, ?, ?, 'released', '2026-12-13')",
            (f"lease-{n}", repo_id, f"mm/{n}", path),
        )
    conn.commit()

    resolved: Counter[str] = Counter()
    real_on_disk = git_door.on_disk
    located: list[str] = []
    real_locate = git_door._locate

    def on_disk(path):
        resolved[str(path)] += 1
        return real_on_disk(path)

    def locate(path, **kwargs):
        located.append(path)
        return real_locate(path, **kwargs)

    monkeypatch.setattr(git_door, "on_disk", on_disk)
    monkeypatch.setattr(git_door, "_locate", locate)

    found = health.unusable_slots(conn)

    assert sorted(entry["path"] for entry in found) == sorted(str(slot) for slot in slots)
    assert len(located) == len(slots), "one `git rev-parse` per slot"
    assert {path: resolved[path] for path in leased} == dict.fromkeys(leased, 1)


def test_the_pool_look_resolves_paths_again_on_the_next_look(mm_home, monkeypatch):
    """Remembered for one look only: the disk changes between commands."""
    calls: list[str] = []
    real_on_disk = git_door.on_disk
    monkeypatch.setattr(git_door, "on_disk", lambda p: calls.append(str(p)) or real_on_disk(p))

    first, second = health._disk_spellings(), health._disk_spellings()
    first("/nowhere/a")
    first("/nowhere/a")
    second("/nowhere/a")

    assert calls == ["/nowhere/a", "/nowhere/a"]
