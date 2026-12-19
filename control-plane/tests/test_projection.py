"""Projection from the platform definition onto DeerFlow's AgentConfig."""

from __future__ import annotations

import pytest

from app.schemas import AgentDefinition
from app.services.projection import ProjectionError, project_to_deerflow


def _definition(**overrides: object) -> AgentDefinition:
    payload: dict[str, object] = {
        "name": "research-bot",
        "description": "does research",
        "system_prompt": "You are a research assistant.",
    }
    payload.update(overrides)
    return AgentDefinition.model_validate(payload)


def test_soul_is_not_part_of_the_config_document() -> None:
    config, soul = project_to_deerflow(_definition())
    assert soul == "You are a research assistant."
    assert "soul" not in config
    assert "system_prompt" not in config


def test_minimal_definition_projects_only_name_and_description() -> None:
    config, _ = project_to_deerflow(_definition())
    assert config == {"name": "research-bot", "description": "does research"}


def test_whitelists_are_projected_verbatim() -> None:
    config, _ = project_to_deerflow(
        _definition(
            tools={"groups": ["web", "files"]},
            mcp={"installations": ["github"]},
            skills={"enabled": ["deep-research"]},
            subagents={"allowed": ["researcher"]},
        )
    )
    assert config["tool_groups"] == ["web", "files"]
    assert config["mcp_plugins"] == ["github"]
    assert config["skills"] == ["deep-research"]
    assert config["allowed_subagents"] == ["researcher"]


def test_empty_whitelist_means_none_and_is_preserved() -> None:
    config, _ = project_to_deerflow(_definition(tools={"groups": []}))
    assert config["tool_groups"] == []


def test_omitted_whitelist_is_not_written() -> None:
    config, _ = project_to_deerflow(_definition())
    assert "tool_groups" not in config


def test_model_behaviour_is_projected() -> None:
    config, _ = project_to_deerflow(
        _definition(
            model={
                "ref": "gpt-4",
                "overrides": {"temperature": 0.2, "max_tokens": 4096},
                "thinking_enabled": True,
                "reasoning_effort": "high",
            }
        )
    )
    assert config["model"] == "gpt-4"
    assert config["model_settings"] == {"temperature": 0.2, "max_tokens": 4096}
    assert config["thinking_enabled"] is True
    assert config["reasoning_effort"] == "high"


def test_memory_disabled_is_projected_but_enabled_is_not_written() -> None:
    config, _ = project_to_deerflow(_definition(runtime={"memory_enabled": False}))
    assert config["memory_enabled"] is False

    config, _ = project_to_deerflow(_definition(runtime={"memory_enabled": True}))
    assert "memory_enabled" not in config


def test_empty_system_prompt_is_rejected() -> None:
    with pytest.raises(ProjectionError):
        project_to_deerflow(_definition(system_prompt="   "))


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(Exception):
        AgentDefinition.model_validate(
            {"name": "x", "system_prompt": "p", "totally_unknown": 1}
        )


def test_token_budget_is_never_projected() -> None:
    """ADR-0009: Agent limits.token_budget stays platform-side; never DeerFlow config."""
    config, _ = project_to_deerflow(
        _definition(
            limits={
                "token_budget": {
                    "max_tokens": 12_000,
                    "warn_threshold": 0.8,
                    "hard_stop_threshold": 1.0,
                }
            }
        )
    )
    assert "token_budget" not in config
    assert "limits" not in config
    assert "max_tokens" not in config


def test_explicit_empty_mcp_and_skills_do_not_inherit():
    config, _ = project_to_deerflow(_definition(mcp={"installations": []}, skills={"enabled": []}))
    assert config["mcp_plugins"] == []
    assert config["skills"] == []
