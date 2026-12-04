"""已下载内容 → 「导出到文件夹…」 (v0.8) and the background worker shared with 「删除到回收站」.

:func:`export_posts` copies every file of the chosen posts (plus their caption ``.txt``) into a folder,
either keeping the download layout ``<平台>\\<作者>\\`` (the on-disk folder names) or flat.  A target that
already exists is compared first: same size and mtime (``copy2`` keeps it) or same bytes -> skipped as
identical; otherwise the copy goes to ``name (2).ext``, ``name (3).ext`` ... - an existing file is never
overwritten.  Copies are written to ``<name>.ogpart`` and renamed when complete, so a cancel or a crash
never leaves a half file under the real name.  Pure Python (no Qt) - it runs inside :class:`OpWorker`.

:class:`OpWorker` is ``qthreads.FnWorker`` with a ``progress(done, total, name)`` signal: the function gets
``(stop, report)``.  The dialog creates it without a parent and hands it to ``qthreads.release`` in
``shutdown()`` (cancel first) like every other thread it owns.
"""
from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Signal

from ..core.trash import caption_files
from .qthreads import FnWorker

CHUNK = 1024 * 1024
PART_SUFFIX = ".ogpart"


class OpWorker(FnWorker):
    """``fn(stop, report)`` off the GUI thread; ``report(done, total, name)`` -> ``progress`` signal (queued to
    the GUI thread), ``done(result, error)`` at the end."""

    progress = Signal(int, int, str)

    def __init__(self, fn: Callable[[Callable[[], bool], Callable[[int, int, str], None]], object], parent=None):
        super().__init__(lambda stop: fn(stop, self._report), parent)

    def _report(self, done: int, total: int, name: str) -> None:
        self.progress.emit(int(done), int(total), str(name or ""))


# ====================================================================== copying
def _same_file(a: str, b: str, stop: Optional[Callable[[], bool]] = None) -> bool:
    """True when ``b`` already holds the content of ``a`` (size + mtime, else a byte comparison)."""
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    if sa.st_size != sb.st_size:
        return False
    if abs(sa.st_mtime - sb.st_mtime) < 2.0:
        return True
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                if stop is not None and stop():
                    return False
                x, y = fa.read(CHUNK), fb.read(CHUNK)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def _numbered(target: Path, n: int) -> Path:
    return target if n == 1 else target.with_name(f"{target.stem} ({n}){target.suffix}")


def _copy(src: str, dst: Path, stop: Optional[Callable[[], bool]], on_bytes: Callable[[int], None]) -> bool:
    """Chunked copy through ``<dst>.ogpart``; False when cancelled (the part file is removed)."""
    part = dst.with_name(dst.name + PART_SUFFIX)
    ok = False
    try:
        with open(src, "rb") as fi, open(part, "wb") as fo:
            while True:
                if stop is not None and stop():
                    return False
                b = fi.read(CHUNK)
                if not b:
                    break
                fo.write(b)
                on_bytes(len(b))
        shutil.copystat(src, part)
        os.replace(part, dst)
        ok = True
        return True
    finally:
        if not ok:
            try:
                os.remove(part)                 # our own temp file, never a user file
            except OSError:
                pass


def plan_export(lib, item_ids, keep_tree: bool = True) -> list[tuple[str, str, int]]:
    """``[(source path, relative target path, size), ...]`` for every file of the posts and their captions.
    Relative targets are ``<platform folder>\\<author folder>\\<name>`` (``keep_tree``) or ``<name>``."""
    rows = {r["id"]: r for r in lib.items_by_id(item_ids)}
    files = lib.files_of_items(list(rows))
    out: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    for iid, fl in files.items():
        row = rows.get(iid)
        if row is None:
            continue
        folder = Path(row["folder"])
        sub = Path(folder.parent.name or row["platform"] or "_", folder.name or row["author"] or "_")
        media = [f["path"] for f in fl]
        for path, size in [(f["path"], int(f["size"] or 0)) for f in fl] + [(c, -1) for c in caption_files(media)]:
            key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                continue
            seen.add(key)
            name = os.path.basename(path)
            rel = str(sub / name) if keep_tree else name
            if size < 0:
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
            out.append((path, rel, size))
    return out


def export_posts(lib, item_ids, dest: str | os.PathLike, keep_tree: bool = True,
                 stop: Optional[Callable[[], bool]] = None,
                 progress: Optional[Callable[[int, int, str], None]] = None) -> dict:
    """Copy the posts' files (+ captions) under ``dest``.  Returns ``{"copied", "skipped", "bytes",
    "failed": [(path, reason)], "cancelled", "dest", "files"}`` (``bytes`` = bytes written; ``files`` = how
    many files were planned).  ``progress(done_bytes, total_bytes, name)`` (byte based, so one big video
    moves the bar too)."""
    dest_p = Path(dest)
    res = {"copied": 0, "skipped": 0, "bytes": 0, "failed": [], "cancelled": False, "dest": str(dest_p), "files": 0}
    plan = plan_export(lib, item_ids, keep_tree)
    res["files"] = len(plan)
    total = max(1, sum(s for _p, _r, s in plan))
    done = 0
    last = [0]

    def tick(name: str) -> None:
        if progress is not None:
            progress(min(done, total), total, name)

    try:
        dest_p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        res["failed"] = [(str(dest_p), f"无法创建导出目录：{e.strerror or e}")]
        return res
    for src, rel, size in plan:
        if stop is not None and stop():
            res["cancelled"] = True
            break
        name = os.path.basename(src)
        if not os.path.isfile(src):
            res["failed"].append((src, "源文件不存在"))
            done += size
            tick(name)
            continue
        target = dest_p / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            n, skip = 1, False
            while True:
                cand = _numbered(target, n)
                if not cand.exists():
                    target = cand
                    break
                if cand.is_file() and _same_file(src, str(cand), stop):
                    skip = True
                    break
                n += 1
            if skip:
                res["skipped"] += 1
                done += size
                tick(name)
                continue
            start = done

            def on_bytes(k: int, _name=name) -> None:
                nonlocal done
                done += k
                if done - last[0] >= 4 * CHUNK:            # throttle the signal: every 4 MB
                    last[0] = done
                    tick(_name)

            if not _copy(src, target, stop, on_bytes):
                res["cancelled"] = True
                break
            res["copied"] += 1
            res["bytes"] += done - start
            done = start + size                             # the planned size (the file may have grown)
            tick(name)
        except OSError as e:
            res["failed"].append((src, e.strerror or str(e)))
            done += size
            tick(name)
            if e.errno == errno.ENOSPC:
                res["failed"].append((str(dest_p), "磁盘空间不足，导出已停止"))
                break
    return res


def inside(path: str | os.PathLike, root: str | os.PathLike) -> bool:
    """True when ``path`` is ``root`` or below it (case-insensitive on Windows)."""
    try:
        p = os.path.normcase(os.path.abspath(str(path)))
        r = os.path.normcase(os.path.abspath(str(root)))
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


__all__ = ["OpWorker", "export_posts", "plan_export", "inside"]
