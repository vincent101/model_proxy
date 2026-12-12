"""Native Windows credential IO using fake data and an isolated profile only."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "mtsso_keeper"


@unittest.skipUnless(os.name == "nt", "native Windows test")
class WindowsCredentialIOTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="mp-fake-credential-")
        self.addCleanup(self.home.cleanup)
        self.env = patch.dict(os.environ, {"USERPROFILE": self.home.name, "HOME": self.home.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        sys.path.insert(0, str(VENDOR))
        self.addCleanup(lambda: sys.path.remove(str(VENDOR)))
        import catpaw_ide_session as ide
        import windows_credential_io as io
        self.ide, self.io = ide, io
        self.root = pathlib.Path(self.home.name) / ".mtsso_keeper"
        self.path = self.root / "catpaw_ide_session.json"
        self.cred = {"accessToken": "fake-access-a", "refreshToken": "fake-refresh-a",
                     "attestation": "fake-attestation", "mis": "fake-user",
                     "issuedAt": 1800000000, "expire": 1800003600}

    def test_fake_credential_commit_backup_and_private_acl(self):
        self.ide.write_cred(self.cred)
        self.assertEqual(self.ide.read_cred(), self.cred)
        self.assertTrue(self.io.is_private_file(str(self.path)))
        changed = dict(self.cred, accessToken="fake-access-b", refreshToken="fake-refresh-b")
        self.ide.write_cred(changed)
        self.assertEqual(self.ide.read_cred(), changed)
        backups = list((self.root / "backups" / "catpaw_ide").glob("*.bak.*"))
        self.assertTrue(backups)
        self.assertEqual(json.loads(backups[-1].read_text(encoding="utf-8")), self.cred)
        self.assertTrue(self.io.is_private_file(str(backups[-1])))
        self.io.sync_file(str(self.path))

    def test_generation_conflict_keeps_original(self):
        self.ide.write_cred(self.cred)
        with self.assertRaises(self.ide.GenerationConflict):
            self.io.atomic_json(str(self.path), dict(self.cred, accessToken="fake-new"),
                                lambda _: False, self.ide._read_json, self.ide.GenerationConflict)
        self.assertEqual(self.ide.read_cred(), self.cred)
        self.assertEqual(list(self.root.glob("catpaw_ide_session.json.tmp.*")), [])

    def test_hardlinked_credential_is_not_accepted(self):
        self.ide.write_cred(self.cred)
        os.link(self.path, self.root / "fake-hardlink")
        self.assertIsNone(self.ide.read_cred())
        with self.assertRaises(self.ide.GenerationConflict):
            self.ide.write_cred(dict(self.cred, accessToken="fake-new"))

    def test_lock_prevents_other_process_from_acquiring(self):
        handle = self.ide.acquire_lock()
        self.assertIsNotNone(handle)
        try:
            env = dict(os.environ, PYTHONPATH=str(VENDOR))
            program = ("import file_lock,sys; h=file_lock.try_acquire(sys.argv[1]); "
                       "sys.exit(0 if h is None else 1)")
            result = subprocess.run([sys.executable, "-c", program, str(self.root / "catpaw_ide.lock")],
                                    env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            self.ide.release_lock(handle)

    def test_public_file_acl_is_rejected(self):
        self.ide.write_cred(self.cred)
        icacls = pathlib.Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        result = subprocess.run([str(icacls), str(self.path), "/grant:r", "*S-1-1-0:(R)"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.ide.read_cred())
        with self.assertRaises(OSError):
            self.io.is_private_file(str(self.path))


if __name__ == "__main__":
    unittest.main()
