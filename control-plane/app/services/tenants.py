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
