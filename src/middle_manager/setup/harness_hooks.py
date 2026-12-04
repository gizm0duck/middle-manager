"""The ``mm hook`` wiring each harness needs in this installation's checkout.

The repository ships the wiring: ``.claude/settings.json`` for Claude Code and
``.codex/hooks.json`` for Codex, so a pull brings new hooks to every installation.
``mm setup`` checks it with :func:`ensure` and adds any entry an older or edited file
lacks, merged into what is there; it never removes or rewrites an entry, and leaves
a file it cannot parse alone. ``mm doctor`` lists the result (:func:`status`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from middle_manager.paths import mm_home

_CLAUDE_MM = "./bin/mm"
_CODEX_MM = '"$(git rev-parse --show-toplevel)/bin/mm"'

#: Harness event -> the ``mm hook`` argument. Every event fires for every source
#: (SessionStart covers startup, resume, compact and clear) and every tool.
CLAUDE_EVENTS = {
    "SessionStart": "session-start",
    "Stop": "stop",
    "SessionEnd": "session-end",
    "PostToolUse": "post-tool-use",
    "UserPromptSubmit": "user-prompt-submit",
    "PreCompact": "pre-compact",
}
#: Codex has no status line, so its figure comes from the rollout's token counts;
#: its PreCompact output is not documented as compaction guidance, so it is not wired.
CODEX_EVENTS = {
    "SessionStart": "session-start",
    "Stop": "stop",
    "SessionEnd": "session-end",
    "PostToolUse": "post-tool-use",
    "UserPromptSubmit": "user-prompt-submit",
}


@dataclass(frozen=True)
class HookFile:
    harness: str
    path: Path
    events: dict[str, str]
    launcher: str

    def command(self, event: str) -> str:
        return f"{self.launcher} hook {self.events[event]}"


def hook_files() -> list[HookFile]:
    root = mm_home().parent
    return [
        HookFile("claude", root / ".claude" / "settings.json", CLAUDE_EVENTS, _CLAUDE_MM),
        HookFile("codex", root / ".codex" / "hooks.json", CODEX_EVENTS, _CODEX_MM),
    ]


def _wired(entries: object, argument: str) -> bool:
    """Whether any handler under one event runs ``mm hook <argument>``."""
    if not isinstance(entries, list):
        return False
    for entry in entries:
        handlers = entry.get("hooks") if isinstance(entry, dict) else None
        for handler in handlers if isinstance(handlers, list) else []:
            command = handler.get("command") if isinstance(handler, dict) else None
            if isinstance(command, str) and f"hook {argument}" in command and "mm" in command:
                return True
    return False


def _load(path: Path) -> dict | None:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def missing(hook_file: HookFile) -> list[str] | None:
    """The events ``hook_file`` does not wire to ``mm hook``; ``None`` if unreadable."""
    data = _load(hook_file.path)
    if data is None:
        return None
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    return [event for event, arg in hook_file.events.items() if not _wired(hooks.get(event), arg)]


def status() -> list[dict]:
    out = []
    for f in hook_files():
        gaps = missing(f)
        out.append(
            {
                "harness": f.harness,
                "path": str(f.path),
                "readable": gaps is not None,
                "missing": gaps or [],
                "wired": [e for e in f.events if gaps is not None and e not in gaps],
            }
        )
    return out


def ensure() -> list[dict]:
    """Add every missing ``mm hook`` entry; returns, per file, what was added."""
    results = []
    for f in hook_files():
        data = _load(f.path)
        gaps = missing(f)
        if data is None or gaps is None:
            results.append({"harness": f.harness, "path": str(f.path), "error": "unreadable"})
            continue
        if gaps:
            hooks = data.setdefault("hooks", {})
            if not isinstance(hooks, dict) or any(
                event in hooks and not isinstance(hooks[event], list) for event in gaps
            ):
                # A shape mm does not know: leave the file to its owner.
                results.append({"harness": f.harness, "path": str(f.path), "error": "unreadable"})
                continue
            for event in gaps:
                hooks.setdefault(event, []).append(
                    {"hooks": [{"type": "command", "command": f.command(event)}]}
                )
            f.path.parent.mkdir(parents=True, exist_ok=True)
            f.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        results.append({"harness": f.harness, "path": str(f.path), "added": gaps})
    return results
