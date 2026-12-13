"""Bounded, value-free startup diagnostics; never an ownership proof."""
from __future__ import annotations

import errno
import json
import re
import threading

# Only literal internal codes may cross the untrusted child stderr boundary.
STARTUP_CODES = frozenset({
    'config_path_unknown', 'config_path_conflict', 'config_state_conflict', 'config_unverified',
    'runtime_drift', 'runtime_paths_changed', 'startup_config_changed', 'preflight_changed',
    'previous_process_alive', 'previous_process_unknown', 'listen_changed',
    'ledger_changed', 'ledger_unverified', 'ledger_staging_unknown',
    'records_changed', 'records_inconsistent', 'locks_unverified', 'lock_conflict',
    'lock_release_unknown', 'release_unknown', 'protection_unavailable', 'protection_changed',
    'filesystem_unverified', 'windows_launch_unverified', 'windows_listener_exclusivity_unavailable',
    'windows_security_unverified', 'windows_state_directory_unverified',
    'windows_private_creation_unavailable', 'windows_log_create_unverified',
    'windows_directory_created_unverified', 'windows_private_directory_unverified',
    'windows_log_created_unverified', 'windows_boundary_unknown', 'windows_evidence_unavailable',
    'windows_creation_unknown', 'windows_creation_release_unknown', 'target_create_unknown',
    'startup_diagnostics_unavailable', 'record_cleanup_failed', 'unexpected_error',
    'parent_missing', 'same_identity', 'nested_targets', 'state_conflict', 'invalid_root',
    'unknown_root', 'unknown_path', 'invalid_path', 'invalid_paths', 'invalid_type',
    'legacy_state_unknown', 'record_invalid', 'record_unavailable', 'record_changed',
    'record_postcheck_failed', 'record_precommit_failed', 'record_commit_unknown', 'record_busy',
    'record_temp_changed', 'record_temp_conflict', 'record_temp_unavailable',
    'record_directory_changed', 'record_volume_changed', 'record_backup_failed',
    'initialization_required', 'initialization_unconfirmed', 'initialization_unverified',
    'initialization_cleanup_failed', 'installation_changed', 'installation_identity_unverified',
    'invalid_start_nonce', 'volume_identity_unavailable', 'process_still_active',
    'process_unverified', 'old_listener_unverified', 'lock_identity_changed',
    'lock_identity_missing', 'lock_ownership_unverified', 'identity_evidence_changed',
    'access_unverified', 'boundary_unverified', 'identity_changed', 'identity_unknown',
    'lock_open_failed', 'lock_unavailable', 'lock_missing', 'lock_order', 'unlock_failed',
    'preflight_failed', 'invalid_local_appdata', 'invalid_object', 'invalid_value',
    'multiple_missing', 'unreadable_file', 'unsupported_path', 'unsupported_platform',
    'already_initialized', 'atomic_target_symlink', 'dangling_link', 'fixed_hardlink',
    'fixed_link', 'listen_unverified', 'record_name_invalid', 'fork_safety_unavailable',
    'invalid_lock_role', 'lock_closed', 'platform_unverified', 'preflight_required',
    'state_missing', 'invalid_defaults',
    'ListenConfigError', 'RuntimePathsError', 'config_validation_error',
    'config_parse_error', 'config_read_error', 'config_unstable', 'file_identity_unavailable',
    'OSError', 'PermissionError',
    'FileNotFoundError', 'FileExistsError', 'BlockingIOError', 'ConnectionError',
})

_FIELDS = frozenset({'config', 'listen', 'listen.host', 'listen.port', 'allow_hosts', 'MODEL_PROXY_PORT'})
_OS_ERRORS = frozenset({'address_in_use', 'permission_denied', 'disk_full', 'file_missing'})
_CONFIG_FIELDS = re.compile(r'invalid field: top\.cooldown_rules\[[0-9]{1,8}\]\.cooldown_seconds')
_RECORD_DETAIL = re.compile(
    r'record stage=(?:precommit|api_failed|reported_success|unknown) '
    r'winerror=(unknown|[0-9]{1,10}) '
    r'target=(?:original|replacement|original_changed|replacement_changed|missing|other|unknown) '
    r'source=(?:original|replacement|original_changed|replacement_changed|missing|other|unknown) '
    r'old_other_name=(?:unknown|not_assumed) '
    r'temp_created=(?:True|False|unknown) temp_data=(?:True|False|unknown)')


def safe_listen_detail(exc):
    """Use parser-assigned metadata, not exception text or configuration values."""
    from core.listen_config import ListenConfigError
    if not isinstance(exc, ListenConfigError):
        return None
    field = getattr(exc, 'field', None)
    if type(field) is str and field in _FIELDS:
        return 'invalid field: ' + field
    cause = getattr(exc, '__cause__', None)
    if isinstance(cause, json.JSONDecodeError):
        if 1 <= cause.lineno <= 99999999 and 1 <= cause.colno <= 99999999:
            return f'config JSON syntax: line {cause.lineno}, column {cause.colno}'
    return None


def json_error_detail(exc, *, scope='config'):
    if (scope in ('config', 'runtime paths') and isinstance(exc, json.JSONDecodeError)
            and 1 <= exc.lineno <= 99999999 and 1 <= exc.colno <= 99999999):
        return f'{scope} JSON syntax: line {exc.lineno}, column {exc.colno}'
    return None


def safe_detail(detail):
    if type(detail) is not str:
        return None
    if detail.startswith('invalid field: ') and (detail[15:] in _FIELDS or _CONFIG_FIELDS.fullmatch(detail)):
        return detail
    if re.fullmatch(r'(?:config|runtime paths) JSON syntax: line [1-9][0-9]{0,7}, column [1-9][0-9]{0,7}', detail):
        return detail
    if detail.startswith('OS error: ') and detail[10:] in _OS_ERRORS:
        return detail
    match = _RECORD_DETAIL.fullmatch(detail)
    if match and (match.group(1) == 'unknown' or int(match.group(1)) <= 0xFFFFFFFF):
        return detail
    return None


def os_error_detail(exc):
    # Fixed categories only; do not expose strerror, filenames, or arbitrary codes.
    number = getattr(exc, 'errno', None)
    winerror = getattr(exc, 'winerror', None)
    if number == errno.EADDRINUSE or winerror == 10048:
        return 'OS error: address_in_use'
    if number in (errno.EACCES, errno.EPERM) or winerror == 5:
        return 'OS error: permission_denied'
    if number == errno.ENOSPC or winerror == 112:
        return 'OS error: disk_full'
    if number == errno.ENOENT or winerror in (2, 3):
        return 'OS error: file_missing'
    return None


class _StartupCapture(tuple):
    """Three-item legacy view plus bounded, separately tracked READY hint."""
    def __new__(cls, data, guard, done):
        obj = super().__new__(cls, (data, guard, done))
        obj.ready = False
        obj.eof = False
        return obj


def capture_stderr(stream):
    """Drain a child-owned pipe continuously while retaining at most 8 KiB."""
    if stream is None or not callable(getattr(stream, 'read', None)):
        return None
    data, guard, done = bytearray(), threading.Lock(), threading.Event()
    capture = _StartupCapture(data, guard, done)
    def drain():
        pending = bytearray()
        oversized = False
        try:
            read = getattr(stream, 'read1', None) or stream.read
            while True:
                chunk = read(4096)
                if not isinstance(chunk, bytes):
                    break
                if not chunk:
                    capture.eof = True
                    break
                with guard:
                    data.extend(chunk[:max(0, 8192 - len(data))])
                # Track only complete short lines. This remains bounded even
                # if a child writes megabytes before its READY marker.
                for byte in chunk:
                    if byte == 10:
                        if not oversized and bytes(pending).rstrip(b'\r') == b'model_proxy: startup ready':
                            capture.ready = True
                        pending.clear()
                        oversized = False
                    elif not oversized:
                        if len(pending) < 128:
                            pending.append(byte)
                        else:
                            pending.clear()
                            oversized = True
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
            done.set()
    threading.Thread(target=drain, daemon=True, name='model-proxy-startup-stderr').start()
    return capture


def startup_ready(capture):
    """A closed child pipe carrying the exact fixed READY hint, not proof."""
    if capture is None:
        return False
    data, guard, done = capture
    if not done.is_set():
        return False
    if isinstance(capture, _StartupCapture):
        return capture.eof and capture.ready
    with guard:
        complete = bytes(data).split(b"\n")[:-1]
    return any(line.rstrip(b"\r") == b"model_proxy: startup ready" for line in complete)


def parse_stderr(capture):
    """Only parse fixed, complete lines from a child; never forward raw stderr."""
    if capture is None:
        return None, None
    data, guard, done = capture
    done.wait(0.5)
    with guard:
        text = bytes(data).decode('utf-8', 'replace')
    # Partial final lines (including an 8 KiB truncation) are not frames.
    complete = text[:text.rfind('\n') + 1]
    match = re.search(r'(?m)^model_proxy: startup failed \(([A-Za-z0-9_]+)\)(?::[^\r\n]*)?\r?$', complete)
    if not match or match.group(1) not in STARTUP_CODES:
        return None, None
    code = match.group(1)
    # Details use a separate complete frame and are deliberately narrower than
    # the legacy error message. A malformed or unknown frame is ignored.
    detail = None
    for item in re.finditer(r'(?m)^model_proxy: startup detail \(([^\r\n()]*)\)\r?$', complete):
        detail = safe_detail(item.group(1))
        if detail is not None:
            break
    return code, detail
