"""Library gallery virtual model and thumbnail card delegate."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPointF, QRect, QRectF, QSize, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QAbstractItemView, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from ...core.library import author_label, kind_of
from ..library_presentation import _fmt_date, _label_platform, tag_list, thumb_source, type_badge
from ..qthreads import FnWorker, disconnect_all, release
from ..task_model import fmt_bytes
from ..thumbs import ThumbLoader, cache_dir, find_ffmpeg, read_image_scaled
from .motion import motion_enabled
from .theme import mono_font, platform_accent, studio_theme
from .widgets import _bind_theme_changed, paint_checkbox_indicator

try:
    from .section_kit import is_qt_valid as _is_qt_valid
except ImportError:
    def _is_qt_valid(obj: object) -> bool:
        if obj is None:
            return False
        try:
            from shiboken6 import isValid

            return bool(isValid(obj))
        except (ImportError, TypeError):
            return True

try:
    from .theme import (
        ensure_wcag_contrast as _theme_ensure_wcag_contrast,
        relative_luminance as _theme_relative_luminance,
        srgb_channel_to_linear as _theme_srgb_channel,
        wcag_contrast_ratio as _theme_wcag_contrast_ratio,
    )
except ImportError:
    _theme_ensure_wcag_contrast = None
    _theme_relative_luminance = None
    _theme_srgb_channel = None
    _theme_wcag_contrast_ratio = None


_PAGE_SIZE = 160
_TILE_W = 196
_TILE_IMG_H = 148
_TILE_H = 212
_ROLE_ROW = Qt.UserRole
_ROLE_THUMB_STATE = Qt.UserRole + 1
_ROLE_FILE_EXISTS = Qt.UserRole + 2
_FIRST_SCREEN_ROWS = 24
_DEFERRED_REQ_BATCH = 12
_EXISTS_PROBE_BATCH = 64
_EXISTS_CACHE_MAX = 2048
_EXISTS_CACHE_TTL_SEC = 30.0
_FRAME_PIX_BUDGET = 12
_FRAME_BUDGET_MS = 4.0
WINDOWS_CREATE_NO_WINDOW = 0x08000000


def _subprocess_creationflags(platform: str | None = None, extra_flags: int = 0) -> int:
    """Return subprocess creationflags injecting CREATE_NO_WINDOW (0x08000000) on Windows."""
    plat = sys.platform if platform is None else str(platform)
    flags = int(extra_flags or 0)
    if plat == "win32":
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", WINDOWS_CREATE_NO_WINDOW)) | WINDOWS_CREATE_NO_WINDOW
    return flags


def probe_video_duration_ffprobe(
    video_path: str | os.PathLike,
    *,
    ffprobe_exe: str | None = None,
    timeout: float = 8.0,
    platform: str | None = None,
) -> float:
    """Probe video duration in seconds via ffprobe without flashing a console window on Windows."""
    src = str(video_path or "").strip()
    if not src:
        return 0.0
    exe = ffprobe_exe or shutil.which("ffprobe")
    if not exe:
        return 0.0
    cmd = [
        exe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        src,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=max(0.5, float(timeout)),
            creationflags=_subprocess_creationflags(platform),
        )
    except (OSError, subprocess.SubprocessError):
        return 0.0
    if proc.returncode != 0:
        return 0.0
    try:
        val = float((proc.stdout or "").strip().splitlines()[0])
    except (IndexError, TypeError, ValueError):
        return 0.0
    return val if math.isfinite(val) and val > 0.0 else 0.0


def extract_video_thumbnail_ffmpeg(
    video_path: str | os.PathLike,
    out_path: str | os.PathLike | None = None,
    *,
    long_side: int = 220,
    ffmpeg_exe: str | None = None,
    ffprobe_exe: str | None = None,
    timeout: float = 15.0,
    platform: str | None = None,
) -> QImage | None:
    """Extract one scaled representative video frame via ffmpeg/ffprobe with Windows CREATE_NO_WINDOW."""
    src = str(video_path or "").strip()
    if not src:
        return None
    exe = ffmpeg_exe or shutil.which("ffmpeg") or find_ffmpeg()
    if not exe:
        return None
    dur = probe_video_duration_ffprobe(src, ffprobe_exe=ffprobe_exe, timeout=min(5.0, timeout), platform=platform)
    seeks = ("0",) if (0.0 < dur < 1.2) else ("1", "0")
    side = max(64, int(long_side or 220))
    vf = f"scale=w={side}:h={side}:force_original_aspect_ratio=decrease"
    owned_tmp = out_path is None
    if out_path is not None:
        tmp_jpg = Path(out_path)
    else:
        tmp_jpg = cache_dir() / f"s07_vthumb_{os.getpid()}_{threading.get_ident()}.jpg"
    try:
        for ss in seeks:
            cmd = [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-ss",
                ss,
                "-i",
                src,
                "-frames:v",
                "1",
                "-an",
                "-vf",
                vf,
                "-q:v",
                "4",
                "-f",
                "image2",
                str(tmp_jpg),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=max(0.5, float(timeout)),
                    creationflags=_subprocess_creationflags(platform),
                )
            except (OSError, subprocess.SubprocessError):
                return None
            if proc.returncode == 0 and tmp_jpg.is_file() and tmp_jpg.stat().st_size > 0:
                img = read_image_scaled(tmp_jpg, side)
                if img is not None and not img.isNull():
                    return img
            if owned_tmp:
                try:
                    tmp_jpg.unlink(missing_ok=True)
                except OSError:
                    pass
    finally:
        if owned_tmp:
            try:
                tmp_jpg.unlink(missing_ok=True)
            except OSError:
                pass
    return None


def _reveal_file_or_folder(path: str) -> bool:
    p = os.path.normpath(str(path or ""))
    if not p:
        return False
    if sys.platform == "win32" and os.path.isfile(p):
        try:
            exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "explorer.exe")
            subprocess.Popen(
                f'"{exe}" /select,"{p}"',
                creationflags=_subprocess_creationflags(),
            )
            return True
        except OSError:
            pass
    folder = p if os.path.isdir(p) else os.path.dirname(p)
    if folder and os.path.isdir(folder):
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        return True
    return False


class StudioLibraryModel(QAbstractListModel):
    """Virtual paged model over Library rows with async ThumbLoader integration."""

    more_requested = Signal()

    def __init__(self, loader: ThumbLoader, parent: QWidget | None = None):
        super().__init__(parent)
        self._loader = loader
        self._loader.ready.connect(self._on_thumb_ready)
        self.rows: list[dict] = []
        self._id_to_row: dict[int, int] = {}
        self._pix: dict[str, QPixmap] = {}
        self._pix_loaded_at: dict[str, float] = {}
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._has_more = False
        self._visible_range: tuple[int, int] = (0, _FIRST_SCREEN_ROWS - 1)
        self._defer_all_requests: bool = False
        self._frame_req_sent: int = 0
        self._frame_req_ts: float = 0.0
        self._deferred_requests: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._ready_queue: OrderedDict[str, object] = OrderedDict()
        self._dirty_thumb_rows: set[int] = set()
        self._frame_pix_converted: int = 0
        self._frame_pix_ts: float = 0.0
        self._ffmpeg_exe: str | None = None
        self._ffprobe_exe: str | None = None
        self._ffmpeg_retried: set[str] = set()
        self._fallback_workers: list[FnWorker] = []
        self._exists_cache: OrderedDict[str, tuple[bool, float]] = OrderedDict()
        self._exists_cache_max: int = _EXISTS_CACHE_MAX
        self._exists_cache_ttl: float = _EXISTS_CACHE_TTL_SEC
        self._exists_pending: set[str] = set()
        self._exists_queue: OrderedDict[str, None] = OrderedDict()
        self._exists_workers: list[FnWorker] = []
        self.batched_data_changed_emits: int = 0
        self.deferred_request_count: int = 0

        self._defer_req_timer = QTimer(self)
        self._defer_req_timer.setInterval(16)
        self._defer_req_timer.timeout.connect(self._flush_deferred_requests)

        self._thumb_batch_timer = QTimer(self)
        self._thumb_batch_timer.setInterval(16)
        self._thumb_batch_timer.timeout.connect(self._flush_ready_thumbs_frame)

        self._exists_probe_timer = QTimer(self)
        self._exists_probe_timer.setSingleShot(True)
        self._exists_probe_timer.setInterval(32)
        self._exists_probe_timer.timeout.connect(self._dispatch_exists_probe_batch)

    def _cancel_worker_list(self, workers: list[FnWorker]) -> None:
        active = list(workers)
        workers.clear()
        for wk in active:
            try:
                wk.cancel()
            except Exception:
                pass
            try:
                disconnect_all(wk.done)
            except Exception:
                pass
            try:
                release(wk)
            except Exception:
                pass

    def _cancel_fallback_workers(self) -> None:
        self._cancel_worker_list(self._fallback_workers)

    def _reset_async_queues(self) -> None:
        self._deferred_requests.clear()
        self._ready_queue.clear()
        self._dirty_thumb_rows.clear()
        self._ffmpeg_retried.clear()
        self._exists_queue.clear()
        self._exists_pending.clear()
        self._frame_req_sent = 0
        self._frame_pix_converted = 0
        if self._defer_req_timer.isActive():
            self._defer_req_timer.stop()
        if self._thumb_batch_timer.isActive():
            self._thumb_batch_timer.stop()
        if self._exists_probe_timer.isActive():
            self._exists_probe_timer.stop()
        self._cancel_fallback_workers()
        self._cancel_worker_list(self._exists_workers)

    def shutdown(self) -> None:
        self._reset_async_queues()

    def set_visible_row_range(self, first_row: int, last_row: int, *, overscan: int = 8) -> None:
        """Update first-screen / viewport row range so visible thumbnails are prioritized."""
        lo = max(0, int(first_row) - max(0, int(overscan)))
        hi = max(lo, int(last_row) + max(0, int(overscan)))
        self._visible_range = (lo, hi)
        if not self._defer_all_requests and self._deferred_requests and not self._defer_req_timer.isActive():
            self._defer_req_timer.start()

    def set_defer_thumb_requests(self, defer: bool) -> None:
        """Defer non-urgent ThumbLoader dispatch during synchronous showEvent / hidden state."""
        self._defer_all_requests = bool(defer)
        if self._defer_all_requests:
            if self._defer_req_timer.isActive():
                self._defer_req_timer.stop()
            if self._exists_probe_timer.isActive():
                self._exists_probe_timer.stop()
        else:
            if self._deferred_requests and not self._defer_req_timer.isActive():
                self._defer_req_timer.start()
            if self._exists_queue and not self._exists_probe_timer.isActive():
                self._exists_probe_timer.start()

    def cached_file_exists(self, path: str, *, schedule_probe: bool = False) -> bool | None:
        """Return cached local-file existence without performing any synchronous filesystem I/O."""
        key = str(path or "").strip()
        if not key:
            return None
        now = time.monotonic()
        hit = self._exists_cache.get(key)
        if hit is not None:
            exists, ts = hit
            if (now - ts) <= self._exists_cache_ttl:
                self._exists_cache.move_to_end(key)
                return exists
        if schedule_probe and not self._defer_all_requests and key not in self._exists_pending:
            if key not in self._exists_queue:
                self._exists_queue[key] = None
            if not self._exists_probe_timer.isActive():
                self._exists_probe_timer.start()
        return None

    def set_file_exists_cached(self, path: str, exists: bool) -> None:
        """Record a probed local-file existence result in the bounded LRU cache."""
        key = str(path or "").strip()
        if not key:
            return
        self._exists_cache[key] = (bool(exists), time.monotonic())
        self._exists_cache.move_to_end(key)
        while len(self._exists_cache) > self._exists_cache_max:
            self._exists_cache.popitem(last=False)

    def invalidate_exists_cache(self, paths=None) -> None:
        """Invalidate cached existence entries (all or selected paths) after cleanup/rescan/rename."""
        if paths is None:
            self._exists_cache.clear()
            self._exists_queue.clear()
            return
        for raw in paths:
            k = str(raw or "").strip()
            if k:
                self._exists_cache.pop(k, None)
                self._exists_queue.pop(k, None)

    def probe_visible_existence_async(self) -> int:
        """Queue uncached visible rows for off-paint-path background existence verification."""
        if self._defer_all_requests or not self.rows:
            return 0
        lo, hi = self._visible_range
        start = max(0, min(lo, len(self.rows) - 1))
        end = max(start, min(hi, len(self.rows) - 1))
        queued = 0
        for row_idx in range(start, end + 1):
            p = str(self.rows[row_idx].get("first_file") or "").strip()
            if not p or p in self._exists_pending or p in self._exists_queue:
                continue
            if self.cached_file_exists(p, schedule_probe=False) is None:
                self._exists_queue[p] = None
                queued += 1
        if self._exists_queue and not self._exists_probe_timer.isActive():
            self._exists_probe_timer.start()
        return queued

    def _dispatch_exists_probe_batch(self) -> None:
        if self._defer_all_requests or not self._exists_queue:
            return
        batch: list[str] = []
        while self._exists_queue and len(batch) < _EXISTS_PROBE_BATCH:
            p, _ = self._exists_queue.popitem(last=False)
            if p not in self._exists_pending:
                self._exists_pending.add(p)
                batch.append(p)
        if not batch:
            return

        def _work(stop):
            results: list[tuple[str, bool]] = []
            for p in batch:
                if stop():
                    break
                try:
                    ok = bool(os.path.exists(p))
                except OSError:
                    ok = False
                results.append((p, ok))
            return results

        wk = FnWorker(_work, abandon=True)
        self._exists_workers.append(wk)
        wk.done.connect(
            lambda res, _err, paths=batch, w=wk: self._on_exists_probe_done(paths, res, w),
            Qt.QueuedConnection,
        )
        wk.start()

    def _on_exists_probe_done(self, batch: list[str], result: object, wk: FnWorker) -> None:
        if wk in self._exists_workers:
            self._exists_workers.remove(wk)
        release(wk)
        for p in batch:
            self._exists_pending.discard(p)
        if not _is_qt_valid(self):
            return
        changed_paths: set[str] = set()
        if isinstance(result, list):
            for p, ok in result:
                prev = self._exists_cache.get(p)
                prev_val = prev[0] if prev is not None else None
                self.set_file_exists_cached(p, ok)
                if prev_val is not bool(ok) and (not ok or prev_val is False):
                    changed_paths.add(p)
        if changed_paths and self.rows:
            dirty_rows = [
                idx
                for idx, row in enumerate(self.rows)
                if str(row.get("first_file") or "").strip() in changed_paths
            ]
            if dirty_rows:
                roles = [_ROLE_FILE_EXISTS]
                run_start = run_end = dirty_rows[0]
                for row_idx in dirty_rows[1:]:
                    if row_idx <= run_end + 2:
                        run_end = row_idx
                    else:
                        self.dataChanged.emit(self.index(run_start, 0), self.index(run_end, 0), roles)
                        run_start = run_end = row_idx
                self.dataChanged.emit(self.index(run_start, 0), self.index(run_end, 0), roles)
        if self._exists_queue and not self._defer_all_requests and not self._exists_probe_timer.isActive():
            self._exists_probe_timer.start()

    def _rebuild_id_index(self) -> None:
        self._id_to_row = {int(r.get("id") or 0): i for i, r in enumerate(self.rows)}

    def reset_rows(self, rows: list[dict], *, has_more: bool = False) -> None:
        self.beginResetModel()
        self.rows = list(rows or [])
        self._rebuild_id_index()
        self._has_more = bool(has_more)
        self._loader.cancel_all()
        self._pending.clear()
        self._reset_async_queues()
        self.endResetModel()

    def sync_rows(self, rows: list[dict], *, has_more: bool = False) -> bool:
        """Incrementally sync library rows without discarding loaded thumbs or scroll position when IDs match."""
        items = list(rows or [])
        old_ids = [int(r.get("id") or 0) for r in self.rows]
        new_ids = [int(r.get("id") or 0) for r in items]
        if old_ids == new_ids:
            self._has_more = bool(has_more)
            changed_start: int | None = None
            for i, (old_r, new_r) in enumerate(zip(self.rows, items)):
                if old_r != new_r:
                    self.rows[i] = new_r
                    if changed_start is None:
                        changed_start = i
                elif changed_start is not None:
                    self.dataChanged.emit(self.index(changed_start, 0), self.index(i - 1, 0))
                    changed_start = None
            if changed_start is not None and items:
                self.dataChanged.emit(self.index(changed_start, 0), self.index(len(items) - 1, 0))
            return False
        if old_ids and len(new_ids) > len(old_ids) and new_ids[: len(old_ids)] == old_ids:
            for i in range(len(old_ids)):
                if self.rows[i] != items[i]:
                    self.rows[i] = items[i]
                    mi = self.index(i, 0)
                    self.dataChanged.emit(mi, mi)
            self.append_rows(items[len(old_ids) :], has_more=has_more)
            return False
        self.reset_rows(items, has_more=has_more)
        return True

    def append_rows(self, rows: list[dict], *, has_more: bool = False) -> None:
        items = list(rows or [])
        self._has_more = bool(has_more)
        if not items:
            return
        start = len(self.rows)
        self.beginInsertRows(QModelIndex(), start, start + len(items) - 1)
        self.rows.extend(items)
        for offset, row in enumerate(items):
            self._id_to_row[int(row.get("id") or 0)] = start + offset
        self.endInsertRows()

    def notify_ids(self, item_ids: set[int]) -> None:
        if not item_ids:
            return
        if len(self._id_to_row) == len(self.rows):
            for iid in item_ids:
                idx = self.index_of_id(int(iid))
                if idx >= 0:
                    mi = self.index(idx, 0)
                    self.dataChanged.emit(mi, mi)
            return
        for idx, row in enumerate(self.rows):
            if int(row.get("id") or 0) in item_ids:
                mi = self.index(idx, 0)
                self.dataChanged.emit(mi, mi)

    def clear_cache(self) -> None:
        self._pix.clear()
        self._pix_loaded_at.clear()
        self._pending.clear()
        self._failed.clear()
        self._exists_cache.clear()
        self._reset_async_queues()

    def canFetchMore(self, parent: QModelIndex = QModelIndex()) -> bool:
        if parent.isValid():
            return False
        return self._has_more

    def fetchMore(self, parent: QModelIndex = QModelIndex()) -> None:
        if parent.isValid() or not self._has_more:
            return
        self._has_more = False
        self.more_requested.emit()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def row_at(self, row_idx: int) -> dict | None:
        if 0 <= row_idx < len(self.rows):
            return self.rows[row_idx]
        return None

    def index_of_id(self, item_id: int) -> int:
        target = int(item_id)
        idx = self._id_to_row.get(target)
        if idx is not None and 0 <= idx < len(self.rows):
            if int(self.rows[idx].get("id") or 0) == target:
                return idx
        self._rebuild_id_index()
        return self._id_to_row.get(target, -1)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        r = self.rows[index.row()]
        if role == _ROLE_ROW:
            return r
        if role == Qt.DisplayRole:
            return r.get("caption") or author_label(r) or r.get("work_id") or ""
        if role == Qt.DecorationRole:
            key = str(r.get("id") or "")
            if key in self._pix:
                return self._pix[key]
            src = thumb_source(r)
            if src and key not in self._pending and key not in self._failed:
                row_idx = index.row()
                lo, hi = self._visible_range
                now = time.perf_counter()
                if (now - self._frame_req_ts) >= 0.016:
                    self._frame_req_ts = now
                    self._frame_req_sent = 0
                in_first_screen = lo <= row_idx <= hi
                self._pending.add(key)
                if not self._defer_all_requests and in_first_screen and self._frame_req_sent < _FIRST_SCREEN_ROWS:
                    self._frame_req_sent += 1
                    self._loader.request(key, src)
                else:
                    self._deferred_requests[key] = (src, row_idx)
                    self.deferred_request_count += 1
                    if not self._defer_all_requests and not self._defer_req_timer.isActive():
                        self._defer_req_timer.start()
            return None
        if role == _ROLE_THUMB_STATE:
            key = str(r.get("id") or "")
            if key in self._pix:
                return "ok"
            if key in self._pending:
                return "pending"
            if key in self._failed:
                return "failed"
            return "none"
        if role == _ROLE_FILE_EXISTS:
            return self.cached_file_exists(
                str(r.get("first_file") or ""),
                schedule_probe=not self._defer_all_requests,
            )
        if role == Qt.ToolTipRole:
            author = author_label(r)
            plat = _label_platform(r.get("platform") or "")
            dt = _fmt_date(r.get("date") or "")
            cap = (r.get("caption") or "")[:180]
            return "\n".join(x for x in (f"{plat} · {author} · {dt}", cap) if x)
        return None

    def _flush_deferred_requests(self) -> None:
        if self._defer_all_requests or not self._deferred_requests:
            if not self._deferred_requests and self._defer_req_timer.isActive():
                self._defer_req_timer.stop()
            return
        t0 = time.perf_counter()
        lo, hi = self._visible_range
        center = (lo + hi) * 0.5
        ranked_keys = sorted(
            self._deferred_requests.keys(),
            key=lambda k: (
                0 if (lo <= self._deferred_requests[k][1] <= hi) else 1,
                abs(self._deferred_requests[k][1] - center),
            ),
        )
        sent = 0
        for key in ranked_keys:
            if sent >= _DEFERRED_REQ_BATCH or (time.perf_counter() - t0) * 1000.0 >= 2.5:
                break
            entry = self._deferred_requests.pop(key, None)
            if entry is None:
                continue
            src, _row_idx = entry
            if key in self._pix or key in self._failed:
                self._pending.discard(key)
                continue
            self._loader.request(key, src)
            sent += 1
        if not self._deferred_requests and self._defer_req_timer.isActive():
            self._defer_req_timer.stop()

    def _maybe_start_ffmpeg_fallback(self, key: str) -> bool:
        if key in self._ffmpeg_retried:
            return False
        try:
            idx = self.index_of_id(int(key))
        except ValueError:
            return False
        row = self.row_at(idx)
        if not isinstance(row, dict):
            return False
        src = thumb_source(row)
        if not src or kind_of(src) != "video":
            return False
        if self.cached_file_exists(src, schedule_probe=False) is False:
            return False
        if find_ffmpeg() is not None and self._ffmpeg_exe is None:
            return False
        eff_ffmpeg = self._ffmpeg_exe or shutil.which("ffmpeg")
        if not eff_ffmpeg:
            return False
        self._ffmpeg_retried.add(key)
        self._pending.add(key)
        side = int(getattr(self._loader, "long_side", 220) or 220)
        eff_ffprobe = self._ffprobe_exe

        def _work(stop):
            if stop() or not os.path.isfile(src):
                return None
            return extract_video_thumbnail_ffmpeg(
                src,
                long_side=side,
                ffmpeg_exe=eff_ffmpeg,
                ffprobe_exe=eff_ffprobe,
            )

        fb_wk = FnWorker(_work, abandon=True)
        self._fallback_workers.append(fb_wk)
        fb_wk.done.connect(
            lambda res, _err, k=key, wk=fb_wk: self._on_fallback_thumb_done(k, res, wk),
            Qt.QueuedConnection,
        )
        fb_wk.start()
        return True

    def _on_fallback_thumb_done(self, key: str, img: object, fb_wk: FnWorker) -> None:
        if fb_wk in self._fallback_workers:
            self._fallback_workers.remove(fb_wk)
        release(fb_wk)
        self._on_thumb_ready(key, img)

    def _ingest_one_thumb(self, key: str, image: object) -> None:
        self._pending.discard(key)
        self._deferred_requests.pop(key, None)
        if isinstance(image, QImage) and not image.isNull():
            self._failed.discard(key)
            self._pix[key] = QPixmap.fromImage(image)
            self._pix_loaded_at[key] = time.perf_counter()
            if len(self._pix) > 500:
                oldest = next(iter(self._pix))
                if oldest != key:
                    self._pix.pop(oldest, None)
                    self._pix_loaded_at.pop(oldest, None)
        else:
            if self._maybe_start_ffmpeg_fallback(key):
                return
            self._failed.add(key)
        try:
            idx = self.index_of_id(int(key))
        except ValueError:
            idx = -1
        if idx >= 0:
            self._dirty_thumb_rows.add(idx)

    def _emit_coalesced_thumb_changes(self) -> None:
        if not self._dirty_thumb_rows or not self.rows:
            self._dirty_thumb_rows.clear()
            return
        max_idx = len(self.rows) - 1
        valid_rows = sorted(r for r in self._dirty_thumb_rows if 0 <= r <= max_idx)
        self._dirty_thumb_rows.clear()
        if not valid_rows:
            return
        roles = [Qt.DecorationRole, _ROLE_THUMB_STATE]
        run_start = valid_rows[0]
        run_end = valid_rows[0]
        for row_idx in valid_rows[1:]:
            if row_idx <= run_end + 2:
                run_end = row_idx
            else:
                self.batched_data_changed_emits += 1
                self.dataChanged.emit(self.index(run_start, 0), self.index(run_end, 0), roles)
                run_start = run_end = row_idx
        self.batched_data_changed_emits += 1
        self.dataChanged.emit(self.index(run_start, 0), self.index(run_end, 0), roles)

    def _flush_ready_thumbs_frame(self) -> None:
        t0 = time.perf_counter()
        if self._ready_queue:
            lo, hi = self._visible_range
            prioritized: list[str] = []
            deferred_tail: list[str] = []
            for k in self._ready_queue.keys():
                try:
                    r_idx = self.index_of_id(int(k))
                except ValueError:
                    r_idx = -1
                if lo <= r_idx <= hi:
                    prioritized.append(k)
                else:
                    deferred_tail.append(k)
            converted = 0
            for key in prioritized + deferred_tail:
                if converted >= _FRAME_PIX_BUDGET or (time.perf_counter() - t0) * 1000.0 >= _FRAME_BUDGET_MS:
                    break
                image = self._ready_queue.pop(key, None)
                self._ingest_one_thumb(key, image)
                converted += 1
        self._emit_coalesced_thumb_changes()
        if not self._ready_queue and not self._dirty_thumb_rows and self._thumb_batch_timer.isActive():
            self._thumb_batch_timer.stop()

    def _on_thumb_ready(self, key: str, image: object) -> None:
        now = time.perf_counter()
        if (now - self._frame_pix_ts) >= 0.016:
            self._frame_pix_ts = now
            self._frame_pix_converted = 0
        if not self._ready_queue and self._frame_pix_converted < _FRAME_PIX_BUDGET:
            t0 = time.perf_counter()
            self._ingest_one_thumb(key, image)
            self._frame_pix_converted += 1
            if (time.perf_counter() - t0) * 1000.0 >= _FRAME_BUDGET_MS:
                self._frame_pix_converted = _FRAME_PIX_BUDGET
        else:
            self._pending.discard(key)
            self._deferred_requests.pop(key, None)
            self._ready_queue[key] = image
        if (self._dirty_thumb_rows or self._ready_queue) and not self._thumb_batch_timer.isActive():
            self._thumb_batch_timer.start()


def _srgb_channel(channel_8bit: int) -> float:
    if _theme_srgb_channel is not None:
        return float(_theme_srgb_channel(int(channel_8bit)))
    c = max(0.0, min(1.0, float(channel_8bit) / 255.0))
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def _relative_luminance(color: QColor | str) -> float:
    if _theme_relative_luminance is not None:
        return float(_theme_relative_luminance(color))
    col = color if isinstance(color, QColor) else QColor(str(color or ""))
    return (
        0.2126 * _srgb_channel(col.red())
        + 0.7152 * _srgb_channel(col.green())
        + 0.0722 * _srgb_channel(col.blue())
    )


def contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    """Return WCAG 2.1 contrast ratio between two opaque colors (1.0 .. 21.0)."""
    if _theme_wcag_contrast_ratio is not None:
        return float(_theme_wcag_contrast_ratio(fg, bg))
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _with_alpha(color: QColor, alpha: int) -> QColor:
    out = QColor(color)
    out.setAlpha(max(0, min(255, int(alpha))))
    return out


def _composite_over(fg: QColor, backdrop: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alphaF()))
    r = int(round(fg.red() * a + backdrop.red() * (1.0 - a)))
    g = int(round(fg.green() * a + backdrop.green() * (1.0 - a)))
    b = int(round(fg.blue() * a + backdrop.blue() * (1.0 - a)))
    return QColor(r, g, b)


def _blend_color(src: QColor, dst: QColor, t: float) -> QColor:
    u = max(0.0, min(1.0, float(t)))
    r = int(round(src.red() + (dst.red() - src.red()) * u))
    g = int(round(src.green() + (dst.green() - src.green()) * u))
    b = int(round(src.blue() + (dst.blue() - src.blue()) * u))
    return QColor(r, g, b)


def _ensure_contrast(
    fg: QColor,
    backgrounds: tuple[QColor, ...],
    *,
    fallback_target: QColor,
    min_ratio: float = 4.5,
) -> QColor:
    """Nudge ``fg`` minimally toward ``fallback_target`` until WCAG contrast >= ``min_ratio`` on all ``backgrounds``."""
    base = QColor(fg)
    base.setAlpha(255)
    if not backgrounds or all(contrast_ratio(base, bg) >= min_ratio for bg in backgrounds):
        return base
    target = QColor(fallback_target)
    target.setAlpha(255)
    if _theme_ensure_wcag_contrast is not None:
        try:
            delegated = _theme_ensure_wcag_contrast(
                base,
                backgrounds,
                min_ratio=min_ratio,
                fallback_hex=target.name(),
            )
            out = delegated if isinstance(delegated, QColor) else QColor(str(delegated))
            if out.isValid():
                out.setAlpha(255)
                if all(contrast_ratio(out, bg) >= min_ratio for bg in backgrounds):
                    return out
        except TypeError:
            pass
    lo, hi = 0.0, 1.0
    best = target
    for _ in range(14):
        mid = (lo + hi) * 0.5
        cand = _blend_color(base, target, mid)
        if all(contrast_ratio(cand, bg) >= min_ratio for bg in backgrounds):
            best = cand
            hi = mid
        else:
            lo = mid
    if all(contrast_ratio(best, bg) >= min_ratio for bg in backgrounds):
        return best
    # Fallback to whichever theme extreme (dark/light) maximizes minimum contrast
    dark_ext = QColor(Qt.GlobalColor.black)
    light_ext = QColor(Qt.GlobalColor.white)
    dark_min = min(contrast_ratio(dark_ext, bg) for bg in backgrounds)
    light_min = min(contrast_ratio(light_ext, bg) for bg in backgrounds)
    return dark_ext if dark_min >= light_min else light_ext


def _pick_contrast_fg(bg: QColor, candidates: tuple[QColor, ...], *, min_ratio: float = 4.5) -> QColor:
    best = max(candidates, key=lambda c: contrast_ratio(c, bg))
    if contrast_ratio(best, bg) >= min_ratio:
        out = QColor(best)
        out.setAlpha(255)
        return out
    dark_ext = QColor(Qt.GlobalColor.black)
    light_ext = QColor(Qt.GlobalColor.white)
    target = dark_ext if contrast_ratio(dark_ext, bg) >= contrast_ratio(light_ext, bg) else light_ext
    return _ensure_contrast(best, (bg,), fallback_target=target, min_ratio=min_ratio)


def _fmt_duration_badge(row: dict) -> str:
    raw = row.get("duration")
    if raw is None:
        raw = row.get("duration_sec")
    if raw is None and row.get("duration_ms"):
        try:
            raw = float(row.get("duration_ms") or 0) / 1000.0
        except (TypeError, ValueError):
            raw = None
    if raw is None:
        return ""
    try:
        total_sec = int(round(float(raw)))
    except (TypeError, ValueError):
        return ""
    if total_sec <= 0:
        return ""
    m, s = divmod(total_sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _format_media_badge(row: dict) -> str:
    kind_badge = type_badge(row)
    dur_badge = _fmt_duration_badge(row)
    fmt_badge = str(row.get("format") or "").strip().upper()[:6]
    parts = [p for p in (kind_badge, fmt_badge if fmt_badge and fmt_badge != kind_badge.upper() else "", dur_badge) if p]
    return " · ".join(parts)


@dataclass(frozen=True)
class _LibraryThemePalette:
    """Theme-keyed cached colors, brushes, and pens derived exclusively from ``studio_theme.token(...)``."""

    theme_name: str
    accent_key: str
    is_dark: bool
    card_bg: QColor
    card_hover_bg: QColor
    card_sel_bg: QColor
    border: QColor
    border_hover: QColor
    border_sel: QColor
    top_hairline: QColor
    top_hairline_hover: QColor
    stage_bg: QColor
    list_thumb_bg: QColor
    skeleton_bg: QColor
    text: QColor
    muted: QColor
    tag_fg: QColor
    placeholder_fg: QColor
    badge_bg: QColor
    badge_border: QColor
    badge_fg: QColor
    star_fav_grid: QColor
    star_unfav_grid: QColor
    star_fav_list: QColor
    star_unfav_list: QColor
    new_bg: QColor
    new_fg: QColor
    vignette_top: QColor
    vignette_bot: QColor
    folder_icon_hex: str
    card_brush: QBrush
    card_hover_brush: QBrush
    card_sel_brush: QBrush
    stage_brush: QBrush
    list_thumb_brush: QBrush
    skeleton_brush: QBrush
    badge_brush: QBrush
    new_brush: QBrush
    border_pen: QPen
    border_hover_pen: QPen
    border_sel_pen: QPen
    badge_border_pen: QPen
    top_hairline_pen: QPen
    top_hairline_hover_pen: QPen


def _build_library_palette(theme_name: str, accent_key: str) -> _LibraryThemePalette:
    is_dark = studio_theme.is_dark
    bg_tok = QColor(studio_theme.token("bg"))
    surface_tok = QColor(studio_theme.token("surface"))
    surface0_tok = QColor(studio_theme.token("surface0"))
    card_bg = QColor(studio_theme.token("card"))
    card_hover_bg = QColor(studio_theme.token("hover"))
    card_sel_bg = QColor(studio_theme.token("sel"))
    card2_tok = QColor(studio_theme.token("card2"))
    pressed_tok = QColor(studio_theme.token("pressed"))
    menu_tok = QColor(studio_theme.token("menu"))
    border = QColor(studio_theme.token("border"))
    border_strong = QColor(studio_theme.token("border_strong"))
    accent_tok = QColor(studio_theme.token("accent"))
    accent_fg_tok = QColor(studio_theme.token("accent_fg"))
    text_tok = QColor(studio_theme.token("text"))
    muted_tok = QColor(studio_theme.token("muted"))
    warn_tok = QColor(studio_theme.token("warn"))
    err_tok = QColor(studio_theme.token("err"))

    card_bgs = (card_bg, card_hover_bg, card_sel_bg)
    text = _ensure_contrast(text_tok, card_bgs, fallback_target=text_tok)
    muted = _ensure_contrast(muted_tok, card_bgs, fallback_target=text)
    tag_fg = _ensure_contrast(accent_tok, card_bgs, fallback_target=text)

    stage_bg = QColor(surface0_tok if is_dark else card2_tok)
    list_thumb_bg = QColor(card2_tok)
    skeleton_bg = QColor(card2_tok if is_dark else pressed_tok)
    placeholder_fg = _ensure_contrast(muted_tok, (stage_bg, skeleton_bg, list_thumb_bg), fallback_target=text)

    badge_bg = _with_alpha(menu_tok, 232 if is_dark else 238)
    badge_border = _with_alpha(border_strong, 210)
    worst_badge_bgs = (
        _composite_over(badge_bg, QColor(Qt.GlobalColor.black)),
        _composite_over(badge_bg, QColor(Qt.GlobalColor.white)),
        _composite_over(badge_bg, stage_bg),
    )
    badge_fg = _ensure_contrast(text_tok, worst_badge_bgs, fallback_target=text_tok)
    star_fav_grid = _ensure_contrast(warn_tok, worst_badge_bgs, fallback_target=badge_fg)
    star_unfav_grid = _ensure_contrast(muted_tok, worst_badge_bgs, fallback_target=badge_fg)
    star_fav_list = _ensure_contrast(warn_tok, card_bgs, fallback_target=text)
    star_unfav_list = _ensure_contrast(muted_tok, card_bgs, fallback_target=text)

    new_bg = QColor(err_tok)
    new_fg = _pick_contrast_fg(new_bg, (bg_tok, surface_tok, text_tok, accent_fg_tok))

    border_hover = _with_alpha(accent_tok, 175)
    border_sel = QColor(accent_tok)
    top_hairline = _with_alpha(text_tok, 14)
    top_hairline_hover = _with_alpha(text_tok, 32)
    vignette_top = _with_alpha(bg_tok, 80 if is_dark else 42)
    vignette_bot = _with_alpha(bg_tok, 0)

    return _LibraryThemePalette(
        theme_name=theme_name,
        accent_key=accent_key,
        is_dark=is_dark,
        card_bg=card_bg,
        card_hover_bg=card_hover_bg,
        card_sel_bg=card_sel_bg,
        border=border,
        border_hover=border_hover,
        border_sel=border_sel,
        top_hairline=top_hairline,
        top_hairline_hover=top_hairline_hover,
        stage_bg=stage_bg,
        list_thumb_bg=list_thumb_bg,
        skeleton_bg=skeleton_bg,
        text=text,
        muted=muted,
        tag_fg=tag_fg,
        placeholder_fg=placeholder_fg,
        badge_bg=badge_bg,
        badge_border=badge_border,
        badge_fg=badge_fg,
        star_fav_grid=star_fav_grid,
        star_unfav_grid=star_unfav_grid,
        star_fav_list=star_fav_list,
        star_unfav_list=star_unfav_list,
        new_bg=new_bg,
        new_fg=new_fg,
        vignette_top=vignette_top,
        vignette_bot=vignette_bot,
        folder_icon_hex=badge_fg.name(),
        card_brush=QBrush(card_bg),
        card_hover_brush=QBrush(card_hover_bg),
        card_sel_brush=QBrush(card_sel_bg),
        stage_brush=QBrush(stage_bg),
        list_thumb_brush=QBrush(list_thumb_bg),
        skeleton_brush=QBrush(skeleton_bg),
        badge_brush=QBrush(badge_bg),
        new_brush=QBrush(new_bg),
        border_pen=QPen(border, 1.0),
        border_hover_pen=QPen(border_hover, 1.2),
        border_sel_pen=QPen(border_sel, 1.5),
        badge_border_pen=QPen(badge_border, 1.0),
        top_hairline_pen=QPen(top_hairline, 1.0),
        top_hairline_hover_pen=QPen(top_hairline_hover, 1.0),
    )


def _paint_vector_star(painter: QPainter, rect: QRectF, *, filled: bool, color: QColor) -> None:
    """Draw a sharp dpi-independent 5-point vector star without ASCII fallback glyphs."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    cx, cy = rect.center().x(), rect.center().y() + 0.5
    outer_r = min(rect.width(), rect.height()) * 0.36
    inner_r = outer_r * 0.44
    path = QPainterPath()
    for i in range(10):
        ang = -math.pi / 2.0 + i * (math.pi / 5.0)
        rad = outer_r if (i % 2 == 0) else inner_r
        pt = QPointF(cx + math.cos(ang) * rad, cy + math.sin(ang) * rad)
        if i == 0:
            path.moveTo(pt)
        else:
            path.lineTo(pt)
    path.closeSubpath()
    painter.setPen(QPen(color, 1.35, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(color if filled else Qt.NoBrush)
    painter.drawPath(path)
    painter.restore()


class StudioLibraryDelegate(QStyledItemDelegate):
    """Paints scalable Studio thumbnail cards or compact list rows with checkbox, skeleton loading, star toggle & badges."""

    star_clicked = Signal(int)
    folder_clicked = Signal(int)
    toggle_select_triggered = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tile_w: int = _TILE_W
        self._view_mode: str = "grid"  # "grid" | "list"
        self._multi_select: bool = False
        self._scaled_cache: OrderedDict[tuple[int, int, int, int], QPixmap] = OrderedDict()
        self._scaled_cache_max: int = 256
        self._theme_cache_key: tuple[str, str] | None = None
        self._theme_palette: _LibraryThemePalette | None = None
        self._platform_brush_cache: dict[tuple[str, str, str], QBrush] = {}
        _bind_theme_changed(self, "apply_theme")

    def invalidate_theme_cache(self) -> None:
        """Clear cached theme palette and platform accent brushes."""
        self._theme_cache_key = None
        self._theme_palette = None
        self._platform_brush_cache.clear()

    def apply_theme(self) -> None:
        """Invalidate theme cache on theme/accent switch and schedule a clean repaint."""
        self.invalidate_theme_cache()
        parent = self.parent()
        if isinstance(parent, QAbstractItemView) and _is_qt_valid(parent):
            vp = parent.viewport()
            if vp is not None and _is_qt_valid(vp):
                vp.update()

    def theme_palette(self) -> _LibraryThemePalette:
        """Return the cached palette for the active ``(studio_theme.name, studio_theme.accent_key)``."""
        key = (studio_theme.name, studio_theme.accent_key)
        if self._theme_palette is None or self._theme_cache_key != key:
            self._platform_brush_cache.clear()
            self._theme_palette = _build_library_palette(key[0], key[1])
            self._theme_cache_key = key
        return self._theme_palette

    def _platform_brush(self, plat: str, pal: _LibraryThemePalette) -> QBrush:
        pkey = (pal.theme_name, pal.accent_key, plat)
        brush = self._platform_brush_cache.get(pkey)
        if brush is None:
            brush = QBrush(QColor(platform_accent(plat, pal.theme_name)))
            if len(self._platform_brush_cache) > 64:
                self._platform_brush_cache.clear()
            self._platform_brush_cache[pkey] = brush
        return brush

    def clear_scaled_cache(self) -> None:
        self._scaled_cache.clear()

    def _get_scaled_pixmap(
        self,
        pix: QPixmap,
        target_w: int,
        target_h: int,
        dpr: float = 1.0,
    ) -> QPixmap:
        w = max(1, int(target_w))
        h = max(1, int(target_h))
        hi_dpr = max(1.0, float(dpr or 1.0))
        key = (int(pix.cacheKey()), w, h, int(round(hi_dpr * 100)))
        cached = self._scaled_cache.get(key)
        if cached is not None and not cached.isNull():
            self._scaled_cache.move_to_end(key)
            return cached
        pw = max(1, int(round(w * hi_dpr)))
        ph = max(1, int(round(h * hi_dpr)))
        scaled = pix.scaled(pw, ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        sx = max(0, (scaled.width() - pw) // 2)
        sy = max(0, (scaled.height() - ph) // 2)
        cropped = scaled.copy(sx, sy, min(pw, scaled.width()), min(ph, scaled.height()))
        if hi_dpr > 1.0:
            cropped.setDevicePixelRatio(hi_dpr)
        self._scaled_cache[key] = cropped
        self._scaled_cache.move_to_end(key)
        while len(self._scaled_cache) > self._scaled_cache_max:
            self._scaled_cache.popitem(last=False)
        return cropped

    def set_multi_select(self, on: bool) -> None:
        self._multi_select = bool(on)

    def set_tile_width(self, width: int) -> None:
        self._tile_w = max(140, min(280, int(width)))

    def set_view_mode(self, mode: str) -> None:
        self._view_mode = "list" if mode == "list" else "grid"

    def _tile_img_h(self) -> int:
        return max(106, int(self._tile_w * 0.75))

    def _tile_h(self) -> int:
        return self._tile_img_h() + 66

    def _star_rect(self, card_rect: QRect) -> QRect:
        if self._view_mode == "list":
            return QRect(card_rect.right() - 36, card_rect.center().y() - 12, 28, 24)
        return QRect(card_rect.left() + 8, card_rect.top() + 8, 28, 24)

    def _folder_rect(self, card_rect: QRect) -> QRect:
        img_h = self._tile_img_h()
        return QRect(card_rect.left() + 8, card_rect.top() + img_h - 28, 28, 22)

    def _check_rect(self, card_rect: QRect) -> QRect:
        if self._view_mode == "list":
            return QRect(card_rect.left() + 10, card_rect.center().y() - 9, 18, 18)
        return QRect(card_rect.right() - 26, card_rect.top() + 8, 18, 18)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        if self._view_mode == "list":
            return QSize(max(420, option.rect.width()), 66)
        return QSize(self._tile_w + 10, self._tile_h() + 10)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        r = index.data(_ROLE_ROW)
        if not isinstance(r, dict):
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        pal = self.theme_palette()
        dark = pal.is_dark
        card = option.rect.adjusted(5, 4, -5, -4)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        painter.setBrush(pal.card_sel_brush if selected else (pal.card_hover_brush if hovered else pal.card_brush))
        painter.setPen(pal.border_sel_pen if selected else (pal.border_hover_pen if hovered else pal.border_pen))
        painter.drawRoundedRect(QRectF(card), 12, 12)
        if dark:
            painter.setPen(pal.top_hairline_hover_pen if hovered else pal.top_hairline_pen)
            painter.drawLine(card.left() + 12, card.top() + 1, card.right() - 12, card.top() + 1)

        pix = index.data(Qt.DecorationRole)
        thumb_state = index.data(_ROLE_THUMB_STATE)
        file_exists = index.data(_ROLE_FILE_EXISTS)
        plat = str(r.get("platform") or "")
        accent_brush = self._platform_brush(plat, pal)
        fm = QFontMetrics(option.font)
        dpr = float(option.widget.devicePixelRatioF()) if option.widget is not None else 1.0

        if self._view_mode == "list":
            chk_r = self._check_rect(card)
            paint_checkbox_indicator(painter, QRectF(chk_r), checked=selected, hovered=hovered)
            thumb_r = QRect(chk_r.right() + 10, card.top() + 5, 48, 48)
            painter.save()
            painter.setBrush(pal.list_thumb_brush)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(QRectF(thumb_r), 8, 8)
            if isinstance(pix, QPixmap) and not pix.isNull():
                scaled = self._get_scaled_pixmap(pix, thumb_r.width(), thumb_r.height(), dpr)
                painter.setClipRect(thumb_r)
                painter.drawPixmap(thumb_r, scaled)
            else:
                painter.setPen(pal.placeholder_fg)
                painter.drawText(thumb_r, Qt.AlignCenter, (type_badge(r) or "MEDIA")[:4])
            painter.restore()

            tx = thumb_r.right() + 12
            tw = max(80, card.right() - tx - 46)
            painter.setBrush(accent_brush)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(tx, card.top() + 13, 8, 8)

            tf = QFont(option.font)
            tf.setWeight(QFont.DemiBold)
            painter.setFont(tf)
            painter.setPen(pal.text)
            author = author_label(r) or r.get("work_id") or "未命名"
            cap = (r.get("caption") or "").replace("\n", " ").strip()
            headline = f"{author} — {cap}" if cap else author
            painter.drawText(
                QRect(tx + 14, card.top() + 7, tw - 14, 20),
                Qt.AlignVCenter | Qt.AlignLeft,
                QFontMetrics(tf).elidedText(headline, Qt.ElideRight, tw - 14),
            )

            painter.setFont(mono_font(8.3))
            painter.setPen(pal.muted)
            sub_txt = f"{_label_platform(plat)} · {r.get('n_files', 0)} 文件 · {fmt_bytes(int(r.get('size') or 0))}"
            if file_exists is False:
                sub_txt += " · 文件缺失"
            tags = tag_list(r)
            if tags:
                sub_txt += "  " + " ".join(f"#{t}" for t in tags[:3])
            painter.drawText(
                QRect(tx, card.top() + 30, tw, 18),
                Qt.AlignVCenter | Qt.AlignLeft,
                fm.elidedText(sub_txt, Qt.ElideRight, tw),
            )

            srect = self._star_rect(card)
            fav = bool(r.get("favorite"))
            _paint_vector_star(
                painter,
                QRectF(srect),
                filled=fav,
                color=pal.star_fav_list if fav else pal.star_unfav_list,
            )
            painter.restore()
            return

        # Thumbnail stage (Grid mode with crisp rounded clip path corners & async alpha fade-in)
        img_h = self._tile_img_h()
        img_rect = QRect(card.left() + 1, card.top() + 1, card.width() - 2, img_h)
        painter.save()
        clip_path = QPainterPath()
        clip_path.addRoundedRect(QRectF(img_rect), 11.0, 11.0)
        painter.setClipPath(clip_path)
        painter.setBrush(pal.stage_brush)
        painter.setPen(Qt.NoPen)
        painter.drawRect(img_rect)
        if isinstance(pix, QPixmap) and not pix.isNull():
            mdl = index.model()
            loaded_map = getattr(mdl, "_pix_loaded_at", None)
            alpha = 1.0
            if isinstance(loaded_map, dict) and motion_enabled(option.widget):
                loaded_at = loaded_map.get(str(r.get("id") or ""))
                if loaded_at is not None:
                    age = time.perf_counter() - float(loaded_at)
                    if 0.0 <= age < 0.22:
                        u = max(0.0, min(1.0, age / 0.22))
                        alpha = 1.0 - (1.0 - u) ** 3
            if alpha < 0.99:
                painter.setOpacity(alpha)
            scaled = self._get_scaled_pixmap(pix, img_rect.width(), img_rect.height(), dpr)
            painter.drawPixmap(img_rect, scaled)
            painter.setOpacity(1.0)
            if hovered:
                vig = QLinearGradient(0.0, float(img_rect.top()), 0.0, float(img_rect.top() + 44))
                vig.setColorAt(0.0, pal.vignette_top)
                vig.setColorAt(1.0, pal.vignette_bot)
                painter.setBrush(vig)
                painter.drawRect(QRectF(img_rect.left(), img_rect.top(), img_rect.width(), 44.0))
        else:
            if thumb_state == "pending":
                painter.setBrush(pal.skeleton_brush)
                painter.drawRoundedRect(QRectF(img_rect.adjusted(18, 28, -18, -36)), 8, 8)
            badge_txt = type_badge(r) or (_label_platform(plat)[:4] or "MEDIA")
            painter.setPen(pal.placeholder_fg)
            f = QFont(option.font)
            f.setBold(True)
            painter.setFont(f)
            painter.drawText(img_rect, Qt.AlignCenter, badge_txt)
        painter.restore()

        # Bottom-right media duration/format pill on thumbnail
        m_badge = _format_media_badge(r)
        mb_w = 0
        if m_badge:
            mb_f = mono_font(7.6, bold=True)
            mb_fm = QFontMetrics(mb_f)
            max_mb_w = max(36, img_rect.width() - 16)
            mb_w = min(max_mb_w, max(32, mb_fm.horizontalAdvance(m_badge) + 12))
            mb_r = QRect(img_rect.right() - mb_w - 6, img_rect.bottom() - 24, mb_w, 18)
            painter.setPen(pal.badge_border_pen)
            painter.setBrush(pal.badge_brush)
            painter.drawRoundedRect(QRectF(mb_r), 6, 6)
            painter.setPen(pal.badge_fg)
            painter.setFont(mb_f)
            painter.drawText(mb_r, Qt.AlignCenter, mb_fm.elidedText(m_badge, Qt.ElideRight, max(20, mb_w - 8)))

        # Bottom-left missing-file indicator (pure cached state, zero sync os.path.exists during paint)
        if file_exists is False:
            miss_txt = "文件缺失"
            miss_f = mono_font(7.6, bold=True)
            miss_fm = QFontMetrics(miss_f)
            miss_w = min(max(44, img_rect.width() - 16), max(48, miss_fm.horizontalAdvance(miss_txt) + 12))
            miss_x = img_rect.left() + (40 if hovered else 6)
            miss_r = QRect(miss_x, img_rect.bottom() - 24, miss_w, 18)
            if not m_badge or miss_r.right() + 4 < (img_rect.right() - mb_w - 6):
                painter.setPen(pal.badge_border_pen)
                painter.setBrush(pal.badge_brush)
                painter.drawRoundedRect(QRectF(miss_r), 6, 6)
                painter.setPen(pal.badge_fg)
                painter.setFont(miss_f)
                painter.drawText(miss_r, Qt.AlignCenter, miss_txt)

        # Top-left vector star pill
        srect = self._star_rect(card)
        fav = bool(r.get("favorite"))
        painter.setPen(pal.badge_border_pen)
        painter.setBrush(pal.badge_brush)
        painter.drawRoundedRect(QRectF(srect), 8, 8)
        _paint_vector_star(
            painter,
            QRectF(srect),
            filled=fav,
            color=pal.star_fav_grid if fav else pal.star_unfav_grid,
        )

        # Bottom-left quick folder action pill revealed on card hover (never collides with m_badge bottom-right)
        if hovered:
            frect = self._folder_rect(card)
            painter.setPen(pal.badge_border_pen)
            painter.setBrush(pal.badge_brush)
            painter.drawRoundedRect(QRectF(frect), 7, 7)
            fpix = studio_theme.pixmap("folder", color_override=pal.folder_icon_hex, size=13)
            if not fpix.isNull():
                painter.drawPixmap(frect.center().x() - 6, frect.center().y() - 6, 13, 13, fpix)

        # Top-right Checkbox + shifted 新 pill
        show_chk = bool(selected or hovered or self._multi_select)
        if r.get("is_new"):
            nrect = QRect(card.right() - (56 if show_chk else 34), card.top() + 8, 26, 20)
            painter.setBrush(pal.new_brush)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(QRectF(nrect), 8, 8)
            painter.setPen(pal.new_fg)
            nf = QFont(option.font)
            nf.setBold(True)
            nf.setPointSizeF(8.0)
            painter.setFont(nf)
            painter.drawText(nrect, Qt.AlignCenter, "新")
        if show_chk:
            paint_checkbox_indicator(
                painter,
                QRectF(self._check_rect(card)),
                checked=selected,
                hovered=hovered,
                dark_backdrop=dark,
            )

        # Bottom metadata
        meta = QRect(card.left() + 10, card.top() + img_h + 8, card.width() - 20, card.height() - img_h - 14)
        painter.setBrush(accent_brush)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(meta.left(), meta.top() + 4, 8, 8)

        painter.setPen(pal.text)
        tf = QFont(option.font)
        tf.setWeight(QFont.DemiBold)
        painter.setFont(tf)
        author = author_label(r) or r.get("work_id") or "未命名"
        title_r = QRect(meta.left() + 14, meta.top(), meta.width() - 14, 20)
        painter.drawText(title_r, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(author, Qt.ElideRight, title_r.width()))

        painter.setFont(mono_font(8.2))
        painter.setPen(pal.muted)
        sub_txt = f"{_label_platform(plat)} · {r.get('n_files', 0)} 文件 · {fmt_bytes(int(r.get('size') or 0))}"
        sub_r = QRect(meta.left(), meta.top() + 23, meta.width(), 18)
        painter.drawText(sub_r, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(sub_txt, Qt.ElideRight, sub_r.width()))

        tags = tag_list(r)
        if tags:
            painter.setFont(option.font)
            painter.setPen(pal.tag_fg)
            tag_line = " ".join(f"#{t}" for t in tags[:3])
            tr = QRect(meta.left(), meta.top() + 42, meta.width(), 16)
            painter.drawText(tr, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(tag_line, Qt.ElideRight, tr.width()))
        painter.restore()

    def editorEvent(self, event, model, option, index):
        ev_type = event.type()
        if ev_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease) and event.button() == Qt.LeftButton:
            card = option.rect.adjusted(5, 4, -5, -4)
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            in_star = self._star_rect(card).contains(pos)
            in_folder = self._view_mode == "grid" and self._folder_rect(card).contains(pos)
            chk_hit = self._check_rect(card).adjusted(-4, -4, 4, 4)
            if (chk_hit.contains(pos) or (self._multi_select and not in_star and not in_folder)):
                if ev_type == QEvent.Type.MouseButtonPress:
                    self.toggle_select_triggered.emit(index)
                return True
            if ev_type == QEvent.Type.MouseButtonRelease and in_star:
                self.star_clicked.emit(index.row())
                return True
            if ev_type == QEvent.Type.MouseButtonRelease and in_folder:
                self.folder_clicked.emit(index.row())
                return True
        return super().editorEvent(event, model, option, index)
