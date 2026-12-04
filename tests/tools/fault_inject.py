"""Fault injection for the tests of the durable writes (v0.17 contract C13).  Standard library only, Windows.

* :func:`hold_open` - another program holds a file open (a virus scanner, a sync tool, an editor): a context manager
  around a ``CreateFileW`` handle with the sharing that program allows.
* :func:`damage` - what a power cut or a bad sector leaves of a file: zero-filled, cut in half, or garbled.
* :func:`disk_full` - every write into a folder raises ENOSPC (through ``monkeypatch``).

A test loads this file by its path (tests/tools is no package)::

    import importlib.util
    from pathlib import Path
    _spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
    FI = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(FI)

    with FI.hold_open(settings_json):                                    # readable, but it cannot be replaced or moved
        ...
    with FI.hold_open(tasks_json, share_read=False, share_write=False):  # held exclusively: it cannot even be read
        ...
    FI.damage(login_guard_json, "zero")
    FI.disk_full(monkeypatch, fresh_appdata)

Nothing here touches a file outside the paths it is given.
"""
from __future__ import annotations

import builtins
import contextlib
import errno
import io
import os
import sys
from pathlib import Path

DAMAGE_MODES = ("zero", "truncate", "garble")
# bytes that are neither UTF-8 nor JSON, whatever part of them is read
_GARBAGE = bytes([0xFF, 0xFE, 0x9C, 0x00, 0x7B, 0xC3, 0x28, 0x1B, 0xE2, 0x82, 0x5D, 0xF0, 0x90, 0x22, 0x0A, 0x80])

_GENERIC_READ = 0x80000000
_FILE_SHARE_READ, _FILE_SHARE_WRITE, _FILE_SHARE_DELETE = 0x1, 0x2, 0x4
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80


@contextlib.contextmanager
def hold_open(path, *, share_delete: bool = False, share_write: bool = True, share_read: bool = True):
    """Hold ``path`` open the way another program would, until the block ends (yields the path).

    The handle asks for read access; what the rest of the system may do meanwhile is its sharing:

    * the defaults (others may read and write, not delete): the file reads fine and can be written in place, but it
      cannot be replaced, renamed or deleted - ``os.replace`` over it fails with PermissionError.  What most scanners
      and sync tools do, and what makes an atomic write fail;
    * ``share_read=False, share_write=False``: held exclusively - opening it at all fails with PermissionError
      (a sharing violation; Python's ``open`` reports it as errno 13).  What makes a read fail;
    * ``share_delete=True``: a polite holder - the file can be renamed away or deleted while it is open (replacing
      it still fails: Windows never replaces a file that has an open handle, whatever its sharing).

    The file must exist (OSError otherwise).  Windows only."""
    if sys.platform != "win32":
        raise OSError("fault_inject.hold_open 只支持 Windows")
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.CloseHandle.restype = wintypes.BOOL
    share = ((_FILE_SHARE_READ if share_read else 0) | (_FILE_SHARE_WRITE if share_write else 0)
             | (_FILE_SHARE_DELETE if share_delete else 0))
    handle = k32.CreateFileW(os.fspath(path), _GENERIC_READ, share, None, _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield Path(path)
    finally:
        k32.CloseHandle(handle)


def damage(path, mode: str) -> int:
    """Damage the file ``path`` in place and return its new size: ``'zero'`` fills it with zero bytes (the same
    length), ``'truncate'`` cuts it in half, ``'garble'`` replaces its content with junk bytes of the same length (16
    at least).  ValueError for another mode, OSError when the file is not there."""
    if mode not in DAMAGE_MODES:
        raise ValueError(f"unknown damage mode {mode!r} (one of {', '.join(DAMAGE_MODES)})")
    p = Path(path)
    size = p.stat().st_size
    if mode == "zero":
        data = b"\x00" * size
    elif mode == "truncate":
        data = p.read_bytes()[:size // 2]
    else:
        n = max(size, len(_GARBAGE))
        data = (_GARBAGE * (n // len(_GARBAGE) + 1))[:n]
    with open(p, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return len(data)


class DiskFull:
    """What :func:`disk_full` returns: ``refused`` lists the paths whose writes were refused so far."""

    def __init__(self, folder):
        self.folder = os.path.normcase(os.path.abspath(os.fspath(folder)))
        self.refused: list = []

    def covers(self, path) -> bool:
        try:
            p = os.path.normcase(os.path.abspath(os.fspath(path)))
        except TypeError:
            return False
        return p == self.folder or p.startswith(self.folder.rstrip("\\/") + os.sep)

    def refuse(self, path):
        self.refused.append(os.fspath(path))
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), os.fspath(path))


def disk_full(monkeypatch, folder) -> DiskFull:
    """From now until ``monkeypatch`` is undone, opening a file below ``folder`` for writing (``open`` / ``io.open`` /
    ``Path.open`` / ``Path.write_text`` / ``os.open``) raises ``OSError(ENOSPC)``, as a full disk does; reads go on.
    Files outside ``folder`` are not affected, nor is code that writes without Python's ``open`` (sqlite, a child
    process).  Returns a :class:`DiskFull` (``.refused``: the paths refused)."""
    state = DiskFull(folder)
    real_open, real_os_open = builtins.open, os.open
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

    def fake_open(file, mode="r", *args, **kwargs):
        if not isinstance(file, int) and any(c in str(mode) for c in "wax+") and state.covers(file):
            state.refuse(file)
        return real_open(file, mode, *args, **kwargs)

    def fake_os_open(path, flags, *args, **kwargs):
        if flags & write_flags and state.covers(path):
            state.refuse(path)
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(io, "open", fake_open)          # (pathlib opens through io.open)
    monkeypatch.setattr(os, "open", fake_os_open)
    return state


__all__ = ["DAMAGE_MODES", "hold_open", "damage", "disk_full", "DiskFull"]
