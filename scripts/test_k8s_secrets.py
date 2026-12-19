"""k8s-secrets.sh must not blank live Secret keys when env is unset."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "k8s-secrets.sh"

REQUIRED_ENV = {
    "AUTH_JWT_SECRET": "test-jwt",
    "DEER_FLOW_INTERNAL_AUTH_TOKEN": "test-internal",
    "PLATFORM_DEERFLOW_ADMIN_PASSWORD": "test-admin",
    "PLATFORM_DEERFLOW_SERVICE_PASSWORD": "test-service",
}

# Markers stand in for live Secret material. They are not real credentials.
LIVE_LOKI_URL = "http://live-loki.example:3100"
LIVE_METRICS_TOKEN = "live-metrics-token-marker"
ENV_LOKI_URL = "http://env-loki.example:3100"
ENV_METRICS_TOKEN = "env-metrics-token-marker"
DEFAULT_LOKI_URL = "http://loki.agent-platform.svc.cluster.local:3100"

KUBECTL_STUB = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["KUBECTL_STUB_STATE"])
live_path = state / "live-secret.json"
applied_path = state / "applied-literals.json"
create_args_path = state / "create-args.json"

def literals_from(argv):
    found = {}
    for item in argv:
        if item.startswith("--from-literal="):
            key, _, value = item[len("--from-literal="):].partition("=")
            found[key] = value
    return found

if args[:2] == ["get", "namespace"]:
    raise SystemExit(0)

if args[:2] == ["create", "namespace"]:
    raise SystemExit(0)

if args[:2] == ["get", "secret"]:
    name = args[2] if len(args) > 2 else ""
    if name != "platform-secrets" or not live_path.exists():
        raise SystemExit(1)
    if "-o" in args and "json" in args:
        sys.stdout.write(live_path.read_text(encoding="utf-8"))
    raise SystemExit(0)

if args[:3] == ["create", "secret", "generic"]:
    name = args[3] if len(args) > 3 else ""
    if name == "platform-secrets":
        create_args_path.write_text(json.dumps(args), encoding="utf-8")
        applied_path.write_text(json.dumps(literals_from(args)), encoding="utf-8")
    sys.stdout.write("apiVersion: v1\nkind: Secret\nmetadata:\n  name: " + name + "\n")
    raise SystemExit(0)

if args[:1] == ["apply"]:
    sys.stdin.read()
    raise SystemExit(0)

sys.stderr.write("unexpected kubectl invocation\n")
raise SystemExit(2)
"""


def encode_secret(data: dict[str, str]) -> str:
    encoded = {
        key: base64.b64encode(value.encode()).decode() for key, value in data.items()
    }
    return json.dumps({"apiVersion": "v1", "kind": "Secret", "data": encoded})


class SecretsPreserveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.work = Path(self.tmpdir.name)
        scripts = self.work / "scripts"
        scripts.mkdir()
        shutil.copy(SCRIPT, scripts / "k8s-secrets.sh")
        (scripts / "k8s-secrets.sh").chmod(
            (scripts / "k8s-secrets.sh").stat().st_mode | stat.S_IEXEC
        )
        self.bin = self.work / "bin"
        self.bin.mkdir()
        stub = self.bin / "kubectl"
        stub.write_text(KUBECTL_STUB, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.state = self.work / "state"
        self.state.mkdir()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def run_secrets(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env.update(REQUIRED_ENV)
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env["KUBECTL_STUB_STATE"] = str(self.state)
        env["PLATFORM_NAMESPACE"] = "agent-platform"
        for key in (
            "PLATFORM_LOKI_URL",
            "PLATFORM_METRICS_TOKEN",
            "OPENROUTER_API_KEY",
            "DEEPSEEK_API_KEY",
            "FEISHU_APP_ID",
            "FEISHU_APP_SECRET",
            "PLATFORM_PUBLIC_URL",
            "PLATFORM_ADMIN_SUBJECTS",
            "FEISHU_VERIFICATION_TOKEN",
            "FEISHU_ENCRYPT_KEY",
            "PLATFORM_CHANNEL_FEISHU_ENABLED",
            "PLATFORM_CHANNEL_FEISHU_API_BASE",
        ):
            env.pop(key, None)
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            ["bash", str(self.work / "scripts" / "k8s-secrets.sh")],
            cwd=self.work,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        applied = self.state / "applied-literals.json"
        self.assertTrue(applied.exists())
        return json.loads(applied.read_text(encoding="utf-8"))

    def write_live(self, data: dict[str, str]) -> None:
        (self.state / "live-secret.json").write_text(
            encode_secret(data), encoding="utf-8"
        )

    def test_script_does_not_default_optional_keys_to_empty(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn('loki-url="${PLATFORM_LOKI_URL:-}"', text)
        self.assertNotIn('metrics-token="${PLATFORM_METRICS_TOKEN:-}"', text)
        self.assertIn("resolve_optional", text)
        self.assertIn("live_secret_value", text)

    def test_first_deploy_defaults_loki_url_and_leaves_metrics_token_empty(self) -> None:
        literals = self.run_secrets()
        self.assertEqual(literals["loki-url"], DEFAULT_LOKI_URL)
        self.assertEqual(literals["metrics-token"], "")

    def test_unset_env_preserves_live_loki_url_and_metrics_token(self) -> None:
        self.write_live(
            {
                "loki-url": LIVE_LOKI_URL,
                "metrics-token": LIVE_METRICS_TOKEN,
            }
        )
        literals = self.run_secrets()
        self.assertEqual(literals["loki-url"], LIVE_LOKI_URL)
        self.assertEqual(literals["metrics-token"], LIVE_METRICS_TOKEN)

    def test_empty_env_does_not_blank_live_keys(self) -> None:
        self.write_live(
            {
                "loki-url": LIVE_LOKI_URL,
                "metrics-token": LIVE_METRICS_TOKEN,
            }
        )
        literals = self.run_secrets(
            {"PLATFORM_LOKI_URL": "", "PLATFORM_METRICS_TOKEN": ""}
        )
        self.assertEqual(literals["loki-url"], LIVE_LOKI_URL)
        self.assertEqual(literals["metrics-token"], LIVE_METRICS_TOKEN)

    def test_non_empty_env_overrides_live_keys(self) -> None:
        self.write_live(
            {
                "loki-url": LIVE_LOKI_URL,
                "metrics-token": LIVE_METRICS_TOKEN,
            }
        )
        literals = self.run_secrets(
            {
                "PLATFORM_LOKI_URL": ENV_LOKI_URL,
                "PLATFORM_METRICS_TOKEN": ENV_METRICS_TOKEN,
            }
        )
        self.assertEqual(literals["loki-url"], ENV_LOKI_URL)
        self.assertEqual(literals["metrics-token"], ENV_METRICS_TOKEN)

    def test_empty_live_loki_url_gets_in_cluster_default(self) -> None:
        self.write_live({"loki-url": "", "metrics-token": LIVE_METRICS_TOKEN})
        literals = self.run_secrets()
        self.assertEqual(literals["loki-url"], DEFAULT_LOKI_URL)
        self.assertEqual(literals["metrics-token"], LIVE_METRICS_TOKEN)


if __name__ == "__main__":
    unittest.main()
