"""Check a coverage run against tests/coverage-baseline.json, or write that baseline.

    coverage_check.py check SUITE REPORT [--base REF] [--tests-exit STATUS]
    coverage_check.py ratchet [--base REF]
    coverage_check.py baseline SUITE REPORT [REPORT ...]

SUITE is ``full`` (`make test`) or ``fast`` (`make test-fast`); REPORT is the
``coverage json`` of one run of it. Per module of src/middle_manager the check
fails when more lines or more branches are missed than the baseline records, and
when fewer tests are collected than it records. A percentage can hold while a
decision loses its test (code moves between modules when it is extracted), so the
figures are counts of what is missed. In the fast suite a module the baseline does
not have yet must miss nothing: new code is unit-tested from the start.

The baseline also records, per module, which lines and branches it missed and the
git blob id of the source it was measured on. The check still compares counts,
because line numbers move whenever a file changes; the names explain a failure.
A failing module is printed with the lines and branches this run misses that the
baseline does not, and the ones it no longer misses, plus a warning when the
module's source is not the one the baseline was measured on (then the numbers
may only have shifted). A baseline written before it named them is read too.

When a test failed in the run (``--tests-exit`` is not 0), the check does not
compare coverage at all: a failed test cuts turns short and moves branches, so
the comparison means nothing for that run. It says so and fails.

The ratchet compares the committed baseline with the one at the merge base with
REF (default origin/main), so a pull request cannot lower the bar by writing a new
baseline: per suite and module, missed lines and missed branches never rise, the
collected count never falls, no module leaves the baseline, and a module new to
the fast baseline misses nothing. The only exceptions are the entries the pull
request itself adds to tests/coverage-lowered.txt (see that file), each naming a
suite, a module (or ``collected``) and the reason; entries that were already there
at the merge base allow nothing. `check` runs the ratchet too, and
`make contribution-check` runs it on its own (no tests run).

The baseline is measured in the mode the gate runs: `make coverage-baseline
SUITE=full|fast` makes three parallel runs and one in a single process. For the
full suite it is, per module, the lines and the branches missed in ANY of those
runs (their union), and the lines and branches some runs reached and others did
not are listed under ``varies`` and ``varies_branches``: the worklist of lines
whose coverage depends on timing. The cost of the union: in a module with N such
lines, a real loss of up to N lines can hide in the full suite. The fast suite is
exact: its baseline is not written while any line or branch varies between its
runs, and the ratchet compares exact counts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "tests" / "coverage-baseline.json"
LOWERED = ROOT / "tests" / "coverage-lowered.txt"
COLLECTED = "collected"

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


#: How many ranges or branches a failure prints before it says how many more.
SHOWN = 30


def source_id(name: str) -> str | None:
    """The git blob id of the module's source as it is now, or None without one."""
    path = ROOT / "src" / name
    if not path.is_file():
        return None
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def line_ranges(lines) -> list[str]:
    """``[5, 6, 7, 9]`` as ``["5-7", "9"]``."""
    ranges: list[str] = []
    start = prev = None
    for n in [*sorted(set(lines)), None]:
        if prev is not None and n == prev + 1:
            prev = n
            continue
        if start is not None:
            ranges.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = n
    return ranges


def read_lines(text: str) -> set[int]:
    """The line numbers of a ``"5-7, 9"`` the baseline records."""
    lines: set[int] = set()
    for part in filter(None, (p.strip() for p in text.split(","))):
        first, _, last = part.partition("-")
        lines.update(range(int(first), int(last or first) + 1))
    return lines


def arcs_text(arcs) -> list[str]:
    """Branches as coverage names them, ``5->6``; a negative target leaves the code object."""
    return [f"{a}->{b}" for a, b in sorted({tuple(arc) for arc in arcs})]


def read_arcs(text: str) -> set[tuple[int, int]]:
    """The branches of a ``"5->6, 7->-1"`` the baseline records."""
    arcs: set[tuple[int, int]] = set()
    for part in filter(None, (p.strip() for p in text.split(","))):
        a, _, b = part.partition("->")
        arcs.add((int(a), int(b)))
    return arcs


def _shown(items: list[str]) -> str:
    if not items:
        return "none"
    more = len(items) - SHOWN
    return ", ".join(items[:SHOWN]) + (f" (and {more} more)" if more > 0 else "")


def explain(name: str, was: dict, now: dict) -> list[str]:
    """What a failing module misses that its baseline did not, and the reverse.

    ``was`` is the module's baseline entry, ``now`` its entry in this run's report.
    A baseline written before it named lines says so instead. A module whose
    source is not the one the baseline was measured on gets a warning: its lines
    may only have moved.
    """
    out: list[str] = []
    if "missed_line_numbers" in was:
        lines_before = read_lines(was["missed_line_numbers"])
        lines_now = set(now["missing"])
        out.append(
            f"lines newly missed: {_shown(line_ranges(lines_now - lines_before))}; "
            f"no longer missed: {_shown(line_ranges(lines_before - lines_now))}"
        )
        arcs_before = read_arcs(was.get("missed_branch_arcs", ""))
        arcs_now = {tuple(a) for a in now["missing_branches"]}
        out.append(
            f"branches newly missed: {_shown(arcs_text(arcs_now - arcs_before))}; "
            f"no longer missed: {_shown(arcs_text(arcs_before - arcs_now))}"
        )
    else:
        out.append(
            "the baseline names no lines for this module (it was written before it "
            "recorded them), so only the counts compare"
        )
    measured, current = was.get("source"), source_id(name)
    if measured and current and measured != current:
        out.append(
            f"warning: {name} has changed since the baseline was measured (source "
            f"{measured[:12]}, now {current[:12]}): its lines may only have moved, so "
            "the numbers above may be a shift rather than a loss"
        )
    return out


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
            "missing_branches": sorted(tuple(b) for b in entry.get("missing_branches", [])),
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


def make_baseline(
    reports: list[dict[str, dict]],
) -> tuple[dict[str, dict], dict[str, list], dict[str, list]]:
    """Per module, what ANY run missed (the union), and what came and went.

    Returns ``(modules, varies, varies_branches)``: the counts of lines and branches
    missed in at least one run, and per module the lines and the branches that
    some runs reached and others missed. A module missing from a run counts as
    varying with nothing to name.
    """
    modules: dict[str, dict] = {}
    varies: dict[str, list[int]] = {}
    varies_branches: dict[str, list[list[int]]] = {}
    for name in sorted(set().union(*reports)):
        runs = [r[name] for r in reports if name in r]
        lines = [set(r["missing"]) for r in runs]
        arcs = [set(map(tuple, r.get("missing_branches", []))) for r in runs]
        modules[name] = {
            "statements": max(r["statements"] for r in runs),
            "missed_lines": len(set().union(*lines)),
            "branches": max(r["branches"] for r in runs),
            "missed_branches": len(set().union(*arcs)),
            "missed_line_numbers": ", ".join(line_ranges(set().union(*lines))),
            "missed_branch_arcs": ", ".join(arcs_text(set().union(*arcs))),
        }
        changing = sorted(set().union(*lines) - set.intersection(*lines))
        changing_arcs = sorted(set().union(*arcs) - set.intersection(*arcs))
        if changing or len(runs) < len(reports):
            varies[name] = changing
        if changing_arcs:
            varies_branches[name] = [list(a) for a in changing_arcs]
    return modules, varies, varies_branches


def compare(
    baseline: dict[str, dict], current: dict[str, dict], *, new_must_miss_nothing: bool = False
) -> tuple[list[str], list[str]]:
    """(failures, notes): a module that misses more than its baseline fails.

    A failure is one line per module, followed by indented lines that say which
    lines and branches moved and whether the source changed (`explain`). With
    ``new_must_miss_nothing`` (the fast suite) a module the baseline does not have
    fails unless it misses no line and no branch. A module of the baseline
    that is not in the report is named either way.
    """
    failures, notes = [], []
    for name, was in sorted(baseline.items()):
        now = current.get(name)
        if now is None:
            notes.append(f"{name}: dropped out of the report (removed or renamed?)")
            continue
        worse = []
        for key, label in (("missed_lines", "lines"), ("missed_branches", "branches")):
            if now[key] > was[key]:
                worse.append(f"{now[key]} {label} missed, baseline {was[key]}")
            elif now[key] < was[key]:
                notes.append(f"{name}: {now[key]} {label} missed, baseline {was[key]} (better)")
        if worse:
            details = "".join(f"\n    {line}" for line in explain(name, was, now))
            failures.append(f"{name}: {'; '.join(worse)}{details}")
    for name in sorted(set(current) - set(baseline)):
        now = current[name]
        line = (
            f"{name}: new, {now['missed_lines']} lines and {now['missed_branches']} branches missed"
        )
        if new_must_miss_nothing and (now["missed_lines"] or now["missed_branches"]):
            failures.append(f"{line}; a new module is covered by the fast suite in full")
        else:
            notes.append(line)
    return failures, notes


def read_lowered(text: str | None) -> set[tuple[str, str]]:
    """The (suite, module or ``collected``) entries of a tests/coverage-lowered.txt.

    One entry per line, ``SUITE TARGET REASON``; blank lines and ``#`` comments are
    skipped. A line without a known suite, a target or a reason is an error, so a
    typo never allows something silently.
    """
    entries: set[tuple[str, str]] = set()
    for number, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3 or parts[0] not in SELECTIONS:
            raise SystemExit(
                f"{LOWERED.name} line {number}: want 'SUITE TARGET REASON' with SUITE one of "
                f"{', '.join(sorted(SELECTIONS))}: {raw!r}"
            )
        entries.add((parts[0], parts[1]))
    return entries


def ratchet(
    old: dict | None, new: dict, allowed: set[tuple[str, str]]
) -> tuple[list[str], list[str]]:
    """(failures, notes): the committed baseline against the merge base's.

    ``old`` and ``new`` are whole baseline files; ``allowed`` holds the entries of
    tests/coverage-lowered.txt this pull request added. Per suite and module the
    missed lines and branches never rise, the collected count never falls, no
    module or suite leaves, and a module new to the fast baseline misses nothing,
    unless an allowed entry names that suite and module (or ``collected``).
    """
    failures, notes = [], []
    if old is None:
        return failures, ["no baseline at the merge base: nothing to ratchet against"]

    def judge(suite: str, target: str, problem: str) -> None:
        if (suite, target) in allowed:
            notes.append(f"{suite} {problem} (allowed by {LOWERED.name})")
        else:
            failures.append(f"{suite} {problem}")

    for suite, was in sorted(old.get("suites", {}).items()):
        now = new.get("suites", {}).get(suite)
        if now is None:
            failures.append(f"{suite}: the baseline was removed")
            continue
        if now["collected"] < was["collected"]:
            judge(suite, COLLECTED, f"collected {now['collected']}, merge base {was['collected']}")
        for name, before in sorted(was["modules"].items()):
            after = now["modules"].get(name)
            if after is None:
                judge(suite, name, f"{name}: no longer in the baseline")
                continue
            for key, label in (("missed_lines", "lines"), ("missed_branches", "branches")):
                if after[key] > before[key]:
                    judge(
                        suite,
                        name,
                        f"{name}: {after[key]} {label} missed, merge base {before[key]}",
                    )
        if suite == "fast":
            for name in sorted(set(now["modules"]) - set(was["modules"])):
                after = now["modules"][name]
                if after["missed_lines"] or after["missed_branches"]:
                    judge(
                        suite,
                        name,
                        f"{name}: new with {after['missed_lines']} lines and "
                        f"{after['missed_branches']} branches missed",
                    )
    return failures, notes


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def merge_base(base: str) -> str:
    proc = _git("merge-base", "HEAD", base)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise SystemExit(
            f"cannot find the merge base of HEAD and {base} to ratchet the coverage baseline "
            "against: fetch it, or name another with BASE=<ref>"
        )
    return proc.stdout.strip()


def at_commit(commit: str, path: Path) -> str | None:
    """The file as ``commit`` has it, or None when it has none."""
    proc = _git("show", f"{commit}:{path.relative_to(ROOT).as_posix()}")
    return proc.stdout if proc.returncode == 0 else None


def added_lowered(before: str | None, now: str | None) -> set[tuple[str, str]]:
    """The entries of tests/coverage-lowered.txt that are new since the merge base."""
    return read_lowered(now) - read_lowered(before)


def run_ratchet(base: str) -> tuple[list[str], list[str]]:
    commit = merge_base(base)
    old_text = at_commit(commit, BASELINE)
    old = json.loads(old_text) if old_text is not None else None
    lowered_now = LOWERED.read_text() if LOWERED.exists() else None
    allowed = added_lowered(at_commit(commit, LOWERED), lowered_now)
    failures, notes = ratchet(old, _load(), allowed)
    return failures, [f"ratchet against {commit[:7]}: {n}" for n in notes]


def _report(title: str, failures: list[str], notes: list[str], passed: str) -> int:
    """Print notes, then failures, then the verdict under ``title`` (none when empty)."""
    for line in notes:
        print(f"  {line}")
    for line in failures:
        print(f"FAILED {line}")
    if title:
        print(f"{title}: " + ("failed" if failures else f"passed, {passed}"))
    return 1 if failures else 0


def _load() -> dict:
    return json.loads(BASELINE.read_text()) if BASELINE.exists() else {"suites": {}}


def check(suite: str, report: Path, base: str, tests_exit: int = 0) -> int:
    """Check one run; with a non-zero ``tests_exit`` (a test failed) compare no coverage.

    The collected count and the ratchet do not depend on the run, so they are
    checked either way.
    """
    baseline = _load()["suites"].get(suite)
    if baseline is None:
        print(f"no {suite} baseline in {BASELINE}; run make coverage-baseline SUITE={suite}")
        return 1
    if tests_exit:
        failures, notes = [], []
    else:
        failures, notes = compare(
            baseline["modules"], read_report(report), new_must_miss_nothing=suite == "fast"
        )
    count = collected(suite)
    if count < baseline["collected"]:
        failures.append(
            f"{count} tests collected, baseline {baseline['collected']}: name each removed "
            "test and the test that now checks its behaviour, then lower the baseline"
        )
    elif count > baseline["collected"]:
        notes.append(f"{count} tests collected, baseline {baseline['collected']}")
    ratchet_failures, ratchet_notes = run_ratchet(base)
    if tests_exit:
        _report("", failures + ratchet_failures, notes + ratchet_notes, "")
        print(
            f"coverage check ({suite}): not meaningful for this run, a test failed (exit "
            f"status {tests_exit}). A failed test cuts turns short and moves branches, so "
            "no coverage was compared: fix the failing test and run it again."
        )
        return 1
    return _report(
        f"coverage check ({suite})",
        failures + ratchet_failures,
        notes + ratchet_notes,
        f"{len(baseline['modules'])} modules, {count} tests",
    )


def check_ratchet(base: str) -> int:
    failures, notes = run_ratchet(base)
    return _report("coverage ratchet", failures, notes, f"against the merge base with {base}")


def write_baseline(suite: str, reports: list[Path]) -> int:
    modules, varies, varies_branches = make_baseline([read_report(r) for r in reports])
    if suite == "fast" and (varies or varies_branches):
        # The fast suite is exact: a line it reaches only sometimes is fixed with a
        # test that reaches it on purpose, never absorbed into its baseline.
        print("the fast baseline is not written: these vary between its runs")
        for name, lines in varies.items():
            print(f"  {name} lines {lines}")
        for name, arcs in varies_branches.items():
            print(f"  {name} branches {arcs}")
        return 1
    for name, entry in modules.items():
        measured = source_id(name)
        if measured is not None:
            entry["source"] = measured
    data = _load()
    data["about"] = (
        "Per module of src/middle_manager: the lines and branches missed in any baseline"
        " run (three parallel, one in a single process), as counts and by name, and the"
        " git blob id of the source they were measured on; the tests collected; and what"
        " came and went between the runs. Written by `make coverage-baseline`, checked"
        " by `make coverage` and `make coverage-fast` (tests/tools/coverage_check.py):"
        " the counts are compared, the names say what moved."
    )
    data["suites"][suite] = {
        "selection": SELECTIONS[suite],
        "python": platform.python_version(),
        "runs": len(reports),
        "collected": collected(suite),
        "modules": modules,
        "varies": varies,
        "varies_branches": varies_branches,
    }
    data["suites"] = dict(sorted(data["suites"].items()))
    BASELINE.write_text(json.dumps(data, indent=1, sort_keys=False) + "\n")
    print(f"wrote the {suite} baseline: {len(modules)} modules, {len(reports)} runs")
    for name, lines in varies.items():
        print(f"  varies between runs: {name} lines {lines}")
    for name, arcs in varies_branches.items():
        print(f"  varies between runs: {name} branches {arcs}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser("check", help="check one run against the baseline")
    checking.add_argument("suite", choices=sorted(SELECTIONS))
    checking.add_argument("report", type=Path)
    checking.add_argument("--base", default="origin/main")
    checking.add_argument(
        "--tests-exit",
        type=int,
        default=0,
        help="the test run's exit status: not 0 means a test failed and no coverage is compared",
    )
    ratcheting = commands.add_parser("ratchet", help="the baseline against the merge base's")
    ratcheting.add_argument("--base", default="origin/main")
    writing = commands.add_parser("baseline", help="write a suite's baseline from its runs")
    writing.add_argument("suite", choices=sorted(SELECTIONS))
    writing.add_argument("reports", nargs="+", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        return check(args.suite, args.report, args.base, args.tests_exit)
    if args.command == "ratchet":
        return check_ratchet(args.base)
    return write_baseline(args.suite, args.reports)


if __name__ == "__main__":
    sys.exit(main())
