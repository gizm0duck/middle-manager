"""Environment discovery for setup, config, and doctor.

Probes installed executables, versions, and authentication state. Only detected,
authenticated harnesses may be selected as manager or worker; unavailable ones
remain visible with a repair hint but cannot be chosen.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from functools import partial

from middle_manager.paths import tools_bin_dir


@dataclass
class Tool:
    name: str
    kind: str  # "harness" | "requirement" | "companion"
    path: str | None
    version: str | None
    authenticated: bool | None  # None when auth does not apply
    available: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _run(argv: list[str], timeout: float = 15.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _which(name: str) -> str | None:
    return shutil.which(name)


#: How long one ``--version`` probe may take. Each probe has its own, and they run
#: side by side, so one slow tool costs this much once, not once per tool after it.
VERSION_TIMEOUT_SECONDS = 10.0


def _version(argv: list[str]) -> str | None:
    code, out = _run(argv, timeout=VERSION_TIMEOUT_SECONDS)
    if code != 0 or not out.strip():
        return None
    return out.strip().splitlines()[0].strip()


def detect_claude() -> Tool:
    path = _which("claude")
    if not path:
        return Tool(
            "claude",
            "harness",
            None,
            None,
            None,
            False,
            "not installed; install Claude Code, then `claude auth login`",
        )
    version = _version(["claude", "--version"])
    code, out = _run(["claude", "auth", "status", "--text"])
    authed = code == 0
    detail = "" if authed else "run `claude auth login`"
    return Tool("claude", "harness", path, version, authed, authed, detail)


def detect_codex() -> Tool:
    path = _which("codex")
    if not path:
        return Tool(
            "codex",
            "harness",
            None,
            None,
            None,
            False,
            "not installed; install the Codex CLI and sign in",
        )
    version = _version(["codex", "--version"])
    code, out = _run(["codex", "login", "status"])
    authed = code == 0 and "logged in" in out.lower()
    detail = "" if authed else "run `codex login`"
    return Tool("codex", "harness", path, version, authed, authed, detail)


def detect_requirement(name: str, version_argv: list[str], hint: str) -> Tool:
    path = _which(name)
    if not path:
        return Tool(name, "requirement", None, None, None, False, hint)
    version = _version(version_argv)
    return Tool(name, "requirement", path, version, None, True)


def detect_companion(name: str) -> Tool:
    """Report a companion, preferring the copy provisioned under .mm/tools/bin."""
    from middle_manager.companions import companion_bin

    path = companion_bin(name)
    if not path:
        return Tool(
            name,
            "companion",
            None,
            None,
            None,
            False,
            "optional; install with `mm tools install`",
        )
    managed = str(tools_bin_dir()) in path
    detail = "managed (.mm/tools)" if managed else "on PATH"
    return Tool(name, "companion", path, _version([path, "--version"]), None, True, detail)


def detect_twg() -> Tool:
    """The TWG CLI, resolved as the Bitbucket forge resolves it: config, PATH, ~/.local/bin."""
    from middle_manager import forge

    path = forge.twg_bin()
    if not path:
        return Tool("twg", "requirement", None, None, None, False, forge.INSTALL_HINT)
    return Tool("twg", "requirement", path, _version([path, "--version"]), None, True)


def _forge_requirement() -> Tool:
    """The forge CLI this install delivers through: ``gh``, or ``twg`` when set to Bitbucket."""
    from middle_manager import forge

    if forge.is_bitbucket():
        return detect_twg()
    return detect_requirement("gh", ["gh", "--version"], "install the GitHub CLI")


def discover() -> dict[str, list[dict]]:
    """Every harness, requirement and companion, probed side by side.

    The probes are independent processes, so they run at once, each under its own
    timeout: `mm doctor` takes about as long as its slowest probe rather than the
    sum of all of them. The report keeps its order.
    """
    probes: dict[str, list[Callable[[], Tool]]] = {
        "harnesses": [detect_claude, detect_codex],
        "requirements": [
            partial(detect_requirement, "git", ["git", "--version"], "install Git"),
            partial(
                detect_requirement, "python3", ["python3", "--version"], "install Python 3.12+"
            ),
            partial(detect_requirement, "node", ["node", "--version"], "install Node 22+"),
            _forge_requirement,
            partial(detect_requirement, "uv", ["uv", "--version"], "install uv"),
        ],
        "companions": [
            partial(detect_companion, "treehouse"),
            partial(detect_companion, "gh-axi"),
            partial(detect_companion, "lavish-axi"),
        ],
    }
    count = sum(len(group) for group in probes.values())
    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = {kind: [pool.submit(probe) for probe in group] for kind, group in probes.items()}
        found = {kind: [f.result() for f in group] for kind, group in futures.items()}
    harnesses, requirements, companions = (
        found["harnesses"],
        found["requirements"],
        found["companions"],
    )
    return {
        "harnesses": [t.to_dict() for t in harnesses],
        "requirements": [t.to_dict() for t in requirements],
        "companions": [t.to_dict() for t in companions],
    }


def usable_harnesses(report: dict[str, list[dict]]) -> list[str]:
    return [h["name"] for h in report["harnesses"] if h["available"]]
