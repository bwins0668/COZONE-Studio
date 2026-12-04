"""Explicit read-only stat of one recorded path; a separate bounded parent owns the process deadline.

No file content is read, no directory is created and no path is opened in another application.
An explicitly requested UNC/reparse path may involve the OS network filesystem; the parent must time it out.
"""
from __future__ import annotations

import os
import ntpath
from pathlib import Path
import stat
import sys
import time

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
