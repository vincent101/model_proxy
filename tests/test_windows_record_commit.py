"""Record commits with synthetic NTFS/Win32 behavior; never touches real paths."""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import core.discovery as discovery
import core.platform_lock as locks
import core.platform_windows as win
import core.windows_acl as acl
from core.runtime_paths import PATH_KEYS
from core.windows_paths import WindowsPathBackend
from tests.test_windows_adapter import VirtualACL, VirtualCRT
from tests.test_windows_config_snapshot import ConfigFS
from tests.test_windows_discovery import PathWinBridge


class RecordFS(ConfigFS):
    def __init__(self):
        super().__init__()
        self.commit_calls = []
        self.fail_code = None
        self.fail_only_replace = False
        self.post_acl_change = False
        self.post_auto_inherited = False
        self.post_data_change = False
        self.post_attribute_change = False
        self.post_other_role = None
        self.unsafe_temp_acl = False
        self.bad_temp_close = False
        self.write_calls = []
        self.reservation_handles = set()

    def _open(self, path, typ, create=False):
        handle = super()._open(path, typ, create)
        if create and ".record-" in path:
            if self.unsafe_temp_acl:
                self.handles[handle][1]["unsafe_group"] = True
            if self.bad_temp_close:
                self.handles[handle][1]["attributes"] = 0x400
                self.close_fail.add(handle)
        return handle

    def open_replace_reservation(self, path):
        handle = self._open(path, "replace-reservation")
        self.reservation_handles.add(handle)
        return handle

    def close(self, handle):
        try:
            return super().close(handle)
        finally:
            self.reservation_handles.discard(handle)

    def write_all_and_flush(self, handle, data):
        self.write_calls.append(handle)
        obj = self.handles[handle][1]
        obj["data"] = data
        obj["write"] = obj.get("write", 1000) + 100
        obj["change"] = obj.get("change", 2000) + 100

    def _assert_no_target_or_source_handles(self, target, source):
        if any(path in (target, source) and handle not in self.reservation_handles
               for handle, (path, _) in self.handles.items()):
            raise AssertionError("rename while a no-delete-sharing file handle is open")

    def _commit(self, target, source, replace):
        self.commit_calls.append(("replace" if replace else "new", target, source))
        self._assert_no_target_or_source_handles(target, source)
        if self.fail_code is not None and (replace or not self.fail_only_replace):
            if self.fail_code in (1176, 1177):
                old = self.objects.pop(target, None)
                if self.fail_code == 1177 and old is not None:
                    self.objects[target + ".unlocated"] = old
                    self.objects[source]["control"] ^= 0x1000
            raise win._error(self.fail_code, operation="replace")
        if not replace and target in self.objects:
            raise win._error(183, operation="move")
        if replace and target not in self.objects:
            raise win._error(2, operation="replace")
        self.objects[target] = self.objects.pop(source)
        if self.post_auto_inherited:
            self.objects[target]["control"] |= 0x0400
        if self.post_acl_change:
            self.objects[target]["control"] ^= 0x1000
        if self.post_data_change:
            self.objects[target]["data"] += b"changed"
            self.objects[target]["change"] += 100
        if self.post_attribute_change:
            self.objects[target]["attributes"] ^= 0x20
        if self.post_other_role is not None:
            self.objects[self.post_other_role] = self.obj(777)

    def replace_existing(self, target, source): self._commit(target, source, True)
    def move_new(self, source, target): self._commit(target, source, False)


class WindowsRecordCommitTests(unittest.TestCase):
    ROOT = r"C:\fixture\project"
    STATE = r"C:\fixture\project\.runtime"
    RUNTIME = r"C:\fixture\runtime"

    def setUp(self):
        self.fs = RecordFS()
        self.crt = VirtualCRT(self.fs)
        self.acl = VirtualACL(self.fs)
        self.backend = WindowsPathBackend(win32=PathWinBridge(self.fs), acl_backend=self.acl)
        self.paths = {key: self.RUNTIME + "\\" + key for key in PATH_KEYS}
        self.install = {"schema": discovery.INSTANCE_SCHEMA, "record": "install", "install_id": "a" * 32,
                        "project_root": self.ROOT, "root_identity": {"device": 17, "inode": 11},
                        "ever_started": False, "last_instance_nonce": None,
                        "initialization_source": "fake fixture"}
        self.counter = iter((f"{n:032x}" for n in range(100)))
        for item in (
            patch.object(os, "name", "nt"),
            patch.object(locks, "_windows_release_unknown", False),
            patch.object(discovery, "_windows_path_backend", return_value=self.backend),
            patch.object(win, "_api", side_effect=lambda backend=None: backend if backend is not None else self.fs),
            patch.object(win, "_NativeFDAPI", return_value=self.crt),
            patch.object(acl, "_NativeBackend", return_value=self.acl),
            patch("secrets.token_hex", side_effect=lambda n: next(self.counter)),
        ):
            item.start()
            self.addCleanup(item.stop)
        snapshot = discovery.inspect_runtime_identities(self.ROOT, self.paths)
        self.assertEqual(snapshot.as_dict()["state_dir"].canonical, self.STATE)
        self.anchor = locks.acquire_lock(snapshot, "anchor.lock", create=True)
        self.legacy = locks.acquire_lock(self.anchor.snapshot, "lock", create=True, anchor=self.anchor)
        self.addCleanup(self.close_locks)

    def close_locks(self):
        if not self.legacy.closed:
            self.legacy.close()
        if not self.anchor.closed:
            self.anchor.close()

    def write(self, data=None):
        discovery.write_instance_record(self.STATE, "install.json", data or self.install,
                                        anchor=self.anchor, legacy=self.legacy)

    def test_old_state_path_cannot_use_new_state_locks(self):
        # 必须传一个**不同于**当前固定目录（.runtime）的状态路径，才能验证
        # 「旧目录不能借用新目录持有的锁」这条护栏。这里用一个历史上存在过、
        # 现已废弃的名字。
        with self.assertRaises(discovery.PreflightError) as caught:
            discovery.write_instance_record(
                self.ROOT + r"\.model_proxy_runtime", "install.json", self.install,
                anchor=self.anchor, legacy=self.legacy)
        self.assertEqual(caught.exception.code, "locks_unverified")
        self.assertFalse(self.fs.commit_calls)
        self.assertFalse(self.fs.write_calls)

    def test_new_and_existing_commit_refresh_immutable_held_snapshot(self):
        before = self.legacy.snapshot
        self.write()
        path = self.STATE + r"\install.json"
        first_id = self.fs.objects[path]["index"]
        self.assertNotEqual(before, self.legacy.snapshot)
        self.assertEqual(self.anchor.snapshot, self.legacy.snapshot)
        self.assertEqual(discovery.read_instance_record(self.STATE, "install.json"), self.install)
        discovery.verify_held_instance_locks(self.anchor, self.legacy)
        changed = dict(self.install, initialization_source="fake updated")
        self.write(changed)
        self.assertEqual([item[0] for item in self.fs.commit_calls], ["new", "replace"])
        self.assertNotEqual(self.fs.objects[path]["index"], first_id)
        self.assertEqual(discovery.read_instance_record(self.STATE, "install.json"), changed)
        self.assertEqual(self.anchor.snapshot, self.legacy.snapshot)
        discovery.verify_held_instance_locks(self.anchor, self.legacy)

    def test_replace_accepts_added_auto_inherited_but_keeps_raw_evidence(self):
        self.write()
        self.fs.post_auto_inherited = True
        changed = dict(self.install, initialization_source="fake updated")
        self.write(changed)
        path = self.STATE + r"\install.json"
        self.assertEqual(self.fs.objects[path]["control"], 0x9404)
        self.assertEqual(discovery.read_instance_record(self.STATE, "install.json"), changed)
        fresh = discovery.inspect_runtime_identities(self.ROOT, self.paths)
        protection = fresh.windows_dict()["install.json"].components[-1].observation.protection
        self.assertIn(b"37892", protection)  # 0x9404 remains in raw observation
        discovery.verify_held_instance_locks(self.anchor, self.legacy)

    def test_first_create_does_not_allow_control_bit_change(self):
        self.fs.post_auto_inherited = True
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_postcheck_failed")

    def test_replace_does_not_allow_auto_inherited_plus_protection_change(self):
        self.write()
        self.fs.post_auto_inherited = True
        self.fs.post_acl_change = True  # flip SE_DACL_PROTECTED
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write(dict(self.install, initialization_source="next"))
        self.assertEqual(caught.exception.code, "record_postcheck_failed")

    def assert_replace_failure(self, code):
        self.write()
        self.fs.fail_code = code
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write(dict(self.install, initialization_source="next"))
        error = caught.exception
        self.assertEqual(error.code, "record_commit_unknown")
        self.assertEqual(error.winerror, code)
        self.assertEqual(error.stage, "api_failed")
        self.assertTrue(error.temporary_created)
        self.assertTrue(error.temporary_may_contain_data)
        self.assertEqual(error.recovery.target, "missing" if code in (1176, 1177) else "original")
        self.assertEqual(error.recovery.source, "replacement_changed" if code == 1177 else "replacement")
        self.assertEqual(error.recovery.old_other_name, "unknown" if code in (1176, 1177) else "not_assumed")
        self.assertTrue(locks._windows_release_unknown)
        self.assertEqual(len(self.fs.commit_calls), 2)

    def test_replace_1175_reports_original_and_replacement(self): self.assert_replace_failure(1175)
    def test_replace_1176_reports_missing_and_replacement(self): self.assert_replace_failure(1176)
    def test_replace_1177_reports_unknown_old_and_changed_replacement(self): self.assert_replace_failure(1177)
    def test_replace_other_error_still_observes_both_names(self): self.assert_replace_failure(5)

    def test_busy_reservation_waits_before_one_commit(self):
        self.write()
        open_reservation = self.fs.open_replace_reservation
        attempts = []
        def transient_busy(path):
            attempts.append(path)
            if len(attempts) == 1:
                raise win._error(32, operation="reserve")
            return open_reservation(path)
        with patch.object(self.fs, "open_replace_reservation", side_effect=transient_busy), \
             patch("time.sleep"):
            self.write(dict(self.install, initialization_source="next"))
        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual([item[0] for item in self.fs.commit_calls], ["new", "replace"])
        self.assertFalse(locks._windows_release_unknown)

    def test_busy_reservation_timeout_never_attempts_native_replace(self):
        self.write()
        original = discovery._windows_reserve_replace_target
        def no_wait(*args, **kwargs):
            return original(*args, **kwargs, timeout=0)
        with patch.object(self.fs, "open_replace_reservation", side_effect=win._error(32, operation="reserve")), \
             patch.object(discovery, "_windows_reserve_replace_target", side_effect=no_wait):
            with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
                self.write(dict(self.install, initialization_source="next"))
        self.assertEqual((caught.exception.code, caught.exception.stage, caught.exception.winerror),
                         ("record_busy", "precommit", 32))
        self.assertEqual([item[0] for item in self.fs.commit_calls], ["new"])
        self.assertEqual(discovery.read_instance_record(self.STATE, "install.json"), self.install)
        self.assertFalse(locks._windows_release_unknown)

    def test_slow_revalidation_does_not_restart_reservation_after_deadline(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        api = SimpleNamespace(open_replace_reservation=Mock(side_effect=win._error(32, operation="reserve")))
        held = SimpleNamespace(_windows_guard=object(), _windows_lease=object())
        lease = SimpleNamespace(revalidate=Mock())
        with patch("time.monotonic", side_effect=[0.0, 1.0, 16.0]), \
             patch("time.sleep") as slept, patch.object(locks, "_windows_verify_guard"):
            with self.assertRaises(discovery.PreflightError) as caught:
                discovery._windows_reserve_replace_target("fake", None, api,
                                                          {"fake": lease}, held, held, timeout=15)
        self.assertEqual(caught.exception.code, "record_busy")
        api.open_replace_reservation.assert_called_once()
        lease.revalidate.assert_called_once()
        slept.assert_not_called()

    def test_nonsharing_reservation_failure_is_not_retried(self):
        self.write()
        with patch.object(self.fs, "open_replace_reservation", side_effect=win._error(5, operation="reserve")) as opened, \
             patch("time.sleep") as slept:
            with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
                self.write(dict(self.install, initialization_source="next"))
        self.assertEqual(caught.exception.code, "record_precommit_failed")
        opened.assert_called_once()
        slept.assert_not_called()
        self.assertEqual([item[0] for item in self.fs.commit_calls], ["new"])

    def test_changed_target_before_replace_is_not_committed(self):
        self.write()
        target = self.STATE + r"\install.json"
        def change_before_second_reservation(typ, path, count):
            if typ == "replace-reservation" and path == target and count == 2:
                self.fs.objects[path] = dict(self.fs.obj(888), data=b"fake-changed")
        self.fs.on_open = change_before_second_reservation
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write(dict(self.install, initialization_source="next"))
        self.assertEqual(caught.exception.code, "record_precommit_failed")
        self.assertEqual([item[0] for item in self.fs.commit_calls], ["new"])
        self.assertEqual(self.fs.objects[target]["data"], b"fake-changed")
        self.assertFalse(self.fs.reservation_handles)

    def test_reservation_close_failure_is_release_unknown_not_retried(self):
        self.write()
        open_reservation = self.fs.open_replace_reservation
        failed = []
        def fail_first_reservation_close(path):
            handle = open_reservation(path)
            if not failed:
                failed.append(handle)
                self.fs.close_fail.add(handle)
            return handle
        with patch.object(self.fs, "open_replace_reservation", side_effect=fail_first_reservation_close):
            with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
                self.write(dict(self.install, initialization_source="next"))
        self.assertEqual(caught.exception.code, "release_unknown")
        self.assertEqual(self.fs.close_calls.count(failed[0]), 1)
        self.assertTrue(locks._windows_release_unknown)
        self.assertEqual([item[0] for item in self.fs.commit_calls], ["new", "replace"])

    def test_native_sharing_error_is_not_retried_after_replace_attempt(self):
        self.assert_replace_failure(32)

    def test_partial_temp_write_reports_data_and_does_not_commit(self):
        def partial(handle, data):
            self.fs.handles[handle][1]["data"] = data[:3]
            raise OSError("fake partial write")
        self.fs.write_all_and_flush = partial
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_precommit_failed")
        self.assertTrue(caught.exception.temporary_created)
        self.assertTrue(caught.exception.temporary_may_contain_data)
        self.assertEqual(self.fs.commit_calls, [])
        self.assertNotIn(self.STATE + r"\install.json", self.fs.objects)
        self.assertFalse(locks._windows_release_unknown)

    def test_unsafe_temp_acl_is_rejected_before_any_record_data(self):
        self.fs.unsafe_temp_acl = True
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_precommit_failed")
        self.assertTrue(caught.exception.temporary_created)
        self.assertFalse(caught.exception.temporary_may_contain_data)
        self.assertEqual(self.fs.write_calls, [])
        self.assertEqual(self.fs.commit_calls, [])
        temps = [obj for path, obj in self.fs.objects.items() if ".record-" in path]
        self.assertEqual(len(temps), 1)
        self.assertEqual(temps[0].get("data", b""), b"")

    def test_temp_open_close_failure_is_unknown_and_not_retried(self):
        self.fs.bad_temp_close = True
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "release_unknown")
        self.assertTrue(caught.exception.temporary_created)
        self.assertIsNone(caught.exception.temporary_may_contain_data)
        failed_handle = next(iter(self.fs.close_fail))
        self.assertEqual(self.fs.close_calls.count(failed_handle), 1)
        self.assertEqual(self.fs.commit_calls, [])
        self.assertTrue(locks._windows_release_unknown)

    def test_other_fixed_record_drift_after_commit_is_not_accepted(self):
        self.fs.post_other_role = self.STATE + r"\active.json"
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_postcheck_failed")
        self.assertEqual(caught.exception.recovery.target, "replacement")
        self.assertTrue(locks._windows_release_unknown)
        self.assertEqual(len(self.fs.commit_calls), 1)

    def test_new_target_appearing_before_move_is_not_overwritten(self):
        original_move = self.fs.move_new
        target = self.STATE + r"\install.json"
        def collision(source, dest):
            self.fs.objects[dest] = dict(self.fs.obj(888), data=b"sentinel")
            original_move(source, dest)
        self.fs.move_new = collision
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_commit_unknown")
        self.assertEqual(caught.exception.winerror, 183)
        self.assertEqual(caught.exception.recovery.target, "other")
        self.assertEqual(caught.exception.recovery.source, "replacement")
        self.assertEqual(self.fs.objects[target]["data"], b"sentinel")
        self.assertEqual(len(self.fs.commit_calls), 1)

    def test_corrupt_existing_record_is_not_overwritten(self):
        target = self.STATE + r"\install.json"
        self.fs.objects[target] = dict(self.fs.obj(888), data=b"corrupt")
        fresh = discovery.inspect_runtime_identities(self.ROOT, self.paths)
        self.anchor.snapshot = fresh
        self.legacy.snapshot = fresh
        with self.assertRaises(discovery.PreflightError):
            self.write()
        self.assertEqual(self.fs.objects[target]["data"], b"corrupt")
        self.assertEqual(self.fs.commit_calls, [])
        self.assertFalse(any(".record-" in path for path in self.fs.objects))

    def test_temp_acl_change_after_write_prevents_commit(self):
        def mutate(typ, path, count):
            if typ == "read" and ".record-" in path and count == 1:
                self.fs.objects[path]["control"] ^= 0x1000
        self.fs.on_open = mutate
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_precommit_failed")
        self.assertTrue(caught.exception.temporary_created)
        self.assertTrue(caught.exception.temporary_may_contain_data)
        self.assertEqual(self.fs.commit_calls, [])

    def test_postcommit_content_change_reports_unverified_without_rollback(self):
        self.fs.post_data_change = True
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_postcheck_failed")
        self.assertEqual(caught.exception.stage, "reported_success")
        self.assertEqual(caught.exception.recovery.target, "replacement_changed")
        self.assertEqual(caught.exception.recovery.source, "missing")
        self.assertEqual(len(self.fs.commit_calls), 1)
        self.assertTrue(locks._windows_release_unknown)

    def test_postcommit_attribute_change_is_reported_as_changed(self):
        self.write()
        self.fs.post_attribute_change = True
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write(dict(self.install, initialization_source="next"))
        self.assertEqual(caught.exception.code, "record_postcheck_failed")
        self.assertEqual(caught.exception.recovery.target, "replacement_changed")
        self.assertEqual(caught.exception.recovery.source, "missing")
        self.assertTrue(locks._windows_release_unknown)
        self.assertEqual(len(self.fs.commit_calls), 2)

    def test_postcommit_acl_change_reports_success_but_not_verified(self):
        self.write()
        self.fs.post_acl_change = True
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write(dict(self.install, initialization_source="next"))
        self.assertEqual(caught.exception.code, "record_postcheck_failed")
        self.assertEqual(caught.exception.stage, "reported_success")
        self.assertEqual(caught.exception.recovery.source, "missing")
        self.assertTrue(locks._windows_release_unknown)
        self.assertEqual(len(self.fs.commit_calls), 2)

    def test_postcommit_other_role_drift_is_not_rolled_back(self):
        self.fs.post_other_role = self.paths["log"]
        with self.assertRaises(discovery.WindowsRecordCommitError) as caught:
            self.write()
        self.assertEqual(caught.exception.code, "record_postcheck_failed")
        self.assertEqual(caught.exception.stage, "reported_success")
        self.assertEqual(caught.exception.recovery.target, "replacement")
        self.assertEqual(len(self.fs.commit_calls), 1)
        self.assertTrue(locks._windows_release_unknown)

    def test_conflicting_temp_name_refused_before_creation_or_write(self):
        temp = self.STATE + r"\.record-00000000000000000000000000000000.tmp"
        self.fs.objects[temp] = dict(self.fs.obj(876), data=b"sentinel")
        with self.assertRaises(discovery.PreflightError):
            self.write()
        self.assertEqual(self.fs.objects[temp]["data"], b"sentinel")
        self.assertEqual(self.fs.commit_calls, [])


if __name__ == "__main__":
    unittest.main()
