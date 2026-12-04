"""Hermetic tests for config load/validate/save."""

from __future__ import annotations

import pytest

from middle_manager.config import (
    Authority,
    ConfigError,
    ManagerProfile,
    MMConfig,
    WorkerCeiling,
    load_config,
    save_config,
)


def test_round_trip(tmp_path) -> None:
    path = tmp_path / "config.toml"
    cfg = MMConfig(
        manager=ManagerProfile("claude", "opus", "high"),
        worker=WorkerCeiling("codex", "gpt-5-codex", "medium"),
        cost_posture="lean",
        authority=Authority(merge=False),
    )
    save_config(cfg, path)
    loaded = load_config(path)
    assert loaded.manager.provider == "claude"
    assert loaded.worker.max_model == "gpt-5-codex"
    assert loaded.worker.default_model == "gpt-5-codex"
    assert loaded.worker.default_reasoning == "medium"
    assert loaded.worker.max_concurrent == 4
    assert loaded.authority.merge is False
    assert loaded.cost_posture == "lean"
    assert loaded.assessments.completed_runs == 5
    assert loaded.health.max_stale_stacks == 4
    assert loaded.usage.input_ceiling_per_task == 12_000_000
    assert loaded.usage.input_ceiling_per_review == 3_000_000


def test_older_config_gets_default_assessment_policy(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
cost_posture = "lean"
[manager]
provider = "claude"
model = "opus"
reasoning = "high"
[worker]
provider = "codex"
max_model = "gpt-5-codex"
max_reasoning = "medium"
"""
    )
    loaded = load_config(path)
    assert loaded.assessments.enabled is True
    assert loaded.assessments.max_days == 14
    assert loaded.worker.default_model == "gpt-5-codex"
    assert loaded.worker.default_reasoning == "medium"
    # Saved before the key existed: it keeps the cap it ran with, not the newer
    # new-installation default.
    assert loaded.worker.max_concurrent == 2


def test_missing_config_raises(tmp_path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.toml")


def test_invalid_reasoning_rejected() -> None:
    cfg = MMConfig(manager=ManagerProfile("claude", "opus", "ludicrous"))
    with pytest.raises(ConfigError):
        cfg.validate()


def test_invalid_provider_rejected() -> None:
    cfg = MMConfig(worker=WorkerCeiling("gemini", "x", "low"))
    with pytest.raises(ConfigError):
        cfg.validate()


def test_merge_defaults_off() -> None:
    assert Authority().merge is False


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_worker_concurrency_must_be_a_positive_integer(value) -> None:
    cfg = MMConfig(worker=WorkerCeiling(max_concurrent=value))
    with pytest.raises(ConfigError, match="positive integer"):
        cfg.validate()


def test_worker_default_must_fit_model_and_reasoning_ceiling() -> None:
    cfg = MMConfig(worker=WorkerCeiling("codex", "gpt-5.6-sol", "high", "gpt-6-astra", "xhigh"))
    with pytest.raises(ConfigError, match="worker default exceeds"):
        cfg.validate()


def test_a_config_without_a_worker_section_gets_opus_and_sonnet(tmp_path) -> None:
    # Every installation defaults to Claude: the newest Opus manages, workers run
    # on the newest Sonnet under an Opus ceiling. The names are Claude Code's
    # aliases, so they follow each new release without a code change.
    path = tmp_path / "config.toml"
    path.write_text('cost_posture = "lean"\n')
    loaded = load_config(path)
    assert (loaded.manager.provider, loaded.manager.model) == ("claude", "opus")
    assert (loaded.worker.provider, loaded.worker.max_model) == ("claude", "opus")
    assert loaded.worker.default_model == "sonnet"
    assert loaded.worker.default_reasoning == loaded.worker.max_reasoning == "medium"


def test_the_worker_default_never_rises_above_a_lower_ceiling(tmp_path) -> None:
    path = tmp_path / "config.toml"
    cfg = MMConfig(worker=WorkerCeiling("claude", "haiku", "low"))
    save_config(cfg, path)
    assert load_config(path).worker.default_model == "haiku"
