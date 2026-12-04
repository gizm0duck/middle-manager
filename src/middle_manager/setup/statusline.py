"""Make the status line record the context figure, without taking over anyone's.

Claude Code hands the context figure (``context_window.remaining_percentage``) only
to the status line command, so ``mm context record`` has to run there. What
``mm setup`` does depends on what the user already has:

- **No status line at any level** (user, project or local settings): ``statusLine``
  is set to ``mm context statusline`` in this installation's
  ``.claude/settings.local.json`` (machine-local), merged into what that file holds.
  Only then: Claude Code's local setting wins over the user's, so setting it while
  the user has one would hide theirs in this project.
- **A status line already exists:** nothing is changed by default. A user's script
  serves every project on the machine, and it is theirs. The hooks estimate the
  figure from the session transcript, and ``mm doctor`` prints the exact line that
  would record it instead.
- **``mm setup --statusline``** opts in to editing the script: when it reads its input
  into a variable (``input=$(cat)``), one line is added after that read, and the
  original is kept as ``<script>.mm-backup`` first.

The added line is cheap and cannot hurt the status line: it filters in the shell,
starting ``mm`` only when the session's JSON names a directory inside this
installation, and then runs it in the background with its output discarded. Each
installation's line is tagged with that installation's path, so two installations on
one machine each add their own and neither mistakes the other's for its own.

``inspect`` reports which case holds without changing anything (``mm doctor``);
``install`` makes the change (``mm setup``). Nothing here overwrites a settings file
it cannot parse, and a file it cannot write is named and left as it was. The
installation's checkout is the folder ``bin/mm`` is in, found from the package's
location, and ``install`` writes nothing when that is the user's home folder (see
``harness_hooks.setup_root``).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path

from middle_manager.paths import checkout

#: Starts the comment that tags an added line; the installation's path follows it.
MARKER = "middle-manager: record the context left for"
BACKUP_SUFFIX = ".mm-backup"

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_READ = re.compile(
    r"^\s*(?:(?:local|export|readonly|declare)\s+)?([A-Za-z_][A-Za-z0-9_]*)="
    r"""(["']?)\$\(\s*cat(?:\s+-)?\s*\)\2\s*(?:#.*)?$"""
)

# Statuses
RECORDING = "recording"  # this installation's figure is recorded already
ADDED = "added"  # install added this installation's line to the script
INSTALLED = "installed"  # install set mm's own status line (there was none)
MISSING = "missing"  # inspect: no status line anywhere; setup sets mm's own
ADDABLE = "addable"  # a script `mm setup --statusline` can add the line to
MANUAL = "manual"  # a status line mm will not edit; the user adds the line


@dataclass(frozen=True)
class StatusLine:
    status: str
    detail: str
    scope: str | None = None  # "local", "project" or "user"
    path: str | None = None  # the script or settings file in question
    backup: str | None = None
    line: str | None = None  # the line that would record the figure, to add by hand

    @property
    def recording(self) -> bool:
        """Whether this installation's figure is recorded by the status line."""
        return self.status in (RECORDING, ADDED, INSTALLED)


def project_root() -> Path:
    """The installation's checkout: the folder ``bin/mm`` is in (never ``MM_HOME``'s)."""
    return checkout()


def launcher() -> Path:
    return project_root() / "bin" / "mm"


def claude_config_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override).expanduser() if override else Path.home() / ".claude"


def tag() -> str:
    """The comment that ends this installation's line."""
    return f"# {MARKER} {project_root()}"


def record_line(variable: str = "input") -> str:
    """The one line that records the figure for this installation.

    The ``case`` is the shell-side filter: the status line JSON names the session's
    directories as quoted strings, so ``mm`` starts only when one is this
    installation's root or under it. ``mm context record`` checks the same thing
    exactly. The ``( ... &)`` puts it in the background with its output discarded,
    so it can neither fail nor delay the status line.
    """
    root = str(project_root())
    exact = shlex.quote(f'"{root}"')
    under = shlex.quote(f'"{root}/')
    return (
        f'case "${variable}" in *{exact}*|*{under}*) '
        f"(printf '%s' \"${variable}\" | {shlex.quote(str(launcher()))} context record "
        f">/dev/null 2>&1 &) ;; esac  {tag()}"
    )


def _settings_files() -> list[tuple[str, Path]]:
    """Where a ``statusLine`` can come from, highest precedence first."""
    root = project_root()
    return [
        ("local", root / ".claude" / "settings.local.json"),
        ("project", root / ".claude" / "settings.json"),
        ("user", claude_config_dir() / "settings.json"),
    ]


def _load(path: Path) -> dict | None:
    """The settings file's object; ``{}`` when it does not exist; ``None`` when unreadable."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _effective() -> tuple[str, Path, str] | None:
    for scope, path in _settings_files():
        data = _load(path) or {}
        line = data.get("statusLine")
        command = line.get("command") if isinstance(line, dict) else None
        if isinstance(command, str) and command.strip():
            return scope, path, command
    return None


def _expand(token: str) -> str:
    home = str(Path.home())
    if token.startswith("~/"):
        token = home + token[1:]
    return token.replace("${HOME}", home).replace("$HOME", home)


def script_of(command: str) -> Path | None:
    """The shell script a status line command runs, when it plainly runs one."""
    try:
        tokens = [_expand(t) for t in shlex.split(command)]
    except ValueError:
        return None
    if not tokens:
        return None
    candidate: str | None = None
    if Path(tokens[0]).name in _SHELLS:
        rest = [t for t in tokens[1:] if not t.startswith("-")]
        candidate = rest[0] if rest else None
    elif len(tokens) == 1 or all(not t.startswith("-") for t in tokens[1:]):
        candidate = tokens[0]
    if not candidate:
        return None
    path = Path(candidate)
    if not path.is_absolute():
        path = project_root() / path
    try:
        path = path.resolve()
    except OSError:
        return None
    if not path.is_file():
        return None
    try:
        head = path.read_text(encoding="utf-8").splitlines()[:1]
    except (OSError, UnicodeDecodeError):
        return None
    shebang = head[0] if head else ""
    if path.suffix in (".sh", ".bash", ".zsh") or (
        shebang.startswith("#!") and any(s in shebang for s in _SHELLS)
    ):
        return path
    return None


def _read_variable(lines: list[str]) -> tuple[int, str] | None:
    for i, line in enumerate(lines):
        m = _READ.match(line)
        if m:
            return i, m.group(1)
    return None


def _has_own_line(lines: list[str]) -> bool:
    mine = tag()
    return any(line.rstrip().endswith(mine) for line in lines)


def _uses_mm_status_line(command: str) -> bool:
    return command.strip() == _own_command()


_ESTIMATE = "the figure is estimated from the session transcript"


def inspect() -> StatusLine:
    """What holds for this installation, and what ``install`` would do; changes nothing."""
    found = _effective()
    if found is None:
        return StatusLine(
            MISSING,
            "no status line is set; `mm setup` sets mm's own (`mm context statusline`) in "
            ".claude/settings.local.json",
        )
    scope, settings, command = found
    if _uses_mm_status_line(command):
        return StatusLine(
            RECORDING, f"mm's own status line ({scope} settings)", scope, str(settings)
        )
    if "context statusline" in command:
        return StatusLine(
            MANUAL,
            f"the {scope} status line is another Middle Manager installation's "
            f"({command!r}); {_ESTIMATE} here. To record it exactly, point a status line "
            "of your own at this installation, or add this line to a script status line:",
            scope,
            str(settings),
            line=record_line(),
        )
    script = script_of(command)
    if script is None:
        return StatusLine(
            MANUAL,
            f"the {scope} status line ({command!r}) is not a shell script mm can add a "
            f"line to; {_ESTIMATE}. To record it exactly, add this line where it has read "
            "its input (change `$input` to its variable):",
            scope,
            str(settings),
            line=record_line(),
        )
    try:
        lines = script.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    if _has_own_line(lines):
        return StatusLine(
            RECORDING, f"{script} records it ({scope} status line)", scope, str(script)
        )
    read = _read_variable(lines)
    if read is None or not os.access(script, os.W_OK):
        why = "reads its input in a way mm does not recognise" if read is None else "is read-only"
        return StatusLine(
            MANUAL,
            f"{script} {why}; {_ESTIMATE}. To record it exactly, add this line after it "
            "reads its input (change `$input` to its variable):",
            scope,
            str(script),
            line=record_line(read[1] if read else "input"),
        )
    return StatusLine(
        ADDABLE,
        f"your {scope} status line ({script}) is left as it is; {_ESTIMATE}. To record it "
        f"exactly, run `mm setup --statusline` (adds this line after `{read[1]}=$(cat)`, "
        "keeping a backup) or add it yourself:",
        scope,
        str(script),
        line=record_line(read[1]),
    )


def install(*, edit_script: bool = False) -> StatusLine:
    """Set mm's own status line when there is none; edit a script only on request.

    Writes nothing outside the checkout ``setup_root`` accepts, and a file it cannot
    write is named and left as it was.
    """
    from middle_manager.setup.harness_hooks import setup_root

    root, why = setup_root()
    if root is None:
        return StatusLine(MANUAL, f"not set up: {why}")
    state = inspect()
    if state.status == MISSING:
        path = project_root() / ".claude" / "settings.local.json"
        data = _load(path)
        if data is None:
            return StatusLine(
                MANUAL,
                f"{path} is not a JSON object mm can merge into; it was left as it is and "
                f"{_ESTIMATE}. Set this there by hand:",
                "local",
                str(path),
                line=json.dumps({"statusLine": {"type": "command", "command": _own_command()}}),
            )
        data["statusLine"] = {"type": "command", "command": _own_command()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            return StatusLine(
                MANUAL,
                f"could not write {path} ({exc.strerror or exc}); it was left as it is and "
                f"{_ESTIMATE}. Set this there by hand:",
                "local",
                str(path),
                line=json.dumps({"statusLine": {"type": "command", "command": _own_command()}}),
            )
        return StatusLine(
            INSTALLED,
            f"set mm's own status line (`mm context statusline`) in {path}",
            "local",
            str(path),
        )
    if state.status != ADDABLE or state.path is None or not edit_script:
        return state
    script = Path(state.path)
    lines = script.read_text(encoding="utf-8").splitlines(keepends=True)
    read = _read_variable([line.rstrip("\n") for line in lines])
    assert read is not None  # inspect found it
    index, variable = read
    backup = script.with_name(script.name + BACKUP_SUFFIX)
    if not lines[index].endswith("\n"):
        lines[index] += "\n"
    indent = re.match(r"\s*", lines[index]).group(0)
    added = record_line(variable)
    lines.insert(index + 1, f"{indent}{added}\n")
    try:
        if not backup.exists():
            shutil.copy2(script, backup)
        script.write_text("".join(lines), encoding="utf-8")
    except OSError as exc:
        return StatusLine(
            MANUAL,
            f"could not write {exc.filename or script} ({exc.strerror or exc}); {script} was "
            f"left as it is and {_ESTIMATE}. To record it exactly, add this line after "
            f"`{variable}=$(cat)`:",
            state.scope,
            str(script),
            line=added,
        )
    return StatusLine(
        ADDED,
        f"added one line to {script} after `{variable}=$(cat)` to record the context left "
        f"(the original is kept as {backup}):",
        state.scope,
        str(script),
        backup=str(backup),
        line=added,
    )


def _own_command() -> str:
    return f"{shlex.quote(str(launcher()))} context statusline"
