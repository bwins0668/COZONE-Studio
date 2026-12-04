"""BT data on disk (v0.14): the ``.incomplete`` layout, sparse files, the 保留空间 check, file errors, the final move
and what the maintenance window lists.  The layout is core/torrent_meta.py's: a torrent downloads below
``<BT 根目录>\\.incomplete\\<ident 前 16 位>`` and, finished, is moved to ``<BT 根目录>\\<名字>`` on the same drive.

* :func:`list_partials` / :func:`task_paths` - G3's 维护 list and 「删除任务和已下载的数据」 (read only);
* :func:`allocated` / :func:`is_sparse` - what a file really takes on the drive (libtorrent writes sparse files: an
  unfinished 20 GB torrent takes only what has arrived);
* :func:`reserve_refusal` - the 保留空间 check: the torrent's remaining bytes + :data:`RESERVE_MARGIN` must fit above
  保留空间; the refusal is ``MediaDownloader``'s text (``RESERVE_TAG``, 「这个文件需要 X GB」), so the scheduler's disk
  gate waits for that much room;
* :func:`file_error` - libtorrent's file errors as this machine's problems (a full disk, a drive that is gone, no
  access) or a plain failure;
* :func:`finish_move` - the move to the final folder (「 (2)」 on a clash, also with a folder that holds the download
  dir), then the ``.parts`` file and the empty ``.incomplete`` folders go;
* :func:`sync_folder` - whether a folder is synced to a cloud (OneDrive ...);
* resume data / metadata files below ``%APPDATA%\\COZONE\\bt`` (written atomically).

Nothing here deletes a user's file: only libtorrent's own ``.parts`` file and empty folders are removed.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Iterable, Mapping, Optional

from ..core import torrent_meta as TM
from ..core.errors import DiskFullError, LocalError, TransientError
from ..core.task_state import GB, RESERVE_TAG, free_space, gb_text, root_available, size_text

_FOLDER_RE = re.compile(r"[0-9a-f]{16}|m[0-9a-f]{15}")       # ident[:16] of a v1 / hybrid or a v2-only torrent
_PARTS_RE = re.compile(r"\.[0-9a-f]{40}\.parts", re.I)        # libtorrent's partial-piece file in the save path
RESERVE_MARGIN = GB             # room above the torrent's remaining bytes (what arrives between two checks, the queue)
MOVE_RETRIES = 20               # a file held open by a scanner: attempts of a rename, 0.5 s apart


# ====================================================================== what a file takes
_GCFS: list = []


def _compressed_size():
    """kernel32's GetCompressedFileSizeW from a kernel32 handle of its own (``use_last_error``: its error code is
    kept for ``ctypes.get_last_error``)."""
    if not _GCFS:
        import ctypes
        from ctypes import wintypes

        fn = ctypes.WinDLL("kernel32", use_last_error=True).GetCompressedFileSizeW
        fn.restype = wintypes.DWORD
        fn.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        _GCFS.append(fn)
    return _GCFS[0]


def allocated(path) -> int:
    """Bytes the file at ``path`` takes on its drive (``GetCompressedFileSizeW``: a sparse file counts only the parts
    that were written); its length elsewhere, 0 when it cannot be read."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            from .bt_safety import long_path

            fn = _compressed_size()
            hi = wintypes.DWORD(0)
            ctypes.set_last_error(0)
            lo = fn(long_path(path), ctypes.byref(hi))
            if lo != 0xFFFFFFFF or ctypes.get_last_error() == 0:
                return (hi.value << 32) | lo
        except (OSError, AttributeError, ValueError):
            pass
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def is_sparse(path) -> bool:
    """The file at ``path`` has the sparse attribute (NTFS)."""
    try:
        return bool(getattr(os.stat(path), "st_file_attributes", 0) & 0x200)
    except OSError:
        return False


def _size(folder: Path) -> tuple[int, int]:
    """(length, bytes on the drive) of the files below ``folder`` (also deeper than 260 characters: libtorrent writes
    a magnet's first blocks under its own, possibly long names)."""
    from .bt_safety import long_path

    total = disk = 0
    for dirpath, _dirs, files in os.walk(long_path(folder)):
        for name in files:
            p = os.path.join(dirpath, name)
            try:
                total += os.stat(p).st_size
            except OSError:
                continue
            disk += allocated(p)
    return total, disk


# ====================================================================== 维护 (G3)
def list_partials(roots: Iterable, live_hashes: Mapping[str, str]) -> list[dict]:
    """The unfinished torrent folders ``<root>\\.incomplete\\<16 hex>`` of every BT root in ``roots`` (the current
    one, ``Settings.bt_skip_dirs``), as ``{"path": str, "hash": str, "size": int, "disk": int, "task_id": str | None}``:
    ``hash`` the torrent's ident when a task of ``live_hashes`` ({ident: task id}, the BT tasks in the list) or a
    state file names it, else the folder's 16 hex digits; ``size`` the length of its files (a sparse file in full),
    ``disk`` what they take on the drive; ``task_id`` None when no task owns it (orphaned).  Sorted by path; a root
    counted twice is listed once."""
    live = {str(k): str(v) for k, v in dict(live_hashes or {}).items() if TM.is_ident(k)}
    by_prefix = {k[:TM.INCOMPLETE_HEX]: k for k in live}
    out, seen = [], set()
    for root in roots or ():
        if not root:
            continue
        base = Path(str(root)) / TM.INCOMPLETE_DIR
        try:
            entries = sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
        except OSError:
            continue
        for folder in entries:
            key = os.path.normcase(os.path.abspath(folder))
            name = folder.name.lower()
            if key in seen or not _FOLDER_RE.fullmatch(name):
                continue
            seen.add(key)
            ident = by_prefix.get(name) or _ident_of_folder(folder) or name
            size, disk = _size(folder)
            out.append({"path": str(folder), "hash": ident, "size": size, "disk": disk,
                        "task_id": live.get(ident)})
    return sorted(out, key=lambda d: d["path"].lower())


def _ident_of_folder(folder: Path) -> str:
    """The ident whose state file pins ``folder`` as its .incomplete folder ('' = none)."""
    want = os.path.normcase(os.path.abspath(folder))
    for ident in TM.state_idents():
        if ident.startswith(folder.name.lower()):
            inc = TM.load_state(ident).get("incomplete")
            if inc and os.path.normcase(os.path.abspath(inc)) == want:
                return ident
    return ""


def task_paths(ident: str) -> list[Path]:
    """What the torrent ``ident`` has on disk: its .incomplete folder (pinned in its state file, else below the root
    pinned there) and its finished file or folder (``final`` in the state file), those that exist.  [] for an ident
    without a state."""
    if not TM.is_ident(ident):
        return []
    st = TM.load_state(ident)
    inc = st.get("incomplete") or (TM.incomplete_dir(st["root"], ident) if st.get("root") else "")
    out = [Path(inc)] if inc and Path(inc).is_dir() else []
    final = final_path(st)
    if final and os.path.lexists(final):
        out.append(Path(final))
    return out


def plain_final(value) -> str:
    """A state's ``final`` when it is one plain name below the root ('' otherwise: a separator, a drive - also a
    drive-relative ``D:x`` -, '.', '..' or a stream name; only a hand-edited state holds such a value, the engine writes
    ``free_name`` of a cleaned name; v0.14 review bt-2)."""
    s = value if isinstance(value, str) else ""
    return s if (s and s not in (".", "..") and ":" not in s and os.path.basename(s) == s) else ""


def final_path(state: Mapping) -> str:
    """The finished torrent's path from its state (``root`` + ``final``), '' when it has none (``plain_final``)."""
    root, final = state.get("root") or "", plain_final(state.get("final"))
    if not root or not final:
        return ""
    return os.path.join(root, final)


# ====================================================================== 保留空间
def reserve_refusal(root, reserve: int, remaining: int, free: Optional[tuple] = None) -> str:
    """'' when the torrent's ``remaining`` bytes plus ``RESERVE_MARGIN`` fit on the drive of ``root`` above
    ``reserve`` (保留空间, bytes; 0 = no check), else the refusal: ``MediaDownloader``'s 保留空间 text, which the
    scheduler reads (``RESERVE_TAG`` and 「这个文件需要 X GB」 = remaining + margin).  ``free``: (free, total) of the
    drive when known (tests); a drive whose numbers cannot be read never stops anything."""
    if not reserve or reserve <= 0:
        return ""
    got = free if free is not None else free_space(root)
    if got is None:
        return ""
    left = max(0, int(remaining or 0))
    need = left + RESERVE_MARGIN
    if got[0] - need >= reserve:
        return ""
    return (f"磁盘空间不足：剩余 {gb_text(got[0])}，这个文件需要 {gb_text(need)}（这个种子还要写 {size_text(left)}，"
            f"另留 1 GB 余量），下载后会{RESERVE_TAG} {gb_text(reserve)}")


# ====================================================================== libtorrent's file errors
# Win32 codes (libtorrent's "system" category on Windows) and errno values ("generic")
_DISK_FULL = {("system", 112), ("system", 39), ("generic", 28)}
_GONE = {("system", c) for c in (3, 15, 21, 53, 55, 67, 483, 1006, 1117, 1167)} | {("generic", 19)}
_DENIED = {("system", c) for c in (5, 19, 32, 33, 1224)} | {("generic", c) for c in (1, 13, 30)}


def file_error(value: int, category: str, path: str, root: str, op: str = ""):
    """The error to stop a torrent with for libtorrent's file error ``value`` of ``category`` ("system" / "generic" /
    ...) on ``path``: a full disk -> ``DiskFullError`` (the scheduler waits for room), the drive of ``root`` gone ->
    ``LocalError`` "root" (it waits for the drive), no access / the file held by another program -> ``LocalError``
    "root" as well (the task waits, then tries again), anything else -> ``TransientError``.  The text never comes from
    the system (its messages are in the ANSI code page)."""
    key = (str(category or ""), int(value or 0))
    name = os.path.basename(str(path or "")) or str(root or "")
    code = f"[WinError {key[1]}]" if key[0] == "system" else f"[Errno {key[1]}]"
    where = f"{op}：{name}" if op else name
    if key in _DISK_FULL:
        return DiskFullError(f"磁盘空间不足：写入失败（{where}，{code}）")
    # (v0.14 review ux_docs-1: the BT folder, which may lie on another drive than the download dir)
    if key in _GONE or not root_available(str(root or "")):
        return LocalError(f"BT 保存位置不可用：{root}（{where}，{code}）", local="root")
    if key in _DENIED:
        return LocalError(f"BT 保存位置不可用：没有写入权限，或者文件被其他程序占用（{where}，{code}）", local="root")
    return TransientError(f"BT 文件读写失败（{where}，{key[0]} {key[1]}）")


# ====================================================================== the final move
def _taken(path: str) -> bool:
    return os.path.lexists(path)


def free_name(root: str, name: str, is_file: bool) -> str:
    """``name``, or 「名字 (2)」, 「名字 (3)」 ... (a file's number before its extension) - the first one nothing below
    ``root`` has (a file, a folder, the download dir when the BT folder holds it)."""
    from .bt_safety import _fit, u16len

    if not _taken(os.path.join(root, name)):
        return name
    n = 2
    while True:
        cand = _fit(name, max(u16len(name), 1) + 8, f" ({n})", is_file)
        if not _taken(os.path.join(root, cand)):
            return cand
        n += 1


def _retry(fn, *args) -> None:
    """``fn(*args)`` (a rename), tried again for a while when the file is held (a virus scanner, the index)."""
    for i in range(MOVE_RETRIES):
        try:
            fn(*args)
            return
        except PermissionError:
            if i == MOVE_RETRIES - 1:
                raise
            time.sleep(0.5)


def _files_below(top: str) -> set:
    out = set()
    for dirpath, _dirs, files in os.walk(top):
        for name in files:
            out.add(os.path.normcase(os.path.relpath(os.path.join(dirpath, name), top)))
    return out


def finish_move(incomplete: str, root: str, rels: list, final_top: str) -> list[str]:
    """Move a finished torrent from its save folder ``incomplete`` to ``root``: ``rels`` are its wanted files (layout
    paths, all below one first component), ``final_top`` the free name that first component gets below ``root``
    (:func:`free_name`, chosen and saved by the caller before).  When the save folder holds exactly those files the
    whole first component is renamed at once; else file by file (a file of a deselected one stays where it is, a
    file already moved by an earlier attempt is left alone, a name taken by a file that is not ours gets 「 (2)」).
    Then libtorrent's ``.parts`` file and the empty folders of ``incomplete`` (and ``.incomplete``) go.  Returns the
    final path of every file in ``rels``' order."""
    rels = [str(r) for r in rels]
    if not rels:
        cleanup_incomplete(incomplete)
        return []
    top = Path(rels[0]).parts[0]
    src_top, dst_top = os.path.join(incomplete, top), os.path.join(root, final_top)
    single = len(rels) == 1 and len(Path(rels[0]).parts) == 1
    out = [os.path.join(dst_top, *Path(r).parts[1:]) for r in rels]
    os.makedirs(root, exist_ok=True)
    if single:
        if os.path.lexists(src_top):
            if os.path.lexists(dst_top):
                # (another file has the name now - one the user put there, or a changed copy: never overwritten)
                dst_top = out[0] = os.path.join(root, free_name(root, final_top, True))
            _retry(os.rename, src_top, dst_top)
    elif not os.path.lexists(dst_top) and os.path.isdir(src_top) \
            and _files_below(src_top) == {os.path.normcase(os.path.join(*Path(r).parts[1:])) for r in rels}:
        _retry(os.rename, src_top, dst_top)
    else:
        for i, rel in enumerate(rels):
            src = os.path.join(incomplete, rel)
            if not os.path.lexists(src):
                continue                                    # (moved by an earlier attempt)
            dst = out[i]
            if os.path.lexists(dst):
                parent = os.path.dirname(dst)
                dst = out[i] = os.path.join(parent, free_name(parent, os.path.basename(dst), True))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _retry(os.rename, src, dst)
    cleanup_incomplete(incomplete)
    return out


def leftover(incomplete: str) -> tuple[int, int]:
    """(files, bytes on the drive) still below a finished torrent's save folder after the move: what was fetched of
    files deselected after they had started (libtorrent goes on using a file that exists; only a file that never
    started keeps its pieces in the .parts file).  Never removed here: 维护 lists them."""
    from .bt_safety import long_path

    n = disk = 0
    if not os.path.isdir(incomplete):
        return 0, 0
    for dirpath, _dirs, files in os.walk(long_path(incomplete)):
        for name in files:
            n += 1
            disk += allocated(os.path.join(dirpath, name))
    return n, disk


def cleanup_incomplete(incomplete: str) -> list[str]:
    """After the move: libtorrent's ``.<hash>.parts`` file in ``incomplete`` goes, then every empty folder below it,
    ``incomplete`` itself and the ``.incomplete`` folder when they are empty.  Any other file stays.  Returns what was
    removed."""
    gone: list[str] = []
    if not os.path.isdir(incomplete):
        return gone
    try:
        names = os.listdir(incomplete)
    except OSError:
        names = []
    from .bt_safety import long_path

    for n in names:
        p = os.path.join(incomplete, n)
        if _PARTS_RE.fullmatch(n) and os.path.isfile(long_path(p)):
            try:
                os.remove(long_path(p))                    # (below a long BT root its name passes 260 characters)
                gone.append(p)
            except OSError:
                pass
    for dirpath, _dirs, _files in sorted(os.walk(incomplete), key=lambda t: -len(t[0])):
        try:
            os.rmdir(dirpath)                              # (only an empty folder can be removed)
            gone.append(dirpath)
        except OSError:
            pass
    parent = os.path.dirname(os.path.abspath(incomplete))
    if os.path.basename(parent) == TM.INCOMPLETE_DIR:
        try:
            os.rmdir(parent)
            gone.append(parent)
        except OSError:
            pass
    return gone


# ====================================================================== synced folders
_SYNC_ENV = (("OneDrive", "OneDrive"), ("OneDriveConsumer", "OneDrive"), ("OneDriveCommercial", "OneDrive"))
_SYNC_NAMES = ((re.compile(r"onedrive( - .+)?", re.I), "OneDrive"), (re.compile(r"dropbox( \(.+\))?", re.I), "Dropbox"),
               (re.compile(r"google ?drive|my drive|我的云端硬盘", re.I), "Google Drive"),
               (re.compile(r"icloud ?drive", re.I), "iCloud"), (re.compile(r"我的坚果云|nutstore", re.I), "坚果云"))
# a cloud files provider's placeholders and folders (OneDrive, Dropbox, iCloud on Windows 10+)
_CLOUD_ATTRS = 0x00040000 | 0x00080000 | 0x00100000 | 0x00400000
SYNC_ANY = "同步文件夹"         # sync_folder of a folder only its cloud files attributes give away (no service name)


def sync_service(path, environ: Optional[Mapping[str, str]] = None) -> str:
    """The cloud service whose folder holds ``path`` by its path alone ('' = none known): the OneDrive folders of the
    environment, a folder named like a service.  Nothing on the disk is read (the settings dialog asks on every key
    press; :func:`sync_folder` looks at the attributes as well)."""
    env = os.environ if environ is None else environ
    try:
        full = os.path.abspath(str(path or "."))
    except (TypeError, ValueError):
        return ""
    p = os.path.normcase(full)
    for var, service in _SYNC_ENV:
        base = str(env.get(var) or "").strip()
        if base:
            b = os.path.normcase(os.path.abspath(base))
            try:
                if os.path.commonpath([p, b]) == b:
                    return service
            except ValueError:
                pass
    for part in Path(full).parts[1:]:
        for pat, service in _SYNC_NAMES:
            if pat.fullmatch(part.strip()):
                return service
    return ""


def sync_folder(path, environ: Optional[Mapping[str, str]] = None) -> str:
    """The cloud service ``path`` is synced by ('OneDrive', 'Dropbox', 'Google Drive', 'iCloud', '坚果云', or
    ``SYNC_ANY`` 「同步文件夹」 for another cloud files provider), '' when none: inside a OneDrive folder of the
    environment, a folder named like one of these services, or a folder carrying the cloud files attributes.  Only
    names and attributes are read."""
    named = sync_service(path, environ)
    if named:
        return named
    q = Path(os.path.abspath(str(path or ".")))
    for _ in range(64):
        try:
            if q.exists():
                if getattr(os.stat(q), "st_file_attributes", 0) & _CLOUD_ATTRS:
                    return SYNC_ANY
        except OSError:
            pass
        if q.parent == q:
            break
        q = q.parent
    return ""


# ====================================================================== %APPDATA%\COZONE\bt files
def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        from ..core.durable import fsync_replace
        fsync_replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_resume(ident: str, data: bytes) -> None:
    """libtorrent's resume data of the torrent ``ident`` (``bt\\resume\\<ident>.fastresume``), written atomically."""
    _write_atomic(TM.resume_path(ident), bytes(data))


def load_resume(ident: str) -> bytes:
    """The saved resume data of ``ident``, b'' when there is none (or it cannot be read)."""
    try:
        p = TM._app_bt(TM.RESUME_DIR) / f"{TM._checked(ident)}.fastresume"         # (reading creates nothing)
        return p.read_bytes() if p.is_file() else b""
    except (OSError, ValueError):
        return b""


def drop_resume(ident: str) -> None:
    """The torrent is finished: its resume data goes."""
    try:
        (TM._app_bt(TM.RESUME_DIR) / f"{TM._checked(ident)}.fastresume").unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def load_torrent_file(ident: str, path: str = "") -> bytes:
    """The .torrent of ``ident``: ``path`` (``options.bt['torrent']``) when it is that torrent's, else
    ``bt\\torrents\\<ident>.torrent`` (a dropped file, or the metadata a magnet fetched); b'' when there is none."""
    for p in [path] if path else []:
        try:
            data = Path(p).read_bytes() if Path(p).is_file() and Path(p).stat().st_size <= TM.MAX_TORRENT else b""
            if data and TM.read_torrent(data).ident == ident:
                return data
        except (OSError, ValueError):
            pass
    try:
        p = TM._app_bt(TM.TORRENTS_DIR) / f"{TM._checked(ident)}.torrent"
        return p.read_bytes() if p.is_file() and p.stat().st_size <= TM.MAX_TORRENT else b""
    except (OSError, ValueError):
        return b""


def store_metadata(ident: str, info_dict: bytes) -> bytes:
    """Keep a magnet's metadata (the info dict libtorrent fetched, its bytes as they are) as
    ``bt\\torrents\\<ident>.torrent``: the next start and G3's 「选择文件…」 read it.  Returns the file's bytes."""
    data = b"d4:info" + bytes(info_dict) + b"e"
    p = TM.torrent_path(ident)
    try:
        same = p.is_file() and p.read_bytes() == data
    except OSError:
        same = False
    if not same:
        _write_atomic(p, data)
    return data
