"""One bounded stdlib-only path request; source -I and frozen early-helper entry.

No user path is opened. QueryDosDevice identifies a local disk device, then capacity
is queried on that pinned GLOBALROOT device root, avoiding drive-remapping races.
No fallback to drive paths, UNC, descendants or a write-permission test exists.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import time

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
