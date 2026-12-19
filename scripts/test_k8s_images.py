"""Local image rewrite and digest-pin rules, without Docker or a cluster."""

from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from k8s_images import (
    LOCAL_IMAGE_DEFAULT_TAGS,
    MANIFEST_DIR,
    image_repository,
    is_local_image,
    rewrite_manifest_text,
    unpin_local_manifest_text,
)


def load_script(filename: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PIN = load_script("k8s-pin-digests.py", "k8s_pin_digests")
APPLY = load_script("k8s-apply-local-images.py", "k8s_apply_local_images")

CONTROL_PLANE_PINNED = """\
      containers:
        - name: control-plane
          image: my-agent-platform-control-plane:latest@sha256:280fec72cf27c3a17d1fe0154d2334d068a534e95639f91ab9688172e6d189ca
          # pinned from my-agent-platform-control-plane:latest
          imagePullPolicy: IfNotPresent
"""

LOKI_PINNED = """\
      containers:
        - name: loki
          image: grafana/loki:3.5.1@sha256:a74594532eec4cc313401beedc4dd2708c43674c032084b1aeb87c14a5be1745
          # pinned from grafana/loki:3.5.1
          imagePullPolicy: IfNotPresent
"""


class ImageReferenceTest(unittest.TestCase):
    def test_repository_strips_tag_and_digest(self):
        self.assertEqual(
            image_repository(
                "my-agent-platform-console:latest@sha256:8cdde07283be6de04ce9c37f2c30ee58deccd46084e83459966eecfbec6c3fdc"
            ),
            "my-agent-platform-console",
        )
        self.assertEqual(image_repository("grafana/loki:3.5.1"), "grafana/loki")
        self.assertEqual(image_repository("postgres:16-alpine"), "postgres")

    def test_public_images_are_not_local(self):
        self.assertFalse(is_local_image("postgres:16-alpine@sha256:890480b08124ce7f79960a9bb16fe39729aa302bd384bfd7c408fee6c8f7adb7"))
        self.assertFalse(is_local_image("grafana/promtail:3.5.1"))
        self.assertTrue(is_local_image("deerflow-gateway:platform"))


class RewriteTest(unittest.TestCase):
    def test_rewrite_replaces_stale_local_digest_with_version_tag(self):
        rewritten = rewrite_manifest_text(CONTROL_PLANE_PINNED, "v20261219-ddf8493")
        self.assertIn("image: my-agent-platform-control-plane:v20261219-ddf8493", rewritten)
        self.assertNotIn("@sha256:", rewritten)
        self.assertNotIn("pinned from", rewritten)
        self.assertIn("imagePullPolicy: IfNotPresent", rewritten)

    def test_rewrite_leaves_registry_digest_pins_intact(self):
        rewritten = rewrite_manifest_text(LOKI_PINNED, "v20261219-ddf8493")
        self.assertEqual(rewritten, LOKI_PINNED)

    def test_unpin_restores_convenience_tags(self):
        unpinned = unpin_local_manifest_text(CONTROL_PLANE_PINNED)
        self.assertIn("image: my-agent-platform-control-plane:latest", unpinned)
        self.assertNotIn("@sha256:", unpinned)


class CommittedManifestTest(unittest.TestCase):
    def test_committed_local_images_are_tags(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = APPLY.check_manifests()
        self.assertEqual(status, 0, stderr.getvalue())

    def test_committed_registry_images_stay_digest_pinned(self):
        public = []
        for path in sorted(MANIFEST_DIR.glob("*.yaml")):
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped.startswith("image:"):
                    continue
                reference = stripped.split(":", 1)[1].strip()
                if not is_local_image(reference):
                    public.append((path.name, reference))
        self.assertTrue(public, "expected registry images in the manifests")
        for name, reference in public:
            self.assertIn("@sha256:", reference, f"{name}: {reference} lost its digest pin")

    def test_rewrite_of_committed_workloads_uses_version_and_keeps_public_pins(self):
        version = "v20261219-ddf8493"
        local_hits = 0
        public_hits = 0
        for path in sorted(MANIFEST_DIR.glob("*.yaml")):
            original = path.read_text(encoding="utf-8")
            rewritten = rewrite_manifest_text(original, version)
            for line in rewritten.splitlines():
                stripped = line.strip()
                if not stripped.startswith("image:"):
                    continue
                reference = stripped.split(":", 1)[1].strip()
                if is_local_image(reference):
                    local_hits += 1
                    repo = image_repository(reference)
                    self.assertEqual(reference, f"{repo}:{version}")
                    self.assertNotIn("@sha256:", reference)
                else:
                    public_hits += 1
                    self.assertIn("@sha256:", reference)
        self.assertGreaterEqual(local_hits, 4)
        self.assertGreaterEqual(public_hits, 4)
        self.assertEqual(set(LOCAL_IMAGE_DEFAULT_TAGS), {
            "my-agent-platform-control-plane",
            "my-agent-platform-console",
            "deerflow-gateway",
            "deerflow-provisioner",
        })


class PinDigestsTest(unittest.TestCase):
    def test_write_does_not_pin_local_images_without_repo_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "20-control-plane.yaml"
            manifest.write_text(
                "          image: my-agent-platform-control-plane:latest\n",
                encoding="utf-8",
            )
            with mock.patch.object(PIN, "MANIFEST_DIR", Path(tmp)), mock.patch.object(
                PIN, "digest_of", return_value=("sha256:deadbeef", False)
            ), redirect_stdout(io.StringIO()):
                PIN.process(manifest, write=True)
            self.assertEqual(
                manifest.read_text(encoding="utf-8"),
                "          image: my-agent-platform-control-plane:latest\n",
            )

    def test_write_still_pins_registry_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "36-loki.yaml"
            manifest.write_text("          image: grafana/loki:3.5.1\n", encoding="utf-8")
            digest = "sha256:a74594532eec4cc313401beedc4dd2708c43674c032084b1aeb87c14a5be1745"
            with mock.patch.object(PIN, "MANIFEST_DIR", Path(tmp)), mock.patch.object(
                PIN, "digest_of", return_value=(digest, True)
            ), redirect_stdout(io.StringIO()):
                PIN.process(manifest, write=True)
            text = manifest.read_text(encoding="utf-8")
            self.assertIn(f"image: grafana/loki:3.5.1@{digest}", text)
            self.assertIn("# pinned from grafana/loki:3.5.1", text)

    def test_check_allows_unpinned_local_tags_and_requires_registry_pins(self):
        remaining = PIN.scan_unpinned()
        local = [item for item in remaining if is_local_image(item[1])]
        public = [item for item in remaining if not is_local_image(item[1])]
        self.assertTrue(local, "local convenience tags should remain unpinned")
        self.assertEqual(public, [])


class VersionStampTest(unittest.TestCase):
    def test_print_version_prefers_env_then_stamp(self):
        with mock.patch.dict("os.environ", {"PLATFORM_IMAGE_VERSION": "vfrom-env"}, clear=False):
            self.assertEqual(APPLY.resolve_version(), "vfrom-env")
        with tempfile.TemporaryDirectory() as tmp:
            stamp = Path(tmp) / ".platform-image-version"
            stamp.write_text("vfrom-stamp\n", encoding="utf-8")
            env = {k: v for k, v in __import__("os").environ.items() if k != "PLATFORM_IMAGE_VERSION"}
            with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(
                APPLY, "VERSION_STAMP", stamp
            ):
                self.assertEqual(APPLY.resolve_version(), "vfrom-stamp")


if __name__ == "__main__":
    unittest.main()
