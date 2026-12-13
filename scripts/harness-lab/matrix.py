"""Benchmark sandbox lifecycles and verify native loop × sandbox tool round trips."""

import argparse
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from threading import Timer

import run
import sandbox


def bridge(name, config):
    def communicate(args, cwd, env, cases):
        rows = []
        count = 0
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True, env=env, cwd=cwd
        ) as proc:
            timer = Timer(90, proc.kill)
            timer.start()
            try:
                print(json.dumps(cases), file=proc.stdin, flush=True)
                for line in proc.stdout:
                    obj = json.loads(line)
                    if "lookup" in obj:
                        count += 1
                        if count > 1:
                            raise ValueError("unexpected duplicate tool request")
                        with sandbox.worker(name, config) as worker:
                            value = sandbox.lookup(worker, obj["lookup"], False)
                        print(json.dumps(value), file=proc.stdin, flush=True)
                    else:
                        rows.append(obj)
                        if len(rows) == len(cases):
                            proc.stdin.close()
                if proc.wait() or count != 1:
                    errors.seek(0)
                    raise RuntimeError(errors.read().decode()[-600:] or "missing lookup or process timed out")
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
        return rows
    return communicate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox", choices=sandbox.BACKENDS, action="append")
    parser.add_argument("--only", choices=run.HARNESSES, action="append")
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--export", type=Path, help="save a successful JSON snapshot for the console")
    args = parser.parse_args()
    if not 1 <= args.repeat <= 100:
        parser.error("repeat must be between 1 and 100")
    cases = json.loads((run.LAB / "cases.json").read_text())
    report = {"schema": 1, "time": datetime.now(timezone.utc).isoformat(), "sandboxes": {}, "matrix": {}}
    failed = False
    for name in args.sandbox or sandbox.BACKENDS:
        try:
            info = sandbox.prepare(name)
            samples = [sandbox.sample(name, info) for _ in range(args.repeat)]
            cold, warm = zip(*samples)
            report["sandboxes"][name] = dict(info, samples=samples, cold_ms=median(cold), warm_ms=median(warm))
            print(name, "median ms", median(cold), median(warm), flush=True)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(name, "ERROR", exc, file=sys.stderr)
            failed = True
            continue
        for harness in args.only or run.HARNESSES:
            try:
                result = run.evaluate(harness, cases, bridge(name, info))
                report["matrix"].setdefault(harness, {})[name] = result
                print(harness, name, "PASS" if result["passed"] else "FAIL", flush=True)
                failed |= not result["passed"]
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print(harness, name, "ERROR", exc, file=sys.stderr)
                failed = True
    if not failed and args.export:
        args.export.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
