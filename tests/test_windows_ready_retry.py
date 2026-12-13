"""Offline tests for the Windows READY-before-serving startup window."""
import contextlib
import errno
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.cli import windows_control as wc
from core.discovery import PreflightError
from tests.test_windows_control_a_contract import ROOT, CONFIG, PATHS, RECORD


class ReadyRetryTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.out = io.StringIO()
        self.control = wc.WindowsControl(
            ROOT, config_path=CONFIG, startup_timeout=5, serve_timeout=2,
            request_timeout=1, out=self.out, err=io.StringIO())
        self.child = Mock(pid=RECORD["pid"], stderr=None)
        self.child.poll.return_value = None

    def sleep(self, seconds):
        self.clock += seconds

    def run_start(self, effects, records=None):
        if records is None:
            records = [None, RECORD, RECORD, RECORD, RECORD, RECORD, RECORD]
        patches = [
            patch.object(self.control, "_active", side_effect=records),
            patch.object(self.control, "_locator_hint", return_value=True),
            patch.object(self.control, "_probe_start_locks"),
            patch.object(self.control, "_probe_port"),
            patch.object(self.control, "_match_listener"),
            patch.object(self.control, "_request", side_effect=effects),
            patch.object(wc.subprocess, "Popen", return_value=self.child),
            patch.object(wc.uuid, "uuid4", return_value=SimpleNamespace(hex=RECORD["instance_nonce"])),
            patch.object(wc.time, "monotonic", side_effect=lambda: self.clock),
            patch.object(wc.time, "sleep", side_effect=self.sleep),
            patch.object(wc, "_startup_ready", return_value=True),
        ]
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(item) for item in patches]
            self.control._on_locked(PATHS, RECORD["listen"])
            return mocks[5]

    def test_status_timeout_then_success_rechecks_record(self):
        request = self.run_start([wc.WindowsControlError("request_timeout"), None])
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(call.args[2] == "status" for call in request.call_args_list))
        self.assertIn("started and verified", self.out.getvalue())

    def test_timeout_exhaustion_reports_unknown_does_not_kill(self):
        with self.assertRaises(wc.WindowsControlError) as caught:
            self.run_start([wc.WindowsControlError("request_timeout")] * 6)
        self.assertEqual(caught.exception.code, "startup_unconfirmed")
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_startup_unconfirmed_includes_last_timeout_stage(self):
        error = wc.WindowsControlError("request_timeout", request_stage="response_headers")
        with self.assertRaises(wc.WindowsControlError) as caught:
            self.run_start([error] * 6)
        self.assertEqual(caught.exception.stage, "waiting_for_response")
        self.assertEqual(caught.exception.request_stage, "response_headers")
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_peer_identity_failure_is_not_retried(self):
        with self.assertRaises(wc.WindowsControlError) as caught:
            self.run_start([wc.WindowsControlError("record_endpoint_changed")])
        self.assertEqual(caught.exception.code, "record_endpoint_changed")

    def test_changed_ready_record_is_not_retried(self):
        changed = dict(RECORD, process_start={"kind": "windows_filetime", "ticks_100ns": 999})
        with self.assertRaises(wc.WindowsControlError) as caught:
            self.run_start([wc.WindowsControlError("request_timeout")],
                           records=[None, RECORD, changed])
        self.assertEqual(caught.exception.code, "record_changed")

    def test_transient_records_changed_waits_for_fresh_verified_record(self):
        transition = PreflightError("records_changed", "fixture transition")
        request = self.run_start([None], records=[None, transition, RECORD])
        request.assert_called_once()
        self.assertIn("started and verified", self.out.getvalue())
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_persistent_records_changed_times_out_without_signalling(self):
        transition = PreflightError("records_changed", "fixture transition")
        with self.assertRaises(wc.WindowsControlError) as caught:
            self.run_start([], records=[None] + [transition] * 70)
        self.assertEqual(caught.exception.code, "startup_unconfirmed")
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_no_record_read_before_child_ready_hint(self):
        observations = []
        def active():
            observations.append(self.clock)
            return None if len(observations) == 1 else RECORD
        with patch.object(self.control, "_active", side_effect=active), \
             patch.object(self.control, "_locator_hint", return_value=True), \
             patch.object(self.control, "_probe_start_locks"), \
             patch.object(self.control, "_probe_port"), \
             patch.object(self.control, "_match_listener"), \
             patch.object(self.control, "_request") as request, \
             patch.object(wc.subprocess, "Popen", return_value=self.child), \
             patch.object(wc.uuid, "uuid4", return_value=SimpleNamespace(hex=RECORD["instance_nonce"])), \
             patch.object(wc.time, "monotonic", side_effect=lambda: self.clock), \
             patch.object(wc.time, "sleep", side_effect=self.sleep), \
             patch.object(wc, "_startup_ready", side_effect=lambda _: self.clock >= 1.0):
            self.control._on_locked(PATHS, RECORD["listen"])
        self.assertEqual(len(observations), 2)  # one pre-spawn and one after hint
        self.assertGreaterEqual(observations[1], 1.0)
        request.assert_called_once()

    def test_missing_ready_hint_times_out_without_post_spawn_record_read(self):
        with patch.object(self.control, "_active", return_value=None) as active, \
             patch.object(self.control, "_probe_start_locks"), \
             patch.object(self.control, "_probe_port"), \
             patch.object(wc.subprocess, "Popen", return_value=self.child), \
             patch.object(wc.time, "monotonic", side_effect=lambda: self.clock), \
             patch.object(wc.time, "sleep", side_effect=self.sleep), \
             patch.object(wc, "_startup_ready", return_value=False):
            with self.assertRaises(wc.WindowsControlError) as caught:
                self.control._on_locked(PATHS, RECORD["listen"])
        self.assertEqual(caught.exception.code, "startup_unconfirmed")
        active.assert_called_once()  # only the initial pre-spawn check
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_child_exit_during_retry_is_not_reported_success(self):
        self.child.poll.side_effect = [None, 1]
        with self.assertRaises(wc.WindowsControlError) as caught:
            self.run_start([wc.WindowsControlError("request_timeout")])
        self.assertEqual(caught.exception.code, "startup_failed")

    def test_defaults_keep_lock_timeout_separate(self):
        control = wc.WindowsControl(ROOT, config_path=CONFIG)
        self.assertEqual((control.lock_timeout, control.startup_timeout, control.serve_timeout),
                         (15.0, 360.0, 60.0))

    def test_slow_starting_instance_gets_360_second_default_budget(self):
        self.control = wc.WindowsControl(ROOT, config_path=CONFIG, out=self.out)
        starting = dict(RECORD, state="STARTING")
        observations = [0]

        def read_active():
            observations[0] += 1
            if observations[0] == 1:
                return None
            return RECORD if self.clock >= 250.0 else starting

        def advance(_seconds):
            self.clock += 1.0

        with patch.object(self.control, "_active", side_effect=read_active), \
             patch.object(self.control, "_locator_hint", return_value=True), \
             patch.object(self.control, "_probe_start_locks"), \
             patch.object(self.control, "_probe_port"), \
             patch.object(self.control, "_match_listener"), \
             patch.object(self.control, "_request") as request, \
             patch.object(wc.subprocess, "Popen", return_value=self.child), \
             patch.object(wc.uuid, "uuid4", return_value=SimpleNamespace(hex=RECORD["instance_nonce"])), \
             patch.object(wc.time, "monotonic", side_effect=lambda: self.clock), \
             patch.object(wc.time, "sleep", side_effect=advance), \
             patch.object(wc, "_startup_ready", return_value=True):
            self.control._on_locked(PATHS, RECORD["listen"])
        self.assertGreaterEqual(self.clock, 250.0)
        request.assert_called_once_with(RECORD, PATHS, "status")
        self.assertIn("started and verified", self.out.getvalue())


class RequestTimeoutTests(unittest.TestCase):
    def test_busy_port_reports_port_busy(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        sock.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
        with patch.object(wc.socket, "SO_EXCLUSIVEADDRUSE", 4, create=True), \
             patch.object(wc.socket, "socket", return_value=sock):
            with self.assertRaises(wc.WindowsControlError) as caught:
                wc.WindowsControl._probe_port(RECORD["listen"])
        self.assertEqual(caught.exception.code, "port_busy")

    def test_socket_connect_timeout_is_classified(self):
        control = wc.WindowsControl(ROOT, config_path=CONFIG)
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        sock.connect.side_effect = TimeoutError("details must not leak")
        with patch.object(wc.socket, "socket", return_value=sock):
            with self.assertRaises(wc.WindowsControlError) as caught:
                control._request(RECORD, PATHS, "status")
        self.assertEqual(caught.exception.code, "request_timeout")
        self.assertEqual(caught.exception.request_stage, "connect")
        sock.sendall.assert_not_called()

    def test_response_timeout_is_classified_without_retrying_reload(self):
        control = wc.WindowsControl(ROOT, config_path=CONFIG)
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        peer = Mock()
        peer.__enter__ = Mock(return_value=peer)
        peer.__exit__ = Mock(return_value=False)
        peer.endpoint = SimpleNamespace(family=wc.socket.AF_INET,
                                        peer_ip=b"\x7f\x00\x00\x01",
                                        peer_port=RECORD["listen"]["port"])
        snapshot = Mock(exists=True, contents=json.dumps({"admin_token": "fake-only"}).encode())
        response = Mock()
        response.begin.side_effect = TimeoutError("details must not leak")
        with patch.object(wc.socket, "socket", return_value=sock), \
             patch.object(wc.windows_process, "verify_socket_owner", return_value=peer), \
             patch.object(control, "_verify_entry"), \
             patch("core.windows_secure_files.capture_target",
                   return_value=contextlib.nullcontext(snapshot)), \
             patch.object(wc.http.client, "HTTPResponse", return_value=response):
            with self.assertRaises(wc.WindowsControlError) as caught:
                control._request(RECORD, PATHS, "reload")
        self.assertEqual(caught.exception.code, "request_timeout")
        self.assertEqual(caught.exception.request_stage, "response_headers")
        sock.sendall.assert_called_once()

    def test_send_and_body_timeouts_have_distinct_fixed_stages(self):
        for failing, stage in (("send", "send"), ("read", "response_body")):
            with self.subTest(failing=failing):
                control = wc.WindowsControl(ROOT, config_path=CONFIG)
                sock = Mock()
                sock.__enter__ = Mock(return_value=sock)
                sock.__exit__ = Mock(return_value=False)
                peer = Mock()
                peer.__enter__ = Mock(return_value=peer)
                peer.__exit__ = Mock(return_value=False)
                peer.endpoint = SimpleNamespace(family=wc.socket.AF_INET,
                                                peer_ip=b"\x7f\x00\x00\x01",
                                                peer_port=RECORD["listen"]["port"])
                snapshot = Mock(exists=True, contents=json.dumps({"admin_token": "fake-only"}).encode())
                response = Mock()
                if failing == "send":
                    sock.sendall.side_effect = TimeoutError("sensitive detail")
                else:
                    response.read.side_effect = TimeoutError("sensitive detail")
                with patch.object(wc.socket, "socket", return_value=sock), \
                     patch.object(wc.windows_process, "verify_socket_owner", return_value=peer), \
                     patch.object(control, "_verify_entry"), \
                     patch("core.windows_secure_files.capture_target",
                           return_value=contextlib.nullcontext(snapshot)), \
                     patch.object(wc.http.client, "HTTPResponse", return_value=response):
                    with self.assertRaises(wc.WindowsControlError) as caught:
                        control._request(RECORD, PATHS, "status")
                self.assertEqual((caught.exception.code, caught.exception.request_stage),
                                 ("request_timeout", stage))
                self.assertNotIn("sensitive", str(caught.exception))

    def test_status_retry_only_for_timeout_and_with_full_fresh_request(self):
        control = wc.WindowsControl(ROOT, config_path=CONFIG)
        answer = ({"supplies": []}, "fake-only")
        for error, calls in ((wc.WindowsControlError("request_timeout", request_stage="response_headers"), 2),
                             (wc.WindowsControlError("record_changed"), 1)):
            with self.subTest(error=error.code), \
                 patch.object(control, "_request", side_effect=[error, answer]) as request, \
                 patch.object(wc.time, "sleep") as sleep:
                if calls == 2:
                    self.assertEqual(control._request_status_with_retry(RECORD, PATHS), answer)
                    sleep.assert_called_once_with(0.2)
                else:
                    with self.assertRaises(wc.WindowsControlError) as caught:
                        control._request_status_with_retry(RECORD, PATHS)
                    self.assertEqual(caught.exception.code, "record_changed")
                    sleep.assert_not_called()
                self.assertEqual(request.call_count, calls)
                self.assertTrue(all(c.args == (RECORD, PATHS, "status") for c in request.call_args_list))

    def test_public_status_retries_then_verifies_configuration(self):
        out, err = io.StringIO(), io.StringIO()
        control = wc.WindowsControl(ROOT, config_path=CONFIG, out=out, err=err)
        answer = ({"supplies": [], "routes": [], "strategies": [], "cooldown": {}}, "fake-admin")
        with patch.object(wc.os, "name", "nt"), \
             patch.object(control, "_configuration", return_value=(PATHS, RECORD["listen"])), \
             patch.object(control, "_locator_hint", return_value=True), \
             patch.object(control, "_active", return_value=RECORD), \
             patch.object(wc.windows_process, "recorded_process_state", return_value="running"), \
             patch.object(control, "_request", side_effect=[
                 wc.WindowsControlError("request_timeout", request_stage="response_headers"), answer]) as request, \
             patch.object(control, "_display_status", return_value=["header"]), \
             patch.object(control, "_verify_configuration_endpoint") as verify, \
             patch.object(wc.time, "sleep"):
            self.assertEqual(control.status(), 0, err.getvalue())
        self.assertEqual(request.call_count, 2)
        verify.assert_called_once()
        self.assertIn("running and verified", out.getvalue())

    def test_public_status_timeout_does_not_report_success_and_shows_stage(self):
        out, err = io.StringIO(), io.StringIO()
        control = wc.WindowsControl(ROOT, config_path=CONFIG, out=out, err=err)
        with patch.object(wc.os, "name", "nt"), \
             patch.object(control, "_configuration", return_value=(PATHS, RECORD["listen"])), \
             patch.object(control, "_locator_hint", return_value=True), \
             patch.object(control, "_active", return_value=RECORD), \
             patch.object(wc.windows_process, "recorded_process_state", return_value="running"), \
             patch.object(control, "_request", side_effect=wc.WindowsControlError(
                 "request_timeout", request_stage="response_headers")) as request, \
             patch.object(wc.time, "sleep"):
            self.assertEqual(control.status(), 1)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("request_stage=response_headers", err.getvalue())
        self.assertIn("state may be unknown", err.getvalue())

    def test_public_reload_timeout_is_not_retried(self):
        out, err = io.StringIO(), io.StringIO()
        control = wc.WindowsControl(ROOT, config_path=CONFIG, out=out, err=err)
        failure = wc.WindowsControlError("request_timeout", request_stage="response_headers")
        with patch.object(wc.os, "name", "nt"), \
             patch.object(control, "_configuration", return_value=(PATHS, RECORD["listen"])), \
             patch.object(control, "_locked", return_value=contextlib.nullcontext()), \
             patch.object(control, "_active", return_value=RECORD), \
             patch.object(wc.windows_process, "recorded_process_state", return_value="running"), \
             patch.object(control, "_request", side_effect=failure) as request:
            self.assertEqual(control._run_lifecycle("reload"), 1)
        request.assert_called_once_with(RECORD, PATHS, "reload")
        self.assertNotIn("succeeded", out.getvalue().lower())
        self.assertIn("request_stage=response_headers", err.getvalue())

    def test_public_error_only_emits_whitelisted_request_stages(self):
        out, err = io.StringIO(), io.StringIO()
        control = wc.WindowsControl(ROOT, config_path=CONFIG, out=out, err=err)
        failure = wc.WindowsControlError("request_timeout", request_stage="secret-user-data")
        with patch.object(wc.os, "name", "nt"), \
             patch.object(control, "_configuration", side_effect=failure):
            self.assertEqual(control.status(), 1)
        self.assertNotIn("secret-user-data", err.getvalue())
        self.assertNotIn("request_stage", err.getvalue())

    def test_status_retry_exhaustion_keeps_last_fixed_stage(self):
        control = wc.WindowsControl(ROOT, config_path=CONFIG)
        with patch.object(control, "_request", side_effect=[
                wc.WindowsControlError("request_timeout", request_stage="connect"),
                wc.WindowsControlError("request_timeout", request_stage="response_body")]) as request, \
             patch.object(wc.time, "sleep"):
            with self.assertRaises(wc.WindowsControlError) as caught:
                control._request_status_with_retry(RECORD, PATHS)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(caught.exception.request_stage, "response_body")


if __name__ == "__main__":
    unittest.main()
