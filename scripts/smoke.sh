#!/usr/bin/env bash
# End-to-end smoke test: create an agent through the platform API, publish it
# to DeerFlow, and hold a real conversation with it.
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8080}"
TENANT="${TENANT:-acme}"
USER="${USER:-alice}"

# Agent names are unique per tenant, so every run gets its own name and the
# archived leftovers do not collide with the next run.
AGENT_NAME="${AGENT_NAME:-smoke-$(date +%s)}"

auth=(-H "X-Platform-Tenant: ${TENANT}" -H "X-Platform-User: ${USER}")
json=(-H "Content-Type: application/json")

# The default model is whatever the deployment lists first, so the smoke test
# follows the configuration instead of naming a provider.
DEFAULT_MODEL=$(curl -sS "${BASE_URL}/platform/v1/runtime/models" "${auth[@]}" | python3 -c "import json,sys;d=json.load(sys.stdin);m=d.get('models') if isinstance(d,dict) else d;print(m[0]['name'] if m else '')")

if [ -z "${DEFAULT_MODEL}" ]; then
  echo "no model is configured in the deployment" >&2
  exit 1
fi

echo "==> creating the agent draft (${AGENT_NAME} on ${DEFAULT_MODEL})"
curl -sS -X POST "${BASE_URL}/platform/v1/agents" "${auth[@]}" "${json[@]}" -d @- <<JSON | python3 -c "import json,sys; d=json.load(sys.stdin); print('   id:', d.get('id', d.get('detail')))"
{
  "name": "${AGENT_NAME}",
  "description": "Agent created by the platform smoke test.",
  "system_prompt": "You are a concise assistant. Answer in at most two sentences.",
  "model": {"ref": "${DEFAULT_MODEL}", "thinking_enabled": false},
  "visibility": "private"
}
JSON

echo "==> publishing the agent to DeerFlow"
curl -sS -X POST "${BASE_URL}/platform/v1/agents/${AGENT_NAME}/publish" "${auth[@]}" | python3 -c "import json,sys; d=json.load(sys.stdin); print('   status:', d.get('status', d.get('detail')))"

echo "==> chatting with the agent"
curl -sS -X POST "${BASE_URL}/platform/v1/agents/${AGENT_NAME}/chat" "${auth[@]}" "${json[@]}" -d '{"message":"Introduce yourself in one sentence and compute 17*23."}' | python3 -c "import json,sys; d=json.load(sys.stdin); print('   thread:', d.get('thread_id')); print('   status:', d.get('status')); print('   reply:', d.get('reply', d.get('detail')))"

echo "==> archiving the agent"
curl -sS -X DELETE "${BASE_URL}/platform/v1/agents/${AGENT_NAME}" "${auth[@]}" >/dev/null
echo "   archived ${AGENT_NAME}"
