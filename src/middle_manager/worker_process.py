"""Is this process a worker's? Workers never speak for the user.

The runner marks every worker process with ``MM_WORKER=1``. The commands that act
as the user (answering a card, signing a browser in to the Command Center) refuse
there. It is a guardrail, not a wall: a program running as the same system user can
read and change anything under ``MM_HOME``, whatever its environment says.
"""

from __future__ import annotations

import os

ENV = "MM_WORKER"


def refusal(what: str) -> str | None:
    """Why ``what`` is refused here, or ``None`` when this is not a worker process."""
    if os.environ.get(ENV) == "1":
        return f"{what} is for the user and the manager: a worker never acts as the user"
    return None
