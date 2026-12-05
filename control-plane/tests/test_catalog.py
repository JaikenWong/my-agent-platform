"""Catalog rendering: platform rows -> DeerFlow runtime shapes."""

from __future__ import annotations

import os
import uuid

from app.models import McpServerEntry, ModelCatalogEntry
from app.services.catalog import render_managed_model, render_mcp_server

TENANT = uuid.uuid4()


def test_managed_model_carries_the_secret_value_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("CATALOG_TEST_KEY", "sk-test-value")
    row = ModelCatalogEntry(
        tenant_id=TENANT,
        name="catalog-model",
        provider="deepseek",
        model="deepseek-chat",
        secret_ref="CATALOG_TEST_KEY",
        capabilities={"context_window": 65536, "max_tokens": 4096, "supports_vision": False},
    )
    profile = render_managed_model(row)
    assert profile["name"] == "catalog-model"
    assert profile["provider"] == "deepseek"
    assert profile["model"] == "deepseek-chat"
    assert profile["api_key"] == "sk-test-value"
    assert profile["context_window"] == 65536
    assert profile["max_tokens"] == 4096
    assert profile["supports_vision"] is False


def test_managed_model_omits_an_unset_key(monkeypatch) -> None:
    monkeypatch.delenv("CATALOG_MISSING_KEY", raising=False)
    row = ModelCatalogEntry(
        tenant_id=TENANT,
        name="no-key-model",
        provider="deepseek",
        model="deepseek-chat",
        secret_ref="CATALOG_MISSING_KEY",
    )
    profile = render_managed_model(row)
    assert "api_key" not in profile


def test_mcp_server_pins_the_installation_id(monkeypatch) -> None:
    monkeypatch.setenv("CATALOG_TEST_TOKEN", "token-value")
    row = McpServerEntry(
        tenant_id=TENANT,
        installation_id="platform-echo",
        transport="stdio",
        command="python",
        args=["/app/mcp/platform-echo/server.py"],
        env_secret_refs={"TOKEN": "CATALOG_TEST_TOKEN"},
        enabled=True,
    )
    server = render_mcp_server(row)
    assert server["type"] == "stdio"
    assert server["command"] == "python"
    assert server["args"] == ["/app/mcp/platform-echo/server.py"]
    assert server["env"] == {"TOKEN": "token-value"}
    # The installation id has to be pinned, otherwise DeerFlow derives an
    # opaque uuid5 that an agent's mcp_plugins whitelist cannot name.
    assert server["capability"] == {"id": "platform-echo"}


def test_mcp_server_renders_http_transport(monkeypatch) -> None:
    monkeypatch.setenv("CATALOG_TEST_HEADER", "header-value")
    row = McpServerEntry(
        tenant_id=TENANT,
        installation_id="remote-mcp",
        transport="http",
        url="https://example.com/mcp",
        header_secret_refs={"X-Token": "CATALOG_TEST_HEADER"},
    )
    server = render_mcp_server(row)
    assert server["type"] == "http"
    assert server["url"] == "https://example.com/mcp"
    assert server["headers"] == {"X-Token": "header-value"}
    assert "command" not in server
