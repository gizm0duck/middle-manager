"""A CLI updated since the supervisor started says first to restart it, and never to kill.

Between updating the code and restarting the supervisor, the new CLI talks to the
old supervisor. On 2026-12-04 an end-to-end upgrade test found that in this state
`mm health` called two healthy workers unprovable and advised killing them, `mm
task close` failed with ``unknown command 'stop_task'``, and nothing said to restart.
An older supervisor is simulated here by a socket that answers as one did: a ping
with no version, or with an older one, and ``unknown command`` for the rest.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import threading
import time

import pytest

from middle_manager import cli
from middle_manager.setup import doctor
from middle_manager.state import init_db, store
from middle_manager.state.db import SCHEMA_VERSION
from middle_manager.supervisor import version
from middle_manager.supervisor.client import SupervisorClient
from middle_manager.supervisor.server import SupervisorServer, default_socket_path

RESTART = "the supervisor is running older code; restart it"

TOO_OLD = {"ok": True, "pid": 4242}
OLDER = {"ok": True, "pid": 4242, "code_version": "0123456789ab", "schema_version": 32}


class OldSupervisor:
    """Answers on this home's socket as a supervisor from older code would."""

    def __init__(self, ping: dict) -> None:
        self.ping = ping
        self.path = default_socket_path()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        self.sock.bind(self.path)
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self.stopped.is_set():
            try:
                conn, _ = self.sock.accept()
            except (TimeoutError, OSError):
                continue
            with conn, conn.makefile("r") as rf:
                request = json.loads(rf.readline() or "{}")
                cmd = request.get("cmd")
                reply = (
                    self.ping
                    if cmd == "ping"
                    else {
                        "ok": False,
                        "error": f"unknown command {cmd!r}",
                    }
                )
                conn.sendall((json.dumps(reply) + "\n").encode())

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=2)
        self.sock.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)


@pytest.fixture
def old_supervisor(mm_home):
    made: list[OldSupervisor] = []

    def start(ping: dict) -> OldSupervisor:
        made.append(OldSupervisor(ping))
        return made[-1]

    yield start
    for fake in made:
        fake.close()


@pytest.fixture
def unproven_worker(mm_home):
    """A live worker the old supervisor runs: its row, written by old code, has no start time."""
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()
    time.sleep(0.1)
    conn = init_db()
    run_id = store.create_run(conn, "objective")
    task_id = store.add_task(conn, run_id=run_id, title="healthy")
    store.set_task_status(conn, task_id, "in_progress")
    store.register_runner(conn, runner_id="old-runner", task_id=task_id, provider="fake")
    store.update_runner(conn, "old-runner", pid=proc.pid, status="running")
    yield task_id, proc
    proc.kill()


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


@pytest.mark.integration
def test_the_ping_reports_the_code_and_schema_the_supervisor_serves(mm_home, capsys) -> None:
    server = SupervisorServer()
    server.start_background()
    try:
        ping = SupervisorClient().ping()
        assert ping["code_version"] == version.code_version()
        assert ping["schema_version"] == SCHEMA_VERSION
        assert version.running_mismatch() is None
        assert cli.main(["supervisor", "status"]) == 0
        out = capsys.readouterr().out
        assert _first_line(out).startswith("supervisor up") and RESTART not in out
        assert f"code {version.code_version()}, schema {SCHEMA_VERSION}" in out
        assert cli.main(["status"]) == 0
        assert _first_line(capsys.readouterr().out).startswith("mm home:")
    finally:
        server.stop()


@pytest.mark.integration
@pytest.mark.parametrize("ping", [TOO_OLD, OLDER], ids=["no-version", "older-version"])
def test_every_status_surface_says_first_to_restart_an_older_supervisor(
    old_supervisor, ping, capsys
) -> None:
    old_supervisor(ping)
    for argv in (["supervisor", "status"], ["status"], ["health"], ["doctor"]):
        cli.main(argv)
        out = capsys.readouterr().out
        assert _first_line(out).startswith(RESTART), (argv, out)
        assert "`mm supervisor stop`, then `mm supervisor start`" in _first_line(out)
    expected = "too old to report its version" if ping is TOO_OLD else "schema 32"
    assert expected in version.running_mismatch()
    assert version.running_mismatch() == doctor.collect()["supervisor_outdated"]


def test_health_gives_no_kill_advice_while_the_supervisor_runs_older_code(
    old_supervisor, unproven_worker, capsys
) -> None:
    task_id, proc = unproven_worker
    # Without an older supervisor, a live pid nobody can prove gets the usual advice.
    cli.main(["health"])
    plain = capsys.readouterr().out
    assert "if it is the worker, kill it" in plain

    old_supervisor(TOO_OLD)
    cli.main(["health"])
    out = capsys.readouterr().out
    assert _first_line(out).startswith(RESTART)
    assert f"task {task_id}: pid {proc.pid}" in out
    assert "kill it" not in out.replace("do not kill it", "")
    assert "restart the supervisor first" in out
    cli.main(["health", "--json"])
    assert RESTART in json.loads(capsys.readouterr().out)["supervisor_outdated"]
    assert proc.poll() is None


def test_a_command_the_older_supervisor_does_not_know_gets_the_restart_sentence(
    old_supervisor, unproven_worker, capsys
) -> None:
    task_id, proc = unproven_worker
    old_supervisor(TOO_OLD)
    assert cli.main(["task", "close", str(task_id), "--reason", "superseded"]) != 0
    err = capsys.readouterr().err
    assert RESTART in err and "does not know `stop_task`" in err
    assert "unknown command" not in err

    reply = SupervisorClient().reconcile()
    assert reply["ok"] is False and reply["code"] == "supervisor_outdated"
    assert reply["error"].startswith(RESTART)
    assert proc.poll() is None


def test_a_supervisor_with_a_newer_schema_is_named_newer(mm_home) -> None:
    newer = {"code_version": "fedcba987654", "schema_version": SCHEMA_VERSION + 1}
    said = version.mismatch(newer)
    assert said.startswith("the supervisor is running newer code than this `mm`; restart it")
    assert (
        version.mismatch({"code_version": version.code_version(), "schema_version": SCHEMA_VERSION})
        is None
    )
