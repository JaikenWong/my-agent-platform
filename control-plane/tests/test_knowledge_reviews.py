import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select

from app.db import get_session
from app.models import AuditLog
from app.routers.knowledge_reviews import router
from app.security import PlatformPrincipal, get_principal
from app.services.citations import ReviewCase, evaluate

ROOT = "/platform/v1/catalog/knowledge-reviews"
SAMPLE = json.loads((Path(__file__).parents[2] / "console/knowledge-example.json").read_text())
KEY = SAMPLE["sources"][0]["id"]
NATIVE = "f" * 32 + "-1"


def test_check_citations():
    case = ReviewCase.model_validate(SAMPLE)
    assert evaluate(case)["passed"]
    case.answer += f" [手册](#knowledge-source-{KEY})"
    assert evaluate(case)["cited"] == 2
    case.answer = f"[10 个工作日](#knowledge-source-{KEY}) [未知](#knowledge-{NATIVE}) [坏链接](#knowledge-aa)"
    result = evaluate(case)
    assert not result["passed"]
    assert result["covered"] == result["matched"] == 1
    assert result["invalid"] == 1
    assert result["unknown"] == [NATIVE]
    assert "10 个工作日" in result["missing_terms"]
    assert result["missing"] == [SAMPLE["sources"][1]["id"]]


def test_native_and_malformed():
    case = ReviewCase(
        question="Q", answer=f"[citation:1](#knowledge-{NATIVE})", sources=[dict(id=NATIVE, title="A", excerpt="E")]
    )
    assert evaluate(case)["passed"]
    case.answer = f"[citation:1](#knowledge-source-{NATIVE})"
    assert not evaluate(case)["passed"]
    case.answer = "无引用"
    assert evaluate(case)["covered"] == 0
    with pytest.raises(ValidationError):
        ReviewCase.model_validate(dict(SAMPLE, sources=SAMPLE["sources"] * 2))
    with pytest.raises(ValidationError):
        ReviewCase.model_validate(dict(SAMPLE, sources=[dict(SAMPLE["sources"][0], required=False)]))


async def test_grants_replay_and_revocation(ledger_db):
    app = FastAPI()
    app.include_router(router)

    async def session():
        async with ledger_db() as db:
            yield db

    def login(name, role="admin", tenant="acme"):
        app.dependency_overrides[get_principal] = lambda: PlatformPrincipal(tenant, name, role, name)

    app.dependency_overrides[get_session] = session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login("alice")
        created = await client.post(ROOT, json=SAMPLE)
        assert created.status_code == 201
        path = ROOT + "/" + created.json()["id"]

        async def share(access, revision):
            return await client.put(path + "/sharing", json={"access": access, "revision": revision})

        login("bob")
        assert (await client.get(ROOT)).json()["items"] == []
        assert (await client.get(path)).status_code == 404
        login("alice")
        assert (await share("read", 1)).status_code == 200
        login("bob", "member")
        assert (await client.post(ROOT, json=SAMPLE)).status_code == 403
        assert (await client.get(ROOT)).json()["items"][0]["passed"] is True
        assert (await client.get(path)).json()["sample"] == SAMPLE
        assert (await client.post(path + "/replay")).status_code == 403
        login("bob")
        assert (await share("replay", 2)).status_code == 403
        assert (await client.delete(path + "?revision=2")).status_code == 403
        login("alice")
        assert (await share("replay", 2)).status_code == 200
        login("alice", tenant="other")
        assert (await client.get(path)).status_code == 404
        assert (await client.post(path + "/replay")).status_code == 404
        login("bob", "member")
        assert (await client.post(path + "/replay")).json()["passed"]
        login("alice")
        assert (await share("private", 3)).status_code == 200
        assert (await share("replay", 3)).status_code == 409
        login("bob")
        assert (await client.get(path)).status_code == 404
        assert (await share("replay", 4)).status_code == 404
        assert (await client.post(path + "/replay")).status_code == 404
        login("alice")
        assert (await client.delete(path + "?revision=4")).status_code == 204
        assert (await client.get(path)).status_code == 404
        async with ledger_db() as db:
            audit = (await db.scalars(select(AuditLog))).all()
            assert len(audit) == 6
            assert SAMPLE["question"] not in str([item.detail for item in audit])
