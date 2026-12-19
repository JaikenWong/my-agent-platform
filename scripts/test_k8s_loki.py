"""Loki on OrbStack uses an RWO volume, so the Deployment must Recreate."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LOKI_MANIFEST = ROOT / "deploy" / "k8s" / "36-loki.yaml"
K8S_UP = ROOT / "scripts" / "k8s-up.sh"


def load_docs(path: Path) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


class LokiRolloutTest(unittest.TestCase):
    def test_loki_data_is_read_write_once(self):
        claims = [
            doc
            for doc in load_docs(LOKI_MANIFEST)
            if doc.get("kind") == "PersistentVolumeClaim"
            and doc.get("metadata", {}).get("name") == "loki-data"
        ]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]["spec"]["accessModes"], ["ReadWriteOnce"])

    def test_loki_deployment_recreates_instead_of_rolling(self):
        deployments = [
            doc
            for doc in load_docs(LOKI_MANIFEST)
            if doc.get("kind") == "Deployment"
            and doc.get("metadata", {}).get("name") == "loki"
        ]
        self.assertEqual(len(deployments), 1)
        spec = deployments[0]["spec"]
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["strategy"]["type"], "Recreate")
        volumes = spec["template"]["spec"]["volumes"]
        claim_names = [
            volume["persistentVolumeClaim"]["claimName"]
            for volume in volumes
            if "persistentVolumeClaim" in volume
        ]
        self.assertIn("loki-data", claim_names)

    def test_k8s_up_waits_for_loki_rollout(self):
        text = K8S_UP.read_text(encoding="utf-8")
        self.assertIn("kubectl apply -f deploy/k8s/36-loki.yaml", text)
        self.assertIn("kubectl rollout status deployment/loki", text)
        command_lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertFalse(
            any("app=loki" in line and "wait --for=condition=Ready" in line for line in command_lines)
        )


if __name__ == "__main__":
    unittest.main()
