"""Langfuse manifests, Compose overlay, and Gateway wiring without a cluster."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LANGFUSE_MANIFEST = ROOT / "deploy" / "k8s" / "38-langfuse.yaml"
GATEWAY_MANIFEST = ROOT / "deploy" / "k8s" / "30-deerflow-gateway.yaml"
CANARY_MANIFEST = ROOT / "deploy" / "k8s" / "35-deerflow-gateway-canary.yaml"
SECRETS_EXAMPLE = ROOT / "deploy" / "k8s" / "05-secrets.example.yaml"
LANGFUSE_SECRETS_EXAMPLE = ROOT / "deploy" / "k8s" / "06-langfuse-secrets.example.yaml"
COMPOSE = ROOT / "docker-compose.yml"
COMPOSE_LANGFUSE = ROOT / "docker-compose.langfuse.yml"
K8S_UP = ROOT / "scripts" / "k8s-up.sh"
K8S_SECRETS = ROOT / "scripts" / "k8s-secrets.sh"
ENV_EXAMPLE = ROOT / ".env.example"

PINNED_IMAGES = {
    "langfuse/langfuse:4.101.0@sha256:4992628a2ba61e49224819c66a7de2aac7a0c7255ee51e1023ee492480ca0a47",
    "langfuse/langfuse-worker:4.101.0@sha256:870d9eda1a14f7667a13c2078a966a5968e932ac156f23651737d488a7729a85",
    "clickhouse/clickhouse-server:26.3.62.3@sha256:de3e47c64078aa196dae2349e048fc98ba81947f651f5c20e06e46baea8ae40a",
    "cgr.dev/chainguard/minio@sha256:a9e0dbb756a51d4fdbf529f1b8918ef497578517cb964d9a1c57ab7978dacd4a",
}

REAL_KEY = re.compile(r"(pk-lf-|sk-lf-)[0-9a-f]{16,}")


def load_docs(path: Path) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def gateway_env(path: Path) -> dict[str, dict]:
    deployments = [
        doc
        for doc in load_docs(path)
        if doc.get("kind") == "Deployment"
        and "gateway" in doc.get("metadata", {}).get("name", "")
    ]
    container = deployments[0]["spec"]["template"]["spec"]["containers"][0]
    return {item["name"]: item for item in container["env"]}


class LangfuseManifestTest(unittest.TestCase):
    def test_official_langfuse_images_are_pinned(self):
        images = []
        for doc in load_docs(LANGFUSE_MANIFEST):
            if doc.get("kind") != "Deployment":
                continue
            for container in doc["spec"]["template"]["spec"]["containers"]:
                images.append(container["image"])
        for expected in PINNED_IMAGES:
            self.assertIn(expected, images)
        self.assertTrue(any(image.startswith("langfuse/langfuse:") for image in images))
        self.assertTrue(any(image.startswith("langfuse/langfuse-worker:") for image in images))
        for image in images:
            self.assertIn("@sha256:", image)

    def test_rwo_volumes_recreate(self):
        docs = load_docs(LANGFUSE_MANIFEST)
        claims = {
            doc["metadata"]["name"]: doc
            for doc in docs
            if doc.get("kind") == "PersistentVolumeClaim"
        }
        for name in (
            "langfuse-postgres-data",
            "langfuse-clickhouse-data",
            "langfuse-minio-data",
        ):
            self.assertEqual(claims[name]["spec"]["accessModes"], ["ReadWriteOnce"])
        deployments = {
            doc["metadata"]["name"]: doc
            for doc in docs
            if doc.get("kind") == "Deployment"
        }
        for name in ("langfuse-postgres", "langfuse-clickhouse", "langfuse-minio"):
            self.assertEqual(deployments[name]["spec"]["strategy"]["type"], "Recreate")

    def test_web_and_worker_bind_all_interfaces(self):
        deployments = {
            doc["metadata"]["name"]: doc
            for doc in load_docs(LANGFUSE_MANIFEST)
            if doc.get("kind") == "Deployment"
        }
        for name in ("langfuse-web", "langfuse-worker"):
            env = {
                item["name"]: item
                for item in deployments[name]["spec"]["template"]["spec"]["containers"][0]["env"]
            }
            self.assertEqual(env["HOSTNAME"]["value"], "0.0.0.0", name)

    def test_langfuse_pods_stay_out_of_the_mesh(self):
        for doc in load_docs(LANGFUSE_MANIFEST):
            if doc.get("kind") != "Deployment":
                continue
            annotations = doc["spec"]["template"]["metadata"].get("annotations", {})
            self.assertEqual(annotations.get("sidecar.istio.io/inject"), "false")

    def test_manifests_name_secret_keys_not_values(self):
        text = LANGFUSE_MANIFEST.read_text(encoding="utf-8")
        self.assertIn("key: langfuse-public-key", text)
        self.assertIn("key: langfuse-secret-key", text)
        self.assertIn("key: langfuse-encryption-key", text)
        self.assertNotRegex(text, REAL_KEY)
        self.assertNotIn("sk-lf-", text)
        self.assertNotIn("pk-lf-", text)

    def test_secret_examples_use_placeholders(self):
        platform = SECRETS_EXAMPLE.read_text(encoding="utf-8")
        langfuse = LANGFUSE_SECRETS_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn('langfuse-public-key: ""', platform)
        self.assertIn('langfuse-secret-key: ""', platform)
        self.assertIn("langfuse-encryption-key: CHANGE_ME", langfuse)
        self.assertNotRegex(platform, REAL_KEY)
        self.assertNotRegex(langfuse, REAL_KEY)


class GatewayTracingWiringTest(unittest.TestCase):
    def test_embedded_observations(self):
        docs = load_docs(ROOT / "deploy/k8s/20-control-plane.yaml")
        spec = next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"]["spec"]
        env = {item["name"]: item for item in spec["containers"][0]["env"]}
        compose = load_docs(COMPOSE)[0]["services"]["control-plane"]["environment"]
        for suffix in ("PUBLIC_KEY", "SECRET_KEY"):
            name = "PLATFORM_LANGFUSE_" + suffix
            ref = env[name]["valueFrom"]["secretKeyRef"]
            self.assertEqual(ref["name"], "platform-secrets")
            self.assertEqual(ref["key"], "langfuse-" + suffix.lower().replace("_", "-"))
            self.assertTrue(ref["optional"])
            self.assertEqual(compose[name], "${LANGFUSE_" + suffix + ":-}")
        policy = (ROOT / "deploy/istio/20-authorization-policy.yaml").read_text()
        self.assertIn('"/platform/v1/langfuse*"', policy)

    def test_stable_gateway_reads_langfuse_keys_from_secret(self):
        env = gateway_env(GATEWAY_MANIFEST)
        self.assertEqual(env["LANGFUSE_TRACING"]["value"], "true")
        self.assertEqual(
            env["LANGFUSE_PUBLIC_KEY"]["valueFrom"]["secretKeyRef"]["key"],
            "langfuse-public-key",
        )
        self.assertEqual(
            env["LANGFUSE_SECRET_KEY"]["valueFrom"]["secretKeyRef"]["key"],
            "langfuse-secret-key",
        )
        self.assertEqual(
            env["LANGFUSE_BASE_URL"]["value"],
            "http://langfuse-web.agent-platform.svc.cluster.local:3000",
        )
        self.assertNotIn("value", env["LANGFUSE_PUBLIC_KEY"])
        self.assertNotIn("value", env["LANGFUSE_SECRET_KEY"])

    def test_canary_gateway_carries_the_same_langfuse_env(self):
        env = gateway_env(CANARY_MANIFEST)
        self.assertEqual(env["LANGFUSE_TRACING"]["value"], "true")
        self.assertEqual(
            env["LANGFUSE_BASE_URL"]["value"],
            "http://langfuse-web.agent-platform.svc.cluster.local:3000",
        )
        self.assertEqual(
            env["LANGFUSE_SECRET_KEY"]["valueFrom"]["secretKeyRef"]["key"],
            "langfuse-secret-key",
        )

    def test_k8s_up_applies_langfuse_after_the_log_lane(self):
        text = K8S_UP.read_text(encoding="utf-8")
        self.assertIn("kubectl apply -f deploy/k8s/36-loki.yaml", text)
        self.assertIn("kubectl apply -f deploy/k8s/38-langfuse.yaml", text)
        self.assertLess(
            text.index("deploy/k8s/36-loki.yaml"),
            text.index("deploy/k8s/38-langfuse.yaml"),
        )
        self.assertIn("kubectl rollout status deployment/langfuse-web", text)

    def test_k8s_secrets_preserves_langfuse_keys(self):
        text = K8S_SECRETS.read_text(encoding="utf-8")
        self.assertIn("prefer_env_or_live", text)
        self.assertIn("langfuse-public-key", text)
        self.assertIn("langfuse-secret-key", text)
        self.assertIn("langfuse-secrets", text)


class ComposeLangfuseTest(unittest.TestCase):
    def test_compose_pins_official_images_and_profile(self):
        payload = yaml.safe_load(COMPOSE_LANGFUSE.read_text(encoding="utf-8"))
        services = payload["services"]
        self.assertEqual(services["langfuse-web"]["image"], "langfuse/langfuse:4.101.0")
        self.assertEqual(
            services["langfuse-worker"]["image"], "langfuse/langfuse-worker:4.101.0"
        )
        self.assertEqual(
            services["langfuse-clickhouse"]["image"],
            "clickhouse/clickhouse-server:26.3.62.3",
        )
        self.assertIn("@sha256:", services["langfuse-minio"]["image"])
        for name, service in services.items():
            self.assertEqual(service["profiles"], ["langfuse"], name)
        self.assertEqual(services["langfuse-worker"]["environment"]["HOSTNAME"], "0.0.0.0")
        self.assertEqual(services["langfuse-web"]["environment"]["HOSTNAME"], "0.0.0.0")

    def test_gateway_compose_reads_langfuse_env_from_the_host(self):
        payload = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        env = payload["services"]["deerflow-gateway"]["environment"]
        self.assertEqual(env["LANGFUSE_TRACING"], "${LANGFUSE_TRACING:-false}")
        self.assertEqual(env["LANGFUSE_PUBLIC_KEY"], "${LANGFUSE_PUBLIC_KEY:-}")
        self.assertEqual(env["LANGFUSE_SECRET_KEY"], "${LANGFUSE_SECRET_KEY:-}")
        self.assertEqual(
            env["LANGFUSE_BASE_URL"],
            "${LANGFUSE_BASE_URL:-http://langfuse-web:3000}",
        )

    def test_env_example_names_keys_without_values(self):
        text = ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn("LANGFUSE_PUBLIC_KEY=", text)
        self.assertIn("LANGFUSE_SECRET_KEY=", text)
        self.assertNotRegex(text, REAL_KEY)


if __name__ == "__main__":
    unittest.main()
