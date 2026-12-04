"""No pid from a pid file is signalled or reported as running without proof that it is ours.

On 2026-12-04 an end-to-end upgrade test put an unrelated process's pid in
``run/watch.pid``, as a crash or a reboot leaves it: `mm status` reported that
process as the running heartbeat and `mm watch --stop` killed it. The proof for a
process that holds a lock (the watch, the supervisor) is that lock; for the
listener, which holds none, it is the start time stored beside the pid.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import threading
import time

import pytest

from middle_manager import cli, daemon, watch
from middle_manager.supervisor import procs
from middle_manager.supervisor.server import SupervisorServer

NAMES = ("watch", "supervisor", watch.FOLLOWER)


@pytest.fixture
def stranger():
    """A live process that is none of mm's: what a reused pid points at."""
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()
    time.sleep(0.1)
    yield proc
    if proc.poll() is None:
        proc.kill()


@pytest.fixture
def run(mm_home):
    path = mm_home / "run"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _alive(proc) -> bool:
    return proc.poll() is None


def _old_style(name: str, pid: int) -> None:
    """A pid file as every mm before start times wrote it: the pid alone."""
    daemon.pid_path(name).write_text(str(pid), encoding="utf-8")


def _wrong_start(name: str, pid: int) -> None:
    """A pid file whose stored start time is some earlier process's on the same pid."""
    daemon.pid_path(name).write_text(f"{pid}\nMon Jan  1 00:00:00 2001\n", encoding="utf-8")


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("write", [_old_style, _wrong_start])
def test_a_pid_file_naming_a_stranger_is_stale_removed_and_never_reported(
    run, stranger, name, write
) -> None:
    write(name, stranger.pid)
    found = daemon.recorded(name)
    assert found.pid is None and found.stale == stranger.pid
    assert "removed a stale" in found.note() and str(stranger.pid) in found.note()
    assert not daemon.pid_path(name).exists()
    assert _alive(stranger)


@pytest.mark.parametrize("name", ["watch", "supervisor"])
def test_a_free_lock_proves_the_file_stale_even_with_a_matching_start_time(
    run, stranger, name
) -> None:
    """The stranger's own start time is beside its pid, but no watch holds the lock."""
    daemon.write_pid_file(name, stranger.pid)
    assert daemon.recorded(name).stale == stranger.pid
    assert not daemon.pid_path(name).exists()
    assert _alive(stranger)


def test_watch_stop_leaves_the_stranger_alive_and_says_the_file_was_stale(
    run, stranger, capsys
) -> None:
    _old_style("watch", stranger.pid)
    assert cli.main(["watch", "--stop"]) == 0
    out = capsys.readouterr().out
    assert "no detached watch was running" in out
    assert f"removed a stale run/watch.pid: pid {stranger.pid} is not the watch" in out
    assert "nothing was signalled" in out
    time.sleep(0.2)
    assert _alive(stranger)
    assert not daemon.pid_path("watch").exists()


def test_status_does_not_report_the_stranger_as_the_heartbeat_and_says_why(
    run, stranger, capsys
) -> None:
    _old_style("watch", stranger.pid)
    _old_style(watch.FOLLOWER, stranger.pid)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("heartbeat:"))
    assert line.startswith("heartbeat: not running")
    assert f"running (pid {stranger.pid})" not in out and "listener armed" not in out
    assert f"removed a stale run/watch.pid: pid {stranger.pid}" in line
    assert f"removed a stale run/{watch.FOLLOWER}.pid: pid {stranger.pid}" in line
    assert _alive(stranger)
    assert not daemon.pid_path("watch").exists()
    assert not daemon.pid_path(watch.FOLLOWER).exists()


def test_an_old_pid_file_under_a_held_lock_that_names_another_pid_is_left_alone(
    run, stranger, capsys
) -> None:
    """Something holds the lock, but the file names a pid the holder did not write."""
    lock = run / "watch.lock"
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, str(os.getpid()).encode())
        _old_style("watch", stranger.pid)
        assert cli.main(["watch", "--stop"]) == 0
        out = capsys.readouterr().out
        assert f"pid {stranger.pid} in run/watch.pid could not be proven to be the watch" in out
        time.sleep(0.2)
        assert _alive(stranger)
        assert daemon.pid_path("watch").exists()  # not provably stale: kept for a person
    finally:
        os.close(fd)


def test_an_old_pid_file_naming_the_lock_holder_is_still_proven(run, stranger) -> None:
    """An upgrade: a watch from before start times holds the lock and wrote both files."""
    lock = run / "watch.lock"
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.write_text(str(stranger.pid), encoding="utf-8")
        _old_style("watch", stranger.pid)
        assert daemon.recorded("watch").pid == stranger.pid
    finally:
        os.close(fd)


def test_the_listener_is_proven_by_its_start_time(run, stranger) -> None:
    daemon.write_pid_file(watch.FOLLOWER, stranger.pid)
    assert daemon.recorded(watch.FOLLOWER).pid == stranger.pid
    assert watch.listening()
    assert daemon.pid_path(watch.FOLLOWER).read_text().splitlines() == [
        str(stranger.pid),
        procs.process_started(stranger.pid),
    ]


def test_supervisor_status_with_none_running_removes_a_stale_pid_file_and_says_so(
    run, stranger, capsys
) -> None:
    _old_style("supervisor", stranger.pid)
    assert cli.main(["supervisor", "status"]) == 1
    err = capsys.readouterr().err
    assert f"removed a stale run/supervisor.pid: pid {stranger.pid} is not the supervisor" in err
    assert _alive(stranger)
    assert not daemon.pid_path("supervisor").exists()


def test_supervisor_status_proves_a_live_supervisor_and_leaves_a_stranger_alone(
    run, stranger, capsys
) -> None:
    server = SupervisorServer()
    server.start_background()
    try:
        assert daemon.recorded("supervisor").pid == os.getpid()
        assert cli.main(["supervisor", "status"]) == 0
        assert "(detached)" in capsys.readouterr().out  # its own pid file, proven

        # The file now names a stranger the lock holder never wrote: not reported, kept.
        _old_style("supervisor", stranger.pid)
        assert cli.main(["supervisor", "status"]) == 0
        out = capsys.readouterr().out
        assert f"supervisor up (pid {os.getpid()}) at" in out and "(detached)" not in out
        assert f"pid {stranger.pid} in run/supervisor.pid could not be proven" in out
        assert daemon.stop("supervisor").pid is None
        time.sleep(0.2)
        assert _alive(stranger)
    finally:
        server.stop()


def test_a_proven_watch_is_still_stopped(run) -> None:
    """The proof costs nothing to the real case: a watch holding its lock is stopped."""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
            str(run / "watch.lock"),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "locked"
        daemon.write_pid_file("watch", proc.pid)
        found = daemon.stop("watch", grace=5.0)
        assert found.pid == proc.pid
        assert proc.wait(timeout=5) != 0
        assert not daemon.pid_path("watch").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
