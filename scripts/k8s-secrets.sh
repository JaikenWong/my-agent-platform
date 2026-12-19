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
# Langfuse keys follow the same preserve rule; first install generates
# them when both the environment and the live Secret are empty.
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

decode_secret_key() {
  local json="$1"
  local key="$2"
  if [ -z "$json" ]; then
    return 0
  fi
  printf '%s' "$json" | python3 -c '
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

# Read one key from platform-secrets. Missing Secret or key yields empty.
live_secret_value() {
  local key="$1"
  decode_secret_key "$LIVE_SECRET_JSON" "$key"
}

# Read one key from a named live Secret. Missing Secret or key yields empty.
live_named_secret_value() {
  local secret="$1"
  local key="$2"
  case "$secret" in
    platform-secrets) decode_secret_key "$LIVE_SECRET_JSON" "$key" ;;
    langfuse-secrets) decode_secret_key "$LIVE_LANGFUSE_SECRET_JSON" "$key" ;;
    *) return 0 ;;
  esac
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

rand_hex() {
  openssl rand -hex "$1"
}

# Non-empty environment wins. Unset or empty keeps the live Secret value.
prefer_env_or_live() {
  local env_value="$1"
  local secret="$2"
  local key="$3"
  if [ -n "$env_value" ]; then
    printf '%s' "$env_value"
  else
    live_named_secret_value "$secret" "$key"
  fi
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

LIVE_SECRET_JSON=""
if kubectl get secret platform-secrets -n "$NAMESPACE" >/dev/null 2>&1; then
  LIVE_SECRET_JSON="$(kubectl get secret platform-secrets -n "$NAMESPACE" -o json)"
fi

LIVE_LANGFUSE_SECRET_JSON=""
if kubectl get secret langfuse-secrets -n "$NAMESPACE" >/dev/null 2>&1; then
  LIVE_LANGFUSE_SECRET_JSON="$(kubectl get secret langfuse-secrets -n "$NAMESPACE" -o json)"
fi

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
