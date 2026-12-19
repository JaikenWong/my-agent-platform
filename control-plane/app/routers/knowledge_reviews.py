"""Tenant-scoped offline reviews. Sharing a snapshot grants no provider or agent access."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import AuditLog, KnowledgeReview
from app.security import PlatformPrincipal, require_permission
from app.services.citations import ReviewCase, evaluate
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1/catalog/knowledge-reviews", tags=["knowledge"])
Reader = Annotated[PlatformPrincipal, Depends(require_permission("knowledge:read"))]
Writer = Annotated[PlatformPrincipal, Depends(require_permission("knowledge:write"))]
Runner = Annotated[PlatformPrincipal, Depends(require_permission("knowledge_eval:write"))]
DB = Annotated[AsyncSession, Depends(get_session)]


class Share(BaseModel):
    access: Literal["private", "read", "replay"]
    revision: int = Field(ge=1)


def _visible(actor):
    return or_(KnowledgeReview.owner == actor.deerflow_user_id, KnowledgeReview.access.in_(["read", "replay"]))


async def _get(db, actor, review_id, *, lock=False):
    tenant = await resolve_tenant_id(db, actor.tenant_slug)
    query = select(KnowledgeReview).where(
        KnowledgeReview.tenant_id == tenant, KnowledgeReview.id == review_id, _visible(actor)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(query)
    if row is None:
        raise HTTPException(404, "找不到该评测，可能已删除或撤销分享。")
    return row


def _audit(db, actor, row, action):
    db.add(
        AuditLog(
            tenant_id=row.tenant_id,
            action="knowledge_review." + action,
            resource_type="knowledge_review",
            resource_id=str(row.id),
            detail={"actor": actor.deerflow_user_id, "access": row.access, "revision": row.revision},
        )
    )


def _detail(row, actor):
    return dict(
        id=row.id,
        owned=row.owner == actor.deerflow_user_id,
        access=row.access,
        revision=row.revision,
        sample=row.sample,
        result=row.result,
    )


@router.post("", status_code=201)
async def create_review(body: ReviewCase, principal: Writer, session: DB):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    row = KnowledgeReview(
        tenant_id=tenant, owner=principal.deerflow_user_id, sample=body.model_dump(), result=evaluate(body)
    )
    session.add(row)
    await session.flush()
    _audit(session, principal, row, "create")
    await session.commit()
    return _detail(row, principal)


@router.get("")
async def list_reviews(principal: Reader, session: DB, offset: int = 0):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    r = KnowledgeReview
    rows = await session.execute(
        select(
            r.id,
            r.owner,
            r.access,
            r.sample["question"].as_string(),
            r.result["passed"].as_boolean(),
        )
        .where(r.tenant_id == tenant, _visible(principal))
        .order_by(r.created_at.desc(), r.id.desc())
        .offset(max(0, offset))
        .limit(21)
    )
    items = [
        dict(id=key, owned=owner == principal.deerflow_user_id, access=access, question=question, passed=passed)
        for key, owner, access, question, passed in rows
    ]
    return {"items": items[:20], "more": len(items) > 20}


@router.get("/{review_id}")
async def get_review(review_id: UUID, principal: Reader, session: DB):
    return _detail(await _get(session, principal, review_id), principal)


@router.put("/{review_id}/sharing")
async def share_review(review_id: UUID, body: Share, principal: Writer, session: DB):
    row = await _get(session, principal, review_id, lock=True)
    if row.owner != principal.deerflow_user_id:
        raise HTTPException(403, "只有评测创建者能修改分享范围。")
    if row.revision != body.revision:
        raise HTTPException(409, "分享范围已经变化，请刷新后重试。")
    row.access = body.access
    row.revision += 1
    _audit(session, principal, row, "revoke" if row.access == "private" else "share")
    await session.commit()
    return _detail(row, principal)


@router.post("/{review_id}/replay")
async def replay_review(review_id: UUID, principal: Runner, session: DB):
    row = await _get(session, principal, review_id, lock=True)
    if row.owner != principal.deerflow_user_id and row.access != "replay":
        raise HTTPException(403, "创建者只允许查看，尚未授权复跑。")
    result = evaluate(ReviewCase.model_validate(row.sample))
    _audit(session, principal, row, "replay")
    await session.commit()
    return result


@router.delete("/{review_id}", status_code=204)
async def delete_review(review_id: UUID, revision: int, principal: Writer, session: DB):
    row = await _get(session, principal, review_id, lock=True)
    if row.owner != principal.deerflow_user_id:
        raise HTTPException(403, "只有评测创建者能删除评测。")
    if row.revision != revision:
        raise HTTPException(409, "分享范围已经变化，请刷新后重试。")
    _audit(session, principal, row, "delete")
    await session.delete(row)
    await session.commit()
