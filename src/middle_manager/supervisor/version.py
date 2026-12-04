"""Which code and schema a running supervisor serves, compared with this ``mm``'s.

Updating Middle Manager changes the code on disk, not the supervisor already
running: until it is restarted, a new CLI talks to old code. On 2026-12-04 an
end-to-end upgrade test found that in this state `mm health` called two healthy
workers unprovable and advised killing them, `mm task close` failed with
``unknown command 'stop_task'``, and nothing said to restart the supervisor.

So the supervisor reports, in its ping, the code it loaded (a hash of the
package's source files, read when it started) and the schema version it was
built for. The status surfaces compare both with this process's and, when they
differ, say first that the supervisor must be restarted. A supervisor too old to
report either counts as older.
"""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path

#: What every surface says first while the supervisor runs other code than the CLI.
RESTART = (
    "the supervisor is running older code; restart it: "
    "`mm supervisor stop`, then `mm supervisor start`"
)

#: How long a status surface waits for the ping before saying nothing about versions.
PING_TIMEOUT_SECONDS = 2.0


@functools.cache
def code_version() -> str:
    """A short hash of this package's Python source, as it is on disk now.

    A content hash, not a release number or a git commit: an installation may run
    from an archive with no git, and every commit changes the code whether or
    not it bumps a version. Computed once per process (about 5 ms), so a
    supervisor keeps the hash of the code it started with.
    """
    root = Path(__file__).resolve().parent.parent
    digest = hashlib.sha1()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def schema_version() -> int:
    from middle_manager.state.db import SCHEMA_VERSION

    return SCHEMA_VERSION


def mismatch(ping: dict) -> str | None:
    """The restart sentence when ``ping`` came from other code than this process's, else None."""
    code, schema = ping.get("code_version"), ping.get("schema_version")
    if code == code_version() and schema == schema_version():
        return None
    if code is None or schema is None:
        return f"{RESTART} (it is too old to report its version)"
    sentence = RESTART
    if int(schema) > schema_version():
        sentence = RESTART.replace("older code", "newer code than this `mm`")
    return (
        f"{sentence} (it runs code {code}, schema {schema}; this `mm` is code "
        f"{code_version()}, schema {schema_version()})"
    )


def running_mismatch(timeout: float = PING_TIMEOUT_SECONDS) -> str | None:
    """The restart sentence when the running supervisor serves other code; None otherwise.

    None as well when no supervisor answers: this check never fails a command.
    """
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    try:
        ping = SupervisorClient().ping(timeout=timeout)
    except (SupervisorUnavailable, OSError, ValueError):
        return None
    if not ping or not ping.get("ok", True):
        return None
    return mismatch(ping)


#: What every status surface says first while no supervisor runs for this home.
#: Nothing launches, resumes or records a turn until one does, so it comes before
#: anything else they say.
NOT_RUNNING = "supervisor: not running — start it with `mm supervisor start`"


def supervisor_down(timeout: float = PING_TIMEOUT_SECONDS) -> str | None:
    """The first-line sentence when no supervisor answers for this home; None when one does."""
    return supervisor_line(timeout, only_down=True)


def supervisor_line(
    timeout: float = PING_TIMEOUT_SECONDS, *, only_down: bool = False
) -> str | None:
    """What a status surface says first about the supervisor, from one ping.

    Not running (nothing listens on this home's socket), not answering (it holds the
    socket but did not reply in ``timeout`` seconds), running other code than this
    `mm` (the restart sentence), or None when it is up and current. Never raises.
    """
    ping, down = probe(timeout)
    if down or only_down or ping is None:
        return down
    return mismatch(ping)


def probe(timeout: float = PING_TIMEOUT_SECONDS) -> tuple[dict | None, str | None]:
    """One ping: the supervisor's answer, or None and the sentence that says why not."""
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    try:
        ping = SupervisorClient().ping(timeout=timeout)
    except SupervisorUnavailable:
        return None, NOT_RUNNING
    except (OSError, ValueError):
        return None, (
            f"supervisor: did not answer within {timeout:g}s — it may be busy or hung; "
            "`mm supervisor status` checks it again"
        )
    if not ping or not ping.get("ok", True):
        return None, None
    return ping, None


def outdated_reply(cmd: object) -> str:
    """The error for a command an older supervisor does not know."""
    return f"{RESTART} (it does not know `{cmd}`)"
