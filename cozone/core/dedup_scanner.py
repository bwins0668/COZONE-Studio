"""Three-stage exact duplicate large-file scanner (size -> 64KB head/tail -> full SHA-256) with recycle-bin safety."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
from typing import Callable, Iterable

from . import trash as _trash

QUICK_HASH_BYTES = 64 * 1024
DEFAULT_MIN_BYTES = 1 * 1024 * 1024  # 1 MB default threshold


@dataclass(frozen=True)
class DuplicateGroup:
    sha256: str
    size_bytes: int
    files: tuple[Path, ...]  # sorted newest-first; index 0 is kept by default

    @property
    def reclaimable_bytes(self) -> int:
        return max(0, (len(self.files) - 1) * self.size_bytes)

    @property
    def redundant_files(self) -> tuple[Path, ...]:
        return self.files[1:]


def _quick_fingerprint(path: Path, size: int) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        head = fp.read(QUICK_HASH_BYTES)
        h.update(head)
        if size > QUICK_HASH_BYTES:
            fp.seek(max(0, size - QUICK_HASH_BYTES))
            h.update(fp.read(QUICK_HASH_BYTES))
    return h.hexdigest()


def _full_sha256(path: Path, stop=None) -> str | None:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            if stop is not None and (stop() if callable(stop) else stop.is_set()):
                return None
            buf = fp.read(256 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def scan_exact_duplicates(
    root_dir: str | Path,
    *,
    min_bytes: int = DEFAULT_MIN_BYTES,
    stop=None,
    max_files: int = 20000,
) -> tuple[DuplicateGroup, ...]:
    """Find byte-for-byte identical files >= ``min_bytes`` under ``root_dir`` with zero false positives."""
    root = Path(root_dir)
    if not root.is_dir():
        return ()

    # Stage 1: Group regular files by exact byte size
    by_size: dict[int, list[Path]] = {}
    scanned = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        if stop is not None and (stop() if callable(stop) else stop.is_set()):
            return ()
        for fn in filenames:
            if fn.endswith((".part", ".part.json", ".incomplete", ".tmp")):
                continue
            p = Path(dirpath) / fn
            try:
                if p.is_symlink():
                    continue
                sz = p.stat().st_size
            except OSError:
                continue
            scanned += 1
            if scanned > max_files:
                break
            if sz >= min_bytes:
                by_size.setdefault(sz, []).append(p)
        if scanned > max_files:
            break

    # Stage 2: 64KB head+tail quick fingerprint for size-colliding buckets
    by_quick: dict[tuple[int, str], list[Path]] = {}
    for sz, paths in by_size.items():
        if len(paths) < 2:
            continue
        for p in paths:
            if stop is not None and (stop() if callable(stop) else stop.is_set()):
                return ()
            try:
                fp_hash = _quick_fingerprint(p, sz)
            except OSError:
                continue
            by_quick.setdefault((sz, fp_hash), []).append(p)

    # Stage 3: Full SHA-256 verification for quick-hash collisions
    groups: list[DuplicateGroup] = []
    for (sz, _qh), paths in by_quick.items():
        if len(paths) < 2:
            continue
        by_sha: dict[str, list[Path]] = {}
        for p in paths:
            try:
                digest = _full_sha256(p, stop=stop)
            except OSError:
                continue
            if digest is None:
                return ()
            by_sha.setdefault(digest, []).append(p)
        for digest, exact_paths in by_sha.items():
            if len(exact_paths) >= 2:
                # Keep the most recently modified file at index 0
                ordered = tuple(sorted(exact_paths, key=lambda x: x.stat().st_mtime, reverse=True))
                groups.append(DuplicateGroup(sha256=digest, size_bytes=sz, files=ordered))

    groups.sort(key=lambda g: g.reclaimable_bytes, reverse=True)
    return tuple(groups)


def recycle_redundant_duplicates(
    groups: Iterable[DuplicateGroup],
    *,
    trash_fn: Callable[[str], bool] | None = None,
) -> tuple[int, int]:
    """Safely send redundant duplicate copies (keeping index 0 of each group) to Recycle Bin.

    Returns ``(removed_count, reclaimed_bytes)``.
    """
    fn = trash_fn or (lambda path_str: bool(_trash.send_to_trash(path_str)))
    removed = 0
    reclaimed = 0
    for grp in groups:
        for dup in grp.redundant_files:
            if not dup.is_file():
                continue
            try:
                if fn(str(dup)):
                    removed += 1
                    reclaimed += grp.size_bytes
            except Exception:
                continue
    return removed, reclaimed
