"""The Feishu identity provider and the login round trip helpers."""

from __future__ import annotations

import httpx
import pytest

from app.auth.base import IdentityError
from app.auth.feishu import FeishuProvider
from app.auth.session import new_state, state_matches


def _provider(handler, **kwargs) -> FeishuProvider:
    return FeishuProvider(
        app_id="cli_test",
        app_secret="secret",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **kwargs,
    )


def _feishu_handler(request: httpx.Request) -> httpx.Response:
    """Answer the three calls the login makes."""
    path = request.url.path
    if path.endswith("/tenant_access_token/internal"):
        return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"tenant_access_token": "t-app"}})
    if path.endswith("/authen/v1/access_token"):
        return httpx.Response(
            200,
            json={"code": 0, "msg": "ok", "data": {"access_token": "u-user", "refresh_token": "r-user"}},
        )
    if path.endswith("/authen/v1/user_info"):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {
                    "name": "张三",
                    "en_name": "Zhang San",
                    "open_id": "ou_1",
                    "union_id": "on_1",
                    "email": "zhangsan@example.com",
                    "tenant_key": "tk_1",
                },
            },
        )
    raise AssertionError("unexpected request: " + path)


@pytest.mark.asyncio
async def test_the_authorize_url_carries_the_app_and_the_state() -> None:
    provider = _provider(_feishu_handler)
    url = await provider.authorize_url(state="st-1", redirect_uri="https://x.test/cb")
    assert url.startswith("https://open.feishu.cn/open-apis/authen/v1/authorize?")
    assert "client_id=cli_test" in url
    assert "redirect_uri=https%3A%2F%2Fx.test%2Fcb" in url
    assert "response_type=code" in url
    assert "state=st-1" in url


@pytest.mark.asyncio
async def test_the_code_is_exchanged_for_the_user_identity() -> None:
    provider = _provider(_feishu_handler)
    identity = await provider.exchange(code="code-1", redirect_uri="https://x.test/cb")
    assert identity.provider == "feishu"
    # The union id is the stable subject; the open id would do too.
    assert identity.subject == "on_1"
    assert identity.external_tenant == "tk_1"
    assert identity.email == "zhangsan@example.com"
    assert identity.display_name == "张三"
    assert identity.username == "Zhang San"


@pytest.mark.asyncio
async def test_the_app_token_is_reused_between_calls() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            calls["count"] += 1
        return _feishu_handler(request)

    provider = _provider(handler)
    await provider.exchange(code="c1", redirect_uri="https://x.test/cb")
    await provider.exchange(code="c2", redirect_uri="https://x.test/cb")
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_a_feishu_error_becomes_an_identity_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"tenant_access_token": "t"}})
        return httpx.Response(200, json={"code": 20013, "msg": "invalid code"})

    provider = _provider(handler)
    with pytest.raises(IdentityError) as error:
        await provider.exchange(code="bad", redirect_uri="https://x.test/cb")
    assert "invalid code" in str(error.value)


@pytest.mark.asyncio
async def test_a_missing_user_id_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"tenant_access_token": "t"}})
        if request.url.path.endswith("/authen/v1/access_token"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"access_token": "u"}})
        return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"name": "no id"}})

    provider = _provider(handler)
    with pytest.raises(IdentityError):
        await provider.exchange(code="c", redirect_uri="https://x.test/cb")


def test_a_provider_without_credentials_is_refused() -> None:
    with pytest.raises(ValueError):
        FeishuProvider(app_id="", app_secret="")


def test_the_state_has_to_match() -> None:
    state = new_state()
    assert state_matches(state, state)
    assert not state_matches(state, "other")
    assert not state_matches(None, state)
    assert not state_matches(state, None)
