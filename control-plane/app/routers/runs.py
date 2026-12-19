"""The run API: submit a conversation and ask how it went.

The synchronous ``POST /platform/v1/agents/{name}/chat`` stays: it is the
short path for a quick question. These routes are the other half of
ADR-0008 -- the request returns as soon as the run is written, and the
answer is picked up later.

    POST /platform/v1/agents/{name}/runs          -> 202 + run_id
    GET  /platform/v1/agents/{name}/runs/{id}     -> the state of that run
    GET  /platform/v1/agents/{name}/runs          -> the recent runs
    GET  /platform/v1/agents/{name}/runs/{id}/events?after=<seq>
                                                  -> the steps after a watermark
"""

from __future__ import annotations

import uuid
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.roles import can
from app.db import get_session
from app.models import Agent, PlatformRun
from app.schemas import RunEventRecord, RunEventsResponse, RunRequest, RunResponse, RunState
from app.security import PlatformPrincipal, require_permission
from app.services import native
from app.services import runs as run_service
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["runs"])


def _visible(run: PlatformRun, principal: PlatformPrincipal) -> bool:
    if getattr(run, "a2a_message_id", None):
        return can(principal.role, "a2a:read") and run.deerflow_user_id == principal.deerflow_user_id
    private = getattr(run, "native_target", None)
    return not private or run.deerflow_user_id == principal.deerflow_user_id


async def _find_agent(session: AsyncSession, principal: PlatformPrincipal, name: str) -> Agent:
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == name)
    )
    if agent is None or not native.visible(agent, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {name!r} not found")
    return agent


@router.post("/agents/{name}/runs", response_model=RunResponse, status_code=status.HTTP_202_ACCEPTED)
async def submit_run(
    name: str,
    body: RunRequest,
    request: Request,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> RunResponse:
    """Queue a conversation and return its handle.

    The run does not depend on this request any more: the control plane can
    be restarted and the worker will still pick it up.
    """
    agent = await _find_agent(session, principal, name)
    if native.selected(agent):
        run = await native.submit(session, agent, principal, body, getattr(request.state, "trace_id", None))
        return RunResponse(run_id=str(run.id), status=run_service.QUEUED, agent=run.agent_name)
    if agent.status != "published" or not agent.deerflow_agent_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"agent {name!r} is not published; publish it before starting a conversation",
        )

    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    # The run acts for the identity that published the agent, so the gateway
    # finds the agent definition in the right bucket.
    identity = agent.deerflow_owner_user_id or principal.deerflow_user_id

    run = await run_service.submit(
        session,
        tenant_id=tenant_id,
        agent=agent,
        deerflow_user_id=identity,
        message=body.message,
        thread_id=body.thread_id,
        trace_id=getattr(request.state, "trace_id", None),
    )
    return RunResponse(run_id=str(run.id), status=run.status, agent=run.agent_name)


@router.get("/agents/{name}/runs/{run_id}", response_model=RunState)
async def get_run(
    name: str,
    run_id: uuid.UUID,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> RunState:
    """The state of one run."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    run = await run_service.get_run(session, run_id, tenant_id=tenant_id)
    if run is None or run.agent_name != name or not _visible(run, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    return RunState(**asdict(run_service.to_record(run)))


@router.get("/agents/{name}/runs/{run_id}/events", response_model=RunEventsResponse)
async def list_run_events(
    name: str,
    run_id: uuid.UUID,
    after: int = 0,
    limit: int = 200,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> RunEventsResponse:
    """The steps of one run, after a watermark.

    The client keeps the ``next`` it last received and passes it back as
    ``after``: a dropped connection resumes at the first step it has not
    seen. The window is bounded, and ``more`` says whether another page
    exists, so a long run is read in order instead of in one payload.
    """
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    run = await run_service.get_run(session, run_id, tenant_id=tenant_id)
    if run is None or run.agent_name != name or not _visible(run, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")

    window, watermark, more = await run_service.event_window(
        session, run_id, after=after, limit=limit
    )

    return RunEventsResponse(
        run_id=str(run_id),
        events=[
            RunEventRecord(
                seq=row.seq,
                kind=row.kind,
                created_at=row.created_at.isoformat() if row.created_at else "",
                payload=row.payload or {},
            )
            for row in window
        ],
        next=watermark,
        more=more,
    )


@router.get("/agents/{name}/runs", response_model=list[RunState])
async def list_runs(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> list[RunState]:
    """The recent runs of one agent."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    rows = await run_service.list_runs(session, tenant_id=tenant_id, agent_name=name)
    return [RunState(**asdict(run_service.to_record(run))) for run in rows if _visible(run, principal)]
