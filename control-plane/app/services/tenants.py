"""Tenant resolution.

A request carries a tenant slug (a stable, human-readable identifier).
The platform's own tables key on a UUID, so the slug is resolved to (or
created as) a tenant row before it is used.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant

# Slug lookups are on the hot path of the log lane: every line of a run
# carries the tenant slug. The cache keeps that from being a query per
# line -- the mapping changes only when a tenant is created.
_SLUGS: dict[uuid.UUID, str] = {}


async def resolve_tenant_id(session: AsyncSession, slug: str, *, name: str | None = None) -> uuid.UUID:
    """Return the tenant id for a slug, creating the tenant on first use."""
    slug = slug.strip()
    if not slug:
        raise ValueError("tenant slug must not be empty")

    existing = await session.scalar(select(Tenant).where(Tenant.slug == slug))
    if existing is not None:
        return existing.id

    tenant = Tenant(slug=slug, name=name or slug)
    session.add(tenant)
    await session.flush()
    return tenant.id


async def resolve_tenant_slug(session: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Return the slug of a tenant.

    The log lane labels its lines with the slug, because that is what an
    administrator reads and what the tenant scoped query filters on.
    """
    cached = _SLUGS.get(tenant_id)
    if cached is not None:
        return cached

    slug = await session.scalar(select(Tenant.slug).where(Tenant.id == tenant_id))
    if slug:
        _SLUGS[tenant_id] = slug
        return slug
    return str(tenant_id)
