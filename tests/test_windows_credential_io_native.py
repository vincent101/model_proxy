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

    def test_fake_login_commits_pending_then_main_without_network(self):
        now = 1800000000
        tokens = {"accessToken": "fake-access-login", "refreshToken": "fake-refresh-login",
                  "attestation": "fake-attestation"}
        whoami = {"subject": "fake-user", "issuedAt": now - 100, "expire": now + 7200}
        with patch.object(self.ide.time, "time", return_value=now), \
             patch.object(self.ide, "login", return_value=tokens), \
             patch.object(self.ide, "whoami", return_value=whoami), \
             patch.object(self.ide, "_notify", return_value=True):
            result = self.ide.login_and_commit()
        self.assertEqual((result.verdict, result.code), ("healthy", 0))
        self.assertEqual(self.ide.read_cred()["refreshToken"], "fake-refresh-login")
        self.assertFalse((self.root / "catpaw_ide_pending.json").exists())

    def test_check_reads_only_and_does_not_refresh(self):
        self.ide.write_cred(self.cred)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in self.root.iterdir() if p.is_file()}
        whoami = {"subject": "fake-user", "issuedAt": 1800000000, "expire": 1800003600}
        with patch.object(self.ide.time, "time", return_value=1800000100), \
             patch.object(self.ide, "whoami", return_value=whoami), \
             patch.object(self.ide, "refresh", side_effect=AssertionError("refresh forbidden")):
            result = self.ide.check()
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.root.iterdir() if p.is_file()}
        self.assertEqual(result.verdict, "healthy")
        self.assertEqual(after, before)

    def test_fake_expired_credential_refreshes_once_and_recovers_pending(self):
        now = 1800000000
        expired = dict(self.cred, issuedAt=now - 1000, expire=now - 1)
        self.ide.write_cred(expired)

        def whoami(token):
            if token == "fake-access-a":
                raise self.ide.AuthExpired("fake expired")
            return {"subject": "fake-user", "issuedAt": now - 1000, "expire": now + 7200}

        response = {"access_token": "fake-access-new", "refresh_token": "fake-refresh-new"}
        with patch.object(self.ide.time, "time", return_value=now), \
             patch.object(self.ide, "whoami", side_effect=whoami), \
             patch.object(self.ide, "refresh", return_value=response) as refresh, \
             patch.object(self.ide, "_notify", return_value=True):
            result = self.ide.ensure()
        self.assertEqual((result.verdict, result.code), ("renewed", 0))
        refresh.assert_called_once()
        self.assertEqual(self.ide.read_cred()["refreshToken"], "fake-refresh-new")
        self.assertFalse((self.root / "catpaw_ide_pending.json").exists())

    def test_generation_conflict_keeps_original(self):
        self.ide.write_cred(self.cred)
        with self.assertRaises(self.ide.GenerationConflict):
            self.io.atomic_json(str(self.path), dict(self.cred, accessToken="fake-new"),
                                lambda _: False, self.ide._read_json, self.ide.GenerationConflict)
        self.assertEqual(self.ide.read_cred(), self.cred)
        self.assertEqual(list(self.root.glob("catpaw_ide_session.json.tmp.*")), [])

    def test_unicode_path_and_nested_private_directory(self):
        target = self.root / "中文 目录" / "凭据.json"
        self.io.atomic_json(str(target), {"fake": "value"}, None,
                            self.ide._read_json, self.ide.GenerationConflict)
        self.assertEqual(self.io.read_json(str(target)), {"fake": "value"})
        self.assertTrue(self.io.is_private_file(str(target)))

    def test_unchanged_credential_does_not_create_extra_backup(self):
        self.ide.write_cred(self.cred)
        self.ide.write_cred(self.cred)
        backup_dir = self.root / "backups" / "catpaw_ide"
        self.assertFalse(backup_dir.exists())
        self.assertEqual(self.ide.read_cred(), self.cred)

    def test_post_replace_flush_failure_never_deletes_committed_target(self):
        self.ide.write_cred(self.cred)
        changed = dict(self.cred, accessToken="fake-new")
        original_sync = self.io.sync_dir
        calls = []

        def fail_after_replace(path):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("fake directory flush failure")
            return original_sync(path)

        with patch.object(self.io, "sync_dir", side_effect=fail_after_replace):
            with self.assertRaises(OSError):
                self.io.atomic_json(str(self.path), changed, None,
                                    self.ide._read_json, self.ide.GenerationConflict)
        self.assertEqual(self.ide.read_cred(), changed)
        self.assertEqual(list(self.root.glob("catpaw_ide_session.json.tmp.*")), [])

    def test_hardlinked_credential_is_not_accepted(self):
        self.ide.write_cred(self.cred)
        os.link(self.path, self.root / "fake-hardlink")
        with self.assertRaises(OSError):
            self.ide.read_cred()
        with self.assertRaises(OSError):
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
        with self.assertRaises(OSError):
            self.ide.read_cred()
        with self.assertRaises(OSError):
            self.io.is_private_file(str(self.path))

    def test_public_credential_directory_stops_before_network(self):
        self.ide.write_cred(self.cred)
        icacls = pathlib.Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        result = subprocess.run([str(icacls), str(self.root), "/grant:r", "*S-1-1-0:(OI)(CI)(RX)"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        with patch.object(self.ide, "whoami", side_effect=AssertionError("network forbidden")), \
             patch.object(self.ide, "refresh", side_effect=AssertionError("refresh forbidden")):
            with self.assertRaises(OSError):
                self.ide.ensure()

    def test_junction_credential_directory_is_rejected(self):
        actual = self.root / "actual"
        self.io.ensure_private_directory(str(actual))
        sentinel = actual / "sentinel.json"
        self.io.atomic_json(str(sentinel), {"fake": "value"}, None,
                            self.ide._read_json, self.ide.GenerationConflict)
        junction = self.root / "fake-junction"
        cmd = pathlib.Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
        result = subprocess.run([str(cmd), "/d", "/c", "mklink", "/J",
                                 str(junction), str(actual)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.assertRaises(OSError):
            self.io.ensure_private_directory(str(junction))
        self.assertEqual(self.io.read_json(str(sentinel)), {"fake": "value"})

    def test_untrusted_status_acl_stops_before_network_or_refresh(self):
        self.ide.write_cred(self.cred)
        status = self.root / "catpaw_ide_status.json"
        self.ide._atomic_json(str(status), {"post_in_flight": True})
        icacls = pathlib.Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        result = subprocess.run([str(icacls), str(status), "/grant:r", "*S-1-1-0:(R)"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        with patch.object(self.ide, "whoami", side_effect=AssertionError("network forbidden")), \
             patch.object(self.ide, "refresh", side_effect=AssertionError("refresh forbidden")):
            with self.assertRaises(OSError):
                self.ide.ensure()


if __name__ == "__main__":
    unittest.main()
