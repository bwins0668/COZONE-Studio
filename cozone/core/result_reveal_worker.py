"""Explicit Explorer selection in a disposable helper; its parent owns cancellation/deadline.

Only an explicit reveal performs metadata/COM work. There is no file-default-verb fallback.
Shell/UNC/reparse operations may access the OS network filesystem or activate installed COM
components. The Python audit hook below does not sandbox those OS operations. Cancellation
cannot recall an Explorer request already submitted to the operating system.
"""
from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).parents[2]))

from cozone.core.result_probe import ResultProbeRequest  # noqa: E402
from cozone.core.result_probe_worker import inspect  # noqa: E402
from cozone.core.result_reveal import MAX_PATH_BYTES, MAX_WIRE_BYTES, RevealRequest, RevealResponse  # noqa: E402
from cozone.core.task_results import absolute_result_path  # noqa: E402

SFGAO_FOLDER = 0x20000000
SFGAO_FILESYSTEM = 0x40000000
SFGAO_STREAM = 0x00400000
RPC_E_CHANGED_MODE = 0x80010106
_MACOS_OPEN_BIN = '/usr/bin/open'


def _failed(value):
    return bool(int(value) & 0x80000000)


class _WindowsShellAPI:
    """System DLL bindings; construction alone performs no COM or Explorer operation."""
    def __init__(self):
        import ctypes

        self._ctypes = ctypes
        # Fixed DLL names with System32-only search: never search the current/download directory.
        self._ole = ctypes.WinDLL('ole32.dll', winmode=0x00000800)
        self._shell = ctypes.WinDLL('shell32.dll', winmode=0x00000800)
        pointer, uint32, hresult = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        self._ole.CoInitializeEx.argtypes = [pointer, uint32]
        self._ole.CoInitializeEx.restype = hresult
        self._ole.CoUninitialize.argtypes = []
        self._ole.CoUninitialize.restype = None
        self._ole.CoTaskMemFree.argtypes = [pointer]
        self._ole.CoTaskMemFree.restype = None
        self._shell.SHParseDisplayName.argtypes = [ctypes.c_wchar_p, pointer, ctypes.POINTER(pointer),
                                                   uint32, ctypes.POINTER(uint32)]
        self._shell.SHParseDisplayName.restype = hresult
        self._shell.SHOpenFolderAndSelectItems.argtypes = [pointer, uint32, ctypes.POINTER(pointer), uint32]
        self._shell.SHOpenFolderAndSelectItems.restype = hresult

    def initialize(self):
        return self._ole.CoInitializeEx(None, 0x2 | 0x4)  # STA | DISABLE_OLE1DDE

    def parse(self, path):
        pidl, attributes = self._ctypes.c_void_p(), self._ctypes.c_uint32()
        code = self._shell.SHParseDisplayName(path, None, self._ctypes.byref(pidl),
            SFGAO_FOLDER | SFGAO_FILESYSTEM | SFGAO_STREAM, self._ctypes.byref(attributes))
        return code, pidl.value, attributes.value

    def select(self, pidl):
        # cidl=0 opens the parent and selects this original item, including a folder item.
        return self._shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0)

    def free(self, pidl):
        self._ole.CoTaskMemFree(pidl)

    def uninitialize(self):
        self._ole.CoUninitialize()


def native_api_check(*, platform=None, api_factory=None) -> dict:
    """Check packaged ctypes/System32 exports without initialization, paths or Explorer actions."""
    import struct

    result = {'ok': False, 'scope': 'bindings_only', 'pointer_bits': struct.calcsize('P') * 8,
              'hresult_bits': 32, 'action_requested': False}
    if (os.name if platform is None else platform) != 'nt':
        return {**result, 'reason': 'unsupported_platform'}
    try:
        import ctypes

        result['hresult_bits'] = ctypes.sizeof(ctypes.c_int32) * 8
        (api_factory or _WindowsShellAPI)()  # Bind exports only; never call initialize/parse/select.
    except Exception:
        return {**result, 'reason': 'native_bindings_failed'}
    return {**result, 'ok': True}


def _select(request, api):
    initialized, pidl = False, None
    try:
        code = api.initialize()
        if code not in (0, 1):  # Both S_OK and S_FALSE own one matching uninitialize.
            reason = 'com_mode_changed' if int(code) & 0xffffffff == RPC_E_CHANGED_MODE else 'com_initialize_failed'
            return RevealResponse.failure(request, 'error', reason)
        initialized = True
        code, pidl, attributes = api.parse(request.path)
        if _failed(code) or not pidl:
            return RevealResponse.failure(request, 'unreadable', 'shell_parse_failed')
        if not attributes & SFGAO_FILESYSTEM:
            return RevealResponse.failure(request, 'unsupported', 'not_filesystem')
        shell_folder = bool(attributes & SFGAO_FOLDER)
        # ZIPs may be both regular files and Shell folders; selecting them is still safe.
        if (request.kind == 'folder' and not shell_folder
                or request.kind == 'file' and shell_folder and not attributes & SFGAO_STREAM):
            return RevealResponse.failure(request, 'kind_changed', 'shell_kind_changed')
        if _failed(api.select(pidl)):
            return RevealResponse.failure(request, 'error', 'shell_request_failed')
        return RevealResponse.failure(request, 'requested', 'explorer_request_submitted')
    finally:
        try:
            if pidl:
                api.free(pidl)
        finally:
            if initialized:
                api.uninitialize()


def _effective_platform(platform=None) -> str:
    if platform is not None:
        if platform in ('nt', 'win32'):
            return 'nt'
        if platform == 'darwin':
            return 'darwin'
        return str(platform)
    if sys.platform == 'darwin':
        return 'darwin'
    if os.name == 'nt':
        return 'nt'
    return sys.platform


def _darwin_valid_path(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_BYTES:
        return False
    if any(ord(c) < 32 for c in value) or value.startswith('-'):
        return False
    try:
        if len(value.encode('utf-8')) > MAX_PATH_BYTES:
            return False
    except UnicodeError:
        return False
    spelling = value.replace('/', '\\')
    if spelling.startswith(('\\\\?\\', '\\\\.\\', '\\??\\', '\\\\')):
        return False
    if value.startswith('/'):
        return True
    return absolute_result_path(value)


def _darwin_reveal(request: RevealRequest, *, stat_path=None) -> RevealResponse:
    if not _darwin_valid_path(request.path):
        return RevealResponse.failure(request, 'unsupported', 'unsupported_path')
    stat_fn = stat_path or os.stat
    try:
        metadata = stat_fn(request.path)
    except FileNotFoundError:
        return RevealResponse.failure(request, 'missing', 'not_found')
    except PermissionError:
        return RevealResponse.failure(request, 'unreadable', 'permission_denied')
    except OSError:
        return RevealResponse.failure(request, 'unreadable', 'os_error')
    except Exception:
        return RevealResponse.failure(request, 'error', 'probe_failed')
    try:
        actual = ('file' if stat.S_ISREG(metadata.st_mode)
                  else 'folder' if stat.S_ISDIR(metadata.st_mode) else 'other')
    except Exception:
        return RevealResponse.failure(request, 'error', 'invalid_metadata')
    if actual != request.kind:
        return RevealResponse.failure(request, 'kind_changed', 'path_metadata')
    target = str(request.path)
    cmd = [_MACOS_OPEN_BIN, '-R', target] if request.kind == 'file' else [_MACOS_OPEN_BIN, target]
    try:
        completed = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            check=False,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return RevealResponse.failure(request, 'timeout', 'open_timeout')
    except FileNotFoundError:
        return RevealResponse.failure(request, 'unsupported', 'open_unavailable')
    except PermissionError:
        return RevealResponse.failure(request, 'unreadable', 'permission_denied')
    except Exception:
        return RevealResponse.failure(request, 'error', 'shell_operation_failed')
    rc = int(completed.returncode)
    if rc == 0:
        return RevealResponse.failure(request, 'requested', 'finder_request_submitted')
    if rc in (13, 126):
        return RevealResponse.failure(request, 'unreadable', 'permission_denied')
    if rc == 127:
        return RevealResponse.failure(request, 'unsupported', 'open_unavailable')
    return RevealResponse.failure(request, 'error', 'finder_request_failed')


def reveal(request: RevealRequest, *, stat_path=None, api_factory=None, platform=None) -> RevealResponse:
    if not request.reveal:
        return RevealResponse.failure(request, 'unchecked', 'not_requested')
    plat = _effective_platform(platform)
    if plat == 'darwin':
        return _darwin_reveal(request, stat_path=stat_path)
    if plat != 'nt':
        return RevealResponse.failure(request, 'unsupported', 'unsupported_platform')
    if not absolute_result_path(request.path):
        return RevealResponse.failure(request, 'unsupported', 'unsupported_path')
    observed = inspect(ResultProbeRequest(request.request_id, request.generation, request.path, request.kind, True),
                       stat_path=stat_path)
    if observed.state != 'present':
        return RevealResponse.failure(request, observed.state, observed.reason)
    try:
        return _select(request, (api_factory or _WindowsShellAPI)())
    except Exception:
        return RevealResponse.failure(request, 'error', 'shell_operation_failed')


def _allowed_darwin_open_audit(event: str, args) -> bool:
    if sys.platform != 'darwin' or not isinstance(args, tuple) or len(args) < 2:
        return False
    exe, argv = args[0], args[1]
    exe_s = exe.decode('utf-8', 'surrogateescape') if isinstance(exe, bytes) else exe
    if exe_s != _MACOS_OPEN_BIN or not isinstance(argv, (list, tuple)) or len(argv) not in (2, 3):
        return False
    arg0 = argv[0].decode('utf-8', 'surrogateescape') if isinstance(argv[0], bytes) else argv[0]
    return arg0 == _MACOS_OPEN_BIN


def main(argv=None):
    def audit(event, args):
        if event.startswith('socket.') or event in {'os.system', 'os.startfile', 'os.startfile/2'}:
            raise RuntimeError('reveal helper cannot use Python application/network launchers')
        if event in {'subprocess.Popen', 'os.posix_spawn'} and not _allowed_darwin_open_audit(event, args):
            raise RuntimeError('reveal helper cannot use Python application/network launchers')
    sys.addaudithook(audit)
    try:
        if (sys.argv[1:] if argv is None else argv):
            return 2
        stdin = getattr(sys.stdin, 'buffer', sys.stdin)
        request = RevealRequest.from_bytes(stdin.read(MAX_WIRE_BYTES + 1))
        response = reveal(request)
        sys.stdout.buffer.write(response.to_bytes())
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
