"""Native Windows read-only WMI timing probe; never prints command lines."""
import ntpath
import os
import subprocess
import time
import unittest


@unittest.skipUnless(os.name == "nt", "native Windows only")
class WindowsWmiDiagnostic(unittest.TestCase):
    def test_direct_helper_and_product_observer(self):
        from core.cli import windows_command_line as cmd
        directory = cmd._system_directory()
        psdir = ntpath.join(directory, "WindowsPowerShell", "v1.0")
        executable = ntpath.join(psdir, "powershell.exe")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        states = []
        try:
            status = subprocess.run([executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                                     "(Get-Service -Name Winmgmt).Status.ToString()"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=15, creationflags=flags)
            val = status.stdout.decode("ascii", "replace").strip()
            states.append(("service", val if val in ("Running", "Stopped", "StartPending") else "unknown"))
        except subprocess.TimeoutExpired:
            states.append(("service", "timeout"))
        args = [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", cmd._ENCODED_SCRIPT]
        env = {"SystemRoot": ntpath.dirname(directory), "PSModulePath": ntpath.join(psdir, "Modules")}
        start = time.monotonic()
        try:
            result = subprocess.run(args, input=(str(os.getpid()) + "\n").encode(),
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                    timeout=20, creationflags=flags)
            try:
                parsed = cmd.parse_observation(result.stdout, os.getpid())
                direct = "ok" if result.returncode == 0 and parsed else "invalid"
            except cmd.CommandLineObservationError:
                direct = "invalid_rc_" + str(result.returncode)
        except subprocess.TimeoutExpired:
            direct = "timeout"
        states.append(("minimal_env", direct, round(time.monotonic()-start, 2)))
        start = time.monotonic()
        try:
            full = subprocess.run(args, input=(str(os.getpid()) + "\n").encode(),
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=20, creationflags=flags)
            try:
                parsed = cmd.parse_observation(full.stdout, os.getpid())
                inherited = "ok" if full.returncode == 0 and parsed else "invalid"
            except cmd.CommandLineObservationError:
                inherited = "invalid_rc_" + str(full.returncode)
        except subprocess.TimeoutExpired:
            inherited = "timeout"
        states.append(("inherited_env", inherited, round(time.monotonic()-start, 2)))
        start = time.monotonic()
        try:
            query = ("$x=Get-CimInstance -Namespace 'root/cimv2' -ClassName Win32_Process "
                     "-Filter 'ProcessId = " + str(os.getpid()) + "' -OperationTimeoutSec 2; "
                     "if ($null -ne $x) { 'OK' } else { exit 2 }")
            simple = subprocess.run([executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", query],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=20, creationflags=flags)
            simple_result = "ok" if simple.returncode == 0 and simple.stdout.strip() == b"OK" else "invalid"
        except subprocess.TimeoutExpired:
            simple_result = "timeout"
        states.append(("simple_cim", simple_result, round(time.monotonic()-start, 2)))
        start = time.monotonic()
        try:
            value = cmd.PowerShellWmiReader(timeout=5).read_command_line(os.getpid())
            observed = "ok" if value else "empty"
        except cmd.CommandLineObservationError as exc:
            observed = exc.code
        states.append(("product", observed, round(time.monotonic()-start, 2)))
        self.assertEqual((direct, observed), ("ok", "ok"), repr(states))
