#!/usr/bin/env bash
# Install the Istio control plane and turn on the Envoy access log.
#
# The version matters: Istio only supports a window of Kubernetes versions.
# OrbStack currently ships Kubernetes 1.36, which needs Istio 1.31 or newer
# (1.18 refuses to install on it).
#
# The resource overrides keep the control plane small enough for a single
# node development cluster.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ISTIO_VERSION="${ISTIO_VERSION:-1.31.4}"
ISTIO_DIR="${ISTIO_DIR:-/tmp/istio-${ISTIO_VERSION}}"
ISTIOCTL="${ISTIOCTL:-$ISTIO_DIR/bin/istioctl}"
OS="osx"
ARCH="arm64"
case "$(uname -s)" in
  Linux) OS="linux" ;;
esac
case "$(uname -m)" in
  x86_64) ARCH="amd64" ;;
  aarch64) ARCH="arm64" ;;
esac

if [ ! -x "$ISTIOCTL" ]; then
  echo "==> downloading Istio $ISTIO_VERSION"
  curl -sSL --max-time 600 -o "/tmp/istio-${ISTIO_VERSION}.tar.gz" \
    "https://github.com/istio/istio/releases/download/${ISTIO_VERSION}/istio-${ISTIO_VERSION}-${OS}-${ARCH}.tar.gz"
  tar xzf "/tmp/istio-${ISTIO_VERSION}.tar.gz" -C /tmp
fi

echo "==> installing the Istio control plane"
"$ISTIOCTL" install \
  --manifests "$ISTIO_DIR/manifests" \
  --set profile=default \
  --set values.pilot.resources.requests.cpu=200m \
  --set values.pilot.resources.requests.memory=1Gi \
  --set values.global.proxy.resources.requests.cpu=10m \
  --set values.global.proxy.resources.requests.memory=64Mi \
  --set values.gateways.istio-ingressgateway.resources.requests.cpu=50m \
  --set values.gateways.istio-ingressgateway.resources.requests.memory=64Mi \
  -y

echo "==> turning on the Envoy access log"
kubectl patch configmap istio -n istio-system --type merge -p '{"data":{"mesh":"accessLogFile: /dev/stdout\naccessLogFormat: |\n  %START_TIME% \"%REQ(:METHOD)% %REQ(X-FORWARDED-FOR)% %REQ(:PATH)% %PROTOCOL% %RESPONSE_CODE% %RESPONSE_FLAGS% %UPSTREAM_HOST%\n"}}'

echo "the Istio control plane is ready"
