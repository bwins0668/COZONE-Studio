"""Bounded same-path mutation locking for a private proxy credential store."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time
import weakref

from .proxy_secrets import private_directory, restrict_acl

_GUARD = threading.Lock()
_LOCKS = weakref.WeakValueDictionary()


class _SharedLock:
    def __init__(self):
        self.lock = threading.RLock()


def path_lock(path):
    key = os.path.normcase(os.path.abspath(path))
    with _GUARD:
        value = _LOCKS.get(key)
        if value is None:
            value = _SharedLock()
            _LOCKS[key] = value
        return value


@contextmanager
def mutation_lock(path: Path, timeout=2.0):
    """Serialize revision-read and atomic-replace, including another app process.

    The harmless lock byte is persistent: removing a lock pathname while another
    process holds its descriptor would split the locking domain.
    """
    private_directory(path.parent)
    lock_path = path.parent / ("." + path.name + ".lock")
    if lock_path.is_symlink() or (lock_path.exists() and getattr(lock_path.lstat(), "st_file_attributes", 0) & 0x400):
        raise OSError("凭据锁文件是链接")
    with lock_path.open("a+b") as stream:
        restrict_acl(lock_path)
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        end = time.monotonic() + timeout
        acquired = False
        try:
            while True:
                stream.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= end:
                        raise OSError("代理凭据正在由另一操作保存，请稍后重试") from None
                    time.sleep(.01)
            yield
        finally:
            if acquired:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
