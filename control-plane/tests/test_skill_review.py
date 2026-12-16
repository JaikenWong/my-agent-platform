"""Skill review state and gray release (R-2.9).

Covers the three things the requirement asks for: a skill that is not
approved never reaches the runtime projection, the people and reasons are
recorded and readable, and the gray release decides who sees an approved
skill. The state machine runs against a small in-memory session; Postgres is
not needed because every decision is a pure function of the rows.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.auth.roles import can
from app.config import settings
from app.db import get_session
from app.deerflow.admin import DeerFlowAdminError
from app.models import AuditLog, SkillCatalogEntry, Tenant
from app.routers import catalog as catalog_router
from app.schemas import AgentDefinition
from app.security import PlatformPrincipal, get_principal
from app.services import catalog as catalog_service
from app.services import skill_review
from app.services.agents import check_bindings
from app.services.projection import ProjectionError, project_to_deerflow

ACME = uuid.uuid4()
GLOBEX = uuid.uuid4()
INITECH = uuid.uuid4()


def _row(
    name="clock",
    *,
    state="approved",
    tenant_id=ACME,
    enabled=True,
    mode="tenants",
    tenants=None,
    submitted_by="alice",
    reviewed_by="bob",
    reason=None,
):
    return SimpleNamespace(
        name=name,
        tenant_id=tenant_id,
        enabled=enabled,
        review_state=state,
        rollout_mode=mode,
        rollout_tenants=list(tenants or []),
        submitted_by=submitted_by,
        submitted_at=None,
        reviewed_by=reviewed_by,
        reviewed_at=None,
        review_reason=reason,
    )


def _definition(**kwargs) -> AgentDefinition:
    payload = {"name": "probe", "system_prompt": "p"}
    payload.update(kwargs)
    return AgentDefinition.model_validate(payload)


# --- the policy: who may use which skill ------------------------------------


@pytest.mark.parametrize(
    ("state", "fragment"),
    [
        ("draft", "is a draft"),
        ("pending", "waiting for review (submitted by alice)"),
        ("rejected", "rejected by bob: unsafe shell call"),
    ],
)
def test_a_skill_that_is_not_approved_is_blocked_with_a_readable_reason(state, fragment) -> None:
    row = _row(state=state, reason="unsafe shell call")
    policy = skill_review.build_policy([row], ACME, "acme")
    assert "clock" not in policy.usable
    assert fragment in policy.blocked["clock"]
    assert policy.enabled["clock"] is False


def test_an_approved_skill_is_usable_by_its_owning_tenant() -> None:
    policy = skill_review.build_policy([_row()], ACME, "acme")
    assert policy.usable == {"clock"}
    assert policy.enabled == {"clock": True}
    assert policy.blocked == {}


def test_rollout_to_the_owner_only_hides_the_skill_from_other_tenants() -> None:
    policy = skill_review.build_policy([_row()], GLOBEX, "globex")
    assert "clock" not in policy.usable
    assert "not rolled out to tenant 'globex'" in policy.blocked["clock"]
    assert "owning tenant only" in policy.blocked["clock"]


def test_rollout_to_listed_tenants_reaches_exactly_those() -> None:
    rows = [_row(tenants=["globex"])]
    assert "clock" in skill_review.build_policy(rows, GLOBEX, "globex").usable
    assert "clock" not in skill_review.build_policy(rows, INITECH, "initech").usable


def test_rollout_to_all_reaches_every_tenant() -> None:
    rows = [_row(mode="all")]
    assert "clock" in skill_review.build_policy(rows, INITECH, "initech").usable


def test_a_hidden_enabled_skill_makes_inheriting_agents_narrow() -> None:
    hidden = skill_review.build_policy([_row()], GLOBEX, "globex")
    assert hidden.narrow_inherit is True
    visible = skill_review.build_policy([_row()], ACME, "acme")
    assert visible.narrow_inherit is False


def test_a_hidden_but_disabled_skill_does_not_force_narrowing() -> None:
    policy = skill_review.build_policy([_row(enabled=False)], GLOBEX, "globex")
    assert policy.narrow_inherit is False


def test_any_passing_row_of_the_same_name_wins() -> None:
    rows = [_row(state="rejected", tenant_id=GLOBEX, reviewed_by="carol", reason="no"), _row(mode="all")]
    policy = skill_review.build_policy(rows, GLOBEX, "globex")
    assert policy.usable == {"clock"}


def test_the_own_row_explains_the_refusal_first() -> None:
    rows = [_row(state="pending", tenant_id=ACME), _row(state="rejected", tenant_id=GLOBEX, reason="too broad")]
    policy = skill_review.build_policy(rows, GLOBEX, "globex")
    assert "rejected by bob: too broad" in policy.blocked["clock"]


def test_the_deployment_switch_needs_an_approved_row() -> None:
    rows = [
        _row("a", state="pending", enabled=True),
        _row("b", state="approved", enabled=True),
        _row("c", state="approved", enabled=False),
        _row("d", state="rejected", enabled=True),
    ]
    assert skill_review.deployment_enabled(rows) == {"a": False, "b": True, "c": False, "d": False}


# --- bindings and projection: the runtime gate -------------------------------


def test_publish_refuses_a_pending_skill_with_the_review_reason() -> None:
    row = _row(state="pending")
    policy = skill_review.build_policy([row], ACME, "acme")
    problems = check_bindings(
        _definition(skills={"enabled": ["clock"]}), policy.enabled, {}, skill_blocked=policy.blocked
    )
    assert len(problems) == 1
    assert "waiting for review" in problems[0]


def test_the_projection_refuses_a_blocked_skill_even_if_bindings_were_skipped() -> None:
    policy = skill_review.build_policy([_row(state="rejected", reason="unsafe")], ACME, "acme")
    with pytest.raises(ProjectionError, match="rejected by bob: unsafe"):
        project_to_deerflow(_definition(skills={"enabled": ["clock"]}), skill_policy=policy)


def test_an_approved_whitelist_is_projected_unchanged() -> None:
    policy = skill_review.build_policy([_row()], ACME, "acme")
    config, _ = project_to_deerflow(_definition(skills={"enabled": ["clock"]}), skill_policy=policy)
    assert config["skills"] == ["clock"]


def test_an_inheriting_agent_is_narrowed_to_the_skills_its_tenant_may_see() -> None:
    rows = [_row("clock", mode="all"), _row("secret", tenant_id=ACME, mode="tenants")]
    policy = skill_review.build_policy(rows, GLOBEX, "globex")
    config, _ = project_to_deerflow(_definition(), skill_policy=policy)
    assert config["skills"] == ["clock"]


def test_an_inheriting_agent_keeps_inheriting_when_nothing_is_hidden() -> None:
    policy = skill_review.build_policy([_row(mode="all")], GLOBEX, "globex")
    config, _ = project_to_deerflow(_definition(), skill_policy=policy)
    assert "skills" not in config


def test_an_empty_whitelist_is_still_projected_as_empty() -> None:
    policy = skill_review.build_policy([_row(state="draft")], ACME, "acme")
    config, _ = project_to_deerflow(_definition(skills={"enabled": []}), skill_policy=policy)
    assert config["skills"] == []


# --- delivery: the deployment never gets an unapproved skill switched on ----


class _Admin:
    def __init__(self, fail=None):
        self.calls: list[tuple[str, bool]] = []
        self.fail = fail

    async def set_skill_enabled(self, name, enabled):
        if self.fail == name:
            raise DeerFlowAdminError("gateway down")
        self.calls.append((name, enabled))
        return {}

    async def list_skills(self):
        return {"skills": [{"name": "clock", "description": "clock", "enabled": True}]}

    async def aclose(self):
        return None


class _SyncSession:
    def __init__(self, rows):
        self.rows = rows

    async def scalars(self, statement):
        return list(self.rows)


async def test_sync_pushes_off_for_a_skill_that_is_not_approved() -> None:
    rows = [_row("a", state="pending", enabled=True), _row("b", state="approved", enabled=True)]
    admin = _Admin()
    result = await catalog_service.sync_skills(_SyncSession(rows), ACME, admin)
    assert dict(admin.calls) == {"a": False, "b": True}
    assert result["errors"] == []


async def test_verify_expects_an_unapproved_skill_to_be_off() -> None:
    rows = [_row("a", state="rejected", enabled=True)]

    class _Live(_Admin):
        async def list_skills(self):
            return {"skills": {"a": {"enabled": True}}}

    report = await catalog_service.verify_skills(_SyncSession(rows), None, _Live())
    assert report["drift"] == [
        {"catalog": "skills", "name": "a", "problem": "enabled_mismatch", "expected": False, "actual": True}
    ]


# --- the state machine --------------------------------------------------------


class _Memory:
    """An in-memory stand-in for the session, understanding the few queries used."""

    def __init__(self):
        self.skills: list[SkillCatalogEntry] = []
        self.audits: list[AuditLog] = []
        self.tenants = {"acme": ACME, "globex": GLOBEX}
        self.commits = 0

    def add(self, obj):
        if isinstance(obj, SkillCatalogEntry):
            if obj.rollout_tenants is None:
                obj.rollout_tenants = []
            self.skills.append(obj)
        elif isinstance(obj, AuditLog):
            obj.created_at = datetime.now(UTC)
            self.audits.append(obj)

    async def commit(self):
        self.commits += 1

    async def flush(self):
        return None

    @staticmethod
    def _params(statement):
        return statement.compile().params

    def _match_skills(self, statement):
        text = str(statement)
        params = self._params(statement)
        found = []
        for row in self.skills:
            ok = True
            for key, value in params.items():
                if key.startswith("tenant_id") and isinstance(value, uuid.UUID) and row.tenant_id != value:
                    ok = False
                if key.startswith("name") and isinstance(value, str) and row.name != value:
                    ok = False
            if "tenant_id IS NULL" in text and "OR" in text:
                tenant = next((v for k, v in params.items() if k.startswith("tenant_id")), None)
                ok = row.tenant_id in (tenant, None)
            found.append(row) if ok else None
        return found

    async def scalar(self, statement):
        text = str(statement)
        if "FROM platform_data.skill_catalog" in text:
            rows = self._match_skills(statement)
            return rows[0] if rows else None
        if "FROM platform_data.tenants" in text:
            slug = next(iter(self._params(statement).values()))
            tid = self.tenants.get(slug)
            return Tenant(id=tid, slug=slug, name=slug) if tid else None
        return None

    async def scalars(self, statement):
        text = str(statement)
        if "FROM platform_data.skill_catalog" in text:
            return self._match_skills(statement)
        if "tenants.slug" in text:
            wanted = next(iter(self._params(statement).values()))
            return [slug for slug in self.tenants if slug in wanted]
        if "FROM platform_data.audit_logs" in text:
            return list(reversed(self.audits))
        return []


async def test_submit_creates_a_draft_and_moves_it_to_pending() -> None:
    session = _Memory()
    row = await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice", note="please")
    assert row.review_state == "pending"
    assert row.submitted_by == "alice"
    assert row.enabled is False
    assert session.audits[0].action == "skill.submit"
    assert session.audits[0].detail["actor"] == "alice"
    assert session.audits[0].detail["from_state"] == "draft"


async def test_a_pending_skill_cannot_be_submitted_twice() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError, match="already waiting for review"):
        await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")


async def test_the_submitter_cannot_approve_their_own_skill_by_default() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError) as caught:
        await skill_review.approve(
            session, tenant_id=ACME, name="clock", actor="alice", allow_self_approval=False
        )
    assert caught.value.status_code == 403
    assert "'alice' submitted skill 'clock' and cannot approve it" in str(caught.value)


async def test_self_approval_can_be_allowed_for_a_single_owner_tenant() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    row = await skill_review.approve(session, tenant_id=ACME, name="clock", actor="alice", allow_self_approval=True)
    assert row.review_state == "approved"


async def test_approval_records_the_approver_and_the_rollout() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    row = await skill_review.approve(
        session,
        tenant_id=ACME,
        name="clock",
        actor="bob",
        allow_self_approval=False,
        rollout_mode="tenants",
        rollout_tenants=["globex", "globex"],
        note="looks fine",
    )
    assert (row.review_state, row.reviewed_by, row.review_reason) == ("approved", "bob", "looks fine")
    assert (row.rollout_mode, row.rollout_tenants) == ("tenants", ["globex"])
    audit = session.audits[-1]
    assert audit.action == "skill.approve"
    assert audit.detail["actor"] == "bob"
    assert audit.detail["submitted_by"] == "alice"
    assert audit.detail["rollout"] == {"mode": "tenants", "tenants": ["globex"]}


async def test_rollout_naming_an_unknown_tenant_is_refused() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError, match="do not exist: nowhere"):
        await skill_review.approve(
            session,
            tenant_id=ACME,
            name="clock",
            actor="bob",
            allow_self_approval=False,
            rollout_mode="tenants",
            rollout_tenants=["globex", "nowhere"],
        )
    assert session.skills[0].review_state == "pending"


async def test_only_a_pending_skill_can_be_approved() -> None:
    session = _Memory()
    session.add(SkillCatalogEntry(tenant_id=ACME, name="clock", review_state="draft", rollout_mode="tenants"))
    with pytest.raises(skill_review.SkillReviewError, match="is draft; only a pending skill can be approved"):
        await skill_review.approve(session, tenant_id=ACME, name="clock", actor="bob", allow_self_approval=False)


async def test_a_rejection_needs_a_reason_and_keeps_it() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError) as empty:
        await skill_review.reject(session, tenant_id=ACME, name="clock", actor="bob", reason="   ")
    assert empty.value.status_code == 422

    row = await skill_review.reject(session, tenant_id=ACME, name="clock", actor="bob", reason="runs arbitrary shell")
    assert row.review_state == "rejected"
    assert "rejected by bob: runs arbitrary shell" in skill_review.block_reason(row)
    assert session.audits[-1].detail["reason"] == "runs arbitrary shell"


async def test_a_rejected_skill_can_be_resubmitted_and_the_old_verdict_is_cleared() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    await skill_review.reject(session, tenant_id=ACME, name="clock", actor="bob", reason="no")
    row = await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    assert row.review_state == "pending"
    assert row.reviewed_by is None
    assert row.review_reason is None
    assert session.audits[-1].detail["from_state"] == "rejected"


async def test_rejecting_an_approved_skill_revokes_it() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    await skill_review.approve(session, tenant_id=ACME, name="clock", actor="bob", allow_self_approval=False)
    row = await skill_review.reject(session, tenant_id=ACME, name="clock", actor="carol", reason="CVE in dependency")
    assert row.review_state == "rejected"
    assert session.audits[-1].detail["from_state"] == "approved"
    assert skill_review.deployment_enabled([row]) == {"clock": False}


async def test_a_skill_cannot_be_switched_on_before_approval() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError, match="cannot enable: skill 'clock' is waiting for review"):
        await skill_review.set_enabled(session, tenant_id=ACME, name="clock", actor="alice", enabled=True)
    with pytest.raises(skill_review.SkillReviewError, match="no review record"):
        await skill_review.set_enabled(session, tenant_id=ACME, name="ghost", actor="alice", enabled=True)


async def test_an_approved_skill_can_be_switched_on_and_off() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    await skill_review.approve(session, tenant_id=ACME, name="clock", actor="bob", allow_self_approval=False)
    on = await skill_review.set_enabled(session, tenant_id=ACME, name="clock", actor="alice", enabled=True)
    assert on.enabled is True
    off = await skill_review.set_enabled(session, tenant_id=ACME, name="clock", actor="alice", enabled=False)
    assert off.enabled is False
    assert [a.action for a in session.audits][-2:] == ["skill.enable", "skill.disable"]


async def test_the_rollout_can_only_change_on_an_approved_skill() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError, match="only be set on an approved skill"):
        await skill_review.set_rollout(session, tenant_id=ACME, name="clock", actor="bob", mode="all", tenants=[])
    await skill_review.approve(session, tenant_id=ACME, name="clock", actor="bob", allow_self_approval=False)
    row = await skill_review.set_rollout(
        session, tenant_id=ACME, name="clock", actor="bob", mode="tenants", tenants=["globex"]
    )
    assert row.rollout_tenants == ["globex"]
    assert session.audits[-1].detail["before"] == {"mode": "tenants", "tenants": []}


async def test_another_tenant_has_no_record_of_the_skill() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    with pytest.raises(skill_review.SkillReviewError) as caught:
        await skill_review.approve(session, tenant_id=GLOBEX, name="clock", actor="bob", allow_self_approval=False)
    assert caught.value.status_code == 404


async def test_history_lists_the_audit_trail() -> None:
    session = _Memory()
    await skill_review.submit(session, tenant_id=ACME, name="clock", actor="alice")
    await skill_review.reject(session, tenant_id=ACME, name="clock", actor="bob", reason="no")
    events = await skill_review.history(session, tenant_id=ACME, name="clock")
    assert [e["action"] for e in events] == ["skill.reject", "skill.submit"]
    assert events[0]["actor"] == "bob"


# --- the API: permissions and readable failures -------------------------------


def test_only_an_owner_may_review() -> None:
    assert can("owner", "catalog:review")
    assert not can("admin", "catalog:review")
    assert not can("member", "catalog:review")
    assert can("admin", "catalog:write")


def _client(memory: _Memory, role: str, user: str, monkeypatch, admin: _Admin | None = None):
    app = FastAPI()
    app.include_router(catalog_router.router)

    async def principal():
        return PlatformPrincipal(tenant_slug="acme", user_id=user, role=role, deerflow_user_id=f"df-{user}")

    async def session():
        return memory

    app.dependency_overrides[get_principal] = principal
    app.dependency_overrides[get_session] = session
    fake = admin or _Admin()
    monkeypatch.setattr(catalog_router, "_admin", lambda: fake)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), fake


async def test_api_member_and_admin_get_403_on_approve_and_the_message_names_the_role(monkeypatch) -> None:
    memory = _Memory()
    for role in ("member", "admin"):
        client, _ = _client(memory, role, "alice", monkeypatch)
        async with client:
            response = await client.post("/platform/v1/catalog/skills/clock/approve")
        assert response.status_code == 403
        assert response.json()["detail"] == f"the role {role!r} is not allowed to catalog:review"


async def test_api_member_cannot_submit_but_admin_can(monkeypatch) -> None:
    memory = _Memory()
    memory.tenants["acme"] = ACME
    client, _ = _client(memory, "member", "alice", monkeypatch)
    async with client:
        assert (await client.post("/platform/v1/catalog/skills/clock/submit")).status_code == 403
    client, fake = _client(memory, "admin", "alice", monkeypatch)
    async with client:
        response = await client.post("/platform/v1/catalog/skills/clock/submit", json={"note": "n"})
    assert response.status_code == 200
    assert response.json()["review"]["state"] == "pending"
    assert fake.calls == [("clock", False)]


async def test_api_full_flow_with_a_second_reviewer_and_delivery(monkeypatch) -> None:
    memory = _Memory()
    monkeypatch.setattr(settings, "skill_review_allow_self_approval", False)
    submitter, _ = _client(memory, "admin", "alice", monkeypatch)
    async with submitter:
        assert (await submitter.post("/platform/v1/catalog/skills/clock/submit")).status_code == 200

    same_person, _ = _client(memory, "owner", "alice", monkeypatch)
    async with same_person:
        refused = await same_person.post("/platform/v1/catalog/skills/clock/approve")
    assert refused.status_code == 403
    assert "cannot approve it" in refused.json()["detail"]

    reviewer, admin = _client(memory, "owner", "bob", monkeypatch)
    async with reviewer:
        approved = await reviewer.post(
            "/platform/v1/catalog/skills/clock/approve",
            json={"rollout": {"mode": "tenants", "tenants": ["globex"]}},
        )
        assert approved.status_code == 200
        body = approved.json()
        assert body["review"]["state"] == "approved"
        assert body["review"]["reviewed_by"] == "bob"
        assert body["review"]["rollout"] == {"mode": "tenants", "tenants": ["globex"]}
        # Approved but not yet enabled: the deployment switch stays off.
        assert admin.calls[-1] == ("clock", False)

        enabled = await reviewer.put("/platform/v1/catalog/skills/clock", json={"enabled": True})
        assert enabled.status_code == 200
        assert admin.calls[-1] == ("clock", True)

        revoked = await reviewer.post("/platform/v1/catalog/skills/clock/reject", json={"reason": "CVE"})
        assert revoked.status_code == 200
        assert admin.calls[-1] == ("clock", False)

        trail = await reviewer.get("/platform/v1/catalog/skills/clock/reviews")
    actions = [event["action"] for event in trail.json()["events"]]
    assert actions[:2] == ["skill.reject", "skill.enable"]
    assert "skill.approve" in actions and "skill.submit" in actions


async def test_api_reject_without_a_reason_is_a_422_not_a_500(monkeypatch) -> None:
    memory = _Memory()
    client, _ = _client(memory, "owner", "bob", monkeypatch)
    async with client:
        response = await client.post("/platform/v1/catalog/skills/clock/reject", json={})
    assert response.status_code == 422


async def test_api_enabling_an_unapproved_skill_is_a_409_with_the_reason(monkeypatch) -> None:
    memory = _Memory()
    submitter, _ = _client(memory, "admin", "alice", monkeypatch)
    async with submitter:
        await submitter.post("/platform/v1/catalog/skills/clock/submit")
        response = await submitter.put("/platform/v1/catalog/skills/clock", json={"enabled": True})
    assert response.status_code == 409
    assert "waiting for review (submitted by alice)" in response.json()["detail"]


async def test_api_a_failed_delivery_says_the_review_was_saved(monkeypatch) -> None:
    memory = _Memory()
    submitter, _ = _client(memory, "admin", "alice", monkeypatch)
    async with submitter:
        await submitter.post("/platform/v1/catalog/skills/clock/submit")
    reviewer, _ = _client(memory, "owner", "bob", monkeypatch, admin=_Admin(fail="clock"))
    async with reviewer:
        response = await reviewer.post("/platform/v1/catalog/skills/clock/approve")
    assert response.status_code == 502
    assert "review of skill 'clock' was saved" in response.json()["detail"]
    assert memory.skills[0].review_state == "approved"


async def test_api_listing_marks_what_the_tenant_can_really_use(monkeypatch) -> None:
    memory = _Memory()
    submitter, _ = _client(memory, "admin", "alice", monkeypatch)
    async with submitter:
        await submitter.post("/platform/v1/catalog/skills/clock/submit")
        listing = await submitter.get("/platform/v1/catalog/skills")
    entry = listing.json()["skills"][0]
    assert entry["review"]["state"] == "pending"
    assert entry["usable"] is False
    assert "waiting for review" in entry["blocked_reason"]


# --- the mesh: the console may call the new paths -----------------------------


def test_every_skill_review_path_is_allowed_for_the_console() -> None:
    policy = (Path(__file__).resolve().parents[2] / "deploy/istio/20-authorization-policy.yaml").read_text()
    document = policy.split("name: control-plane-ingress", 1)[1].split("\n---", 1)[0]
    console_rules = document.split("sa/platform-console", 1)[1].split("sa/deerflow-gateway", 1)[0]
    patterns = re.findall(r'-\s+"(/platform/v1/[^"]+)"', console_rules)

    def allowed(path: str) -> bool:
        return any(path.startswith(p[:-1]) if p.endswith("*") else path == p for p in patterns)

    paths = [
        route.path.replace("{name}", "clock")
        for route in catalog_router.router.routes
        if "/skills" in route.path
    ]
    assert len(paths) >= 6
    assert all(allowed(path) for path in paths), paths
