"""Lab adapter for the embedded DeerFlow client, run inside the gateway image."""

import json
import sys

from deerflow.client import DeerFlowClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

calls = []
lookups = []


@tool
def lab_lookup(code: str) -> str:
    """Return a synthetic order status."""
    lookups.append(code)
    if "--broker" in sys.argv:
        print(json.dumps({"lookup": code}), flush=True)
        return json.loads(sys.stdin.readline())
    return f"{code}/已发货"


def text_of(message):
    # Strip only the native input envelope and the tool metadata wrapper.
    content = message.content
    if message.type == "human":
        return content.removeprefix("--- BEGIN USER INPUT ---\n").removesuffix("\n--- END USER INPUT ---")
    if message.type == "tool" and content.startswith("{"):
        body = json.loads(content)
        if body.get("deerflow_tool_meta", {}).get("status") == "success":
            return body["content"]
    return content


class FixtureModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "fixture"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tool_names=[getattr(t, "name", None) for t in tools])

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if len(calls) >= 2:
            raise RuntimeError("unexpected extra step")
        calls.append([text_of(m) for m in messages if m.type in ("human", "ai", "tool") and m.content])
        if turn.get("predict"):
            print(json.dumps({"predict": calls[-1]}), flush=True)
            step = json.loads(sys.stdin.readline())
        else:
            step = turn if len(calls) == 1 else {"response": turn["response"]}
        if step.get("lookup"):
            if "lab_lookup" not in kwargs["tool_names"]:
                raise RuntimeError("tool missing")
            call = {"name": "lab_lookup", "args": {"code": step["lookup"]}, "id": "order1"}
            reply = AIMessage(content="", tool_calls=[call])
        else:
            reply = AIMessage(content=step["response"])
        return ChatResult(generations=[ChatGeneration(message=reply)])


def run():
    global turn
    client = DeerFlowClient("/lab/deerflow.yaml", checkpointer=InMemorySaver(),
                            thinking_enabled=False, available_skills=set())
    for turn in json.loads(sys.stdin.readline()) if "--broker" in sys.argv else json.load(sys.stdin):
        calls.clear()
        lookups.clear()
        reply = client.chat(turn["message"], thread_id=turn["thread"])
        print(json.dumps({"reply": reply, "calls": calls, "lookups": lookups}), flush=True)
