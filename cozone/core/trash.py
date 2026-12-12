"""Move files to the Windows Recycle Bin - never a hard delete (v0.8 「删除到回收站」).

``trash_files(paths)`` is the one entry point.  Per file it

1. skips files that are already gone (``missing``),
2. asks :func:`recycle_guard` whether that volume really *recycles*: Windows silently deletes for good on
   network shares / USB sticks, when the bin of that volume is switched off (「不将文件移到回收站中」) or
   when a file is larger than the bin's maximum size - all of those are refused and reported instead,
3. hands the rest to :func:`_shell_recycle` (``SHFileOperationW(FO_DELETE)`` with ``FOF_ALLOWUNDO |
   FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI`` plus ``FOF_WANTNUKEWARNING`` as a last line of defence:
   if Windows would still destroy a file it asks instead of doing it), in batches,
4. checks the disk afterwards: a file that still exists was not moved (in use, no permission, path too
   long ...) - it is retried alone once and otherwise reported in ``failed`` with a Chinese reason.

There is no fallback that deletes: without ``shell32`` (not Windows, or the call itself is unavailable)
every file is refused with :data:`NO_BIN`.  Tests replace :func:`_shell_recycle` (and, where they need to,
:func:`recycle_guard`) with fakes - the real recycle bin is only touched by the opt-in integration test
(``OG_TRASH_REAL=1``).

``trash_posts(lib, item_ids)`` builds on it for 已下载内容: every file of the posts, then their caption
``.txt`` (only when every media file of that post went), then ``Library.forget_files`` for what is gone.

v0.11 「删掉的不再下回来」: ``trash_posts`` also writes the names of what went into ``<author folder>/
.og_deleted.txt`` (:func:`record_deleted`); ``engines.base.file_exists`` treats those works as downloaded, so an
incremental update skips them and stops as usual.  :func:`forget_deleted` (「允许重新下载」) takes names out again,
:func:`deleted_records` lists them.  A pasted single-work link downloads such a work anyway; :func:`forget_redownloaded`
then drops its record (v0.12: only the parts that came back - a multi-part work saved again in part keeps the record
of the rest).  The folder's other bookkeeping (``.og_account``, ``.og_incomplete`` ...) is never touched here.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import durable as _durable

NO_BIN = "回收站不可用，文件未删除"
BATCH = 100                       # files per SHFileOperationW call

FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOF_WANTNUKEWARNING = 0x4000
FLAGS = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING

DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_REMOTE, DRIVE_CDROM, DRIVE_RAMDISK = 2, 3, 4, 5, 6
_BITBUCKET = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket"
_POLICIES = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
DEFAULT_BIN_SHARE = 0.05          # without a MaxCapacity value: assume the bin holds 5 % of the volume

# SHFileOperationW return codes worth a readable reason (the DE_* values are pre-Win32 codes it still uses)
_REASONS = {
    0x02: "文件不存在", 0x03: "路径不存在", 0x05: "没有权限（文件只读或被保护）", 0x20: "文件正被其他程序使用",
    0x21: "文件被锁定", 0x70: "磁盘空间不足", 0x78: "没有权限", 0x7C: "路径无效", 0x4C7: "操作被取消",
    0x75: "操作被取消", 0x10000: "系统错误", 0xB7: "目标已存在", 0x402: "未知错误", 0x10074: "路径太长",
}
_darwin_trash_lock = threading.Lock()


def reason_of(code: int) -> str:
    return _REASONS.get(int(code), f"系统返回错误 0x{int(code):X}")


# ====================================================================== macOS ~/.Trash support
def _darwin_trash_dir() -> Path:
    return Path.home() / ".Trash"


def _ensure_darwin_trash_dir() -> Path:
    trash_dir = _darwin_trash_dir()
    if trash_dir.is_symlink():
        raise OSError(errno.ELOOP, "Trash path is a symlink", str(trash_dir))
    if not trash_dir.exists():
        trash_dir.mkdir(mode=0o700, exist_ok=True)
        if os.name == "posix":
            os.chmod(trash_dir, 0o700)
    if trash_dir.is_symlink() or not trash_dir.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, "Trash path is not a directory", str(trash_dir))
    return trash_dir


def _darwin_volume_trash_dir(ap: str, src_dev: int) -> Optional[Path]:
    """Return writable same-volume ``<mount>/.Trashes/<uid>`` when available on macOS, else ``None``."""
    if not hasattr(os, "getuid"):
        return None
    try:
        cur = os.path.dirname(ap)
        while True:
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            if os.lstat(parent).st_dev != src_dev:
                break
            cur = parent
        if not cur or cur in ("/", os.path.sep):
            return None
        cand = Path(cur) / ".Trashes" / str(os.getuid())
        if not cand.is_symlink() and cand.is_dir() and os.stat(cand).st_dev == src_dev:
            if os.access(cand, os.W_OK | os.X_OK):
                return cand
    except OSError:
        return None
    return None


def _darwin_unique_trash_target(trash_dir: Path, basename: str,
                                now_struct: Optional[time.struct_time] = None) -> Path:
    """Pick a collision-free destination inside ``trash_dir`` using Finder-style ``name HH-MM-SS.ext``."""
    cand = trash_dir / basename
    if not os.path.lexists(cand):
        return cand
    stamp = time.strftime("%H-%M-%S", now_struct or time.localtime())
    stem, ext = os.path.splitext(basename)
    cand = trash_dir / f"{stem} {stamp}{ext}"
    if not os.path.lexists(cand):
        return cand
    counter = 2
    while True:
        cand = trash_dir / f"{stem} {stamp} {counter}{ext}"
        if not os.path.lexists(cand):
            return cand
        counter += 1


def _darwin_errno_code(exc: BaseException) -> int:
    err = getattr(exc, "errno", None)
    if isinstance(exc, FileNotFoundError) or err == errno.ENOENT:
        return 0x02
    if isinstance(exc, PermissionError) or err in (errno.EACCES, errno.EPERM, getattr(errno, "EROFS", -1)):
        return 0x05
    if err == errno.EBUSY:
        return 0x20
    if err in (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", -1), getattr(errno, "ENOLCK", -1)):
        return 0x21
    if err in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        return 0x70
    if err == errno.ENAMETOOLONG:
        return 0x10074
    if isinstance(exc, FileExistsError) or err == errno.EEXIST:
        return 0xB7
    return 0x10000


def _darwin_move_one(ap: str, home_trash: Path, home_trash_dev: int) -> None:
    src_stat = os.lstat(ap)
    if stat.S_ISDIR(src_stat.st_mode):
        raise IsADirectoryError(errno.EISDIR, "Directory refused", ap)
    if src_stat.st_dev == home_trash_dev:
        target_dir = home_trash
        same_dev = True
    else:
        vol_trash = _darwin_volume_trash_dir(ap, src_stat.st_dev)
        if vol_trash is not None:
            target_dir = vol_trash
            same_dev = True
        else:
            target_dir = home_trash
            same_dev = False

    needed = 0 if stat.S_ISLNK(src_stat.st_mode) else int(src_stat.st_size)
    if not same_dev:
        if not os.access(os.path.dirname(ap), os.W_OK):
            raise PermissionError(errno.EACCES, "Source folder not writable", ap)
        if not os.access(target_dir, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, "Trash folder not writable", str(target_dir))
        free = int(shutil.disk_usage(target_dir).free)
        if free <= 0 or needed > free:
            raise OSError(errno.ENOSPC, "Insufficient free space in Trash", str(target_dir))

    with _darwin_trash_lock:
        for _ in range(32):
            dst = _darwin_unique_trash_target(target_dir, os.path.basename(ap))
            if os.path.lexists(dst):
                continue
            if same_dev:
                try:
                    os.rename(ap, dst)
                    return
                except FileExistsError:
                    continue
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    if not os.access(os.path.dirname(ap), os.W_OK):
                        raise PermissionError(errno.EACCES, "Source folder not writable", ap) from exc
                    free = int(shutil.disk_usage(target_dir).free)
                    if free <= 0 or needed > free:
                        raise OSError(errno.ENOSPC, "Insufficient free space in Trash", str(target_dir)) from exc
                    shutil.move(ap, str(dst))
                    return
            else:
                shutil.move(ap, str(dst))
                return
        raise FileExistsError(errno.EEXIST, "Unable to allocate collision-free Trash name", ap)


def _darwin_recycle(paths: list[str]) -> int:
    """Move ``paths`` safely into ``~/.Trash`` (or volume ``.Trashes/<uid>``) without ever overwriting
    existing trashed files or unlinking user files.  Returns 0 when all paths moved, non-zero otherwise."""
    if not paths:
        return 0
    try:
        home_trash = _ensure_darwin_trash_dir()
        if not os.access(home_trash, os.W_OK | os.X_OK):
            return 0x05
        home_trash_dev = os.stat(home_trash).st_dev
    except OSError as exc:
        return _darwin_errno_code(exc)

    rc = 0
    for p in paths:
        ap = os.path.abspath(p)
        try:
            _darwin_move_one(ap, home_trash, home_trash_dev)
        except OSError as exc:
            rc = _darwin_errno_code(exc)
        if _exists(ap) and rc == 0:
            rc = 0x10000
    return rc


def _darwin_recycle_guard(path: str, size: Optional[int] = None, _cache: Optional[dict] = None) -> Optional[str]:
    ap = os.path.abspath(path)
    if ap.startswith("\\\\"):
        return "网络位置没有回收站，文件未删除"
    try:
        cache = _cache if _cache is not None else {}
        trash_key = ("darwin_trash", str(_darwin_trash_dir()))
        trash_info = cache.get(trash_key)
        if trash_info is None:
            try:
                trash_dir = _ensure_darwin_trash_dir()
            except PermissionError:
                return "废纸篓目录没有权限，文件未删除"
            except OSError:
                return "废纸篓路径异常，文件未删除"
            if not os.access(trash_dir, os.W_OK | os.X_OK):
                return "废纸篓目录不可写，文件未删除"
            trash_info = (trash_dir, os.stat(trash_dir).st_dev)
            cache[trash_key] = trash_info
        trash_dir, trash_dev = trash_info

        src_exists = True
        try:
            src_stat = os.lstat(ap)
        except FileNotFoundError:
            src_exists = False
            src_stat = os.stat(os.path.dirname(ap))

        if src_stat.st_dev == trash_dev:
            return None
        if _darwin_volume_trash_dir(ap, src_stat.st_dev) is not None:
            return None

        if size is not None:
            needed = max(0, int(size))
        elif src_exists:
            needed = 0 if stat.S_ISLNK(src_stat.st_mode) else int(src_stat.st_size)
        else:
            needed = 0

        free_key = ("darwin_free", str(trash_dir))
        free = cache.get(free_key)
        if free is None:
            free = int(shutil.disk_usage(trash_dir).free)
            cache[free_key] = free
        reserved = int(cache.get("_darwin_cross_reserved", 0))
        if free <= 0 or needed + reserved > free:
            return "废纸篓所在磁盘空间不足，文件未删除"
        cache["_darwin_cross_reserved"] = reserved + needed
    except Exception as e:  # noqa: BLE001 - when in doubt, refuse
        return f"无法确认回收站设置（{type(e).__name__}），文件未删除"
    return None


# ====================================================================== the Win32 / platform call
def _make_shell_recycle() -> Optional[Callable[[list[str]], int]]:
    if sys.platform == "darwin":
        return _darwin_recycle
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            if ctypes.sizeof(ctypes.c_void_p) == 4:
                _pack_ = 1                     # shellapi.h packs this struct to 1 byte on 32-bit Windows
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p),
                        ("pTo", ctypes.c_void_p), ("fFlags", ctypes.c_uint16),
                        ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
                        ("lpszProgressTitle", ctypes.c_void_p)]

        fn = ctypes.WinDLL("shell32").SHFileOperationW
        fn.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
        fn.restype = ctypes.c_int
    except (OSError, AttributeError, ImportError):
        return None

    def shell_recycle(paths: list[str]) -> int:
        """One ``SHFileOperationW(FO_DELETE, FOF_ALLOWUNDO ...)`` over ``paths`` (absolute, existing).
        Returns its result code (0 = OK); 0x4C7 when Windows reports the operation as aborted."""
        if not paths:
            return 0
        joined = "\0".join(paths) + "\0\0"               # double-NUL terminated list
        buf = ctypes.create_unicode_buffer(joined, len(joined) + 1)
        op = SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = FO_DELETE
        op.pFrom = ctypes.addressof(buf)
        op.pTo = None
        op.fFlags = FLAGS
        rc = int(fn(ctypes.byref(op)))
        if rc == 0 and op.fAnyOperationsAborted:
            rc = 0x4C7
        return rc

    return shell_recycle


_INIT_PLATFORM = sys.platform
_DEFAULT_SHELL_RECYCLE: Optional[Callable[[list[str]], int]] = _make_shell_recycle()
_shell_recycle: Optional[Callable[[list[str]], int]] = _DEFAULT_SHELL_RECYCLE


def _active_recycle() -> Optional[Callable[[list[str]], int]]:
    if _shell_recycle is None:
        return None
    if _shell_recycle is _DEFAULT_SHELL_RECYCLE and sys.platform != _INIT_PLATFORM:
        return _make_shell_recycle()
    return _shell_recycle


def available() -> bool:
    """True when the recycle bin API can be called on this system."""
    return _active_recycle() is not None


# ====================================================================== does this volume recycle?
def _volume_info(path: str) -> dict:
    """``{"root", "type", "guid", "total"}`` for the volume holding ``path`` (Windows only)."""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_unicode_buffer(1024)
    k.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    k.GetVolumePathNameW.restype = wintypes.BOOL
    root = buf.value if k.GetVolumePathNameW(path, buf, 1024) else (os.path.splitdrive(path)[0] + "\\")
    k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    k.GetDriveTypeW.restype = wintypes.UINT
    dtype = int(k.GetDriveTypeW(root))
    guid = ""
    vbuf = ctypes.create_unicode_buffer(128)
    k.GetVolumeNameForVolumeMountPointW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    k.GetVolumeNameForVolumeMountPointW.restype = wintypes.BOOL
    if k.GetVolumeNameForVolumeMountPointW(root, vbuf, 128):
        v = vbuf.value                                     # \\?\Volume{GUID}\
        if "{" in v and "}" in v:
            guid = v[v.index("{"):v.index("}") + 1]
    total = ctypes.c_ulonglong(0)
    k.GetDiskFreeSpaceExW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    k.GetDiskFreeSpaceExW.restype = wintypes.BOOL
    k.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), None)
    return {"root": root, "type": dtype, "guid": guid, "total": int(total.value)}


def _reg_dword(hive, key: str, name: str) -> Optional[int]:
    try:
        import winreg

        with winreg.OpenKey(hive, key) as h:
            v, t = winreg.QueryValueEx(h, name)
            return int(v) if t == winreg.REG_DWORD else None
    except (OSError, ImportError, ValueError, TypeError):
        return None


def _bin_settings(info: dict) -> dict:
    """``{"nuke": bool, "max_bytes": int | None}`` of the recycle bin on that volume (per-user registry)."""
    import winreg

    nuke = max_mb = None
    if info.get("guid"):
        key = _BITBUCKET + "\\Volume\\" + info["guid"]
        nuke = _reg_dword(winreg.HKEY_CURRENT_USER, key, "NukeOnDelete")
        max_mb = _reg_dword(winreg.HKEY_CURRENT_USER, key, "MaxCapacity")
    if nuke is None:
        nuke = _reg_dword(winreg.HKEY_CURRENT_USER, _BITBUCKET, "NukeOnDelete")
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        if _reg_dword(hive, _POLICIES, "NoRecycleFiles") == 1:
            nuke = 1
    max_bytes = max_mb * 1024 * 1024 if max_mb else None
    if max_bytes is None and info.get("total"):
        max_bytes = int(info["total"] * DEFAULT_BIN_SHARE)
    return {"nuke": bool(nuke), "max_bytes": max_bytes}


def recycle_guard(path: str, size: Optional[int] = None, _cache: Optional[dict] = None) -> Optional[str]:
    """None when ``path`` can go to the recycle bin, otherwise the (Chinese) reason it is refused.

    Refused: unsupported OS, network / removable / optical / RAM drives on Windows, a volume whose bin is
    switched off (``NukeOnDelete`` / ``NoRecycleFiles``) or files larger than the bin's maximum size; on
    macOS, an unwritable ``~/.Trash`` or cross-volume mount without sufficient free space on ``~/.Trash``."""
    if sys.platform == "darwin":
        return _darwin_recycle_guard(path, size=size, _cache=_cache)
    if sys.platform != "win32":
        return NO_BIN
    ap = os.path.abspath(path)
    if ap.startswith("\\\\"):
        return "网络位置没有回收站，文件未删除"
    try:
        drive = os.path.splitdrive(ap)[0].upper()
        cache = _cache if _cache is not None else {}
        key = ("vol", drive, os.path.dirname(ap).lower())
        info = cache.get(key)
        if info is None:
            info = _volume_info(ap)
            cache[key] = info
        if info["type"] == DRIVE_REMOTE:
            return "网络盘没有回收站，文件未删除"
        if info["type"] in (DRIVE_REMOVABLE, DRIVE_CDROM, DRIVE_RAMDISK):
            return "该磁盘（U 盘 / 光盘 / 内存盘）没有回收站，文件未删除"
        if info["type"] != DRIVE_FIXED:
            return "无法确认该磁盘有回收站，文件未删除"
        bkey = ("bin", info["root"].lower())
        st = cache.get(bkey)
        if st is None:
            st = _bin_settings(info)
            cache[bkey] = st
        if st["nuke"]:
            return "该磁盘的回收站已关闭（设置为直接删除），文件未删除"
        if size is None:
            try:
                size = os.path.getsize(ap)
            except OSError:
                size = 0
        if st["max_bytes"] and size > st["max_bytes"]:
            return "文件大于回收站容量（会被直接删除），文件未删除"
    except Exception as e:  # noqa: BLE001 - when in doubt, refuse
        return f"无法确认回收站设置（{type(e).__name__}），文件未删除"
    return None


# ====================================================================== the entry point
def _exists(p: str) -> bool:
    return os.path.lexists(p)


def trash_files(paths: Iterable[str], stop: Optional[Callable[[], bool]] = None,
                progress: Optional[Callable[[int, int, str], None]] = None) -> dict:
    """Move ``paths`` to the recycle bin.  Returns ``{"trashed": [...], "missing": [...], "failed": [(path,
    reason), ...], "cancelled": bool}``; ``trashed`` + ``missing`` are gone from disk afterwards, every
    ``failed`` file is still where it was.  Never deletes anything permanently (see the module doc)."""
    plist = list(dict.fromkeys(os.path.normpath(os.path.abspath(str(p))) for p in paths if p))
    out: dict = {"trashed": [], "missing": [], "failed": [], "cancelled": False}
    todo: list[str] = []
    cache: dict = {}
    recycle_fn = _active_recycle()
    for p in plist:
        if not _exists(p):
            out["missing"].append(p)
            continue
        if os.path.isdir(p) and not (sys.platform == "darwin" and os.path.islink(p)):
            out["failed"].append((p, "是文件夹，未删除"))
            continue
        why = recycle_guard(p, None, cache) if recycle_fn is not None else NO_BIN
        if why:
            out["failed"].append((p, why))
        else:
            todo.append(p)
    done = 0
    total = len(todo)
    for i in range(0, total, BATCH):
        if stop is not None and stop():
            out["cancelled"] = True
            break
        batch = todo[i:i + BATCH]
        recycle_fn = _active_recycle()
        try:
            rc = recycle_fn(batch) if recycle_fn is not None else -1
        except Exception:  # noqa: BLE001
            rc = -1
        left = [p for p in batch if _exists(p)]
        stayed = set(left)
        out["trashed"] += [p for p in batch if p not in stayed]
        for p in left:                                     # retry alone: one bad file must not hide the others
            recycle_fn = _active_recycle()
            try:
                rc1 = recycle_fn([p]) if recycle_fn is not None else -1
            except Exception:  # noqa: BLE001
                rc1 = -1
            if _exists(p):
                code = rc1 if rc1 not in (0, None) else rc
                why = NO_BIN if code == -1 else (reason_of(code) if code else "未能移到回收站（原因未知）")
                out["failed"].append((p, why))
            else:
                out["trashed"].append(p)
        done += len(batch)
        if progress is not None:
            progress(done, total, os.path.basename(batch[-1]))
    return out                       # on cancel the rest simply stays where it is (neither trashed nor failed)


# ====================================================================== 已下载内容: whole posts
def caption_files(media: Iterable[str]) -> list[str]:
    """The caption ``.txt`` sidecars that exist next to these media files (``library.caption_candidates``)."""
    from .library import caption_candidates

    seen: dict[str, None] = {}
    for m in media:
        for c in caption_candidates(Path(m)):
            s = str(c)
            if s not in seen and c.is_file():
                seen[s] = None
    return list(seen)


def trash_posts(lib, item_ids: Iterable[int], stop: Optional[Callable[[], bool]] = None,
                progress: Optional[Callable[[int, int, str], None]] = None, posts_per_batch: int = 50,
                remember: bool = True) -> dict:
    """Move every file of the posts (plus their caption ``.txt``) to the recycle bin and drop what is gone
    from the index, ``posts_per_batch`` posts at a time (the index is updated after every batch, so a
    cancel or a closed window leaves it consistent with the disk).

    A caption is only moved when all media files of its post went; a post with a file that stayed keeps
    that file (and its caption) in the index.  Returns ``{"posts", "files", "captions", "bytes", "failed":
    [(path, reason)], "cancelled"}`` - ``posts`` = posts removed from the index, ``files`` / ``bytes`` = media
    moved (or already missing).  ``remember`` (v0.11): the names of what went are written to the folder's
    ``.og_deleted.txt`` (:func:`record_deleted`) so updates do not download them again."""
    ids = list(dict.fromkeys(int(i) for i in item_ids))
    res = {"posts": 0, "files": 0, "captions": 0, "bytes": 0, "failed": [], "cancelled": False}
    total_files = max(1, lib.items_usage(ids)["files"]) if ids else 1
    done_files = 0
    for i in range(0, len(ids), max(1, posts_per_batch)):
        if stop is not None and stop():
            res["cancelled"] = True
            break
        chunk = ids[i:i + posts_per_batch]
        files = lib.files_of_items(chunk)
        media = [f["path"] for fl in files.values() for f in fl]
        sizes = {os.path.normpath(os.path.abspath(f["path"])): int(f["size"] or 0) for fl in files.values() for f in fl}

        def prog(d, _t, name, base=done_files):
            if progress is not None:
                progress(min(total_files, base + d), total_files, name)

        r = trash_files(media, stop=stop, progress=prog)
        gone = set(r["trashed"]) | set(r["missing"])
        res["failed"] += r["failed"]
        res["files"] += len(gone)
        res["bytes"] += sum(sizes.get(p, 0) for p in gone)
        if remember and gone:
            record_deleted(sorted(gone))
        # captions of the posts whose media all went
        caps: list[str] = []
        for fl in files.values():
            paths = [os.path.normpath(os.path.abspath(f["path"])) for f in fl]
            if paths and all(p in gone for p in paths):
                caps += caption_files(paths)
        if caps:
            rc = trash_files(caps)
            res["captions"] += len(rc["trashed"])
            res["failed"] += rc["failed"]
            if remember and rc["trashed"]:
                record_deleted(rc["trashed"])
        # the index forgets what is gone (stored paths as they are in the db)
        forget = [f["path"] for fl in files.values() for f in fl
                  if os.path.normpath(os.path.abspath(f["path"])) in gone]
        res["posts"] += lib.forget_files(forget)["items"]
        done_files += len(media)
        if progress is not None:
            progress(min(total_files, done_files), total_files, "")
        if r["cancelled"]:
            res["cancelled"] = True
            break
    return res


# ====================================================================== 不再下载 (v0.11): .og_deleted.txt
DELETED_HEADER = ("# 这些文件已删除到回收站，更新订阅时不会再下载"
                  "（已下载内容 →「整理」→「已删除的作品」可以允许重新下载）")
_records_lock = threading.Lock()   # the delete worker appends while the window may take names out


def _marker(folder) -> Path:
    from ..engines.base import DELETED_FILE

    return Path(folder) / DELETED_FILE


def record_deleted(paths: Iterable[str]) -> int:
    """Append the names of these (deleted) files to ``<their folder>/.og_deleted.txt`` with the time; names that
    are recorded already are skipped.  Returns how many names were added.  Never raises."""
    from ..engines.base import deleted_names

    by_folder: dict[str, list[str]] = {}
    for p in paths:
        if not p:
            continue
        ap = os.path.normpath(os.path.abspath(str(p)))
        by_folder.setdefault(os.path.dirname(ap), []).append(os.path.basename(ap))
    stamp = time.strftime("%Y-%m-%d %H:%M")
    added = 0
    for folder, names in by_folder.items():
        try:
            with _records_lock:
                added += _append_names(folder, names, stamp, deleted_names(folder)[0])
        except OSError:
            continue
    return added


def _append_names(folder: str, names: list[str], stamp: str, have: frozenset) -> int:
    """Append the names not in ``have`` (casefolded) to the folder's record durably; returns how many."""
    if not os.path.isdir(folder):
        return 0
    new: dict[str, str] = {}
    for n in names:
        if n and not n.startswith("#") and n.casefold() not in have:
            new.setdefault(n.casefold(), n)
    if not new:
        return 0
    f = _marker(folder)
    added_body = "".join(f"{n}\t{stamp}\n" for n in new.values())
    if not f.exists():
        content = DELETED_HEADER + "\n" + added_body
    else:
        existing = f.read_text("utf-8-sig", errors="replace")
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        content = existing + sep + added_body
    _durable.atomic_write_text(f, content, encoding="utf-8", keep_bak=None)
    return len(new)


def forget_deleted(folder, names: Iterable[str] = (), keys: Iterable[str] = ()) -> int:
    """「允许重新下载」: take these file names - and every name of these work keys (``engines.base.deleted_work_key``)
    - out of ``<folder>/.og_deleted.txt`` (rewritten atomically; the file goes when nothing is left).  Returns how
    many entries were removed.  Never raises."""
    with _records_lock:
        return _forget(folder, names, keys)


def _forget(folder, names: Iterable[str], keys: Iterable[str]) -> int:
    from ..engines.base import deleted_work_key, parse_deleted

    drop_n = {str(n).casefold() for n in names if n}
    drop_k = {str(k).casefold() for k in keys if k}
    if not drop_n and not drop_k:
        return 0
    f = _marker(folder)
    try:
        text = f.read_text("utf-8-sig", errors="replace")
    except OSError:
        return 0
    entries = parse_deleted(text)
    keep = [(n, t) for n, t in entries if n.casefold() not in drop_n and deleted_work_key(n) not in drop_k]
    removed = len(entries) - len(keep)
    if not removed:
        return 0
    try:
        if not keep:
            f.unlink()                                   # our own bookkeeping file, nothing of the user's
        else:
            payload = DELETED_HEADER + "\n" + "".join(f"{n}\t{t}\n" for n, t in keep)
            tmp = f.parent / f".{f.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(payload)
                _durable.fsync_replace(tmp, f)
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
    except OSError:
        return 0
    return removed


def forget_redownloaded(paths: Iterable[str]) -> int:
    """A single-work task saved these files although their works were recorded as deleted (the user pasted that very
    link again): what came back leaves its folder's record, so 「已删除的作品」 stays accurate.  Paths that are not on
    disk (a failed file, a dry run) keep their record.  Returns how many entries were removed.  Never raises.

    v0.12: per work, the saved names go, and so does every recorded name of the work that is on disk again (its
    caption); the rest of the work's record goes only when the files saved under new names (another title / format)
    are at least as many as the recorded media names left.  A multi-part work saved only in part keeps the record of
    its other parts: updates still skip them."""
    from .events import plain_path

    by_folder: dict[str, set[str]] = {}
    for p in paths:
        s = plain_path(str(p or ""))
        try:
            if not s or not os.path.isfile(s) or os.path.getsize(s) <= 0:
                continue
        except OSError:
            continue
        folder, name = os.path.split(os.path.normpath(os.path.abspath(s)))
        by_folder.setdefault(folder, set()).add(name)
    return sum(_forget_back(folder, names) for folder, names in by_folder.items())


def _on_disk(folder: str, name: str) -> bool:
    try:
        p = os.path.join(folder, name)
        return os.path.isfile(p) and os.path.getsize(p) > 0
    except OSError:
        return False


def _forget_back(folder: str, saved: set[str]) -> int:
    """The entries of ``folder``'s record that the saved files ``saved`` (names) bring back (see
    :func:`forget_redownloaded`) are removed."""
    from ..engines.base import deleted_work_key, parse_deleted

    with _records_lock:
        try:
            entries = parse_deleted(_marker(folder).read_text("utf-8-sig", errors="replace"))
        except OSError:
            return 0
        recorded = {n.casefold() for n, _ in entries}
        drop = {n.casefold() for n in saved} & recorded
        for key in {deleted_work_key(n) for n in saved} - {""}:
            rest = []
            for n, _ in entries:
                if deleted_work_key(n) != key or n.casefold() in drop:
                    continue
                if _on_disk(folder, n):
                    drop.add(n.casefold())               # back on disk (a caption written again)
                else:
                    rest.append(n)
            media = [n for n in rest if not n.lower().endswith(".txt")]
            renamed = [n for n in saved if deleted_work_key(n) == key and n.casefold() not in recorded
                       and not n.lower().endswith(".txt")]         # (a caption never stands for a media file)
            if len(renamed) >= len(media):               # the whole work is back (some under new names)
                drop.update(n.casefold() for n in rest)
        return _forget(folder, drop, ()) if drop else 0


def deleted_folders(root, extra: Iterable[str] = ()) -> list[str]:
    """Folders that carry a ``.og_deleted.txt``: ``<root>/<platform>/<author>`` (one stat per author folder, no
    file listing) plus the ``extra`` folders (the library's own, which also covers deeper layouts)."""
    cands: list[str] = []
    try:
        with os.scandir(root) as plats:
            for p in plats:
                if not p.is_dir() or p.name.startswith("."):
                    continue
                try:
                    with os.scandir(p.path) as authors:
                        cands += [a.path for a in authors if a.is_dir() and not a.name.startswith(".")]
                except OSError:
                    continue
    except (OSError, TypeError, ValueError):
        pass
    cands += [str(x) for x in extra if x]
    seen: set[str] = set()
    out: list[str] = []
    for c in cands:
        c = os.path.normpath(c)
        key = os.path.normcase(c)
        if key in seen:
            continue
        seen.add(key)
        if _has_marker(c):
            out.append(c)
    return out


def _has_marker(folder: str) -> bool:
    try:
        return _marker(folder).is_file()
    except (OSError, ValueError):
        return False


def deleted_records(folders: Iterable[str]) -> list[dict]:
    """The works recorded in these folders' ``.og_deleted.txt``, newest first: ``[{"folder", "key", "names",
    "time"}]`` - one row per work (``key`` = its work key, or the file name when it has none)."""
    from ..engines.base import deleted_work_key, parse_deleted

    rows: list[dict] = []
    for folder in folders:
        try:
            entries = parse_deleted(_marker(folder).read_text("utf-8-sig", errors="replace"))
        except OSError:
            continue
        works: dict[str, dict] = {}
        for name, when in entries:
            key = deleted_work_key(name) or name.casefold()
            w = works.setdefault(key, {"folder": str(folder), "key": key, "names": [], "time": ""})
            if name not in w["names"]:
                w["names"].append(name)
            w["time"] = max(w["time"], when)
        rows += works.values()
    rows.sort(key=lambda r: (r["time"], r["folder"], r["key"]), reverse=True)
    return rows


# ====================================================================== durable trash manifest & safe restore
TRASH_MANIFEST_FILE = "trash_manifest.json"
_manifest_lock = threading.Lock()


def file_identity(path: str | os.PathLike) -> Optional[tuple[int, int]]:
    """Return ``(st_dev, st_ino)`` for ``path`` via ``os.lstat``, or ``None`` if absent/unreadable."""
    try:
        st = os.lstat(path)
        return (int(st.st_dev), int(st.st_ino))
    except OSError:
        return None


def load_trash_manifest(manifest_path: str | os.PathLike) -> dict:
    """Load the durable JSON trash manifest (recovering from ``.bak`` automatically on corruption)."""
    res = _durable.read_json(manifest_path, expect=dict)
    raw = res.data if isinstance(res.data, dict) else {}
    entries = raw.get("entries")
    clean_entries = [dict(e) for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    return {
        "version": int(raw.get("version") or 1),
        "entries": clean_entries,
    }


def save_trash_manifest(manifest_path: str | os.PathLike, payload: dict) -> Path:
    """Persist the trash manifest using durable atomic JSON write with ``.bak`` retention."""
    p = Path(manifest_path)
    entries = payload.get("entries") if isinstance(payload, dict) else []
    normalized = {
        "version": int((payload or {}).get("version") or 1),
        "entries": [dict(e) for e in (entries or []) if isinstance(e, dict)],
    }
    text = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
    _durable.atomic_write_text(p, text, encoding="utf-8", keep_bak=0)
    return p


def record_trash_manifest(manifest_path: str | os.PathLike, entries: Iterable[dict]) -> dict:
    """Thread-safely append/update trashed-file entries in ``manifest_path`` via durable atomic JSON write."""
    p = Path(manifest_path)
    with _manifest_lock:
        payload = load_trash_manifest(p)
        by_id: dict[str, int] = {
            str(item.get("id")): idx
            for idx, item in enumerate(payload["entries"])
            if item.get("id")
        }
        now_ts = time.time()
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            eid = str(item.get("id") or uuid.uuid4().hex)
            item["id"] = eid
            if item.get("original_path"):
                item["original_path"] = os.path.normpath(os.path.abspath(str(item["original_path"])))
            if item.get("trashed_path"):
                item["trashed_path"] = os.path.normpath(os.path.abspath(str(item["trashed_path"])))
            if "st_dev" not in item or "st_ino" not in item:
                probe = item.get("trashed_path") or item.get("original_path") or ""
                ident = file_identity(probe) if probe else None
                if ident is not None:
                    item.setdefault("st_dev", ident[0])
                    item.setdefault("st_ino", ident[1])
            item.setdefault("trashed_at", now_ts)
            if eid in by_id:
                payload["entries"][by_id[eid]] = item
            else:
                by_id[eid] = len(payload["entries"])
                payload["entries"].append(item)
        save_trash_manifest(p, payload)
        return payload


def next_available_restore_path(original_path: str | os.PathLike) -> Path:
    """Return ``original_path`` when free, else safely increment to ``stem (2).ext``, ``stem (3).ext``, ..."""
    orig = Path(original_path)
    if not os.path.lexists(orig):
        return orig
    stem, ext = os.path.splitext(orig.name)
    if not stem:
        stem, ext = orig.name, ""
    counter = 2
    while True:
        cand = orig.with_name(f"{stem} ({counter}){ext}")
        if not os.path.lexists(cand):
            return cand
        counter += 1


def _move_no_clobber(src: Path, dst: Path) -> None:
    """Move ``src`` to ``dst`` without overwriting any existing file at ``dst`` (raises ``FileExistsError``)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, "Destination already exists", str(dst))
    try:
        if os.name == "posix" and not src.is_symlink():
            try:
                os.link(src, dst)
                os.unlink(src)
                return
            except OSError as link_exc:
                if link_exc.errno == errno.EEXIST:
                    raise FileExistsError(errno.EEXIST, "Destination already exists", str(dst)) from link_exc
                if link_exc.errno == errno.EXDEV:
                    raise
                # Filesystem without hardlink support: fall through to os.rename check
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        tmp = _durable.tmp_path(dst)
        try:
            shutil.copy2(src, tmp)
            fd = os.open(tmp, os.O_RDWR | getattr(os, "O_BINARY", 0))
            try:
                os.fsync(fd)
            except OSError:
                pass
            finally:
                os.close(fd)
            if os.path.lexists(dst):
                raise FileExistsError(errno.EEXIST, "Destination already exists", str(dst))
            os.rename(tmp, dst)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.unlink(src)


def _move_overwrite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        tmp = _durable.tmp_path(dst)
        try:
            shutil.copy2(src, tmp)
            _durable.fsync_replace(tmp, dst)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.unlink(src)


def _update_manifest_restored(
    manifest_path: str | os.PathLike,
    *,
    entry_id: Optional[str],
    original_path: str,
    trashed_path: str,
    restored_path: str,
) -> None:
    p = Path(manifest_path)
    with _manifest_lock:
        payload = load_trash_manifest(p)
        orig_norm = os.path.normcase(os.path.abspath(original_path))
        src_norm = os.path.normcase(os.path.abspath(trashed_path))
        changed = False
        for item in payload["entries"]:
            if entry_id and str(item.get("id") or "") == str(entry_id):
                item["restored_path"] = restored_path
                item["restored_at"] = time.time()
                changed = True
                break
            item_orig = os.path.normcase(os.path.abspath(str(item.get("original_path") or "")))
            item_src = os.path.normcase(os.path.abspath(str(item.get("trashed_path") or "")))
            if (item_src and item_src == src_norm) or (item_orig and item_orig == orig_norm):
                item["restored_path"] = restored_path
                item["restored_at"] = time.time()
                changed = True
                break
        if changed:
            save_trash_manifest(p, payload)


def restore_trashed_file(
    trashed_path: str | os.PathLike,
    original_path: str | os.PathLike,
    *,
    overwrite: bool = False,
    rename_on_conflict: bool = True,
    expected_identity: Optional[tuple[int, int]] = None,
    manifest_path: Optional[str | os.PathLike] = None,
    entry_id: Optional[str] = None,
) -> dict:
    """Restore ``trashed_path`` to ``original_path`` without silently clobbering newly created files.

    When ``original_path`` already exists (checked via ``lexists`` and ``(st_dev, st_ino)``):
    - By default (``overwrite=False, rename_on_conflict=True``), increments to ``stem (2).ext``, ``stem (3).ext``, ...
    - With ``overwrite=False, rename_on_conflict=False``, refuses restoration and leaves both files untouched.
    - With ``overwrite=True``, replaces ``original_path`` only when ``expected_identity`` is unset or matches.
    """
    src = Path(os.path.normpath(os.path.abspath(str(trashed_path))))
    orig = Path(os.path.normpath(os.path.abspath(str(original_path))))
    base_res = {
        "ok": False,
        "status": "error",
        "original_path": str(orig),
        "trashed_path": str(src),
        "restored_path": "",
        "renamed": False,
        "conflict": False,
        "existing_identity": None,
        "error": "",
    }
    if not os.path.lexists(src):
        base_res["status"] = "missing_source"
        base_res["error"] = "回收站源文件不存在"
        return base_res

    src_ident = file_identity(src)
    existing_ident = file_identity(orig)
    exists_at_orig = os.path.lexists(orig)
    if exists_at_orig and os.path.normcase(str(src)) == os.path.normcase(str(orig)):
        base_res.update(ok=True, status="already_restored", restored_path=str(orig), existing_identity=existing_ident)
        return base_res
    if exists_at_orig and src_ident is not None and existing_ident == src_ident and existing_ident[1] != 0:
        base_res.update(ok=True, status="same_file", restored_path=str(orig), existing_identity=existing_ident)
        return base_res

    conflict = bool(exists_at_orig)
    identity_mismatch = bool(
        conflict and expected_identity is not None and existing_ident is not None and existing_ident != expected_identity
    )
    base_res["conflict"] = conflict
    base_res["existing_identity"] = existing_ident

    try:
        if conflict:
            if overwrite and not identity_mismatch:
                _move_overwrite(src, orig)
                target = orig
                renamed = False
                status = "restored_overwritten"
            elif not rename_on_conflict:
                base_res["status"] = "conflict"
                base_res["error"] = "目标路径已存在新文件，未覆盖"
                return base_res
            else:
                target = orig
                moved = False
                for _ in range(1024):
                    target = next_available_restore_path(orig)
                    try:
                        _move_no_clobber(src, target)
                        moved = True
                        break
                    except FileExistsError:
                        continue
                if not moved:
                    base_res["status"] = "conflict"
                    base_res["error"] = "无法分配不冲突的恢复文件名"
                    return base_res
                renamed = True
                status = "restored_renamed"
        else:
            try:
                _move_no_clobber(src, orig)
                target = orig
                renamed = False
                status = "restored"
            except FileExistsError:
                base_res["conflict"] = True
                base_res["existing_identity"] = file_identity(orig)
                if not rename_on_conflict:
                    base_res["status"] = "conflict"
                    base_res["error"] = "目标路径已存在新文件，未覆盖"
                    return base_res
                target = orig
                moved = False
                for _ in range(1024):
                    target = next_available_restore_path(orig)
                    try:
                        _move_no_clobber(src, target)
                        moved = True
                        break
                    except FileExistsError:
                        continue
                if not moved:
                    base_res["status"] = "conflict"
                    base_res["error"] = "无法分配不冲突的恢复文件名"
                    return base_res
                renamed = True
                status = "restored_renamed"
    except OSError as exc:
        base_res["status"] = "error"
        base_res["error"] = str(exc)
        return base_res

    if manifest_path is not None:
        _update_manifest_restored(
            manifest_path,
            entry_id=entry_id,
            original_path=str(orig),
            trashed_path=str(src),
            restored_path=str(target),
        )
    base_res.update(
        ok=True,
        status=status,
        restored_path=str(target),
        renamed=renamed,
    )
    return base_res


def restore_from_manifest(
    manifest_path: str | os.PathLike,
    entry_id: str,
    *,
    overwrite: bool = False,
    rename_on_conflict: bool = True,
) -> dict:
    """Look up ``entry_id`` in ``manifest_path`` and restore safely via :func:`restore_trashed_file`."""
    payload = load_trash_manifest(manifest_path)
    entry = next((e for e in payload["entries"] if str(e.get("id") or "") == str(entry_id)), None)
    if entry is None:
        return {
            "ok": False,
            "status": "not_found",
            "original_path": "",
            "trashed_path": "",
            "restored_path": "",
            "renamed": False,
            "conflict": False,
            "existing_identity": None,
            "error": "未找到对应的回收站清单记录",
        }
    exp_ident: Optional[tuple[int, int]] = None
    if entry.get("st_dev") is not None and entry.get("st_ino") is not None:
        dev_i, ino_i = int(entry["st_dev"]), int(entry["st_ino"])
        if ino_i != 0:
            exp_ident = (dev_i, ino_i)
    return restore_trashed_file(
        entry.get("trashed_path") or "",
        entry.get("original_path") or "",
        overwrite=overwrite,
        rename_on_conflict=rename_on_conflict,
        expected_identity=exp_ident,
        manifest_path=manifest_path,
        entry_id=str(entry_id),
    )


__all__ = [
    "trash_files",
    "trash_posts",
    "caption_files",
    "recycle_guard",
    "available",
    "reason_of",
    "NO_BIN",
    "record_deleted",
    "forget_deleted",
    "forget_redownloaded",
    "deleted_folders",
    "deleted_records",
    "TRASH_MANIFEST_FILE",
    "file_identity",
    "load_trash_manifest",
    "save_trash_manifest",
    "record_trash_manifest",
    "next_available_restore_path",
    "restore_trashed_file",
    "restore_from_manifest",
]
