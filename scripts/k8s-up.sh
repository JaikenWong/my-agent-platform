#!/usr/bin/env bash
# Apply the platform to the current Kubernetes cluster.
#
# The order matters: the control plane generates the extensions document the
# gateway insists on finding at boot, so the gateway waits for it through an
# init container instead of crash looping.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

NAMESPACE="${PLATFORM_NAMESPACE:-agent-platform}"

# Local images are applied by version tag, not by the convenience tags in
# git and not by a digest. A digest pin of an unpushed image makes OrbStack
# ImagePullBackOff after a rebuild.
VERSION="$(python3 scripts/k8s-apply-local-images.py --print-version)"
echo "==> the local image version is ${VERSION}"

require_local_image() {
  local ref="$1"
  if command -v docker >/dev/null 2>&1; then
    if ! docker image inspect "$ref" >/dev/null 2>&1; then
      echo "missing local image ${ref}; run make k8s-build" >&2
      exit 1
    fi
  fi
}

require_local_image "my-agent-platform-control-plane:${VERSION}"
require_local_image "my-agent-platform-console:${VERSION}"
require_local_image "deerflow-gateway:${VERSION}"
require_local_image "deerflow-provisioner:${VERSION}"

apply_local() {
  python3 scripts/k8s-apply-local-images.py --version "$VERSION" "$1" | kubectl apply -f -
}

echo "==> the namespace"
kubectl apply -f deploy/k8s/00-namespace.yaml

echo "==> the secret"
./scripts/k8s-secrets.sh

echo "==> the configuration and the shared volumes"
kubectl apply -f deploy/k8s/10-config.yaml
kubectl apply -f deploy/k8s/15-volumes.yaml

echo "==> the datastores"
kubectl apply -f deploy/k8s/40-datastores.yaml
kubectl wait --for=condition=Ready pod -l app=postgres -n "$NAMESPACE" --timeout=180s
kubectl wait --for=condition=Ready pod -l app=redis -n "$NAMESPACE" --timeout=180s

echo "==> the control plane"
apply_local deploy/k8s/20-control-plane.yaml
kubectl apply -f deploy/k8s/21-metrics-scraper-sa.yaml
kubectl wait --for=condition=Ready pod -l app=platform-control-plane -n "$NAMESPACE" --timeout=300s

echo "==> the gateway"
apply_local deploy/k8s/30-deerflow-gateway.yaml
kubectl wait --for=condition=Ready pod -l app=deerflow-gateway -n "$NAMESPACE" --timeout=300s

echo "==> the log lane (Loki and the collector)"
kubectl apply -f deploy/k8s/36-loki.yaml
kubectl apply -f deploy/k8s/37-log-collector.yaml
# Recreate has a short window with no Ready Loki Pod; wait on the Deployment.
kubectl rollout status deployment/loki -n "$NAMESPACE" --timeout=180s

echo "==> self-hosted Langfuse"
kubectl apply -f deploy/k8s/38-langfuse.yaml
kubectl rollout status deployment/langfuse-postgres -n "$NAMESPACE" --timeout=180s
kubectl rollout status deployment/langfuse-clickhouse -n "$NAMESPACE" --timeout=300s
kubectl rollout status deployment/langfuse-redis -n "$NAMESPACE" --timeout=180s
kubectl rollout status deployment/langfuse-minio -n "$NAMESPACE" --timeout=180s
kubectl rollout status deployment/langfuse-web -n "$NAMESPACE" --timeout=300s
kubectl rollout status deployment/langfuse-worker -n "$NAMESPACE" --timeout=300s

echo "==> the console and the sandbox provisioner"
apply_local deploy/k8s/25-console.yaml
apply_local deploy/k8s/31-sandbox-provisioner.yaml
kubectl wait --for=condition=Ready pod -l app=platform-console -n "$NAMESPACE" --timeout=180s
kubectl wait --for=condition=Ready pod -l app=sandbox-provisioner -n "$NAMESPACE" --timeout=180s

echo "==> the mesh policies"
# The split policy replaced an older one that carried the canary host as its
# own name; it has to be removed or it swallows the gateway traffic.
kubectl delete virtualservice deerflow-gateway-canary -n "$NAMESPACE" --ignore-not-found
kubectl apply -f deploy/istio/

echo "the platform is running in ${NAMESPACE}"
