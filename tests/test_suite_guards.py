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

from conftest import (
    SOCKET_PATH_LIMIT,
    ceiling_roots,
    kill_if_still,
    make_git_repo,
    restore_default_sigint,
)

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


def _module(missed_lines, missed_branches, missing=(), missing_branches=()):
    return {
        "statements": 100,
        "missed_lines": missed_lines,
        "branches": 40,
        "missed_branches": missed_branches,
        "missing": list(missing),
        "missing_branches": [tuple(b) for b in missing_branches],
    }


def test_the_baseline_is_what_any_run_missed_and_names_what_varied() -> None:
    runs = [
        {"middle_manager/a.py": _module(3, 1, [5, 6, 9], [(5, 6)])},
        {"middle_manager/a.py": _module(3, 1, [5, 6, 12], [(7, 8)])},
        {"middle_manager/a.py": _module(2, 1, [5, 6], [(5, 6)])},
    ]
    modules, varies, varies_branches = coverage_check.make_baseline(runs)
    # The union: lines 5, 6, 9 and 12, branches 5->6 and 7->8; no single run missed as much.
    assert modules["middle_manager/a.py"]["missed_lines"] == 4
    assert modules["middle_manager/a.py"]["missed_branches"] == 2
    assert varies == {"middle_manager/a.py": [9, 12]}
    assert varies_branches == {"middle_manager/a.py": [[5, 6], [7, 8]]}


def test_a_baseline_from_runs_that_agree_names_nothing() -> None:
    same = _module(2, 1, [5, 6], [(5, 6)])
    modules, varies, varies_branches = coverage_check.make_baseline(
        [{"middle_manager/a.py": same}, {"middle_manager/a.py": same}]
    )
    assert modules["middle_manager/a.py"]["missed_lines"] == 2
    assert varies == {} and varies_branches == {}


def test_the_fast_baseline_is_not_written_while_its_runs_disagree(tmp_path, monkeypatch) -> None:
    import json

    reports = []
    for i, (lines, arcs) in enumerate([([5], []), ([5], [[7, 8]])]):
        report = tmp_path / f"r{i}.json"
        entry = {
            "summary": {
                "num_statements": 10,
                "missing_lines": len(lines),
                "num_branches": 4,
                "missing_branches": len(arcs),
            },
            "missing_lines": lines,
            "missing_branches": arcs,
        }
        report.write_text(json.dumps({"files": {"src/middle_manager/a.py": entry}}))
        reports.append(report)
    baseline = tmp_path / "coverage-baseline.json"
    monkeypatch.setattr(coverage_check, "BASELINE", baseline)
    monkeypatch.setattr(coverage_check, "collected", lambda suite: 7)

    assert coverage_check.write_baseline("fast", reports) == 1
    assert not baseline.exists()
    assert coverage_check.write_baseline("full", reports) == 0
    written = json.loads(baseline.read_text())["suites"]["full"]
    assert written["modules"]["middle_manager/a.py"]["missed_branches"] == 1
    assert written["varies_branches"] == {"middle_manager/a.py": [[7, 8]]}
    assert written["runs"] == 2 and written["collected"] == 7


def test_the_baseline_names_the_lines_and_branches_missed_and_the_source_measured(
    tmp_path, monkeypatch
) -> None:
    import json

    source = tmp_path / "src" / "middle_manager" / "a.py"
    source.parent.mkdir(parents=True)
    source.write_text("x = 1\n")
    report = tmp_path / "r.json"
    entry = {
        "summary": {
            "num_statements": 10,
            "missing_lines": 4,
            "num_branches": 4,
            "missing_branches": 2,
        },
        "missing_lines": [9, 5, 6, 7],
        "missing_branches": [[7, -1], [5, 6]],
    }
    report.write_text(json.dumps({"files": {"src/middle_manager/a.py": entry}}))
    monkeypatch.setattr(coverage_check, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_check, "BASELINE", tmp_path / "coverage-baseline.json")
    monkeypatch.setattr(coverage_check, "collected", lambda suite: 7)

    assert coverage_check.write_baseline("full", [report]) == 0
    written = json.loads((tmp_path / "coverage-baseline.json").read_text())
    module = written["suites"]["full"]["modules"]["middle_manager/a.py"]
    assert module["missed_line_numbers"] == "5-7, 9"
    assert module["missed_branch_arcs"] == "5->6, 7->-1"
    # The id `git hash-object` gives the file, so `git log --find-object` finds it.
    blob = subprocess.run(
        ["git", "hash-object", str(source)], capture_output=True, text=True, check=True
    )
    assert module["source"] == blob.stdout.strip()
    assert coverage_check.read_lines(module["missed_line_numbers"]) == {5, 6, 7, 9}
    assert coverage_check.read_arcs(module["missed_branch_arcs"]) == {(5, 6), (7, -1)}


def _recorded(missing, arcs, source=None):
    entry = _module(len(missing), len(arcs))
    del entry["missing"], entry["missing_branches"]
    entry["missed_line_numbers"] = ", ".join(coverage_check.line_ranges(missing))
    entry["missed_branch_arcs"] = ", ".join(coverage_check.arcs_text(arcs))
    if source is not None:
        entry["source"] = source
    return entry


def test_a_module_that_shifted_is_named_with_its_new_and_missing_lines_and_the_source_change(
    tmp_path, monkeypatch
) -> None:
    source = tmp_path / "src" / "middle_manager" / "runner.py"
    source.parent.mkdir(parents=True)
    source.write_text("measured = True\n")
    monkeypatch.setattr(coverage_check, "ROOT", tmp_path)
    measured = coverage_check.source_id("middle_manager/runner.py")
    baseline = {"middle_manager/runner.py": _recorded([10, 11, 40], [(10, 12), (40, -1)], measured)}
    current = {
        "middle_manager/runner.py": _module(3, 3, [10, 12, 13], [(10, 12), (12, 14), (41, -1)])
    }

    failures, _notes = coverage_check.compare(baseline, current)
    (failure,) = failures
    head, *details = failure.splitlines()
    assert head == "middle_manager/runner.py: 3 branches missed, baseline 2"
    assert details == [
        "    lines newly missed: 12-13; no longer missed: 11, 40",
        "    branches newly missed: 12->14, 41->-1; no longer missed: 40->-1",
    ]

    # The same run against a source that has changed since: the numbers may only have moved.
    source.write_text("measured = False  # edited since\n")
    (failure,) = coverage_check.compare(baseline, current)[0]
    warning = failure.splitlines()[-1]
    assert warning.startswith("    warning: middle_manager/runner.py has changed since")
    assert f"source {measured[:12]}, now " in warning
    assert "may only have moved" in warning


def test_a_baseline_that_names_no_lines_is_still_compared_by_its_counts(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(coverage_check, "ROOT", tmp_path)
    counts_only = {"statements": 100, "missed_lines": 3, "branches": 40, "missed_branches": 1}
    baseline = {"middle_manager/a.py": counts_only}
    failures, _notes = coverage_check.compare(
        baseline, {"middle_manager/a.py": _module(4, 1, [1, 2, 3, 4])}
    )
    (failure,) = failures
    assert failure.splitlines() == [
        "middle_manager/a.py: 4 lines missed, baseline 3",
        "    the baseline names no lines for this module (it was written before it recorded"
        " them), so only the counts compare",
    ]


def test_a_run_with_a_failed_test_compares_no_coverage(tmp_path, monkeypatch, capsys) -> None:
    import json

    baseline = tmp_path / "coverage-baseline.json"
    baseline.write_text(
        json.dumps(_baseline(full=_suite(7, **{"middle_manager/a.py": _recorded([5], [])})))
    )
    report = tmp_path / "r.json"
    entry = {
        "summary": {
            "num_statements": 10,
            "missing_lines": 3,
            "num_branches": 4,
            "missing_branches": 1,
        },
        "missing_lines": [5, 6, 7],
        "missing_branches": [[5, 6]],
    }
    report.write_text(json.dumps({"files": {"src/middle_manager/a.py": entry}}))
    monkeypatch.setattr(coverage_check, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_check, "BASELINE", baseline)
    monkeypatch.setattr(coverage_check, "collected", lambda suite: 7)
    monkeypatch.setattr(coverage_check, "run_ratchet", lambda base: ([], []))

    # All tests passed: the module that misses more is a coverage failure.
    assert coverage_check.check("full", report, "main") == 1
    out = capsys.readouterr().out
    assert "FAILED middle_manager/a.py: 3 lines missed, baseline 1; 1 branches" in out
    assert out.splitlines()[-1] == "coverage check (full): failed"

    # A test failed: the same run is not compared, and nothing is called a coverage failure.
    assert coverage_check.check("full", tmp_path / "never-written.json", "main", 2) == 1
    out = capsys.readouterr().out
    assert "FAILED" not in out
    assert out.splitlines() == [
        "coverage check (full): not meaningful for this run, a test failed (exit status 2)."
        " A failed test cuts turns short and moves branches, so no coverage was compared:"
        " fix the failing test and run it again."
    ]

    # What does not depend on the run is still checked: fewer tests collected fails.
    monkeypatch.setattr(coverage_check, "collected", lambda suite: 6)
    assert coverage_check.check("full", report, "main", 2) == 1
    out = capsys.readouterr().out
    assert "FAILED 6 tests collected, baseline 7" in out
    assert "a.py" not in out


def test_a_module_that_misses_more_fails_and_one_that_misses_less_is_noted() -> None:
    baseline = {"middle_manager/a.py": _module(3, 1), "middle_manager/b.py": _module(4, 4)}
    current = {
        "middle_manager/a.py": _module(3, 2),
        "middle_manager/b.py": _module(1, 4),
        "middle_manager/c.py": _module(0, 0),
    }
    failures, notes = coverage_check.compare(baseline, current)
    assert [f.splitlines()[0] for f in failures] == [
        "middle_manager/a.py: 2 branches missed, baseline 1"
    ]
    assert any("b.py: 1 lines missed, baseline 4 (better)" in n for n in notes)
    assert any("c.py: new" in n for n in notes)


def test_in_the_fast_suite_a_new_module_misses_nothing_and_a_dropped_one_is_named() -> None:
    baseline = {"middle_manager/a.py": _module(3, 1), "middle_manager/gone.py": _module(0, 0)}
    current = {
        "middle_manager/a.py": _module(3, 1),
        "middle_manager/new.py": _module(1, 0),
        "middle_manager/whole.py": _module(0, 0),
    }
    failures, notes = coverage_check.compare(baseline, current, new_must_miss_nothing=True)
    assert len(failures) == 1 and failures[0].startswith("middle_manager/new.py: new, 1 lines")
    assert any(n.startswith("middle_manager/whole.py: new") for n in notes)
    assert any(n.startswith("middle_manager/gone.py: dropped out of the report") for n in notes)
    # The full suite only notes a new module.
    failures, _notes = coverage_check.compare(baseline, current)
    assert failures == []


def _suite(collected, **modules):
    return {"collected": collected, "modules": modules}


def _baseline(**suites):
    return {"suites": suites}


def test_the_ratchet_fails_a_baseline_lowered_against_the_merge_base() -> None:
    old = _baseline(
        full=_suite(
            10, **{"middle_manager/a.py": _module(3, 1), "middle_manager/b.py": _module(2, 2)}
        ),
        fast=_suite(8, **{"middle_manager/a.py": _module(5, 2)}),
    )
    new = _baseline(
        full=_suite(9, **{"middle_manager/a.py": _module(4, 1)}),
        fast=_suite(
            8, **{"middle_manager/a.py": _module(5, 3), "middle_manager/c.py": _module(1, 0)}
        ),
    )
    failures, _notes = coverage_check.ratchet(old, new, set())
    assert sorted(failures) == [
        "fast middle_manager/a.py: 3 branches missed, merge base 2",
        "fast middle_manager/c.py: new with 1 lines and 0 branches missed",
        "full collected 9, merge base 10",
        "full middle_manager/a.py: 4 lines missed, merge base 3",
        "full middle_manager/b.py: no longer in the baseline",
    ]


def test_the_ratchet_passes_an_unchanged_or_better_baseline_and_a_new_full_module() -> None:
    old = _baseline(full=_suite(10, **{"middle_manager/a.py": _module(3, 1)}))
    new = _baseline(
        full=_suite(
            12, **{"middle_manager/a.py": _module(1, 1), "middle_manager/n.py": _module(4, 4)}
        )
    )
    assert coverage_check.ratchet(old, new, set()) == ([], [])
    assert coverage_check.ratchet(None, new, set())[0] == []
    assert coverage_check.ratchet(old, _baseline(), set())[0] == ["full: the baseline was removed"]


def test_only_what_the_pull_request_names_may_be_lowered() -> None:
    old = _baseline(full=_suite(10, **{"middle_manager/a.py": _module(3, 1)}))
    new = _baseline(full=_suite(9, **{"middle_manager/a.py": _module(4, 2)}))
    allowed = {("full", "middle_manager/a.py"), ("full", "collected")}
    failures, notes = coverage_check.ratchet(old, new, allowed)
    assert failures == []
    assert sum("allowed by coverage-lowered.txt" in n for n in notes) == 3
    # An entry naming another suite allows nothing here.
    failures, _notes = coverage_check.ratchet(old, new, {("fast", "middle_manager/a.py")})
    assert len(failures) == 3


def test_the_lowered_list_is_read_strictly_and_only_new_entries_count() -> None:
    text = "# a comment\n\nfull middle_manager/a.py moved to b.py, tested there\n"
    assert coverage_check.read_lowered(text) == {("full", "middle_manager/a.py")}
    for bad in ("full middle_manager/a.py\n", "slow middle_manager/a.py reason\n"):
        with pytest.raises(SystemExit):
            coverage_check.read_lowered(bad)
    later = text + "fast collected test_x removed; test_y checks it\n"
    assert coverage_check.added_lowered(text, later) == {("fast", "collected")}
    assert coverage_check.added_lowered(later, later) == set()
    assert coverage_check.added_lowered(None, text) == {("full", "middle_manager/a.py")}


def test_a_pull_request_that_rewrites_the_baseline_worse_fails_until_it_names_it(
    tmp_path, monkeypatch
) -> None:
    import json

    repo = Path(make_git_repo(tmp_path / "repo"))

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    baseline = repo / "tests" / "coverage-baseline.json"
    lowered = repo / "tests" / "coverage-lowered.txt"
    baseline.parent.mkdir()
    baseline.write_text(
        json.dumps(_baseline(full=_suite(10, **{"middle_manager/a.py": _module(3, 1)})))
    )
    lowered.write_text("# header only\n")
    git("add", ".")
    git("commit", "-qm", "baseline")
    git("checkout", "-qb", "pr")
    baseline.write_text(
        json.dumps(_baseline(full=_suite(10, **{"middle_manager/a.py": _module(5, 1)})))
    )
    git("commit", "-qam", "a worse baseline")
    monkeypatch.setattr(coverage_check, "ROOT", repo)
    monkeypatch.setattr(coverage_check, "BASELINE", baseline)
    monkeypatch.setattr(coverage_check, "LOWERED", lowered)

    failures, notes = coverage_check.run_ratchet("main")
    assert failures == ["full middle_manager/a.py: 5 lines missed, merge base 3"]

    lowered.write_text("# header only\nfull middle_manager/a.py split out of a.py; see the table\n")
    git("commit", "-qam", "name it")
    failures, notes = coverage_check.run_ratchet("main")
    assert failures == [] and any("allowed by" in n for n in notes)

    with pytest.raises(SystemExit):
        coverage_check.run_ratchet("no-such-ref")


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


def test_a_run_started_with_sigint_ignored_gives_its_children_the_default() -> None:
    """However the run was launched, a child process a test starts can be interrupted."""
    probe = [sys.executable, "-c", "import signal; print(signal.getsignal(signal.SIGINT))"]
    assert signal.getsignal(signal.SIGINT) is not signal.SIG_IGN
    assert "SIG_IGN" not in subprocess.run(probe, capture_output=True, text=True).stdout
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        restore_default_sigint()
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, before)
