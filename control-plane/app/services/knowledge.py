"""Tenant knowledge base catalog and the projection onto DeerFlow's scope.

DeerFlow's knowledge contract is provider neutral: a scope names opaque
dataset ids that the retrieval provider owns, plus an optional document
filter per dataset. The platform keeps the tenant facing name and the
provider id apart, so an agent binds "handbook" while the provider id
stays a deployment concern.

The retrieval itself stays in DeerFlow. The platform owns the catalog, the
ownership and the projection -- never the RAG pipeline.

The validator below mirrors `deerflow.knowledge_scope` version 1. The
control plane does not import the DeerFlow package, so the contract is
reproduced here: an invalid scope is rejected on the platform side with a
readable message instead of letting the gateway answer 422.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import KnowledgeBaseEntry
from app.schemas import KnowledgeSelection

SCOPE_VERSION = 1
MODES = ("all", "selected", "disabled")
MAX_DATASET_IDS = 100
MAX_DOCUMENT_IDS = 1000
MAX_DISPLAY_DATASETS = 20
MAX_DISPLAY_DOCUMENTS = 50
MAX_ID_CODEPOINTS = 256


class KnowledgeError(ValueError):
    """A knowledge binding cannot take effect."""


def _clean_id(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise KnowledgeError(f"a knowledge {label} must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_ID_CODEPOINTS:
        raise KnowledgeError(f"a knowledge {label} must hold between 1 and {MAX_ID_CODEPOINTS} characters")
    return cleaned


def _unique(values: list[Any], label: str) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for value in values:
        item = _clean_id(value, label)
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def validate_scope(scope: Any) -> dict[str, Any]:
    """Validate a raw DeerFlow knowledge scope and return its canonical form.

    Mirrors deerflow.knowledge_scope.KnowledgeScope: the same keys, the same
    constraints and the same canonical output.
    """
    if not isinstance(scope, dict):
        raise KnowledgeError("the knowledge scope must be an object")

    version = scope.get("version")
    if version != SCOPE_VERSION:
        raise KnowledgeError(f"the knowledge scope version must be {SCOPE_VERSION}")

    mode = scope.get("mode")
    if mode not in MODES:
        raise KnowledgeError(f"the knowledge scope mode must be one of {', '.join(MODES)}")

    raw_ids = scope.get("dataset_ids") or []
    raw_filters = scope.get("document_filters") or []
    display = scope.get("display")

    if len(raw_ids) > MAX_DATASET_IDS:
        raise KnowledgeError(f"a knowledge scope may hold at most {MAX_DATASET_IDS} dataset ids")
    dataset_ids = _unique(list(raw_ids), "dataset id")

    filters: list[dict[str, Any]] = []
    seen_datasets: set[str] = set()
    for item in raw_filters:
        if not isinstance(item, dict):
            raise KnowledgeError("a knowledge document filter must be an object")
        dataset_id = _clean_id(item.get("dataset_id"), "dataset id")
        if dataset_id in seen_datasets:
            raise KnowledgeError("each dataset may have at most one document filter")
        seen_datasets.add(dataset_id)
        documents = item.get("document_ids") or []
        if not isinstance(documents, list) or not documents:
            raise KnowledgeError("a knowledge document filter needs at least one document id")
        if len(documents) > MAX_DOCUMENT_IDS:
            raise KnowledgeError(f"a knowledge scope may hold at most {MAX_DOCUMENT_IDS} document ids")
        filters.append({"dataset_id": dataset_id, "document_ids": _unique(list(documents), "document id")})

    if sum(len(item["document_ids"]) for item in filters) > MAX_DOCUMENT_IDS:
        raise KnowledgeError(f"a knowledge scope may hold at most {MAX_DOCUMENT_IDS} document ids")

    clean_display: dict[str, Any] | None = None
    if display is not None:
        if not isinstance(display, dict):
            raise KnowledgeError("the knowledge scope display must be an object")
        display_datasets = display.get("datasets") or []
        if len(display_datasets) > MAX_DISPLAY_DATASETS:
            raise KnowledgeError(f"the knowledge display may hold at most {MAX_DISPLAY_DATASETS} datasets")
        rendered: list[dict[str, Any]] = []
        display_ids: set[str] = set()
        document_total = 0
        for dataset in display_datasets:
            if not isinstance(dataset, dict):
                raise KnowledgeError("a knowledge display dataset must be an object")
            dataset_id = _clean_id(dataset.get("id"), "dataset id")
            if dataset_id in display_ids:
                raise KnowledgeError("the knowledge display dataset ids must not be duplicated")
            display_ids.add(dataset_id)
            name = dataset.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > MAX_ID_CODEPOINTS:
                raise KnowledgeError("a knowledge display dataset needs a name")
            documents = dataset.get("documents")
            rendered_documents: list[dict[str, str]] = []
            allowed = next((f["document_ids"] for f in filters if f["dataset_id"] == dataset_id), None)
            for document in documents or []:
                if not isinstance(document, dict):
                    raise KnowledgeError("a knowledge display document must be an object")
                document_id = _clean_id(document.get("id"), "document id")
                document_name = document.get("name")
                if not isinstance(document_name, str) or not document_name.strip():
                    raise KnowledgeError("a knowledge display document needs a name")
                if allowed is None:
                    raise KnowledgeError("the knowledge display documents need an explicit document filter")
                if document_id not in allowed:
                    raise KnowledgeError("the knowledge display documents must belong to their document filter")
                rendered_documents.append({"id": document_id, "name": document_name})
            document_total += len(rendered_documents)
            entry: dict[str, Any] = {"id": dataset_id, "name": name}
            if rendered_documents:
                entry["documents"] = rendered_documents
            rendered.append(entry)
        if document_total > MAX_DISPLAY_DOCUMENTS:
            raise KnowledgeError(f"the knowledge display may hold at most {MAX_DISPLAY_DOCUMENTS} document names")
        clean_display = {"datasets": rendered}

    if mode != "selected":
        if dataset_ids or filters or clean_display is not None:
            raise KnowledgeError(f"a {mode} knowledge scope must not carry a selection")
        return {"version": SCOPE_VERSION, "mode": mode}

    if not dataset_ids:
        raise KnowledgeError("a selected knowledge scope needs at least one dataset id")

    allowed = set(dataset_ids)
    if any(item["dataset_id"] not in allowed for item in filters):
        raise KnowledgeError("the knowledge document filters must belong to selected datasets")
    if clean_display is not None:
        display_ids = {item["id"] for item in clean_display["datasets"]}
        if not display_ids <= allowed:
            raise KnowledgeError("the knowledge display datasets must belong to selected datasets")

    payload: dict[str, Any] = {"version": SCOPE_VERSION, "mode": "selected", "dataset_ids": dataset_ids}
    if filters:
        payload["document_filters"] = filters
    if clean_display is not None:
        payload["display"] = clean_display
    return payload


async def list_bases(
    session: AsyncSession,
    tenant_id: uuid.UUID,
) -> list[KnowledgeBaseEntry]:
    """Return the knowledge bases the tenant may bind."""
    rows = await session.scalars(
        select(KnowledgeBaseEntry).where(
            or_(KnowledgeBaseEntry.tenant_id == tenant_id, KnowledgeBaseEntry.tenant_id.is_(None))
        )
    )
    return list(rows)


async def resolve_scope(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    selection: KnowledgeSelection | None,
) -> dict[str, Any] | None:
    """Resolve an agent's knowledge selection into a DeerFlow knowledge scope.

    Returns None when the agent selects nothing, which leaves DeerFlow's
    operator scope in place.
    """
    if selection is None:
        return None

    if selection.bases is not None and selection.scope is not None:
        raise KnowledgeError("the knowledge bases and the raw knowledge scope cannot be combined")

    if selection.scope is not None:
        return validate_scope(selection.scope)

    if selection.mode is not None and selection.mode != "selected":
        return validate_scope({"version": SCOPE_VERSION, "mode": selection.mode})

    names = list(selection.bases or [])
    if not names:
        if selection.mode == "selected":
            raise KnowledgeError("a selected knowledge scope needs at least one knowledge base")
        return None

    rows = await list_bases(session, tenant_id)
    by_name = {row.name: row for row in rows}
    dataset_ids: list[str] = []
    for name in names:
        row = by_name.get(name)
        if row is None:
            raise KnowledgeError(f"knowledge base {name!r} is not in the knowledge center")
        if not row.enabled:
            raise KnowledgeError(f"knowledge base {name!r} is disabled in the knowledge center; enable it first")
        dataset_ids.append(row.dataset_id)

    return validate_scope(
        {
            "version": SCOPE_VERSION,
            "mode": "selected",
            "dataset_ids": dataset_ids,
        }
    )


def scope_dataset_ids(scope: dict[str, Any] | None) -> list[str]:
    """Return the dataset ids a scope selects."""
    if not scope:
        return []
    ids = scope.get("dataset_ids")
    return list(ids) if isinstance(ids, list) else []
