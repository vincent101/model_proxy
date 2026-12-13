"""Startup diagnostics never expose arbitrary stderr or change state decisions."""
import errno
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from core import startup_diagnostics as diag
from core import server
from core.cli import windows_control as wc
from core.listen_config import ListenConfigError, resolve_listen
from core.runtime_paths import RuntimePathsError, read_runtime_paths
from tests.test_windows_control_a_contract import ROOT, CONFIG


class StartupDiagnosticTests(unittest.TestCase):
    def test_parser_returns_known_category_and_fixed_detail_only(self):
        raw = (b'model_proxy: startup failed (record_postcheck_failed): secret-token\n'
               b'model_proxy: startup detail (config JSON syntax: line 31, column 138)\n')
        capture = diag.capture_stderr(io.BytesIO(raw))
        self.assertEqual(diag.parse_stderr(capture),
                         ('record_postcheck_failed', 'config JSON syntax: line 31, column 138'))

    def test_untrusted_text_and_incomplete_frames_are_not_returned(self):
        for text in (b'model_proxy: startup failed (SECRET)\n',
                     b'prefix model_proxy: startup failed (record_invalid)\n',
                     b'model_proxy: startup failed (record_invalid): SECRET'):
            with self.subTest(text=text):
                self.assertEqual(diag.parse_stderr(diag.capture_stderr(io.BytesIO(text))), (None, None))
        raw = (b'model_proxy: startup failed (record_invalid): FAKE_SECRET\n'
               b'model_proxy: startup detail (invalid field: SECRET)\n')
        self.assertEqual(diag.parse_stderr(diag.capture_stderr(io.BytesIO(raw))),
                         ('record_invalid', None))
        for detail in ('invalid field: SECRET', 'config JSON syntax: line 1, column 1 SECRET',
                       'OS error: SECRET', '/Users/SECRET', 'invalid field: listen.port.secret'):
            self.assertIsNone(diag.safe_detail(detail))

    def test_listen_errors_expose_only_safe_metadata(self):
        cases = [('{"admin_token":"FAKE_SECRET",\n "listen": }', 'config JSON syntax: line 2, column 12'),
                 (json.dumps({'listen': {'host': '127.0.0.1', 'port': 'FAKE_SECRET'}}),
                  'invalid field: listen.port'),
                 (json.dumps({'listen': {'host': '0.0.0.0', 'port': 12345}}),
                  'invalid field: allow_hosts')]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'config.json'
            for text, expected in cases:
                p.write_text(text)
                with self.subTest(expected=expected), self.assertRaises(ListenConfigError) as caught:
                    resolve_listen(p)
                result = diag.safe_listen_detail(caught.exception)
                self.assertEqual(result, expected)
                self.assertNotIn('FAKE_SECRET', result)

    def test_runtime_config_syntax_metadata_never_forwards_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'runtime_paths.json'
            path.write_text('{\n "log": SECRET}')
            with self.assertRaises(RuntimePathsError) as caught:
                read_runtime_paths(path, project_root=tmp)
        self.assertEqual(caught.exception.code, 'unreadable_file')
        self.assertEqual(caught.exception.detail, 'runtime paths JSON syntax: line 2, column 9')
        self.assertNotIn('SECRET', str(caught.exception))

    def test_safe_os_error_category_no_filename_or_raw_message(self):
        cases = [(errno.EADDRINUSE, 'address_in_use'), (errno.EACCES, 'permission_denied'),
                 (errno.ENOSPC, 'disk_full'), (errno.ENOENT, 'file_missing')]
        for number, category in cases:
            self.assertEqual(diag.os_error_detail(OSError(number, 'FAKE_SECRET', '/private')),
                             'OS error: ' + category)
        self.assertIsNone(diag.os_error_detail(OSError(98765, 'FAKE_SECRET')))

    def test_windows_before_spawn_config_error_does_not_signal_or_start(self):
        error = ListenConfigError('FAKE_SECRET', field='listen.port')
        err = io.StringIO()
        c = wc.WindowsControl(ROOT, config_path=CONFIG, out=io.StringIO(), err=err)
        with mock.patch.object(wc.os, 'name', 'nt'), \
             mock.patch.object(c, '_configuration', side_effect=error), \
             mock.patch.object(c, '_off_locked') as off, \
             mock.patch.object(c, '_on_locked') as on:
            self.assertEqual(c.restart(), 1)
        off.assert_not_called()
        on.assert_not_called()
        self.assertIn('invalid field: listen.port', err.getvalue())
        self.assertNotIn('FAKE_SECRET', err.getvalue())

    def test_service_reports_fixed_os_error_category_without_secret(self):
        err = io.StringIO()
        failure = OSError(errno.EADDRINUSE, 'FAKE_SECRET', '/private/secret')
        # Exercise the public Windows startup branch with a stub, without
        # opening a runtime directory or listener on either test platform.
        target = '_windows_main'
        with mock.patch.object(server.os, 'name', 'nt'), mock.patch.object(server.sys, 'platform', 'win32'), \
             mock.patch.object(server, target, side_effect=failure), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                server.main()
        self.assertEqual(caught.exception.code, 1)
        code, detail = diag.parse_stderr(diag.capture_stderr(io.BytesIO(err.getvalue().encode())))
        self.assertEqual(code, 'OSError')
        self.assertEqual(detail, 'OS error: address_in_use')
        self.assertNotIn('FAKE_SECRET', err.getvalue())
        self.assertNotIn('/private/secret', err.getvalue())

    def test_service_config_validation_reports_safe_field_and_fixed_category(self):
        err = io.StringIO()
        error = server.ConfigFieldError('top.cooldown_rules[2].cooldown_seconds')
        # Exercise the public Windows startup branch with a stub, without
        # opening a runtime directory or listener on either test platform.
        target = '_windows_main'
        with mock.patch.object(server.os, 'name', 'nt'), mock.patch.object(server.sys, 'platform', 'win32'), \
             mock.patch.object(server, target, side_effect=error), redirect_stderr(err):
            with self.assertRaises(SystemExit):
                server.main()
        code, detail = diag.parse_stderr(diag.capture_stderr(io.BytesIO(err.getvalue().encode())))
        self.assertEqual(code, 'config_validation_error')
        self.assertEqual(detail, 'invalid field: top.cooldown_rules[2].cooldown_seconds')
        self.assertIsNone(diag.safe_detail('invalid field: top.cooldown_rules[2].FAKE_SECRET'))

    def test_service_unclassified_value_error_is_not_misreported_as_config(self):
        err = io.StringIO()
        # Exercise the public Windows startup branch with a stub, without
        # opening a runtime directory or listener on either test platform.
        target = '_windows_main'
        with mock.patch.object(server.os, 'name', 'nt'), mock.patch.object(server.sys, 'platform', 'win32'), \
             mock.patch.object(server, target, side_effect=ValueError('FAKE_SECRET')), redirect_stderr(err):
            with self.assertRaises(SystemExit):
                server.main()
        code, detail = diag.parse_stderr(diag.capture_stderr(io.BytesIO(err.getvalue().encode())))
        self.assertEqual((code, detail), ('unexpected_error', None))
        self.assertNotIn('FAKE_SECRET', err.getvalue())

    def test_unconfirmed_windows_child_reports_stage_not_success(self):
        for stage in ('waiting_for_ready', 'waiting_for_response'):
            err = io.StringIO()
            c = wc.WindowsControl(ROOT, config_path=CONFIG, out=io.StringIO(), err=err)
            error = wc.WindowsControlError('startup_unconfirmed', stage=stage)
            with self.subTest(stage=stage), mock.patch.object(wc.os, 'name', 'nt'), \
                 mock.patch.object(c, '_configuration', side_effect=error):
                self.assertEqual(c.on(), 1)
            self.assertIn('stage=' + stage, err.getvalue())
            self.assertIn('child may still be running; check status', err.getvalue())

    def test_record_failure_forwards_only_fixed_recovery_metadata(self):
        from core.discovery import WindowsRecordCommitError, WindowsRecordRecovery
        failure = WindowsRecordCommitError("record_commit_unknown", stage="api_failed", winerror=32,
            recovery=WindowsRecordRecovery("original", "replacement", "not_assumed"),
            temporary_created=True, temporary_may_contain_data=True)
        err = io.StringIO()
        with mock.patch.object(server.os, 'name', 'nt'), mock.patch.object(server.sys, 'platform', 'win32'), \
             mock.patch.object(server, '_windows_main', side_effect=failure), redirect_stderr(err):
            with self.assertRaises(SystemExit):
                server.main()
        code, detail = diag.parse_stderr(diag.capture_stderr(io.BytesIO(err.getvalue().encode())))
        self.assertEqual(code, "record_commit_unknown")
        self.assertIn("stage=api_failed winerror=32", detail)
        self.assertIn("target=original source=replacement", detail)
        self.assertIsNone(diag.safe_detail(detail + " FAKE_SECRET"))
        self.assertIsNone(diag.safe_detail(detail.replace("winerror=32", "winerror=9999999999")))

    def test_ready_hint_requires_closed_pipe_and_a_complete_exact_frame(self):
        import threading
        data = bytearray(b"model_proxy: startup ready\n")
        done = threading.Event()
        capture = (data, threading.Lock(), done)
        self.assertFalse(diag.startup_ready(capture))
        done.set()
        self.assertTrue(diag.startup_ready(capture))
        for raw in (b"model_proxy: startup ready", b"prefix model_proxy: startup ready\n",
                    b"model_proxy: startup ready SECRET\n", b"model_proxy: startup failed (unexpected_error)\n"):
            cap = diag.capture_stderr(io.BytesIO(raw))
            cap[2].wait(2)
            self.assertFalse(diag.startup_ready(cap))

    def test_ready_hint_survives_noisy_bounded_capture(self):
        raw = b'x' * 20000 + b'\nmodel_proxy: startup ready\n'
        cap = diag.capture_stderr(io.BytesIO(raw))
        self.assertTrue(cap[2].wait(2))
        self.assertLessEqual(len(cap[0]), 8192)
        self.assertTrue(diag.startup_ready(cap))
        # A suffix of an oversized line is not a complete frame.
        bad = diag.capture_stderr(io.BytesIO(b'x' * 1000 + b'model_proxy: startup ready\n'))
        self.assertTrue(bad[2].wait(2))
        self.assertFalse(diag.startup_ready(bad))

    def test_unknown_diagnostic_type_is_not_printed(self):
        err = io.StringIO()
        c = wc.WindowsControl(ROOT, config_path=CONFIG, out=io.StringIO(), err=err)
        with mock.patch.object(wc.os, 'name', 'nt'), \
             mock.patch.object(c, '_configuration', side_effect=wc.WindowsControlError(
                 'startup_failed', diagnostic='record_invalid', diagnostic_detail='FAKE_SECRET')):
            self.assertEqual(c.on(), 1)
        self.assertIn('child reported record_invalid', err.getvalue())
        self.assertNotIn('FAKE_SECRET', err.getvalue())


if __name__ == '__main__':
    unittest.main()
