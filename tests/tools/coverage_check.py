"""Check a coverage run against tests/coverage-baseline.json, or write that baseline.

    coverage_check.py check SUITE REPORT
    coverage_check.py baseline SUITE REPORT [REPORT ...]

SUITE is ``full`` (`make test`) or ``fast`` (`make test-fast`); REPORT is the
``coverage json`` of one run of it. Per module of src/middle_manager the check
fails when more lines or more branches are missed than the baseline records, and
when fewer tests are collected than it records. A percentage can hold while a
decision loses its test (code moves between modules when it is extracted), so the
figures are counts of what is missed.

The baseline is the lowest of several runs: per module the most lines and
branches any run missed, with the lines that some runs reached and others did not
listed under ``varies`` so a pull request can name them. Run it with
`make coverage-baseline SUITE=full|fast` (three runs, one process each).
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "tests" / "coverage-baseline.json"

#: The tests each suite runs (the -m of the make target).
SELECTIONS = {"full": "not live", "fast": "not live and not integration"}


def module_name(path: str) -> str | None:
    """``middle_manager/x.py`` for a file of the checkout's own src/, else None.

    `coverage json` names a file under the checkout it runs in relatively
    (``src/middle_manager/x.py``). A copy of the package somewhere else that a
    test's child imported (an installation made in a temp folder) is named by its
    absolute path and is not the code being measured.
    """
    posix = Path(path).as_posix()
    if posix.startswith("src/middle_manager/"):
        return posix[len("src/") :]
    return None


def read_report(path: Path) -> dict[str, dict]:
    """Per module: statements, branches, and the lines and branches missed."""
    data = json.loads(Path(path).read_text())
    modules = {}
    for name, entry in data["files"].items():
        name = module_name(name)
        if name is None:
            continue
        summary = entry["summary"]
        modules[name] = {
            "statements": summary["num_statements"],
            "missed_lines": summary["missing_lines"],
            "branches": summary.get("num_branches", 0),
            "missed_branches": summary.get("missing_branches", 0),
            "missing": sorted(entry.get("missing_lines", [])),
        }
    return modules


def collected(suite: str) -> int:
    """How many tests the suite selects, as `pytest --collect-only` counts them."""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + ["-m", SELECTIONS[suite]],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return count_from(proc.stdout)


def count_from(output: str) -> int:
    match = re.search(r"^(\d+)(?:/\d+)? tests? collected", output, re.MULTILINE)
    if match is None:
        raise SystemExit(f"could not read the number of tests collected:\n{output[-2000:]}")
    return int(match.group(1))


def make_baseline(reports: list[dict[str, dict]]) -> tuple[dict[str, dict], dict[str, list]]:
    """The lowest of several runs per module, and the lines that came and went."""
    modules: dict[str, dict] = {}
    varies: dict[str, list[int]] = {}
    for name in sorted(set().union(*reports)):
        runs = [r[name] for r in reports if name in r]
        modules[name] = {
            "statements": max(r["statements"] for r in runs),
            "missed_lines": max(r["missed_lines"] for r in runs),
            "branches": max(r["branches"] for r in runs),
            "missed_branches": max(r["missed_branches"] for r in runs),
        }
        missing = [set(r["missing"]) for r in runs]
        changing = sorted(set().union(*missing) - set.intersection(*missing))
        if changing or len(runs) < len(reports):
            varies[name] = changing
    return modules, varies


def compare(baseline: dict[str, dict], current: dict[str, dict]) -> tuple[list[str], list[str]]:
    """(failures, notes): a module that misses more than its baseline fails."""
    failures, notes = [], []
    for name, was in sorted(baseline.items()):
        now = current.get(name)
        if now is None:
            notes.append(f"{name}: no longer measured (removed or renamed)")
            continue
        for key, label in (("missed_lines", "lines"), ("missed_branches", "branches")):
            if now[key] > was[key]:
                failures.append(f"{name}: {now[key]} {label} missed, baseline {was[key]}")
            elif now[key] < was[key]:
                notes.append(f"{name}: {now[key]} {label} missed, baseline {was[key]} (better)")
    for name in sorted(set(current) - set(baseline)):
        now = current[name]
        notes.append(
            f"{name}: new, {now['missed_lines']} lines and {now['missed_branches']} branches missed"
        )
    return failures, notes


def _load() -> dict:
    return json.loads(BASELINE.read_text()) if BASELINE.exists() else {"suites": {}}


def check(suite: str, report: Path) -> int:
    baseline = _load()["suites"].get(suite)
    if baseline is None:
        print(f"no {suite} baseline in {BASELINE}; run make coverage-baseline SUITE={suite}")
        return 1
    failures, notes = compare(baseline["modules"], read_report(report))
    count = collected(suite)
    if count < baseline["collected"]:
        failures.append(
            f"{count} tests collected, baseline {baseline['collected']}: name each removed "
            "test and the test that now checks its behaviour, then lower the baseline"
        )
    elif count > baseline["collected"]:
        notes.append(f"{count} tests collected, baseline {baseline['collected']}")
    for line in notes:
        print(f"  {line}")
    for line in failures:
        print(f"FAILED {line}")
    print(
        f"coverage check ({suite}): "
        + ("failed" if failures else f"passed, {len(baseline['modules'])} modules, {count} tests")
    )
    return 1 if failures else 0


def write_baseline(suite: str, reports: list[Path]) -> int:
    modules, varies = make_baseline([read_report(r) for r in reports])
    data = _load()
    data["about"] = (
        "Per module of src/middle_manager: the most lines and branches any baseline run"
        " missed, and the tests collected. Written by `make coverage-baseline`, checked by"
        " `make coverage` and `make coverage-fast` (tests/tools/coverage_check.py)."
    )
    data["suites"][suite] = {
        "selection": SELECTIONS[suite],
        "python": platform.python_version(),
        "runs": len(reports),
        "collected": collected(suite),
        "modules": modules,
        "varies": varies,
    }
    data["suites"] = dict(sorted(data["suites"].items()))
    BASELINE.write_text(json.dumps(data, indent=1, sort_keys=False) + "\n")
    print(f"wrote the {suite} baseline: {len(modules)} modules, {len(reports)} runs")
    for name, lines in varies.items():
        print(f"  varies between runs: {name} lines {lines}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["check", "baseline"])
    parser.add_argument("suite", choices=sorted(SELECTIONS))
    parser.add_argument("reports", nargs="+", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        if len(args.reports) != 1:
            parser.error("check takes one report")
        return check(args.suite, args.reports[0])
    return write_baseline(args.suite, args.reports)


if __name__ == "__main__":
    sys.exit(main())
