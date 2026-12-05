"""A minimal stdio MCP server used to verify the platform catalog chain.

The protocol is implemented by hand on purpose: MCP over stdio is JSON-RPC
2.0 with one message per line, and not depending on the installed MCP
package keeps this fixture working across DeerFlow versions.

Tools:
  echo         - returns its input, proves the tool call round trip
  platform_tag - returns a marker string, proves the agent sees this server
"""

from __future__ import annotations

import json
import sys

SERVER_NAME = "platform-echo"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2024-11-05"

TOOLS = [
    {
        "name": "echo",
        "description": "Return the given text unchanged. Useful to verify an MCP round trip.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Text to echo back."}},
            "required": ["text"],
        },
    },
    {
        "name": "platform_tag",
        "description": "Return a fixed marker that identifies this MCP server.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _call_tool(name: str, arguments: dict) -> dict:
    if name == "echo":
        return _text_result(str(arguments.get("text", "")))
    if name == "platform_tag":
        return _text_result(f"platform-echo:{SERVER_VERSION}")
    return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}


def _handle(message: dict) -> dict | None:
    method = message.get("method")
    message_id = message.get("id")

    if method == "initialize":
        params = message.get("params") or {}
        version = params.get("protocolVersion") or DEFAULT_PROTOCOL
        return {
            "jsonrpc": "2.0",
            "id": message_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": message_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        params = message.get("params") or {}
        result = _call_tool(params.get("name", ""), params.get("arguments") or {})
        return {"jsonrpc": "2.0", "id": message_id, "result": result}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": message_id, "result": {}}

    if message_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = _handle(message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
