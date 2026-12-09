"""No pid from a pid file is signalled or reported as running without proof that it is ours.

On 2026-12-04 an end-to-end upgrade test put an unrelated process's pid in
``run/watch.pid``, as a crash or a reboot leaves it: `mm status` reported that
process as the running heartbeat and `mm watch --stop` killed it. The proof for a
process that holds a lock (the watch, the supervisor) is that lock; for the
listener, which holds none, it is the start time stored beside the pid.

A second review the same day found the other side of it: older code wrote the pid
alone and ran the watch with no lock, so a live heartbeat from before the update
was called stale and a second one could start beside it. A pid-only file naming a
live process is therefore never removed, signalled or reported either way.
"""

from __future__ import annotations

import argparse
import fcntl
import io
import json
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
def test_a_pid_file_whose_start_time_differs_is_stale_removed_and_never_reported(
    run, stranger, name
) -> None:
    _wrong_start(name, stranger.pid)
    found = daemon.recorded(name)
    assert found.pid is None and found.stale == stranger.pid
    assert "removed a stale" in found.note() and str(stranger.pid) in found.note()
    assert not daemon.pid_path(name).exists()
    assert _alive(stranger)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("write", [_old_style, _wrong_start])
def test_a_pid_file_naming_a_dead_pid_is_stale_in_either_format(run, name, write) -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()
    write(name, gone.pid)
    assert daemon.recorded(name).stale == gone.pid
    assert not daemon.pid_path(name).exists()


@pytest.mark.parametrize("name", ["watch", "supervisor"])
def test_a_free_lock_proves_the_file_stale_even_with_a_matching_start_time(
    run, stranger, name
) -> None:
    """The stranger's own start time is beside its pid, but the lock is there and free."""
    (run / daemon.LOCKS[name]).touch()
    daemon.write_pid_file(name, stranger.pid)
    assert daemon.recorded(name).stale == stranger.pid
    assert not daemon.pid_path(name).exists()
    assert _alive(stranger)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("lock_file", [False, True], ids=["no-lock-file", "free-lock-file"])
def test_an_old_format_file_naming_a_live_process_is_never_called_stale(
    run, stranger, name, lock_file
) -> None:
    """Older code wrote the pid alone and ran the watch with no lock: neither a missing
    nor a free lock says that process has stopped, so the file is kept and nothing is said
    either way (verdict 26)."""
    if lock_file and name in daemon.LOCKS:
        (run / daemon.LOCKS[name]).touch()
    _old_style(name, stranger.pid)
    found = daemon.recorded(name)
    assert found.pid is None and found.stale is None
    assert found.unproven == stranger.pid and found.older
    assert f"from older code may be running as pid {stranger.pid}" in found.note()
    assert f"pid {stranger.pid} is running: sleep 60" in found.note()
    assert "--stop --pid" not in found.note()  # a `sleep` is never offered as a watch to stop
    assert daemon.pid_path(name).exists()
    assert daemon.stop(name).pid is None
    time.sleep(0.2)
    assert _alive(stranger)


# --------------------------------------------------------------------------- #
# The upgrade: a heartbeat started by older code, no watch.lock (verdict 26)
# --------------------------------------------------------------------------- #


@pytest.fixture
def old_heartbeat(run):
    """What the installation looks like mid-upgrade: the old `mm watch` is live, it left
    a pid-only run/watch.pid, and it holds no lock, so there is no watch.lock at all.

    A process whose command line reads as `python -m middle_manager watch --detach`
    stands in for it; it only sleeps.
    """
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "-m",
            "middle_manager",
            "watch",
            "--detach",
        ],
        start_new_session=True,
    )
    threading.Thread(target=proc.wait, daemon=True).start()
    time.sleep(0.2)
    _old_style("watch", proc.pid)
    assert not (run / "watch.lock").exists()
    yield proc
    if proc.poll() is None:
        proc.kill()


@pytest.mark.integration
def test_status_says_an_older_heartbeat_may_be_running_and_never_not_running(
    old_heartbeat, capsys
) -> None:
    pid = old_heartbeat.pid
    assert cli.main(["status"]) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("heartbeat:"))
    assert line.startswith("heartbeat: unknown")
    assert "not running" not in line.split(" — ")[0] and "removed a stale" not in line
    assert f"a heartbeat from older code may be running as pid {pid}" in line
    assert f"pid {pid} is running: " in line and "middle_manager watch --detach" in line
    assert daemon.pid_path("watch").exists() and _alive(old_heartbeat)


@pytest.mark.integration
def test_health_says_an_older_heartbeat_may_be_running(old_heartbeat, capsys) -> None:
    pid = old_heartbeat.pid
    cli.main(["health"])
    assert f"a heartbeat from older code may be running as pid {pid}" in capsys.readouterr().out
    cli.main(["health", "--json"])
    said = json.loads(capsys.readouterr().out)["heartbeat_unproven"]
    assert len(said) == 1 and f"pid {pid}" in said[0]
    assert daemon.pid_path("watch").exists() and _alive(old_heartbeat)


@pytest.mark.integration
def test_stop_signals_nothing_and_says_how_to_check(old_heartbeat, capsys) -> None:
    pid = old_heartbeat.pid
    assert cli.main(["watch", "--stop"]) == 1
    out = capsys.readouterr().out
    assert "no detached watch was running" not in out
    assert f"a heartbeat from older code may be running as pid {pid}" in out
    assert f"`mm watch --stop --pid {pid}`" in out
    time.sleep(0.2)
    assert _alive(old_heartbeat) and daemon.pid_path("watch").exists()


@pytest.mark.integration
def test_detach_follow_and_a_terminal_watch_refuse_to_start_a_second_heartbeat(
    old_heartbeat, monkeypatch, capsys
) -> None:
    pid = old_heartbeat.pid
    started: list[str] = []
    monkeypatch.setattr(daemon, "detach", lambda *a, **k: started.append("detach"))
    assert cli.main(["watch", "--detach"]) == 1
    err = capsys.readouterr().err
    assert f"watch did not start: a heartbeat from older code may be running as pid {pid}" in err
    assert cli.main(["watch", "--follow"]) == 1
    assert f"may be running as pid {pid}" in capsys.readouterr().err
    assert cli.main(["watch", "--interval", "1"]) == 1
    assert f"may be running as pid {pid}" in capsys.readouterr().err
    assert started == [] and not (daemon.run_dir() / "watch.lock").exists()
    assert _alive(old_heartbeat) and daemon.pid_path("watch").exists()


@pytest.mark.integration
def test_naming_the_checked_pid_stops_the_older_heartbeat_and_clears_the_file(
    old_heartbeat, capsys
) -> None:
    pid = old_heartbeat.pid
    assert cli.main(["watch", "--stop", "--pid", str(pid + 1)]) == 1  # not the pid named
    err = capsys.readouterr().err
    assert "does not name a live pid" in err and "nothing was signalled" in err
    assert _alive(old_heartbeat)

    assert cli.main(["watch", "--stop", "--pid", str(pid)]) == 0
    out = capsys.readouterr().out
    assert f"stopped pid {pid} (" in out and "the heartbeat from older code" in out
    old_heartbeat.wait(timeout=5)
    assert not daemon.pid_path("watch").exists()
    assert daemon.recorded("watch") == daemon.PidRecord("watch")


def test_naming_the_pid_never_signals_a_process_that_is_not_a_watch(run, stranger, capsys) -> None:
    """The caller's word is not enough (verdict 27): a manager session following the
    advice would otherwise kill whatever the file names."""
    _old_style("watch", stranger.pid)
    assert cli.main(["watch", "--stop"]) == 1
    advice = capsys.readouterr().out
    assert f"pid {stranger.pid} is running: sleep 60" in advice
    assert "--stop --pid" not in advice
    assert f"`mm watch --stop --not-the-watch {stranger.pid}`" in advice

    assert cli.main(["watch", "--stop", "--pid", str(stranger.pid)]) == 1
    err = capsys.readouterr().err
    assert f"pid {stranger.pid} is running: sleep 60; that is not a Middle Manager watch" in err
    assert f"`mm watch --stop --not-the-watch {stranger.pid}`" in err
    assert "nothing was signalled and run/watch.pid is kept" in err
    time.sleep(0.2)
    assert _alive(stranger) and daemon.pid_path("watch").exists()


@pytest.mark.integration
def test_naming_the_pid_signals_nothing_when_its_command_line_cannot_be_read(
    old_heartbeat, monkeypatch, capsys
) -> None:
    pid = old_heartbeat.pid
    monkeypatch.setattr(daemon, "command_of", lambda _pid: None)
    assert cli.main(["watch", "--stop", "--pid", str(pid)]) == 1
    err = capsys.readouterr().err
    assert f"pid {pid}'s command line could not be read" in err
    assert f"`mm watch --stop --not-the-watch {pid}`" in err
    time.sleep(0.2)
    assert _alive(old_heartbeat) and daemon.pid_path("watch").exists()


@pytest.mark.parametrize(
    ("command", "is_watch"),
    [
        ("/usr/bin/python3 -m middle_manager watch --detach", True),
        ("/opt/checkout/bin/mm watch --follow", True),
        ("mm watch", True),
        ("sleep 600", False),
        ("/usr/bin/python3 -m middle_manager status", False),
        ("vim watch", False),
        (None, False),
    ],
)
def test_what_counts_as_a_middle_manager_watch(command, is_watch) -> None:
    assert daemon.is_watch_command(command) is is_watch


@pytest.mark.integration
def test_not_the_watch_clears_the_file_and_signals_nothing(old_heartbeat, capsys) -> None:
    pid = old_heartbeat.pid
    assert cli.main(["watch", "--stop", "--not-the-watch", str(pid)]) == 0
    assert f"cleared run/watch.pid; pid {pid} was not signalled" in capsys.readouterr().out
    time.sleep(0.2)
    assert _alive(old_heartbeat) and not daemon.pid_path("watch").exists()


def test_not_the_listener_clears_an_older_listener_file_without_signalling(
    run, stranger, monkeypatch, capsys
) -> None:
    _old_style(watch.FOLLOWER, stranger.pid)
    monkeypatch.setattr(cli, "_detach_watch", lambda args, quiet=False: 0)
    args = argparse.Namespace(interval=300.0, json=False, exit_when_idle=False)
    out = io.StringIO()
    assert cli._follow_watch(args, sleep=lambda s: None, out=out, polls=1) == 1
    assert f"a listener from older code may be running as pid {stranger.pid}" in (
        capsys.readouterr().err
    )
    args.not_the_listener = stranger.pid
    assert cli._follow_watch(args, sleep=lambda s: None, out=out, polls=1) == 0
    assert _alive(stranger)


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
        assert cli.main(["watch", "--stop"]) == 1
        assert f"may be running as pid {stranger.pid}" in capsys.readouterr().out
        time.sleep(0.2)
        assert _alive(stranger)
        assert daemon.pid_path("watch").exists()  # not provably stale: kept for a person
    finally:
        os.close(fd)


def test_an_old_pid_file_naming_the_lock_holder_is_still_proven(run, stranger) -> None:
    """An upgrade where the old process held the lock (the supervisor did): it wrote its
    pid inside the lock, and that proves the pid-only file."""
    for name in ("watch", "supervisor"):
        lock = run / daemon.LOCKS[name]
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.write_text(str(stranger.pid), encoding="utf-8")
            _old_style(name, stranger.pid)
            assert daemon.recorded(name).pid == stranger.pid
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
    _wrong_start("supervisor", stranger.pid)
    assert cli.main(["supervisor", "status"]) == 1
    err = capsys.readouterr().err
    assert f"removed a stale run/supervisor.pid: pid {stranger.pid} is not the supervisor" in err
    assert _alive(stranger)
    assert not daemon.pid_path("supervisor").exists()

    _old_style("supervisor", stranger.pid)
    assert cli.main(["supervisor", "status"]) == 1
    err = capsys.readouterr().err
    assert f"a supervisor from older code may be running as pid {stranger.pid}" in err
    assert _alive(stranger) and daemon.pid_path("supervisor").exists()


@pytest.mark.integration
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
        assert f"a supervisor from older code may be running as pid {stranger.pid}" in out
        assert daemon.stop("supervisor").pid is None
        time.sleep(0.2)
        assert _alive(stranger)
    finally:
        server.stop()


@pytest.mark.integration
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
