"""Compare native execution loops with scripted model responses and no external API."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LAB = Path(__file__).resolve().parent
HARNESSES = ("deerflow", "dsh", "pi")


def command(name):
    if name == "deerflow":
        image = os.getenv("LAB_DEERFLOW_IMAGE", "deerflow-gateway:platform")
        image_id = subprocess.check_output(
            ["docker", "image", "inspect", "-f", "{{.Id}}", image], text=True, timeout=15
        ).strip()
        return image_id, [
            "docker", "run", "--rm", "--network", "none", "-i",
            "-v", f"{LAB}:/lab:ro", "-w", "/app/backend",
            "-e", "PYTHONPATH=/lab", "-e", "DEER_FLOW_CONFIG_PATH=/lab/deerflow.yaml",
            "--entrypoint", ".venv/bin/python", image_id,
            "-c", "import deerflow_probe; deerflow_probe.run()",
        ]

    if name == "dsh":
        root = Path(os.getenv("DSH_ROOT", LAB.parents[2] / "deepseek-harness")).resolve()
        entry = root / "packages/core/agent-loop/lib/index.js"
    else:
        if "PI_PACKAGES" in os.environ:
            root = Path(os.environ["PI_PACKAGES"]).resolve()
        else:
            pi = shutil.which("pi")
            if not pi:
                raise FileNotFoundError("Install pi or set PI_PACKAGES")
            root = Path(pi).resolve().parents[2] / "node_modules/@earendil-works"
        entry = root / "pi-agent-core/dist/agent-loop.js"

    fingerprint = hashlib.sha256(entry.read_bytes()).hexdigest()
    return f"loop-sha256:{fingerprint}", ["node", str(LAB / f"{name}_probe.mjs"), str(root)]


def check(turn, history, observed):
    """Match actual model inputs, including earlier assistant turns and tool results."""
    expected = [*history, turn["message"]]
    calls = [expected]
    lookups = []
    if code := turn.get("lookup"):
        calls.append([*expected, f"{code}/已发货"])
        lookups.append(code)
    want = {"reply": turn["response"], "calls": calls, "lookups": lookups}
    return [key for key in want if observed.get(key) != want[key]]


def evaluate(name, cases, broker=None):
    version, args = command(name)
    with tempfile.TemporaryDirectory() as cwd:
        # Do not inherit model credentials, personal profiles or the current project.
        env = None if name == "deerflow" else {"HOME": cwd, "PATH": os.environ["PATH"]}
        if broker:
            rows = broker([*args, "--broker"], cwd, env, cases)
        else:
            process = subprocess.run(
                args, input=json.dumps(cases), text=True, capture_output=True,
                env=env, cwd=cwd, timeout=90, check=True,
            )
            rows = [json.loads(line) for line in process.stdout.splitlines()]
    if len(rows) != len(cases):
        raise ValueError(f"expected {len(cases)} turns, got {len(rows)}")
    histories = {}
    results = []
    for turn, row in zip(cases, rows, strict=True):
        history = histories.setdefault(turn["thread"], [])
        errors = check(turn, history, row)
        history.extend([turn["message"], turn["response"]])
        results.append({"case": turn["case"], "passed": not errors, "mismatch": errors,
                        "model_calls": len(row["calls"]), "tool_calls": len(row["lookups"])})
    return {"build": version, "passed": all(r["passed"] for r in results), "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=HARNESSES, action="append", help="repeat to select multiple loops")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    args = parser.parse_args()
    cases = json.loads((LAB / "cases.json").read_text())
    reports = {}
    for name in args.only or HARNESSES:
        try:
            reports[name] = evaluate(name, cases)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else None
            reports[name] = {"passed": False, "error": (detail or str(exc))[-1500:]}
    if args.json:
        print(json.dumps({"mode": "offline", "harnesses": reports}, ensure_ascii=False, indent=2))
    else:
        for name, report in reports.items():
            print(name, report.get("build", ""))
            if "error" in report:
                print("  ERROR", report["error"])
            for row in report.get("results", []):
                label = "PASS" if row["passed"] else "FAIL " + ",".join(row["mismatch"])
                print(f"  {row['case']:12} {label}  model={row['model_calls']} tool={row['tool_calls']}")
    return 0 if all(r["passed"] for r in reports.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
