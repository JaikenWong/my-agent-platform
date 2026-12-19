#!/usr/bin/env python3
"""Rewrite local image refs in K8s manifests to a just-built version tag.

`make k8s-up` pipes each workload manifest through this script so OrbStack
runs the images `make k8s-build` just tagged, even if the committed YAML
still carries a stale local digest.

Usage:
    python3 scripts/k8s-apply-local-images.py --version v20261219-ddf8493 \\
        deploy/k8s/20-control-plane.yaml
    python3 scripts/k8s-apply-local-images.py --print-version
    python3 scripts/k8s-apply-local-images.py --check-manifests
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from k8s_images import (
    LOCAL_IMAGE_DEFAULT_TAGS,
    ROOT,
    VERSION_STAMP,
    is_local_image,
    is_pinned,
    iter_manifest_images,
    rewrite_manifest_text,
)


def git_short_sha() -> str:
    try:
        raw = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return "local"
    sha = (raw.stdout or "").strip()
    return sha or "local"


def resolve_version() -> str:
    env_version = os.environ.get("PLATFORM_IMAGE_VERSION", "").strip()
    if env_version:
        return env_version
    if VERSION_STAMP.is_file():
        stamped = VERSION_STAMP.read_text(encoding="utf-8").strip()
        if stamped:
            return stamped
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"v{today}-{git_short_sha()}"


def check_manifests() -> int:
    """Fail when a committed local image is digest-pinned."""
    bad: list[str] = []
    for path, reference in iter_manifest_images():
        if is_local_image(reference) and is_pinned(reference):
            bad.append(f"{path.name}: {reference}")
    if bad:
        print(
            "local images must use tags, not unreproducible digests "
            "(OrbStack cannot pull them after a rebuild):",
            file=sys.stderr,
        )
        for item in bad:
            print(f"  {item}", file=sys.stderr)
        return 1
    missing = set(LOCAL_IMAGE_DEFAULT_TAGS)
    for _, reference in iter_manifest_images():
        missing.discard(reference.split("@", 1)[0].split(":")[0])
    if missing:
        print(
            "manifests are missing local image repositories: "
            + ", ".join(sorted(missing)),
            file=sys.stderr,
        )
        return 1
    print("local image refs use tags; registry digest pins are unchanged")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="rewrite local K8s image refs to a version tag"
    )
    parser.add_argument("--version", help="image version tag to apply")
    parser.add_argument(
        "--print-version",
        action="store_true",
        help="print the version k8s-up would use",
    )
    parser.add_argument(
        "--check-manifests",
        action="store_true",
        help="fail when committed local images are digest-pinned",
    )
    parser.add_argument("manifests", nargs="*", help="manifest files to rewrite")
    args = parser.parse_args()

    if args.print_version:
        print(resolve_version())
        return 0
    if args.check_manifests:
        return check_manifests()
    if not args.manifests:
        parser.error("pass at least one manifest, or use --print-version / --check-manifests")

    version = (args.version or resolve_version()).strip()
    if not version:
        print("image version is empty", file=sys.stderr)
        return 1

    chunks: list[str] = []
    for name in args.manifests:
        path = Path(name)
        chunks.append(rewrite_manifest_text(path.read_text(encoding="utf-8"), version))
    sys.stdout.write("".join(chunks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
