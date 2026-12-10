"""Hermetic tests for discovery parsing and the scriptable setup flow."""

from __future__ import annotations

import threading
import time

import pytest

from middle_manager import cli
from middle_manager.config import (
    ConfigError,
    MMConfig,
    WorkerCeiling,
    config_warnings,
    load_config,
    save_config,
)
from middle_manager.paths import config_path
from middle_manager.setup import discovery, doctor, wizard


@pytest.fixture
def mm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_HOME", str(tmp_path / ".mm"))
    return tmp_path / ".mm"


def _fake_report(usable: list[str]):
    def make(name: str) -> dict:
        return {
            "name": name,
            "kind": "harness",
            "path": f"/usr/bin/{name}",
            "version": "1.0.0",
            "authenticated": name in usable,
            "available": name in usable,
            "detail": "",
        }

    return {
        "harnesses": [make("claude"), make("codex")],
        "requirements": [],
        "companions": [],
    }


def test_usable_harnesses_filters_unauthenticated() -> None:
    report = _fake_report(["claude"])
    assert discovery.usable_harnesses(report) == ["claude"]


def test_setup_non_interactive_writes_config(mm_home, monkeypatch) -> None:
    report = _fake_report(["claude", "codex"])
    monkeypatch.setattr(wizard, "discover", lambda: report)
    monkeypatch.setattr(wizard, "usable_harnesses", lambda r: discovery.usable_harnesses(r))
    cfg = wizard.run_setup(
        non_interactive=True,
        overrides={
            "manager_provider": "claude",
            "worker_provider": "codex",
            "worker_max_reasoning": "medium",
        },
    )
    assert cfg.manager.provider == "claude"
    assert cfg.worker.provider == "codex"
    # A new installation runs four workers at once unless told otherwise.
    assert cfg.worker.max_concurrent == 4
    # Persisted and reloadable.
    reloaded = load_config()
    assert reloaded.worker.provider == "codex"
    assert reloaded.worker.max_concurrent == 4


def test_new_installation_recommends_opus_manager_and_sonnet_workers(mm_home, monkeypatch) -> None:
    # Both harnesses signed in, and the user named neither: Claude runs the show,
    # workers stay on the same harness, Sonnet by default under an Opus ceiling.
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude", "codex"]))
    cfg = wizard.build_config({})
    assert (cfg.manager.provider, cfg.manager.model) == ("claude", "opus")
    assert cfg.worker.provider == "claude"
    assert cfg.worker.default_model == "sonnet"
    assert cfg.worker.max_model == "opus"


def test_codex_only_installation_keeps_codex_defaults(mm_home, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["codex"]))
    cfg = wizard.build_config({})
    assert (cfg.manager.provider, cfg.manager.model) == ("codex", "gpt-5-codex")
    assert cfg.worker.provider == "codex"
    assert cfg.worker.default_model == cfg.worker.max_model == "gpt-5-codex"


def test_interactive_setup_offers_the_recommendation_as_the_default(mm_home, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude", "codex"]))
    offered: dict[str, str] = {}

    def accept_default(prompt: str, options: list[str], default: str) -> str:
        offered[prompt] = default
        return default

    monkeypatch.setattr(wizard, "_choose", accept_default)
    cfg = wizard.run_setup()
    assert offered["Manager provider"] == "claude"
    assert offered["Worker provider"] == "claude"
    assert (cfg.manager.model, cfg.worker.default_model, cfg.worker.max_model) == (
        "opus",
        "sonnet",
        "opus",
    )


def test_setup_rejects_unusable_worker(mm_home, monkeypatch) -> None:
    report = _fake_report(["claude"])  # codex not authenticated
    monkeypatch.setattr(wizard, "discover", lambda: report)
    monkeypatch.setattr(wizard, "usable_harnesses", lambda r: discovery.usable_harnesses(r))
    with pytest.raises(ConfigError):
        wizard.build_config({"manager_provider": "claude", "worker_provider": "codex"})


def test_config_authority_toggles_merge(mm_home, monkeypatch) -> None:
    report = _fake_report(["claude", "codex"])
    monkeypatch.setattr(wizard, "discover", lambda: report)
    monkeypatch.setattr(wizard, "usable_harnesses", lambda r: discovery.usable_harnesses(r))
    wizard.run_setup(non_interactive=True, overrides={"manager_provider": "claude"})
    assert load_config().authority.merge is False
    wizard.config_authority({"merge": True})
    assert load_config().authority.merge is True


def test_merge_authority_turns_on_only_with_the_users_words(mm_home, capsys) -> None:
    """C7: the manager turns merge authority on only on the user's explicit words,
    recorded as a decision with the quote and date; without them it is refused."""
    from middle_manager.state import init_db

    save_config(MMConfig())

    assert cli.main(["config", "authority", "--allow-merge"]) == 2
    assert "own words" in capsys.readouterr().err
    assert load_config().authority.merge is False

    words = "you can merge your own PRs from now on"
    assert cli.main(["config", "authority", "--allow-merge", "--quote", words]) == 0
    assert load_config().authority.merge is True
    conn = init_db()
    row = conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["answer"], row["rationale"], row["scope"]) == ("yes", words, "global")
    assert row["created_at"]

    # `mm decision list` shows the quote and the date.
    capsys.readouterr()
    assert cli.main(["decision", "list"]) == 0
    listed = capsys.readouterr().out
    assert f'"{words}"' in listed and row["created_at"][:10] in listed

    # The handoff says merging is on, since when and in whose words.
    from middle_manager import handoff

    entry = handoff.collect(conn)["merge_authority"]
    assert handoff.merge_authority_line(entry) == (
        f'- Merge authority on since {row["created_at"][:10]}: "{words}"'
    )

    # Turning it off needs no quote, and supersedes the live "yes".
    assert cli.main(["config", "authority", "--no-allow-merge"]) == 0
    assert load_config().authority.merge is False
    live = conn.execute(
        "SELECT * FROM decisions WHERE superseded_by IS NULL ORDER BY id DESC"
    ).fetchall()
    assert [r["answer"] for r in live] == ["no"]
    assert handoff.collect(conn)["merge_authority"] is None


def test_the_merge_grant_is_recorded_before_the_config_is_saved(mm_home, monkeypatch) -> None:
    """C7 review: a failure recording the decision must not leave merging on with no
    record of who allowed it."""
    from middle_manager import decisions

    save_config(MMConfig())

    def broken(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(decisions, "record_decision", broken)
    with pytest.raises(RuntimeError):
        cli.main(["config", "authority", "--allow-merge", "--quote", "go ahead and merge"])
    assert load_config().authority.merge is False


def test_turning_merging_off_is_saved_even_if_the_record_fails(
    mm_home, monkeypatch, capsys
) -> None:
    """C7 re-review: turning merging off saves first, so a database error can never
    leave it on, and the command still succeeds and says the record failed."""
    from middle_manager import decisions

    save_config(MMConfig())
    assert cli.main(["config", "authority", "--allow-merge", "--quote", "merge away"]) == 0
    assert load_config().authority.merge is True
    capsys.readouterr()

    def broken(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(decisions, "record_decision", broken)
    assert cli.main(["config", "authority", "--no-allow-merge"]) == 0
    assert load_config().authority.merge is False
    out = capsys.readouterr()
    assert "merge authority: off" in out.out
    assert "recording that decision failed" in out.err and "database is locked" in out.err


def test_config_models_preserves_every_unrequested_setting(mm_home, monkeypatch) -> None:
    report = _fake_report(["claude", "codex"])
    monkeypatch.setattr(wizard, "discover", lambda: report)
    monkeypatch.setattr(wizard, "usable_harnesses", lambda r: discovery.usable_harnesses(r))
    cfg = MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 3))
    cfg.authority.merge = True
    cfg.authority.open_pr = False
    cfg.tools.location = "custom/tools"
    cfg.health.quiet_minutes = 27
    cfg.assessments.completed_runs = 9
    cfg.claude.allowed_tools = ["Read", "Bash(make:*)"]
    save_config(cfg)
    expected = cfg.to_dict()
    expected["manager"]["model"] = "sonnet"

    wizard.config_models({"manager_model": "sonnet"})

    assert load_config().to_dict() == expected


def test_config_models_leaves_invalid_existing_config_bytes_untouched(mm_home, monkeypatch) -> None:
    # Discovery is faked: the real one reads the machine's own harness logins.
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude", "codex"]))
    path = mm_home / "config.toml"
    path.parent.mkdir(parents=True)
    original = b"""cost_posture = "lean"
[manager]
provider = "codex"
model = "gpt-6-astra"
reasoning = "xhigh"
[worker]
provider = "codex"
max_model = "gpt-5.6-sol"
max_reasoning = "xhigh"
default_model = "gpt-5.6-sol"
default_reasoning = "high"
max_concurrent = 0
[authority]
merge = true
"""
    path.write_bytes(original)

    with pytest.raises(ConfigError, match="positive integer"):
        wizard.config_models({"manager_model": "gpt-6-astra"})

    assert path.read_bytes() == original


def test_config_models_cli_parses_worker_defaults_and_concurrency(monkeypatch, capsys) -> None:
    captured = {}
    cfg = MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "xhigh", "gpt-5.6-sol", "high", 4))

    def update(overrides):
        captured.update(overrides)
        return cfg

    monkeypatch.setattr(wizard, "config_models", update)
    assert (
        cli.main(
            [
                "config",
                "models",
                "--worker-default-model",
                "gpt-5.6-sol",
                "--worker-default-reasoning",
                "high",
                "--worker-max-concurrent",
                "4",
            ]
        )
        == 0
    )
    assert captured == {
        "worker_default_model": "gpt-5.6-sol",
        "worker_default_reasoning": "high",
        "worker_max_concurrent": 4,
    }
    assert "concurrency 4" in capsys.readouterr().out


def _installed_config() -> MMConfig:
    """An installation someone has tuned: none of these are setup's defaults."""
    cfg = MMConfig(worker=WorkerCeiling("claude", "opus", "high", "sonnet", "medium", 3))
    cfg.authority.merge = True
    cfg.health.quiet_minutes = 27
    cfg.claude.allowed_tools = ["Read", "Bash(make:*)"]
    cfg.forge.kind = "bitbucket"
    cfg.forge.twg_path = "/opt/twg"
    save_config(cfg)
    return cfg


def test_rerunning_setup_keeps_every_existing_setting(mm_home, monkeypatch) -> None:
    # The setup and update skills prescribe re-running setup as a repair. It used to
    # rebuild the config from defaults: back on GitHub, merge authority off, the tool
    # profile and the concurrency gone.
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    expected = _installed_config().to_dict()

    wizard.run_setup(non_interactive=True)
    assert load_config().to_dict() == expected

    def no_prompts(*_args):
        raise AssertionError("setup prompted on an installation that already has a config")

    monkeypatch.setattr(wizard, "_choose", no_prompts)
    wizard.run_setup()
    assert load_config().to_dict() == expected


def test_rerunning_setup_changes_only_the_flags_given(mm_home, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    expected = _installed_config().to_dict()
    expected["manager"]["reasoning"] = "medium"

    wizard.run_setup(non_interactive=True, overrides={"manager_reasoning": "medium"})

    assert load_config().to_dict() == expected


def test_setup_reset_rebuilds_from_defaults_and_keeps_the_old_file(mm_home, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    _installed_config()
    before = (mm_home / "config.toml").read_bytes()

    cfg = wizard.run_setup(non_interactive=True, reset=True)

    assert cfg.forge.kind == "github"
    assert cfg.authority.merge is False
    assert (mm_home / "config.toml.bak").read_bytes() == before


def _with_bad_reasoning() -> dict:
    """A tuned installation whose manager reasoning is a level that doesn't exist."""
    expected = _installed_config().to_dict()
    path = config_path()
    path.write_text(path.read_text().replace('reasoning = "high"', 'reasoning = "galaxy-brain"', 1))
    with pytest.raises(ConfigError):
        load_config()
    return expected


def test_setup_leaves_an_invalid_config_alone_and_names_the_way_out(mm_home, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    _with_bad_reasoning()
    original = config_path().read_bytes()

    with pytest.raises(ConfigError, match="mm setup --reset"):
        wizard.run_setup(non_interactive=True)

    assert config_path().read_bytes() == original


@pytest.mark.parametrize(
    "repair",
    [
        lambda: wizard.config_models({"manager_reasoning": "high"}),
        lambda: wizard.run_setup(non_interactive=True, overrides={"manager_reasoning": "high"}),
        lambda: cli.main(["config", "models", "--manager-reasoning", "high"]),
    ],
)
def test_the_named_repair_fixes_one_bad_value_and_keeps_everything_else(
    mm_home, monkeypatch, repair
) -> None:
    """D6 review: the error named `mm config ...` as the way out, but every one of
    those commands refused to load an invalid config, so only --reset worked."""
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    expected = _with_bad_reasoning()

    repair()

    assert load_config().to_dict() == expected


def test_another_config_command_repairs_an_invalid_file_it_does_not_own(mm_home) -> None:
    expected = _with_bad_reasoning()
    expected["manager"]["reasoning"] = "galaxy-brain"
    expected["health"]["quiet_minutes"] = 30

    # It may change its own field, but it may not save the bad one.
    assert cli.main(["config", "health", "--quiet-minutes", "30"]) == 1
    assert "galaxy-brain" in config_path().read_text()


@pytest.mark.integration
def test_an_unknown_setting_is_skipped_and_named_not_fatal(mm_home) -> None:
    """D6: an unknown key raised TypeError, which crashed `mm doctor`. An update that
    renames a setting leaves exactly this behind."""
    expected = _installed_config().to_dict()
    path = config_path()
    path.write_text(path.read_text() + "\n[retired]\nold = 1\n")
    path.write_text(path.read_text().replace("[authority]\n", "[authority]\nsurprise = 1\n", 1))

    assert load_config().to_dict() == expected
    assert config_warnings() == ["authority.surprise", "retired"]
    report = doctor.render_text(doctor.collect())
    assert "authority.surprise, retired" in report


def test_a_table_written_as_a_value_is_a_config_error(mm_home) -> None:
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(b'manager = "opus"\n')

    with pytest.raises(ConfigError, match=r"\[manager\] must be a table"):
        load_config()


def test_setup_cli_says_it_kept_the_config(mm_home, monkeypatch, capsys) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    _installed_config()

    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0

    out = capsys.readouterr().out
    assert "kept the existing config; changed: nothing" in out
    assert load_config().forge.kind == "bitbucket"


def _tool_bin(tmp_path, slow: str | None = None) -> str:
    """A PATH holding only stand-ins for every tool discovery probes; ``slow`` hangs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex", "git", "python3", "node", "gh", "uv"):
        script = bin_dir / name
        body = "exec /bin/sleep 30" if name == slow else f'echo "{name} version 1.2.3"'
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
    return str(bin_dir)


def test_doctor_probes_run_side_by_side(mm_home, tmp_path, monkeypatch) -> None:
    """One slow tool must not make `mm doctor` wait for each probe in turn."""
    monkeypatch.setenv("PATH", _tool_bin(tmp_path))
    lock = threading.Lock()
    running = [0, 0]  # now, most at once

    def run(argv, timeout=15.0):
        if "--version" in argv:
            with lock:
                running[0] += 1
                running[1] = max(running[1], running[0])
            time.sleep(0.3)
            with lock:
                running[0] -= 1
            return 0, f"{argv[0]} 1.0"
        return 0, "logged in"

    monkeypatch.setattr(discovery, "_run", run)
    report = discovery.discover()
    assert running[1] > 1, "the version probes ran one after another"
    assert [t["name"] for t in report["requirements"]] == ["git", "python3", "node", "gh", "uv"]
    assert [t["name"] for t in report["harnesses"]] == ["claude", "codex"]


@pytest.mark.integration
def test_a_hung_version_probe_times_out_on_its_own(mm_home, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", _tool_bin(tmp_path, slow="node"))
    monkeypatch.setattr(discovery, "VERSION_TIMEOUT_SECONDS", 3.0)
    started = time.monotonic()
    report = discovery.discover()
    elapsed = time.monotonic() - started
    found = {t["name"]: t for t in report["requirements"]}
    assert found["node"]["version"] is None and found["node"]["available"] is True
    assert found["uv"]["version"] == "uv version 1.2.3"
    assert elapsed < 15.0, f"the hung probe held discovery for {elapsed:.1f}s"
