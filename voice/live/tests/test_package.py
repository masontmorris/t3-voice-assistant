import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from voice.live import package, server


class PackageTest(unittest.TestCase):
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
