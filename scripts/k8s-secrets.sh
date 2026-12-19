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

# Read one key from a live Secret. Missing Secret or key yields empty.
live_secret_value() {
  local secret="$1"
  local key="$2"
  local encoded
  encoded="$(kubectl get secret "$secret" -n "$NAMESPACE" -o "jsonpath={.data.${key}}" 2>/dev/null || true)"
  if [ -z "$encoded" ]; then
    return 0
  fi
  printf '%s' "$encoded" | python3 -c 'import base64,sys; sys.stdout.write(base64.b64decode(sys.stdin.read()).decode())'
}

# Non-empty environment wins. Unset or empty keeps the live Secret value.
# Other optional keys in this script still follow the existing rewrite
# behaviour; only the Langfuse keys below preserve a live value.
prefer_env_or_live() {
  local env_value="$1"
  local secret="$2"
  local key="$3"
  if [ -n "$env_value" ]; then
    printf '%s' "$env_value"
  else
    live_secret_value "$secret" "$key"
  fi
}

rand_hex() {
  openssl rand -hex "$1"
}

# First install with neither env nor live value: generate. Later runs keep
# the live Secret when the environment is unset, so k8s-up cannot blank
# Langfuse keys the way an empty optional default would.
resolve_or_generate() {
  local env_value="$1"
  local secret="$2"
  local key="$3"
  local generated="$4"
  local resolved
  resolved="$(prefer_env_or_live "$env_value" "$secret" "$key")"
  if [ -n "$resolved" ]; then
    printf '%s' "$resolved"
  else
    printf '%s' "$generated"
  fi
}

# Create the namespace only when it is missing. Re-applying it would
# strip the istio-injection label that deploy/k8s/00-namespace.yaml sets.
if ! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
  kubectl create namespace "$NAMESPACE"
fi

LANGFUSE_PUBLIC_KEY_RESOLVED="$(resolve_or_generate "${LANGFUSE_PUBLIC_KEY:-}" platform-secrets langfuse-public-key "pk-lf-$(rand_hex 16)")"
LANGFUSE_SECRET_KEY_RESOLVED="$(resolve_or_generate "${LANGFUSE_SECRET_KEY:-}" platform-secrets langfuse-secret-key "sk-lf-$(rand_hex 16)")"
LANGFUSE_POSTGRES_PASSWORD_RESOLVED="$(resolve_or_generate "${LANGFUSE_POSTGRES_PASSWORD:-}" langfuse-secrets langfuse-postgres-password "$(rand_hex 16)")"
LANGFUSE_SALT_RESOLVED="$(resolve_or_generate "${LANGFUSE_SALT:-}" langfuse-secrets langfuse-salt "$(rand_hex 16)")"
LANGFUSE_ENCRYPTION_KEY_RESOLVED="$(resolve_or_generate "${LANGFUSE_ENCRYPTION_KEY:-}" langfuse-secrets langfuse-encryption-key "$(rand_hex 32)")"
LANGFUSE_NEXTAUTH_SECRET_RESOLVED="$(resolve_or_generate "${LANGFUSE_NEXTAUTH_SECRET:-}" langfuse-secrets langfuse-nextauth-secret "$(rand_hex 32)")"
LANGFUSE_CLICKHOUSE_PASSWORD_RESOLVED="$(resolve_or_generate "${LANGFUSE_CLICKHOUSE_PASSWORD:-}" langfuse-secrets langfuse-clickhouse-password "$(rand_hex 16)")"
LANGFUSE_REDIS_PASSWORD_RESOLVED="$(resolve_or_generate "${LANGFUSE_REDIS_PASSWORD:-}" langfuse-secrets langfuse-redis-password "$(rand_hex 16)")"
LANGFUSE_MINIO_ROOT_USER_RESOLVED="$(resolve_or_generate "${LANGFUSE_MINIO_ROOT_USER:-}" langfuse-secrets langfuse-minio-root-user "langfuse")"
LANGFUSE_MINIO_ROOT_PASSWORD_RESOLVED="$(resolve_or_generate "${LANGFUSE_MINIO_ROOT_PASSWORD:-}" langfuse-secrets langfuse-minio-root-password "$(rand_hex 16)")"
LANGFUSE_INIT_USER_EMAIL_RESOLVED="$(resolve_or_generate "${LANGFUSE_INIT_USER_EMAIL:-}" langfuse-secrets langfuse-init-user-email "langfuse-ops@my-agent-platform.local")"
LANGFUSE_INIT_USER_PASSWORD_RESOLVED="$(resolve_or_generate "${LANGFUSE_INIT_USER_PASSWORD:-}" langfuse-secrets langfuse-init-user-password "$(rand_hex 16)")"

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
  --from-literal=langfuse-public-key="${LANGFUSE_PUBLIC_KEY_RESOLVED}" \
  --from-literal=langfuse-secret-key="${LANGFUSE_SECRET_KEY_RESOLVED}" \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl create secret generic langfuse-secrets -n "$NAMESPACE" \
  --from-literal=langfuse-database-url="postgresql://langfuse:${LANGFUSE_POSTGRES_PASSWORD_RESOLVED}@langfuse-postgres:5432/langfuse" \
  --from-literal=langfuse-postgres-password="${LANGFUSE_POSTGRES_PASSWORD_RESOLVED}" \
  --from-literal=langfuse-salt="${LANGFUSE_SALT_RESOLVED}" \
  --from-literal=langfuse-encryption-key="${LANGFUSE_ENCRYPTION_KEY_RESOLVED}" \
  --from-literal=langfuse-nextauth-secret="${LANGFUSE_NEXTAUTH_SECRET_RESOLVED}" \
  --from-literal=langfuse-clickhouse-password="${LANGFUSE_CLICKHOUSE_PASSWORD_RESOLVED}" \
  --from-literal=langfuse-redis-password="${LANGFUSE_REDIS_PASSWORD_RESOLVED}" \
  --from-literal=langfuse-minio-root-user="${LANGFUSE_MINIO_ROOT_USER_RESOLVED}" \
  --from-literal=langfuse-minio-root-password="${LANGFUSE_MINIO_ROOT_PASSWORD_RESOLVED}" \
  --from-literal=langfuse-init-user-email="${LANGFUSE_INIT_USER_EMAIL_RESOLVED}" \
  --from-literal=langfuse-init-user-password="${LANGFUSE_INIT_USER_PASSWORD_RESOLVED}" \
  --dry-run=client -o yaml | kubectl apply -f -

echo "the platform secret is in place in ${NAMESPACE}"
echo "the langfuse secret is in place in ${NAMESPACE}"
