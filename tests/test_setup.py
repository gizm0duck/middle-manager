"""Hermetic tests for discovery parsing and the scriptable setup flow."""

from __future__ import annotations

import pytest

from middle_manager import cli
from middle_manager.config import ConfigError, MMConfig, WorkerCeiling, load_config, save_config
from middle_manager.setup import discovery, wizard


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


def test_config_models_leaves_invalid_existing_config_bytes_untouched(mm_home) -> None:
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


def test_setup_leaves_an_invalid_config_alone_and_names_the_way_out(mm_home, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    path = mm_home / "config.toml"
    path.parent.mkdir(parents=True)
    original = b'cost_posture = "lean"\n[authority]\nmerge = true\nsurprise = 1\n'
    path.write_bytes(original)

    with pytest.raises(ConfigError, match="mm setup --reset"):
        wizard.run_setup(non_interactive=True)

    assert path.read_bytes() == original


def test_an_unknown_config_key_is_a_config_error_not_a_crash(mm_home) -> None:
    # `mm doctor` reports ConfigError; a TypeError from the dataclass crashed it.
    path = mm_home / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"[authority]\nsurprise = 1\n")

    with pytest.raises(ConfigError, match="surprise"):
        load_config()


def test_setup_cli_says_it_kept_the_config(mm_home, monkeypatch, capsys) -> None:
    monkeypatch.setattr(wizard, "discover", lambda: _fake_report(["claude"]))
    _installed_config()

    assert cli.main(["setup", "--non-interactive", "--skip-tools"]) == 0

    out = capsys.readouterr().out
    assert "kept the existing config" in out
    assert load_config().forge.kind == "bitbucket"
