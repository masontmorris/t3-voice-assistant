import contextlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from voice.live import package, server


class LaptopPackageTest(unittest.TestCase):
    def test_repackaging_replaces_the_archive_with_a_private_inode(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = Path(tmp) / "live"
            secret_path = live / "secret"
            archive = live / "dist" / "voice-live-client.zip"
            with mock.patch.object(package, "LIVE_HOME", live), \
                    mock.patch.object(package, "shared_secret", lambda: server.shared_secret(secret_path)), \
                    mock.patch.object(package, "tailscale_dns_name", return_value="test.invalid"), \
                    mock.patch.object(sys, "argv", ["package"]), contextlib.redirect_stdout(io.StringIO()):
                package.main()
                first_secret = secret_path.read_bytes()
                with archive.open("rb") as held:
                    old_inode = os.fstat(held.fileno()).st_ino
                    if os.name == "nt":
                        held.close()
                    secret_path.unlink()
                    package.main()
                    if os.name == "posix":
                        with zipfile.ZipFile(held) as old_zip:
                            self.assertTrue(old_zip.read("secret").strip() == first_secret)

            self.assertNotEqual(archive.stat().st_ino, old_inode)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
            with zipfile.ZipFile(archive) as new_zip:
                self.assertTrue(new_zip.read("secret").strip() == secret_path.read_bytes())
                self.assertFalse(new_zip.read("secret").strip() == first_secret)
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
