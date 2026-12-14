"""Explicit read-only stat of one recorded path; a separate bounded parent owns the process deadline.

No file content is read, no directory is created and no path is opened in another application.
An explicitly requested UNC/reparse path may involve the OS network filesystem; the parent must time it out.
"""
from __future__ import annotations

import inspect as _py_inspect
import os
import ntpath
from pathlib import Path
import stat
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
        return [sys.executable, "--result-path-helper"]
    return [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())]


def spawn_helper_process(**kwargs) -> subprocess.Popen:
    """Spawn this isolated result probe worker process without console window flicker on Windows."""
    kw = dict(kwargs)
    kw.setdefault("stdin", subprocess.PIPE)
    kw.setdefault("stdout", subprocess.PIPE)
    kw.setdefault("stderr", subprocess.DEVNULL)
    return _popen_no_window(helper_command(), **kw)


def run_helper_process(payload: bytes, **kwargs) -> subprocess.CompletedProcess:
    """Run this isolated result probe worker synchronously without console window flicker on Windows."""
    kw = dict(kwargs)
    kw.setdefault("capture_output", True)
    kw.setdefault("timeout", 5)
    kw.setdefault("check", False)
    return _run_no_window(helper_command(), input=payload, **kw)

if not __package__:
    sys.path.insert(0, str(Path(__file__).parents[2]))

from cozone.core.result_probe import MAX_WIRE_BYTES, ResultProbeRequest, ResultProbeResponse  # noqa: E402
from cozone.core.task_results import absolute_result_path  # noqa: E402


def inspect(request: ResultProbeRequest, *, stat_path=None) -> ResultProbeResponse:
    def result(**fields):
        return ResultProbeResponse(request.request_id, request.generation, request.path, request.kind, **fields)
    if not request.inspect_path:
        return result()
    if not absolute_result_path(request.path):
        return result(state='unsupported', reason='unsupported_path')
    def native_stat(path):
        # gallery-dl already writes such paths through Win32's extended spelling. Python launched without a
        # long-path manifest may otherwise report a real >260-character file as missing. Keep the wire/UI path
        # unchanged; translate only this explicit metadata call, without resolving links or touching the registry.
        if os.name == 'nt' and len(path.encode('utf-16-le')) // 2 >= 260:
            normalized = ntpath.normpath(path)
            path = ('\\\\?\\UNC\\' + normalized[2:] if normalized.startswith('\\\\')
                    else '\\\\?\\' + normalized)
        return os.stat(path)
    stat_path = stat_path or native_stat
    try:
        metadata = stat_path(request.path)
    except FileNotFoundError:
        return result(state='missing', reason='not_found', checked_at=time.time())
    except PermissionError:
        return result(state='unreadable', reason='permission_denied', checked_at=time.time())
    except OSError:
        return result(state='unreadable', reason='os_error', checked_at=time.time())
    except Exception:
        return result(state='error', reason='probe_failed')
    try:
        actual = 'file' if stat.S_ISREG(metadata.st_mode) else 'folder' if stat.S_ISDIR(metadata.st_mode) else 'other'
        response = result(state='present' if actual == request.kind else 'kind_changed', reason='path_metadata',
                          actual_kind=actual, checked_at=time.time(),
                          size=metadata.st_size if actual == 'file' else None, mtime=metadata.st_mtime)
        response.to_bytes()  # malformed backend metadata must never reach the UI as a confirmed file
        return response
    except Exception:
        return result(state='error', reason='invalid_metadata')


def main():
    def audit(event, args):
        if event.startswith('socket.') or event in {'subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.startfile', 'os.startfile/2'}:
            raise RuntimeError('result helper cannot open applications or start network clients')
    sys.addaudithook(audit)
    try:
        stdin = getattr(sys.stdin, 'buffer', sys.stdin)
        request = ResultProbeRequest.from_bytes(stdin.read(MAX_WIRE_BYTES + 1))
        response = inspect(request)
        sys.stdout.buffer.write(response.to_bytes())
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
