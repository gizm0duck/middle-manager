"""The per-repository environment block a worker is handed at dispatch.

Between 2026-09-01 and 09-07, 48 of 102 worker reflections lost a cycle to a fact
about the environment rather than to the task: a pre-push hook that runs the full
suite and denies the push (21), an evidence directory under ``/private/tmp`` that
the worker's shell cannot reach (21), a shared Postgres container recreated by a
sibling worktree mid-run (12), and a 10,000-test run killed by the worker's tool
timeout at about 77 percent, leaving the database poisoned for the next run. The
private-database recipe (a per-task compose project and port, ``make`` variable
overrides, a root ``.env`` pin) existed in repo notes and in
``mm task env set <id> compose_project=...``, but nothing put it in front of the
worker; briefs restated environment facts by hand and drifted.

So the facts live on the repository (``mm repo set <name> --compose-stack ...
--db-port-base ... --push-hook-runs-full-suite ... --local-gate ... --evidence-dir
...``) and the runtime renders them, once, identically, for every dispatch:

- the evidence directory is inside the worktree and excluded from git through the
  repository's ``info/exclude`` (shared by every worktree of the base clone), so a
  worker's shell can always reach it and ``mm review show`` always lists it;
- a repository that declares a compose stack gets ``compose_project=task_<n>`` and
  a host port derived from ``db_port_base`` assigned at dispatch and recorded with
  the task-env mechanism the teardown on deliver/close/prune already reads;
- the worker process receives those resolved values, registered database URLs and
  writable tool caches rather than merely prose describing them;
- a repository whose pre-push hook runs the full suite tells the worker to stop at
  the code-level gates and file its done note with the head SHA — the harness's
  push-on-behalf path (:func:`middle_manager.turn_end.rescue_unpushed`) then
  publishes the lease branch, exactly as it does for any done-but-unpushed turn.
"""

from __future__ import annotations

import posixpath
import shlex
import sqlite3
import string
import subprocess
from dataclasses import dataclass
from pathlib import Path

from middle_manager import compose, git_door
from middle_manager.paths import cache_dir, uv_cache_dir
from middle_manager.state import store

HEADING = "Environment for this repository"
END_PHASES = ("review", "done")

#: Where receipts land when a repository names nothing else: inside the worktree,
#: so the worker's shell reaches it, and ignored by git, so it never ships.
DEFAULT_EVIDENCE_DIR = ".mm-evidence"
#: Who runs the full suite when a repository names nobody.
DEFAULT_FULL_SUITE_OWNER = "ci"
#: The task-scoped key holding the database host port assigned at dispatch.
DB_PORT_KEY = "db_port"
# The evidence directory a task was dispatched with, recorded on the task so the
# auto-commit and `mm worktree prune` read the same value even if the repository's
# setting changes later.
EVIDENCE_DIR_KEY = "evidence_dir"
#: The default variable name the recipe uses for that port. Compose files read it
#: from the environment or the root ``.env``; Makefiles take it as a variable
#: override. A repository whose Makefile spells it differently (acme-backend
#: reads ``APP_DB_PORT``) sets ``--db-port-variable``.
DB_PORT_VARIABLE = "DB_PORT"
#: The columns ``mm repo set`` owns for this block.
REPO_COLUMNS = (
    "compose_stack",
    "db_port_base",
    "db_port_variable",
    "push_hook_runs_full_suite",
    "local_gate",
    "full_suite_owner",
    "evidence_dir",
    "db_url_template",
    "test_db_url_template",
    "source_line_ceiling",
    "needs_elevated_localhost",
    "secret_names",
)

MAX_PORT = 65535
MIN_PORT_BASE = 1024
_TRUE_WORDS = frozenset({"1", "yes", "y", "true", "on"})
_FALSE_WORDS = frozenset({"0", "no", "n", "false", "off", ""})


class RepoEnvironmentError(Exception):
    """A repo environment setting was refused."""


def validate_ends_at(value: str) -> str:
    if value not in END_PHASES:
        raise RepoEnvironmentError(
            f"--ends-at must be one of {', '.join(END_PHASES)}, got {value!r}"
        )
    return value


def _cell(row, column: str):
    if row is None:
        return None
    try:
        keys = row.keys()
    except AttributeError:
        return row.get(column) if isinstance(row, dict) else None
    return row[column] if column in keys else None  # noqa: SIM118 - sqlite3.Row


def parse_bool(value: str | bool | None) -> bool | None:
    """``yes``/``no`` and friends to a bool; None (or "") clears the setting."""
    if value is None or isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return None
    raise RepoEnvironmentError(f"expected yes or no, got {value!r}")


def parse_compose_stack(value: str | None) -> str | None:
    """``yes`` (the repository's default compose file), ``no`` (clear), or a file path."""
    if value is None:
        return None
    word = value.strip()
    if word.lower() in _FALSE_WORDS:
        return None
    if word.lower() in _TRUE_WORDS:
        return "yes"
    return word


def parse_port_base(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise RepoEnvironmentError(f"--db-port-base wants a port number, got {value!r}") from exc
    if port == 0:
        return None
    if not MIN_PORT_BASE <= port < MAX_PORT:
        raise RepoEnvironmentError(
            f"--db-port-base must be between {MIN_PORT_BASE} and {MAX_PORT - 1}, got {port}"
        )
    return port


def parse_evidence_dir(value: str | None, *, repo_path: str | None = None) -> str | None:
    """A worktree-relative receipt directory, or None (empty) for the default.

    The auto-commit holds back every untracked file under it and prune deletes
    them with the slot, so it must name a directory of mm's own: relative, inside
    the worktree, not the worktree itself, no ``..``, written in normal form, and
    not a directory the repository tracks files in.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    candidate = raw.rstrip("/")
    normal = posixpath.normpath(candidate) if candidate else ""
    problem = ""
    if raw.startswith("/") or "\\" in raw:
        problem = "it must be a path relative to the worktree"
    elif normal in ("", ".") or ".." in normal.split("/"):
        problem = "it must name a directory inside the worktree, not the worktree or above it"
    elif normal != candidate:
        problem = f"write it in normal form ({normal!r})"
    if not problem and repo_path:
        proc = git_door.run(["ls-files", "-z", "--", normal], cwd=repo_path)
        if proc.returncode != 0:
            # Not knowing is not "nothing tracked": prune deletes what is under it.
            said = (proc.stderr or "").strip().splitlines()
            problem = "git could not say whether the repository tracks files there" + (
                f" ({said[-1]})" if said else ""
            )
        elif proc.stdout.strip("\0"):
            problem = "the repository tracks files there, and those are work, not receipts"
    if problem:
        raise RepoEnvironmentError(f"--evidence-dir {raw!r} refused: {problem}")
    return normal


def evidence_dir_problem(value: str | None, *, checkout: str | None = None) -> str | None:
    """Why a stored evidence directory is not usable, or None when it is (or unset)."""
    try:
        parse_evidence_dir(value, repo_path=checkout)
    except RepoEnvironmentError as exc:
        return str(exc)
    return None


def usable_evidence_dir(value: str | None, *, checkout: str | None = None) -> str:
    """A stored evidence directory, checked again on read.

    ``mm repo set`` refuses a bad one, but a row written before that check (or a
    directory the repository has since started tracking) is still a stored value.
    Trusting it held back real work and let prune delete it, so an unusable value
    reads as unset: the default ``.mm-evidence``, which is mm's own. ``mm doctor``
    names the stored value so it can be fixed.
    """
    if evidence_dir_problem(value, checkout=checkout):
        return DEFAULT_EVIDENCE_DIR
    return parse_evidence_dir(value) or DEFAULT_EVIDENCE_DIR


def task_evidence_dir(
    conn: sqlite3.Connection,
    task_id: int | None,
    repo_row=None,
    *,
    checkout: str | None = None,
) -> str:
    """The evidence directory a task was dispatched with; the repository's otherwise.

    Every reader goes through here — the auto-commit, prune, ``mm receipt`` and
    ``mm review show`` — so a later change to the repository's setting never moves
    an existing task's receipts. The value is checked on read against ``checkout``
    (the task's worktree; the base clone when omitted).
    """
    recorded = store.get_task_env(conn, task_id, EVIDENCE_DIR_KEY) if task_id is not None else None
    value = recorded or (_cell(repo_row, "evidence_dir") if repo_row is not None else None)
    if checkout is None and repo_row is not None:
        checkout = _cell(repo_row, "local_path") or None
    return usable_evidence_dir(value, checkout=checkout)


def parse_source_line_ceiling(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        ceiling = int(value)
    except (TypeError, ValueError) as exc:
        raise RepoEnvironmentError(
            f"--source-line-ceiling wants a positive integer, got {value!r}"
        ) from exc
    if ceiling == 0:
        return None
    if ceiling < 1:
        raise RepoEnvironmentError(f"--source-line-ceiling wants a positive integer, got {ceiling}")
    return ceiling


def parse_url_template(value: str | None, option: str) -> str | None:
    """Validate the small, explicit template language used for task database URLs."""
    if value is None:
        return None
    template = value.strip()
    if not template:
        return None
    allowed = {"port", "name", "task_id"}
    try:
        fields = {
            field_name
            for _literal, field_name, _format_spec, _conversion in string.Formatter().parse(
                template
            )
            if field_name is not None
        }
    except ValueError as exc:
        raise RepoEnvironmentError(f"{option} is not a valid format template: {exc}") from exc
    unknown = fields - allowed
    if unknown:
        raise RepoEnvironmentError(
            f"{option} supports only {{port}}, {{name}}, and {{task_id}}; got "
            + ", ".join(sorted(unknown))
        )
    return template


@dataclass
class RepoEnvironment:
    """What a repository has declared about its environment, defaults filled in."""

    repo: str
    compose_stack: str | None = None
    db_port_base: int | None = None
    db_port_variable: str = DB_PORT_VARIABLE
    push_hook_runs_full_suite: bool = False
    local_gate: str | None = None
    full_suite_owner: str = DEFAULT_FULL_SUITE_OWNER
    evidence_dir: str = DEFAULT_EVIDENCE_DIR
    db_url_template: str | None = None
    test_db_url_template: str | None = None
    source_line_ceiling: int | None = None
    needs_elevated_localhost: bool = False
    #: The repository's own file-name patterns for the secret-file gates, after the
    #: config's (``!name`` exempts one). See :mod:`middle_manager.file_gate`.
    secret_names: tuple[str, ...] = ()

    @property
    def compose_file(self) -> str | None:
        """The compose file named, or None when the repository's default applies."""
        if not self.compose_stack or self.compose_stack == "yes":
            return None
        return self.compose_stack

    def describe(self) -> list[str]:
        """One line per fact, the way ``mm repo set <name>`` prints them."""
        if not self.compose_stack:
            stack = "none declared"
        else:
            stack = self.compose_file or "the repository's default compose file"
        port = (
            f"from {self.db_port_base} + task id, as {self.db_port_variable}"
            if self.db_port_base
            else "not assigned (set --db-port-base)"
        )
        return [
            f"compose stack: {stack}; database port {port}",
            "push hook runs the full suite: "
            + (
                "yes (workers stop at code-level gates; the harness pushes)"
                if self.push_hook_runs_full_suite
                else "no"
            ),
            "local gate: "
            + (self.local_gate or "not set (the worker's plan names one from the repo's rules)")
            + "; "
            f"full suite owner: {self.full_suite_owner}",
            f"evidence directory: {self.evidence_dir} (inside each worktree, excluded from git)",
            "database URL templates: "
            + (
                f"DATABASE_URL={self.db_url_template or 'not set'}, "
                f"TEST_DATABASE_URL={self.test_db_url_template or 'not set'}"
            ),
            f"source line ceiling: {self.source_line_ceiling or 'not set'}",
            "elevated localhost path: "
            + ("needed" if self.needs_elevated_localhost else "not set"),
            "secret-file names beyond the config's: "
            + (", ".join(self.secret_names) if self.secret_names else "none"),
        ]


def for_repo(row) -> RepoEnvironment:
    """A registered repository's environment, from its row. Unset reads as the default."""
    name = _cell(row, "name") or ""
    evidence = str(_cell(row, "evidence_dir") or "").strip()
    owner = str(_cell(row, "full_suite_owner") or "").strip()
    gate = str(_cell(row, "local_gate") or "").strip()
    stack = str(_cell(row, "compose_stack") or "").strip()
    base = _cell(row, "db_port_base")
    variable = str(_cell(row, "db_port_variable") or "").strip()
    db_url_template = str(_cell(row, "db_url_template") or "").strip()
    test_db_url_template = str(_cell(row, "test_db_url_template") or "").strip()
    source_line_ceiling = _cell(row, "source_line_ceiling")
    from middle_manager.file_gate import parse_names

    secret_names = parse_names(_cell(row, "secret_names"))
    return RepoEnvironment(
        secret_names=secret_names,
        repo=name,
        compose_stack=stack or None,
        db_port_base=int(base) if base else None,
        db_port_variable=variable or DB_PORT_VARIABLE,
        push_hook_runs_full_suite=bool(_cell(row, "push_hook_runs_full_suite")),
        local_gate=gate or None,
        full_suite_owner=owner or DEFAULT_FULL_SUITE_OWNER,
        evidence_dir=evidence.strip("/") or DEFAULT_EVIDENCE_DIR,
        db_url_template=db_url_template or None,
        test_db_url_template=test_db_url_template or None,
        source_line_ceiling=int(source_line_ceiling) if source_line_ceiling else None,
        needs_elevated_localhost=bool(_cell(row, "needs_elevated_localhost")),
    )


def set_fields(conn: sqlite3.Connection, name: str, **values) -> None:
    """Store the environment columns ``mm repo set`` passed. Only named ones change."""
    fields = {}
    for key, value in values.items():
        if key not in REPO_COLUMNS:
            raise RepoEnvironmentError(f"{key!r} is not an environment setting")
        if value is None:
            continue
        if key == "compose_stack":
            fields[key] = parse_compose_stack(value)
        elif key == "db_port_base":
            fields[key] = parse_port_base(value)
        elif key == "source_line_ceiling":
            fields[key] = parse_source_line_ceiling(value)
        elif key in ("push_hook_runs_full_suite", "needs_elevated_localhost"):
            parsed = parse_bool(value)
            fields[key] = 1 if parsed else None
        elif key in ("db_url_template", "test_db_url_template"):
            fields[key] = parse_url_template(value, "--" + key.replace("_", "-"))
        elif key == "secret_names":
            from middle_manager.file_gate import parse_names

            fields[key] = ",".join(parse_names(str(value))) or None
        elif key == "evidence_dir":
            row = store.get_repo(conn, name)
            fields[key] = parse_evidence_dir(
                value, repo_path=_cell(row, "local_path") if row is not None else None
            )
        else:
            fields[key] = str(value).strip() or None
    if fields:
        store.update_repo_fields(conn, name, **fields)


# --------------------------------------------------------------------------- #
# Per-task assignment
# --------------------------------------------------------------------------- #


def compose_project_for(task_id: int) -> str:
    """The per-task compose project: the shape teardown recognises as the task's own."""
    return f"task_{task_id}"


def derive_port(base: int | None, task_id: int) -> int | None:
    """A host port for this task: ``base + task_id``, wrapped back into range.

    Deterministic (same task, same port, every dispatch and every resume) and
    unique per task as long as fewer than ``65535 - base`` tasks are in flight
    at once, which is every machine this runs on.
    """
    if not base:
        return None
    span = MAX_PORT - base
    return base + (task_id % (span + 1))


@dataclass
class PreparedEnvironment:
    """What dispatch settled for one task, rendered and recorded."""

    block: str
    evidence_path: str
    compose_project: str | None = None
    db_port: int | None = None
    process_env: dict[str, str] | None = None


def task_cache_dir(task_id: int) -> Path:
    """Writable cache root private to one task's lint/type-checker processes."""
    return cache_dir() / "tasks" / str(task_id)


def _resolved_variables(
    env: RepoEnvironment,
    *,
    task_id: int,
    compose_project: str | None,
    db_port: int | None,
) -> dict[str, str]:
    variables: dict[str, str] = {}
    if compose_project:
        variables["COMPOSE_PROJECT_NAME"] = compose_project
        if db_port is not None:
            variables[env.db_port_variable] = str(db_port)
        values = {"port": db_port or "", "name": env.repo, "task_id": task_id}
        if env.db_url_template:
            variables["DATABASE_URL"] = env.db_url_template.format(**values)
        if env.test_db_url_template:
            variables["TEST_DATABASE_URL"] = env.test_db_url_template.format(**values)
    variables.update(
        {
            "UV_CACHE_DIR": str(uv_cache_dir()),
            "RUFF_CACHE_DIR": str(task_cache_dir(task_id) / "ruff"),
            "MYPY_CACHE_DIR": str(task_cache_dir(task_id) / "mypy"),
        }
    )
    return variables


def task_process_env(conn: sqlite3.Connection, repo_row, task_id: int) -> dict[str, str]:
    """Resolved values the supervisor and ``mm receipt`` put in a task process."""
    env = for_repo(repo_row)
    project = store.get_task_env(conn, task_id, compose.COMPOSE_PROJECT_KEY)
    raw_port = store.get_task_env(conn, task_id, DB_PORT_KEY)
    return _resolved_variables(
        env,
        task_id=task_id,
        compose_project=project if env.compose_stack else None,
        db_port=int(raw_port) if env.compose_stack and raw_port else None,
    )


def finish_instruction(task_id: int | str, ends_at: str) -> str:
    if ends_at == "review":
        return (
            f'stop at `mm progress {task_id} --phase review --note "..."`; do not call done. '
            "The manager reviews and delivers."
        )
    return f'finish with `mm progress {task_id} --phase done --note "..."`.'


def ensure_excluded(worktree: str | Path, evidence_dir: str) -> bool:
    """Add ``evidence_dir`` to the repository's ``info/exclude`` so it never ships.

    ``info/exclude`` lives in the common git dir, so one line covers the base clone
    and every worktree leased off it. Idempotent; a worktree git cannot read is
    left alone (the block still names the directory, and the auto-commit's own
    exclusion list holds it back regardless).
    """
    pattern = f"/{evidence_dir.strip('/')}/"
    try:
        proc = git_door.run(["rev-parse", "--git-path", "info/exclude"], cwd=str(worktree))
        if proc.returncode != 0 or not proc.stdout.strip():
            return False
        target = Path(proc.stdout.strip())
        if not target.is_absolute():
            target = Path(worktree) / target
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        if pattern in existing.splitlines():
            return True
        with target.open("a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(f"{pattern}\n")
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def prepare(
    conn: sqlite3.Connection,
    repo_row,
    *,
    task_id: int,
    worktree: str,
    branch: str | None,
    prior_attempt=None,
    ends_at: str = "done",
) -> PreparedEnvironment:
    """Settle the environment for a task at dispatch and render its block.

    A repository with a compose stack gets its project and port recorded on the
    task here (``source="dispatch"``), through the same keys ``mm task env set``
    writes and teardown reads. Nothing here raises for a repository that declared
    nothing: every task gets at least the evidence directory and the local/CI
    split.
    """
    env = for_repo(repo_row)
    project = port = None
    if env.compose_stack:
        project = compose.record_project(
            task_id, compose_project_for(task_id), source="dispatch", conn=conn
        )
        port = derive_port(env.db_port_base, task_id)
        if port is not None:
            store.set_task_env(conn, task_id, DB_PORT_KEY, str(port), source="dispatch")
    # The first dispatch fixes the task's evidence directory; a later fresh start
    # keeps it, so the receipts, the auto-commit and prune all agree on one place.
    own = task_evidence_dir(conn, task_id, repo_row, checkout=_existing(worktree))
    if store.get_task_env(conn, task_id, EVIDENCE_DIR_KEY) != own:
        store.set_task_env(conn, task_id, EVIDENCE_DIR_KEY, own, source="dispatch")
    ensure_excluded(worktree, own)
    evidence_path = str(Path(worktree) / own)
    process_env = _resolved_variables(env, task_id=task_id, compose_project=project, db_port=port)
    rules_line = None
    try:
        from middle_manager import repo_rules

        rules_line = repo_rules.brief_line(conn, repo_row)
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        # The rules line is a reference, never a reason a dispatch fails.
        rules_line = None
    block = render(
        env,
        task_id=task_id,
        evidence_path=evidence_path,
        compose_project=project,
        db_port=port,
        branch=branch,
        prior_attempt=prior_attempt,
        ends_at=ends_at,
        process_env=process_env,
        rules_line=rules_line,
    )
    return PreparedEnvironment(
        block=block,
        evidence_path=evidence_path,
        compose_project=project,
        db_port=port,
        process_env=process_env,
    )


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def render(
    env: RepoEnvironment,
    *,
    task_id: int,
    evidence_path: str,
    compose_project: str | None = None,
    db_port: int | None = None,
    branch: str | None = None,
    prior_attempt=None,
    ends_at: str = "done",
    process_env: dict[str, str] | None = None,
    rules_line: str | None = None,
) -> str:
    """The block itself. Markdown, one bullet per fact, no prose to drift.

    ``rules_line`` names the repository's own rule files as ``path@blob`` (issue
    #148), so the worker and the reviewers can tell if a rule moved under them.
    """
    lines = [f"## {HEADING}", ""]
    if prior_attempt is not None:
        # A re-dispatch: the worker hears how the last try ended before it starts,
        # not from a repo note mid-task (issue #79).
        where = (
            f" Its brief is at `{prior_attempt.brief_path}`." if prior_attempt.brief_path else ""
        )
        lines.append(
            f"- **Prior attempt: {prior_attempt.describe()}.**{where} Read why it ended before "
            "planning; do not repeat an approach that reason rules out, and say in your plan "
            "note what this attempt does differently."
        )
    lines.append(
        f"- **Evidence directory: `{evidence_path}/`** — inside your worktree and excluded "
        "from git. Receipts are `.txt` files. Create it with your own commands and write "
        "every receipt there (gate "
        "output, screenshots, dumps), then name the paths in your final progress report; "
        "your manager's review lists that directory for the reviewer. Never write receipts "
        "under `/private/tmp`: that path is not reachable from your shell, and tests "
        "never write receipts at all (they use `tmp_path`)."
    )
    # How to verify is the worker's call, from the repo's own rules, stated in its
    # plan note (issue #149). A recorded local gate is only a hint it may use.
    owner = "CI" if env.full_suite_owner.lower() == "ci" else env.full_suite_owner
    hint = (
        f"- **The repo's usual local check, if your plan uses it: `{env.local_gate}`.** "
        if env.local_gate
        else "- **How you verify comes from the repo's own rules; your plan note names it.** "
    )
    lines.append(
        hint + f"The full suite belongs to {owner}; do not run it here. A run that outlasts "
        "your tool timeout is killed part-way and leaves the database poisoned for the next run."
    )
    resolved = process_env or _resolved_variables(
        env, task_id=task_id, compose_project=compose_project, db_port=db_port
    )
    if env.local_gate:
        lines.append(_exact_gate_line(env.local_gate, resolved))
    if rules_line:
        lines.append(rules_line)
    if compose_project:
        port_text = (
            f" and host port **{db_port}** (`{env.db_port_variable}`)"
            if db_port is not None
            else ""
        )
        file_flag = f" -f {env.compose_file}" if env.compose_file else ""
        overrides = f"COMPOSE_PROJECT_NAME={compose_project}"
        pin = [f"COMPOSE_PROJECT_NAME={compose_project}"]
        if db_port is not None:
            overrides += f" {env.db_port_variable}={db_port}"
            pin.append(f"{env.db_port_variable}={db_port}")
        lines.append(
            f"- **Private database stack: compose project `{compose_project}`{port_text}.** "
            "This task owns that stack and nothing else; the shared container other "
            "worktrees use is not yours to start, stop, or recreate. Every `make` or "
            "`docker compose` call that touches the database carries these values:"
        )
        lines.append(f"    - `make <target> {overrides}` (make variable overrides);")
        lines.append(
            f"    - `docker compose -p {compose_project}{file_flag} up -d` "
            "(and the same `-p` on every other compose command);"
        )
        lines.append(
            "    - pin them in the worktree's root `.env` so anything that reads it agrees: "
            + ", ".join(f"`{line}`" for line in pin)
            + "."
        )
        lines.append(
            "  Never run `docker compose down` on any other project name. The harness takes "
            "this stack down when the task is delivered or closed."
        )
        if env.db_url_template or env.test_db_url_template:
            url_parts = [
                f"`{key}={value}`"
                for key, value in resolved.items()
                if key in ("DATABASE_URL", "TEST_DATABASE_URL")
            ]
            lines.append("- **Resolved database URLs:** " + ", ".join(url_parts) + ".")
        else:
            lines.append(
                "- **Database URL templates are not registered.** `DATABASE_URL` and "
                "`TEST_DATABASE_URL` are absent from the worker process."
            )
    if env.needs_elevated_localhost:
        lines.append(
            "- **Sandbox:** localhost database access and Git object writes may require the "
            "elevated execution path registered for this repository."
        )
    if env.source_line_ceiling:
        lines.append(
            f"- **Source ceiling:** no file you add or change may end above "
            f"{env.source_line_ceiling} lines (check with `wc -l <file>`). A file already above "
            "it at your base is not yours to split, but it must not grow."
        )
    if env.push_hook_runs_full_suite:
        target = f"`{branch}`" if branch else "your lease branch"
        ending = (
            "Stop at the code-level checks your plan names, commit, and "
            + finish_instruction(task_id, ends_at)
            if ends_at == "review"
            else "Stop at the code-level checks your plan names, commit, and file "
            f'your done report with `mm progress {task_id} --phase done --note "..."` naming the '
            "head SHA from `git rev-parse HEAD`."
        )
        delivery = (
            f"The manager reviews and delivers from {target}."
            if ends_at == "review"
            else f"The harness then pushes {target} on your behalf and records it."
        )
        lines.append(
            "- **Push hook: this repository's pre-push hook runs the full suite when the "
            f"branch is pushed, so do not run it yourself and do not push.** {ending} {delivery}"
        )
    elif ends_at == "review":
        lines.append(
            "- **Review handoff:** commit, do not push, and " + finish_instruction(task_id, ends_at)
        )
    return "\n".join(lines) + "\n"


def _exact_gate_line(gate: str, resolved: dict[str, str]) -> str:
    """The local gate as commands a worker can run exactly as written.

    The line used to prefix the gate with inline ``KEY=value`` assignments and
    keep its ``&&`` chain, which is the one form a Claude worker's command rules
    deny. Five of the twenty reflections after 2026-09-18 said so. Every one of
    those variables is already set in the worker's process (``spec.process_env``),
    so the line names them instead, and a chain becomes one command per step.
    """
    steps = [step.strip() for step in gate.split("&&") if step.strip()]
    if len(steps) > 1:
        numbered = " ".join(f"{n}. `{step}`" for n, step in enumerate(steps, start=1))
        line = (
            "- **Exact local check:** run each step as its own command, in order, and stop "
            f"at the first that fails: {numbered}"
        )
    else:
        line = f"- **Exact local check:** `{steps[0] if steps else gate}`"
    if resolved:
        values = ", ".join(f"`{key}={shlex.quote(value)}`" for key, value in resolved.items())
        line += f". Already set in your environment, so never type them inline: {values}"
    return line + "."


def _existing(worktree) -> str | None:
    return str(worktree) if worktree and Path(worktree).is_dir() else None


def evidence_path_for(
    conn: sqlite3.Connection, task_id: int, repo_row, worktree: str | None
) -> str | None:
    """Where this task's receipts are. None without a worktree.

    The task's recorded directory, never the repository's current setting: a
    receipt filed after the setting changed must land where the auto-commit
    holds it back.
    """
    if not worktree:
        return None
    own = task_evidence_dir(conn, task_id, repo_row, checkout=_existing(worktree))
    return str(Path(worktree) / own)
