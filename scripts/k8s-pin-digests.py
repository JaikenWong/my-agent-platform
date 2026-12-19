#!/usr/bin/env python3
"""把 K8s 清单里的镜像引用固定成不可变 digest。

为什么：清单里写的是可变 tag（`:latest`）。这会让
`kubectl rollout undo` 拿到的是**新镜像**而不是旧镜像——回滚名义上存在，
实际拿不回旧版本。可回滚的前提是"发布物有不可变的身份"。

用法：
    scripts/k8s-pin-digests.py --check     # CI 用：仓库镜像没固定就退出码 1
    scripts/k8s-pin-digests.py --write     # 就地改写已推送镜像为 image@sha256:...

digest 从本地 Docker 守护进程解析：
  * 已推送到仓库的镜像取 ``RepoDigests[0]``；
  * 只有本地构建、从未推送的镜像**不钉 digest**。kubelet 拿到
    ``name:tag@sha256:…`` 会去仓库拉，OrbStack 上会 ImagePullBackOff。
    本地发布走版本 tag，由 ``scripts/k8s-apply-local-images.py`` 在
    ``make k8s-up`` 时写入。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from k8s_images import is_local_image

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_DIR = ROOT / "deploy" / "k8s"

IMAGE_RE = re.compile(r"^(\s*)image:\s*(\S+)\s*$")
MUTABLE = (":latest",)


def docker_inspect(image: str) -> dict | None:
    try:
        raw = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if raw.returncode != 0:
        return None
    try:
        payload = json.loads(raw.stdout)
    except ValueError:
        return None
    return payload[0] if payload else None


def digest_of(image: str) -> tuple[str, bool] | None:
    """Return ``(digest, from_registry)``, or None when it cannot be resolved.

    ``from_registry`` is True only when Docker reports a RepoDigest. A local
    image ID is not pullable by digest on OrbStack.
    """
    info = docker_inspect(image)
    if not info:
        return None
    digests = info.get("RepoDigests") or []
    for entry in digests:
        if "@sha256:" in entry:
            return entry.split("@", 1)[1], True
    image_id = info.get("Id") or ""
    if image_id.startswith("sha256:"):
        return image_id, False
    return None


def is_pinned(reference: str) -> bool:
    return "@sha256:" in reference


def process(path: Path, write: bool) -> None:
    """Pin the images of one manifest, in place when *write* is set."""
    lines = path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    dirty = False

    for line in lines:
        match = IMAGE_RE.match(line)
        if not match:
            out.append(line)
            continue

        indent, reference = match.group(1), match.group(2)
        if is_pinned(reference):
            out.append(line)
            continue

        resolved = digest_of(reference)
        if resolved is None:
            print(f"{path.name}: {reference} (本地没有这个镜像，解析不出 digest)")
            out.append(line)
            continue

        digest, from_registry = resolved
        if is_local_image(reference) and not from_registry:
            print(
                f"{path.name}: {reference} "
                "(本地镜像未推送，保持 tag；digest 引用会 ImagePullBackOff)"
            )
            out.append(line)
            continue

        pinned = f"{reference.split('@')[0]}@{digest}"
        if write:
            out.append(f"{indent}image: {pinned}")
            out.append(f"{indent}# pinned from {reference}")
            dirty = True
            print(f"{path.name}: {reference} -> {pinned}")
        else:
            print(f"{path.name}: {reference} (可变 tag，可解析为 {pinned})")
            out.append(line)

    if write and dirty:
        path.write_text("\n".join(out) + "\n", encoding="utf-8")


def scan_unpinned() -> list[tuple[str, str]]:
    """Every image reference in the manifests that is not an immutable digest."""
    found: list[tuple[str, str]] = []
    for manifest in sorted(MANIFEST_DIR.glob("*.yaml")):
        for line in manifest.read_text(encoding="utf-8").splitlines():
            match = IMAGE_RE.match(line)
            if not match:
                continue
            reference = match.group(2)
            if not is_pinned(reference):
                found.append((manifest.name, reference))
    return found


def scan_unpinned_registry() -> list[tuple[str, str]]:
    """Unpinned images that are expected to carry a registry digest."""
    return [
        (name, reference)
        for name, reference in scan_unpinned()
        if not is_local_image(reference)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="pin the manifests to immutable digests")
    parser.add_argument("--write", action="store_true", help="rewrite the manifests")
    parser.add_argument("--check", action="store_true", help="fail when an image is not pinned")
    args = parser.parse_args()

    for manifest in sorted(MANIFEST_DIR.glob("*.yaml")):
        process(manifest, args.write)

    remaining_registry = scan_unpinned_registry()
    remaining_local = [
        (name, reference)
        for name, reference in scan_unpinned()
        if is_local_image(reference)
    ]
    if args.check and remaining_registry:
        print(f"\n{len(remaining_registry)} 个仓库镜像引用不是不可变的:", file=sys.stderr)
        for name, reference in remaining_registry:
            print(f"  {name}: {reference}", file=sys.stderr)
        return 1
    if remaining_local:
        print(
            f"\n本地镜像保持 tag（{len(remaining_local)} 个）；"
            "未推送前不要钉 digest。make k8s-up 会改写成刚构建的版本 tag。"
        )
        for name, reference in remaining_local:
            print(f"  {name}: {reference}")
    if not remaining_registry:
        print("\n仓库镜像引用都已固定到不可变 digest")
    elif not args.write:
        print(f"\n（只读检查：{len(remaining_registry)} 个仓库镜像引用可变；加 --write 就地改写）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
