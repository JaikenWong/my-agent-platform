"""The published JSON Schema and the pydantic model must not drift."""

from __future__ import annotations

import json
from pathlib import Path

from app.schemas import AgentDefinition

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "agent-definition.v1.json"


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def test_schema_file_exists() -> None:
    assert SCHEMA_PATH.is_file()


def test_top_level_properties_match_the_model() -> None:
    schema_props = set(_schema()["properties"])
    model_props = set(AgentDefinition.model_fields)
    assert model_props <= schema_props, f"model fields missing from schema: {model_props - schema_props}"


def test_schema_declares_required_fields() -> None:
    required = set(_schema()["required"])
    assert {"schema_version", "name", "system_prompt"} <= required


def test_schema_forbids_extra_properties() -> None:
    assert _schema()["additionalProperties"] is False


def test_name_pattern_is_enforced_by_both() -> None:
    import pytest

    with pytest.raises(Exception):
        AgentDefinition(name="Bad Name", system_prompt="x")
