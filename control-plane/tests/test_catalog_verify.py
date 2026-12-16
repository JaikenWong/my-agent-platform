"""Catalog read-back: "delivered" is not "in effect".

A sync returning "pushed" only proves the admin call did not raise. These
tests cover the other question: after the push, does the deployment hold
what the platform thinks it pushed?
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.deerflow.admin import DeerFlowAdminError
from app.services import catalog as catalog_service


class _Session:
    """A session that hands back the rows the verifier iterates."""

    def __init__(self, models=None, mcp=None, skills=None):
        self.models = models or []
        self.mcp = mcp or []
        self.skills = skills or []

    async def scalars(self, statement):
        text = str(statement)
        if "model_catalog" in text:
            return list(self.models)
        if "mcp_servers" in text:
            return list(self.mcp)
        if "skill_catalog" in text:
            return list(self.skills)
        return []


class _Admin:
    """A DeerFlow admin client that answers from fixed payloads."""

    def __init__(self, models=None, mcp=None, skills=None, raises=None):
        self._models = models or []
        self._mcp = mcp or {}
        self._skills = skills or {}
        self._raises = raises

    async def _maybe_raise(self):
        if self._raises:
            raise self._raises

    async def list_managed_models(self):
        await self._maybe_raise()
        return list(self._models)

    async def get_mcp_config(self):
        await self._maybe_raise()
        return dict(self._mcp)

    async def list_skills(self):
        await self._maybe_raise()
        return dict(self._skills)


def _model(name="m1", model="deepseek-chat", enabled=True):
    return SimpleNamespace(name=name, model=model, enabled=enabled)


def _mcp(installation_id="srv", enabled=True):
    return SimpleNamespace(installation_id=installation_id, enabled=enabled)


def _skill(name="clock", enabled=True):
    return SimpleNamespace(name=name, enabled=enabled, review_state="approved")


# --- models ---------------------------------------------------------------


async def test_a_model_present_and_equal_is_not_drift() -> None:
    session = _Session(models=[_model()])
    admin = _Admin(models=[{"name": "m1", "model": "deepseek-chat", "enabled": True}])

    report = await catalog_service.verify_models(session, None, admin)

    assert report["drift"] == []
    assert report["expected"] == 1


async def test_a_model_the_deployment_lost_is_reported_missing() -> None:
    session = _Session(models=[_model()])
    admin = _Admin(models=[])

    report = await catalog_service.verify_models(session, None, admin)

    assert [item["problem"] for item in report["drift"]] == ["missing"]
    assert report["drift"][0]["name"] == "m1"


async def test_an_enable_flag_that_did_not_take_is_drift() -> None:
    session = _Session(models=[_model(enabled=True)])
    admin = _Admin(models=[{"name": "m1", "model": "deepseek-chat", "enabled": False}])

    report = await catalog_service.verify_models(session, None, admin)

    assert report["drift"] == [
        {
            "catalog": "models",
            "name": "m1",
            "problem": "enabled_mismatch",
            "expected": True,
            "actual": False,
        }
    ]


async def test_a_different_model_name_is_drift() -> None:
    session = _Session(models=[_model(model="deepseek-chat")])
    admin = _Admin(models=[{"name": "m1", "model": "gpt-4o", "enabled": True}])

    report = await catalog_service.verify_models(session, None, admin)

    assert [item["problem"] for item in report["drift"]] == ["model_mismatch"]


# --- mcp ------------------------------------------------------------------


async def test_the_mcp_map_is_compared_in_both_directions() -> None:
    """A server the platform does not own is drift: the next sync drops it."""
    session = _Session(mcp=[_mcp("srv-a")])
    admin = _Admin(mcp={"mcp_servers": {"srv-b": {"enabled": True}}})

    report = await catalog_service.verify_mcp_servers(session, None, admin)

    problems = {(item["name"], item["problem"]) for item in report["drift"]}
    assert problems == {("srv-a", "missing"), ("srv-b", "unexpected")}


async def test_a_bare_mcp_map_still_parses() -> None:
    session = _Session(mcp=[_mcp("srv-a")])
    admin = _Admin(mcp={"srv-a": {"enabled": True}})

    report = await catalog_service.verify_mcp_servers(session, None, admin)

    assert report["drift"] == []


# --- skills ---------------------------------------------------------------


async def test_a_skill_the_platform_does_not_know_is_not_drift() -> None:
    """Skill content lives in the deployment; the platform owns only its own rows."""
    session = _Session(skills=[_skill("clock", enabled=True)])
    admin = _Admin(skills={"skills": {"clock": {"enabled": True}, "extra": {"enabled": False}}})

    report = await catalog_service.verify_skills(session, None, admin)

    assert report["drift"] == []


async def test_a_skill_list_shape_is_accepted() -> None:
    session = _Session(skills=[_skill("clock", enabled=True)])
    admin = _Admin(skills={"skills": [{"name": "clock", "enabled": True}]})

    report = await catalog_service.verify_skills(session, None, admin)

    assert report["drift"] == []


async def test_a_skill_switch_that_did_not_take_is_drift() -> None:
    session = _Session(skills=[_skill("clock", enabled=False)])
    admin = _Admin(skills={"skills": {"clock": {"enabled": True}}})

    report = await catalog_service.verify_skills(session, None, admin)

    assert report["drift"][0]["problem"] == "enabled_mismatch"


# --- the aggregate --------------------------------------------------------


async def test_an_agreeing_deployment_verifies_clean() -> None:
    session = _Session(models=[_model()], mcp=[_mcp()], skills=[_skill()])
    admin = _Admin(
        models=[{"name": "m1", "model": "deepseek-chat", "enabled": True}],
        mcp={"mcp_servers": {"srv": {"enabled": True}}},
        skills={"skills": {"clock": {"enabled": True}}},
    )

    report = await catalog_service.verify_all(session, None, admin)

    assert report["verified"] is True
    assert report["drift"] == []
    assert report["errors"] == []
    assert set(report["catalogs"]) == {"models", "mcp", "skills"}


async def test_an_unreadable_catalog_is_reported_not_raised() -> None:
    """A partial answer beats a 502 that hides the catalogs which are fine."""
    session = _Session(models=[_model()], mcp=[_mcp()])
    admin = _Admin(raises=DeerFlowAdminError("gateway down"))

    report = await catalog_service.verify_all(session, None, admin)

    assert report["verified"] is False
    assert len(report["errors"]) == 3
    assert all("gateway down" in error for error in report["errors"])
    assert report["drift"] == []


async def test_drift_makes_the_whole_report_unverified() -> None:
    session = _Session(models=[_model()], mcp=[], skills=[])
    admin = _Admin(models=[])

    report = await catalog_service.verify_all(session, None, admin)

    assert report["verified"] is False
    assert report["drift"][0]["problem"] == "missing"
