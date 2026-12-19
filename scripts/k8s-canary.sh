#!/usr/bin/env bash
# Shift the gateway traffic between the stable revision and the canary, and
# verify where the requests actually land.
#
# The requests carry a marker in the query string, so the gateway access log
# tells us which pod served which round.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"
REQUESTS="${REQUESTS:-40}"
PROBE="${PROBE:-probe-outsider}"
GATEWAY="deerflow-gateway.${NAMESPACE}.svc.cluster.local:8001"

echo "==> the canary deployment"
python3 scripts/k8s-canary-manifest.py > deploy/k8s/35-deerflow-gateway-canary.yaml
VERSION="$(python3 scripts/k8s-apply-local-images.py --print-version)"
python3 scripts/k8s-apply-local-images.py --version "$VERSION" \
  deploy/k8s/35-deerflow-gateway-canary.yaml | kubectl apply -f -

# A rolling update deadlocks on a small node: the new replica waits for the
# CPU that the old one holds. The stale replica set is scaled down first.
current_rev="$(kubectl get deployment deerflow-gateway-canary -n "$NAMESPACE" -o jsonpath='{.metadata.annotations.deployment\.kubernetes\.io/revision}')"
for rs in $(kubectl get rs -n "$NAMESPACE" -l app=deerflow-gateway-canary -o name); do
  rev="$(kubectl get "$rs" -n "$NAMESPACE" -o jsonpath='{.metadata.annotations.deployment\.kubernetes\.io/revision}')"
  if [ -n "$current_rev" ] && [ "$rev" != "$current_rev" ]; then
    echo "    scaling the stale replica set $rs down"
    kubectl scale "$rs" -n "$NAMESPACE" --replicas=0 >/dev/null
  fi
done

kubectl rollout status deployment/deerflow-gateway-canary -n "$NAMESPACE" --timeout=300s

echo "==> the split policy"
# The old policy carried the canary host as its own name and pointed at a
# host that does not exist. It has to go, or it swallows the traffic.
kubectl delete virtualservice deerflow-gateway-canary -n "$NAMESPACE" --ignore-not-found
kubectl apply -f deploy/istio/30-virtual-service.yaml

set_weights() {
  local stable="$1" canary="$2"
  kubectl patch virtualservice deerflow-gateway-split -n "$NAMESPACE" --type=json \
    -p "[{\"op\":\"replace\",\"path\":\"/spec/http/0/route/0/weight\",\"value\":${stable}},
       {\"op\":\"replace\",\"path\":\"/spec/http/0/route/1/weight\",\"value\":${canary}}]"
  sleep 5
}

fire() {
  local marker="$1" i
  for i in $(seq 1 "$REQUESTS"); do
    kubectl exec -n "$NAMESPACE" "$PROBE" -- \
      curl -s -m 10 -o /dev/null "http://${GATEWAY}/health?round=${marker}" || true
  done
}

count() {
  local marker="$1" pod
  # The sidecar's access log, not the application's: a request the mesh
  # denies never reaches the app, so the app log would undercount.
  for pod in $(kubectl get pods -n "$NAMESPACE" -l "app in (deerflow-gateway,deerflow-gateway-canary)" -o name); do
    local n
    n=$(kubectl logs -n "$NAMESPACE" "$pod" -c istio-proxy --tail=2000 2>/dev/null | grep -c "round=${marker}" || true)
    printf "    %-46s %s\n" "$pod" "$n"
  done
}

run_round() {
  local label="$1" stable="$2" canary="$3"
  echo "==> round ${label}: stable=${stable}% canary=${canary}%"
  set_weights "$stable" "$canary"
  fire "$label"
  # Envoy flushes the access log on a buffer, so reading it right after the
  # requests would count only part of them.
  sleep 6
  count "$label"
}

run_round 100-0 100 0
run_round 90-10 90 10
run_round 0-100 0 100

echo "==> rolling back to the stable revision"
set_weights 100 0
fire rollback
count rollback
