"""Binding validation and the empty whitelist semantics."""

from __future__ import annotations

from app.schemas import AgentDefinition
from app.services.agents import check_bindings


def _definition(**kwargs) -> AgentDefinition:
    payload = {"name": "probe", "system_prompt": "p"}
    payload.update(kwargs)
    return AgentDefinition.model_validate(payload)


def test_no_bindings_is_always_valid() -> None:
    problems = check_bindings(_definition(), {}, {})
    assert problems == []


def test_an_enabled_skill_and_mcp_pass() -> None:
    definition = _definition(
        skills={"enabled": ["platform-clock"]},
        mcp={"installations": ["platform-echo"]},
    )
    problems = check_bindings(
        definition,
        {"platform-clock": True},
        {"platform-echo": True},
    )
    assert problems == []


def test_a_disabled_skill_is_refused() -> None:
    definition = _definition(skills={"enabled": ["platform-clock"]})
    problems = check_bindings(definition, {"platform-clock": False}, {})
    assert problems == ["skill 'platform-clock' is disabled in the Skill center; enable it first"]


def test_an_unknown_skill_is_refused() -> None:
    definition = _definition(skills={"enabled": ["nope"]})
    problems = check_bindings(definition, {}, {})
    assert problems == ["skill 'nope' is not in the Skill center"]


def test_a_disabled_mcp_is_refused() -> None:
    definition = _definition(mcp={"installations": ["platform-echo"]})
    problems = check_bindings(definition, {}, {"platform-echo": False})
    assert problems == [
        "MCP server 'platform-echo' is disabled in the MCP center; enable it first"
    ]


def test_an_unknown_mcp_is_refused() -> None:
    definition = _definition(mcp={"installations": ["nope"]})
    problems = check_bindings(definition, {}, {})
    assert problems == ["MCP server 'nope' is not in the MCP center"]


def test_an_empty_whitelist_is_not_a_broken_binding() -> None:
    # An empty list means disable everything to DeerFlow, which is a valid
    # state rather than a broken binding.
    definition = _definition(skills={"enabled": []}, mcp={"installations": []})
    problems = check_bindings(definition, {}, {})
    assert problems == []


def test_both_problems_are_reported() -> None:
    definition = _definition(
        skills={"enabled": ["off-skill"]},
        mcp={"installations": ["off-mcp"]},
    )
    problems = check_bindings(
        definition,
        {"off-skill": False},
        {"off-mcp": False},
    )
    assert len(problems) == 2
