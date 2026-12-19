"""Tests of worker bootstrap without launchd or a connection to the shared cluster."""

import os
import plistlib
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import orbstack_workers as workers
from sqlalchemy.engine import make_url


class Workers(unittest.TestCase):
    def test_tunnel_rewrites_only_service_host_and_port(self):
        url = "postgresql+asyncpg://platform@postgres:5432/platform"
        result = make_url(workers.local_url(url, 54321))
        self.assertEqual((result.host, result.port, result.database), ("127.0.0.1", 54321, "platform"))
        for raw in [url.replace("@postgres", "@other"), url + "?host=other", url.replace("+asyncpg", "")]:
            with self.assertRaises(ValueError):
                workers.local_url(raw, 12345)

    def test_session_job_has_no_credentials(self):
        def inspect(args, **kwargs):
            self.assertEqual(args[:2], ["launchctl", "bootstrap"])
            data = Path(args[-1]).read_bytes()
            self.assertNotIn(b"SENSITIVE_SENTINEL", data)
            config = plistlib.loads(data)
            self.assertTrue(config["KeepAlive"])
            self.assertEqual(config["ProgramArguments"][-3:], ["lab", "--tenant", "acme"])

        with (
            TemporaryDirectory() as tmp,
            patch.object(workers, "CACHE", Path(tmp)),
            patch.object(workers.subprocess, "run", side_effect=inspect) as launch,
            patch.object(sys, "argv", ["worker", "start", "lab", "--tenant", "acme"]),
            patch.dict(
                os.environ,
                {"PLATFORM_DATABASE_URL": "SENSITIVE_SENTINEL", "NATIVE_MODEL_API_KEY": "SENSITIVE_SENTINEL"},
            ),
        ):
            workers.main()
            launch.assert_called_once()
            self.assertFalse(list(Path(tmp).rglob("*.plist")))
