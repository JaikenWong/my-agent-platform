#!/usr/bin/env bash
# End-to-end smoke test: create an agent through the platform API, publish it
# to DeerFlow, and hold a real conversation with it.
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8080}"
TENANT="${TENANT:-acme}"
USER="${USER:-alice}"
AGENT_NAME="${AGENT_NAME:-smoke-agent}"

auth=(-H "X-Platform-Tenant: ${TENANT}" -H "X-Platform-User: ${USER}")
json=(-H "Content-Type: application/json")

echo "==> creating the agent draft"
curl -sS -X POST "${BASE_URL}/platform/v1/agents" "${auth[@]}" "${json[@]}" -d @- <<JSON | python3 -c "import json,sys; d=json.load(sys.stdin); print('   id:', d['id'], '| status:', d['status'])"
{
  "name": "${AGENT_NAME}",
  "description": "Agent created by the platform smoke test.",
  "system_prompt": "You are a concise assistant. Answer in at most two sentences.",
  "model": {"ref": "deepseek-chat", "thinking_enabled": false},
  "visibility": "private"
}
JSON

echo "==> publishing the agent to DeerFlow"
curl -sS -X POST "${BASE_URL}/platform/v1/agents/${AGENT_NAME}/publish" "${auth[@]}" \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print('   status:', d['status'], '| deerflow name:', d['deerflow_agent_name'])"

echo "==> chatting with the agent"
curl -sS -X POST "${BASE_URL}/platform/v1/agents/${AGENT_NAME}/chat" "${auth[@]}" "${json[@]}" \
  -d '{"message":"Introduce yourself in one sentence and compute 17*23."}' \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print('   thread:', d['thread_id']); print('   status:', d['status']); print('   reply:', d['reply'])"

echo "==> cleaning up"
curl -sS -X DELETE "${BASE_URL}/platform/v1/agents/${AGENT_NAME}" "${auth[@]}" >/dev/null
echo "   agent archived"
