"""Stream a fixed synthetic exercise over a local llama-server socket."""

import json
from time import monotonic


def merge_stream(events):
    # Never retain reasoning, provider metadata, or raw events in reports.
    text, calls, usage = [], {}, {}
    finish = first = None
    for item in events:
        if item.get("usage"):
            usage = item["usage"]
        for choice in item.get("choices", []):
            delta = choice.get("delta") or {}
            if part := delta.get("content"):
                if first is None and part.strip():
                    first = monotonic()
                text.append(part)
            for chunk in delta.get("tool_calls", []):
                index = chunk["index"]
                call = calls.setdefault(index, {"name": "", "arguments": ""})
                for key in call:
                    call[key] += (chunk.get("function") or {}).get(key) or ""
            finish = choice.get("finish_reason") or finish
    if not finish:
        raise ValueError("incomplete stream")
    message = {"content": "".join(text), "tool_calls": [{"function": c} for c in calls.values()]}
    return {"choices": [{"message": message, "finish_reason": finish}], "usage": usage, "first_text": first}


def complete(socket, model, messages, tool, failure):
    import httpx

    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1024,
        "messages": messages,
        "tools": [tool],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket)), timeout=40) as client:
            with client.stream("POST", "http://localhost/v1/chat/completions", json=body) as response:
                if response.status_code != 200:
                    raise failure(f"model_http_{response.status_code}")

                def events():
                    for line in response.iter_lines():
                        if line.startswith("data:"):
                            data = line[5:].strip()
                            if data == "[DONE]":
                                return
                            yield json.loads(data)

                return merge_stream(events())
    except httpx.HTTPError as exc:
        raise failure("model_connection") from exc
