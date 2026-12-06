#!/usr/bin/env bash
# Configure the Feishu single sign on and check that Feishu accepts the
# redirect URL.
#
# The credentials come from the environment (FEISHU_APP_ID / FEISHU_APP_SECRET),
# never from the command line and never from the repository.
#
#   MODE=compose ./scripts/k8s-feishu-verify.sh       # the local stack
#   MODE=k8s     ./scripts/k8s-feishu-verify.sh       # the cluster
#
# What it does:
#   1. switches the control plane to the feishu provider with the
#      credentials from the environment
#   2. asks the platform for its authorize URL
#   3. asks Feishu itself whether that redirect URL is registered
#      (an unregistered redirect URL is refused by Feishu, so this check
#       catches the most common setup mistake without a human login)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODE="${MODE:-compose}"
NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"
PUBLIC_URL="${PLATFORM_PUBLIC_URL:-http://localhost:8080}"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

: "${FEISHU_APP_ID:?FEISHU_APP_ID is required}"
: "${FEISHU_APP_SECRET:?FEISHU_APP_SECRET is required}"

CALLBACK="${PUBLIC_URL%/}/platform/v1/auth/callback"

echo "==> the credentials are present (the secret is not printed)"
echo "    app id: ${FEISHU_APP_ID:0:8}..."

echo "==> the callback URL that has to be registered in the Feishu console"
echo "    ${CALLBACK}"
echo "    (it has to be reachable from the browser, so PLATFORM_PUBLIC_URL has"
echo "     to be the address the browser really uses)"
echo ""

case "$MODE" in
  compose)
    echo "==> the local stack switches to the feishu provider"
    PLATFORM_IDENTITY_PROVIDER=feishu \
    PLATFORM_PUBLIC_URL="$PUBLIC_URL" \
    FEISHU_APP_ID="$FEISHU_APP_ID" \
    FEISHU_APP_SECRET="$FEISHU_APP_SECRET" \
    PLATFORM_ADMIN_SUBJECTS="${PLATFORM_ADMIN_SUBJECTS:-}" \
      docker compose up -d ${COMPOSE_BUILD_FLAG:---no-build} control-plane >/dev/null
    # The container is running but the app may still be starting.
    for _ in $(seq 1 60); do
      if curl -sS -m 3 -o /dev/null "${PUBLIC_URL%/}/healthz"; then break; fi
      sleep 2
    done
    ;;
  k8s)
    echo "==> the cluster switches to the feishu provider"
    kubectl create secret generic platform-secrets -n "$NAMESPACE" \
      --from-literal=feishu-app-id="$FEISHU_APP_ID" \
      --from-literal=feishu-app-secret="$FEISHU_APP_SECRET" \
      --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl set env deployment/platform-control-plane -n "$NAMESPACE" \
      PLATFORM_IDENTITY_PROVIDER=feishu \
      PLATFORM_PUBLIC_URL="$PUBLIC_URL" \
      PLATFORM_ADMIN_SUBJECTS="${PLATFORM_ADMIN_SUBJECTS:-}" \
      >/dev/null
    kubectl rollout status deployment/platform-control-plane -n "$NAMESPACE" --timeout=300s >/dev/null
    ;;
  *)
    echo "unknown mode: $MODE"
    exit 1
    ;;
esac
echo "    done"

echo "==> the authorize URL the platform builds"
LOCATION="$(curl -sS -m 20 -o /dev/null -w "%{redirect_url}" "${PUBLIC_URL%/}/platform/v1/auth/login" || true)"
echo "    ${LOCATION:-<no redirect>}"

echo "==> does Feishu accept the redirect URL?"
if [ -z "$LOCATION" ]; then
  echo "    the platform did not return a redirect"
  exit 1
fi
CODE="$(curl -sS -m 25 -o /tmp/feishu-authorize.html -w "%{http_code}" "$LOCATION" || true)"
echo "    http status: ${CODE}"

if grep -qiE "重定向 ?URL ?有误|redirect_uri unmatch|redirect_uri|回调地址|地址不合法|invalid_redirect|20029" /tmp/feishu-authorize.html; then
  echo "    Feishu refused the redirect URL (error 20029)."
  echo "    Register this exact URL in the Feishu console"
  echo "    (开发者后台 -> 应用详情 -> 开发配置 -> 安全设置 -> 重定向 URL):"
  echo "      ${CALLBACK}"
  exit 2
fi
if grep -qiE "invalid_client|client_id|应用不存在|应用无效" /tmp/feishu-authorize.html; then
  echo "    Feishu does not know this application id."
  echo "    Check FEISHU_APP_ID (it starts with cli_) and that the application"
  echo "    is published."
  exit 3
fi
echo "    Feishu accepted it."
echo "    Open ${PUBLIC_URL%/}/platform/v1/auth/login in a browser to finish the login."
echo "    The console asks the user to sign in and to consent once."
