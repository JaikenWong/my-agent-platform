"""Persistent, read-only synthetic order exercises run by a separate lab worker."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.roles import can
from app.db import get_session
from app.models import LabJob
from app.security import PlatformPrincipal, require_permission
from app.services import lab
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1/lab/jobs", tags=["lab"])


@router.get("")
async def history(
    principal: Annotated[PlatformPrincipal, Depends(require_permission("lab:read"))],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    runner = await lab.online(session, tenant)
    jobs = await session.scalars(
        select(LabJob).where(LabJob.tenant_id == tenant).order_by(LabJob.created_at.desc()).limit(30)
    )
    return {
        "targets": runner.targets if runner else None,
        "can_write": can(principal.role, "lab:write"),
        "jobs": [lab.record(j, connected=bool(runner)) for j in jobs],
    }


@router.post("", status_code=202)
async def submit(
    plan: lab.Plan,
    principal: Annotated[PlatformPrincipal, Depends(require_permission("lab:write"))],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    # The tenant's runner row serialises admission across replicas.
    runner = await lab.online(session, tenant, lock=True)
    if not runner:
        raise HTTPException(503, "当前租户的评测进程未连接，请先启动 lab worker。")
    if not plan.supported(runner):
        raise HTTPException(409, "评测进程没有提供所选模型、框架或环境，请刷新后重新选择。")
    if await session.scalar(select(LabJob.id).where(LabJob.tenant_id == tenant, LabJob.status.in_(lab.ACTIVE))):
        raise HTTPException(409, "当前租户已有评测任务，请等它结束或先取消。")
    job = LabJob(tenant_id=tenant, actor=principal.user_id, plan=plan.model_dump())
    session.add(job)
    await session.commit()
    return lab.record(job, connected=True)


@router.get("/{job_id}")
async def get_job(
    job_id: uuid.UUID,
    principal: Annotated[PlatformPrincipal, Depends(require_permission("lab:read"))],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    job = await session.scalar(select(LabJob).where(LabJob.tenant_id == tenant, LabJob.id == job_id))
    if not job:
        raise HTTPException(404, "评测任务不存在。")
    return lab.record(job, connected=bool(await lab.online(session, tenant)), detail=True)


@router.post("/{job_id}/cancel")
async def cancel(
    job_id: uuid.UUID,
    principal: Annotated[PlatformPrincipal, Depends(require_permission("lab:write"))],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    runner = await lab.online(session, tenant, lock=True)
    job = await session.scalar(select(LabJob).where(LabJob.tenant_id == tenant, LabJob.id == job_id).with_for_update())
    if not job:
        raise HTTPException(404, "评测任务不存在。")
    if not runner or job.status not in lab.ACTIVE:
        raise HTTPException(409, "任务已结束，无法取消。")
    job.status = "cancelled"
    job.finished_at = await session.scalar(select(func.now()))
    await session.commit()
    return lab.record(job, connected=True)
