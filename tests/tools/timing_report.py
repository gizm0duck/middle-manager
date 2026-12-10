"""Where a test run's time went: per file totals and the slowest tests.

    timing_report.py [--wall SECONDS] JUNIT.xml [JUNIT.xml ...]

Reads the JUnit XML of one or more pytest runs (`make test-timing` writes them,
with each test's setup, call and teardown in its time) and prints the time per
test file, slowest first, then the slowest tests and how the time spreads over
tests of each length. A pull request that makes tests faster states these
before and after.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

#: Lengths of a test, in seconds, for the spread.
BUCKETS = [(0.0, 0.1), (0.1, 0.5), (0.5, 1.0), (1.0, 3.0), (3.0, float("inf"))]


def test_file(classname: str) -> str:
    """``tests/test_x.py`` for a JUnit classname such as ``tests.test_x.TestCase``."""
    parts = classname.split(".")
    for i, part in enumerate(parts):
        if part.startswith("test_") or part == "conftest":
            return "/".join(parts[: i + 1]) + ".py"
    return "/".join(parts) + ".py"


def read(paths: list[Path]) -> list[tuple[str, str, float]]:
    """(file, test name, seconds) for every test case the reports hold."""
    cases = []
    for path in paths:
        for case in ET.parse(path).getroot().iter("testcase"):
            name = f"{case.get('classname', '')}::{case.get('name', '')}"
            cases.append((test_file(case.get("classname", "")), name, float(case.get("time", 0))))
    return cases


def report(cases: list[tuple[str, str, float]], wall: float | None = None, top: int = 30) -> str:
    total = sum(seconds for _f, _n, seconds in cases)
    lines = []
    if wall is not None:
        lines.append(f"wall time: {wall:.0f} s")
    lines.append(f"tests: {len(cases)}, summed test time: {total:.1f} s")
    lines.append("")
    lines.append("By length of test:")
    for low, high in BUCKETS:
        inside = [s for _f, _n, s in cases if low <= s < high]
        share = 100 * sum(inside) / total if total else 0.0
        label = f"{low:g} s or more" if high == float("inf") else f"{low:g} to {high:g} s"
        lines.append(f"  {label:<14} {len(inside):>6} tests  {share:5.1f}% of the time")
    files: dict[str, list[float]] = defaultdict(list)
    for name, _test, seconds in cases:
        files[name].append(seconds)
    lines.append("")
    lines.append(f"{'file':<58} {'tests':>6} {'total s':>9} {'per test':>9}")
    for name, times in sorted(files.items(), key=lambda kv: -sum(kv[1])):
        lines.append(
            f"{name:<58} {len(times):>6} {sum(times):>9.1f} {sum(times) / len(times):>9.2f}"
        )
    lines.append("")
    lines.append(f"Slowest {top} tests:")
    for _f, name, seconds in sorted(cases, key=lambda c: -c[2])[:top]:
        lines.append(f"  {seconds:7.2f} s  {name}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wall", type=float, help="the run's wall time in seconds")
    parser.add_argument("--top", type=int, default=30, help="how many slowest tests to list")
    parser.add_argument("reports", nargs="+", type=Path)
    args = parser.parse_args(argv)
    found = [p for p in args.reports if p.exists()]
    sys.stdout.write(report(read(found), args.wall, args.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
