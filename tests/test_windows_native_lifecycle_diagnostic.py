"""Native Windows lifecycle on a private throwaway project and fake config.

Only an owned temporary project, localhost ephemeral port and owned child are
used. No real config, credentials, service, account or network is consulted.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt" and os.environ.get("MODEL_PROXY_RUN_NATIVE_LIFECYCLE") == "1",
                     "requires opted-in native Windows lifecycle environment with working WMI")
class NativeLifecycleDiagnosticTests(unittest.TestCase):
    def test_owned_project_on_status_restart_off_twice(self):
        from core.cli import windows_control as wc
        # Load the helper before instrumenting Popen: its ownership contract
        # intentionally requires the original native Popen class.
        from core.cli import windows_command_line  # noqa: F401
        from core.runtime_paths import DEFAULTS
        from core import claudian_titles, platform_windows as win, session_identity

        vendor = str(ROOT / "vendor" / "mtsso_keeper")
        sys.path.insert(0, vendor)
        self.addCleanup(lambda: sys.path.remove(vendor))
        import windows_credential_io

        with tempfile.TemporaryDirectory(prefix="mp-native-life-fake-") as temp:
            # The hosted runner may return an 8.3 temp alias. Use the same
            # canonical spelling for CLI and service launch arguments.
            temp_root = Path(temp).resolve()
            api = win._NativeAPI()
            sid = windows_credential_io._Native().user_sid()
            root = temp_root / "private-project"
            api.create_private_directory(str(root), user_sid=sid)
            api.create_private_directory(str(root / "config"), user_sid=sid)
            shutil.copytree(ROOT / "core", root / "core",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copyfile(ROOT / "VERSION", root / "VERSION")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            self.assertNotEqual(port, 18889)
            config = root / "config" / "model_proxy_config.json"
            payload = {"listen": {"host": "127.0.0.1", "port": port},
                       "admin_token": "fake-test-only-" + "a" * 32,
                       "supplies": [], "routes": [], "strategies": []}
            for path, data in ((config, payload), (root / "config" / "runtime_paths.json", DEFAULTS)):
                handle = api.open_private_candidate(str(path), user_sid=sid)
                try:
                    api.write_all_and_flush(handle, json.dumps(data).encode())
                finally:
                    api.close(handle)
            out, err = io.StringIO(), io.StringIO()
            control = wc.WindowsControl(str(root), config_path=str(config), out=out, err=err,
                                        startup_timeout=300, serve_timeout=60)
            owned, spawn = [], subprocess.Popen
            entry = str(root / "core" / "cli" / "model_proxy.py")

            def capture_owned(*args, **kwargs):
                proc = spawn(*args, **kwargs)
                argv = args[0] if args else kwargs.get("args")
                if isinstance(argv, (list, tuple)) and entry in argv:
                    owned.append(proc)
                return proc

            env = {"HOME": str(temp_root), "USERPROFILE": str(temp_root),
                   "LOCALAPPDATA": str(temp_root), "MODEL_PROXY_CONFIG": str(config)}
            try:
                # Already-imported status loaders retain their default directories.
                with (patch.dict(os.environ, env),
                      patch.object(wc.subprocess, "Popen", side_effect=capture_owned),
                      patch.object(session_identity, "DEFAULT_SESSIONS_DIR", temp_root / "cc-sessions"),
                      patch.object(session_identity, "DEFAULT_CODEX_SESSIONS_DIR", temp_root / "codex-sessions"),
                      patch.object(claudian_titles, "DEFAULT_CLAUDIAN_SESSIONS_DIR", temp_root / "claudian-sessions")):
                    os.environ.pop("MODEL_PROXY_PORT", None)
                    os.environ.pop("MODEL_PROXY_PROVIDER_SETTINGS", None)
                    for cycle in (1, 2):
                        previous_count = len(owned)
                        out.seek(0); out.truncate(0); err.seek(0); err.truncate(0)
                        rc = control.on()
                        self.assertEqual(rc, 0, f"cycle {cycle} on: {err.getvalue()}")
                        self.assertIn("started and verified", out.getvalue())
                        self.assertEqual(len(owned), previous_count + 1)
                        old = owned[-1]
                        self.assertIsNone(old.poll())
                        out.seek(0); out.truncate(0); err.seek(0); err.truncate(0)
                        self.assertEqual(control.status(), 0, err.getvalue())
                        self.assertIn("running and verified", out.getvalue())
                        out.seek(0); out.truncate(0); err.seek(0); err.truncate(0)
                        rc = control.restart()
                        self.assertEqual(rc, 0, f"cycle {cycle} restart: {err.getvalue()}")
                        self.assertIn("started and verified", out.getvalue())
                        self.assertEqual(len(owned), previous_count + 2)
                        self.assertIsNotNone(old.poll())
                        new = owned[-1]
                        self.assertNotEqual(new.pid, old.pid)
                        self.assertIsNone(new.poll())
                        out.seek(0); out.truncate(0); err.seek(0); err.truncate(0)
                        self.assertEqual(control.status(), 0, err.getvalue())
                        self.assertRegex(out.getvalue(), rf"\bpid {new.pid}\b")
                        self.assertIn("running and verified", out.getvalue())
                        out.seek(0); out.truncate(0); err.seek(0); err.truncate(0)
                        self.assertEqual(control.off(), 0, err.getvalue())
                        new.wait(timeout=15)
            finally:
                # These are only Popen handles from this temporary test project.
                for child in owned:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=15)
                    if child.stderr is not None:
                        child.stderr.close()


if __name__ == "__main__":
    unittest.main()
