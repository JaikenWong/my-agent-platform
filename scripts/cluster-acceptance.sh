#!/usr/bin/env bash
# Minimal post-deploy acceptance for PR #4–#8 + production defaults.
# Requires kubectl + a live agent-platform namespace. Without kubectl, exits 0
# after printing SKIP (so CI / cloud agents without OrbStack stay green).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"
CP_URL="${PLATFORM_ACCEPTANCE_CP_URL:-}"

if ! command -v kubectl >/dev/null 2>&1; then
  echo "SKIP: kubectl not found (record blockers in Library docs/cluster-acceptance-4-to-8.md)"
  exit 0
fi

if ! kubectl get ns "$NAMESPACE" >/dev/null 2>&1; then
  echo "SKIP: namespace $NAMESPACE not reachable"
  exit 0
fi

echo "==> cluster acceptance against ns/$NAMESPACE"
fail=0

check() {
  local name="$1"
  shift
  echo "-- $name"
  if "$@"; then
    echo "   OK"
  else
    echo "   FAIL"
    fail=1
  fi
}

# Smoke: control-plane Service exists
check "control-plane service" kubectl get svc -n "$NAMESPACE" platform-control-plane

# Optional HTTP checks when a port-forward / ingress URL is provided
if [ -n "$CP_URL" ]; then
  check "metrics without token → 401/403" \
    bash -c "code=\$(curl -sS -o /dev/null -w '%{http_code}' \"$CP_URL/platform/v1/metrics\" || true); [ \"\$code\" = 401 ] || [ \"\$code\" = 403 ]"
  if [ -n "${PLATFORM_METRICS_TOKEN:-}" ]; then
    check "metrics with token → 200" \
      bash -c "code=\$(curl -sS -o /dev/null -w '%{http_code}' -H \"Authorization: Bearer \$PLATFORM_METRICS_TOKEN\" -H \"X-Platform-Tenant: \${PLATFORM_ACCEPTANCE_TENANT:-acme}\" \"$CP_URL/platform/v1/metrics\"); [ \"\$code\" = 200 ]"
  else
    echo "-- metrics with token: SKIP (set PLATFORM_METRICS_TOKEN)"
  fi
  check "alerts dashboard reachable" \
    bash -c "code=\$(curl -sS -o /dev/null -w '%{http_code}' -H \"Authorization: Bearer \${PLATFORM_ACCEPTANCE_TOKEN:-}\" -H \"X-Platform-Tenant: \${PLATFORM_ACCEPTANCE_TENANT:-acme}\" \"$CP_URL/platform/v1/alerts/dashboard\"); [ \"\$code\" = 200 ] || [ \"\$code\" = 401 ] || [ \"\$code\" = 403 ]"
else
  echo "-- HTTP Path B / budget / authz / skill: manual (set PLATFORM_ACCEPTANCE_CP_URL + tokens)"
  echo "   See docs in Library: cluster-acceptance-4-to-8.md"
fi

if [ "$fail" -ne 0 ]; then
  echo "FAIL: one or more checks failed"
  exit 1
fi
echo "OK: automated slice passed (hand-run Path B / budget / skill / authz still required)"
exit 0
