#!/usr/bin/env bash
# 实测 ADR-0008 的两条语义：
#
#   1) 排队中的 run 能扛住平台停机——平台起来后 worker 会把它捡起来跑完；
#   2) 在飞中的 run 租约过期后变成 interrupted，**不会**自动重放。
#
#   ./scripts/fixtures/run-survival-probe.sh
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PSQL="docker compose exec -T postgres psql -U platform -d platform -t -A -q"

echo "== 1) 平台停机时写下一个排队中的 run =="
docker compose stop control-plane >/dev/null 2>&1
echo "control plane stopped"

QUEUED_ID="$($PSQL -c "
INSERT INTO platform_data.runs
  (id, tenant_id, agent_id, agent_name, deerflow_user_id, status, message, created_at, updated_at)
SELECT gen_random_uuid(), a.tenant_id, a.id, a.name, u.deerflow_user_id, 'queued',
       '平台停机时排队的任务', now(), now()
FROM platform_data.agents a
JOIN platform_data.users u
  ON u.tenant_id = a.tenant_id AND u.external_subject = 'alice'
WHERE a.name = 'channel-agent'
RETURNING id;" | tail -1)"
echo "queued run: ${QUEUED_ID}"

echo
echo "== 2) 一个在飞中、租约已过期的 run =="
STUCK_ID="$($PSQL -c "
INSERT INTO platform_data.runs
  (id, tenant_id, agent_id, agent_name, deerflow_user_id, status, message,
   lease_owner, lease_expires_at, created_at, updated_at)
SELECT gen_random_uuid(), a.tenant_id, a.id, a.name, u.deerflow_user_id, 'running',
       '租约过期的任务', 'dead-worker', now() - interval '10 minutes', now(), now()
FROM platform_data.agents a
JOIN platform_data.users u
  ON u.tenant_id = a.tenant_id AND u.external_subject = 'alice'
WHERE a.name = 'channel-agent'
RETURNING id;" | tail -1)"
echo "stuck run: ${STUCK_ID}"

echo
echo "== 3) 平台起来 =="
docker compose start control-plane >/dev/null 2>&1
echo "control plane started"

echo
echo "== 4) 等 worker 处理（最多 120 秒） =="
for _ in $(seq 1 40); do
  sleep 3
  ROW="$($PSQL -c "
SELECT id || ' | ' || status || ' | ' || left(coalesce(reply, error, ''), 40)
FROM platform_data.runs
WHERE id IN ('${QUEUED_ID}', '${STUCK_ID}')
ORDER BY status;" | tail -2)"
  echo "${ROW}"
  DONE="$($PSQL -c "
SELECT count(*) FROM platform_data.runs
WHERE id IN ('${QUEUED_ID}', '${STUCK_ID}') AND status IN ('succeeded','interrupted','failed');")"
  [ "${DONE}" = "2" ] && break
done

echo
echo "== 5) 结论 =="
$PSQL -c "
SELECT id, status, left(coalesce(reply, error, ''), 60) AS outcome
FROM platform_data.runs
WHERE id IN ('${QUEUED_ID}', '${STUCK_ID}') ORDER BY status;"
