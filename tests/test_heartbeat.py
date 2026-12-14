"""One heartbeat per installation, said once in its log, and a listener that wakes the manager.

The runtime review of 2026-12-04 found the runtime contract giving two incompatible
ways to run the heartbeat (D1): a harness-tracked `mm watch` that wakes the manager
but dies under memory pressure, and a detached one whose ticks go to a log nobody
reads. The rule now: `mm watch --detach` is the one durable heartbeat, and the
manager arms `mm watch --follow` in its harness to be woken. These tests hold the
pieces that make that true.
"""

from __future__ import annotations

import argparse
import io
import os
from datetime import UTC, datetime, timedelta

import pytest

from middle_manager import board, cli, daemon, memory_items, watch
from middle_manager.state import init_db, store

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(mm_home, monkeypatch):
    monkeypatch.setattr(watch, "_run_gh", lambda args, cwd=None: (127, ""))
    return init_db()


def _closed_task_with_note_and_todo(conn) -> int:
    run_id = store.create_run(conn, "ship the widget")
    task_id = store.add_task(conn, run_id=run_id, title="build widget")
    memory_items.add_note(conn, "for the task", until=f"task:{task_id}")
    board.add("tidy up after the task", task_id=task_id, conn=conn)
    store.set_task_status(conn, task_id, "closed")
    return task_id


def _stop_after(ticks: int):
    calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        calls.append(seconds)
        if len(calls) >= ticks:
            raise KeyboardInterrupt

    return fake_sleep


# --------------------------------------------------------------------------- #
# Said once, by the watch (E3)
# --------------------------------------------------------------------------- #


def test_a_retirement_the_supervisor_made_is_said_once_by_the_watch(conn, mm_home) -> None:
    """E3: the supervisor retired on its own tick and discarded the result, so the
    heartbeat (whose own retire found nothing left to do) never said it."""
    from middle_manager.supervisor.server import SupervisorServer

    before = watch.max_event_id(conn)
    _closed_task_with_note_and_todo(conn)
    SupervisorServer(socket_path=str(mm_home / "t.sock"))._tick_memory()

    first = watch.tick(conn, since_event_id=before)
    assert "retired with their work: 1 note(s), 1 todo(s)" in watch.render(first)
    assert not first["idle"]

    second = watch.tick(conn, since_event_id=first["last_event_id"])
    assert "retired with their work" not in watch.render(second)


def test_a_restarted_watch_says_what_happened_while_it_was_down(conn) -> None:
    """D1/E3: a watch started from the newest event lost everything that happened
    between its last tick and its restart; the log is the only channel, so it resumes
    after the last event it printed."""
    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=1, out=out, sleep=_stop_after(1))

    _closed_task_with_note_and_todo(conn)
    memory_items.retire_due(conn)  # the supervisor's tick, while no watch ran

    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=1, out=out, sleep=_stop_after(1))
    assert "retired with their work: 1 note(s), 1 todo(s)" in out.getvalue()


def test_a_once_look_takes_no_news_from_the_heartbeat(conn) -> None:
    """D1: `mm watch --once` marked an expired note as said, so the heartbeat's log,
    the channel that wakes the manager, never named it."""
    note = memory_items.add_note(conn, "audit the queue", until="manual", now=NOW - timedelta(30))
    memory_items.retire_due(conn)

    out = io.StringIO()
    assert watch.run(interval=1, once=True, out=out, sleep=lambda s: None) == 0
    assert f"#{note}" in out.getvalue()
    assert not watch.cursor_path().exists()

    assert watch.tick(conn)["notes_expired"] == [{"id": note, "text": "audit the queue"}]


# --------------------------------------------------------------------------- #
# One watch per MM_HOME
# --------------------------------------------------------------------------- #


def test_a_second_long_running_watch_is_refused(conn, capsys) -> None:
    """D1: two watches would split the news; one per MM_HOME, held by an OS lock."""
    fd = watch.acquire_owner_lock()
    try:
        with pytest.raises(watch.WatchOwned, match="mm watch --follow"):
            watch.run(interval=1, out=io.StringIO(), sleep=_stop_after(1))
        assert cli.main(["watch", "--interval", "1"]) == 1
        assert "a watch already runs" in capsys.readouterr().err
        # A look is not a second heartbeat.
        assert watch.run(interval=1, once=True, out=io.StringIO()) == 0
    finally:
        os.close(fd)
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=1, out=io.StringIO(), sleep=_stop_after(1))


# --------------------------------------------------------------------------- #
# The listener
# --------------------------------------------------------------------------- #


def _follow_args() -> argparse.Namespace:
    return argparse.Namespace(interval=300.0, json=False, exit_when_idle=False)


def test_the_listener_prints_new_ticks_and_says_it_is_listening(conn, monkeypatch) -> None:
    """D1: a detached watch's ticks woke nobody; `--follow` prints each new line."""
    log = daemon.log_path("watch")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("TEAM old line\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_detach_watch", lambda args, quiet=False: 0)
    monkeypatch.setattr(
        daemon, "running_pid", lambda name: os.getpid() if name == "watch" else _real(name)
    )
    seen: list[bool] = []

    def tick_lands(_seconds: float) -> None:
        seen.append(watch.listening())
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("TEAM 12:05 UTC — new line\n")

    out = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=tick_lands, out=out, polls=2) == 0

    text = out.getvalue()
    assert "TEAM 12:05 UTC — new line" in text
    assert "old line" not in text  # it follows from now, it does not replay
    assert seen == [True, True]
    assert not watch.listening()  # its pid is gone once it stops


_real = daemon.running_pid


def test_the_listener_says_once_when_the_heartbeat_stops(conn, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_detach_watch", lambda args, quiet=False: 0)
    out = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=lambda s: None, out=out, polls=3) == 0
    assert out.getvalue().count("HEARTBEAT STOPPED") == 1


def _proven(*names: str):
    """A stand-in for ``daemon.recorded`` that proves pid 4242 for ``names`` only."""
    return lambda name: daemon.PidRecord(name, pid=4242 if name in names else None)


def test_status_says_when_nothing_is_listening_while_work_is_in_flight(conn, monkeypatch) -> None:
    """D1: the weak point of a detached heartbeat is a dead listener nobody notices."""
    monkeypatch.setattr(daemon, "recorded", _proven("watch"))
    assert "nothing is listening to the heartbeat" in watch.heartbeat_line(
        owed=watch.Owed(in_flight=True)
    )
    assert "nothing is listening" not in watch.heartbeat_line(owed=watch.Owed())

    monkeypatch.setattr(daemon, "recorded", _proven("watch", watch.FOLLOWER))
    assert "listener armed" in watch.heartbeat_line(owed=watch.Owed(in_flight=True))

    monkeypatch.setattr(daemon, "recorded", _proven())
    assert "mm watch --follow" in watch.heartbeat_line(owed=watch.Owed(in_flight=True))


def test_status_counts_work_only_a_tick_moves(conn, monkeypatch) -> None:
    """D1: with no worker in flight, a branch just delivered still needs the tick that
    takes its first look; a silent heartbeat is a stall then too."""
    run_id = store.create_run(conn, "ship it")
    task_id = store.add_task(conn, run_id=run_id, title="delivered")
    store.update_task_fields(conn, task_id, branch="mm/landing")
    store.append_event(conn, kind="delivered", payload={"pr_exists": True}, task_id=task_id)
    store.set_task_status(conn, task_id, "delivered")
    first_look = "1 branch(es) delivered in the last day, not yet looked at"
    assert watch.duties(conn) == [first_look]

    monkeypatch.setattr(daemon, "recorded", _proven("watch"))
    line = watch.heartbeat_line(owed=watch.ticks_owed(conn))
    assert f"nothing is listening to the heartbeat ({first_look})" in line
    assert "mm watch --follow" in line


def test_a_returning_listener_prints_what_the_heartbeat_said_while_it_was_away(
    conn, monkeypatch
) -> None:
    """D1: `--follow` started at the end of the log, so a say-once line printed while the
    harness had dropped the listener (a compaction, a task cleanup) was never read."""
    log = daemon.log_path("watch")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("TEAM before any listener\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_detach_watch", lambda args, quiet=False: 0)

    first = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=lambda s: None, out=first, polls=1) == 0
    assert "before any listener" not in first.getvalue()  # a first listener starts at now

    with open(log, "a", encoding="utf-8") as fh:
        fh.write("TEAM 12:10 UTC — retired with their work: 1 note(s)\n")

    again = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=lambda s: None, out=again, polls=1) == 0
    assert "retired with their work: 1 note(s)" in again.getvalue()
    assert "before any listener" not in again.getvalue()

    # A replaced log is read from its start.
    log.unlink()
    log.write_text("TEAM fresh log\n", encoding="utf-8")
    third = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=lambda s: None, out=third, polls=1) == 0
    assert "fresh log" in third.getvalue()


def test_a_cursor_ahead_of_the_database_is_brought_back(conn) -> None:
    """D1: a cursor saved against a database that was since replaced must not hide every
    event until the new one catches up."""
    watch.cursor_path().parent.mkdir(parents=True, exist_ok=True)
    watch.cursor_path().write_text("999999", encoding="utf-8")
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=1, out=io.StringIO(), sleep=_stop_after(1))
    assert int(watch.cursor_path().read_text()) == watch.max_event_id(conn)

    _closed_task_with_note_and_todo(conn)
    memory_items.retire_due(conn)
    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        watch.run(interval=1, out=out, sleep=_stop_after(1))
    assert "retired with their work" in out.getvalue()


def test_a_plan_line_that_lands_mid_tick_is_said_exactly_once(conn, monkeypatch) -> None:
    """D1 (from the review of #166): plan news was read before the event scan took its
    last id, so a line landing in between was said on this tick and again on the next."""
    from middle_manager import plan_parts

    real = plan_parts.news_since
    landed: list[int] = []

    def lands_mid_tick(c, after_event_id, **kwargs):
        if not landed:  # the supervisor says something after the scan, before the read
            landed.append(
                store.append_event(
                    c, kind="plan_part_started", payload={"said": "plan k: started part a"}
                )
            )
        return real(c, after_event_id, **kwargs)

    monkeypatch.setattr(plan_parts, "news_since", lands_mid_tick)
    first = watch.tick(conn, since_event_id=watch.max_event_id(conn))
    second = watch.tick(conn, since_event_id=first["last_event_id"])
    third = watch.tick(conn, since_event_id=second["last_event_id"])

    said = [snap["plans"].count("plan k: started part a") for snap in (first, second, third)]
    assert said == [0, 1, 0]


def test_a_second_listener_is_refused_so_it_cannot_move_the_place_in_the_log(
    conn, monkeypatch, capsys
) -> None:
    """D1 (re-check of 174): two listeners shared one offset, so one nobody read moved it
    past a say-once line and the manager's re-armed listener never replayed it."""
    log = daemon.log_path("watch")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("TEAM said once\n", encoding="utf-8")
    other = os.getppid()  # a live process that is not this one, recorded as a listener is
    daemon.write_pid_file(watch.FOLLOWER, other)
    monkeypatch.setattr(cli, "_detach_watch", lambda args, quiet=False: 0)

    out = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=lambda s: None, out=out, polls=1) == 1
    assert f"already following the heartbeat (pid {other})" in capsys.readouterr().err
    assert not watch.follow_offset_path().exists()
    assert out.getvalue() == ""


def test_a_replay_too_long_to_print_names_the_log_and_the_range_it_skipped(
    conn, monkeypatch
) -> None:
    """D1 (re-check of 174): past the cap the listener gave only a byte count and pointed
    at `--once`, which no longer shows say-once news; a `merged:` line there was lost."""
    log = daemon.log_path("watch")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("", encoding="utf-8")
    watch.save_follow_offset(log, 0)
    filler = "TEAM 12:00 UTC — merged: task 7 PR #70\n" + "x" * 99 + "\n"
    log.write_text(filler * 700 + "TEAM 13:00 UTC — the latest line\n", encoding="utf-8")
    size = log.stat().st_size
    monkeypatch.setattr(cli, "_detach_watch", lambda args, quiet=False: 0)

    out = io.StringIO()
    assert cli._follow_watch(_follow_args(), sleep=lambda s: None, out=out, polls=1) == 0
    skipped = size - watch.REPLAY_CAP_BYTES
    text = out.getvalue()
    assert f"SKIPPED: bytes 0-{skipped} of {log}" in text
    assert "read them there" in text and "mm watch --once" not in text
    assert "the latest line" in text


def test_a_look_with_no_heartbeat_says_nothing_else_will_move(conn) -> None:
    """D1 (re-check of 174): `--once` moves nothing, so with no heartbeat it must say so."""
    out = io.StringIO()
    assert watch.run(interval=1, once=True, out=out) == 0
    assert "heartbeat not running" in out.getvalue() and "mm watch --follow" in out.getvalue()

    fd = watch.acquire_owner_lock()
    try:
        beside = io.StringIO()
        assert watch.run(interval=1, once=True, out=beside) == 0
        assert "heartbeat not running" not in beside.getvalue()
    finally:
        os.close(fd)


def test_status_counts_only_what_a_tick_can_still_move(conn) -> None:
    """D1 (re-check of 174): a pull request closed unmerged and a finished plan counted as
    open work forever, so the status line was always loud and would be ignored."""
    from middle_manager import merge_card

    run_id = store.create_run(conn, "ship it")
    closed = store.add_task(conn, run_id=run_id, title="closed unmerged")
    store.update_task_fields(conn, closed, branch="mm/closed")
    store.set_task_status(conn, closed, "delivered")
    merge_card.record_observation(conn, closed, {"pr": 9, "state": "CLOSED", "ci": "pass"})
    stamp = NOW.isoformat()
    plan_id = conn.execute(
        "INSERT INTO plans (key, title, status, spec, created_at, updated_at) "
        "VALUES ('k', 'finished plan', 'approved', '{}', ?, ?)",
        (stamp, stamp),
    ).lastrowid
    conn.execute(
        "INSERT INTO plan_parts (plan_id, part, position, state, updated_at) "
        "VALUES (?, 'a', 0, 'done', ?)",
        (plan_id, stamp),
    )
    conn.commit()
    assert watch.duties(conn) == []

    open_pr = store.add_task(conn, run_id=run_id, title="open")
    store.update_task_fields(conn, open_pr, branch="mm/open")
    store.set_task_status(conn, open_pr, "delivered")
    merge_card.record_observation(conn, open_pr, {"pr": 10, "state": "OPEN", "ci": "pending"})
    conn.execute(
        "INSERT INTO plan_parts (plan_id, part, position, state, updated_at) "
        "VALUES (?, 'b', 1, 'waiting', ?)",
        (plan_id, stamp),
    )
    conn.commit()
    assert watch.duties(conn) == [
        "1 pull request(s) with checks running",
        "1 plan(s) with parts to start or finish",
    ]
