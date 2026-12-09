"""The suite's own guards hold when it runs in parallel.

Under pytest-xdist each worker is a process of its own with its own temp folder,
and the session hooks run in every worker as well as in the run's process. These
tests pin the guards that keep workers apart: the checkout guard and the
survivor check fail the whole run from any worker, no make target selects a
`live` test, no test binds a fixed port or a socket path too long to bind, a test
signals only a process it started, and the coverage and timing tools read what
they are given.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from conftest import SOCKET_PATH_LIMIT, ceiling_roots, kill_if_still, make_git_repo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "tools"))

import coverage_check  # noqa: E402
import timing_report  # noqa: E402

from middle_manager.supervisor import procs  # noqa: E402

# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #


def test_no_make_target_selects_a_live_test() -> None:
    """A `-m` on the command line replaces pyproject's `not live`, so each one says it."""
    makefile = (ROOT / "Makefile").read_text()
    selections = re.findall(r'-m "([^"]*)"', makefile)
    assert selections
    for expression in selections:
        if "$(1)" in expression:
            continue  # run_suite's: what each caller passes is checked below
        assert "not live" in expression, expression
    for called in re.findall(r"\$\(call run_suite,([^)]*)\)", makefile):
        assert called.startswith("not live"), called
    assert re.search(r"pytest -m live\b", makefile), "test-live is the one target that runs them"
    for expression in coverage_check.SELECTIONS.values():
        assert expression.startswith("not live"), expression


# --------------------------------------------------------------------------- #
# The git ceiling of a worker
# --------------------------------------------------------------------------- #


def test_a_workers_ceiling_covers_its_own_folder_the_runs_and_the_temp_folder() -> None:
    roots = ceiling_roots(
        "/t/pytest-of-me/pytest-7/popen-gw3",
        worker=True,
        tempdir="/t",
        checkout="/work/checkout",
    )
    assert roots == ["/t/pytest-of-me/pytest-7/popen-gw3", "/t/pytest-of-me/pytest-7", "/t"]


def test_a_temp_folder_that_holds_the_checkout_is_never_a_ceiling() -> None:
    roots = ceiling_roots("/t/base", worker=False, tempdir="/t", checkout="/t/checkout")
    assert roots == ["/t/base"]


def test_this_process_has_the_ceiling_it_says(_git_ceiling_at_basetemp, tmp_path) -> None:
    ceiling = os.environ["GIT_CEILING_DIRECTORIES"].split(os.pathsep)
    assert set(_git_ceiling_at_basetemp.split(os.pathsep)) <= set(ceiling)
    assert any(str(tmp_path.resolve()).startswith(root + os.sep) for root in ceiling)


# --------------------------------------------------------------------------- #
# Ports and sockets
# --------------------------------------------------------------------------- #


def test_binding_a_fixed_port_fails_the_test() -> None:
    with socket.socket() as sock, pytest.raises(AssertionError, match="fixed port 7717"):
        sock.bind(("127.0.0.1", 7717))


def test_port_zero_binds() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        assert sock.getsockname()[1] != 0


def test_a_socket_path_too_long_to_bind_fails_by_name(tmp_path) -> None:
    long = tmp_path / ("s" * (SOCKET_PATH_LIMIT + 1))
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock,
        pytest.raises(AssertionError, match="socket path of"),
    ):
        sock.bind(str(long))


# --------------------------------------------------------------------------- #
# Signals reach only a process the test started
# --------------------------------------------------------------------------- #


def test_a_process_is_signalled_only_while_it_is_the_one_the_test_started() -> None:
    proc = subprocess.Popen(["sleep", "30"])
    try:
        started = procs.process_started(proc.pid)
        assert started
        assert not kill_if_still(proc.pid, "Thu Jan  1 00:00:00 1970")
        assert proc.poll() is None, "a pid whose start time differs was signalled"
        assert not kill_if_still(proc.pid, None)
        assert kill_if_still(proc.pid, started)
        assert proc.wait(timeout=10) == -signal.SIGKILL
    finally:
        proc.kill()
        proc.wait()


# --------------------------------------------------------------------------- #
# The checkout guard and the survivor check fail a parallel run from any worker
# --------------------------------------------------------------------------- #

_INNER_CONFTEST = """
import importlib.util

_spec = importlib.util.spec_from_file_location("mm_suite_conftest", {conftest!r})
_suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_suite)
_suite.SURVIVOR_GRACE_SECONDS = 1.0
pytest_sessionstart = _suite.pytest_sessionstart
pytest_sessionfinish = _suite.pytest_sessionfinish
"""


def _inner_run(tmp_path, tests: str) -> tuple[subprocess.CompletedProcess, Path]:
    """Run ``tests`` with two xdist workers in a checkout of their own, under the suite's hooks."""
    checkout = Path(make_git_repo(tmp_path / "checkout"))
    (checkout / "pytest.ini").write_text("[pytest]\n")
    (checkout / "conftest.py").write_text(
        _INNER_CONFTEST.format(conftest=str(ROOT / "tests" / "conftest.py"))
    )
    (checkout / "test_inner.py").write_text(textwrap.dedent(tests))
    subprocess.run(["git", "-C", str(checkout), "add", "."], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-qm", "inner"], check=True)
    src = str(ROOT / "src")
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")])),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", "2", "-q"]
        + ["--basetemp", str(tmp_path / "inner-basetemp"), "-m", "not live"],
        cwd=checkout,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    return proc, checkout


@pytest.mark.integration
def test_a_change_to_the_checkout_on_one_worker_fails_the_whole_run(tmp_path) -> None:
    proc, checkout = _inner_run(
        tmp_path,
        """
        import os
        from pathlib import Path

        def test_writes_into_the_checkout():
            assert os.environ.get("PYTEST_XDIST_WORKER")
            Path(__file__).with_name("leaked.txt").write_text("x")

        def test_a_neighbour():
            pass
        """,
    )
    out = proc.stdout + proc.stderr
    assert "2 passed" in out, out
    assert proc.returncode == 1, out
    assert "THE TEST RUN CHANGED A CHECKOUT OUTSIDE ITS TEMP FOLDERS" in out
    assert "leaked.txt" in out
    (checkout / "leaked.txt").unlink()


@pytest.mark.integration
def test_a_process_left_running_by_a_worker_fails_the_run_names_the_test_and_is_killed(
    tmp_path,
) -> None:
    pid_file = tmp_path / "left.pid"
    proc, _checkout = _inner_run(
        tmp_path,
        f"""
        import subprocess

        def test_leaves_a_sleep_behind(tmp_path):
            left = subprocess.Popen(["sleep", "60"], cwd=tmp_path, start_new_session=True)
            open({str(pid_file)!r}, "w").write(str(left.pid))

        def test_a_neighbour():
            pass
        """,
    )
    out = proc.stdout + proc.stderr
    assert "2 passed" in out, out
    assert proc.returncode == 1, out
    assert "THE TEST RUN LEFT PROCESSES RUNNING" in out
    assert "test_leaves_a_sleep_behind" in out
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and procs.process_started(pid) is not None:
        time.sleep(0.05)
    assert procs.process_started(pid) is None, "the survivor was not killed"


# --------------------------------------------------------------------------- #
# The coverage check and the timing report
# --------------------------------------------------------------------------- #


def _module(missed_lines, missed_branches, missing=()):
    return {
        "statements": 100,
        "missed_lines": missed_lines,
        "branches": 40,
        "missed_branches": missed_branches,
        "missing": list(missing),
    }


def test_the_baseline_is_the_most_any_run_missed_and_names_the_lines_that_varied() -> None:
    runs = [
        {"middle_manager/a.py": _module(3, 1, [5, 6, 9])},
        {"middle_manager/a.py": _module(2, 2, [5, 6])},
        {"middle_manager/a.py": _module(2, 1, [5, 6])},
    ]
    modules, varies = coverage_check.make_baseline(runs)
    assert modules["middle_manager/a.py"]["missed_lines"] == 3
    assert modules["middle_manager/a.py"]["missed_branches"] == 2
    assert varies == {"middle_manager/a.py": [9]}


def test_a_module_that_misses_more_fails_and_one_that_misses_less_is_noted() -> None:
    baseline = {"middle_manager/a.py": _module(3, 1), "middle_manager/b.py": _module(4, 4)}
    current = {
        "middle_manager/a.py": _module(3, 2),
        "middle_manager/b.py": _module(1, 4),
        "middle_manager/c.py": _module(0, 0),
    }
    failures, notes = coverage_check.compare(baseline, current)
    assert failures == ["middle_manager/a.py: 2 branches missed, baseline 1"]
    assert any("b.py: 1 lines missed, baseline 4 (better)" in n for n in notes)
    assert any("c.py: new" in n for n in notes)


def test_only_the_checkouts_own_files_are_measured_modules() -> None:
    assert coverage_check.module_name("src/middle_manager/supervisor/core.py") == (
        "middle_manager/supervisor/core.py"
    )
    # A copy of the package a test installed elsewhere is not the code under test.
    assert coverage_check.module_name("/tmp/t/install/src/middle_manager/cli.py") is None


def test_the_count_of_collected_tests_is_read_with_or_without_a_deselection() -> None:
    assert (
        coverage_check.count_from("...\n2767/2770 tests collected (3 deselected) in 3s\n") == 2767
    )
    assert coverage_check.count_from("12 tests collected in 0.1s\n") == 12
    with pytest.raises(SystemExit):
        coverage_check.count_from("error\n")


def test_the_timing_report_totals_each_file(tmp_path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.test_a" name="test_one" time="2.5"/>'
        '<testcase classname="tests.test_a" name="test_two" time="0.5"/>'
        '<testcase classname="tests.test_b.TestCase" name="test_three" time="0.05"/>'
        "</testsuite></testsuites>"
    )
    text = timing_report.report(timing_report.read([junit]), wall=9)
    assert "wall time: 9 s" in text
    assert "tests: 3, summed test time: 3.0 s" in text
    rows = [line.split() for line in text.splitlines() if line.startswith("tests/")]
    assert rows[0][:3] == ["tests/test_a.py", "2", "3.0"]
    assert rows[1][:3] == ["tests/test_b.py", "1", "0.1"]
