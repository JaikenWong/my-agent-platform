#!/usr/bin/env bash
# 重新生成控制台截图（docs/screenshots/）。
#
#   ./scripts/console-shots.sh
#
# 做法：起一个一次性控制面容器（挂载宿主机的 console 目录，这样截图用的
# 临时页面能进去），用无头 Chrome 逐个视图截图，然后清理容器。
#
# 截图里的数据是本地开发栈的真实数据（Agent、绑定、调用链），
# 所以换环境重跑会得到内容不同但版式一致的图。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
PORT="${SHOT_PORT:-8085}"
OUT="$ROOT/docs/screenshots"
NAME="console-shot"

if [ ! -x "$CHROME" ]; then
  echo "chrome not found at $CHROME" >&2
  exit 1
fi

mkdir -p "$OUT"

echo "==> 准备控制台目录的临时副本（截图用的页面只进副本，不进产品）"
STAGE="$(mktemp -d)"
cp -R "$ROOT/console/." "$STAGE/"
cp "$ROOT/scripts/fixtures/console-shot.html" "$STAGE/_shot.html"

echo "==> 起一次性控制面（开发身份模式，免登录）"
docker rm -f "$NAME" >/dev/null 2>&1
PLATFORM_IDENTITY_PROVIDER=dev docker compose run -d \
  --name "$NAME" -p "${PORT}:8080" \
  -v "$STAGE:/app/console:ro" \
  control-plane >/dev/null

cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1
  rm -rf "$STAGE"
}
trap cleanup EXIT

echo "==> 等它起来"
for _ in $(seq 1 30); do
  sleep 2
  if curl -sS -m 3 -o /dev/null "http://localhost:${PORT}/" 2>/dev/null; then
    break
  fi
done

shoot() {
  local name="$1"
  shift
  "$CHROME" --headless --disable-gpu --no-sandbox --hide-scrollbars \
    --force-device-scale-factor=1 --window-size=1440,920 \
    --virtual-time-budget=20000 --screenshot="$OUT/${name}.png" \
    "http://localhost:${PORT}/_shot.html?$*" >/dev/null 2>&1
  echo "  $OUT/${name}.png"
}

echo "==> 截图"
shoot console-agents "view=agents"
shoot console-lab "view=lab"
shoot console-agent-drawer "view=agents&open=channel-agent"
shoot console-channels "view=channels"
shoot console-traces "view=traces"
shoot console-knowledge "view=knowledge"
shoot console-models "view=models"

echo "done"
