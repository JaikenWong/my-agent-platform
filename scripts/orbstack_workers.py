"""Run session-scoped Mac workers for OrbStack. No credentials in launchd files."""

import argparse
import base64
import contextlib
import os
import plistlib
import re
import runpy
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
CACHE = Path.home() / ".cache" / "agent-platform"
KUBE = ["kubectl", "--context", "orbstack", "-n", "agent-platform"]
DOMAIN = f"gui/{os.getuid()}"


def local_url(raw, port):
    url = make_url(raw)
    if url.drivername != "postgresql+asyncpg" or url.host != "postgres" or url.query:
        raise ValueError("Expected OrbStack's postgres service and asyncpg URL without query parameters")
    return url.set(host="127.0.0.1", port=port).render_as_string(hide_password=False)


@contextlib.contextmanager
def database():
    # Let kubectl allocate the port atomically, never connect to an existing listener.
    cmd = [*KUBE, "port-forward", "--address", "127.0.0.1", "svc/postgres", ":5432"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as tunnel:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(tunnel.stdout, selectors.EVENT_READ)
                if not selector.select(15):
                    raise TimeoutError("Timed out opening the OrbStack database tunnel")
                match = re.search(
                    rb"Forwarding from 127\.0\.0\.1:(\d+) -> 5432",
                    os.read(tunnel.stdout.fileno(), 4096),
                )
                if not match:
                    raise RuntimeError("Could not open the OrbStack postgres service tunnel")
            # Port-forward emits a line per connection. Drain to avoid backpressure.
            threading.Thread(target=drain, args=(tunnel.stdout,), daemon=True).start()
            encoded = subprocess.check_output(
                [
                    *KUBE,
                    "get",
                    "secret",
                    "platform-secrets",
                    "-o",
                    "jsonpath={.data.platform-database-url}",
                ],
                timeout=15,
            )
            yield local_url(base64.b64decode(encoded).decode(), int(match[1]))
        finally:
            tunnel.terminate()


def drain(stream):
    for _ in stream:
        pass


def run(args, folder):
    os.umask(0o077)
    # No project .env, model credentials or database DSNs in child process arguments.
    with (
        tempfile.TemporaryDirectory(dir=folder) as tmp,
        contextlib.ExitStack() as stack,
    ):
        os.chdir(tmp)
        if args.kind == "native":
            sock = Path(tmp) / "model.sock"
            model = subprocess.Popen(
                [
                    args.server,
                    "--host",
                    str(sock),
                    "-m",
                    args.gguf,
                    "-a",
                    args.model,
                    "--offline",
                    "--no-webui",
                    "--no-slots",
                    "--log-disable",
                    "-np",
                    "1",
                    "--sleep-idle-seconds",
                    "300",
                    "--ctx-size",
                    "16384",
                    "--reasoning-effort",
                    "low",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            stack.callback(stop_child, model)

            # A dead model must not leave a healthy-looking worker claiming new jobs.
            def watch_model():
                model.wait()
                if not stopping.is_set():
                    os.kill(os.getpid(), signal.SIGTERM)

            stopping = threading.Event()
            stack.callback(stopping.set)
            threading.Thread(target=watch_model, daemon=True).start()
            with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), timeout=2) as client:
                for _ in range(120):
                    if model.poll() is not None:
                        raise RuntimeError("Local model failed to start. Check llama-server and GGUF paths.")
                    try:
                        if client.get("http://localhost/health").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(1)
                else:
                    raise TimeoutError("Local model was not ready in 120 seconds")
            if args.model == "gpt-oss-20b":
                link = folder / "gpt-oss-20b.sock"
                alias = Path(tmp) / "active.sock"
                alias.symlink_to(sock)
                alias.replace(link)
                stack.callback(link.unlink, missing_ok=True)
            os.environ["NATIVE_MODEL_SOCKET"] = str(sock)
            script = ROOT / "extensions/native-runtime/worker.py"
            options = [
                "--model",
                args.model,
                "--sandbox",
                "docker",
                "--sandbox",
                "seatbelt",
            ]
        else:
            script = ROOT / "scripts/harness-lab/worker.py"
            options = []
            if args.local_model:
                options.extend(["--local-socket", str(CACHE / f"{args.tenant}-native" / "gpt-oss-20b.sock")])
        os.environ["PLATFORM_DATABASE_URL"] = stack.enter_context(database())
        sys.argv = [str(script), "--tenant", args.tenant, *options]
        sys.path.insert(0, str(script.parent))
        runpy.run_path(str(script), run_name="__main__")


def stop_child(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "stop", "status", "run"])
    parser.add_argument("kind", choices=["lab", "native"])
    parser.add_argument("--tenant", required=True)
    parser.add_argument(
        "--local-model", action="store_true", help="allow lab to use the tenant local GPT-OSS socket"
    )
    parser.add_argument("--server", type=Path)
    parser.add_argument("--gguf", type=Path)
    parser.add_argument("--model")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.tenant):
        parser.error("Invalid tenant slug")
    label = f"local.agent-platform.{args.tenant}.{args.kind}"
    service = f"{DOMAIN}/{label}"
    folder = CACHE / f"{args.tenant}-{args.kind}"
    if args.action == "stop":
        subprocess.run(["launchctl", "bootout", service], check=True)
        return
    if args.action == "status":
        result = subprocess.run(["launchctl", "print", service], check=False, capture_output=True, text=True)
        print(
            label,
            ", ".join(re.findall(r"^\t((?:state|pid|last exit code) = .*)$", result.stdout, re.MULTILINE))
            or "not loaded",
        )
        return
    os.umask(0o077)
    folder.mkdir(parents=True, exist_ok=True)
    if args.action == "run":
        for name in (
            "NATIVE_MODEL_BASE_URL",
            "NATIVE_MODEL_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
            "OPENROUTER_API_KEY",
            "PLATFORM_DATABASE_URL",
        ):
            os.environ.pop(name, None)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            run(args, folder)
        except Exception as exc:  # noqa: BLE001 - redact driver exceptions
            # Driver exceptions may include SQL bind parameters or credentials.
            sys.exit(f"{label} stopped ({type(exc).__name__}). Check OrbStack, tenant and runtime dependencies.")
        return
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "run",
        args.kind,
        "--tenant",
        args.tenant,
    ]
    if args.kind == "native":
        if not (args.server and args.server.is_file() and args.gguf and args.gguf.is_file() and args.model):
            parser.error("native needs --server, --gguf and --model")
        cmd.extend(
            [
                "--server",
                str(args.server.absolute()),
                "--gguf",
                str(args.gguf.absolute()),
                "--model",
                args.model,
            ]
        )
    if args.local_model and args.kind == "lab":
        cmd.append("--local-model")
    config = {
        "Label": label,
        "ProgramArguments": cmd,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 55,
        "EnvironmentVariables": {k: os.environ[k] for k in ("PATH", "DSH_ROOT", "PI_PACKAGES") if k in os.environ},
        "StandardOutPath": str(folder / "status.log"),
        "StandardErrorPath": str(folder / "status.log"),
    }
    # Session only. Keep the plist outside ~/Library/LaunchAgents.
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".plist") as f:
        plistlib.dump(config, f)
        f.flush()
        subprocess.run(["launchctl", "bootstrap", DOMAIN, f.name], check=True)
    print(f"Started {label}. See {folder / 'status.log'} and confirm the lease in the console.")


if __name__ == "__main__":
    main()
