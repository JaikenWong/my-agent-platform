#!/usr/bin/env bash
# 启动本地假飞书（记录机器人收到的回包），端口 8099。
#   ./scripts/fixtures/feishu-mock.sh start|stop|replies
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PORT="${PORT:-8099}"
PIDFILE=/tmp/feishu-mock.pid

case "${1:-start}" in
  start)
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "the mock is already running"
      exit 0
    fi
    nohup python3 - "$ROOT" "$PORT" > /tmp/feishu-mock.log 2>&1 <<'PY' &
import http.server
import importlib.util
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
port = int(sys.argv[2])
spec = importlib.util.spec_from_file_location("feishu_mock", root / "deploy/k8s/fixtures/feishu-mock.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
http.server.HTTPServer(("0.0.0.0", port), module.Handler).serve_forever()
PY
    echo $! > "$PIDFILE"
    sleep 2
    echo "the mock is listening on ${PORT}"
    ;;
  stop)
    if [ -f "$PIDFILE" ]; then
      kill "$(cat "$PIDFILE")" 2>/dev/null
      rm -f "$PIDFILE"
      echo "the mock stopped"
    fi
    ;;
  replies)
    curl -sS "http://127.0.0.1:${PORT}/mock/replies"
    echo
    ;;
  *)
    echo "usage: $0 start|stop|replies" >&2
    exit 1
    ;;
esac
