"""The DeerFlow extensions config file is runtime state.

DeerFlow treats ``DEER_FLOW_EXTENSIONS_CONFIG_PATH`` as an operator
assertion: when it is set, a missing file is a startup error rather than a
silent "every MCP server and skill absent" state. The platform therefore
materialises the file before the gateway boots, and then keeps it current by
pushing the catalog through DeerFlow's admin API.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def render_skeleton() -> dict:
    """The empty extensions document the gateway expects."""
    return {
        "middlewares": [],
        "mcpInterceptors": [],
        "mcpServers": {},
        "skills": {},
    }


def ensure_extensions_file(path: str | Path) -> Path:
    """Create the extensions file with an empty skeleton when it is missing.

    Returns the resolved path. The write is atomic so the gateway never sees a
    half-written document.
    """
    target = Path(path)
    if target.exists():
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(render_skeleton(), indent=2) + chr(10)

    handle, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".extensions-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    logger.info("generated the extensions config at %s", target)
    return target
