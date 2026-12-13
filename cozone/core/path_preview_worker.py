"""One bounded stdlib-only path request; source -I and frozen early-helper entry.

No user path is opened. QueryDosDevice identifies a local disk device, then capacity
is queried on that pinned GLOBALROOT device root, avoiding drive-remapping races.
No fallback to drive paths, UNC, descendants or a write-permission test exists.
"""
from __future__ import annotations

import inspect as _py_inspect
import os
from pathlib import Path
import subprocess
import sys
import time

_WIN32_CREATE_NO_WINDOW = 0x08000000


def _win32_creationflags(existing_flags: int = 0) -> int:
    """Bitwise-merge CREATE_NO_WINDOW into *existing_flags* on win32 without overwriting existing flags."""
    flags = int(existing_flags or 0)
    if sys.platform == "win32":
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW))
    return flags


def _accepts_creationflags(fn) -> bool:
    try:
        sig = _py_inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == _py_inspect.Parameter.VAR_KEYWORD or param.name == "creationflags":
            return True
    return False


def _subprocess_nowindow_kwargs(kwargs: dict | None = None, *, existing_flags: int = 0, target_fn=None) -> dict:
    """Return subprocess kwargs with CREATE_NO_WINDOW merged on win32 while remaining compatible with narrow mocks."""
    out = dict(kwargs or {})
    merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
    if sys.platform == "win32":
        merged = _win32_creationflags(merged)
        if target_fn is None or _accepts_creationflags(target_fn):
            out["creationflags"] = merged
    elif merged and (target_fn is None or _accepts_creationflags(target_fn)):
        out["creationflags"] = merged
    return out


def _run_no_window(cmd, *args, **kwargs):
    fn = subprocess.run
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _popen_no_window(cmd, *args, **kwargs):
    fn = subprocess.Popen
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _check_output_no_window(cmd, *args, **kwargs):
    fn = subprocess.check_output
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def helper_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--path-preview-helper"]
    return [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())]


def spawn_helper_process(**kwargs) -> subprocess.Popen:
    """Spawn this isolated path preview worker process without console window flicker on Windows."""
    kw = dict(kwargs)
    kw.setdefault("stdin", subprocess.PIPE)
    kw.setdefault("stdout", subprocess.PIPE)
    kw.setdefault("stderr", subprocess.DEVNULL)
    return _popen_no_window(helper_command(), **kw)


def run_helper_process(payload: bytes, **kwargs) -> subprocess.CompletedProcess:
    """Run this isolated path preview worker synchronously without console window flicker on Windows."""
    kw = dict(kwargs)
    kw.setdefault("capture_output", True)
    kw.setdefault("timeout", 5)
    kw.setdefault("check", False)
    return _run_no_window(helper_command(), input=payload, **kw)

if not __package__:
    sys.path.insert(0, str(Path(__file__).parents[2]))

from cozone.core.path_preview import (  # noqa: E402
    MAX_WIRE_BYTES, ProbeRequest, ProbeResult, classify_probe_target,
)


class WindowsVolumeBackend:
    def mapping(self, root: str) -> str:
        if os.name != "nt":
            return ""
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel.QueryDosDeviceW
        query.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
        query.restype = ctypes.c_uint32
        target = ctypes.create_unicode_buffer(4096)
        return target.value if query(root[:2], target, len(target)) else ""

    def space(self, device: str) -> tuple[int, int] | None:
        if os.name != "nt":
            return None
        import ctypes
        # A raw user drive letter is NOT used after the mapping check.
        pinned = "\\\\?\\GLOBALROOT" + device + "\\"
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel.GetDiskFreeSpaceExW
        query.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint64),
                          ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))
        query.restype = ctypes.c_int
        free, total, all_free = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        if query(pinned, ctypes.byref(free), ctypes.byref(total), ctypes.byref(all_free)):
            return free.value, total.value
        return None


def inspect(request: ProbeRequest, backend=None) -> ProbeResult:
    description = request.description()
    def result(**kwargs):
        return ProbeResult(request.request_id, request.generation, description, **kwargs)
    if not request.inspect_root:
        return result()
    if description.kind not in {"drive_root", "drive_path"}:
        return result(reason=description.kind)
    backend = backend or WindowsVolumeBackend()
    try:
        device = backend.mapping(description.root)
        plan = classify_probe_target(request.path, {description.root[:2]: device})
        if plan.allowed_scope == "none":
            return result(reason=plan.reason)
        space = backend.space(device)
        if space is None:
            return result(reason="volume_metadata_unavailable")
        free, total = space
        if isinstance(free, bool) or isinstance(total, bool) or not isinstance(free, int) or not isinstance(total, int) \
                or not 0 <= free <= total:
            return result(reason="invalid_volume_metadata")
        return result(state="volume_metadata", scope="local_volume_root", checked_at=time.time(),
                      free_bytes=free, total_bytes=total, reason="directory_unchecked",
                      limitation="仅已确认本地卷根的空间；子目录可能转向其它位置，目录及写入权限尚未检查")
    except Exception:
        return result(reason="volume_metadata_unavailable")


def main() -> int:
    # No transport/process escape is required by this helper, including failure paths.
    def audit(event, args):
        if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.posix_spawn"}:
            raise RuntimeError("path helper cannot access network or start descendants")
    sys.addaudithook(audit)
    try:
        stdin = getattr(sys.stdin, "buffer", sys.stdin)  # windowed _ensure_stdio reopens fd 0 as binary already
        data = stdin.read(MAX_WIRE_BYTES + 1)
        request = ProbeRequest.from_bytes(data)
        response = inspect(request)
        sys.stdout.buffer.write(response.to_bytes())
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
