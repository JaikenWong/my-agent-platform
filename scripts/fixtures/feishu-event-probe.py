#!/usr/bin/env python3
"""发一个真实形状的飞书事件到集群的控制面，验证渠道闭环。"""

import hashlib
import json
import sys
import time
import urllib.error
import urllib.request

TOKEN = "local-test-token"
KEY = "local-test-encrypt-key"
URL = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080/platform/v1/channels/feishu/events"
EVENT_ID = sys.argv[2] if len(sys.argv) > 2 else "evt-after-rollout"
CHAT_ID = sys.argv[3] if len(sys.argv) > 3 else "oc_channel_test"


def post(payload, nonce="v1"):
    body = json.dumps(payload).encode()
    ts = "1700000000"
    request = urllib.request.Request(URL, data=body, method="POST")
    request.add_header("X-Lark-Request-Timestamp", ts)
    request.add_header("X-Lark-Request-Nonce", nonce)
    request.add_header(
        "X-Lark-Signature", hashlib.sha256(f"{ts}{nonce}{KEY}".encode() + body).hexdigest()
    )
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


event = {
    "schema": "2.0",
    "header": {"event_id": EVENT_ID, "event_type": "im.message.receive_v1", "token": TOKEN},
    "event": {
        "sender": {"sender_id": {"union_id": "on_cluster_user"}, "sender_type": "user"},
        "message": {
            "message_id": "om_after",
            "chat_id": CHAT_ID,
            "chat_type": "group",
            "message_type": "text",
            "content": json.dumps({"text": "用一句话介绍你自己"}),
        },
    },
}

print("事件 ->", post(event))
time.sleep(10)
