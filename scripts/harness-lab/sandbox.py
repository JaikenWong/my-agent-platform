"""Fixed lab and text workloads. Never accept source code or paths from the UI."""

import json
import os
import selectors
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

BACKENDS = ("local", "seatbelt", "docker")
IMAGE = "python:3.12-slim-bookworm"
WORKLOAD = """
import json, pathlib, sys
file = pathlib.Path("orders.json")
print("ready", flush=True)
for line in sys.stdin:
    exists = file.exists()
    if not exists:
        file.write_text(json.dumps({"Q95": "已发货"}))
    code = json.loads(line)
    print(json.dumps([exists, code + "/" + json.loads(file.read_text()).get(code, "无记录")]), flush=True)
"""


TEXT_STATS = """
import json,sys
value = json.loads(sys.stdin.readline())
print(json.dumps({"characters":len(value),"lines":len(value.splitlines()),"utf8_bytes":len(value.encode())}), flush=True)
"""


def prepare(name):
    if name == "docker":
        image = subprocess.check_output(
            ["docker", "image", "inspect", "-f", "{{.Id}}", IMAGE], text=True, timeout=10
        ).strip()
        return {"executor": "Docker", "runtime": "runc", "image": image}
    if name == "seatbelt" and not Path("/usr/bin/sandbox-exec").exists():
        raise FileNotFoundError("macOS sandbox-exec unavailable")
    if name not in BACKENDS:
        raise ValueError(name)
    return {"executor": "Python", "runtime": "macOS Seatbelt" if name == "seatbelt" else "host"}


@contextmanager
def worker(name, config, *, text_stats=False):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        env = {"HOME": str(root), "PATH": os.environ["PATH"]}
        cmd = [sys.executable]
        if name == "seatbelt":
            profile = ('(version 1)(allow default)(deny network*)(deny file-write*)'
                       '(allow file-write* (subpath (param "WORK")))')
            cmd = ["/usr/bin/sandbox-exec", "-D", f"WORK={root}", "-p", profile, sys.executable]
        elif name == "docker":
            env = None  # Docker CLI needs its context. No host env or mounts go into the container.
            cmd = ["docker", "run", "--rm", "-i", "--runtime=runc", "--network=none", "--read-only",
                   "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534",
                   "--pids-limit=24", "--cpus=0.5", "--memory=128m", "--tmpfs=/work:rw,size=8m,mode=1777",
                   "-w", "/work", config["image"], "python"]
        elif name != "local":
            raise ValueError(name)
        with subprocess.Popen([*cmd, "-I", "-S", "-u", "-c", TEXT_STATS if text_stats else WORKLOAD], cwd=root, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                if not text_stats:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        if not selector.select(timeout=15) or process.stdout.readline().strip() != b"ready":
                            raise RuntimeError("sandbox did not reach the order loop")
                yield process
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
                if process.returncode:
                    raise RuntimeError(process.stderr.read().decode()[-400:] or "worker exited")


def lookup(process, code, warm):
    if code not in ("Q95", "Q96"):
        raise ValueError("only synthetic orders Q95 and Q96 are permitted")
    process.stdin.write(json.dumps(code).encode() + b"\n")
    process.stdin.flush()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        if not selector.select(timeout=15):
            raise TimeoutError("order lookup timed out")
    reused, value = json.loads(process.stdout.readline())
    if reused is not warm or value != {"Q95": "Q95/已发货", "Q96": "Q96/无记录"}[code]:
        raise ValueError("workspace or result mismatch")
    return value


def sample(name, config):
    start = monotonic()
    with worker(name, config) as process:
        lookup(process, "Q95", False)
        first = monotonic()
        lookup(process, "Q95", True)
        second = monotonic()
    return [round((first - start) * 1000, 3), round((second - first) * 1000, 3)]
