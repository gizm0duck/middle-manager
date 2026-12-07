"""Client for the supervisor Unix socket."""

from __future__ import annotations

import os
import socket

from middle_manager.supervisor.protocol import send_request
from middle_manager.supervisor.server import default_socket_path


class SupervisorUnavailable(Exception):
    pass


#: Requests that may launch a worker. Each carries the caller's MM_MIN_FREE_GB,
#: because the disk floor is checked in the supervisor's process, where the
#: person's own environment would otherwise never reach.
_LAUNCHES = ("dispatch_task", "resume_task", "steer_task", "answer_question")


class SupervisorClient:
    def __init__(self, socket_path: str | None = None) -> None:
        self.socket_path = socket_path or default_socket_path()

    def _call(self, request: dict, timeout: float = 60.0) -> dict:
        floor = os.environ.get("MM_MIN_FREE_GB")
        if floor and request.get("cmd") in _LAUNCHES:
            from middle_manager import preflight

            try:
                preflight.parse_floor(floor, where="MM_MIN_FREE_GB")
            except preflight.FloorError as exc:
                return {"ok": False, "error": str(exc), "code": "floor"}
            request = {**request, "min_free_gb": floor}
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(self.socket_path)
        except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            raise SupervisorUnavailable(
                # `start`, not `serve`: serve blocks the terminal it runs in.
                f"no supervisor at {self.socket_path} (start it with `mm supervisor start`)"
            ) from exc
        with sock:
            response = send_request(sock, request)
        if not response.get("ok", True) and str(response.get("error") or "").startswith(
            "unknown command"
        ):
            # A supervisor started before an update does not know a newer command;
            # the fix is a restart, not the protocol error.
            from middle_manager.supervisor import version

            return {
                **response,
                "error": version.outdated_reply(request.get("cmd")),
                "code": "supervisor_outdated",
            }
        return response

    def ping(self, timeout: float = 60.0) -> dict:
        return self._call({"cmd": "ping"}, timeout=timeout)

    def dispatch_task(self, **kwargs) -> dict:
        return self._call({"cmd": "dispatch_task", **kwargs})

    def task_status(self, task_id: int) -> dict:
        return self._call({"cmd": "task_status", "task_id": task_id})

    def run_status(self, run_id: int) -> dict:
        return self._call({"cmd": "run_status", "run_id": run_id})

    def wait_actionable(self, run_id: int, timeout: float = 30.0, after_seq: int = 0) -> dict:
        return self._call(
            {
                "cmd": "wait_actionable",
                "run_id": run_id,
                "timeout": timeout,
                "after_seq": after_seq,
            },
            timeout=timeout + 10,
        )

    def resume_task(
        self,
        task_id: int,
        message: str | None = None,
        ends_at: str | None = None,
        force_unreviewed: str | None = None,
        not_the_worker: int | None = None,
    ) -> dict:
        return self._call(
            {
                "cmd": "resume_task",
                "task_id": task_id,
                "message": message,
                "ends_at": ends_at,
                "force_unreviewed": force_unreviewed,
                "not_the_worker": not_the_worker,
            }
        )

    def steer_task(
        self,
        task_id: int,
        message: str,
        delivery: str = "append",
        force_unreviewed: str | None = None,
        interrupt_reason: str | None = None,
        not_the_worker: int | None = None,
    ) -> dict:
        return self._call(
            {
                "cmd": "steer_task",
                "not_the_worker": not_the_worker,
                "task_id": task_id,
                "message": message,
                "delivery": delivery,
                "force_unreviewed": force_unreviewed,
                "interrupt_reason": interrupt_reason,
            }
        )

    def answer_question(
        self,
        task_id: int,
        answer: str,
        scope: str = "run",
        rationale: str | None = None,
        not_the_worker: int | None = None,
    ) -> dict:
        return self._call(
            {
                "cmd": "answer_question",
                "task_id": task_id,
                "answer": answer,
                "scope": scope,
                "rationale": rationale,
                "not_the_worker": not_the_worker,
            }
        )

    def stop_task(self, task_id: int, reason: str, not_the_worker: int | None = None) -> dict:
        return self._call(
            {
                "cmd": "stop_task",
                "task_id": task_id,
                "reason": reason,
                "not_the_worker": not_the_worker,
            }
        )

    def reconcile(self) -> dict:
        return self._call({"cmd": "reconcile"})

    def guard_stamps(self, timeout: float = 60.0) -> dict:
        """What each runner holds of its worker's git configuration (`mm health`)."""
        return self._call({"cmd": "guard_stamps"}, timeout=timeout)

    def shutdown(self) -> dict:
        # The supervisor drains its workers first: up to 20 s for interrupted
        # workers to exit, then 5 s after killing the ones that did not.
        return self._call({"cmd": "shutdown"}, timeout=60.0)
