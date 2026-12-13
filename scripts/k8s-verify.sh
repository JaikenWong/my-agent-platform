#!/usr/bin/env bash
# Verify the mesh in the running cluster: strict mTLS and the cross service
# authorization.
#
# The probes live in deploy/k8s/probes/. Each one runs under a different
# service account, so every request carries a different mesh identity.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"
ISTIOCTL="${ISTIOCTL:-istioctl}"
GATEWAY="deerflow-gateway.$NAMESPACE.svc.cluster.local:8001"
CONTROL_PLANE="platform-control-plane.$NAMESPACE.svc.cluster.local:8080"
CONSOLE="platform-console.$NAMESPACE.svc.cluster.local:3000"
# The same hosts without the port, for the Envoy config lookups.
CONTROL_PLANE_HOST="platform-control-plane.$NAMESPACE.svc.cluster.local"
WORK=/tmp/platform-verify
mkdir -p "$WORK"

# The probes are bare pods: each sleeps for an hour and then finishes, so a
# verification on a fresh cluster, or the next day, would report 000 for every
# row. Create or recreate whatever is missing before the matrix runs.
probes_ready() {
  local name ns ready
  for name in probe-outsider probe-control-plane probe-console probe-gateway probe-plaintext; do
    ns="$NAMESPACE"
    [ "$name" = probe-plaintext ] && ns=default
    ready="$(kubectl get pod -n "$ns" "$name" \
      -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null)"
    [ "$ready" = "True" ] || return 1
  done
}
if ! probes_ready; then
  echo "==> (re)creating the probe pods"
  kubectl delete pod -n "$NAMESPACE" -l app=probe --ignore-not-found >/dev/null 2>&1
  kubectl delete pod -n default -l app=probe --ignore-not-found >/dev/null 2>&1
  kubectl apply -f deploy/k8s/probes/probe-pods.yaml >/dev/null
  for _ in $(seq 1 60); do probes_ready && break; sleep 2; done
fi

GATEWAY_POD="$(kubectl get pod -n "$NAMESPACE" -l app=deerflow-gateway -o jsonpath='{.items[0].metadata.name}')"
CP_POD="$(kubectl get pod -n "$NAMESPACE" -l app=platform-control-plane -o jsonpath='{.items[0].metadata.name}')"

echo "=============================================================="
echo "1. the gateway's mesh identity"
echo "=============================================================="
"$ISTIOCTL" x describe pod "$GATEWAY_POD" -n "$NAMESPACE" | sed -n '1,24p'

echo
echo "=============================================================="
echo "2. the certificate the gateway presents (issued by the Istio CA)"
echo "=============================================================="
"$ISTIOCTL" proxy-config secret "$GATEWAY_POD" -n "$NAMESPACE" -o json > "$WORK/secret.json"
python3 - "$WORK" <<'PY'
import base64, json, os, sys
work = sys.argv[1]
d = json.load(open(os.path.join(work, 'secret.json')))
chain = d['dynamicActiveSecrets'][0]['secret']['tlsCertificate']['certificateChain']['inlineBytes']
pem = base64.b64decode(chain).decode()
open(os.path.join(work, 'cert.pem'), 'w').write(pem)
PY
openssl x509 -in "$WORK/cert.pem" -noout -subject -issuer -ext subjectAltName 2>/dev/null

echo
echo "=============================================================="
echo "3. the inbound listener on 8001 only speaks TLS and carries the RBAC filter"
echo "=============================================================="
"$ISTIOCTL" proxy-config listener "$GATEWAY_POD" -n "$NAMESPACE" -o json > "$WORK/listeners.json"
python3 - "$WORK" <<'PY'
import json, os, sys
work = sys.argv[1]
d = json.load(open(os.path.join(work, 'listeners.json')))
for l in d:
    if l['name'] != 'virtualInbound':
        continue
    for fc in l.get('filterChains', []):
        if fc.get('filterChainMatch', {}).get('destinationPort') != 8001:
            continue
        print('chain match:', json.dumps(fc.get('filterChainMatch')))
        for f in fc.get('filters', []):
            if 'http_connection_manager' in f.get('name', ''):
                names = [h.get('name') for h in f['typedConfig'].get('httpFilters', [])]
                print('http filters:', names)
PY

echo
echo "=============================================================="
echo "4. the client side pins the server identity over mTLS"
echo "=============================================================="
"$ISTIOCTL" proxy-config cluster "$CP_POD" -n "$NAMESPACE" --fqdn "$CONTROL_PLANE_HOST" -o json > "$WORK/clusters.json"
python3 - "$WORK" <<'PY'
import json, os, sys
work = sys.argv[1]
d = json.load(open(os.path.join(work, 'clusters.json')))
for c in d:
    if 'platform-control-plane' not in c.get('name', ''):
        continue
    for m in c.get('transportSocketMatches', []):
        tc = m.get('transportSocket', {}).get('typedConfig', {})
        common = tc.get('commonTlsContext', {})
        validation = common.get('combinedValidationContext', {}).get('defaultValidationContext', {})
        print(c.get('name'))
        print('   tlsMode:', m.get('match', {}).get('tlsMode'), '(istio == ISTIO_MUTUAL)')
        print('   sni:', tc.get('sni'))
        print('   pinned server identity:', json.dumps(validation.get('matchSubjectAltNames')))
        print('   alpn:', common.get('alpnProtocols'))
PY

echo
echo "=============================================================="
echo "5. plain HTTP from outside the mesh is rejected (STRICT mTLS)"
echo "=============================================================="
kubectl exec -n default probe-plaintext -- \
  curl -sS -m 10 -o /dev/null -w 'http status: %{http_code}\n' \
  "http://$GATEWAY/health" 2>&1 | tail -2

echo
echo "=============================================================="
echo "6. the authorization matrix"
echo "=============================================================="
# A freshly recreated endpoint is not in the sidecar's registry for a few
# seconds, and the request then falls through to the passthrough cluster and
# fails. Retry before believing a result.
probe_code() {
  local probe="$1" url="$2"
  shift 2
  local code=""
  for _ in 1 2 3 4 5; do
    code="$(kubectl exec -n "$NAMESPACE" "$probe" -- \
      curl -s -m 10 -o /dev/null -w '%{http_code}' "$@" "$url" 2>/dev/null)"
    [ "$code" != "000" ] && [ -n "$code" ] && break
    sleep 2
  done
  echo "${code:-000}"
}

printf '%-22s %-26s %-26s %-26s %-26s %-26s %s\n' "probe" "gateway /api/agents" "cp /platform/v1/agents" "cp /platform/v1/catalog/models" "cp /platform/v1/quota" "cp /platform/v1/auth/me" "console /"
for probe in probe-outsider probe-control-plane probe-console probe-gateway; do
  gateway_code="$(probe_code "$probe" "http://$GATEWAY/api/agents")"
  cp_code="$(probe_code "$probe" "http://$CONTROL_PLANE/platform/v1/agents" \
    -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice')"
  # A sub path, not just the collection: Istio matches the paths of the
  # policy exactly unless they end in "*", and the console really does
  # call /catalog/models.
  catalog_code="$(probe_code "$probe" "http://$CONTROL_PLANE/platform/v1/catalog/models" \
    -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice')"
  quota_code="$(probe_code "$probe" "http://$CONTROL_PLANE/platform/v1/quota/alice" \
    -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice')"
  # The console signs the browser in through these paths. The mesh used to
  # answer 403 here; dev mode hid it because the console fell back to the
  # placeholder identity headers, so only the console identity may reach it.
  # 200 with {"authenticated": false} is the expected answer without a
  # session: it means the request arrived at the app.
  auth_code="$(probe_code "$probe" "http://$CONTROL_PLANE/platform/v1/auth/me")"
  console_code="$(probe_code "$probe" "http://$CONSOLE/")"
  printf '%-22s %-26s %-26s %-26s %-26s %-26s %s\n' "$probe" "$gateway_code" "$cp_code" "$catalog_code" "$quota_code" "$auth_code" "$console_code"
done

echo
echo "=============================================================="
echo "7. the denial body, so a mesh denial is not confused with an app error"
echo "=============================================================="
echo "-- the outsider against the gateway:"
kubectl exec -n "$NAMESPACE" probe-outsider -- \
  curl -s -m 10 "http://$GATEWAY/api/agents" 2>&1 | head -2
echo "-- the outsider against the control plane:"
kubectl exec -n "$NAMESPACE" probe-outsider -- \
  curl -s -m 10 "http://$CONTROL_PLANE/platform/v1/agents" 2>&1 | head -2
echo "-- the console identity against the control plane (allowed):"
kubectl exec -n "$NAMESPACE" probe-console -- \
  curl -s -m 10 -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  "http://$CONTROL_PLANE/platform/v1/agents" 2>&1 | head -3
