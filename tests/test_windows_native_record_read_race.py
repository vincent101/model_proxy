"""Native NTFS diagnostic: protected record reads versus record replacement.

Uses only fresh fake files in a temporary directory. No service, network,
production configuration, credentials or real runtime paths are accessed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "native Windows NTFS semantics required")
class NativeRecordReadRaceTests(unittest.TestCase):
    def setUp(self):
        from core import platform_windows
        self.win = platform_windows
        self.temp = tempfile.TemporaryDirectory(prefix="mp-fake-record-race-")
        self.addCleanup(self.temp.cleanup)
        self.vendor = str(ROOT / "vendor" / "mtsso_keeper")
        sys.path.insert(0, self.vendor)
        self.addCleanup(lambda: sys.path.remove(self.vendor))
        import windows_credential_io
        self.api = self.win._NativeAPI()
        self.sid = windows_credential_io._Native().user_sid()
        self.project = Path(self.temp.name) / "private-fixture"
        self.api.create_private_directory(str(self.project), user_sid=self.sid)
        self.target = self.project / "active.json"
        self.source = self.project / "replacement.tmp"
        self._create_private(self.target, b'{"state":"STARTING"}')
        self._create_private(self.source, b'{"state":"READY"}')

    def _create_private(self, path, data):
        handle = self.api.open_private_candidate(str(path), user_sid=self.sid)
        try:
            self.api.write_all_and_flush(handle, data)
        finally:
            self.api.close(handle)

    def test_replace_without_reader_succeeds(self):
        self.api.replace_existing(str(self.target), str(self.source))
        self.assertEqual(self.target.read_bytes(), b'{"state":"READY"}')
        self.assertFalse(self.source.exists())

    def _open_delete_reservation(self, path):
        return self.api.open_replace_reservation(str(path))

    def test_delete_reservation_blocks_new_read_but_permits_replace(self):
        # A no-mutation OS reservation is held only on fake fixture files.
        reservation = self._open_delete_reservation(self.target)
        try:
            with self.assertRaises(OSError) as caught:
                self.api.open_read_file(str(self.target))
            self.assertEqual(caught.exception.winerror, 32)
            self.api.replace_existing(str(self.target), str(self.source))
        finally:
            self.api.close(reservation)
        self.assertEqual(self.target.read_bytes(), b'{"state":"READY"}')
        self.assertFalse(self.source.exists())

    def test_existing_reader_blocks_delete_reservation_before_write(self):
        reader = self.api.open_read_file(str(self.target))
        try:
            with self.assertRaises(OSError) as caught:
                self._open_delete_reservation(self.target)
            self.assertEqual(caught.exception.winerror, 32)
            self.assertEqual(self.target.read_bytes(), b'{"state":"STARTING"}')
            self.assertTrue(self.source.exists())
        finally:
            self.api.close(reader)
        reservation = self._open_delete_reservation(self.target)
        try:
            self.api.replace_existing(str(self.target), str(self.source))
        finally:
            self.api.close(reservation)
        self.assertEqual(self.target.read_bytes(), b'{"state":"READY"}')

    def test_actual_cli_active_reader_blocks_cross_process_record_replace(self):
        from core.cli.windows_control import WindowsControl
        from core.runtime_paths import PATH_KEYS

        state = self.project / ".runtime"
        self.api.create_private_directory(str(state), user_sid=self.sid)
        target, source = state / "active.json", state / "ready.tmp"
        record = {
            "schema": 3, "record": "active", "state": "STARTING",
            "project_root": str(self.project), "pid": 4321,
            "process_start": {"kind": "windows_filetime", "ticks_100ns": 12345},
            "executable": str(self.project / "fake-python.exe"),
            "entry": str(self.project / "core" / "cli" / "model_proxy.py"),
            "config": str(self.project / "config" / "fake.json"),
            "instance_nonce": "a" * 32,
            "listen": {"host": "127.0.0.1", "port": 12345},
            "runtime_paths": {key: str(state / (key + ".fake")) for key in PATH_KEYS},
        }
        self._create_private(target, json.dumps(record).encode())
        self._create_private(source, json.dumps(dict(record, state="READY")).encode())
        control = WindowsControl(str(self.project), config_path=record["config"])
        entered, release = threading.Event(), threading.Event()
        outcome = {}
        original = self.win._NativeAPI.read_all

        def gated_read(api, handle, *, max_bytes=None):
            entered.set()
            if not release.wait(60):
                raise RuntimeError("fixture CLI read release timed out")
            return original(api, handle, max_bytes=max_bytes)

        def reader():
            try:
                outcome["value"] = control._active()
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=reader, daemon=True)
        with patch.object(self.win._NativeAPI, "read_all", new=gated_read):
            try:
                thread.start()
                self.assertTrue(entered.wait(45), "CLI reader did not reach protected file read: "
                                + repr(outcome.get("error")))
                child_code = (
                    "import sys; from core.platform_windows import _NativeAPI; api=_NativeAPI(); "
                    "\ntry: api.replace_existing(sys.argv[1],sys.argv[2])"
                    "\nexcept OSError as e: print('WINERROR='+str(getattr(e,'winerror',None))); sys.exit(10)"
                    "\nelse: print('REPLACE_OK')\n"
                )
                child = subprocess.run([sys.executable, "-B", "-c", child_code, str(target), str(source)],
                                       cwd=ROOT, text=True, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, timeout=30)
                self.assertEqual(child.returncode, 10, (child.stdout, child.stderr))
                self.assertEqual(child.stdout.strip(), "WINERROR=32")
            finally:
                release.set()
                thread.join(65)
        self.assertFalse(thread.is_alive(), "CLI record reader did not finish")
        if "error" in outcome:
            raise AssertionError("CLI record reader failed") from outcome["error"]
        self.assertEqual(outcome["value"], record)
        self.assertTrue(source.exists())
        self.api.replace_existing(str(target), str(source))
        self.assertEqual(json.loads(target.read_bytes())["state"], "READY")

    def test_record_writer_waits_for_actual_cli_read_before_committing_once(self):
        from core import discovery, platform_lock
        from core.cli.windows_control import WindowsControl
        from core.runtime_paths import PATH_KEYS

        state = self.project / ".runtime"
        self.api.create_private_directory(str(state), user_sid=self.sid)
        paths = {key: str(state / (key + ".fake")) for key in PATH_KEYS}
        snapshot = discovery.inspect_runtime_identities(str(self.project), paths, windows_light=True)
        anchor = platform_lock.acquire_lock(snapshot, "anchor.lock", create=True)
        try:
            legacy = platform_lock.acquire_lock(anchor.snapshot, "lock", create=True, anchor=anchor)
            try:
                record = {
                    "schema": 3, "record": "active", "state": "STARTING",
                    "project_root": str(self.project), "pid": 4321,
                    "process_start": {"kind": "windows_filetime", "ticks_100ns": 12345},
                    "executable": str(self.project / "fake-python.exe"),
                    "entry": str(self.project / "core" / "cli" / "model_proxy.py"),
                    "config": str(self.project / "config" / "fake.json"),
                    "instance_nonce": "a" * 32,
                    "listen": {"host": "127.0.0.1", "port": 12345},
                    "runtime_paths": paths,
                }
                discovery.write_instance_record(state, "active.json", record, anchor=anchor, legacy=legacy)
                ready = dict(record, state="READY")
                control = WindowsControl(str(self.project), config_path=record["config"])
                reading, release, busy = threading.Event(), threading.Event(), threading.Event()
                reader_result, writer_result, replacements = {}, {}, []
                original_read = self.win._NativeAPI.read_all
                original_reserve = self.win._NativeAPI.open_replace_reservation
                original_replace = self.win._NativeAPI.replace_existing
                reader_thread = None

                def gated_read(api, handle, *, max_bytes=None):
                    if threading.current_thread() is reader_thread:
                        reading.set()
                        if not release.wait(60):
                            raise RuntimeError("fixture reader wait timed out")
                    return original_read(api, handle, max_bytes=max_bytes)

                def observed_reserve(api, path):
                    try:
                        return original_reserve(api, path)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 32:
                            busy.set()
                        raise

                def observed_replace(api, target, source):
                    replacements.append((target, source))
                    return original_replace(api, target, source)

                def reader():
                    try:
                        reader_result["value"] = control._active()
                    except BaseException as exc:
                        reader_result["error"] = exc

                def writer():
                    try:
                        discovery.write_instance_record(state, "active.json", ready,
                                                        anchor=anchor, legacy=legacy)
                        writer_result["success"] = True
                    except BaseException as exc:
                        writer_result["error"] = exc

                reader_thread = threading.Thread(target=reader, daemon=True)
                writer_thread = threading.Thread(target=writer, daemon=True)
                with patch.object(self.win._NativeAPI, "read_all", new=gated_read), \
                     patch.object(self.win._NativeAPI, "open_replace_reservation", new=observed_reserve), \
                     patch.object(self.win._NativeAPI, "replace_existing", new=observed_replace):
                    try:
                        reader_thread.start()
                        self.assertTrue(reading.wait(45), "fixture CLI read did not start: "
                                        + repr(reader_result.get("error")))
                        writer_thread.start()
                        self.assertTrue(busy.wait(45), "writer did not encounter the held reader: "
                                        + repr(writer_result.get("error")))
                    finally:
                        release.set()
                        reader_thread.join(65)
                        if writer_thread.ident is not None:
                            writer_thread.join(65)
                self.assertFalse(reader_thread.is_alive())
                self.assertFalse(writer_thread.is_alive())
                if "error" in writer_result:
                    raise AssertionError("record write failed") from writer_result["error"]
                self.assertTrue(writer_result.get("success"))
                self.assertEqual(len(replacements), 1)
                self.assertEqual(discovery.read_windows_active(state)["state"], "READY")
            finally:
                legacy.close()
        finally:
            anchor.close()

    def test_cli_active_two_reads_can_observe_starting_then_ready(self):
        from core import discovery
        from core.cli.windows_control import WindowsControl
        from core.runtime_paths import PATH_KEYS

        state = self.project / ".runtime"
        self.api.create_private_directory(str(state), user_sid=self.sid)
        target, source = state / "active.json", state / "ready.tmp"
        record = {
            "schema": 3, "record": "active", "state": "STARTING",
            "project_root": str(self.project), "pid": 4321,
            "process_start": {"kind": "windows_filetime", "ticks_100ns": 12345},
            "executable": str(self.project / "fake-python.exe"),
            "entry": str(self.project / "core" / "cli" / "model_proxy.py"),
            "config": str(self.project / "config" / "fake.json"),
            "instance_nonce": "a" * 32,
            "listen": {"host": "127.0.0.1", "port": 12345},
            "runtime_paths": {key: str(state / (key + ".fake")) for key in PATH_KEYS},
        }
        self._create_private(target, json.dumps(record).encode())
        self._create_private(source, json.dumps(dict(record, state="READY")).encode())
        control = WindowsControl(str(self.project), config_path=record["config"])
        original, observed = discovery.read_instance_record, []

        def read_then_transition(state_dir, name):
            value = original(state_dir, name)
            observed.append(value["state"])
            if len(observed) == 1:
                # The first protected read has fully closed its handles.
                # Simulate the service publishing its valid next generation.
                self.api.replace_existing(str(target), str(source))
            return value

        with patch.object(discovery, "read_instance_record", side_effect=read_then_transition):
            with self.assertRaises(discovery.PreflightError) as caught:
                control._active()
        self.assertEqual(observed, ["STARTING", "READY"])
        self.assertEqual(caught.exception.code, "records_changed")
        self.assertEqual(discovery.read_windows_active(state)["state"], "READY")

    def test_protected_product_read_blocks_replace_in_another_process(self):
        # Pause the actual read_guarded_file after it has opened and verified
        # the target. The CLI's read_windows_active uses this very read path.
        entered, release = threading.Event(), threading.Event()
        outcome = {}
        original = self.api.read_all

        def gated_read(handle, *, max_bytes=None):
            entered.set()
            if not release.wait(60):
                raise RuntimeError("fixture read release timed out")
            return original(handle, max_bytes=max_bytes)

        def reader():
            try:
                outcome["value"] = self.win.read_guarded_file(
                    str(self.target), backend=self.api, trusted_boundary=str(self.project),
                    max_bytes=65536)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=reader, daemon=True)
        with patch.object(self.api, "read_all", side_effect=gated_read):
            try:
                thread.start()
                self.assertTrue(entered.wait(45),
                                "protected product read did not reach the held-file boundary: "
                                + repr(outcome.get("error")))
                child_code = (
                    "import sys; from core.platform_windows import _NativeAPI; "
                    "api=_NativeAPI(); "
                    "\ntry: api.replace_existing(sys.argv[1],sys.argv[2])"
                    "\nexcept OSError as e: print('WINERROR='+str(getattr(e,'winerror',None))); sys.exit(10)"
                    "\nelse: print('REPLACE_OK')\n"
                )
                child = subprocess.run([sys.executable, "-B", "-c", child_code,
                                        str(self.target), str(self.source)],
                                       cwd=ROOT, text=True, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, timeout=30)
                self.assertEqual(child.returncode, 10, (child.stdout, child.stderr))
                self.assertEqual(child.stdout.strip(), "WINERROR=32")
                self.assertTrue(self.source.exists())
                self.assertEqual(self.target.read_bytes(), b'{"state":"STARTING"}')
            finally:
                release.set()
                thread.join(65)
        self.assertFalse(thread.is_alive(), "protected reader did not terminate")
        if "error" in outcome:
            raise AssertionError("protected reader failed") from outcome["error"]
        self.assertEqual(outcome["value"].data, b'{"state":"STARTING"}')
        # This is a new operation in an isolated fake fixture after proving
        # the previous failure, not an automatic retry of a production write.
        self.api.replace_existing(str(self.target), str(self.source))
        self.assertEqual(self.target.read_bytes(), b'{"state":"READY"}')
        self.assertFalse(self.source.exists())


if __name__ == "__main__":
    unittest.main()
