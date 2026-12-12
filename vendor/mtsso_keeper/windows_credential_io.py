"""Windows-only private credential storage, using the standard library.

The caller retains the IDE file lock and owns the credential state machine.
This module only handles same-volume file IO and Windows owner/DACL checks.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import ntpath
import os
import re
import secrets

try:
    import msvcrt
except ImportError:
    msvcrt = None

import windows_credential_acl as acl

_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int32
_HANDLE = ctypes.c_void_p
_INVALID = ctypes.c_void_p(-1).value
_READ_CONTROL_ATTRIBUTES = 0x00020080
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_SHARE_READ_WRITE = 0x00000003  # No share-delete: held names cannot be replaced.
_OPEN_EXISTING = 3
_CREATE_NEW = 1
_OPEN_REPARSE = 0x00200000
_BACKUP_SEMANTICS = 0x02000000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ALREADY_EXISTS = 183


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", _DWORD), ("descriptor", ctypes.c_void_p), ("inherit", _BOOL)]


def _error(message: str) -> OSError:
    # Never include credentials, SIDs, complete paths, or token values.
    return OSError(message)


class _Native:
    def __init__(self):
        if os.name != "nt" or msvcrt is None:
            raise _error("Windows credential storage unavailable")
        try:
            self.k = ctypes.WinDLL("kernel32", use_last_error=True)
            self.a = ctypes.WinDLL("advapi32", use_last_error=True)
            self.acl = acl._NativeBackend()
        except (OSError, AttributeError, acl.ACLVerificationError):
            raise _error("Windows credential security unavailable") from None
        self.k.CreateFileW.argtypes = [ctypes.c_wchar_p, _DWORD, _DWORD, ctypes.c_void_p,
                                       _DWORD, _DWORD, ctypes.c_void_p]
        self.k.CreateFileW.restype = _HANDLE
        self.k.CreateDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(_SecurityAttributes)]
        self.k.CreateDirectoryW.restype = _BOOL
        self.k.CloseHandle.argtypes = [_HANDLE]
        self.k.CloseHandle.restype = _BOOL
        self.k.FlushFileBuffers.argtypes = [_HANDLE]
        self.k.FlushFileBuffers.restype = _BOOL
        self.k.LocalFree.argtypes = [ctypes.c_void_p]
        self.k.LocalFree.restype = ctypes.c_void_p
        self.k.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        self.k.GetDriveTypeW.restype = _DWORD
        self.k.GetVolumeInformationW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, _DWORD,
                                                ctypes.POINTER(_DWORD), ctypes.POINTER(_DWORD),
                                                ctypes.POINTER(_DWORD), ctypes.c_wchar_p, _DWORD]
        self.k.GetVolumeInformationW.restype = _BOOL
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            ctypes.c_wchar_p, _DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = _BOOL

    def volume(self, drive: str) -> int:
        root = drive + "\\"
        serial, maximum, flags = _DWORD(), _DWORD(), _DWORD()
        filesystem = ctypes.create_unicode_buffer(128)
        if (self.k.GetDriveTypeW(root) != 3 or
                not self.k.GetVolumeInformationW(root, None, 0, ctypes.byref(serial),
                                                 ctypes.byref(maximum), ctypes.byref(flags),
                                                 filesystem, len(filesystem)) or
                filesystem.value.upper() != "NTFS" or not flags.value & 0x8):
            raise _error("Windows credential storage requires local NTFS with ACLs")
        return int(serial.value)

    def open(self, path: str, *, directory: bool, access: int = _READ_CONTROL_ATTRIBUTES) -> int:
        flags = _OPEN_REPARSE | (_BACKUP_SEMANTICS if directory else 0)
        raw = self.k.CreateFileW(path, access, _SHARE_READ_WRITE, None, _OPEN_EXISTING, flags, None)
        if not raw or raw == _INVALID:
            if ctypes.get_last_error() in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                raise FileNotFoundError("Windows credential path unavailable")
            raise _error("Windows credential path unavailable")
        return int(raw)

    def close(self, handle: int) -> None:
        if not self.k.CloseHandle(handle):
            raise _error("Windows credential handle release unverified")

    def identity(self, handle: int, kind: str):
        try:
            identity = self.acl._identity(handle)
            acl._validate_identity(identity, kind)
            return identity
        except (OSError, acl.ACLVerificationError):
            raise _error("Windows credential path identity unavailable") from None

    def private(self, handle: int, kind: str, *, write: bool = False):
        requested = acl.FILE_GENERIC_READ | (acl.FILE_GENERIC_WRITE if write else 0)
        try:
            return acl.read_stable_evidence(handle, kind=kind, policy="private",
                                            required_access=requested, backend=self.acl)
        except (OSError, acl.ACLVerificationError):
            raise _error("Windows credential ACL is not private or cannot be verified") from None

    def unchanged(self, proof) -> None:
        try:
            acl.verify_unchanged(proof.handle, proof, backend=self.acl)
        except (OSError, acl.ACLVerificationError):
            raise _error("Windows credential ACL changed or cannot be verified") from None

    def user_sid(self) -> bytes:
        source = duplicate = None
        try:
            source, duplicate, _, _ = self.acl._open_tokens()
            buffer, length = self.acl._token_info(source, 1)
            token = acl._SID_AND_ATTRIBUTES.from_buffer(buffer)
            return acl._sid_from_buffer(buffer, token.sid, length)
        except (OSError, acl.ACLVerificationError, ValueError):
            raise _error("Windows credential user unavailable") from None
        finally:
            failed = False
            for handle in (duplicate, source):
                if handle is not None and handle.value and not self.k.CloseHandle(handle):
                    failed = True
            if failed:
                raise _error("Windows credential token release unverified") from None

    @contextlib.contextmanager
    def descriptor(self, user_sid: bytes, *, directory: bool):
        if not acl._valid_sid(user_sid):
            raise _error("Windows credential user unavailable")
        authority = int.from_bytes(user_sid[2:8], "big")
        parts = [str(int.from_bytes(user_sid[i:i + 4], "little"))
                 for i in range(8, len(user_sid), 4)]
        sid = "S-" + str(user_sid[0]) + "-" + str(authority)
        if parts:
            sid += "-" + "-".join(parts)
        flags = "OICI" if directory else ""
        sddl = "O:" + sid + "D:P(A;" + flags + ";FA;;;" + sid + ")"
        desc = ctypes.c_void_p()
        if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(desc), None) or not desc.value:
            raise _error("Windows credential security descriptor unavailable")
        try:
            yield _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), desc, False)
        finally:
            if self.k.LocalFree(desc):
                raise _error("Windows credential descriptor release unverified")

    def mkdir_private(self, path: str, user_sid: bytes) -> None:
        with self.descriptor(user_sid, directory=True) as security:
            if not self.k.CreateDirectoryW(path, ctypes.byref(security)):
                if ctypes.get_last_error() != _ERROR_ALREADY_EXISTS:
                    raise _error("Windows private credential directory unavailable")

    def create_private(self, path: str, user_sid: bytes) -> int:
        raw = None
        try:
            with self.descriptor(user_sid, directory=False) as security:
                raw = self.k.CreateFileW(path, _GENERIC_READ | _GENERIC_WRITE,
                                         _SHARE_READ_WRITE, ctypes.byref(security),
                                         _CREATE_NEW, _OPEN_REPARSE, None)
                if not raw or raw == _INVALID:
                    raw = None
                    raise _error("Windows private credential file creation failed")
            return int(raw)
        except BaseException:
            if raw is not None:
                self.close(raw)
            raise

    def flush(self, handle: int) -> None:
        if not self.k.FlushFileBuffers(handle):
            raise _error("Windows credential flush unavailable")


def _absolute(path: str) -> str:
    value = ntpath.abspath(os.path.expanduser(os.fspath(path)))
    drive, tail = ntpath.splitdrive(value)
    if (not re.fullmatch(r"[A-Za-z]:", drive) or not tail.startswith("\\")
            or "\x00" in value):
        raise _error("Windows credential path must be on a local drive")
    return ntpath.normpath(value)


@contextlib.contextmanager
def _directory(path: str, *, create: bool = False, write: bool = False, api=None):
    """Hold every path component without delete sharing through the operation."""
    native = _Native() if api is None else api
    target = _absolute(path)
    drive, tail = ntpath.splitdrive(target)
    serial = native.volume(drive)
    profile = _absolute(os.path.expanduser("~"))
    entries = [(drive + "\\", None)]
    partial = drive + "\\"
    for name in (piece for piece in tail.split("\\") if piece):
        partial = ntpath.join(partial, name)
        entries.append((partial, None))
    handles = []
    proof = None
    try:
        for pathname, _ in entries:
            try:
                handle = native.open(pathname, directory=True)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    inside_profile = ntpath.commonpath((profile, pathname)).casefold() == profile.casefold()
                except ValueError:
                    inside_profile = False
                if not inside_profile or ntpath.normcase(pathname) == ntpath.normcase(profile):
                    raise _error("Windows credential directory unavailable") from None
                native.mkdir_private(pathname, native.user_sid())
                # Flush the parent directory entry before any credential can
                # be written into the newly created child.
                parent_path, _, parent_identity = handles[-1]
                parent_flush = native.open(parent_path, directory=True,
                                           access=_GENERIC_READ | _GENERIC_WRITE)
                try:
                    if native.identity(parent_flush, "directory") != parent_identity:
                        raise _error("Windows credential parent changed")
                    native.flush(parent_flush)
                    if native.identity(parent_flush, "directory") != parent_identity:
                        raise _error("Windows credential parent changed")
                finally:
                    native.close(parent_flush)
                handle = native.open(pathname, directory=True)
            try:
                identity = native.identity(handle, "directory")
            except BaseException:
                native.close(handle)
                raise
            handles.append((pathname, handle, identity))
            if identity[0] != serial:
                raise _error("Windows credential volume changed")
        proof = native.private(handles[-1][1], "directory", write=write)
        yield native, handles[-1][1], proof
        native.unchanged(proof)
        for pathname, handle, expected in handles:
            if native.identity(handle, "directory") != expected:
                raise _error("Windows credential directory changed")
            current = native.open(pathname, directory=True)
            try:
                if native.identity(current, "directory") != expected:
                    raise _error("Windows credential path changed")
            finally:
                native.close(current)
    finally:
        failed = False
        for _, handle, _ in reversed(handles):
            try:
                native.close(handle)
            except OSError:
                failed = True
        if failed:
            raise _error("Windows credential directory release unverified")


def ensure_private_directory(path: str) -> None:
    with _directory(path, create=True, write=True):
        pass


def _read_bytes(path: str) -> tuple[bytes, tuple]:
    target = _absolute(path)
    with _directory(ntpath.dirname(target)) as (native, _, _):
        handle = native.open(target, directory=False, access=_GENERIC_READ)
        fd = None
        try:
            proof = native.private(handle, "file")
            identity = native.identity(handle, "file")
            raw = handle
            fd = msvcrt.open_osfhandle(raw, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            handle = None  # The CRT descriptor now owns the native handle.
            with os.fdopen(fd, "rb") as stream:
                fd = None
                data = stream.read()
                native.unchanged(proof)
                if native.identity(raw, "file") != identity:
                    raise _error("Windows credential file changed")
            return data, identity
        finally:
            if fd is not None:
                os.close(fd)
                handle = None
            if handle is not None:
                native.close(handle)


def read_json(path: str):
    data, _ = _read_bytes(path)
    return json.loads(data.decode("utf-8"))


def is_private_file(path: str) -> bool:
    # Do not turn an unknown ACL into a false proof of privacy.
    target = _absolute(path)
    with _directory(ntpath.dirname(target)) as (native, _, _):
        handle = native.open(target, directory=False)
        try:
            proof = native.private(handle, "file")
            native.unchanged(proof)
        finally:
            native.close(handle)
    return True


def verify_lock(handle, path: str) -> None:
    """Prove the held lock is the private, non-reparse file at this path."""
    target = _absolute(path)
    with _directory(ntpath.dirname(target), write=True) as (native, _, _):
        path_handle = native.open(target, directory=False)
        try:
            proof = native.private(path_handle, "file", write=True)
            actual = native.identity(path_handle, "file")
            held = msvcrt.get_osfhandle(handle.fileno())
            if native.identity(held, "file") != actual:
                raise _error("Windows credential lock identity changed")
            native.unchanged(proof)
        finally:
            native.close(path_handle)


def sync_dir(path: str) -> None:
    parent = ntpath.dirname(_absolute(path))
    with _directory(parent, write=True) as (native, _, _):
        handle = native.open(parent, directory=True, access=_GENERIC_READ | _GENERIC_WRITE)
        try:
            proof = native.private(handle, "directory", write=True)
            native.flush(handle)
            native.unchanged(proof)
        finally:
            native.close(handle)


def sync_file(path: str) -> None:
    target = _absolute(path)
    with _directory(ntpath.dirname(target), write=True) as (native, _, _):
        handle = native.open(target, directory=False, access=_GENERIC_READ | _GENERIC_WRITE)
        try:
            proof = native.private(handle, "file", write=True)
            native.flush(handle)
            native.unchanged(proof)
        finally:
            native.close(handle)
    sync_dir(target)


def _new_file(native: _Native, path: str, data: bytes, user: bytes) -> tuple:
    handle = native.create_private(path, user)
    fd = None
    try:
        proof = native.private(handle, "file", write=True)
        identity = native.identity(handle, "file")
        raw = handle
        fd = msvcrt.open_osfhandle(raw, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        handle = None  # The CRT descriptor now owns the native handle.
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            native.unchanged(proof)
            if native.identity(raw, "file") != identity:
                raise _error("Windows credential file changed")
        return identity
    finally:
        if fd is not None:
            os.close(fd)
            handle = None
        if handle is not None:
            native.close(handle)


def atomic_json(path: str, obj, expected_current, read_current, conflict_error) -> None:
    target = _absolute(path)
    parent = ntpath.dirname(target)
    data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    with _directory(parent, create=True, write=True) as (native, _, directory_proof):
        # Test the directory durability operation before exposing any new data.
        sync_dir(target)
        tmp = target + ".tmp." + secrets.token_hex(16)
        identity = _new_file(native, tmp, data, directory_proof.observation.user)
        try:
            if expected_current is not None and not expected_current(read_current(path)):
                raise conflict_error("凭据已变化")
            if os.path.lexists(target):
                is_private_file(target)
            native.unchanged(directory_proof)
            os.replace(tmp, target)
            result, after_identity = _read_bytes(target)
            if result != data or after_identity != identity:
                raise _error("Windows credential post-write verification failed")
            sync_dir(target)
        except BaseException:
            # Only remove our still-verifiable temporary file. A committed
            # target is never removed or rolled back on an uncertain outcome.
            if os.path.lexists(tmp):
                try:
                    _, current_identity = _read_bytes(tmp)
                    if current_identity == identity:
                        os.unlink(tmp)
                        sync_dir(tmp)
                except (OSError, ValueError):
                    pass  # A private temporary file may remain for inspection.
            raise


def backup(path: str, backup_dir: str) -> str:
    target = _absolute(path)
    data, _ = _read_bytes(target)
    directory = _absolute(backup_dir)
    with _directory(directory, create=True, write=True) as (native, _, directory_proof):
        sync_dir(ntpath.join(directory, "probe"))
        name = ntpath.basename(target) + ".bak." + secrets.token_hex(16)
        destination = ntpath.join(directory, name)
        identity = _new_file(native, destination, data, directory_proof.observation.user)
        result, after_identity = _read_bytes(destination)
        if result != data or after_identity != identity:
            raise _error("Windows credential backup verification failed")
        sync_dir(destination)
        return destination
