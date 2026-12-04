"""Hermetic tests for the provider capability gate (fail-closed)."""

from __future__ import annotations

import json

from middle_manager.providers import capability


def _write(path, providers) -> str:
    path.write_text(json.dumps({"providers": providers}), encoding="utf-8")
    capability._load.cache_clear()
    return str(path)


def test_missing_file_is_all_false(tmp_path) -> None:
    caps = capability.capabilities_for("claude", path=str(tmp_path / "none.json"))
    assert all(v is False for v in caps.values())


def test_reads_recorded_flags(tmp_path) -> None:
    p = _write(
        tmp_path / "cap.json",
        {
            "claude": {
                "cli_version": "2.1.251",
                "capabilities": {
                    "resume_after_sigint_tool": True,
                    "resume_after_sigkill": True,
                    "session_survives_process_exit": True,
                },
            }
        },
    )
    caps = capability.capabilities_for("claude", path=p)
    assert caps["resume_after_sigint_tool"] is True
    assert caps["mid_process_steer"] is False  # absent -> false
    assert capability.allows_interrupt_steer("claude", path=p) is True


def test_version_drift_disables_record(tmp_path) -> None:
    p = _write(
        tmp_path / "cap.json",
        {
            "codex": {
                "cli_version": "0.150.1",
                "capabilities": {
                    "resume_after_sigint_tool": True,
                    "resume_after_sigkill": True,
                    "session_survives_process_exit": True,
                },
            }
        },
    )
    # A different installed version must not trust the old probe row.
    assert capability.allows_interrupt_steer("codex", cli_version="0.200.0", path=p) is False
    assert capability.allows_interrupt_steer("codex", cli_version="0.150.1", path=p) is True


def test_committed_matrix_matches_m0(tmp_path) -> None:
    # The committed matrix records the real M0 outcome for these versions.
    capability._load.cache_clear()
    assert capability.allows_interrupt_steer("claude", cli_version="2.1.251") is True
    assert capability.allows_interrupt_steer("codex", cli_version="0.150.1") is True
    # Codex is single-shot: mid-process steer stays false even so.
    assert capability.capabilities_for("codex")["mid_process_steer"] is False


def _write_local(tmp_path, monkeypatch, providers) -> None:
    """Point MM_HOME at a scratch dir and write the machine-local record there."""
    home = tmp_path / "mm-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MM_HOME", str(home))
    (home / "provider-capabilities.json").write_text(
        json.dumps({"providers": providers}), encoding="utf-8"
    )
    capability.clear_cache()


def test_local_record_overrides_tracked(tmp_path, monkeypatch) -> None:
    # The tracked record proves claude at 2.1.251; this machine runs 2.1.226.
    assert capability.allows_interrupt_steer("claude", cli_version="2.1.226") is False
    _write_local(
        tmp_path,
        monkeypatch,
        {
            "claude": {
                "cli_version": "2.1.226",
                "capabilities": {
                    "resume_after_sigint_tool": True,
                    "resume_after_sigkill": True,
                    "session_survives_process_exit": True,
                },
            }
        },
    )
    assert capability.allows_interrupt_steer("claude", cli_version="2.1.226") is True
    assert capability.recorded_version("claude") == "2.1.226"
    assert capability.record_source("claude") == capability.LOCAL


def test_local_override_is_per_provider(tmp_path, monkeypatch) -> None:
    # Probing only claude must not demote the tracked codex row to unproven.
    _write_local(
        tmp_path,
        monkeypatch,
        {"claude": {"cli_version": "2.1.226", "capabilities": {}}},
    )
    assert capability.record_source("claude") == capability.LOCAL
    assert capability.record_source("codex") == capability.TRACKED
    assert capability.allows_interrupt_steer("codex", cli_version="0.150.1") is True


def test_missing_local_record_falls_back_to_tracked(tmp_path, monkeypatch) -> None:
    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("MM_HOME", str(home))
    capability.clear_cache()
    assert capability.record_source("claude") == capability.TRACKED
    assert capability.allows_interrupt_steer("claude", cli_version="2.1.251") is True


def test_explicit_path_ignores_local_override(tmp_path, monkeypatch) -> None:
    # An explicit path means "exactly this file" — no override consulted.
    _write_local(
        tmp_path,
        monkeypatch,
        {
            "claude": {
                "cli_version": "9.9.9",
                "capabilities": {
                    "resume_after_sigint_tool": True,
                    "resume_after_sigkill": True,
                    "session_survives_process_exit": True,
                },
            }
        },
    )
    p = _write(tmp_path / "explicit.json", {"claude": {"cli_version": "1.0.0"}})
    assert capability.recorded_version("claude", path=p) == "1.0.0"
    assert capability.allows_interrupt_steer("claude", cli_version="9.9.9", path=p) is False


def test_unknown_provider_has_no_source(tmp_path, monkeypatch) -> None:
    home = tmp_path / "no-home"
    home.mkdir()
    monkeypatch.setenv("MM_HOME", str(home))
    capability.clear_cache()
    assert capability.record_source("nope") is None
    assert capability.recorded_version("nope") is None


def _proven(tmp_path, monkeypatch, version: str) -> None:
    """A local record proving interrupt steering for claude at ``version``."""
    local = tmp_path / "local.json"
    local.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {
                        "cli_version": version,
                        "capabilities": {
                            "resume_after_sigint_tool": True,
                            "resume_after_sigkill": True,
                            "session_survives_process_exit": True,
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(capability, "local_capabilities_path", lambda: local)
    capability._load.cache_clear()


def test_steering_falls_back_to_checkpoint_when_the_installed_cli_drifted(
    tmp_path, monkeypatch
) -> None:
    """C3: the adapter checks the record against the installed CLI. A probe made on
    another version no longer allows interrupt steering, as the docs promise."""
    from middle_manager.providers.claude import ClaudeAdapter

    _proven(tmp_path, monkeypatch, "2.1.251")
    monkeypatch.setattr(capability, "installed_version", lambda provider: "2.1.251")
    assert ClaudeAdapter().supports_interrupt_steer() is True

    monkeypatch.setattr(capability, "installed_version", lambda provider: "2.1.336")
    assert ClaudeAdapter().supports_interrupt_steer() is False
    assert capability.drift("claude") == {
        "provider": "claude",
        "recorded": "2.1.251",
        "installed": "2.1.336",
        "source": capability.LOCAL,
        "remedy": 'make probe ARGS="--provider claude"',
    }


def test_an_unreadable_version_is_drift_and_never_trusts_the_record(tmp_path, monkeypatch) -> None:
    """C3 review: a missing CLI, a timeout or output with no version fails closed."""
    from middle_manager.providers.claude import ClaudeAdapter

    _proven(tmp_path, monkeypatch, "2.1.251")
    monkeypatch.setattr(capability, "installed_version", lambda provider: None)
    entry = capability.drift("claude")
    assert entry is not None and entry["installed"] is None
    assert ClaudeAdapter().supports_interrupt_steer() is False
    assert ClaudeAdapter().supports_interrupt_steer(check_version=False) is True
    assert "can't be read" in capability.describe_drift(entry)


def test_a_reprobe_is_seen_without_a_restart(tmp_path, monkeypatch) -> None:
    """C3 review: the record is cached by file version, so a probe written while the
    supervisor runs is read on the next steer."""
    import os

    _proven(tmp_path, monkeypatch, "2.1.251")
    monkeypatch.setattr(capability, "installed_version", lambda provider: "2.1.336")
    assert capability.drift("claude") is not None

    # A probe rewrites the local record; nothing clears the cache.
    local = tmp_path / "local.json"
    before = local.stat().st_mtime_ns
    local.write_text(local.read_text().replace("2.1.251", "2.1.336"), encoding="utf-8")
    os.utime(local, ns=(before + 10**9, before + 10**9))
    assert capability.drift("claude") is None


def test_the_installed_version_is_asked_once_per_few_minutes(tmp_path, monkeypatch) -> None:
    """C3 re-review: every heartbeat tick and steer asks for the version, and each ask
    can take 10 s, so one process trusts an answer for a few minutes; a new record
    (a re-probe) asks again at once."""
    import os

    _proven(tmp_path, monkeypatch, "2.1.251")
    asked: list[str] = []

    def read(provider: str) -> str:
        asked.append(provider)
        return "2.1.336"

    clock = [1000.0]
    monkeypatch.setattr(capability, "_read_installed_version", read)
    monkeypatch.setattr(capability.time, "monotonic", lambda: clock[0])

    assert capability.installed_version("claude") == "2.1.336"
    assert capability.drift("claude") is not None
    assert asked == ["claude"]

    clock[0] += capability.VERSION_CACHE_SECONDS
    capability.installed_version("claude")
    assert asked == ["claude", "claude"]

    local = tmp_path / "local.json"
    before = local.stat().st_mtime_ns
    local.write_text(local.read_text().replace("2.1.251", "2.1.336"), encoding="utf-8")
    os.utime(local, ns=(before + 10**9, before + 10**9))
    assert capability.drift("claude") is None
    assert asked == ["claude", "claude", "claude"]


def test_drift_lines_name_one_remedy_and_codex_is_only_stale() -> None:
    """C3 review: one real remedy in every line; Codex never interrupt-steers, so its
    line says the record is stale rather than that steering falls back."""
    claude = capability.describe_drift(
        {
            "provider": "claude",
            "recorded": "1.0.0",
            "installed": "1.0.1",
            "remedy": capability.remedy("claude"),
        }
    )
    codex = capability.describe_drift(
        {
            "provider": "codex",
            "recorded": "0.1.0",
            "installed": "0.2.0",
            "remedy": capability.remedy("codex"),
        }
    )
    assert 'make probe ARGS="--provider claude"' in claude and "queues" in claude
    assert "stale" in codex and "steer" not in codex


def test_health_names_capability_drift(tmp_path, monkeypatch, capsys) -> None:
    """C3: `mm health` shows the DRIFT that only `mm doctor` used to show."""
    from middle_manager import health
    from middle_manager.cli import main

    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    _proven(tmp_path, monkeypatch, "2.1.251")
    monkeypatch.setattr(
        capability,
        "installed_version",
        lambda provider: "2.1.336" if provider == "claude" else None,
    )
    assert health.capability_drift()[0]["installed"] == "2.1.336"
    main(["health"])
    out = capsys.readouterr().out
    assert "capability drift: claude is 2.1.336" in out
    assert 'make probe ARGS="--provider claude"' in out


def test_the_heartbeat_names_drift_once_by_its_own_cursor(tmp_path, monkeypatch) -> None:
    """C3 re-review: drift is said like all heartbeat news, once per watch by its
    cursor, and again when it changes or clears; a look reports the drift that stands,
    and a manager session that starts while it stands is told at session start."""
    from middle_manager import health, hooks, watch
    from middle_manager.state import init_db

    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    _proven(tmp_path, monkeypatch, "2.1.251")
    version = {"claude": "2.1.336"}
    monkeypatch.setattr(capability, "installed_version", lambda provider: version.get(provider))
    monkeypatch.setattr(health, "_providers_in_use", lambda: ["claude"])
    conn = init_db()
    start = watch.max_event_id(conn)

    first = watch.tick(conn, since_event_id=start)
    assert len(first["capability"]) == 1 and "claude is 2.1.336" in first["capability"][0]
    assert "claude is 2.1.336" in watch.render(first)
    assert health.DRIFT_EVENT not in first["new_events"]
    assert watch.tick(conn, since_event_id=first["last_event_id"])["capability"] == []
    # A watch whose cursor never passed that line (it was never printed) still says it.
    assert watch.tick(conn, since_event_id=start)["capability"] == first["capability"]

    # A look reports the drift that stands and leaves no news behind.
    look = watch.tick(conn, since_event_id=first["last_event_id"], announce=False)
    assert "claude is 2.1.336" in look["capability"][0]
    assert watch.max_event_id(conn) == first["last_event_id"]

    # A manager session starting now is told while the drift stands.
    context = hooks.session_start_context(conn) or ""
    assert "claude is 2.1.336" in context and 'make probe ARGS="--provider claude"' in context

    version["claude"] = "2.1.400"
    changed = watch.tick(conn, since_event_id=first["last_event_id"])
    assert "2.1.400" in changed["capability"][0]

    version["claude"] = "2.1.251"
    cleared = watch.tick(conn, since_event_id=changed["last_event_id"])
    assert cleared["capability"] == [health.DRIFT_CLEARED]
    assert "Capability drift" not in (hooks.session_start_context(conn) or "")
