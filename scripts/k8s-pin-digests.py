#!/usr/bin/env python3
"""把 K8s 清单里的镜像引用固定成不可变 digest。

为什么：清单里写的是可变 tag（`:latest`）。这会让
`kubectl rollout undo` 拿到的是**新镜像**而不是旧镜像——回滚名义上存在，
实际拿不回旧版本。可回滚的前提是"发布物有不可变的身份"。

用法：
    scripts/k8s-pin-digests.py --check     # CI 用：没固定就退出码 1
    scripts/k8s-pin-digests.py --write     # 就地改写清单为 image@sha256:...

digest 从本地 Docker 守护进程解析：
  * 已推送到仓库的镜像取 ``RepoDigests[0]``；
  * 只有本地构建的镜像取镜像 ID（config digest），并在旁边留下原 tag 的注释。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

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


def digest_of(image: str) -> str | None:
    """The immutable identity of an image, or None when it cannot be resolved."""
    info = docker_inspect(image)
    if not info:
        return None
    digests = info.get("RepoDigests") or []
    for entry in digests:
        if "@sha256:" in entry:
            return entry.split("@", 1)[1]
    image_id = info.get("Id") or ""
    if image_id.startswith("sha256:"):
        return image_id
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

        digest = digest_of(reference)
        if digest is None:
            print(f"{path.name}: {reference} (本地没有这个镜像，解析不出 digest)")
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


def main() -> int:
    parser = argparse.ArgumentParser(description="pin the manifests to immutable digests")
    parser.add_argument("--write", action="store_true", help="rewrite the manifests")
    parser.add_argument("--check", action="store_true", help="fail when an image is not pinned")
    args = parser.parse_args()

    for manifest in sorted(MANIFEST_DIR.glob("*.yaml")):
        process(manifest, args.write)

    remaining = scan_unpinned()
    if args.check and remaining:
        print(f"\n{len(remaining)} 个镜像引用不是不可变的:", file=sys.stderr)
        for name, reference in remaining:
            print(f"  {name}: {reference}", file=sys.stderr)
        return 1
    if not remaining:
        print("\n所有镜像引用都已固定到不可变 digest")
    elif not args.write:
        print(f"\n（只读检查：{len(remaining)} 个引用可变；加 --write 就地改写）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
