"""Is this process a worker's? Then it runs only the worker's own commands.

The runner marks every worker process with ``MM_WORKER=1`` and the task it serves
with ``MM_TASK_ID``. Under ``MM_WORKER``, ``mm`` runs only the commands the worker
protocol tells a worker to run (:data:`WORKER_COMMANDS`: its progress notes, its
reflection and its final report), and only for its own task. Everything else (approving
a review, delivering, merging, changing config or a task's status, answering the user's
cards) is refused at dispatch, before the command's parser runs. ``mm hook`` exits 0
and does nothing, so a worktree that carries this repository's harness hooks neither
fails every turn nor loads the manager's context into a worker.

It is a guardrail, not a wall: a program running as the same system user can read and
change anything under ``MM_HOME``, whatever its environment says. A worker's
environment keeps the user's credentials (a fetch may need them); what it lacks is a
forge CLI, its command rules tell it not to push, and its git refuses a push
(``worker_push``): mm pushes its lease branch, and the end of every turn reports a
push that went around that refusal.
"""

from __future__ import annotations

import os

ENV = "MM_WORKER"
#: The task a worker process serves; its progress, reflection and report name this id.
TASK_ENV = "MM_TASK_ID"

#: Every ``mm`` command worker-facing text tells a worker to run: the protocol
#: preamble (``memory.worker_context``), the command rules and the environment block.
#: ``tests/test_worker_commands.py`` fails when that text names one not listed here.
WORKER_COMMANDS = frozenset({"progress", "reflect", "report"})

#: Commands a worker process ignores rather than refuses: harness hooks fire on every
#: turn of a worker whose worktree carries them, and a status line may run ``mm context
#: record``; they must neither fail nor act.
SILENT_COMMANDS = frozenset({"hook", "context"})


def is_worker() -> bool:
    return os.environ.get(ENV) == "1"


def refusal(what: str) -> str | None:
    """Why ``what`` is refused here, or ``None`` when this is not a worker process."""
    if is_worker():
        return f"{what} is for the user and the manager: a worker never acts as the user"
    return None


def command_refusal(argv: list[str]) -> str | None:
    """Why a worker may not run ``mm <argv>``, or ``None`` when it may.

    ``mm --help`` is allowed, and so is help on a worker command. A command outside
    :data:`WORKER_COMMANDS` is refused by name, before its parser runs, help flag or
    not: a ``-h`` anywhere else in the line (``mm todo add -- -h``) is an argument,
    not a request for help.
    """
    if not is_worker() or not argv or argv in (["-h"], ["--help"]):
        return None
    command = argv[0]
    if command in WORKER_COMMANDS or command in SILENT_COMMANDS:
        return None
    return _not_a_worker_command(f"mm {command}")


def entry_point_refusal(name: str) -> str | None:
    """Why a worker may not run the ``python -m`` entry point ``name``, or ``None``.

    For entry points with a ``main`` of their own (the provider probes), which never
    pass through ``mm``'s dispatch check.
    """
    return _not_a_worker_command(name) if is_worker() else None


def _not_a_worker_command(name: str) -> str:
    allowed = ", ".join(f"`mm {command}`" for command in sorted(WORKER_COMMANDS))
    return (
        f"`{name}` is not a worker command: a worker runs only {allowed} for its "
        "own task. If the work needs it, say so in your report for the manager."
    )


def task_refusal(task_id: object) -> str | None:
    """Why a worker may not write for ``task_id``, or ``None`` when it is its own task.

    A worker process that names no task (``MM_TASK_ID`` missing or empty) may write for
    none: an unset binding must not read as "any task".
    """
    if not is_worker() or task_id is None:
        return None
    bound = os.environ.get(TASK_ENV, "").strip()
    if not bound:
        return (
            f"this worker process names no task ({TASK_ENV} is unset), so it may not "
            f"report on task {task_id}"
        )
    if str(task_id) == bound:
        return None
    return (
        f"this worker serves task {bound}, not task {task_id}: a worker reports only on "
        "its own task"
    )
