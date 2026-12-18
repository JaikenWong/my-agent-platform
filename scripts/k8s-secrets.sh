#!/usr/bin/env bash
# Create the platform secret in the cluster from the local environment.
#
# The values come from .env (git-ignored) or from the environment. Nothing
# is written to disk and nothing is committed.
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

kubectl create secret generic platform-secrets -n "$NAMESPACE" \
  --from-literal=database-url="postgresql://platform:${POSTGRES_PASSWORD}@postgres:5432/platform" \
  --from-literal=platform-database-url="postgresql+asyncpg://platform:${POSTGRES_PASSWORD}@postgres:5432/platform" \
  --from-literal=postgres-password="${POSTGRES_PASSWORD}" \
  --from-literal=auth-jwt-secret="${AUTH_JWT_SECRET}" \
  --from-literal=deerflow-internal-auth-token="${DEER_FLOW_INTERNAL_AUTH_TOKEN}" \
  --from-literal=redis-url="redis://redis:6379/0" \
  --from-literal=provisioner-api-key="${PROVISIONER_API_KEY:-${DEER_FLOW_INTERNAL_AUTH_TOKEN}}" \
  --from-literal=openrouter-api-key="${OPENROUTER_API_KEY:-}" \
  --from-literal=deepseek-api-key="${DEEPSEEK_API_KEY:-}" \
  --from-literal=deerflow-service-email="${PLATFORM_DEERFLOW_SERVICE_EMAIL:-platform-service@my-agent-platform.local}" \
  --from-literal=deerflow-service-password="${PLATFORM_DEERFLOW_SERVICE_PASSWORD}" \
  --from-literal=deerflow-admin-email="${PLATFORM_DEERFLOW_ADMIN_EMAIL:-platform-admin@my-agent-platform.local}" \
  --from-literal=deerflow-admin-password="${PLATFORM_DEERFLOW_ADMIN_PASSWORD}" \
  --from-literal=feishu-app-id="${FEISHU_APP_ID:-}" \
  --from-literal=feishu-app-secret="${FEISHU_APP_SECRET:-}" \
  --from-literal=identity-provider="${PLATFORM_IDENTITY_PROVIDER:-dev}" \
  --from-literal=public-url="${PLATFORM_PUBLIC_URL:-}" \
  --from-literal=admin-subjects="${PLATFORM_ADMIN_SUBJECTS:-}" \
  --from-literal=feishu-verification-token="${FEISHU_VERIFICATION_TOKEN:-}" \
  --from-literal=feishu-encrypt-key="${FEISHU_ENCRYPT_KEY:-}" \
  --from-literal=channel-feishu-enabled="${PLATFORM_CHANNEL_FEISHU_ENABLED:-false}" \
  --from-literal=feishu-channel-api-base="${PLATFORM_CHANNEL_FEISHU_API_BASE:-}" \
  --from-literal=loki-url="${PLATFORM_LOKI_URL:-}" \
  --from-literal=metrics-token="${PLATFORM_METRICS_TOKEN:-}" \
  --dry-run=client -o yaml | kubectl apply -f -

echo "the platform secret is in place in ${NAMESPACE}"
