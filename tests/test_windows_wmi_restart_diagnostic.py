"""Opt-in native Windows WMI timing probe; never prints command lines.

Run this module directly with ``python -m unittest -v
 tests.test_windows_wmi_restart_diagnostic`` to see timings on success. The
per-file unit suite intentionally summarizes successful output.
"""
import ntpath
import os
import subprocess
import time
import unittest


@unittest.skipUnless(
    os.name == "nt" and os.environ.get("MODEL_PROXY_RUN_NATIVE_LIFECYCLE") == "1",
    "requires opted-in native Windows lifecycle environment with working WMI",
)
class WindowsWmiDiagnostic(unittest.TestCase):
    def test_direct_helper_and_product_observer(self):
        from core.cli import windows_command_line as cmd

        start = time.monotonic()
        try:
            directory = cmd._system_directory()
        except (cmd.CommandLineObservationError, OSError):
            state = ("system_directory", "unavailable", round(time.monotonic() - start, 2))
            print("WMI diagnostic (elapsed seconds):", [state], flush=True)
            self.fail(repr([state]))
        psdir = ntpath.join(directory, "WindowsPowerShell", "v1.0")
        executable = ntpath.join(psdir, "powershell.exe")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        pid = os.getpid()
        states = []

        def run(args, timeout, **kwargs):
            return subprocess.run(
                [executable, "-NoLogo", "-NoProfile", "-NonInteractive", *args],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=timeout, creationflags=flags, **kwargs,
            )

        start = time.monotonic()
        try:
            service = run(["-Command", "(Get-Service -Name Winmgmt).Status.ToString()"], 15)
            status = service.stdout.decode("ascii", "replace").strip()
            if service.returncode != 0 or status not in ("Running", "Stopped", "StartPending"):
                status = "unknown"
        except subprocess.TimeoutExpired:
            status = "timeout"
        except OSError:
            status = "helper_unavailable"
        states.append(("service", status, round(time.monotonic() - start, 2)))

        minimal_env = {"SystemRoot": ntpath.dirname(directory),
                       "PSModulePath": ntpath.join(psdir, "Modules")}
        helper_args = ["-EncodedCommand", cmd._ENCODED_SCRIPT]
        direct = "unknown"
        for name, env in (("minimal_env", minimal_env), ("inherited_env", None)):
            start = time.monotonic()
            try:
                result = run(helper_args, 20, input=f"{pid}\n".encode("ascii"), env=env)
                if result.returncode != 0:
                    outcome = f"invalid_rc_{result.returncode}"
                else:
                    try:
                        outcome = "ok" if cmd.parse_observation(result.stdout, pid) else "invalid"
                    except cmd.CommandLineObservationError:
                        outcome = "invalid"
            except subprocess.TimeoutExpired:
                outcome = "timeout"
            except OSError:
                outcome = "helper_unavailable"
            states.append((name, outcome, round(time.monotonic() - start, 2)))
            if name == "minimal_env":
                direct = outcome

        start = time.monotonic()
        try:
            # Query only this test process and return a fixed marker, not its arguments.
            query = ("$x=Get-CimInstance -Namespace 'root/cimv2' -ClassName Win32_Process "
                     f"-Filter 'ProcessId = {pid}' -OperationTimeoutSec 2; "
                     "if ($null -ne $x) { 'OK' } else { exit 2 }")
            simple = run(["-Command", query], 20)
            outcome = "ok" if simple.returncode == 0 and simple.stdout.strip() == b"OK" else "invalid"
        except subprocess.TimeoutExpired:
            outcome = "timeout"
        except OSError:
            outcome = "helper_unavailable"
        states.append(("simple_cim", outcome, round(time.monotonic() - start, 2)))

        start = time.monotonic()
        try:
            observed = "ok" if cmd.PowerShellWmiReader(timeout=5).read_command_line(pid) else "empty"
        except cmd.CommandLineObservationError as exc:
            observed = exc.code
        states.append(("product", observed, round(time.monotonic() - start, 2)))
        print("WMI diagnostic (elapsed seconds):", states, flush=True)
        self.assertEqual((direct, observed), ("ok", "ok"), repr(states))
