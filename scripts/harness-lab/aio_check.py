"""Exercise a disposable AIO sandbox through the unmodified DeerFlow client.

No published host ports, user volumes, production workspaces or network access.
The client joins only the sandbox loopback namespace.
"""

import os
import subprocess
import uuid
from time import monotonic

AIO = (
    "enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:1.11.0"
)
CHECK = """
from time import sleep, monotonic
from urllib.request import urlopen

from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

base = 'http://127.0.0.1:8080'
deadline = monotonic() + 90
while monotonic() < deadline:
    try:
        with urlopen(base + '/v1/sandbox', timeout=2) as response:
            if response.status == 200:
                break
    except OSError:
        sleep(1)
else:
    raise RuntimeError('AIO sandbox service not ready after 90s')
box = AioSandbox(id='lab-aio', base_url=base)
path = '/tmp/lab-order.txt'
box.write_file(path, 'Q95/已发货')
if box.read_file(path).strip() != 'Q95/已发货':
    raise RuntimeError('AIO returned different file contents')
result = box.execute_command('wc -c < /tmp/lab-order.txt', timeout=15)
if '13' not in result.split():
    raise RuntimeError('AIO command returned the wrong byte count')
box.execute_command("printf done > /tmp/lab-result.txt", timeout=15)
if box.read_file('/tmp/lab-result.txt').strip() != 'done':
    raise RuntimeError('AIO shell output file was not readable')
print("AIO write/read/execute PASS")
"""


def docker(*args, timeout=30):
    return subprocess.check_output(
        ["docker", *args], text=True, timeout=timeout
    ).strip()


def main():
    image = docker("image", "inspect", "-f", "{{.Id}}", os.getenv("LAB_AIO_IMAGE", AIO))
    client = docker(
        "image",
        "inspect",
        "-f",
        "{{.Id}}",
        os.getenv("LAB_DEERFLOW_IMAGE", "deerflow-gateway:platform"),
    )
    name = "lab-aio-" + uuid.uuid4().hex
    start = monotonic()
    try:
        docker(
            "run",
            "--detach",
            "--name",
            name,
            "--network",
            "none",
            "--security-opt=no-new-privileges",
            "--memory=4g",
            "--cpus=2",
            "--pids-limit=512",
            "--shm-size=512m",
            image,
        )
        print("AIO created", image, flush=True)
        print(
            docker(
                "run",
                "--name",
                name + "-client",
                "--security-opt=no-new-privileges",
                "--network",
                "container:" + name,
                "-w",
                "/app/backend",
                "--entrypoint",
                ".venv/bin/python",
                client,
                "-c",
                CHECK,
                timeout=145,
            )
        )
    finally:
        pattern = "name=^/" + name + "(-client)?$"
        for container in (name + "-client", name):
            if docker("ps", "-aq", "--filter", "name=^/" + container + "$"):
                docker("rm", "--force", "--volumes", container)
        if docker("ps", "-aq", "--filter", pattern):
            raise RuntimeError("AIO container cleanup incomplete")
        print(f"AIO removed after {monotonic() - start:.1f} s")


if __name__ == "__main__":
    main()
