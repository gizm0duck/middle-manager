# Middle Manager control-plane developer targets.
# All Python runs go through uv, respecting versions pinned by pyproject/uv.lock.

.PHONY: help hooks fmt lint test test-live probe clean contribution-check

help:
	@echo "Targets:"
	@echo "  make hooks      Enable the checked-in git hooks (gitleaks secret scan and mm hygiene check on commit; needs gitleaks)"
	@echo "  make contribution-check BASE=origin/main  The gate a pull request to mm must pass (TESTS=all for the whole suite)"
	@echo "  make fmt        Format with ruff"
	@echo "  make lint       Lint with ruff"
	@echo "  make test       Run hermetic tests (no provider spawning)"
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
		uv run pytest; \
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
	./bin/mm hygiene check --range $(BASE)..HEAD
	gitleaks git --log-opts="$(BASE)..HEAD" --redact --no-banner
	@echo "contribution-check: passed for $$(git rev-parse --short HEAD) against $(BASE)"

fmt:
	uv run ruff format .

lint:
	uv run ruff check .

test:
	uv run pytest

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
