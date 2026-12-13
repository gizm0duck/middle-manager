# Middle Manager control-plane developer targets.
# All Python runs go through uv, respecting versions pinned by pyproject/uv.lock.

.PHONY: help hooks fmt lint test test-fast test-serial test-timing test-live coverage coverage-fast coverage-ratchet coverage-baseline coverage-data probe clean contribution-check

help:
	@echo "Targets:"
	@echo "  make hooks      Enable the checked-in git hooks (gitleaks secret scan and mm hygiene check on commit; needs gitleaks)"
	@echo "  make contribution-check BASE=origin/main  The gate a pull request to mm must pass (TESTS=all for the whole suite)"
	@echo "  make fmt        Format with ruff"
	@echo "  make lint       Lint with ruff"
	@echo "  make test       Run the hermetic suite in parallel, then its serial tests (no provider spawning)"
	@echo "  make test-fast  The same without integration tests (no real supervisor, worker or timeout)"
	@echo "  make test-serial  The hermetic suite in one process, one test at a time"
	@echo "  make test-timing  make test with per-test times and per-file totals in build/test-reports"
	@echo "  make coverage   make test under coverage, checked against tests/coverage-baseline.json"
	@echo "  make coverage-fast  The same for make test-fast"
	@echo "  make coverage-ratchet  The committed coverage baseline against the merge base's (no tests run)"
	@echo "  make test-live  Run opt-in live probe tests (spawns Claude/Codex)"
	@echo "  make probe      Run the live interrupt/resume probe matrix into .mm/provider-capabilities.json (machine-local)"

hooks:
	git config core.hooksPath .githooks

# The gate every pull request to Middle Manager passes, run by authors before opening
# one and by maintainers before merging (see .agents/skills/improve-middle-manager).
# It runs the test files the branch adds or changes; TESTS=all runs the whole suite,
# and TESTS="tests/a.py tests/b.py" names them.
BASE ?= origin/main
TESTS ?= changed
# The lowest Python mm supports (pyproject's requires-python), and the tests that
# must also pass on it when `uv run` resolves a newer one: the supervisor's
# signal and process handling, where the os module differs by version and
# platform (os.waitid, say, is missing on macOS before 3.13). Its environment is
# kept apart, so the default .venv is untouched.
MIN_PYTHON ?= 3.12
MIN_PYTHON_ENV ?= .venv$(subst .,,$(MIN_PYTHON))
MIN_PYTHON_TESTS ?= tests/test_supervisor_signals.py tests/test_turn_time_limit.py tests/test_turn_endings.py
contribution-check:
	@command -v gitleaks >/dev/null 2>&1 || { echo "gitleaks is required to contribute (brew install gitleaks)"; exit 1; }
	uv run ruff check .
	uv run ruff format --check .
	uv run pytest --collect-only -q >/dev/null
	@if [ "$(TESTS)" = "all" ]; then \
		$(MAKE) --no-print-directory test; \
	else \
		files="$(TESTS)"; \
		if [ "$$files" = "changed" ]; then \
			files="$$(git diff --name-only --diff-filter=d $(BASE)...HEAD -- 'tests/test_*.py' | tr '\n' ' ')"; \
		fi; \
		if [ -n "$$files" ]; then echo "uv run pytest -q $$files"; uv run pytest -q $$files; \
		else echo "contribution-check: no test files changed; name them with TESTS=... or run TESTS=all"; fi; \
	fi
	@if uv run python -c 'import sys; sys.exit(0 if sys.version_info[:2] > tuple(int(p) for p in "$(MIN_PYTHON)".split(".")) else 1)'; then \
		echo "UV_PROJECT_ENVIRONMENT=$(MIN_PYTHON_ENV) uv run --python $(MIN_PYTHON) pytest -q $(MIN_PYTHON_TESTS)"; \
		UV_PROJECT_ENVIRONMENT=$(MIN_PYTHON_ENV) uv run --python $(MIN_PYTHON) pytest -q $(MIN_PYTHON_TESTS); \
	fi
	$(MAKE) --no-print-directory coverage-ratchet
	./bin/mm hygiene check --range $(BASE)..HEAD
	gitleaks git --log-opts="$(BASE)..HEAD" --redact --no-banner
	@echo "contribution-check: passed for $$(git rev-parse --short HEAD) against $(BASE)"

fmt:
	uv run ruff format .

lint:
	uv run ruff check .

# The suite runs in parallel with pytest-xdist: WORKERS processes (auto: one per
# core), each with its own temp folders and MM_HOME. Tests marked `serial` must
# not run beside others; they run after the parallel part, one at a time, in the
# same target. Each part runs whatever the other did, and either failing fails
# the target. A `-m` replaces pyproject's `not live`, so every selection here
# says it again (tests/test_suite_guards.py checks).
WORKERS ?= auto
DIST ?= worksteal
ARGS ?=
PYTEST ?= uv run pytest
REPORTS ?= build/test-reports
COVERAGE_DIR ?= build/coverage
SUITE ?= full
RUNS ?= 3

# $(1): the tests to run, as a -m expression.
define run_suite
	@rc=0; \
	echo '$(PYTEST) -n $(WORKERS) --dist $(DIST) -m "($(1)) and not serial" $(ARGS)'; \
	$(PYTEST) -n $(WORKERS) --dist $(DIST) -m "($(1)) and not serial" $(ARGS) || rc=$$?; \
	echo '$(PYTEST) -p no:xdist -m "($(1)) and serial" $(ARGS)'; \
	$(PYTEST) -p no:xdist -m "($(1)) and serial" $(ARGS) || { s=$$?; [ $$s -eq 5 ] || rc=$$s; }; \
	exit $$rc
endef

test:
	$(call run_suite,not live)

test-fast:
	$(call run_suite,not live and not integration)

test-serial:
	$(PYTEST) -p no:xdist -m "not live" $(ARGS)

# Before-and-after times for a pull request: per-test durations and per-file
# totals of a `make test` run (WORKERS=0 times it in one process).
test-timing:
	@mkdir -p $(REPORTS)
	@rc=0; start=$$(date +%s); \
	$(PYTEST) -n $(WORKERS) --dist $(DIST) -m "not live and not serial" --durations=0 \
		--junitxml=$(REPORTS)/junit-parallel.xml $(ARGS) > $(REPORTS)/parallel.txt 2>&1 || rc=$$?; \
	$(PYTEST) -p no:xdist -m "not live and serial" --durations=0 \
		--junitxml=$(REPORTS)/junit-serial.xml $(ARGS) > $(REPORTS)/serial.txt 2>&1 \
		|| { s=$$?; [ $$s -eq 5 ] || rc=$$s; }; \
	end=$$(date +%s); \
	uv run python tests/tools/timing_report.py --wall $$((end-start)) \
		$(REPORTS)/junit-parallel.xml $(REPORTS)/junit-serial.xml > $(REPORTS)/timing.txt; \
	tail -1 $(REPORTS)/parallel.txt; tail -1 $(REPORTS)/serial.txt; head -30 $(REPORTS)/timing.txt; \
	echo "per-test and per-file times: $(REPORTS)/timing.txt"; exit $$rc

# Line and branch coverage of src/middle_manager in the test processes and every
# Python process they start (pyproject's [tool.coverage.run]), checked per module
# against tests/coverage-baseline.json: missed lines and missed branches never
# rise, and the number of tests collected never falls; in the fast suite a module
# the baseline does not have misses nothing. The ratchet (coverage-ratchet) runs
# too. A failing module is named with the lines and branches that moved. When a
# test failed, the check is told the run's exit status and compares no coverage
# (a failed test moves branches); the target then fails. Never part of `make test`.
coverage:
	@rc=0; $(MAKE) --no-print-directory coverage-data SUITE=full || rc=$$?; \
	uv run python tests/tools/coverage_check.py check full $(COVERAGE_DIR)/full/coverage.json \
		--base $(BASE) --tests-exit $$rc || rc=1; exit $$rc

coverage-fast:
	@rc=0; $(MAKE) --no-print-directory coverage-data SUITE=fast || rc=$$?; \
	uv run python tests/tools/coverage_check.py check fast $(COVERAGE_DIR)/fast/coverage.json \
		--base $(BASE) --tests-exit $$rc || rc=1; exit $$rc

# The committed baseline against the one at the merge base with BASE: no module
# misses more, no suite collects fewer tests, except where this pull request adds
# an entry to tests/coverage-lowered.txt. Runs no tests.
coverage-ratchet:
	uv run python tests/tools/coverage_check.py ratchet --base $(BASE)

# Measures SUITE in the mode the gate runs: RUNS parallel runs (WORKERS workers)
# and one in a single process, and writes its baseline from all of them. Per
# module it is what ANY run missed, so a line only some runs reach never fails
# the check; those lines are listed as varying. The fast suite refuses to write
# a baseline while anything varies between its runs.
coverage-baseline:
	@for i in $$(seq $(RUNS)); do \
		$(MAKE) --no-print-directory coverage-data SUITE=$(SUITE) \
			COVERAGE_DIR=$(COVERAGE_DIR)/baseline-$$i || exit $$?; \
	done
	@$(MAKE) --no-print-directory coverage-data SUITE=$(SUITE) \
		COVERAGE_DIR=$(COVERAGE_DIR)/baseline-serial WORKERS=0
	uv run python tests/tools/coverage_check.py baseline $(SUITE) \
		$$(for i in $$(seq $(RUNS)); do echo $(COVERAGE_DIR)/baseline-$$i/$(SUITE)/coverage.json; done) \
		$(COVERAGE_DIR)/baseline-serial/$(SUITE)/coverage.json

# The coverage data of one SUITE run (full: make test; fast: make test-fast).
coverage-data: export COVERAGE_FILE = $(abspath $(COVERAGE_DIR)/$(SUITE))/.coverage
coverage-data:
	@mkdir -p $(COVERAGE_DIR)/$(SUITE)
	@uv run coverage erase
	@rc=0; $(MAKE) --no-print-directory $(if $(filter fast,$(SUITE)),test-fast,test) \
		PYTEST="uv run coverage run -m pytest" || rc=$$?; \
	uv run coverage combine -q && uv run coverage json -q -o $(COVERAGE_DIR)/$(SUITE)/coverage.json; \
	exit $$rc

test-live:
	uv run pytest -m live

# Live probes: spawn real Claude/Codex CLIs in isolated temp repos and record
# a fail-closed capability matrix. Requires authenticated harnesses. Writes the
# machine-local record only; add --publish to refresh the tracked files.
# PYTHONPATH mirrors bin/mm: the package is not installed into the venv, it is
# imported from src/. MM_HOME pins the machine-local record to this checkout.
probe:
	PYTHONPATH=src MM_HOME=$(CURDIR)/.mm uv run python -m middle_manager.probes run $(ARGS)

clean:
	rm -rf .venv .pytest_cache **/__pycache__
