#!/usr/bin/env bash
# 在集群里验证异步运行面：写一个 queued 的 run，看 worker 会不会捡起来跑完。
#
#   ./scripts/fixtures/cluster-run-probe.sh
set -uo pipefail

NS="${PLATFORM_NAMESPACE:-agent-platform}"

PSQL="kubectl exec -n ${NS} statefulset/postgres -- psql -U platform -d platform -t -A -q"

echo "== 写一个排队中的 run =="
ID="$($PSQL -c "
INSERT INTO platform_data.runs
  (id, tenant_id, agent_id, agent_name, deerflow_user_id, status, message, created_at, updated_at)
SELECT gen_random_uuid(), a.tenant_id, a.id, a.name, u.deerflow_user_id, 'queued',
       '集群里的异步运行面验证', now(), now()
FROM platform_data.agents a
JOIN platform_data.users u
  ON u.tenant_id = a.tenant_id AND u.external_subject = 'alice'
WHERE a.name = 'channel-agent'
RETURNING id;" | tail -1)"
echo "run: ${ID}"

echo
echo "== 等 worker =="
for _ in $(seq 1 30); do
  sleep 4
  ROW="$($PSQL -c "
SELECT status || ' | ' || left(coalesce(reply, error, ''), 60)
FROM platform_data.runs WHERE id = '${ID}';" | tail -1)"
  echo "  ${ROW}"
  case "${ROW}" in
    succeeded*|failed*|interrupted*) break ;;
  esac
done
