"""Serve a real DeerFlow Gateway with the platform confirm middleware (E2E helper).

This file is **not** collected from this repository. ``make gateway-confirm-e2e``
copies it into ``$DEERFLOW_SRC/backend/tests/`` (an upstream checkout whose venv
has the platform middleware installed) and runs it with the upstream venv. It
reuses upstream's own test fixtures (isolated home, scripted fake model) and
starts the Gateway app on a real port, so the control plane test in
``control-plane/tests/e2e/test_gateway_pause_resume.py`` can drive it over HTTP
exactly like production does -- no upstream source is changed.

Environment:
    E2E_PORT_FILE    where to write the port once the Gateway answers
    E2E_STOP_FILE    the server stops when this file appears
    E2E_MODEL        single | two_target | two_step   (which scripted model)
    PLATFORM_CONTROL_PLANE_URL  where the middleware asks (read by the middleware)
"""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
import uvicorn
from test_hitl_approval_api import (  # noqa: F401
    _MODEL_PATCH,
    _fake_model,
    _fake_two_step_model,
    _fake_two_target_model,
    isolated_app,
    isolated_deer_flow_home,
)

pytestmark = pytest.mark.no_auto_user

_MODELS = {
    "single": _fake_model,
    "two_target": _fake_two_target_model,
    "two_step": _fake_two_step_model,
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_serve_gateway(isolated_app):  # noqa: F811
    from deerflow.config import get_app_config
    from deerflow.config.tool_config import ToolConfig
    from platform_middlewares.confirm import PlatformConfirmMiddleware

    cfg = get_app_config()
    if not any(tool.name == "write_file" for tool in cfg.tools):
        cfg.tools.append(ToolConfig(name="write_file", use="deerflow.sandbox.tools:write_file_tool", group="file:write"))
    # Upstream's own approval stays off: the policy is the platform's, per agent.
    cfg.hitl_approval.enabled = False

    model = _MODELS[os.environ.get("E2E_MODEL", "single")]
    middleware = PlatformConfirmMiddleware(timeout_seconds=10.0, fail_open=False)
    ext = "deerflow.agents.lead_agent.agent.load_configured_extension_middlewares"

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(isolated_app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    stop = Path(os.environ["E2E_STOP_FILE"])
    with patch(_MODEL_PATCH, new=model), patch(ext, new=lambda *a, **k: [middleware]):
        thread.start()
        deadline = time.monotonic() + 60
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.1)
        assert server.started, "the Gateway did not start"
        Path(os.environ["E2E_PORT_FILE"]).write_text(str(port))
        while not stop.exists():
            time.sleep(0.2)
        server.should_exit = True
        thread.join(timeout=20)
