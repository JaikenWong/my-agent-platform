"""k8s-secrets.sh keeps live Langfuse keys when the environment is unset."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "k8s-secrets.sh"

REQUIRED_ENV = {
    "AUTH_JWT_SECRET": "jwt-test",
    "DEER_FLOW_INTERNAL_AUTH_TOKEN": "internal-test",
    "PLATFORM_DEERFLOW_ADMIN_PASSWORD": "admin-test",
    "PLATFORM_DEERFLOW_SERVICE_PASSWORD": "service-test",
}


def write_kubectl_stub(directory: Path, live: dict[str, dict[str, str]]) -> Path:
    stub = directory / "kubectl"
    live_path = directory / "live-secrets.json"
    applied_path = directory / "applied.yaml"
    live_path.write_text(__import__("json").dumps(live), encoding="utf-8")
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import base64
            import json
            import sys
            from pathlib import Path

            LIVE = json.loads(Path({str(live_path)!r}).read_text(encoding="utf-8"))
            APPLIED = Path({str(applied_path)!r})

            def main(argv):
                if argv[:2] == ["get", "namespace"]:
                    return 0
                if argv[:2] == ["create", "namespace"]:
                    return 0
                if argv[:2] == ["get", "secret"]:
                    name = argv[2]
                    data = LIVE.get(name)
                    if data is None:
                        return 1
                    if "-o" in argv and "json" in argv:
                        encoded = {{
                            key: base64.b64encode(value.encode()).decode()
                            for key, value in data.items()
                        }}
                        sys.stdout.write(json.dumps({{
                            "apiVersion": "v1",
                            "kind": "Secret",
                            "data": encoded,
                        }}))
                        return 0
                    key = ""
                    for item in argv:
                        if item.startswith("jsonpath={{.data."):
                            key = item[len("jsonpath={{.data.") : -1]
                    if not key:
                        return 0
                    value = data.get(key)
                    if value is None:
                        return 1
                    sys.stdout.write(base64.b64encode(value.encode()).decode())
                    return 0
                if argv[:2] == ["create", "secret"]:
                    data = {{}}
                    name = argv[3]
                    for item in argv:
                        if item.startswith("--from-literal="):
                            key, _, value = item[len("--from-literal=") :].partition("=")
                            data[key] = value
                    docs = []
                    if APPLIED.exists():
                        docs.append(APPLIED.read_text(encoding="utf-8"))
                    docs.append(json.dumps({{"name": name, "data": data}}))
                    APPLIED.write_text("\\n".join(docs) + "\\n", encoding="utf-8")
                    sys.stdout.write("apiVersion: v1\\nkind: Secret\\n")
                    return 0
                if argv[:1] == ["apply"]:
                    sys.stdin.read()
                    return 0
                sys.stderr.write("unexpected kubectl args: " + " ".join(argv) + "\\n")
                return 2

            if __name__ == "__main__":
                raise SystemExit(main(sys.argv[1:]))
            """
        ),
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return applied_path


def run_secrets(stub_dir: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(REQUIRED_ENV)
    env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"
    env["PLATFORM_NAMESPACE"] = "agent-platform"
    # Keep a developer's real .env from leaking into the stubbed run.
    env.pop("LANGFUSE_PUBLIC_KEY", None)
    env.pop("LANGFUSE_SECRET_KEY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def applied_secrets(path: Path) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    if not path.exists():
        return found
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = __import__("json").loads(line)
        found[payload["name"]] = payload["data"]
    return found


class LangfuseSecretPreserveTest(unittest.TestCase):
    def test_unset_env_keeps_live_langfuse_keys(self):
        live_public = "pk-lf-" + ("a" * 32)
        live_secret = "sk-lf-" + ("b" * 32)
        with tempfile.TemporaryDirectory() as raw:
            stub_dir = Path(raw)
            applied = write_kubectl_stub(
                stub_dir,
                {
                    "platform-secrets": {
                        "langfuse-public-key": live_public,
                        "langfuse-secret-key": live_secret,
                    },
                    "langfuse-secrets": {
                        "langfuse-postgres-password": "live-pg",
                        "langfuse-salt": "live-salt",
                        "langfuse-encryption-key": "c" * 64,
                        "langfuse-nextauth-secret": "live-nextauth",
                        "langfuse-clickhouse-password": "live-clickhouse",
                        "langfuse-redis-password": "live-redis",
                        "langfuse-minio-root-user": "langfuse",
                        "langfuse-minio-root-password": "live-minio",
                        "langfuse-init-user-email": "ops@example.test",
                        "langfuse-init-user-password": "live-init",
                    },
                },
            )
            result = run_secrets(stub_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            secrets = applied_secrets(applied)
            self.assertEqual(secrets["platform-secrets"]["langfuse-public-key"], live_public)
            self.assertEqual(secrets["platform-secrets"]["langfuse-secret-key"], live_secret)
            self.assertEqual(secrets["langfuse-secrets"]["langfuse-postgres-password"], "live-pg")
            self.assertNotIn(live_public, result.stdout)
            self.assertNotIn(live_secret, result.stdout)
            self.assertNotIn(live_public, result.stderr)
            self.assertNotIn(live_secret, result.stderr)

    def test_nonempty_env_overrides_live_langfuse_keys(self):
        with tempfile.TemporaryDirectory() as raw:
            stub_dir = Path(raw)
            applied = write_kubectl_stub(
                stub_dir,
                {
                    "platform-secrets": {
                        "langfuse-public-key": "pk-lf-" + ("a" * 32),
                        "langfuse-secret-key": "sk-lf-" + ("b" * 32),
                    }
                },
            )
            override_public = "pk-lf-" + ("c" * 32)
            override_secret = "sk-lf-" + ("d" * 32)
            result = run_secrets(
                stub_dir,
                {
                    "LANGFUSE_PUBLIC_KEY": override_public,
                    "LANGFUSE_SECRET_KEY": override_secret,
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            secrets = applied_secrets(applied)
            self.assertEqual(
                secrets["platform-secrets"]["langfuse-public-key"], override_public
            )
            self.assertEqual(
                secrets["platform-secrets"]["langfuse-secret-key"], override_secret
            )

    def test_first_install_generates_prefixed_project_keys(self):
        with tempfile.TemporaryDirectory() as raw:
            stub_dir = Path(raw)
            applied = write_kubectl_stub(stub_dir, {})
            result = run_secrets(stub_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            secrets = applied_secrets(applied)
            public_key = secrets["platform-secrets"]["langfuse-public-key"]
            secret_key = secrets["platform-secrets"]["langfuse-secret-key"]
            self.assertTrue(public_key.startswith("pk-lf-"))
            self.assertTrue(secret_key.startswith("sk-lf-"))
            self.assertGreater(len(public_key), 10)
            self.assertGreater(len(secret_key), 10)
            self.assertEqual(len(secrets["langfuse-secrets"]["langfuse-encryption-key"]), 64)


if __name__ == "__main__":
    unittest.main()
