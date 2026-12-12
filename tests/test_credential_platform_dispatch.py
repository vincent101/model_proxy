"""Pure dispatch contracts; fake data only, no credential/network access."""
from __future__ import annotations

import os
import pathlib
import sys
import unittest
from unittest.mock import Mock, patch

VENDOR = pathlib.Path(__file__).resolve().parents[1] / "vendor" / "mtsso_keeper"
sys.path.insert(0, str(VENDOR))
import catpaw_ide_session as ide  # noqa: E402


class CredentialPlatformDispatchTests(unittest.TestCase):
    def test_windows_dispatches_storage_without_changing_business_generation_guard(self):
        backend = Mock()
        backend.read_json.return_value = {"fake": "data"}
        backend.is_private_file.return_value = True
        sentinel = lambda value: value is None
        with patch.object(ide, "_windows_credential_io", return_value=backend), \
             patch.object(ide.os, "name", "nt"):
            result = ide._read_json("fake-path")
            private = ide._is_private_file("fake-path")
            ide._atomic_json("fake-path", {"fake": "new"}, sentinel)
        self.assertEqual(result, {"fake": "data"})
        self.assertTrue(private)
        backend.atomic_json.assert_called_once_with(
            "fake-path", {"fake": "new"}, sentinel, ide._read_json, ide.GenerationConflict)

    def test_windows_prepare_validates_before_lock_and_network(self):
        backend = Mock()
        with patch.object(ide, "_windows_credential_io", return_value=backend), \
             patch.object(ide.os, "name", "nt"):
            ide._prepare_ide_dir()
        backend.ensure_private_directory.assert_called_once()
        backend.sync_dir.assert_called_once()

    def test_windows_lock_validation_failure_releases_lock(self):
        backend = Mock()
        backend.verify_lock.side_effect = OSError("fake")
        handle = Mock()
        with patch.object(ide, "_prepare_ide_dir"), \
             patch.object(ide.file_lock, "try_acquire", return_value=handle), \
             patch.object(ide.file_lock, "release") as release, \
             patch.object(ide, "_windows_credential_io", return_value=backend), \
             patch.object(ide.os, "name", "nt"):
            with self.assertRaises(OSError):
                ide.acquire_lock()
        release.assert_called_once_with(handle)
        self.assertIsNone(getattr(ide._HELD_IDE_LOCK, "handle", None))

    def test_unverified_windows_state_is_not_treated_as_absent(self):
        backend = Mock()
        backend.read_json.side_effect = OSError("fake privacy failure")
        with patch.object(ide, "_windows_credential_io", return_value=backend), \
             patch.object(ide.os, "name", "nt"):
            with self.assertRaises(OSError):
                ide.load_status()
            with self.assertRaises(OSError):
                ide.read_cred("fake-path")

    def test_missing_windows_credential_is_still_reported_missing(self):
        backend = Mock()
        backend.read_json.side_effect = FileNotFoundError("fake missing")
        with patch.object(ide, "_windows_credential_io", return_value=backend), \
             patch.object(ide.os, "name", "nt"):
            self.assertIsNone(ide.read_cred("fake-path"))


if __name__ == "__main__":
    unittest.main()
