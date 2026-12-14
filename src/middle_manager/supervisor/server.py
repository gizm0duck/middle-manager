"""Unix-domain-socket transport for the supervisor.

A thin request/response server around :class:`Supervisor`. Each connection is
handled in its own thread so a blocking ``wait_actionable`` never stalls other
control requests, and gets :attr:`SupervisorServer.READ_LIMIT_SECONDS` to send
its request. Startable in a background thread (tests) or blocking (CLI).

The thread that accepts connections does nothing that can wait. The once-a-minute
maintenance (due reviews, worker health, orphans, pending continuations, retiring
notes) runs on a thread of its own, one pass at a time, and the ping says how long
the present pass has run and in which step. A pass waits on the forge, a lease or
``treehouse`` at times; while it does, every command is still answered, and the
drain waits for it as for any thread that may start a worker.

One supervisor per ``MM_HOME`` is enforced with an exclusive OS lock, not with
a probe. The probe — connect to the socket, refuse if something answers — was
the only guard until issue #69, and it protects nothing during a simultaneous
start: two processes can both find no listener, both unlink the entry, both
bind, and the second one's ``unlink`` takes the first one's socket with it.
Two live supervisors then admit workers independently, and whichever stops
first deletes the other's socket and pid file. So :meth:`_bind` first takes
``flock(LOCK_EX | LOCK_NB)`` on ``<MM_HOME>/run/supervisor.lock`` and holds it
until the server stops. The loser sees ``EWOULDBLOCK`` and refuses without
having touched the socket or the pid file. A crashed owner's lock dies with
its process, so its stale files are replaceable by the next start — which is
also the only start allowed to remove them.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import signal
import socket
import tempfile
import threading
import time

from middle_manager.paths import ensure_layout, mm_home, run_dir
from middle_manager.supervisor import version
from middle_manager.supervisor.core import Supervisor, SupervisorError
from middle_manager.supervisor.protocol import encode, read_request
from middle_manager.supervisor.threads import guarded_thread, record_thread_death


class SupervisorOwned(RuntimeError):
    """Another process owns this ``MM_HOME``'s supervisor; nothing was changed."""


def owner_lock_path() -> str:
    """Where the owner lock for this ``MM_HOME`` lives — one per canonical home."""
    return str(mm_home().resolve() / "run" / "supervisor.lock")


def default_socket_path() -> str:
    # AF_UNIX paths are limited to ~104 bytes on macOS, so a deep .mm path under a
    # temp dir overflows. Derive a short, stable path from the .mm home instead.
    key = hashlib.sha1(str(mm_home().resolve()).encode()).hexdigest()[:10]
    base = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
    return os.path.join(base, f"mm-{key}.sock")


def _pid_or_none(value) -> int | None:
    return None if value is None else int(value)


class SupervisorServer:
    def __init__(self, socket_path: str | None = None, *, app: bool = False) -> None:
        """``app``: also run the Command Center (the real ``mm supervisor`` paths do;
        tests that start a supervisor leave it off so they never bind a fixed port)."""
        ensure_layout()
        #: The code this supervisor loaded, read once at start; its ping reports it.
        self.code_version = version.code_version()
        self.socket_path = socket_path or default_socket_path()
        self.supervisor = Supervisor()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: The open owner lock; held from a successful :meth:`_bind` to cleanup.
        self._lock_fd: int | None = None
        self._last_maintenance_tick = 0.0
        self._last_plan_tick = 0.0
        self._plan_thread: threading.Thread | None = None
        self._maintenance_thread: threading.Thread | None = None
        #: The maintenance pass running now, as (when it began, the step it is in);
        #: None between passes. Replaced whole, never changed in place, so the ping
        #: reads it with no lock.
        self._pass: tuple[float, str] | None = None
        self._quiet_flagged: set[int] = set()
        self._plan_flagged: set[int] = set()
        self._run_app = app
        self._app_server = None
        #: Where the Command Center answers once started, or why it could not start.
        self.app_url: str | None = None
        self.app_error: str | None = None
        #: What the one drain of this supervisor did (see :meth:`drain`), once it ran.
        self.drained: dict | None = None
        self._drain_lock = threading.Lock()
        #: A stop signal arrived: drain before the socket and the lock are let go.
        self._drain_on_exit = False

    def start_background(self) -> None:
        self._bind()
        self._thread = guarded_thread("serve-loop", self._serve_loop)
        self._thread.start()

    def serve_forever(self) -> None:
        self._bind()
        self._serve_loop()

    def _acquire_owner_lock(self) -> None:
        """Become the one supervisor for this ``MM_HOME``, or refuse having touched nothing."""
        path = owner_lock_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        from middle_manager import daemon

        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        if not daemon.take_owner_lock(fd):
            owner = self._recorded_owner_pid()
            os.close(fd)
            raise SupervisorOwned(
                f"a supervisor already owns {mm_home()}"
                + (f" (pid {owner})" if owner else "")
                + "; one supervisor per MM_HOME is supported — stop that one first"
            )
        # The lock is ours; the pid inside is advisory, for the loser's message.
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd

    @staticmethod
    def _recorded_owner_pid() -> int | None:
        try:
            with open(owner_lock_path(), encoding="utf-8") as fh:
                return int(fh.read().strip() or 0) or None
        except (OSError, ValueError):
            return None

    def _bind(self) -> None:
        self._acquire_owner_lock()
        try:
            self._bind_socket()
        except BaseException:
            self._release_owner_lock()
            raise
        if self._run_app:
            self.start_app()

    def start_app(self, port: int | None = None) -> str | None:
        """Start the Command Center on its own thread, on the configured port.

        Never fatal: a port already taken (say by ``mm app serve``) or the app
        turned off in config leaves the supervisor running without it, and
        ``app_error`` says why.
        """
        from middle_manager.config import app_off_reason, app_policy

        policy = app_policy()
        if not policy.enabled and port is None:
            self.app_error = app_off_reason()
            return None
        try:
            from middle_manager.command_center import server as app_server

            app = app_server.from_config(supervisor_up=lambda: True)
            self._app_server, _thread = app_server.start_background(app, port)
        except Exception as exc:  # noqa: BLE001 - the app must never take down dispatch
            self.app_error = str(exc)
            return None
        self.app_url = app_server.url(app.port)
        return self.app_url

    def stop_app(self) -> None:
        server, self._app_server = self._app_server, None
        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
                server.server_close()

    def _bind_socket(self) -> None:
        if os.path.exists(self.socket_path):
            # Holding the lock, an existing entry is a crashed owner's — unless a
            # supervisor from before the lock existed is still serving on it, in
            # which case refuse rather than pull its socket out from under it.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.2)
            try:
                probe.connect(self.socket_path)
            except OSError:
                os.unlink(self.socket_path)
            else:
                raise SupervisorOwned(
                    f"a supervisor is already listening at {self.socket_path}; "
                    "one supervisor per MM_HOME is supported"
                )
            finally:
                probe.close()
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.socket_path)
        self._sock.listen(16)
        self._sock.settimeout(0.5)
        # Persist the listening pid, with its start time, for `mm supervisor status`.
        from middle_manager import daemon

        daemon.write_pid_file("supervisor")

    def _release_owner_lock(self) -> None:
        fd, self._lock_fd = self._lock_fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)  # closing drops the flock

    def drain(self) -> dict:
        """Stop the supervisor's workers once, as `mm supervisor stop` does.

        A stop request, a stop signal and a crash of the serve loop can overlap;
        the first runs :meth:`Supervisor.shutdown` and every other caller waits for
        it and gets the same answer, so no turn is interrupted twice.
        """
        with self._drain_lock:
            if self.drained is None:
                self.drained = self.supervisor.shutdown()
            return self.drained

    def stop_on_signals(self) -> None:
        """Make SIGTERM, SIGINT and SIGHUP drain like `mm supervisor stop`.

        Main thread only (a Python rule for signal handlers). A detached supervisor
        used to take SIGTERM as "leave the loop": the socket and pid file went, the
        runner threads died with the process, and every worker was left running
        with no supervisor and a runner row nobody would close. Now the signal asks
        the serve loop to drain first, exactly as Ctrl-C and `mm supervisor stop`
        do. SIGHUP is what a foreground supervisor gets when its terminal closes,
        and what `kill -HUP` sends. A SIGINT or SIGHUP that was ignored when the
        supervisor started (`nohup` ignores SIGHUP) stays ignored. SIGKILL and
        SIGSTOP cannot be caught by any process: SIGKILL leaves the workers running
        and their rows open, for the next supervisor's reconcile.

        A second signal while the drain runs is said and otherwise ignored: the
        drain is bounded (an interrupt, 20 seconds, then a kill), and cutting it
        short is what would leave turns unrecorded.
        """
        handled = [signal.SIGTERM]
        for sig in (signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(sig) != signal.SIG_IGN:
                handled.append(sig)

        def again(signum, _frame) -> None:
            # os.write, not print: a handler that prints while the main thread is
            # inside a print of its own raises "reentrant call".
            said = (
                f"{signal.Signals(signum).name}: already stopping; every running turn "
                "is being recorded, and a worker that ignores its interrupt is killed\n"
            )
            with contextlib.suppress(OSError):
                os.write(2, said.encode())

        def first(signum, _frame) -> None:
            self._drain_on_exit = True
            self._stop.set()
            for sig in handled:
                signal.signal(sig, again)

        for sig in handled:
            signal.signal(sig, first)

    def _serve_loop(self) -> None:
        """Serve until stopped; a death is recorded, whichever thread runs the loop.

        `mm supervisor start` and `serve` run it on the main thread, not through
        :func:`guarded_thread`, so it records its own death before re-raising.
        A loop that dies drains its workers first: nothing else would ever record
        their turns, and a worker must never be left running with no supervisor.
        """
        try:
            self._serve()
        except Exception as exc:
            record_thread_death("serve-loop", exc)
            with contextlib.suppress(Exception):
                self.drain()
            with contextlib.suppress(Exception):
                self._cleanup()
            raise

    #: How often a maintenance pass starts, at most.
    MAINTENANCE_EVERY_SECONDS = 60.0
    #: How long an accepted connection has to send its request before it is dropped.
    READ_LIMIT_SECONDS = 30.0
    #: How long `stop` (not the drain) waits for a maintenance pass to end.
    MAINTENANCE_JOIN_SECONDS = 10.0

    def _serve(self) -> None:
        """Accept connections; nothing on this thread waits on a tool, a lease or a lock.

        The maintenance (due reviews, worker health, orphans, pending continuations,
        retiring notes) and the plan tick each run on a thread of their own; this
        loop only reads the clock, starts them, and accepts. So a pass that waits
        on the forge, a lease or `treehouse` never keeps a command from being
        answered, and a stop signal is acted on within one accept timeout.
        """
        assert self._sock is not None
        while not self._stop.is_set():
            self._tick_maintenance()
            self._tick_plans()
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            guarded_thread("request", self._handle, conn).start()
        if self._drain_on_exit:
            # Still holding the owner lock and the socket, so no second supervisor
            # can start beside the workers this one is still stopping.
            self.drain()
        self._cleanup()

    def _tick_maintenance(self) -> None:
        """Start a maintenance pass once a minute, on its own thread, one at a time.

        Called on the accept thread, so it only reads the clock and the thread: a
        pass still running is never joined or waited for, and none starts once the
        supervisor is stopping (its drain waits for the one that runs).
        """
        now = time.monotonic()
        if now - self._last_maintenance_tick < self.MAINTENANCE_EVERY_SECONDS:
            return
        running = self._maintenance_thread
        if running is not None and running.is_alive():
            return
        if self.supervisor._stopping.is_set():
            return
        self._last_maintenance_tick = now
        thread = guarded_thread("maintenance", self._maintenance_pass)
        self._maintenance_thread = thread
        # The drain waits for it, inside its own limits (Supervisor.shutdown).
        self.supervisor.maintenance_thread = thread
        thread.start()

    def _maintenance_pass(self) -> None:
        """One maintenance pass, in the order the ticks always ran, off the accept thread.

        Each step is said in the ping while it runs (`_step`). A stop between steps
        ends the pass there: what is left runs on the next supervisor's first pass.
        """
        self._pass = (time.monotonic(), "starting")
        try:
            # The clocks first: a sleep is recorded before health judges a worker's
            # silence, so a wake never makes a live worker read quiet.
            ticks = (self._tick_awake, self._tick_assessments, self._tick_health, self._tick_memory)
            for tick in ticks:
                if self._stop.is_set() or self.supervisor._stopping.is_set():
                    return
                tick()
        finally:
            self._pass = None

    def _step(self, step: str) -> None:
        """Say which step the running pass is in (a call outside a pass says nothing)."""
        current = self._pass
        if current is not None:
            self._pass = (current[0], step)

    def maintenance(self) -> dict | None:
        """The pass running now: how long it has run and its step; None between passes."""
        current = self._pass
        if current is None:
            return None
        began, step = current
        return {"step": step, "seconds": round(time.monotonic() - began, 1)}

    def _tick_awake(self) -> None:
        """Record once that the machine slept since the last pass (see awake.py).

        A step of the maintenance pass. It reads two clocks and a small file under a
        lock it waits at most half a second for; it calls nothing outside this process.
        """
        self._step("noticing whether the machine slept")
        try:
            from middle_manager import awake
            from middle_manager.state import init_db

            awake.note(init_db(), by="supervisor")
        except Exception:  # noqa: BLE001 - maintenance must never take down dispatch
            return

    def _tick_assessments(self) -> None:
        """Prepare due reviews while the supervisor is alive, without a model call.

        A step of the maintenance pass. A due review's memory sweep reads git, one
        `git cat-file` per note path and rule file.
        """
        self._step("preparing due reviews (memory sweep: git reads)")
        try:
            from middle_manager.assessments import ensure_due

            ensure_due()
        except Exception:  # noqa: BLE001 - maintenance must never take down dispatch
            return

    def _tick_health(self) -> None:
        """Poll in-flight workers; flag the ones we haven't heard from in a while.

        A step of the maintenance pass. Marking an orphan reads `ps` and compares
        the forge; a pending continuation's resume can lease a worktree and fetch.
        """
        try:
            from middle_manager import health
            from middle_manager.state import init_db

            conn = init_db()
            self._step("flagging quiet workers")
            health.flag_quiet_workers(
                conn,
                quiet_after=health.quiet_threshold(),
                already_flagged=self._quiet_flagged,
            )
            self._step("flagging missing plans")
            health.flag_missing_plans(
                conn, grace=health.plan_grace(), already_flagged=self._plan_flagged
            )
            # A worker no thread here watches (an earlier supervisor started it, or a
            # `finishing` row's recorder is gone) is noticed when it dies: its task is
            # marked needs_recovery and said, never relaunched (Supervisor.mark_orphans).
            self._step("marking orphaned workers (ps, forge check)")
            self.supervisor.mark_orphans()
            # A continuation a refusal left pending has no other trigger after a
            # restart than this tick; between restarts it is a cheap retry.
            self._step("retrying pending continuations (lease, worktree sync)")
            self.supervisor.retry_deferred_continuations()
        except Exception:  # noqa: BLE001 - maintenance must never take down dispatch
            return

    def _tick_memory(self) -> None:
        """Retire notes whose work has ended, and close to-dos tied to it (issue #153).

        A step of the maintenance pass. The heartbeat does the same, but it is not
        always running; the supervisor is whenever workers are. Saying it stays the
        heartbeat's job: ``retire_due`` leaves an event naming what closed, and the
        watch prints it once.
        """
        self._step("retiring notes whose work ended")
        try:
            from middle_manager import memory_items
            from middle_manager.state import init_db

            memory_items.retire_due(init_db())
        except Exception:  # noqa: BLE001 - maintenance must never take down dispatch
            return

    def _tick_plans(self) -> None:
        """Start the parts of approved plans whose needs are met (see plan_parts.py).

        A part starts through ``mm dispatch``'s own path, which talks to this very
        server, so the work runs on its own thread: the accept loop must keep
        serving while it waits.
        """
        now = time.monotonic()
        if now - self._last_plan_tick < 60:
            return
        if self._plan_thread is not None and self._plan_thread.is_alive():
            return
        self._last_plan_tick = now

        def work() -> None:
            # A failure here never takes down dispatch: it ends this tick's thread,
            # which records it (once per distinct error), and the next tick tries again.
            from middle_manager import plan_parts
            from middle_manager.state import init_db

            conn = init_db()
            if conn.execute("SELECT 1 FROM plans WHERE status = 'approved' LIMIT 1").fetchone():
                plan_parts.advance(conn)

        self._plan_thread = guarded_thread("plan-tick", work)
        self._plan_thread.start()

    def _handle(self, conn: socket.socket) -> None:
        # A client that connects and sends nothing holds this thread only until the
        # read limit; then the connection is dropped.
        conn.settimeout(self.READ_LIMIT_SECONDS)
        with conn, conn.makefile("r") as rf:
            try:
                request = read_request(rf)
            except TimeoutError:
                return
            except (ValueError, OSError):
                with contextlib.suppress(OSError):
                    conn.sendall(encode({"ok": False, "error": "bad request"}))
                return
            if not request:
                return
            response = self._dispatch(request)
            with contextlib.suppress(OSError):
                conn.sendall(encode(response))

    def _dispatch(self, request: dict) -> dict:
        cmd = request.get("cmd")
        sup = self.supervisor
        try:
            if cmd == "ping":
                # The code and schema it serves, so a CLI updated since this
                # supervisor started can say to restart it (supervisor/version.py).
                return {
                    "ok": True,
                    "pid": os.getpid(),
                    "code_version": self.code_version,
                    "schema_version": version.schema_version(),
                    # Where the Command Center answers, or why it does not: status
                    # prints a URL only when something listens there.
                    "app_url": self.app_url,
                    "app_error": self.app_error,
                    # The tasks whose launch is still being prepared (leasing,
                    # syncing): `mm health` names no slot of theirs for a return.
                    # A copy read without the supervisor's lock, which a turn's
                    # ending holds across a database write.
                    "launching": sup.launching(),
                    # The maintenance pass running now and its step, or None:
                    # `mm health` names one that has run past five minutes.
                    "maintenance": self.maintenance(),
                }
            if cmd == "dispatch_task":
                return {
                    "ok": True,
                    **sup.dispatch_task(
                        repo=request["repo"],
                        title=request["title"],
                        instructions=request.get("instructions", ""),
                        # No provider named: the supervisor resolves the configured
                        # one. Never defaulted here, and never to `fake`.
                        provider=request.get("provider"),
                        run_id=request.get("run_id"),
                        model=request.get("model"),
                        reasoning=request.get("reasoning"),
                        base=request.get("base"),
                        stack_on=request.get("stack_on"),
                        prior_attempt=request.get("prior_attempt"),
                        brief_path=request.get("brief_path"),
                        ends_at=request.get("ends_at") or "done",
                        time_limit=request.get("time_limit"),
                        expect_base=request.get("expect_base"),
                        starting_sha=request.get("starting_sha"),
                        accepted_preflight=request.get("accepted_preflight"),
                        preflight_reason=request.get("preflight_reason"),
                        min_free_gb=request.get("min_free_gb"),
                    ),
                }
            if cmd == "task_status":
                return {"ok": True, "task": sup.task_status(int(request["task_id"]))}
            if cmd == "run_status":
                return {"ok": True, **sup.run_status(int(request["run_id"]))}
            if cmd == "wait_actionable":
                return {
                    "ok": True,
                    **sup.wait_actionable(
                        int(request["run_id"]),
                        float(request.get("timeout", 30.0)),
                        int(request.get("after_seq", 0) or 0),
                    ),
                }
            if cmd == "resume_task":
                return {
                    "ok": True,
                    **sup.resume_task(
                        int(request["task_id"]),
                        request.get("message"),
                        ends_at=request.get("ends_at"),
                        force_unreviewed=request.get("force_unreviewed"),
                        min_free_gb=request.get("min_free_gb"),
                        not_the_worker=_pid_or_none(request.get("not_the_worker")),
                    ),
                }
            if cmd == "steer_task":
                return {
                    "ok": True,
                    **sup.steer_task(
                        int(request["task_id"]),
                        request["message"],
                        delivery=request.get("delivery") or "append",
                        force_unreviewed=request.get("force_unreviewed"),
                        interrupt_reason=request.get("interrupt_reason"),
                        min_free_gb=request.get("min_free_gb"),
                        not_the_worker=_pid_or_none(request.get("not_the_worker")),
                    ),
                }
            if cmd == "answer_question":
                return {
                    "ok": True,
                    **sup.answer_question(
                        int(request["task_id"]),
                        request["answer"],
                        scope=request.get("scope", "run"),
                        rationale=request.get("rationale"),
                        min_free_gb=request.get("min_free_gb"),
                        not_the_worker=_pid_or_none(request.get("not_the_worker")),
                    ),
                }
            if cmd == "stop_task":
                return {
                    "ok": True,
                    **sup.stop_task(
                        int(request["task_id"]),
                        reason=str(request["reason"]),
                        not_the_worker=_pid_or_none(request.get("not_the_worker")),
                    ),
                }
            if cmd == "reconcile":
                return {"ok": True, **sup.reconcile()}
            if cmd == "guard_stamps":
                return {"ok": True, "stamps": sup.guard_stamps()}
            if cmd == "shutdown":
                drained = self.drain()
                self._stop.set()
                return {"ok": True, "shutdown": True, **drained}
            return {"ok": False, "error": f"unknown command {cmd!r}"}
        except (SupervisorError, KeyError, ValueError) as exc:
            refused = {"ok": False, "error": str(exc)}
            # Which launch gate refused, so the CLI can add what only a person
            # asking needs (the disk refusal's reclaimable figure).
            if getattr(exc, "code", None):
                refused["code"] = exc.code
            return refused

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        # A pass ends at its next step once the stop is set; one inside a slow step
        # is waited for a while, so it does not run on after its supervisor.
        maintenance = self._maintenance_thread
        if maintenance is not None and maintenance.is_alive():
            maintenance.join(timeout=self.MAINTENANCE_JOIN_SECONDS)
        self._cleanup()

    def _cleanup(self) -> None:
        self.stop_app()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        # Only the owner removes the socket and pid file, and only while it still
        # holds the lock — a stop that lost the race must not delete the winner's.
        if self._lock_fd is not None:
            for path in (self.socket_path, str(run_dir() / "supervisor.pid")):
                if os.path.exists(path):
                    with contextlib.suppress(OSError):
                        os.unlink(path)
        self._release_owner_lock()
