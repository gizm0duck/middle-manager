"""Load the provider capability matrix and gate steering behavior.

Adapters consult this to decide whether they may offer mid-flight interrupt
steering (versus checkpoint-at-completion steering plus a fresh-session recovery
packet). Fail-closed: a missing file, provider, or flag reads as ``False``, and a
CLI whose version no longer matches the recorded probe is treated as unproven.

Two records feed the matrix:

* the tracked ``provider-capabilities.json`` at the repo root, which describes
  whatever CLI versions the maintainer probed; and
* a machine-local ``.mm/provider-capabilities.json``, written by a local probe
  run and gitignored with the rest of ``.mm``.

Precedence is **per provider**, not per file: a local probe of one provider
overrides only that provider and leaves the tracked rows for the others intact.
That matters because a machine can usually only probe the harnesses it actually
has installed, and a whole-file override would silently demote every provider it
could not reach to unproven.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from functools import lru_cache

import middle_manager
from middle_manager.paths import local_capabilities_path

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(middle_manager.__file__)))
_DEFAULT_PATH = os.path.join(_REPO_ROOT, "provider-capabilities.json")

TRACKED = "tracked"
LOCAL = "local"

_ALL_FLAGS = (
    "session_id_in_stream",
    "usage_in_stream",
    "resume_after_clean_exit",
    "session_survives_process_exit",
    "resume_after_sigint_model_turn",
    "resume_after_sigint_tool",
    "resume_after_sigkill",
    "worktree_resume",
    "duplicate_resume_ok",
    "mid_process_steer",
    "requires_resume_prompt",
    "orphan_tool_process",
)


@lru_cache(maxsize=16)
def _load_at(path: str, stamp: int) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("providers", {})
    except (ValueError, OSError):
        return {}


def _load(path: str) -> dict:
    """The providers in a record file, re-read whenever the file changes.

    Cached by modification time, not for the life of the process: a running
    supervisor sees a fresh probe (`make probe`) on its next steer, with no restart.
    """
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        return {}
    return _load_at(path, stamp)


_load.cache_clear = _load_at.cache_clear  # type: ignore[attr-defined]


def _resolve(provider: str, path: str | None) -> tuple[dict | None, str | None]:
    """Return ``(record, source)`` for a provider, local overriding tracked.

    An explicit ``path`` means the caller wants exactly that file, so no
    override is consulted. ``source`` is ``LOCAL``, ``TRACKED``, or ``None``
    when the provider is absent from both.
    """
    if path is not None:
        record = _load(path).get(provider)
        return record, (TRACKED if record else None)
    record = _load(str(local_capabilities_path())).get(provider)
    if record:
        return record, LOCAL
    record = _load(_DEFAULT_PATH).get(provider)
    return record, (TRACKED if record else None)


def capabilities_for(
    provider: str, cli_version: str | None = None, path: str | None = None
) -> dict[str, bool]:
    """Return the capability flags for a provider, all False if unproven.

    If ``cli_version`` is given and differs from the recorded probe version, the
    record is treated as not applicable (all flags False), since interrupt/resume
    behavior drifts across CLI versions.
    """
    record, _ = _resolve(provider, path)
    base = dict.fromkeys(_ALL_FLAGS, False)
    if not record:
        return base
    if cli_version is not None and record.get("cli_version") not in (None, cli_version):
        # Version drift: re-probe required before trusting the old record.
        return base
    caps = record.get("capabilities", {})
    for flag in _ALL_FLAGS:
        base[flag] = bool(caps.get(flag, False))
    return base


def allows_interrupt_steer(
    provider: str, cli_version: str | None = None, path: str | None = None
) -> bool:
    """True only when the provider/version proved resumable mid-work interrupts.

    Requires the strong proofs (a real in-progress tool interrupt and an
    uncatchable crash), not the racy model-turn timing alone.
    """
    caps = capabilities_for(provider, cli_version, path)
    return bool(
        caps["resume_after_sigint_tool"]
        and caps["resume_after_sigkill"]
        and caps["session_survives_process_exit"]
    )


def recorded_version(provider: str, path: str | None = None) -> str | None:
    record, _ = _resolve(provider, path)
    return record.get("cli_version") if record else None


def record_source(provider: str, path: str | None = None) -> str | None:
    """Which record answered for this provider: ``LOCAL``, ``TRACKED``, or None.

    ``mm doctor`` reports this so a drift line names the file the user would
    have to re-probe or update.
    """
    _, source = _resolve(provider, path)
    return source


_SEMVER = re.compile(r"\d+\.\d+\.\d+")


#: How long one process trusts an installed CLI's ``--version`` answer. Every heartbeat
#: tick and every steer asks, and each ask can take up to the 10 s timeout.
VERSION_CACHE_SECONDS = 300.0

_version_cache: dict[tuple[str, str | None], tuple[float, str | None]] = {}


def installed_version(provider: str) -> str | None:
    """The installed CLI's ``x.y.z`` version, or ``None`` when it can't be read.

    Cached per process for ``VERSION_CACHE_SECONDS``, and per recorded version: a
    probe that writes a new record asks the CLI again at once, so a re-probe after
    an update is never reported as drift from a stale answer.
    """
    key = (provider, recorded_version(provider))
    now = time.monotonic()
    hit = _version_cache.get(key)
    if hit is not None and now - hit[0] < VERSION_CACHE_SECONDS:
        return hit[1]
    version = _read_installed_version(provider)
    _version_cache[key] = (now, version)
    return version


def _read_installed_version(provider: str) -> str | None:
    if provider not in ("claude", "codex") or shutil.which(provider) is None:
        return None
    try:
        out = subprocess.run(
            [provider, "--version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = _SEMVER.search(out or "")
    return match.group(0) if match else None


def remedy(provider: str) -> str:
    """The one command that clears drift: re-probe the installed CLI into the local record."""
    return f'make probe ARGS="--provider {provider}"'


def drift(provider: str) -> dict | None:
    """The recorded probe and the installed CLI, when they disagree; else ``None``.

    The same comparison `mm doctor` prints. The runtime acts on it too: interrupt
    steering is off and `mm health`, the heartbeat and `mm steer` say so, because
    the recorded interrupt and resume proofs belong to another CLI version. An
    installed version that can't be read (no CLI, a timeout, output without a
    version) counts as drift: the record is never trusted on a guess.
    """
    recorded = recorded_version(provider)
    if recorded is None:
        return None
    installed = installed_version(provider)
    if installed == recorded:
        return None
    return {
        "provider": provider,
        "recorded": recorded,
        "installed": installed,
        "source": record_source(provider),
        "remedy": remedy(provider),
    }


def describe_drift(entry: dict) -> str:
    """One line for health, the heartbeat and doctor: what drifted and the one remedy."""
    provider = entry["provider"]
    installed = entry.get("installed")
    what = (
        f"{provider} is {installed}, the recorded probe is {entry['recorded']}"
        if installed
        else f"{provider}'s installed version can't be read, the recorded probe is "
        f"{entry['recorded']}"
    )
    if provider == "codex":
        # Codex never interrupt-steers, so nothing falls back: the record is just stale.
        effect = "its capability record is stale"
    else:
        effect = "`mm steer` queues until the turn ends instead of interrupting"
    return f"capability drift: {what}; {effect}. Re-probe with `{entry['remedy']}`"


def interrupt_steer_allowed(provider: str) -> bool:
    """Interrupt steering for the CLI actually installed, never for an older probe.

    Fail-closed: an installed version that can't be read is drift too.
    """
    installed = installed_version(provider)
    if installed is None:
        return False
    return allows_interrupt_steer(provider, cli_version=installed)


def clear_cache() -> None:
    """Drop the memoized file reads (after a probe writes a new record)."""
    _load.cache_clear()
