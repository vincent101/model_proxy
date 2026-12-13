"""Native NTFS diagnostic: protected record reads versus record replacement.

Uses only fresh fake files in a temporary directory. No service, network,
production configuration, credentials or real runtime paths are accessed.
"""
from __future__ import annotations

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
