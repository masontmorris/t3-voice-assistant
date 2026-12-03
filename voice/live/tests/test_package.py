import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from voice.live import package


class LaptopPackageTest(unittest.TestCase):
    def test_client_can_start_from_the_unpacked_zip_without_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (mock.patch.object(package, "LIVE_HOME", root),
                  mock.patch.object(package, "tailscale_dns_name", return_value="laptop-fixture.example"),
                  mock.patch.object(package, "shared_secret", return_value="test-secret"),
                  mock.patch.object(sys, "argv", ["voice.live.package"]),
                  contextlib.redirect_stdout(io.StringIO())):
                package.main()
            unpacked = root / "unpacked"
            with zipfile.ZipFile(root / "dist" / "voice-live-client.zip") as archive:
                archive.extractall(unpacked)
            result = subprocess.run([sys.executable, "-E", "-s", "client.py", "--help"], cwd=unpacked,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--list-devices", result.stdout)
