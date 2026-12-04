"""Make the status line record the context figure, without replacing anyone's.

Claude Code hands the context figure (``context_window.remaining_percentage``) only
to the status line command, so ``mm context record`` has to run there. How
``mm setup`` gets it there depends on what the user already has:

- **A status line script that reads its input into a variable** (``input=$(cat)``):
  one line is added after that read, piping the same input to ``mm context
  record``. The script's own output is untouched, and the original is kept next to
  it as ``<script>.mm-backup`` first.
- **No status line anywhere:** ``statusLine`` is set to ``mm context statusline``
  in this installation's ``.claude/settings.local.json`` (machine-local), merged
  into whatever that file holds.
- **Anything else** (an inline command, a script that reads its input another way,
  a file that cannot be written): nothing is changed. Setup prints the one line to
  add by hand, and until then the hooks estimate the figure from the session
  transcript.

``inspect`` reports which of these holds without changing anything (``mm doctor``);
``install`` makes the change (``mm setup``). Nothing here ever overwrites a settings
file it cannot parse.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path

from middle_manager.paths import mm_home

#: Marks the added line, so a re-run finds it and never adds a second.
MARKER = "middle-manager: record the context left"
BACKUP_SUFFIX = ".mm-backup"

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_READ = re.compile(
    r"^\s*(?:(?:local|export|readonly|declare)\s+)?([A-Za-z_][A-Za-z0-9_]*)="
    r"""(["']?)\$\(\s*cat(?:\s+-)?\s*\)\2\s*(?:#.*)?$"""
)

# Statuses
RECORDING = "recording"  # the figure is recorded already
ADDED = "added"  # install added the line to the user's script
INSTALLED = "installed"  # install set mm's own status line (there was none)
MISSING = "missing"  # inspect: no status line; install would set mm's own
ADDABLE = "addable"  # inspect: a script install can add the line to
MANUAL = "manual"  # a status line mm will not edit; the user adds the line


@dataclass(frozen=True)
class StatusLine:
    status: str
    detail: str
    scope: str | None = None  # "local", "project" or "user"
    path: str | None = None  # the script or settings file in question
    backup: str | None = None
    line: str | None = None  # the line to add by hand, for MANUAL


def project_root() -> Path:
    """The installation's checkout: the directory holding ``.mm``."""
    return mm_home().parent


def launcher() -> Path:
    return project_root() / "bin" / "mm"


def claude_config_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override).expanduser() if override else Path.home() / ".claude"


def record_line(variable: str = "input") -> str:
    return (
        f"printf '%s' \"${variable}\" | {shlex.quote(str(launcher()))} context record "
        f">/dev/null 2>&1 || true  # {MARKER}"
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


def _uses_mm_status_line(command: str) -> bool:
    return "context statusline" in command and "mm" in command


def inspect() -> StatusLine:
    """What ``install`` would find, and do; changes nothing."""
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
    script = script_of(command)
    if script is None:
        return StatusLine(
            MANUAL,
            f"the {scope} status line ({command!r}) is not a shell script mm can add a line "
            "to; add the line below where it has read its input, or rely on the "
            "transcript estimate",
            scope,
            str(settings),
            line=record_line(),
        )
    try:
        lines = script.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    if any(MARKER in line for line in lines):
        return StatusLine(
            RECORDING, f"{script} records it ({scope} status line)", scope, str(script)
        )
    read = _read_variable(lines)
    if read is None or not os.access(script, os.W_OK):
        why = "reads its input in a way mm does not recognise" if read is None else "is read-only"
        return StatusLine(
            MANUAL,
            f"{script} {why}; add the line below after it reads its input (change "
            "`$input` to its variable), or rely on the transcript estimate",
            scope,
            str(script),
            line=record_line(read[1] if read else "input"),
        )
    return StatusLine(
        ADDABLE,
        f"`mm setup` adds one line to {script} after `{read[1]}=$(cat)` (a backup is kept)",
        scope,
        str(script),
    )


def install() -> StatusLine:
    """Make the status line record the figure; see the module docstring."""
    state = inspect()
    if state.status == MISSING:
        path = project_root() / ".claude" / "settings.local.json"
        data = _load(path)
        if data is None:
            return StatusLine(
                MANUAL,
                f"{path} is not a JSON object mm can merge into; it was left as it is. Set "
                f'"statusLine": {{"type": "command", "command": "{launcher()} context '
                'statusline"} there by hand',
                "local",
                str(path),
            )
        data["statusLine"] = {"type": "command", "command": f"{launcher()} context statusline"}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return StatusLine(
            INSTALLED,
            f"set mm's own status line (`mm context statusline`) in {path}",
            "local",
            str(path),
        )
    if state.status != ADDABLE or state.path is None:
        return state
    script = Path(state.path)
    text = script.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    read = _read_variable([line.rstrip("\n") for line in lines])
    assert read is not None  # inspect found it
    index, variable = read
    backup = script.with_name(script.name + BACKUP_SUFFIX)
    if not backup.exists():
        shutil.copy2(script, backup)
    indent = re.match(r"\s*", lines[index]).group(0)
    lines.insert(index + 1, f"{indent}{record_line(variable)}\n")
    if not lines[index].endswith("\n"):
        lines[index] += "\n"
    script.write_text("".join(lines), encoding="utf-8")
    return StatusLine(
        ADDED,
        f"added one line to {script} to record the context left (original kept as {backup})",
        state.scope,
        str(script),
        backup=str(backup),
    )
