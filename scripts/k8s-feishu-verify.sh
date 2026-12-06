#!/usr/bin/env bash
# Configure the Feishu single sign on and check that Feishu accepts the
# redirect URL.
#
# The credentials come from the environment (FEISHU_APP_ID / FEISHU_APP_SECRET),
# never from the command line and never from the repository.
#
#   FEISHU_APP_ID=cli_xxx FEISHU_APP_SECRET=xxx ./scripts/k8s-feishu-verify.sh
#
# What it does:
#   1. puts the credentials into the platform secret and switches the
#      control plane to the feishu provider
#   2. asks the platform for its authorize URL
#   3. asks Feishu itself whether that redirect URL is registered
#      (an unregistered redirect URL is refused by Feishu, so this check
#       catches the most common setup mistake without a human login)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"
PUBLIC_URL="${PLATFORM_PUBLIC_URL:-http://127.0.0.1:18081}"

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

echo "==> the platform secret and the provider setting"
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
echo "    the control plane now uses the feishu provider"

echo "==> the callback URL that has to be registered in the Feishu console"
echo "    ${CALLBACK}"
echo "    (it has to be reachable from the browser, so PLATFORM_PUBLIC_URL has"
echo "     to be the address the browser really uses)"
echo ""
echo "==> the authorize URL the platform builds"
LOCATION="$(kubectl run feishu-check --rm -i --restart=Never --image=curlimages/curl:8.11.1 -- \
  curl -sS -m 20 -o /dev/null -w "%{redirect_url}" \
  "http://platform-control-plane.${NAMESPACE}.svc.cluster.local:8080/platform/v1/auth/login" 2>/dev/null)"
echo "    ${LOCATION:-<no redirect>}"

echo "==> does Feishu accept the redirect URL?"
if [ -z "$LOCATION" ]; then
  echo "    the platform did not return a redirect"
  exit 1
fi
CODE="$(curl -sS -m 20 -o /tmp/feishu-authorize.html -w "%{http_code}" "$LOCATION" || true)"
echo "    http status: ${CODE}"
if grep -qiE "invalid_client|client_id|应用不存在|应用无效" /tmp/feishu-authorize.html; then
  echo "    Feishu does not know this application id."
  echo "    Check FEISHU_APP_ID (it starts with cli_) and that the application"
  echo "    is published."
  exit 3
fi
if grep -qiE "redirect_uri|回调地址|地址不合法|invalid_redirect" /tmp/feishu-authorize.html; then
  echo "    Feishu refused the redirect URL."
  echo "    Register this exact URL in the Feishu console"
  echo "    (开发者后台 -> 应用详情 -> 开发配置 -> 安全设置 -> 重定向 URL):"
  echo "      ${CALLBACK}"
  exit 2
fi
echo "    Feishu accepted it. Open the URL above in a browser to finish the login."
echo "    The console asks the user to sign in and to consent once."
