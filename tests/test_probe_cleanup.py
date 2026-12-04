"""The provider probe's cleanup kills only the processes its own run started.

The `sigint_tool` scenario asks a provider to run `sleep 20`, interrupts it, and
then kills any `sleep 20` that survived. It found them by command line alone, so it
killed every `sleep 20` on the machine, whoever started it. Here a provider is
stood in for by a shell that leaves a `sleep 20` behind, beside one the test
started earlier and one started outside the run while it ran.
"""

from __future__ import annotations

import subprocess
import threading
import time

from middle_manager.probes import scenarios
from middle_manager.probes.process import run_streaming


def _sleep_20(**kwargs) -> subprocess.Popen:
    proc = subprocess.Popen(["sleep", "20"], **kwargs)
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it when it dies
    return proc


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid not in scenarios._pgrep("sleep 20"):
            return True
        time.sleep(0.05)
    return False


def test_an_unrelated_sleep_survives_the_scenario_cleanup(tmp_path) -> None:
    earlier = _sleep_20()  # started before the run, as a person's own would be
    unrelated = []
    try:
        time.sleep(0.1)
        before = set(scenarios._pgrep("sleep 20"))
        assert earlier.pid in before
        # The "provider": leaves an orphaned `sleep 20` in its session and exits.
        run = run_streaming(
            ["sh", "-c", "sleep 20 >/dev/null 2>&1 & echo started"],
            cwd=str(tmp_path),
            timeout_s=10,
        )
        assert run.pid is not None and run.lines == ["started"]
        # One started outside the run while it ran, in a session of its own.
        unrelated.append(_sleep_20(start_new_session=True))
        time.sleep(0.2)
        left = [p for p in scenarios._pgrep("sleep 20") if p not in before]
        orphan = [p for p in left if scenarios._session_of(p) == run.pid]
        assert len(orphan) == 1

        ours, unproven = scenarios.reap_tool_children(run, "sleep 20", before)

        assert ours == orphan
        assert unrelated[0].pid in unproven
        assert _wait_gone(orphan[0])
        time.sleep(0.2)
        assert earlier.poll() is None, "a sleep started before the run was killed"
        assert unrelated[0].poll() is None, "a sleep outside the run's session was killed"
    finally:
        for proc in (earlier, *unrelated):
            proc.kill()
