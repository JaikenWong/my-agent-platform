#!/usr/bin/env bash
# Create the platform secret in the cluster from the local environment.
#
# The values come from .env (git-ignored) or from the environment. Nothing
# is written to disk and nothing is committed.
#
# Optional keys: a non-empty environment value wins. An unset or empty
# value keeps the live Secret so `make k8s-up` cannot blank a key that
# was already in the cluster. loki-url falls back to the in-cluster Loki
# Service when both the environment and the live Secret are empty.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-platform}"
: "${AUTH_JWT_SECRET:?AUTH_JWT_SECRET is required}"
: "${DEER_FLOW_INTERNAL_AUTH_TOKEN:?DEER_FLOW_INTERNAL_AUTH_TOKEN is required}"
: "${PLATFORM_DEERFLOW_ADMIN_PASSWORD:?PLATFORM_DEERFLOW_ADMIN_PASSWORD is required}"
: "${PLATFORM_DEERFLOW_SERVICE_PASSWORD:?PLATFORM_DEERFLOW_SERVICE_PASSWORD is required}"

# Create the namespace only when it is missing. Re-applying it would
# strip the istio-injection label that deploy/k8s/00-namespace.yaml sets.
if ! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
  kubectl create namespace "$NAMESPACE"
fi

LIVE_SECRET_JSON=""
if kubectl get secret platform-secrets -n "$NAMESPACE" >/dev/null 2>&1; then
  LIVE_SECRET_JSON="$(kubectl get secret platform-secrets -n "$NAMESPACE" -o json)"
fi

live_secret_value() {
  local key="$1"
  if [ -z "$LIVE_SECRET_JSON" ]; then
    return 0
  fi
  printf '%s' "$LIVE_SECRET_JSON" | python3 -c '
import base64
import json
import sys

key = sys.argv[1]
doc = json.load(sys.stdin)
raw = (doc.get("data") or {}).get(key)
if not raw:
    raise SystemExit(0)
sys.stdout.write(base64.b64decode(raw).decode())
' "$key"
}

# Non-empty env wins. Otherwise keep the live Secret. Otherwise fallback.
# Empty env must not blank a key that is already in the cluster.
resolve_optional() {
  local env_value="$1"
  local key="$2"
  local fallback="${3:-}"
  if [ -n "$env_value" ]; then
    printf '%s' "$env_value"
    return
  fi
  local live
  live="$(live_secret_value "$key")"
  if [ -n "$live" ]; then
    printf '%s' "$live"
    return
  fi
  printf '%s' "$fallback"
}

DEFAULT_LOKI_URL="http://loki.${NAMESPACE}.svc.cluster.local:3100"

OPENROUTER_API_KEY_VALUE="$(resolve_optional "${OPENROUTER_API_KEY:-}" openrouter-api-key)"
DEEPSEEK_API_KEY_VALUE="$(resolve_optional "${DEEPSEEK_API_KEY:-}" deepseek-api-key)"
FEISHU_APP_ID_VALUE="$(resolve_optional "${FEISHU_APP_ID:-}" feishu-app-id)"
FEISHU_APP_SECRET_VALUE="$(resolve_optional "${FEISHU_APP_SECRET:-}" feishu-app-secret)"
PUBLIC_URL_VALUE="$(resolve_optional "${PLATFORM_PUBLIC_URL:-}" public-url)"
ADMIN_SUBJECTS_VALUE="$(resolve_optional "${PLATFORM_ADMIN_SUBJECTS:-}" admin-subjects)"
FEISHU_VERIFICATION_TOKEN_VALUE="$(resolve_optional "${FEISHU_VERIFICATION_TOKEN:-}" feishu-verification-token)"
FEISHU_ENCRYPT_KEY_VALUE="$(resolve_optional "${FEISHU_ENCRYPT_KEY:-}" feishu-encrypt-key)"
CHANNEL_FEISHU_ENABLED_VALUE="$(resolve_optional "${PLATFORM_CHANNEL_FEISHU_ENABLED:-}" channel-feishu-enabled false)"
FEISHU_CHANNEL_API_BASE_VALUE="$(resolve_optional "${PLATFORM_CHANNEL_FEISHU_API_BASE:-}" feishu-channel-api-base)"
LOKI_URL_VALUE="$(resolve_optional "${PLATFORM_LOKI_URL:-}" loki-url "$DEFAULT_LOKI_URL")"
METRICS_TOKEN_VALUE="$(resolve_optional "${PLATFORM_METRICS_TOKEN:-}" metrics-token)"

kubectl create secret generic platform-secrets -n "$NAMESPACE" \
  --from-literal=database-url="postgresql://platform:${POSTGRES_PASSWORD}@postgres:5432/platform" \
  --from-literal=platform-database-url="postgresql+asyncpg://platform:${POSTGRES_PASSWORD}@postgres:5432/platform" \
  --from-literal=postgres-password="${POSTGRES_PASSWORD}" \
  --from-literal=auth-jwt-secret="${AUTH_JWT_SECRET}" \
  --from-literal=deerflow-internal-auth-token="${DEER_FLOW_INTERNAL_AUTH_TOKEN}" \
  --from-literal=redis-url="redis://redis:6379/0" \
  --from-literal=provisioner-api-key="${PROVISIONER_API_KEY:-${DEER_FLOW_INTERNAL_AUTH_TOKEN}}" \
  --from-literal=openrouter-api-key="${OPENROUTER_API_KEY_VALUE}" \
  --from-literal=deepseek-api-key="${DEEPSEEK_API_KEY_VALUE}" \
  --from-literal=deerflow-service-email="${PLATFORM_DEERFLOW_SERVICE_EMAIL:-platform-service@my-agent-platform.local}" \
  --from-literal=deerflow-service-password="${PLATFORM_DEERFLOW_SERVICE_PASSWORD}" \
  --from-literal=deerflow-admin-email="${PLATFORM_DEERFLOW_ADMIN_EMAIL:-platform-admin@my-agent-platform.local}" \
  --from-literal=deerflow-admin-password="${PLATFORM_DEERFLOW_ADMIN_PASSWORD}" \
  --from-literal=feishu-app-id="${FEISHU_APP_ID_VALUE}" \
  --from-literal=feishu-app-secret="${FEISHU_APP_SECRET_VALUE}" \
  --from-literal=identity-provider="${PLATFORM_IDENTITY_PROVIDER:-dev}" \
  --from-literal=public-url="${PUBLIC_URL_VALUE}" \
  --from-literal=admin-subjects="${ADMIN_SUBJECTS_VALUE}" \
  --from-literal=feishu-verification-token="${FEISHU_VERIFICATION_TOKEN_VALUE}" \
  --from-literal=feishu-encrypt-key="${FEISHU_ENCRYPT_KEY_VALUE}" \
  --from-literal=channel-feishu-enabled="${CHANNEL_FEISHU_ENABLED_VALUE}" \
  --from-literal=feishu-channel-api-base="${FEISHU_CHANNEL_API_BASE_VALUE}" \
  --from-literal=loki-url="${LOKI_URL_VALUE}" \
  --from-literal=metrics-token="${METRICS_TOKEN_VALUE}" \
  --dry-run=client -o yaml | kubectl apply -f -

echo "the platform secret is in place in ${NAMESPACE}"
