"""Isolated Windows FFmpeg stderr-HANDLE lifetime counterexample.

Only opens new files in the supplied test directory.  The released case deliberately
corrupts its own disposable SQLite file; no QApplication or platform network is used.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path


def probe(directory: Path, *, release: bool) -> dict:
    import PySide6

    directory.mkdir(parents=True, exist_ok=False)
    victim = directory / "victim.db"
    with sqlite3.connect(victim) as conn:
        conn.execute("CREATE TABLE evidence(value TEXT)")
        conn.execute("INSERT INTO evidence VALUES ('intact')")
    conn.close()
    before = hashlib.sha256(victim.read_bytes()).hexdigest()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [ctypes.c_ulong]
    kernel.GetStdHandle.restype = ctypes.c_void_p
    kernel.SetStdHandle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
    kernel.SetStdHandle.restype = ctypes.c_int
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                  ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    stderr = ctypes.c_ulong(-12).value
    original = kernel.GetStdHandle(stderr)
    capture_path = directory / "capture.log"
    capture = kernel.CreateFileW(str(capture_path), 0xC0000000, 7, None, 2, 0x80, None)
    invalid = ctypes.c_void_p(-1).value
    if capture in (None, invalid):
        raise ctypes.WinError(ctypes.get_last_error())
    dll_path = next(Path(PySide6.__file__).parent.glob("avutil-*.dll"))
    held = []
    capture_open = True
    try:
        if not kernel.SetStdHandle(stderr, capture):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # This DLL has its own CRT stderr, initialised from the current OS handle.
            library = ctypes.CDLL(str(dll_path))
            library.av_log.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
            library.av_log_set_level.argtypes = [ctypes.c_int]
            library.av_log_set_level(32)
            library.av_log(None, 32, b"BEFORE_CAPTURE_RELEASE\n")
        finally:
            kernel.SetStdHandle(stderr, original)
        if release:
            kernel.CloseHandle(capture)
            capture_open = False
        # Hold intervening allocations so the bounded search reaches the freed value.
        for _ in range(4096 if release else 1):
            handle = kernel.CreateFileW(str(victim), 0xC0000000, 7, None, 3, 0x80, None)
            if handle in (None, invalid):
                raise ctypes.WinError(ctypes.get_last_error())
            held.append(handle)
            if handle == capture:
                break
        library.av_log(None, 32, b"AFTER_CAPTURE_RELEASE_NATIVE_LOG\n")
        restored = kernel.GetStdHandle(stderr)
    finally:
        for handle in held:
            kernel.CloseHandle(handle)
        if capture_open:
            kernel.CloseHandle(capture)
    try:
        conn = sqlite3.connect(victim.as_uri() + "?mode=ro", uri=True)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        integrity = f"{type(exc).__name__}: {exc}"
    return {
        "pid": os.getpid(), "dll": str(dll_path), "released": release,
        "original_stderr": original, "restored_stderr": restored,
        "capture_handle": capture, "victim_handle": held[-1], "allocations": len(held),
        "reused": held[-1] == capture, "sha_before": before,
        "sha_after": hashlib.sha256(victim.read_bytes()).hexdigest(),
        "prefix_after": victim.read_bytes()[:80].decode("utf-8", "replace"),
        "capture": capture_path.read_text(encoding="utf-8"), "integrity": integrity,
    }


if __name__ == "__main__":
    print(json.dumps(probe(Path(sys.argv[1]), release=sys.argv[2] == "released")), flush=True)
