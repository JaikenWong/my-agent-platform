"""Shared helpers for local Kubernetes image references.

Local OrbStack images are built on the machine and never pushed. A digest
reference (`name:tag@sha256:…`) makes kubelet try to pull that digest from a
registry, which fails with ImagePullBackOff. Public images keep their
registry digest pins; only the four images this repository builds are local.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_DIR = ROOT / "deploy" / "k8s"
VERSION_STAMP = ROOT / ".platform-image-version"

# Convenience tags written by scripts/k8s-build.sh. The cluster apply path
# rewrites these (and any leftover local digest pins) to the version tag.
LOCAL_IMAGE_DEFAULT_TAGS = {
    "my-agent-platform-control-plane": "latest",
    "my-agent-platform-console": "latest",
    "deerflow-gateway": "platform",
    "deerflow-provisioner": "local",
}

IMAGE_LINE_RE = re.compile(r"^(\s*)image:\s*(\S+)\s*$")
PINNED_FROM_RE = re.compile(r"^(\s*)# pinned from (\S+)\s*$")


def image_repository(reference: str) -> str:
    """Return the repository name without tag or digest."""
    name = reference.split("@", 1)[0]
    last_slash = name.rfind("/")
    last_colon = name.rfind(":")
    if last_colon > last_slash:
        return name[:last_colon]
    return name


def is_local_image(reference: str) -> bool:
    return image_repository(reference) in LOCAL_IMAGE_DEFAULT_TAGS


def is_pinned(reference: str) -> bool:
    return "@sha256:" in reference


def default_local_reference(repository: str) -> str:
    return f"{repository}:{LOCAL_IMAGE_DEFAULT_TAGS[repository]}"


def versioned_local_reference(repository: str, version: str) -> str:
    return f"{repository}:{version}"


def rewrite_manifest_text(text: str, version: str) -> str:
    """Point local image refs at *version*; leave registry images unchanged."""
    out: list[str] = []
    for line in text.splitlines():
        match = IMAGE_LINE_RE.match(line)
        if match and is_local_image(match.group(2)):
            indent, reference = match.group(1), match.group(2)
            repository = image_repository(reference)
            out.append(f"{indent}image: {versioned_local_reference(repository, version)}")
            continue
        pinned_from = PINNED_FROM_RE.match(line)
        if pinned_from and is_local_image(pinned_from.group(2)):
            continue
        out.append(line)
    rewritten = "\n".join(out)
    if text.endswith("\n"):
        rewritten += "\n"
    return rewritten


def unpin_local_manifest_text(text: str) -> str:
    """Restore local images to the convenience tags used before digest pinning."""
    out: list[str] = []
    for line in text.splitlines():
        match = IMAGE_LINE_RE.match(line)
        if match and is_local_image(match.group(2)):
            indent, reference = match.group(1), match.group(2)
            repository = image_repository(reference)
            out.append(f"{indent}image: {default_local_reference(repository)}")
            continue
        pinned_from = PINNED_FROM_RE.match(line)
        if pinned_from and is_local_image(pinned_from.group(2)):
            continue
        out.append(line)
    rewritten = "\n".join(out)
    if text.endswith("\n"):
        rewritten += "\n"
    return rewritten


def iter_manifest_images(manifest_dir: Path | None = None) -> list[tuple[Path, str]]:
    directory = manifest_dir or MANIFEST_DIR
    found: list[tuple[Path, str]] = []
    for manifest in sorted(directory.glob("*.yaml")):
        for line in manifest.read_text(encoding="utf-8").splitlines():
            match = IMAGE_LINE_RE.match(line)
            if match:
                found.append((manifest, match.group(2)))
    return found
