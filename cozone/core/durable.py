"""Durable small files (v0.17 contract C6): writes that survive a power cut, and reads that tell a damaged file from
one another program merely holds open.  Standard library only; imports nothing of cozone.

Writing

* :func:`atomic_write_text` - the text goes to a temp file of its own (``<name>.<pid>.<tid>.tmp``), is flushed and
  fsync'ed, then replaces the file (``os.replace``): after a crash the file is the old or the new version, never a cut
  or zero-filled one.  While another program holds the file (PermissionError, WinError 5 / 32) the replace is tried
  again a few times; the pauses together never exceed ``max_wait`` (the defaults suit the GUI thread: 2 retries,
  0.15 s; a background thread may pass ``retries=5, max_wait=1.0``).  ``keep_bak``: None = no backup; 0 = the file
  about to be replaced is copied to ``<name>.bak`` every time; N = only when that backup's content is older than N
  seconds.  A final failure raises OSError as ever, the temp file removed.
* :func:`fsync_replace` - for code that wrote its temp file itself: fsync it, then the same replace.

Reading

* :func:`read_json` -> :class:`ReadResult` ``(data, source, set_aside, bak_mtime, error)``; ``source`` is one of
  :data:`SOURCES`:

  ========== ========================================================================================================
  'main'     the file itself
  'bak'      the file was damaged (set aside first, see ``set_aside``) or missing, the data is ``<name>.bak``'s
  'none'     the file was damaged (set aside) and there is no usable backup: ``data`` None
  'missing'  no file and no usable backup: ``data`` None
  'locked'   the file could not be opened (in use by another program, an I/O error) after the retries: it is NOT
             damaged - nothing is set aside or renamed; ``data`` is the backup's content when that can be read, else
             None.  The caller treats the file as read-only for this run and never writes its defaults over it.
  ========== ========================================================================================================

  Only a decoding error or the wrong type (``expect``) counts as damage; an OSError never does.
* :func:`set_aside` - a damaged file is renamed ``<name>.bad`` (v0.16's name); when that name is taken,
  ``<name>.bad-YYYYmmdd-HHMMSS``.  Never over another file, never deleted.
* :class:`WriteHealth` - counts the failed writes in a row per file kind; :func:`describe` words a failure.

The backup keeps the modification time of the version it copies, so ``ReadResult.bak_mtime`` is when that content was
written (「已从 04:10 的备份恢复」), and ``keep_bak=N`` measures the content's age.  A version that is no good is never
copied over a backup: an empty or zero-filled file, and a ``.json`` file that does not parse.

The fsync is best effort: on a volume that cannot flush (some network and virtual drives) the write goes on as it did
before v0.17, logged once; a full disk fails the write as ever.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import errno
import json
import logging
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple, Optional

_log = logging.getLogger("cozone.durable")

SOURCES = ("main", "bak", "none", "missing", "locked")
BAK_SUFFIX = ".bak"
BAD_SUFFIX = ".bad"
# the replace's retry: a caller on the GUI thread (the defaults) / a background thread
GUI_RETRIES, GUI_MAX_WAIT = 2, 0.15
BACKGROUND_RETRIES, BACKGROUND_MAX_WAIT = 5, 1.0
# a read's retry (a start waits about 2 s at most for a file another program holds)
READ_RETRIES, READ_MAX_WAIT = 8, 2.0
_BUSY_WINERRORS = (5, 32, 33)            # access denied, sharing violation, lock violation
_FULL_WINERRORS = (39, 112)              # the disk is full
_sleep = time.sleep                      # (tests replace it)
_bak_failed: set = set()                 # files whose backup failed and was logged (until one works again)
_sync_failed: list = []                  # an fsync failed and was logged (once per process)
_noted: dict = {}                        # (file, trouble) -> monotonic time read_json last logged it
NOTE_EVERY = 60.0                        # the same trouble of a file is logged this often at most (a caller may poll)


def bak_path(path) -> Path:
    """``<name>.bak`` next to ``path``: the last good version :func:`atomic_write_text` kept."""
    p = Path(path)
    return p.with_name(p.name + BAK_SUFFIX)


def tmp_path(path) -> Path:
    """The temp file of this thread's write of ``path``: ``<name>.<pid>.<tid>.tmp`` (no two writers share one)."""
    p = Path(path)
    return p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def is_busy(exc) -> bool:
    """Another program holds the file, or it may not be written: PermissionError, WinError 5 / 32 / 33."""
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _BUSY_WINERRORS


def is_full(exc) -> bool:
    """The disk is full (ENOSPC / EDQUOT, WinError 39 / 112)."""
    return (getattr(exc, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
            or getattr(exc, "winerror", None) in _FULL_WINERRORS)


def describe(exc) -> str:
    """A short reason of a failed write for a notice: 「磁盘已满」, 「文件被其他程序占用或没有写入权限」, else the
    error itself."""
    if exc is None:
        return "写入失败"
    if is_full(exc):
        return "磁盘已满"
    if is_busy(exc):
        return "文件被其他程序占用或没有写入权限"
    text = " ".join(str(exc).split())
    if isinstance(exc, OSError) and exc.errno is None and text:
        return text[:200]                # (a message of our own, e.g. the settings' read-only note)
    return (f"{type(exc).__name__}: {text}" if text else type(exc).__name__)[:200]


def _why(exc) -> str:
    return f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:300]


def _waits(retries, max_wait) -> list:
    """The pauses before each retry: growing, together never more than ``max_wait`` seconds."""
    try:
        n, total = max(0, int(retries)), max(0.0, float(max_wait))
    except (TypeError, ValueError):
        n, total = 0, 0.0
    weight = n * (n + 1) / 2
    return [total * i / weight for i in range(1, n + 1)]


def _replace(tmp, path, retries, max_wait) -> None:
    """``os.replace`` with the retry while another program holds ``path`` (:func:`is_busy`)."""
    waits = _waits(retries, max_wait)
    for i in range(len(waits) + 1):
        try:
            os.replace(tmp, path)
            return
        except OSError as e:
            if i >= len(waits) or not is_busy(e):
                raise
            _sleep(waits[i])


def _sync(fd: int) -> None:
    """``os.fsync``, best effort: a volume that cannot flush still gets the write (logged once); a full disk raises."""
    try:
        os.fsync(fd)
    except OSError as e:
        if is_full(e):
            raise
        if not _sync_failed:
            _sync_failed.append(_why(e))
            _log.warning("这个磁盘不支持把文件立即写入（fsync：%s）：照常保存，断电时最近一次保存可能丢失", _why(e))


def _whole(data: bytes, name: str = "") -> bool:
    """A version worth keeping as the backup: not what a power cut leaves of a file (empty, filled with zero bytes),
    and - for a ``.json`` file - not one that no longer parses."""
    if not data.strip(b"\x00 \t\r\n"):
        return False
    if name.lower().endswith(".json"):
        try:
            json.loads(data.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            return False
    return True


def _keep_backup(path: Path, keep_bak) -> None:
    """Copy the version about to be replaced to ``<name>.bak`` (its own temp file, fsync, the version's modification
    time).  Never raises: a backup that fails is logged once and the write goes on."""
    bak = bak_path(path)
    try:
        st = os.stat(path)
    except OSError:
        return                                   # (no version yet)
    try:
        if keep_bak > 0:
            try:
                age = time.time() - os.stat(bak).st_mtime
            except OSError:
                age = -1.0
            if 0 <= age <= keep_bak:
                return                           # (the backup is recent enough)
        with open(path, "rb") as fh:
            data = fh.read()
        if not _whole(data, path.name):
            return                               # (an older backup is worth more than a damaged version)
        tmp = tmp_path(bak)
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                _sync(fh.fileno())
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, bak)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        _bak_failed.discard(str(bak))
    except (OSError, TypeError, ValueError) as e:
        if str(bak) not in _bak_failed:
            _bak_failed.add(str(bak))
            _log.warning("没能更新备份 %s：%s", bak.name, _why(e))


def atomic_write_text(path, text: str, *, encoding: str = "utf-8", keep_bak: Optional[float] = None,
                      retries: int = GUI_RETRIES, max_wait: float = GUI_MAX_WAIT) -> None:
    """Write ``text`` to ``path`` so that a crash or a power cut leaves the old or the new file, never a cut one
    (the module docstring: temp file, flush + fsync, ``os.replace``, the retry, ``keep_bak``).  Raises OSError when
    it cannot (the temp file is removed first, the old file is intact)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_path(path)
    try:
        with open(tmp, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
            _sync(fh.fileno())
        if keep_bak is not None:
            _keep_backup(path, keep_bak)
        _replace(tmp, path, retries, max_wait)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def fsync_replace(tmp, path) -> None:
    """For code that wrote its own temp file: put it on the disk (fsync), then ``os.replace(tmp, path)`` with the GUI
    thread's short retry.  Raises OSError; the temp file stays the caller's to remove."""
    fd = os.open(tmp, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        _sync(fd)
    finally:
        os.close(fd)
    _replace(tmp, path, GUI_RETRIES, GUI_MAX_WAIT)


class _OwnedTempHandle:
    """Tracks a temp file created exclusively by this call so failure cleanup never unlinks another file."""

    __slots__ = ("path", "target", "ident", "committed")

    def __init__(self, path: Path, target: Path, ident: Optional[tuple[int, int]] = None) -> None:
        self.path = path
        self.target = target
        self.ident = ident
        self.committed = False


def file_identity(path: str | Path, *, follow_symlinks: bool = True) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` for ``path`` or ``None`` when missing, inaccessible, or lacking an inode."""
    if path is None or path == "":
        return None
    try:
        st = os.stat(os.fspath(path), follow_symlinks=follow_symlinks)
    except (OSError, ValueError, TypeError):
        return None
    if not st.st_ino:
        return None
    return (int(st.st_dev), int(st.st_ino))


def _file_identity(path: Path | str, *, follow_symlinks: bool = True) -> Optional[tuple[int, int]]:
    return file_identity(path, follow_symlinks=follow_symlinks)


def _canonical_parent_and_name(path: Path | str) -> tuple[str, str]:
    p = Path(os.fspath(path))
    try:
        real_parent = os.path.realpath(os.fspath(p.parent))
    except OSError:
        real_parent = os.path.abspath(os.fspath(p.parent))
    return (os.path.normcase(os.path.normpath(real_parent)), p.name.casefold())


def _realpath_norm(path: Path | str) -> str:
    try:
        resolved = os.path.realpath(os.fspath(path))
    except OSError:
        resolved = os.path.abspath(os.fspath(path))
    return os.path.normcase(os.path.normpath(resolved))


def _is_protected_conflict(target: Path, protected: Path) -> bool:
    if _canonical_parent_and_name(target) == _canonical_parent_and_name(protected):
        return True
    if _realpath_norm(target) == _realpath_norm(protected):
        return True
    target_ident = _file_identity(target, follow_symlinks=True)
    prot_ident = _file_identity(protected, follow_symlinks=True)
    if target_ident is not None and prot_ident is not None and target_ident == prot_ident:
        return True
    target_lident = _file_identity(target, follow_symlinks=False)
    prot_lident = _file_identity(protected, follow_symlinks=False)
    if target_lident is not None and prot_lident is not None and target_lident == prot_lident:
        return True
    try:
        if os.path.exists(target) and os.path.exists(protected) and os.path.samefile(target, protected):
            return True
    except OSError:
        pass
    return False


def _assert_not_protected(target: Path, protected_list: list[Path]) -> None:
    if not protected_list:
        return
    for prot in protected_list:
        if _is_protected_conflict(target, prot):
            raise PermissionError(errno.EACCES, f"拒绝覆盖受保护的目标文件: {target}", os.fspath(target))


def unlink_if_owned(
    path: str | Path,
    expected_id: tuple[int, int] | None,
    *,
    require_empty: bool = False,
    forbidden_id: tuple[int, int] | None = None,
) -> bool:
    """Unlink ``path`` (without following symlinks) only if its ``(st_dev, st_ino)`` still matches ``expected_id``.

    Returns ``True`` when the file was actually unlinked, or ``False`` when missing, replaced by another inode,
    matching ``forbidden_id``, non-empty (when ``require_empty=True``), or unlinking failed with ``OSError``.
    """
    if path is None or path == "":
        return False
    try:
        raw_path = os.fspath(path)
        st = os.stat(raw_path, follow_symlinks=False)
    except (OSError, ValueError, TypeError):
        return False
    cur_id: tuple[int, int] | None = (int(st.st_dev), int(st.st_ino)) if st.st_ino else None
    if expected_id is not None:
        try:
            exp = (int(expected_id[0]), int(expected_id[1]))
        except (TypeError, ValueError, IndexError):
            return False
        if cur_id is None or cur_id != exp:
            return False
    if forbidden_id is not None and cur_id is not None:
        try:
            forb = (int(forbidden_id[0]), int(forbidden_id[1]))
        except (TypeError, ValueError, IndexError):
            forb = None
        if forb is not None and cur_id == forb:
            return False
    if require_empty and st.st_size != 0:
        return False
    try:
        os.unlink(raw_path)
        return True
    except OSError:
        return False


def _unlink_if_owned(path: Path, expected_ident: Optional[tuple[int, int]]) -> None:
    unlink_if_owned(path, expected_ident)


def _verify_owned_temp(handle: _OwnedTempHandle) -> None:
    try:
        st = os.stat(handle.path, follow_symlinks=False)
    except OSError as exc:
        raise OSError(errno.ENOENT, "导出临时文件缺失或无法访问", os.fspath(handle.path)) from exc
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.EEXIST, "导出临时文件在提交前已被替换为符号链接", os.fspath(handle.path))
    if handle.ident is not None and st.st_ino and (st.st_dev, st.st_ino) != handle.ident:
        raise OSError(errno.EEXIST, "导出临时文件在提交前已被外部替换", os.fspath(handle.path))


def atomic_export_bytes(
    path: Path | str,
    data: bytes | bytearray | memoryview,
    *,
    protected_paths: Optional[Iterable[Path | str]] = None,
    validator: Optional[Callable[[Path], None]] = None,
    keep_bak: Optional[float] = None,
    retries: int = GUI_RETRIES,
    max_wait: float = GUI_MAX_WAIT,
) -> Path:
    """Atomically export ``data`` to ``path`` with ``(st_dev, st_ino)`` protected-path rejection and owned-temp cleanup.

    Rejects overwriting any file in ``protected_paths`` (same file, hardlink, symlink, or NTFS junction), writes via an
    exclusively created sibling temp file (flush + fsync + optional ``validator``), and on failure deletes only the
    temp file owned by this call while preserving any existing ``path`` untouched.
    """
    target = Path(os.fspath(path))
    prot_list = [Path(os.fspath(p)) for p in (protected_paths or ()) if p]
    _assert_not_protected(target, prot_list)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        st = os.fstat(fd)
        ident: Optional[tuple[int, int]] = (st.st_dev, st.st_ino) if st.st_ino else None
    except OSError:
        ident = None
    handle = _OwnedTempHandle(path=Path(raw_tmp), target=target, ident=ident)

    fd_wrapped = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fd_wrapped = True
            fh.write(data)
            fh.flush()
            _sync(fh.fileno())
        _verify_owned_temp(handle)
        if validator is not None:
            validator(handle.path)
            _verify_owned_temp(handle)
        _assert_not_protected(target, prot_list)
        if keep_bak is not None:
            _keep_backup(target, keep_bak)
        _replace(handle.path, target, retries, max_wait)
        handle.committed = True
        return target
    finally:
        if not fd_wrapped:
            try:
                os.close(fd)
            except OSError:
                pass
        if not handle.committed:
            _unlink_if_owned(handle.path, handle.ident)


def atomic_export_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    errors: str = "strict",
    newline: Optional[str] = None,
    protected_paths: Optional[Iterable[Path | str]] = None,
    validator: Optional[Callable[[Path], None]] = None,
    keep_bak: Optional[float] = None,
    retries: int = GUI_RETRIES,
    max_wait: float = GUI_MAX_WAIT,
) -> Path:
    """Atomically export ``text`` to ``path`` using :func:`atomic_export_bytes`."""
    out_text = text
    if newline is not None:
        out_text = text.replace("\r\n", "\n").replace("\r", "\n")
        if newline != "\n":
            out_text = out_text.replace("\n", newline)
    payload = out_text.encode(encoding, errors=errors)
    return atomic_export_bytes(
        path,
        payload,
        protected_paths=protected_paths,
        validator=validator,
        keep_bak=keep_bak,
        retries=retries,
        max_wait=max_wait,
    )


def atomic_write_json(
    path: Path | str,
    data: object,
    *,
    encoding: str = "utf-8",
    ensure_ascii: bool = False,
    indent: Optional[int] = 2,
    sort_keys: bool = False,
    keep_bak: Optional[float] = None,
    retries: int = GUI_RETRIES,
    max_wait: float = GUI_MAX_WAIT,
    protected_paths: Optional[Iterable[Path | str]] = None,
) -> Path:
    """Serialize ``data`` to JSON and atomically write it via :func:`atomic_export_text` (zero 0-byte remnants)."""
    text = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent, sort_keys=sort_keys)
    return atomic_export_text(
        path,
        text,
        encoding=encoding,
        protected_paths=protected_paths,
        keep_bak=keep_bak,
        retries=retries,
        max_wait=max_wait,
    )


class ReadResult(NamedTuple):
    """What :func:`read_json` found."""
    data: object = None                  # the parsed JSON (of type ``expect``); None when there is none
    source: str = "missing"              # one of SOURCES
    set_aside: Optional[Path] = None     # where the damaged file went (None: nothing was moved)
    bak_mtime: Optional[float] = None    # when the backup's content was written (only when ``data`` is the backup's)
    error: str = ""                      # why the file itself was not used ('' for main / missing): 「类型名: 说明」


def _load(path: Path, expect, retries, max_wait) -> tuple:
    """``(state, data, why)`` of one file: 'ok' | 'missing' | 'bad' (damaged) | 'locked' (it cannot be opened)."""
    waits = _waits(retries, max_wait)
    raw = b""
    for i in range(len(waits) + 1):
        try:
            if os.path.isdir(path):
                return "bad", None, "IsADirectoryError: 这是一个文件夹"
            with open(path, "rb") as fh:
                raw = fh.read()
            break
        except (FileNotFoundError, NotADirectoryError):
            return "missing", None, ""
        except OSError as e:
            if i >= len(waits):
                return "locked", None, _why(e)
            _sleep(waits[i])
    try:
        data = json.loads(raw.decode("utf-8-sig"))           # -sig: tolerate a Notepad BOM
    except (ValueError, RecursionError) as e:
        return "bad", None, _why(e)
    if not isinstance(data, expect):
        want = getattr(expect, "__name__", None) or "/".join(t.__name__ for t in expect)
        return "bad", None, f"ValueError: 内容不是 {want}"
    return "ok", data, ""


def _mtime(path: Path) -> Optional[float]:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _note(path: Path, trouble: str, msg: str, *args) -> None:
    """Log what :func:`read_json` found wrong with ``path`` - the same trouble at most once per ``NOTE_EVERY``."""
    now, key = time.monotonic(), (str(path), trouble)
    last = _noted.get(key)
    if last is not None and 0 <= now - last < NOTE_EVERY:
        return
    if len(_noted) > 500:
        _noted.clear()
    _noted[key] = now
    _log.warning(msg, *args)


def read_json(path, *, expect=dict, retries: int = READ_RETRIES, max_wait: float = READ_MAX_WAIT) -> ReadResult:
    """Read the JSON file ``path`` (an ``expect``: ``dict``, ``list`` or a tuple of types), falling back to
    ``<name>.bak`` - the module docstring's five sources.  Never raises on a file's content or state.  ``retries`` /
    ``max_wait``: how long a file another program holds is waited for before it counts as 'locked'."""
    path = Path(path)
    state, data, why = _load(path, expect, retries, max_wait)
    if state == "ok":
        return ReadResult(data, "main")
    bak = bak_path(path)
    b_state, b_data, b_why = _load(bak, expect, GUI_RETRIES, GUI_MAX_WAIT)
    b_time = _mtime(bak) if b_state == "ok" else None
    if state == "locked":
        _note(path, "locked", "%s 暂时打不开（%s）：本次不改动它%s", path.name, why,
              "，先用备份的内容" if b_state == "ok" else "")
        return ReadResult(b_data, "locked", None, b_time, why)
    if state == "missing":
        if b_state != "ok":
            return ReadResult(None, "missing")
        _note(path, "missing", "%s 不存在，改用备份 %s", path.name, bak.name)
        return ReadResult(b_data, "bak", None, b_time, "")
    if b_state == "locked":
        # damaged, and the backup cannot be opened right now: nothing is moved, a later start can still recover
        _note(path, "bak-locked", "%s 已损坏（%s），备份 %s 暂时打不开（%s）：本次不改动它们", path.name, why, bak.name,
              b_why)
        return ReadResult(None, "locked", None, None, f"{why}；备份暂时打不开（{b_why}）")
    aside = set_aside(path)
    if b_state == "ok":
        _note(path, "bak", "%s 已损坏（%s）：改用备份 %s", path.name, why, bak.name)
        return ReadResult(b_data, "bak", aside, b_time, why)
    _note(path, "none", "%s 已损坏（%s），没有可用的备份", path.name, why)
    return ReadResult(None, "none", aside, None, why)


def set_aside(path) -> Optional[Path]:
    """Move a damaged file out of the way and return where it went: ``<name>.bad`` as ever; when that name is taken
    ``<name>.bad-YYYYmmdd-HHMMSS`` (then ``…-2``, ``…-3``).  Never over another file, never deleted.  None when
    there is nothing to move or it cannot be moved (it then stays where it is)."""
    path = Path(path)
    if not os.path.lexists(path):
        return None
    base = path.name + BAD_SUFFIX
    stamp = time.strftime("%Y%m%d-%H%M%S")
    names = [base, f"{base}-{stamp}"] + [f"{base}-{stamp}-{i}" for i in range(2, 10)]
    for name in names:
        target = path.with_name(name)
        if os.path.lexists(target):
            continue
        try:
            os.rename(path, target)
        except FileExistsError:
            continue                             # (taken just now)
        except OSError as e:
            _log.warning("没能把损坏的 %s 另存为 %s：%s", path.name, name, _why(e))
            return None
        _log.warning("损坏的 %s 已另存为 %s", path.name, name)
        return target
    return None


def _rename_aside_once(src: Path, dst: Path) -> Optional[bool]:
    """Rename ``src`` to ``dst`` with brief retry while busy.

    Returns ``True`` when moved, ``False`` when ``dst`` already exists (try next name), or ``None`` on OSError.
    """
    waits = _waits(BACKGROUND_RETRIES, BACKGROUND_MAX_WAIT)
    for i in range(len(waits) + 1):
        if os.path.lexists(dst):
            return False
        try:
            os.rename(src, dst)
            return True
        except FileExistsError:
            return False
        except FileNotFoundError:
            return True
        except OSError as e:
            if i >= len(waits) or not is_busy(e):
                _log.warning("没能把损坏的 %s 隔离为 %s：%s", src.name, dst.name, _why(e))
                return None
            _sleep(waits[i])
    return None


def quarantine_corrupt_sqlite(db_path: Path | str) -> Optional[Path]:
    """Rename a corrupt SQLite DB (and any ``-wal`` / ``-shm`` / ``-journal`` sidecars) aside to
    ``<name>.corrupt.<timestamp>.bak`` without ever deleting or overwriting existing files.

    Returns the quarantined main DB path (or first quarantined sidecar if only sidecars existed), else ``None``.
    """
    path = Path(db_path)
    side_suffixes = ("-wal", "-shm", "-journal")
    has_main = os.path.lexists(path)
    sides = [Path(f"{path}{suf}") for suf in side_suffixes if os.path.lexists(f"{path}{suf}")]
    if not has_main and not sides:
        return None

    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidates = [stamp] + [f"{stamp}-{i}" for i in range(2, 100)]
    sources = ([path] if has_main else []) + sides

    for cand in candidates:
        targets = [src.with_name(f"{src.name}.corrupt.{cand}{BAK_SUFFIX}") for src in sources]
        if any(os.path.lexists(t) for t in targets):
            continue
        moved_pairs: list[tuple[Path, Path]] = []
        collision = False
        failed = False
        for src, dst in zip(sources, targets):
            if not os.path.lexists(src):
                continue
            res = _rename_aside_once(src, dst)
            if res is False:
                collision = True
                break
            if res is None:
                failed = True
                break
            if os.path.lexists(dst):
                moved_pairs.append((src, dst))
        if collision:
            for orig_src, moved_dst in reversed(moved_pairs):
                try:
                    if not os.path.lexists(orig_src):
                        os.rename(moved_dst, orig_src)
                except OSError:
                    pass
            continue
        if failed:
            for orig_src, moved_dst in reversed(moved_pairs):
                try:
                    if not os.path.lexists(orig_src):
                        os.rename(moved_dst, orig_src)
                except OSError:
                    pass
            return None
        if moved_pairs:
            primary_dst = moved_pairs[0][1]
            _log.warning("损坏的数据库 %s 已隔离备份为 %s", path.name, primary_dst.name)
            return primary_dst
        return None
    return None


class WriteHealth:
    """Counts the failed writes in a row per file kind (``what``: 'tasks', 'settings' ...).  :meth:`record` returns
    the reason to show (:func:`describe`) at the ``threshold``-th failure in a row, ``'ok'`` once at the first
    success after that, else None.  Thread-safe."""

    def __init__(self, threshold: int = 3):
        self.threshold = max(1, int(threshold))
        self._fails: dict = {}
        self._told: set = set()
        self._lock = threading.Lock()

    def record(self, what: str, ok: bool, exc=None) -> Optional[str]:
        what = str(what)
        with self._lock:
            if ok:
                self._fails.pop(what, None)
                if what in self._told:
                    self._told.discard(what)
                    return "ok"
                return None
            n = self._fails.get(what, 0) + 1
            self._fails[what] = n
            if n == self.threshold:
                self._told.add(what)
                return describe(exc)
            return None

    def failures(self, what: str) -> int:
        """How many writes of ``what`` failed in a row (0 after a success)."""
        with self._lock:
            return self._fails.get(str(what), 0)


__all__ = ["SOURCES", "BAK_SUFFIX", "BAD_SUFFIX", "GUI_RETRIES", "GUI_MAX_WAIT", "BACKGROUND_RETRIES",
           "BACKGROUND_MAX_WAIT", "READ_RETRIES", "READ_MAX_WAIT", "atomic_write_text", "atomic_export_bytes",
           "atomic_export_text", "atomic_write_json", "file_identity", "unlink_if_owned", "fsync_replace", "read_json",
           "ReadResult", "set_aside", "quarantine_corrupt_sqlite", "WriteHealth", "bak_path", "tmp_path", "is_busy",
           "is_full", "describe"]
