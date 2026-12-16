#!/usr/bin/env bash
# 重新生成控制台截图（docs/screenshots/）。
#
#   ./scripts/console-shots.sh
#   ./scripts/console-shots.sh --only console-lab
#   SHOT_OUT=/tmp/shots ./scripts/console-shots.sh --only console-agent-drawer
#
# 做法：起一个一次性控制面容器（挂载宿主机的 console 目录，这样截图用的
# 临时页面能进去），用无头 Chrome 逐个视图截图，然后清理容器。
#
# 每个视图的窗口尺寸不同：Agent 抽屉是移动宽度（390×844），评测中心是
# 2 倍缩放（1280×650 @2x → 2560×1300），其余按 1440×920。--size/--scale
# 会覆盖全部视图，--only 只跑点名的那几个。
#
# 截图里的数据是本地开发栈的真实数据（Agent、绑定、调用链），
# 所以换环境重跑会得到内容不同但版式一致的图。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
PORT="${SHOT_PORT:-8085}"
OUT="${SHOT_OUT:-$ROOT/docs/screenshots}"
NAME="console-shot"
ONLY=""

while [ $# -gt 0 ]; do
  case "$1" in
    --only) ONLY="$2"; shift 2 ;;
    --size) SHOT_SIZE="$2"; shift 2 ;;
    --scale) SHOT_SCALE="$2"; shift 2 ;;
    --open) SHOT_OPEN="$2"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

want() {
  [ -z "$ONLY" ] && return 0
  case ",$ONLY," in *",$1,"*) return 0 ;; esac
  return 1
}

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
  local size="${SHOT_SIZE:-1440,920}" scale="${SHOT_SCALE:-1}"
  if [ -z "${SHOT_SIZE:-}" ] && [ -z "${SHOT_SCALE:-}" ]; then
    case "$name" in
      console-agent-drawer) size="390,844" ;;
      console-lab) size="1280,650"; scale=2 ;;
    esac
  fi
  mkdir -p "$OUT"
  "$CHROME" --headless --disable-gpu --no-sandbox --hide-scrollbars \
    --force-device-scale-factor="$scale" --window-size="$size" \
    --virtual-time-budget=20000 --screenshot="$OUT/${name}.png" \
    "http://localhost:${PORT}/_shot.html?$*" >/dev/null 2>&1
  echo "  $OUT/${name}.png"
}

echo "==> 截图"
want console-agents && shoot console-agents "view=agents"
want console-lab && shoot console-lab "view=lab"
want console-agent-drawer && shoot console-agent-drawer "view=agents&open=${SHOT_OPEN:-}"
want console-channels && shoot console-channels "view=channels"
want console-traces && shoot console-traces "view=traces"
want console-alerts && shoot console-alerts "view=alerts"
want console-knowledge && shoot console-knowledge "view=knowledge"
want console-models && shoot console-models "view=models"

echo "done"
