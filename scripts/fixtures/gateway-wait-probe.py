#!/usr/bin/env python3
"""复现平台调用网关的方式，看 runs/wait 到底返回了什么形状。

    python3 scripts/fixtures/gateway-wait-probe.py <owner_user_id>
"""

import json
import os
import sys
import urllib.request

BASE = "http://deerflow-gateway:8001"
OWNER = sys.argv[1] if len(sys.argv) > 1 else "platform-acme-alice-dd8bd4655fc06f94"
HEADERS = {
    "X-DeerFlow-Internal-Token": os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", ""),
    "X-DeerFlow-Owner-User-Id": OWNER,
    "Content-Type": "application/json",
}

# DeerFlow protects the state changing routes with a double submit cookie.
CSRF = {"value": ""}


def call(method, path, payload=None, form=None):
    request = urllib.request.Request(
        BASE + path,
        method=method,
        data=form if form is not None else (json.dumps(payload).encode() if payload is not None else None),
        headers={**HEADERS, **({"Content-Type": "application/x-www-form-urlencoded"} if form else {})},
    )
    if CSRF["value"]:
        request.add_header("X-CSRF-Token", CSRF["value"])
        request.add_header("Cookie", f"csrf_token={CSRF['value']}")
    with urllib.request.urlopen(request, timeout=120) as response:
        cookie = response.headers.get("Set-Cookie") or ""
        for part in cookie.split(";"):
            if part.strip().startswith("csrf_token="):
                CSRF["value"] = part.strip().split("=", 1)[1]
        text = response.read().decode()
        return json.loads(text) if text else {}


email = os.environ.get("PLATFORM_DEERFLOW_SERVICE_EMAIL", "")
password = os.environ.get("PLATFORM_DEERFLOW_SERVICE_PASSWORD", "")
if email and password:
    import urllib.parse

    call(
        "POST",
        "/api/v1/auth/login/local",
        form=urllib.parse.urlencode({"username": email, "password": password}).encode(),
    )
    print("csrf:", CSRF["value"][:12] or "(none)")


thread = call("POST", "/api/threads", {"metadata": {"probe": "wait-shape"}})
thread_id = thread.get("thread_id") or thread.get("id")
print("thread:", thread_id)

state = call(
    "POST",
    f"/api/threads/{thread_id}/runs/wait",
    {
        "assistant_id": "channel-agent",
        "input": {"messages": [{"role": "user", "content": "用一句话介绍你自己"}]},
        "config": {"configurable": {"thread_id": thread_id}},
    },
)
print("wait 返回的顶层键:", sorted(state)[:12])
messages = state.get("messages")
if isinstance(messages, list):
    print("消息条数:", len(messages))
    for message in messages[-3:]:
        role = message.get("role") or message.get("type")
        content = message.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        print(f"  [{role}] {str(text)[:160]}")
else:
    print("没有 messages；status =", state.get("status"), "键 =", sorted(state)[:12])
