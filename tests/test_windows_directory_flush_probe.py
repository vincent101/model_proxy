"""Temporary capability probe: synthetic directory only, no credentials."""
import ctypes
import os
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt", "Windows filesystem probe")
class WindowsDirectoryFlushProbe(unittest.TestCase):
    def test_directory_flush_capability(self):
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        kernel.FlushFileBuffers.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        with tempfile.TemporaryDirectory(prefix="mp-fake-win-fs-") as directory:
            handle = kernel.CreateFileW(directory, 0xC0000000, 7, None, 3, 0x02000000, None)
            if not handle or handle == ctypes.c_void_p(-1).value:
                self.skipTest("directory write handle unavailable")
            try:
                if not kernel.FlushFileBuffers(handle):
                    self.skipTest("directory flush unavailable")
            finally:
                kernel.CloseHandle(handle)


if __name__ == "__main__":
    unittest.main()
