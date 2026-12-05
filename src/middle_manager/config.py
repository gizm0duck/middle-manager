"""Configuration model for Middle Manager (``.mm/config.toml``).

Holds the manager profile, the hard worker ceiling, cost posture, and standing
repository authority. The runtime enforces these; prompts never do. Validation
is fail-closed: an unusable config raises rather than silently degrading.

The control plane keeps zero runtime package dependencies, so TOML is read with
the stdlib ``tomllib`` and written with a small purpose-built serializer for the
known, flat-ish schema.
"""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from middle_manager.paths import config_path

REASONING_LEVELS = ("low", "medium", "high", "xhigh")
COST_POSTURES = ("lean", "balanced", "quality")
PROVIDERS = ("claude", "codex")
#: Permission modes a Claude worker may launch with. Never a bypass mode.
CLAUDE_PERMISSION_MODES = ("acceptEdits", "auto")
FORGES = ("github", "bitbucket")


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


# Model names are the harness's own aliases, so "opus" and "sonnet" always mean the
# newest Opus and Sonnet the installed Claude Code knows, with no release pinned here.
#: The model a worker gets when its task names none, per provider, when the
#: configuration does not say. Sonnet under an Opus ceiling: routine work runs on
#: the cheaper model and the router still sends heavy briefs up to Opus.
DEFAULT_WORKER_MODELS = {"claude": "sonnet"}


@dataclass
class ManagerProfile:
    provider: str = "claude"
    model: str = "opus"
    reasoning: str = "high"


@dataclass
class WorkerCeiling:
    provider: str = "claude"
    max_model: str = "opus"
    max_reasoning: str = "medium"
    # Defaults are independent of the ceiling: omitted task choices must resolve
    # deterministically instead of leaking through to a harness/account default.
    # Appended for positional-constructor compatibility with the original three
    # ceiling fields.
    default_model: str | None = None
    default_reasoning: str | None = None
    max_concurrent: int = 4


# The cap a config saved before ``max_concurrent`` existed ran with. Such a config
# keeps it on load, so raising the new-installation default never changes how many
# workers an existing installation runs at once.
LEGACY_MAX_CONCURRENT = 2


@dataclass
class Authority:
    clone_fetch: bool = True
    create_worktrees: bool = True
    commit: bool = True
    push_branches: bool = True
    open_pr: bool = True
    merge: bool = False  # merge stays off by default


#: The one thing every surface says when merge authority is off, which is the default:
#: the merge card, its next step, and `mm stack merge`'s refusal. Three different
#: remedies used to appear, one of them a command for the user to run.
MERGE_OFF = (
    "Merging is off: the user merges on the forge and the heartbeat records it, or "
    "tells the manager in their own words that it may merge from now on."
)


@dataclass
class ToolsPolicy:
    location: str = ".mm/tools"
    update: str = "explicit"  # explicit | manual


@dataclass
class AssessmentPolicy:
    """Cadence and bounds for proactive manager performance reviews."""

    enabled: bool = True
    completed_runs: int = 5
    max_days: int = 14
    cooldown_days: int = 7
    minimum_runs: int = 2
    failure_trigger_count: int = 2
    max_actions: int = 3


def default_claude_allowed_tools() -> list[str]:
    """The documented Claude worker tool profile.

    Claude Code only gives a worker a shell when it is launched with
    ``--allowedTools``. That list used to come *only* from
    ``MM_CLAUDE_ALLOWED_TOOLS`` in the supervisor's own environment and was
    persisted nowhere, so every ``mm supervisor serve`` had to export it first and
    a dispatch after a restart silently produced a worker with no shell
    (2026-09-02).

    This is the profile the Claude Code permission classifier accepted on
    2026-09-02, proved end to end by smoke task 77: progress reporting, uv and a
    commit (that smoke task also pushed; a worker's git now refuses a push, and one
    that goes around the refusal is seen at the end of the turn, see
    ``worker_push``). A broader list including ``rm``, ``gh`` and
    ``export`` was classifier-blocked, so it is deliberately absent — and workers
    never open PRs or push anyway.
    """
    from middle_manager.manager.launch import repo_root

    return [
        "Read",
        "Edit",
        "Write",
        "Glob",
        "Grep",
        "Bash(cd:*)",
        "Bash(git:*)",
        "Bash(uv:*)",
        "Bash(make:*)",
        "Bash(pytest:*)",
        "Bash(python:*)",
        "Bash(ruff:*)",
        f"Bash({os.path.join(repo_root(), 'bin', 'mm')}:*)",
        "Bash(./bin/mm:*)",
        "Bash(mm:*)",
        "Bash(ls:*)",
        "Bash(cat:*)",
        "Bash(mkdir:*)",
        "Bash(jq:*)",
        "Bash(pnpm:*)",
    ]


@dataclass
class ClaudeProfile:
    """Settings that shape a Claude worker's session."""

    allowed_tools: list[str] = field(default_factory=default_claude_allowed_tools)
    #: The `--permission-mode` a worker launches with. `acceptEdits` relies on
    #: `allowed_tools`; `auto` lets Claude Code's auto-mode reviewer approve each
    #: command instead. Use `auto` where a managed policy sets
    #: allowManagedPermissionRulesOnly: Claude Code then ignores `--allowedTools`
    #: outright, and under acceptEdits a headless worker is denied every command
    #: that isn't read-only, `git commit` and `mm progress` included (2026-11-18,
    #: Claude Code 2.1.327).
    permission_mode: str = "acceptEdits"


@dataclass
class HealthPolicy:
    """How long a worker may stay silent before it is flagged as possibly stuck."""

    quiet_minutes: int = 15
    # Minutes a worker may run before it is flagged for never having posted a plan.
    plan_minutes: int = 10
    # Finished task stacks still consume Docker networks and database ports.
    max_stale_stacks: int = 4
    #: The free disk space, in GB, a launch that creates or rebuilds a worktree
    #: needs. `MM_MIN_FREE_GB` on a single command overrides it for that launch.
    min_free_gb: float = 5.0
    #: How long one worker turn may run, counted from its launch, before the
    #: supervisor stops it (`worker_stopped`, resumable). Hours as a number, or a
    #: string such as "4h", "90m" or "45s"; 0 means the default (4 hours); "none"
    #: is the only way to ask for no limit. `mm dispatch --time-limit` sets one task's.
    turn_limit: float | str = "4h"


#: A worker turn's time limit when nothing else sets one.
DEFAULT_TURN_LIMIT_SECONDS = 4 * 3600.0
#: The one word that asks for no time limit on a worker turn.
NO_TURN_LIMIT = "none"
_LIMIT_UNITS = {"h": 3600.0, "m": 60.0, "min": 60.0, "s": 1.0}


def parse_turn_limit(
    value: object, *, default: float | None = DEFAULT_TURN_LIMIT_SECONDS
) -> float | None:
    """Seconds a worker turn may run, or None when ``value`` asks for no limit by name.

    A number is hours; a string is a number with an optional unit (``h``, ``m``,
    ``min`` or ``s``; hours when none is given). Zero, an empty string and a
    missing value all mean ``default``: 4 hours, unless the caller has a default
    of its own, as one task's limit falls back to the configured one. Only the
    word ``none`` turns the limit off: a hung worker holding a slot forever is
    the failure this exists for, so no other spelling (a negative number, "off")
    may mean "never".
    """
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ConfigError(f"a turn limit is a duration or {NO_TURN_LIMIT!r}, not {value!r}")
    if isinstance(value, int | float):
        number, unit = float(value), 3600.0
    elif isinstance(value, str):
        text = value.strip().lower()
        if text == NO_TURN_LIMIT:
            return None
        for suffix in sorted(_LIMIT_UNITS, key=len, reverse=True):
            if text.endswith(suffix):
                text, unit = text[: -len(suffix)].strip(), _LIMIT_UNITS[suffix]
                break
        else:
            unit = 3600.0
        try:
            number = float(text)
        except ValueError:
            number = math.nan
    else:
        raise ConfigError(f"a turn limit is a duration or {NO_TURN_LIMIT!r}, not {value!r}")
    if not math.isfinite(number) or number < 0:
        raise ConfigError(
            f"a turn limit is a duration such as '4h', '90m' or '45s' (0 means the default "
            f"of 4 hours), or {NO_TURN_LIMIT!r} for no limit; got {value!r}"
        )
    return number * unit if number else default


def describe_duration(seconds: float) -> str:
    """A turn limit in words: "4 h", "90 min", "45 s"."""
    if seconds >= 3600:
        return f"{round(seconds / 3600, 1):g} h"
    if seconds >= 60:
        return f"{round(seconds / 60, 1):g} min"
    return f"{round(seconds, 1):g} s"


def turn_limit_seconds() -> float | None:
    """The configured per-turn limit; the default when there is no usable config."""
    try:
        return parse_turn_limit(load_config().health.turn_limit)
    except (ConfigError, OSError, TypeError, ValueError):
        return DEFAULT_TURN_LIMIT_SECONDS


@dataclass
class UsagePolicy:
    """Advisory input-token ceilings; these report, they never stop work."""

    input_ceiling_per_task: int = 12_000_000
    input_ceiling_per_review: int = 3_000_000


@dataclass
class ForgePolicy:
    """Which code host delivery, the heartbeat and stack merges talk to.

    ``github`` (``gh``) is the default. ``bitbucket`` drives Atlassian's ``twg``
    CLI and is used only when set explicitly; ``twg_path`` pins the executable for
    processes whose ``PATH`` does not reach it. See :mod:`middle_manager.forge`.

    ``pr_recheck_minutes`` is how long the heartbeat lets an unchanged pull
    request's last look stand before it asks the forge again (a just-delivered one
    is asked about sooner). See :class:`middle_manager.watch.ForgeLooks`.
    """

    kind: str = "github"
    twg_path: str = ""
    pr_recheck_minutes: int = 5


#: The longest the heartbeat may let an unchanged pull request's last look stand.
MAX_PR_RECHECK_MINUTES = 60


#: The Command Center's default port on 127.0.0.1.
DEFAULT_APP_PORT = 7717


@dataclass
class AppPolicy:
    """The Command Center: the local web app the supervisor runs (see command_center/).

    ``port`` is on 127.0.0.1 only. ``check_minutes`` is how often the manager
    session is expected to check in (poll Slack, pick up the browser's requests);
    the app calls the session stale after two missed checks.
    """

    enabled: bool = True
    port: int = DEFAULT_APP_PORT
    check_minutes: int = 10


def default_secret_names() -> list[str]:
    from middle_manager.file_gate import DEFAULT_SECRET_NAMES

    return list(DEFAULT_SECRET_NAMES)


def default_max_file_bytes() -> int:
    from middle_manager.file_gate import DEFAULT_MAX_FILE_BYTES

    return DEFAULT_MAX_FILE_BYTES


@dataclass
class FilesPolicy:
    """Which added files the auto-commit holds back and an mm push refuses.

    ``secret_names`` are base-name patterns (last match wins, ``!`` exempts);
    ``max_file_bytes`` is the per-file cap. See :mod:`middle_manager.file_gate`.
    A repository adds or exempts names with ``mm repo set --secret-names``.
    """

    secret_names: list[str] = field(default_factory=default_secret_names)
    max_file_bytes: int = field(default_factory=default_max_file_bytes)


@dataclass
class ContextPolicy:
    """When the manager session is told its context is running low.

    ``save_at`` and ``pause_at`` are percentages of the context left, measured
    against the auto-compact window (what Claude Code's status line reports as
    ``remaining_percentage``). At ``save_at`` the manager starts no new work, lets
    in-flight work finish and hands off; at ``pause_at`` it makes the pickup final
    and asks peer sessions to hold their messages. ``window_tokens`` is the window
    used when the figure has to be estimated from the session transcript (no status
    line record); it overrides any other. 0 means ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``
    when it is set, else the window this session's own status line last reported,
    else what the transcript or the model name states. With none of those, 200,000
    tokens is assumed, and an assumed window gives only the save-early notice. See
    :mod:`middle_manager.context_window`.
    """

    save_at: int = 40
    pause_at: int = 15
    window_tokens: int = 0


@dataclass
class MMConfig:
    manager: ManagerProfile = field(default_factory=ManagerProfile)
    worker: WorkerCeiling = field(default_factory=WorkerCeiling)
    cost_posture: str = "lean"
    authority: Authority = field(default_factory=Authority)
    tools: ToolsPolicy = field(default_factory=ToolsPolicy)
    assessments: AssessmentPolicy = field(default_factory=AssessmentPolicy)
    health: HealthPolicy = field(default_factory=HealthPolicy)
    usage: UsagePolicy = field(default_factory=UsagePolicy)
    claude: ClaudeProfile = field(default_factory=ClaudeProfile)
    forge: ForgePolicy = field(default_factory=ForgePolicy)
    app: AppPolicy = field(default_factory=AppPolicy)
    files: FilesPolicy = field(default_factory=FilesPolicy)
    context: ContextPolicy = field(default_factory=ContextPolicy)

    def _fallback_worker_model(self) -> str:
        """The worker default when none is configured: the provider's usual default
        when it fits under the ceiling, otherwise the ceiling model itself."""
        from middle_manager.router import CeilingError, WorkerProfile, enforce_ceiling

        model = DEFAULT_WORKER_MODELS.get(self.worker.provider)
        if model is None:
            return self.worker.max_model
        try:
            enforce_ceiling(
                self, WorkerProfile(self.worker.provider, model, self.worker.max_reasoning)
            )
        except CeilingError:
            return self.worker.max_model
        return model

    def validate(self) -> None:
        if self.manager.provider not in PROVIDERS:
            raise ConfigError(f"manager.provider must be one of {PROVIDERS}")
        if self.worker.provider not in PROVIDERS:
            raise ConfigError(f"worker.provider must be one of {PROVIDERS}")
        if self.manager.reasoning not in REASONING_LEVELS:
            raise ConfigError(f"manager.reasoning must be one of {REASONING_LEVELS}")
        if self.worker.max_reasoning not in REASONING_LEVELS:
            raise ConfigError(f"worker.max_reasoning must be one of {REASONING_LEVELS}")
        if self.worker.default_model is None:
            self.worker.default_model = self._fallback_worker_model()
        if self.worker.default_reasoning is None:
            self.worker.default_reasoning = self.worker.max_reasoning
        if self.worker.default_reasoning not in REASONING_LEVELS:
            raise ConfigError(f"worker.default_reasoning must be one of {REASONING_LEVELS}")
        if self.cost_posture not in COST_POSTURES:
            raise ConfigError(f"cost_posture must be one of {COST_POSTURES}")
        for name in ("model",):
            if not getattr(self.manager, name):
                raise ConfigError(f"manager.{name} must be set")
        if not self.worker.max_model:
            raise ConfigError("worker.max_model must be set")
        if not self.worker.default_model:
            raise ConfigError("worker.default_model must be set")
        if (
            isinstance(self.worker.max_concurrent, bool)
            or not isinstance(self.worker.max_concurrent, int)
            or self.worker.max_concurrent < 1
        ):
            raise ConfigError("worker.max_concurrent must be a positive integer")
        # Import locally to keep config serialization independent while using the
        # router's one authoritative model/reasoning comparison.
        from middle_manager.router import CeilingError, WorkerProfile, enforce_ceiling

        try:
            enforce_ceiling(
                self,
                WorkerProfile(
                    self.worker.provider,
                    self.worker.default_model,
                    self.worker.default_reasoning,
                ),
            )
        except CeilingError as exc:
            raise ConfigError(f"worker default exceeds its ceiling: {exc}") from exc
        for name in (
            "completed_runs",
            "max_days",
            "cooldown_days",
            "minimum_runs",
            "failure_trigger_count",
            "max_actions",
        ):
            value = getattr(self.assessments, name)
            if value < 1:
                raise ConfigError(f"assessments.{name} must be at least 1")
        if self.assessments.minimum_runs > self.assessments.completed_runs:
            raise ConfigError("assessments.minimum_runs cannot exceed completed_runs")
        if self.assessments.max_actions > 3:
            raise ConfigError("assessments.max_actions cannot exceed 3")
        if self.health.quiet_minutes < 1:
            raise ConfigError("health.quiet_minutes must be at least 1")
        if self.health.plan_minutes < 1:
            raise ConfigError("health.plan_minutes must be at least 1")
        if self.health.max_stale_stacks < 0:
            raise ConfigError("health.max_stale_stacks must be zero or greater")
        if (
            isinstance(self.health.min_free_gb, bool)
            or not isinstance(self.health.min_free_gb, int | float)
            or not math.isfinite(self.health.min_free_gb)
            or self.health.min_free_gb < 0
        ):
            raise ConfigError("health.min_free_gb must be a finite number of GB, zero or greater")
        try:
            parse_turn_limit(self.health.turn_limit)
        except ConfigError as exc:
            raise ConfigError(f"health.turn_limit: {exc}") from exc
        for name in ("input_ceiling_per_task", "input_ceiling_per_review"):
            value = getattr(self.usage, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"usage.{name} must be a positive integer")
        if self.forge.kind not in FORGES:
            raise ConfigError(f"forge.kind must be one of {FORGES}")
        if not isinstance(self.forge.twg_path, str):
            raise ConfigError("forge.twg_path must be a path string (empty for PATH lookup)")
        if (
            isinstance(self.forge.pr_recheck_minutes, bool)
            or not isinstance(self.forge.pr_recheck_minutes, int)
            or not 1 <= self.forge.pr_recheck_minutes <= MAX_PR_RECHECK_MINUTES
        ):
            raise ConfigError(
                f"forge.pr_recheck_minutes must be a whole number of minutes from 1 to "
                f"{MAX_PR_RECHECK_MINUTES}; got {self.forge.pr_recheck_minutes!r} (a longer "
                "wait would leave a merge unrecorded that long)"
            )
        if (
            isinstance(self.app.port, bool)
            or not isinstance(self.app.port, int)
            or not 1 <= self.app.port <= 65535
        ):
            raise ConfigError("app.port must be a port number between 1 and 65535")
        if (
            isinstance(self.app.check_minutes, bool)
            or not isinstance(self.app.check_minutes, int)
            or self.app.check_minutes < 1
        ):
            raise ConfigError("app.check_minutes must be a positive number of minutes")
        if not isinstance(self.files.secret_names, list) or not all(
            isinstance(name, str) and name.strip() for name in self.files.secret_names
        ):
            raise ConfigError("files.secret_names must be a list of file-name patterns")
        if (
            isinstance(self.files.max_file_bytes, bool)
            or not isinstance(self.files.max_file_bytes, int)
            or self.files.max_file_bytes < 1
        ):
            raise ConfigError("files.max_file_bytes must be a positive number of bytes")
        for name in ("save_at", "pause_at", "window_tokens"):
            value = getattr(self.context, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError(f"context.{name} must be a whole number, zero or greater")
        if not 0 < self.context.pause_at < self.context.save_at < 100:
            raise ConfigError(
                "context thresholds must satisfy 0 < pause_at < save_at < 100 "
                f"(percent of context left); got save_at={self.context.save_at}, "
                f"pause_at={self.context.pause_at}"
            )
        if self.claude.permission_mode not in CLAUDE_PERMISSION_MODES:
            raise ConfigError(
                f"claude.permission_mode must be one of {list(CLAUDE_PERMISSION_MODES)}; "
                f"got {self.claude.permission_mode!r}"
            )
        if not isinstance(self.claude.allowed_tools, list):
            raise ConfigError("claude.allowed_tools must be a list of tool patterns")
        for pattern in self.claude.allowed_tools:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ConfigError(
                    f"claude.allowed_tools holds a bad entry {pattern!r}; each one is a Claude "
                    "Code tool pattern such as 'Read' or 'Bash(uv:*)'"
                )

    def to_dict(self) -> dict:
        data = {
            "manager": asdict(self.manager),
            "worker": asdict(self.worker),
            "cost_posture": self.cost_posture,
            "authority": asdict(self.authority),
            "tools": asdict(self.tools),
            "assessments": asdict(self.assessments),
            "health": asdict(self.health),
            "usage": asdict(self.usage),
            "claude": asdict(self.claude),
        }
        # Written only when it differs from the default, so a GitHub install's
        # config is exactly what it was before forges were configurable.
        if self.forge != ForgePolicy():
            forge = asdict(self.forge)
            # Likewise the re-check interval: a config that never set it stays as it was.
            if forge["pr_recheck_minutes"] == ForgePolicy().pr_recheck_minutes:
                del forge["pr_recheck_minutes"]
            data["forge"] = forge
        if self.app != AppPolicy():
            data["app"] = asdict(self.app)
        if self.files != FilesPolicy():
            data["files"] = asdict(self.files)
        if self.context != ContextPolicy():
            data["context"] = asdict(self.context)
        return data


#: Each table in the config file and the dataclass it loads into.
_SECTIONS: dict[str, type] = {
    "manager": ManagerProfile,
    "worker": WorkerCeiling,
    "authority": Authority,
    "tools": ToolsPolicy,
    "assessments": AssessmentPolicy,
    "health": HealthPolicy,
    "usage": UsagePolicy,
    "claude": ClaudeProfile,
    "forge": ForgePolicy,
    "app": AppPolicy,
    "files": FilesPolicy,
    "context": ContextPolicy,
}
_TOP_LEVEL = {"cost_posture", *_SECTIONS}


def unknown_keys(data: dict) -> list[str]:
    """Settings in ``data`` this version does not know, as ``table.key`` names.

    An update that renames or removes a setting leaves the old key behind in a file
    people are told not to hand-edit. Loading skips it and `mm doctor` names it,
    rather than every command refusing to start.
    """
    found: list[str] = []
    for key, value in data.items():
        if key not in _TOP_LEVEL:
            found.append(key)
        elif key in _SECTIONS and isinstance(value, dict):
            known = {f.name for f in fields(_SECTIONS[key])}
            found.extend(f"{key}.{name}" for name in value if name not in known)
    return found


def _known(section: str, data: dict) -> dict:
    table = data.get(section, {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{section}] must be a table of settings, not {table!r}")
    known = {f.name for f in fields(_SECTIONS[section])}
    return {k: v for k, v in table.items() if k in known}


def _from_dict(data: dict) -> MMConfig:
    worker = _known("worker", data)
    # A pre-defaults config inherits its former ceiling explicitly. That keeps old
    # custom-model configs loadable and deterministic without guessing a rank. A
    # config that names no ceiling gets the schema defaults, worker default included.
    if "max_model" in worker:
        worker.setdefault("default_model", worker["max_model"])
    if "max_reasoning" in worker:
        worker.setdefault("default_reasoning", worker["max_reasoning"])
    worker.setdefault("max_concurrent", LEGACY_MAX_CONCURRENT)
    cfg = MMConfig(
        manager=ManagerProfile(**_known("manager", data)),
        worker=WorkerCeiling(**worker),
        cost_posture=data.get("cost_posture", "lean"),
        authority=Authority(**_known("authority", data)),
        tools=ToolsPolicy(**_known("tools", data)),
        assessments=AssessmentPolicy(**_known("assessments", data)),
        health=HealthPolicy(**_known("health", data)),
        usage=UsagePolicy(**_known("usage", data)),
        claude=ClaudeProfile(**_known("claude", data)),
        forge=ForgePolicy(**_known("forge", data)),
        app=AppPolicy(**_known("app", data)),
        files=FilesPolicy(**_known("files", data)),
        context=ContextPolicy(**_known("context", data)),
    )
    return cfg


def load_config(path: Path | None = None, *, validate: bool = True) -> MMConfig:
    """Read the config. ``validate=False`` is for the commands that repair a field:
    they load an invalid config, change what they were asked to, and `save_config`
    validates the result before it writes."""
    p = path or config_path()
    if not p.exists():
        raise ConfigError(
            f"no config at {p}; run `mm setup` to create the manager profile and worker ceiling"
        )
    try:
        with open(p, "rb") as fh:
            data = tomllib.load(fh)
        cfg = _from_dict(data)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{p} is not valid TOML: {exc}") from exc
    except TypeError as exc:
        # A required setting is missing. Say which file, so `mm doctor` reports it
        # instead of crashing.
        raise ConfigError(f"{p} has a setting in a shape this version cannot read: {exc}") from exc
    if validate:
        cfg.validate()
    return cfg


def config_warnings(path: Path | None = None) -> list[str]:
    """Settings in the config file that loading skipped, for `mm doctor` to name."""
    p = path or config_path()
    try:
        with open(p, "rb") as fh:
            return unknown_keys(tomllib.load(fh))
    except (OSError, tomllib.TOMLDecodeError):
        return []


def merge_allowed() -> bool:
    """Is standing merge authority on? A missing or invalid config means no."""
    try:
        return load_config().authority.merge
    except ConfigError:
        return False


def default_worker_provider() -> str:
    """The provider a dispatch uses when the caller named none.

    It is the configured worker ceiling's provider — the same ceiling ``--model``
    and ``--reasoning`` are clamped to. It is deliberately never ``fake``: the
    dispatch ``--provider`` flag used to default to ``fake``, so a manager who
    omitted it on 2026-09-04 got a stub-writing worker that pushed a branch to a
    real GitHub remote within seconds (issue #49).

    With no readable config there is no ceiling to read, so this falls back to the
    schema default rather than guessing ``fake``; the dispatch then fails plainly
    at the ceiling check with "run `mm setup` first".
    """
    try:
        return load_config().worker.provider
    except ConfigError:
        return WorkerCeiling().provider


#: Set to ``off`` to keep the Command Center from starting whatever the config says.
#: The hermetic test suite sets it for every test home, so no supervisor a test
#: starts (in process or through the real CLI) ever binds the fixed port a
#: person's own Command Center uses.
APP_SWITCH_ENV = "MM_APP"


def app_policy() -> AppPolicy:
    """The Command Center settings.

    No config yet (a fresh install before `mm setup`) means the defaults, as
    always: the first start brings up the app. A config that exists but cannot be
    read or is invalid means the app is off: an unreadable config never opens a
    listener. ``MM_APP=off`` turns it off whatever the config says.
    """
    from dataclasses import replace

    try:
        policy = load_config().app if config_path().exists() else AppPolicy()
    except (ConfigError, OSError, TypeError, ValueError):
        policy = AppPolicy(enabled=False)
    if _app_switched_off():
        policy = replace(policy, enabled=False)
    return policy


def _app_switched_off() -> bool:
    return os.environ.get(APP_SWITCH_ENV, "").strip().lower() == "off"


def app_off_reason() -> str:
    """Why :func:`app_policy` says the Command Center is off, in a few words."""
    if _app_switched_off():
        return f"turned off by {APP_SWITCH_ENV}=off"
    try:
        if config_path().exists():
            load_config()
    except (ConfigError, OSError, TypeError, ValueError) as exc:
        return f"off while the config cannot be read ({exc}); `mm doctor` says what to fix"
    return "turned off in config ([app] enabled = false)"


def context_policy() -> ContextPolicy:
    """The low-context thresholds; the defaults when there is no usable config."""
    try:
        return load_config().context
    except (ConfigError, OSError, TypeError, ValueError):
        return ContextPolicy()


def save_config(cfg: MMConfig, path: Path | None = None) -> Path:
    cfg.validate()
    p = path or config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_dumps_toml(cfg.to_dict()), encoding="utf-8")
    return p


def _toml_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_value(value: object) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_toml_scalar(v) for v in value) + "]"
    return _toml_scalar(value)


def _dumps_toml(data: dict) -> str:
    """Serialize the known config shape: top-level scalars then [tables]."""
    lines: list[str] = []
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in data.items() if isinstance(v, dict)}
    for key, value in scalars.items():
        lines.append(f"{key} = {_toml_value(value)}")
    for table, values in tables.items():
        lines.append("")
        lines.append(f"[{table}]")
        for key, value in values.items():
            lines.append(f"{key} = {_toml_value(value)}")
    return "\n".join(lines) + "\n"
