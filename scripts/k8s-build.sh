#!/usr/bin/env bash
# Build the images the cluster runs.
#
# The gateway image extends the upstream DeerFlow image with the platform
# middleware package; the console image is nginx plus the static assets.
#
# Every image gets two tags:
#   * the immutable version tag (v<date>-<git sha>) -- this is what a release
#     is identified by, so a rollback has a concrete target;
#   * :latest -- convenience for local runs only.
# The committed manifests keep convenience tags for these local images.
# Digest pins are only valid after a registry push: OrbStack cannot pull
# `name:tag@sha256:…` for an image that exists only on this machine.
# make k8s-up rewrites the local refs to ${VERSION}.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VERSION="${PLATFORM_IMAGE_VERSION:-v$(date +%Y%m%d)-$(git rev-parse --short HEAD 2>/dev/null || echo local)}"
echo "==> the image version is ${VERSION}"
printf '%s\n' "$VERSION" > "$ROOT/.platform-image-version"

echo "==> the control plane"
docker build -f control-plane/Dockerfile \
  -t my-agent-platform-control-plane:${VERSION} \
  -t my-agent-platform-control-plane:latest .

echo "==> the console"
docker build -f deploy/k8s/Dockerfile.console \
  -t my-agent-platform-console:${VERSION} \
  -t my-agent-platform-console:latest .

echo "==> the gateway (upstream DeerFlow plus the platform middlewares)"
docker build -f deploy/k8s/Dockerfile.gateway \
  -t deerflow-gateway:${VERSION} \
  -t deerflow-gateway:platform .

# The sandbox provisioner is upstream code, so it is built from the DeerFlow
# checkout rather than from this repository.
DEER_FLOW_SRC="${DEER_FLOW_SRC:-/tmp/deer-flow}"
if [ -d "$DEER_FLOW_SRC/docker/provisioner" ]; then
  echo "==> the sandbox provisioner"
  docker build \
    --build-arg PIP_INDEX_URL="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}" \
    -t deerflow-provisioner:${VERSION} \
    -t deerflow-provisioner:local "$DEER_FLOW_SRC/docker/provisioner"
else
  echo "skipping the sandbox provisioner: DEER_FLOW_SRC=$DEER_FLOW_SRC is not a DeerFlow checkout" >&2
fi

echo "the images are ready (${VERSION})"
