"""Knowledge base catalog, scope validation and the projection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.schemas import AgentDefinition
from app.services.agents import check_bindings
from app.services.knowledge import KnowledgeError, resolve_scope, validate_scope
from app.services.projection import ProjectionError, project_to_deerflow


def _definition(**kwargs) -> AgentDefinition:
    payload = {"name": "probe", "system_prompt": "p"}
    payload.update(kwargs)
    return AgentDefinition.model_validate(payload)


class _FakeSession:
    """Just enough session for the catalog lookup."""

    def __init__(self, rows):
        self._rows = rows

    async def scalars(self, statement):  # noqa: ARG002 - the filter is the caller's job
        return list(self._rows)


def _base(name: str, dataset_id: str, enabled: bool = True):
    return SimpleNamespace(name=name, dataset_id=dataset_id, enabled=enabled, tenant_id=None)


# --- the scope contract ---------------------------------------------------


def test_a_selected_scope_is_canonicalised() -> None:
    scope = validate_scope(
        {
            "version": 1,
            "mode": "selected",
            "dataset_ids": ["ds-1", "ds-1", "ds-2"],
        }
    )
    assert scope == {"version": 1, "mode": "selected", "dataset_ids": ["ds-1", "ds-2"]}


def test_an_all_scope_carries_no_selection() -> None:
    assert validate_scope({"version": 1, "mode": "all"}) == {"version": 1, "mode": "all"}


def test_a_disabled_scope_carries_no_selection() -> None:
    assert validate_scope({"version": 1, "mode": "disabled"}) == {"version": 1, "mode": "disabled"}


def test_an_all_scope_with_a_selection_is_refused() -> None:
    with pytest.raises(KnowledgeError):
        validate_scope({"version": 1, "mode": "all", "dataset_ids": ["ds-1"]})


def test_a_selected_scope_without_a_dataset_is_refused() -> None:
    with pytest.raises(KnowledgeError):
        validate_scope({"version": 1, "mode": "selected", "dataset_ids": []})


def test_an_unknown_version_is_refused() -> None:
    with pytest.raises(KnowledgeError):
        validate_scope({"version": 2, "mode": "all"})


def test_a_filter_for_an_unselected_dataset_is_refused() -> None:
    with pytest.raises(KnowledgeError):
        validate_scope(
            {
                "version": 1,
                "mode": "selected",
                "dataset_ids": ["ds-1"],
                "document_filters": [{"dataset_id": "ds-2", "document_ids": ["d1"]}],
            }
        )


def test_a_display_dataset_must_be_selected() -> None:
    with pytest.raises(KnowledgeError):
        validate_scope(
            {
                "version": 1,
                "mode": "selected",
                "dataset_ids": ["ds-1"],
                "display": {"datasets": [{"id": "ds-2", "name": "other"}]},
            }
        )


# --- resolving the catalog ------------------------------------------------


@pytest.mark.asyncio
async def test_bases_resolve_to_the_provider_dataset_ids() -> None:
    session = _FakeSession([_base("handbook", "ds-1"), _base("policy", "ds-2")])
    scope = await resolve_scope(session, None, _definition(knowledge={"bases": ["handbook"]}).knowledge)
    assert scope == {"version": 1, "mode": "selected", "dataset_ids": ["ds-1"]}


@pytest.mark.asyncio
async def test_an_unknown_base_is_refused() -> None:
    session = _FakeSession([_base("handbook", "ds-1")])
    with pytest.raises(KnowledgeError):
        await resolve_scope(session, None, _definition(knowledge={"bases": ["nope"]}).knowledge)


@pytest.mark.asyncio
async def test_a_disabled_base_is_refused() -> None:
    session = _FakeSession([_base("handbook", "ds-1", enabled=False)])
    with pytest.raises(KnowledgeError):
        await resolve_scope(session, None, _definition(knowledge={"bases": ["handbook"]}).knowledge)


@pytest.mark.asyncio
async def test_bases_and_a_raw_scope_cannot_be_combined() -> None:
    session = _FakeSession([_base("handbook", "ds-1")])
    selection = _definition(
        knowledge={"bases": ["handbook"], "scope": {"version": 1, "mode": "all"}}
    ).knowledge
    with pytest.raises(KnowledgeError):
        await resolve_scope(session, None, selection)


@pytest.mark.asyncio
async def test_nothing_selected_leaves_the_operator_scope_alone() -> None:
    session = _FakeSession([])
    assert await resolve_scope(session, None, None) is None
    assert await resolve_scope(session, None, _definition(knowledge={}).knowledge) is None


# --- binding validation ---------------------------------------------------


def test_an_enabled_base_passes() -> None:
    definition = _definition(knowledge={"bases": ["handbook"]})
    problems = check_bindings(definition, {}, {}, None, {"handbook": True}, {"handbook"})
    assert problems == []


def test_an_unknown_base_is_refused() -> None:
    definition = _definition(knowledge={"bases": ["nope"]})
    problems = check_bindings(definition, {}, {}, None, {}, set())
    assert problems == ["knowledge base 'nope' is not in the knowledge center"]


def test_a_base_of_another_tenant_is_refused() -> None:
    definition = _definition(knowledge={"bases": ["handbook"]})
    problems = check_bindings(definition, {}, {}, None, {"handbook": True}, set())
    assert problems == ["knowledge base 'handbook' belongs to another tenant"]


def test_a_disabled_base_is_refused() -> None:
    definition = _definition(knowledge={"bases": ["handbook"]})
    problems = check_bindings(definition, {}, {}, None, {"handbook": False}, {"handbook"})
    assert problems == [
        "knowledge base 'handbook' is disabled in the knowledge center; enable it first"
    ]


# --- the projection -------------------------------------------------------


def test_the_resolved_scope_is_projected() -> None:
    definition = _definition(knowledge={"bases": ["handbook"]})
    config, _ = project_to_deerflow(
        definition,
        knowledge_scope={"version": 1, "mode": "selected", "dataset_ids": ["ds-1"]},
    )
    assert config["knowledge_scope"] == {
        "version": 1,
        "mode": "selected",
        "dataset_ids": ["ds-1"],
    }


def test_a_raw_scope_is_validated_on_the_way_out() -> None:
    definition = _definition(knowledge={"scope": {"version": 1, "mode": "all"}})
    config, _ = project_to_deerflow(definition)
    assert config["knowledge_scope"] == {"version": 1, "mode": "all"}


def test_an_invalid_raw_scope_is_refused_before_the_gateway() -> None:
    definition = _definition(knowledge={"scope": {"version": 1, "mode": "selected"}})
    with pytest.raises(ProjectionError):
        project_to_deerflow(definition)


def test_no_knowledge_binding_means_no_scope() -> None:
    config, _ = project_to_deerflow(_definition())
    assert "knowledge_scope" not in config
