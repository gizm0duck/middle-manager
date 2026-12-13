"""The provider probe's cleanup kills only the processes its own run started.

The `sigint_tool` scenario asks a provider to run `sleep 20`, interrupts it, and
then kills any `sleep 20` that survived. It found them by command line alone, so it
killed every `sleep 20` on the machine, whoever started it. Here a provider is
stood in for by a shell that leaves a `sleep 20` behind, beside one the test
started earlier and one started outside the run while it ran.

The sleeps carry a duration of this run's own (20 seconds and a fraction made from
the test process's pid), so a `sleep 20` another test or worker starts meanwhile
is neither counted nor killed here.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time

from middle_manager.probes import scenarios
from middle_manager.probes.process import run_streaming

_SECONDS = f"20.{os.getpid():07d}"
_SLEEP = f"sleep {_SECONDS}"


def _sleep_20(**kwargs) -> subprocess.Popen:
    proc = subprocess.Popen(["sleep", _SECONDS], **kwargs)
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it when it dies
    return proc


def _wait_until(found, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found():
            return True
        time.sleep(0.05)
    return False


def _wait_gone(pid: int) -> bool:
    return _wait_until(lambda: pid not in scenarios._pgrep(_SLEEP))


def test_an_unrelated_sleep_survives_the_scenario_cleanup(tmp_path) -> None:
    earlier = _sleep_20()  # started before the run, as a person's own would be
    unrelated = []
    left: list[int] = []
    try:
        assert _wait_until(lambda: earlier.pid in scenarios._pgrep(_SLEEP))
        before = set(scenarios._pgrep(_SLEEP))
        # The "provider": leaves an orphaned `sleep 20` in its session and exits.
        run = run_streaming(
            ["sh", "-c", f"{_SLEEP} >/dev/null 2>&1 & echo started"],
            cwd=str(tmp_path),
            timeout_s=10,
        )
        assert run.pid is not None and run.lines == ["started"]
        # One started outside the run while it ran, in a session of its own.
        unrelated.append(_sleep_20(start_new_session=True))

        def both_started() -> bool:
            left[:] = [p for p in scenarios._pgrep(_SLEEP) if p not in before]
            return unrelated[0].pid in left and any(
                scenarios._session_of(p) == run.pid for p in left
            )

        assert _wait_until(both_started)
        orphan = [p for p in left if scenarios._session_of(p) == run.pid]
        assert len(orphan) == 1

        ours, unproven = scenarios.reap_tool_children(run, _SLEEP, before)

        assert ours == orphan
        assert unrelated[0].pid in unproven
        assert _wait_gone(orphan[0])
        time.sleep(0.2)  # not a wait: time for a wrong kill to land before it is ruled out
        assert earlier.poll() is None, "a sleep started before the run was killed"
        assert unrelated[0].poll() is None, "a sleep outside the run's session was killed"
    finally:
        for proc in (earlier, *unrelated):
            proc.kill()
        for pid in left:  # the orphan, if the test failed before the cleanup killed it
            with contextlib.suppress(ProcessLookupError):
                if scenarios._session_of(pid) == run.pid:
                    os.kill(pid, signal.SIGKILL)
