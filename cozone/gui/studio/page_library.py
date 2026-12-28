"""Studio Library page: virtualized thumbnail gallery, inline Lightbox stage, organize & restore toolbox."""
from __future__ import annotations

import atexit
from collections.abc import Iterable, Mapping, Sequence
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Callable
import urllib.parse
import urllib.request
import weakref

import shiboken6
import shiboken6 as _shiboken6

from PySide6.QtCore import (
    QEvent,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    QTimer,
    Qt,
    SIGNAL,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPen,
    QRegion,
    QShortcut,
    QTextLayout,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from ...core import settings as _settings, trash
from ...core.search_history_store import shared_search_history_store, should_record_query
from ...core.settings import app_dir
from ...core.library import (
    FILE_KINDS,
    KIND_LABELS,
    VIDEO_EXTS,
    library_file,
    normalize_tags,
    page_after,
)
from ..library_presentation import _label_platform, src_label, tag_list
from ..qthreads import FnWorker, disconnect_all, release
from ..task_model import fmt_bytes
from ..thumbs import ThumbLoader, rename_cached
from .motion import CollapsibleSection, FadeSlideStack, ShimmerSkeleton, bind_frame_clock, motion_enabled
from .search_history_bar import SearchHistoryBar
from .theme import ensure_wcag_contrast, studio_theme

if TYPE_CHECKING:
    from ..library_export import OpWorker
    from ..library_organize import LibraryOrganizeDialog
    from ..viewer import ViewerDialog

from .library_lightbox import (
    _AUDIO_EXTS as _AUDIO_EXTS,
    _VIDEO_EXTS as _VIDEO_EXTS,
    LightboxOverlay as LightboxOverlay,
    _fmt_media_ms as _fmt_media_ms,
    _LightboxImageStage as _LightboxImageStage,
)
from .library_model import (
    EXISTENCE_FILTERS as EXISTENCE_FILTERS,
    MEDIA_KIND_FILTERS as MEDIA_KIND_FILTERS,
    SIZE_BUCKET_FILTERS as SIZE_BUCKET_FILTERS,
    OrphanCleanupPlan as OrphanCleanupPlan,
    RelinkMatch as RelinkMatch,
    RelinkPlan as RelinkPlan,
    RelinkSkip as RelinkSkip,
    _PAGE_SIZE as _PAGE_SIZE,
    _ROLE_FILE_EXISTS as _ROLE_FILE_EXISTS,
    _ROLE_ROW as _ROLE_ROW,
    _ROLE_THUMB_STATE as _ROLE_THUMB_STATE,
    _TILE_H as _TILE_H,
    _TILE_IMG_H as _TILE_IMG_H,
    _TILE_W as _TILE_W,
    _UNSET as _UNSET,
    StudioLibraryDelegate as StudioLibraryDelegate,
    StudioLibraryModel as StudioLibraryModel,
    _paint_vector_star as _paint_vector_star,
    _reveal_file_or_folder as _reveal_file_or_folder,
    apply_missing_file_relinks as apply_missing_file_relinks,
    apply_orphan_record_cleanup as apply_orphan_record_cleanup,
    classify_row_media_mask as classify_row_media_mask,
    classify_size_bucket as classify_size_bucket,
    filter_library_rows as filter_library_rows,
    plan_missing_file_relinks as plan_missing_file_relinks,
    plan_orphan_record_cleanup as plan_orphan_record_cleanup,
)
from .widgets import (
    EmptyState,
    FlowLayout,
    PillSegment,
    StatusBadge,
    StudioCard,
    StudioPageHeader,
    _bind_theme_changed,
    polish_studio_dialog,
    studio_alert,
    studio_confirm,
    studio_prompt,
    style_dialog_buttons,
)

try:
    from .media_focus import claim_media_focus, register_media_actions, release_media_focus
except ImportError:  # pragma: no cover
    def claim_media_focus(_owner: str, _pause_cb=None, *, alias_of: str | None = None, actions=None) -> None:
        return None

    def register_media_actions(_owner: str, _actions=None) -> None:
        return None

    def release_media_focus(_owner: str) -> None:
        return None

try:
    from .widgets import ClickJumpSlider as _BaseClickJumpSlider
except ImportError:
    _BaseClickJumpSlider = None

_LOG = logging.getLogger(__name__)


def _qt_is_valid(obj: object) -> bool:
    """Return True when ``obj`` is non-None and (if a Qt/Shiboken wrapper) backed by a live C++ object."""
    if obj is None:
        return False
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except TypeError:
            return True
    return True


def _log_debug(msg: str, *args: object) -> None:
    if _LOG is not None:
        _LOG.debug(msg, *args)


_ORIG_APP_DIR = app_dir


def _resolve_app_dir() -> Path:
    if app_dir is not _ORIG_APP_DIR:
        return Path(app_dir())
    return Path(_settings.app_dir())


class _FallbackClickJumpSlider(QSlider):
    """Click-to-jump + wheel fine-step slider (standalone Wave-1 fallback, Wave-2 ClickJumpSlider compatible)."""

    def __init__(
        self,
        orientation: Qt.Orientation = Qt.Horizontal,
        parent: QWidget | None = None,
        *,
        wheel_step: int | None = None,
    ) -> None:
        super().__init__(orientation, parent)
        self._press_dragging = False
        self._wheel_step = int(wheel_step) if wheel_step is not None else None
        self.setCursor(Qt.PointingHandCursor)

    def value_for_pos(self, pos: QPointF | QPoint) -> int:
        lo, hi = self.minimum(), self.maximum()
        if hi <= lo:
            return lo
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        if self.orientation() == Qt.Horizontal:
            x = float(pos.x())
            if groove.isValid() and groove.width() > max(4, handle.width()):
                span_min = groove.x() + handle.width() // 2
                span_len = max(1, groove.width() - handle.width())
            else:
                span_min = 0
                span_len = max(1, self.width() - 1)
            coord = max(0, min(span_len, int(round(x)) - span_min))
            upside_down = bool(opt.upsideDown)
        else:
            y = float(pos.y())
            if groove.isValid() and groove.height() > max(4, handle.height()):
                span_min = groove.y() + handle.height() // 2
                span_len = max(1, groove.height() - handle.height())
            else:
                span_min = 0
                span_len = max(1, self.height() - 1)
            coord = max(0, min(span_len, int(round(y)) - span_min))
            upside_down = not bool(opt.upsideDown)
        return int(QStyle.sliderValueFromPosition(lo, hi, coord, span_len, upside_down))

    @staticmethod
    def _event_pos(event) -> QPointF:
        return event.position() if hasattr(event, "position") else QPointF(event.pos())

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event is not None and event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            val = self.value_for_pos(self._event_pos(event))
            self._press_dragging = True
            self.setSliderDown(True)
            if val != self.value():
                self.setValue(val)
            self.sliderMoved.emit(val)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_dragging and event is not None and self.maximum() > self.minimum():
            val = self.value_for_pos(self._event_pos(event))
            if val != self.value():
                self.setValue(val)
            self.sliderMoved.emit(val)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._press_dragging and event is not None and event.button() == Qt.LeftButton:
            self._press_dragging = False
            if self.maximum() > self.minimum():
                val = self.value_for_pos(self._event_pos(event))
                if val != self.value():
                    self.setValue(val)
            self.setSliderDown(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if event is None or self.maximum() <= self.minimum():
            super().wheelEvent(event)
            return
        ad = event.angleDelta()
        delta = ad.y() if ad.y() != 0 else ad.x()
        if delta == 0:
            pd = event.pixelDelta()
            delta = pd.y() if pd.y() != 0 else pd.x()
        if delta == 0:
            super().wheelEvent(event)
            return
        step = max(1, int(self._wheel_step if self._wheel_step is not None else self.singleStep()))
        notches = delta / 120.0
        steps = (1 if delta > 0 else -1) if abs(notches) < 1.0 else int(round(notches))
        if self.invertedControls():
            steps = -steps
        target = max(self.minimum(), min(self.maximum(), self.value() + steps * step))
        if target != self.value():
            self.setValue(target)
        event.accept()


_LibraryClickJumpSlider = _BaseClickJumpSlider if _BaseClickJumpSlider is not None else _FallbackClickJumpSlider


LIBRARY_PLAYBACK_FILENAME = "library_playback.json"
_MAX_PLAYBACK_RECORDS = 500
_RESUME_MIN_MS = 2000
_PLAYBACK_FLUSH_DELAY_SEC = 1.5
_PLAYBACK_STORES: weakref.WeakSet[LibraryPlaybackStore] = weakref.WeakSet()
_PLAYBACK_STORES_LOCK = threading.Lock()
_SIBLING_VIDEO_EXTS: frozenset[str] = frozenset(_VIDEO_EXTS) | frozenset(VIDEO_EXTS) | frozenset(
    {".mpeg", ".mpg", ".m2ts"}
)
_REMOTE_SCHEME_RE = re.compile(
    r"^(?:https?|rtmps?|rtsp|mms|udp|rtp|ftp|ftps|data|blob|magnet|about|javascript|ws|wss):",
    re.IGNORECASE,
)


def _flush_all_playback_stores() -> None:
    with _PLAYBACK_STORES_LOCK:
        stores = list(_PLAYBACK_STORES)
    for store in stores:
        try:
            store.flush()
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            _log_debug("Playback store atexit flush skipped: %s", exc)


atexit.register(_flush_all_playback_stores)


def _resolve_local_file_url_or_path(file_url_or_path: object) -> str | None:
    """Resolve a ``file:`` URI, QUrl, PathLike, or local filesystem path to an absolute local path.

    Returns ``None`` for empty inputs or non-local URL schemes (http/https/rtmp/etc.).
    """
    if file_url_or_path is None:
        return None
    if hasattr(file_url_or_path, "isLocalFile") and hasattr(file_url_or_path, "toLocalFile"):
        try:
            if not file_url_or_path.isLocalFile():
                return None
            local = str(file_url_or_path.toLocalFile() or "").strip()
            return os.path.abspath(local) if local else None
        except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
            _log_debug("QUrl local-file conversion skipped: %s", exc)
            return None
    if isinstance(file_url_or_path, os.PathLike):
        raw = os.fspath(file_url_or_path)
    elif isinstance(file_url_or_path, str):
        raw = file_url_or_path
    else:
        return None
    s = str(raw or "").strip()
    if not s:
        return None
    if s.lower().startswith("file:"):
        parsed = urllib.parse.urlsplit(s)
        if parsed.scheme.lower() != "file":
            return None
        netloc = parsed.netloc
        path_part = parsed.path or ""
        if not netloc and path_part in ("", "/"):
            return None
        if netloc and netloc.lower() != "localhost":
            if len(netloc) == 2 and netloc[1] == ":" and netloc[0].isalpha():
                local = urllib.request.url2pathname(f"/{netloc}{path_part}")
            else:
                local = urllib.request.url2pathname(f"//{netloc}{path_part}")
        else:
            local = urllib.request.url2pathname(path_part)
        local = str(local or "").strip()
        if not local:
            return None
        return os.path.abspath(local)
    if _REMOTE_SCHEME_RE.match(s) or "://" in s:
        return None
    return os.path.abspath(s)


def _natural_episode_key(name: str) -> list[tuple[int, object]]:
    parts = re.split(r"(\d+)", str(name or "").casefold())
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts if p]


def _extract_item_path_str(obj: object) -> str | None:
    if isinstance(obj, Mapping):
        for key in ("path", "first_video", "first_file"):
            cand = _resolve_local_file_url_or_path(obj.get(key))
            if cand:
                return cand
        return None
    return _resolve_local_file_url_or_path(obj)


def _episode_sort_key(path: Path) -> tuple[list[tuple[int, object]], str, str]:
    return (
        _natural_episode_key(path.stem),
        path.name.casefold(),
        str(path).casefold(),
    )


def _format_episode_labels(paths: Sequence[Path]) -> list[tuple[str, Path]]:
    stem_counts: dict[str, int] = {}
    for p in paths:
        stem = (p.stem or p.name).casefold()
        stem_counts[stem] = stem_counts.get(stem, 0) + 1
    result: list[tuple[str, Path]] = []
    for p in paths:
        stem = p.stem or p.name
        label = p.name if stem_counts.get(stem.casefold(), 0) > 1 else stem
        result.append((label, p))
    return result


def collect_sibling_video_episodes(
    video_path_or_item: str | os.PathLike[str] | Mapping[str, object] | None,
    *,
    sibling_paths: Iterable[str | os.PathLike[str] | Mapping[str, object]] | None = None,
) -> tuple[list[tuple[str, Path]], int]:
    """Discover all sibling video files in the same work/directory sorted naturally.

    Accepts a video file path, ``file:`` URI, directory path, or library item mapping, plus optional
    explicit ``sibling_paths`` (paths or file dicts). Returns ``([(episode_label, Path), ...], active_index)``.
    """
    is_mapping = isinstance(video_path_or_item, Mapping)
    target_path: Path | None = None
    fallback_folder: Path | None = None
    item_files: list[object] = []

    if is_mapping:
        resolved_target = _extract_item_path_str(video_path_or_item)
        if resolved_target:
            target_path = Path(resolved_target)
        raw_folder = _resolve_local_file_url_or_path(video_path_or_item.get("folder"))
        if raw_folder:
            fallback_folder = Path(raw_folder)
        raw_files = video_path_or_item.get("files")
        if isinstance(raw_files, Iterable) and not isinstance(raw_files, (str, bytes, Mapping)):
            item_files = list(raw_files)
    else:
        resolved_target = _resolve_local_file_url_or_path(video_path_or_item)
        if resolved_target:
            target_path = Path(resolved_target)

    raw_candidates: list[Path] = []
    if sibling_paths is not None:
        explicit_paths: list[Path] = []
        for entry in sibling_paths:
            p_str = _extract_item_path_str(entry)
            if not p_str:
                continue
            cand = Path(p_str)
            if cand.suffix.lower() not in _SIBLING_VIDEO_EXTS or cand.is_dir():
                continue
            explicit_paths.append(cand)
        if (
            target_path is not None
            and not target_path.is_dir()
            and target_path.suffix.lower() in _SIBLING_VIDEO_EXTS
        ):
            explicit_paths.append(target_path)
        has_real_files = any(p.is_file() for p in explicit_paths)
        raw_candidates = [p for p in explicit_paths if p.is_file()] if has_real_files else explicit_paths
    else:
        for entry in item_files:
            p_str = _extract_item_path_str(entry)
            if not p_str:
                continue
            cand = Path(p_str)
            if cand.suffix.lower() in _SIBLING_VIDEO_EXTS and cand.is_file():
                raw_candidates.append(cand)

        scan_dir: Path | None = None
        if target_path is not None:
            scan_dir = target_path if target_path.is_dir() else target_path.parent
        elif fallback_folder is not None:
            scan_dir = fallback_folder

        if scan_dir is not None and scan_dir.is_dir():
            try:
                with os.scandir(scan_dir) as it:
                    for dirent in it:
                        ext = os.path.splitext(dirent.name)[1].lower()
                        if ext not in _SIBLING_VIDEO_EXTS:
                            continue
                        if dirent.name.lower().endswith(".og-audio" + ext):
                            continue
                        try:
                            if dirent.is_file():
                                raw_candidates.append(Path(os.path.abspath(dirent.path)))
                        except OSError as exc:
                            _log_debug("Sibling episode stat skipped for %s: %s", dirent.path, exc)
            except OSError as exc:
                _log_debug("Sibling episode scan skipped for %s: %s", scan_dir, exc)

        if (
            target_path is not None
            and target_path.is_file()
            and target_path.suffix.lower() in _SIBLING_VIDEO_EXTS
        ):
            raw_candidates.append(target_path)

    dedup: dict[str, Path] = {}
    for cand in raw_candidates:
        norm = os.path.normcase(os.path.abspath(str(cand)))
        if norm not in dedup:
            dedup[norm] = Path(os.path.abspath(str(cand)))

    sorted_paths = sorted(dedup.values(), key=_episode_sort_key)
    if not sorted_paths:
        return [], -1

    episodes = _format_episode_labels(sorted_paths)
    active_index = -1
    if target_path is not None:
        if target_path.is_dir():
            active_index = 0
        else:
            target_norm = os.path.normcase(os.path.abspath(str(target_path)))
            for idx, (_lbl, ep_path) in enumerate(episodes):
                if os.path.normcase(os.path.abspath(str(ep_path))) == target_norm:
                    active_index = idx
                    break
            if active_index < 0 and is_mapping and target_path.suffix.lower() not in _SIBLING_VIDEO_EXTS:
                active_index = 0
    elif fallback_folder is not None:
        active_index = 0

    return episodes, active_index


def find_next_episode_in_folder(file_path: str) -> str | None:
    """Auto-detect the next video episode in the same folder using natural numeric order."""
    raw = str(file_path or "").strip()
    if not raw:
        return None
    episodes, active_idx = collect_sibling_video_episodes(raw)
    if len(episodes) < 2 or active_idx < 0 or active_idx + 1 >= len(episodes):
        return None
    return str(episodes[active_idx + 1][1])


class LibraryPlaybackStore:
    """Persists per-video playback timestamps in ``app_dir() / library_playback.json`` with RAM cache & debounced disk flush."""

    def __init__(self, base_dir: Path | None = None, *, flush_delay_sec: float | None = None):
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._cache: dict[str, dict] | None = None
        self._cache_path: Path | None = None
        self._dirty: bool = False
        self._closed: bool = False
        self._flush_timer: threading.Timer | None = None
        self._listeners: list[Callable[[dict], object]] = []
        if flush_delay_sec is None:
            self._flush_delay_sec = 0.0 if os.environ.get("PYTEST_CURRENT_TEST") else _PLAYBACK_FLUSH_DELAY_SEC
        else:
            self._flush_delay_sec = max(0.0, float(flush_delay_sec))
        with _PLAYBACK_STORES_LOCK:
            _PLAYBACK_STORES.add(self)

    @property
    def path(self) -> Path:
        root = self._base_dir if self._base_dir is not None else _resolve_app_dir()
        return root / LIBRARY_PLAYBACK_FILENAME

    @staticmethod
    def normalize_key(file_path: str | os.PathLike[str] | object) -> str:
        resolved = _resolve_local_file_url_or_path(file_path)
        if resolved is not None:
            return os.path.normcase(resolved)
        return os.path.normcase(os.path.abspath(str(file_path or "")))

    def add_listener(self, callback: Callable[[dict], object]) -> None:
        if not callable(callback):
            return
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[dict], object]) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not callback]

    @staticmethod
    def _notify_listeners(listeners: Sequence[Callable[[dict], object]], rec: dict) -> None:
        for cb in listeners:
            try:
                cb(dict(rec))
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _log_debug("Playback store listener skipped: %s", exc)

    @staticmethod
    def _read_disk_file(p: Path) -> dict[str, dict]:
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _log_debug("Playback store read skipped for %s: %s", p, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        items = raw.get("items") if isinstance(raw.get("items"), dict) else raw
        out: dict[str, dict] = {}
        for k, v in items.items():
            if isinstance(v, dict) and "position_ms" in v:
                out[str(k)] = dict(v)
        return out

    def _ensure_loaded_locked(self) -> dict[str, dict]:
        cur_path = self.path
        if self._cache is None or self._cache_path != cur_path:
            self._cache = self._read_disk_file(cur_path)
            self._cache_path = cur_path
        return self._cache

    def load_all(self) -> dict[str, dict]:
        with self._lock:
            cache = self._ensure_loaded_locked()
            return {k: dict(v) for k, v in cache.items()}

    def _schedule_flush(self) -> None:
        if self._flush_delay_sec <= 0.0:
            self.flush()
            return
        with self._lock:
            if self._closed:
                return
            old = self._flush_timer
            if old is not None:
                try:
                    old.cancel()
                except RuntimeError as exc:
                    _log_debug("Playback flush timer cancel skipped: %s", exc)
            timer = threading.Timer(self._flush_delay_sec, self.flush)
            timer.daemon = True
            self._flush_timer = timer
            timer.start()

    def flush(self) -> None:
        with self._io_lock:
            with self._lock:
                timer = self._flush_timer
                self._flush_timer = None
                if timer is not None:
                    try:
                        timer.cancel()
                    except RuntimeError as exc:
                        _log_debug("Playback flush timer cancel on flush skipped: %s", exc)
                if not self._dirty or self._cache is None:
                    return
                items_snapshot = {k: dict(v) for k, v in self._cache.items()}
                target = self._cache_path or self.path
                self._dirty = False
            ordered = sorted(
                items_snapshot.items(),
                key=lambda kv: float(kv[1].get("updated_at") or 0.0),
                reverse=True,
            )[:_MAX_PLAYBACK_RECORDS]
            payload = {"version": 1, "items": {k: v for k, v in ordered}}
            tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.replace(tmp, target)
            except OSError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.flush()

    def __del__(self) -> None:
        try:
            self.flush()
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            _log_debug("Playback store __del__ flush skipped: %s", exc)

    def _persist(self, items: dict[str, dict]) -> None:
        with self._lock:
            self._cache = {str(k): dict(v) for k, v in items.items()}
            self._cache_path = self.path
            self._dirty = True
        self._schedule_flush()

    def save_position(self, file_path: str, position_ms: int, duration_ms: int = 0) -> dict | None:
        raw = str(file_path or "").strip()
        if not raw:
            return None
        if raw.lower().startswith("file:"):
            resolved = _resolve_local_file_url_or_path(raw)
            if not resolved:
                return None
            raw = resolved
        pos = max(0, int(position_ms or 0))
        dur = max(0, int(duration_ms or 0))
        completed = bool(dur > 0 and pos >= max(dur - 3000, int(dur * 0.95)))
        if completed:
            pos = 0
        abs_raw = os.path.abspath(raw)
        key = self.normalize_key(abs_raw)
        rec = {
            "path": abs_raw,
            "position_ms": pos,
            "duration_ms": dur,
            "completed": completed,
            "updated_at": time.time(),
        }
        with self._lock:
            cache = self._ensure_loaded_locked()
            cache[key] = rec
            if len(cache) > _MAX_PLAYBACK_RECORDS:
                ordered = sorted(
                    cache.items(),
                    key=lambda kv: float(kv[1].get("updated_at") or 0.0),
                    reverse=True,
                )[:_MAX_PLAYBACK_RECORDS]
                self._cache = {k: v for k, v in ordered}
            self._dirty = True
            listeners = list(self._listeners)
        self._schedule_flush()
        self._notify_listeners(listeners, rec)
        return dict(rec)

    def _sync_external_record(self, key: str, rec: dict) -> None:
        with self._lock:
            if self._closed:
                return
            cache = self._ensure_loaded_locked()
            cache[str(key)] = dict(rec)
            if len(cache) > _MAX_PLAYBACK_RECORDS:
                ordered = sorted(
                    cache.items(),
                    key=lambda kv: float(kv[1].get("updated_at") or 0.0),
                    reverse=True,
                )[:_MAX_PLAYBACK_RECORDS]
                self._cache = {k: v for k, v in ordered}
            listeners = list(self._listeners)
        self._notify_listeners(listeners, rec)

    def _propagate_to_sibling_stores(self, key: str, rec: dict) -> int:
        my_path_norm = os.path.normcase(os.path.abspath(str(self.path)))
        with _PLAYBACK_STORES_LOCK:
            others = [st for st in _PLAYBACK_STORES if st is not self]
        notified = 0
        for st in others:
            try:
                if st._closed:
                    continue
                if os.path.normcase(os.path.abspath(str(st.path))) != my_path_norm:
                    continue
                st._sync_external_record(key, rec)
                notified += 1
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                _log_debug("Sibling playback store sync skipped: %s", exc)
        return notified

    def record_local_file_progress(
        self,
        file_url_or_path: str | os.PathLike[str] | object,
        position_ms: int,
        duration_ms: int = 0,
        *,
        flush_now: bool = False,
    ) -> dict | None:
        """Record playback progress for a local ``file:`` URI or path and sync sibling live stores."""
        local_path = _resolve_local_file_url_or_path(file_url_or_path)
        if not local_path:
            return None
        rec = self.save_position(local_path, position_ms, duration_ms)
        if rec is None:
            return None
        if flush_now:
            self.flush()
        key = self.normalize_key(local_path)
        self._propagate_to_sibling_stores(key, rec)
        return rec

    def get_record(self, file_url_or_path: str | os.PathLike[str] | object) -> dict | None:
        local_path = _resolve_local_file_url_or_path(file_url_or_path)
        if not local_path:
            return None
        with self._lock:
            cache = self._ensure_loaded_locked()
            rec = cache.get(self.normalize_key(local_path))
        return dict(rec) if isinstance(rec, dict) else None

    def get_resume_ms(self, file_path: str | os.PathLike[str] | object) -> int:
        local_path = _resolve_local_file_url_or_path(file_path)
        if not local_path:
            return 0
        with self._lock:
            cache = self._ensure_loaded_locked()
            rec = cache.get(self.normalize_key(local_path))
        if not isinstance(rec, dict) or rec.get("completed"):
            return 0
        pos = int(rec.get("position_ms") or 0)
        dur = int(rec.get("duration_ms") or 0)
        if pos < _RESUME_MIN_MS:
            return 0
        if dur > 0 and pos >= max(dur - 3000, int(dur * 0.95)):
            return 0
        return pos

    def clear_position(self, file_path: str | os.PathLike[str] | object) -> None:
        local_path = _resolve_local_file_url_or_path(file_path)
        if not local_path:
            return
        key = self.normalize_key(local_path)
        changed = False
        with self._lock:
            cache = self._ensure_loaded_locked()
            if key in cache:
                cache.pop(key, None)
                self._dirty = True
                changed = True
        if changed:
            self._schedule_flush()


def record_library_file_progress(
    file_url_or_path: str | os.PathLike[str] | object,
    position_ms: int,
    duration_ms: int = 0,
    *,
    base_dir: Path | str | None = None,
    flush_now: bool = False,
) -> dict | None:
    """Sync Cinema ``file:`` local video progress back into ``library_playback.json`` and live stores."""
    local_path = _resolve_local_file_url_or_path(file_url_or_path)
    if not local_path:
        return None
    target_root = Path(base_dir) if base_dir is not None else _resolve_app_dir()
    target_norm = os.path.normcase(os.path.abspath(str(target_root / LIBRARY_PLAYBACK_FILENAME)))
    with _PLAYBACK_STORES_LOCK:
        live_stores = list(_PLAYBACK_STORES)
    matching: list[LibraryPlaybackStore] = []
    for st in live_stores:
        try:
            if st._closed:
                continue
            if os.path.normcase(os.path.abspath(str(st.path))) == target_norm:
                matching.append(st)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
            _log_debug("Live playback store path inspection skipped: %s", exc)
    if matching:
        return matching[0].record_local_file_progress(
            local_path,
            position_ms,
            duration_ms,
            flush_now=flush_now,
        )
    ephemeral = LibraryPlaybackStore(base_dir=target_root, flush_delay_sec=0.0)
    try:
        return ephemeral.record_local_file_progress(
            local_path,
            position_ms,
            duration_ms,
            flush_now=True,
        )
    finally:
        ephemeral.close()
        with _PLAYBACK_STORES_LOCK:
            _PLAYBACK_STORES.discard(ephemeral)


class LibraryGridSkeleton(ShimmerSkeleton):
    """Responsive gallery-grid shimmer skeleton reusing ShimmerSkeleton frame-clock lifecycle (0% idle CPU)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 3) -> None:
        super().__init__(parent, rows=rows, card_height=_TILE_H)
        self.setObjectName("libraryGridSkeleton")
        self.setMinimumHeight(200)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = float(self.width())
        h = float(self.height())
        if w < 120.0 or h < 80.0:
            return
        tile_w = float(_TILE_W)
        tile_h = float(_TILE_H)
        img_h = float(_TILE_IMG_H)
        gap = 12.0
        avail = max(tile_w, w - 16.0)
        cols = max(1, int((avail + gap) // (tile_w + gap)))
        cell_w = avail / float(cols)
        vis_rows = max(1, min(self._rows, int((h + gap) // (tile_h + gap)) + 1))

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        card_col = QColor(studio_theme.token("card"))
        bar_col = QColor(studio_theme.token("card2"))
        edge_col = QColor(studio_theme.token("border"))
        hi_col = QColor(studio_theme.token("text" if studio_theme.is_dark else "surface"))
        hi_col.setAlpha(24 if studio_theme.is_dark else 112)
        anim_on = motion_enabled(self)

        for r_idx in range(vis_rows):
            top_y = 8.0 + r_idx * (tile_h + gap)
            if top_y >= h:
                break
            for c_idx in range(cols):
                left_x = 8.0 + c_idx * cell_w + max(0.0, (cell_w - tile_w) * 0.5)
                card_r = QRectF(left_x, top_y, tile_w, tile_h)
                stage_r = QRectF(left_x + 1.0, top_y + 1.0, tile_w - 2.0, img_h)
                t1_w = (tile_w - 24.0) * (0.78 - ((r_idx + c_idx) % 3) * 0.10)
                t2_w = (tile_w - 24.0) * (0.50 + ((r_idx + c_idx) % 2) * 0.14)
                t1_r = QRectF(left_x + 12.0, stage_r.bottom() + 12.0, t1_w, 11.0)
                t2_r = QRectF(left_x + 12.0, t1_r.bottom() + 9.0, t2_w, 9.0)

                p.setBrush(card_col)
                p.setPen(QPen(edge_col, 1.0))
                p.drawRoundedRect(card_r, 12.0, 12.0)

                p.setPen(Qt.NoPen)
                p.setBrush(bar_col)
                p.drawRoundedRect(stage_r, 11.0, 11.0)
                p.drawRoundedRect(t1_r, 4.5, 4.5)
                p.drawRoundedRect(t2_r, 4.0, 4.0)

                if anim_on:
                    cx = card_r.left() + self._phase * card_r.width()
                    span = max(56.0, card_r.width() * 0.42)
                    grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
                    trans = QColor(hi_col)
                    trans.setAlpha(0)
                    grad.setColorAt(0.0, trans)
                    grad.setColorAt(0.5, hi_col)
                    grad.setColorAt(1.0, trans)
                    p.setBrush(grad)
                    p.drawRoundedRect(stage_r, 11.0, 11.0)
                    p.drawRoundedRect(t1_r, 4.5, 4.5)
                    p.drawRoundedRect(t2_r, 4.0, 4.0)
        p.end()


_STATS_BADGE_WATCH_EVENTS: frozenset[QEvent.Type] = frozenset(
    ev
    for ev in (
        QEvent.Type.FontChange,
        QEvent.Type.ApplicationFontChange,
        QEvent.Type.StyleChange,
        QEvent.Type.PaletteChange,
        getattr(QEvent.Type, "ScreenChangeInternal", None),
        getattr(QEvent.Type, "DevicePixelRatioChange", None),
    )
    if ev is not None
)


class _LibraryStatsBadge(StatusBadge):
    """Dynamic DPI/font/theme-aware stats pill that never clips right-side text."""

    def __init__(self, text: str = "", role: str = "accent", parent: QWidget | None = None):
        self._on_geometry_changed: Callable[[], None] | None = None
        self._size_cache_key: tuple[str, str, float] | None = None
        self._size_cache_val: QSize = QSize(28, 24)
        super().__init__(text, role, parent)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setAlignment(Qt.AlignCenter)
        self._sync_font_metrics()
        self._sync_geometry()

    def _sync_font_metrics(self) -> None:
        scale_pct = int(getattr(studio_theme, "scale_pct", 100) or 100)
        pt = max(8.5, round(9.0 * (scale_pct / 100.0), 1))
        f = self.font()
        if abs(f.pointSizeF() - pt) > 0.05 or f.weight() != QFont.DemiBold:
            f.setPointSizeF(pt)
            f.setWeight(QFont.DemiBold)
            self.setFont(f)

    def _measure_size(self) -> QSize:
        txt = self.text() or ""
        f = self.font()
        try:
            dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        except (RuntimeError, AttributeError):
            dpr = 1.0
        cache_key = (txt, f.key(), dpr)
        if cache_key == getattr(self, "_size_cache_key", None):
            return QSize(self._size_cache_val)
        fm = QFontMetrics(f)
        fmf = QFontMetricsF(f)
        adv_f = float(fmf.horizontalAdvance(txt))
        bound_f = float(fmf.boundingRect(txt).width())
        single_w = float(fm.size(Qt.TextSingleLine, txt).width())
        nat_w = 0.0
        if txt:
            tl = QTextLayout(txt, f)
            tl.beginLayout()
            line = tl.createLine()
            if line.isValid():
                nat_w = float(line.naturalTextWidth())
            tl.endLayout()
        text_w = math.ceil(max(adv_f, bound_f, single_w, nat_w))
        pad_x = 24 + (4 if dpr > 1.01 else 2)
        h = max(24, math.ceil(max(float(fmf.height()), float(fm.height()))) + 8)
        sz = QSize(max(28, text_w + pad_x), h)
        self._size_cache_key = cache_key
        self._size_cache_val = sz
        return QSize(sz)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self._measure_size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self._measure_size()

    def _sync_geometry(self) -> None:
        if not _qt_is_valid(self):
            return
        sh = self._measure_size()
        self.setMinimumWidth(sh.width())
        self.setMinimumHeight(sh.height())
        self.setMaximumHeight(sh.height())
        self.updateGeometry()
        self.adjustSize()
        cb = getattr(self, "_on_geometry_changed", None)
        if callable(cb):
            cb()
        self.update()

    def set_badge(self, text: str, role: str | None = None) -> None:
        if role is not None:
            self._role = role
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._sync_geometry()

    def _apply(self, *_args) -> None:
        if not _qt_is_valid(self):
            return
        self._size_cache_key = None
        self._sync_font_metrics()
        self._sync_geometry()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is not None and event.type() in _STATS_BADGE_WATCH_EVENTS:
            self._size_cache_key = None
            self._sync_geometry()

    def paintEvent(self, _event) -> None:  # noqa: N802
        fg_map = {"ok": "ok", "warn": "warn", "err": "err", "accent": "accent", "muted": "muted"}
        bg_map = {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg", "muted": "card2"}
        bg_hex = studio_theme.token(bg_map.get(self._role, "accent_bg"))
        fg_hex = ensure_wcag_contrast(studio_theme.token(fg_map.get(self._role, "accent")), bg_hex, min_ratio=4.5)
        fg = QColor(fg_hex)
        bg = QColor(bg_hex)
        border = QColor(fg.red(), fg.green(), fg.blue(), 46 if studio_theme.is_dark else 34)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(border, 0.9))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        p.setPen(fg)
        p.setFont(self.font())
        p.drawText(self.rect(), Qt.AlignCenter | Qt.TextSingleLine, self.text())
        p.end()


class _CoalescingPlaybackPositionFlusher:
    """Single background daemon thread that coalesces periodic playback position writes off the UI thread."""

    def __init__(self, writer: Callable[[str, int, int], object]) -> None:
        self._writer = writer
        self._cond = threading.Condition()
        self._pending: dict[str, tuple[int, int]] = {}
        self._in_flight: bool = False
        self._closed: bool = False
        self._thread: threading.Thread | None = None

    def enqueue(self, path: str, pos_ms: int, dur_ms: int) -> None:
        clean = str(path or "").strip()
        if not clean:
            return
        with self._cond:
            if self._closed:
                return
            self._pending[clean] = (int(pos_ms), int(dur_ms))
            if self._thread is None or not self._thread.is_alive():
                t = threading.Thread(
                    target=self._run,
                    name="cozone-lib-pos-flush",
                    daemon=True,
                )
                self._thread = t
                t.start()
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._closed:
                    self._cond.wait(timeout=1.0)
                if not self._pending and self._closed:
                    self._cond.notify_all()
                    return
                batch = list(self._pending.items())
                self._pending.clear()
                self._in_flight = True
            try:
                for path, (pos_ms, dur_ms) in batch:
                    try:
                        self._writer(path, pos_ms, dur_ms)
                    except (OSError, RuntimeError, ValueError, TypeError) as exc:
                        _log_debug("Background playback position write skipped: %s", exc)
            finally:
                with self._cond:
                    self._in_flight = False
                    self._cond.notify_all()

    def flush(self, timeout: float = 2.0) -> None:
        """Deterministically drain all coalesced pending writes (falling back inline if worker stopped)."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._cond:
            t = self._thread
            if t is not None and t.is_alive():
                self._cond.notify_all()
                while (self._pending or self._in_flight) and time.monotonic() < deadline:
                    rem = max(0.01, deadline - time.monotonic())
                    self._cond.wait(timeout=rem)
            leftover = list(self._pending.items())
            self._pending.clear()
        for path, (pos_ms, dur_ms) in leftover:
            try:
                self._writer(path, pos_ms, dur_ms)
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                _log_debug("Inline playback position flush skipped: %s", exc)

    def close(self, timeout: float = 2.0) -> None:
        self.flush(timeout=timeout)
        with self._cond:
            self._closed = True
            t = self._thread
            self._cond.notify_all()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=max(0.05, float(timeout)))
        with self._cond:
            self._thread = None


class LibraryPage(QWidget):
    """Single-window Studio Library Gallery with filters, Toolbox, Recovery & Embedded Lightbox."""

    open_in_cinema_requested = Signal(str, int)  # (local_video_path, resume_ms)
    enqueue_in_music_requested = Signal(object)  # list[str] of local audio paths
    open_capture_requested = Signal()
    repair_index_requested = Signal()

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._shut = False
        self._op: OpWorker | None = None
        self._op_kind: str = ""
        self._query_gen: int = 0
        self._query_wk: FnWorker | None = None
        self_ref = weakref.ref(self)

        def _cleanup_query_on_destroy(*_args) -> None:
            w = self_ref()
            if w is None:
                return
            wk = w.__dict__.get("_query_wk")
            w.__dict__["_query_wk"] = None
            if wk is not None:
                try:
                    wk.cancel()
                except (RuntimeError, AttributeError):
                    pass
                disconnect_all(wk.done)
                release(wk)

        try:
            self.destroyed.connect(_cleanup_query_on_destroy)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self._skeleton_loading: bool = False
        self._viewer: ViewerDialog | None = None
        self._organize_dlg: LibraryOrganizeDialog | None = None
        self._src_filter: str | None = None
        self._empty_mode: str = "healthy_empty"
        self._total = 0
        self._current_index = -1
        self._initial_loaded: bool = False
        self._combos_populated: bool = False
        self._lightbox_built: bool = False
        self._playback_store = LibraryPlaybackStore()
        self._pos_flusher = _CoalescingPlaybackPositionFlusher(self._playback_store.save_position)
        self._active_media_path: str = ""
        self._media_hooked_player = None
        self._hooked_mp = None
        self._last_saved_pos_ms: int = 0
        self._last_saved_ts: float = 0.0
        self._pending_resume_ms: int = 0
        self._pending_autoplay: bool = False
        self._in_auto_next_jump: bool = False

        self._thumbs = ThumbLoader(parent=self, long_side=220)
        self.model = StudioLibraryModel(self._thumbs, self)
        self.model.set_defer_thumb_requests(True)
        self.model.more_requested.connect(self._load_more)
        self._viewport_sync_timer = QTimer(self, singleShot=True, interval=16, timeout=self._sync_visible_viewport_range)
        self._fading_keys: set[str] = set()
        self._thumb_fade_clock = bind_frame_clock(self, self._on_thumb_fade_frame)
        self._thumbs.ready.connect(self._on_thumb_fade_kick)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.stage_stack = FadeSlideStack(self)
        outer.addWidget(self.stage_stack, 1)

        # Page 0: Gallery workspace
        gallery = QWidget(self.stage_stack)
        root = QVBoxLayout(gallery)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(12)

        # Damaged library recovery banner (only shown when host._lib_problem set)
        self.restore_banner = StudioCard(gallery, padding=(12, 10, 12, 10), spacing=6)
        rlay = self.restore_banner.body_layout()
        rrow = QHBoxLayout()
        self.restore_lbl = QLabel("索引可能损坏。恢复会保留作品文件和收藏快照", self.restore_banner)
        self.restore_lbl.setWordWrap(True)
        self.restore_btn = QPushButton("恢复索引", self.restore_banner)
        self.restore_btn.setProperty("tier", "primary")
        self.restore_btn.clicked.connect(self._open_restore)
        rrow.addWidget(self.restore_lbl, 1)
        rrow.addWidget(self.restore_btn)
        rlay.addLayout(rrow)
        self.restore_banner.hide()
        root.addWidget(self.restore_banner)

        # Unified Studio 3.5 Page Header
        self.stats_badge = _LibraryStatsBadge("加载中", "muted", gallery)
        self.view_mode_seg = PillSegment([("grid", "网格"), ("list", "列表")], gallery)
        self.view_mode_seg.changed.connect(self._set_view_mode)

        self.page_header = StudioPageHeader(
            "作品库",
            badge=self.stats_badge,
            segment=self.view_mode_seg,
            parent=gallery,
        )
        self._header_left_lay: QVBoxLayout | None = None
        self._header_trow_lay: QHBoxLayout | None = None
        self._stats_badge_wrap_row: QHBoxLayout | None = None
        self._stats_badge_wrapped: bool = False
        _hdr_outer = self.page_header.layout()
        if _hdr_outer is not None and _hdr_outer.count() > 0:
            _left_item = _hdr_outer.itemAt(0)
            if _left_item is not None and isinstance(_left_item.layout(), QVBoxLayout):
                self._header_left_lay = _left_item.layout()
                if self._header_left_lay.count() > 0:
                    _tr_item = self._header_left_lay.itemAt(0)
                    if _tr_item is not None and isinstance(_tr_item.layout(), QHBoxLayout):
                        self._header_trow_lay = _tr_item.layout()
                        self._header_trow_lay.setAlignment(self.stats_badge, Qt.AlignVCenter)
        self.stats_badge._on_geometry_changed = self._sync_stats_badge_layout
        self.tile_slider = _LibraryClickJumpSlider(Qt.Horizontal, gallery)
        self.tile_slider.setObjectName("libraryTileZoomSlider")
        self.tile_slider.setRange(150, 260)
        self.tile_slider.setSingleStep(5)
        self.tile_slider.setPageStep(10)
        self.tile_slider.setValue(_TILE_W)
        self.tile_slider.setFixedWidth(72)
        self.tile_slider.setToolTip("调整缩略图大小")
        self.tile_slider.valueChanged.connect(self._set_tile_width)
        self.page_header.add_action(self.tile_slider)

        self.multi_select_btn = QPushButton("多选", gallery)
        self.multi_select_btn.setProperty("pill", True)
        self.multi_select_btn.setCheckable(True)
        self.multi_select_btn.setCursor(Qt.PointingHandCursor)
        self.multi_select_btn.setToolTip("点击作品或复选框选择")
        self.multi_select_btn.toggled.connect(self._toggle_multi_select)
        self.page_header.add_action(self.multi_select_btn)

        self.clean_missing_btn = QPushButton("清理失效记录", gallery)
        self.clean_missing_btn.setObjectName("libraryCleanMissingBtn")
        self.clean_missing_btn.setProperty("pill", True)
        self.clean_missing_btn.setCursor(Qt.PointingHandCursor)
        self.clean_missing_btn.setToolTip("清理缺失文件的索引记录")
        self.clean_missing_btn.clicked.connect(lambda: self.clean_missing_records())
        self.page_header.add_action(self.clean_missing_btn)

        # Compatibility buttons consolidated into "工具 ▾" menu to avoid 8-button header clutter
        self.select_all_btn = QPushButton("全选", gallery)
        self.select_all_btn.clicked.connect(self._toggle_select_all)
        self.select_all_btn.hide()

        self.seen_all_btn = QPushButton("标为已看", gallery)
        self.seen_all_btn.clicked.connect(self._mark_all_seen)
        self.seen_all_btn.hide()

        self.scan_btn = QPushButton("重建索引", gallery)
        self.scan_btn.clicked.connect(self._rescan)
        self.scan_btn.hide()

        self.toolbox_btn = QPushButton("工具箱", gallery)
        self.toolbox_btn.setCheckable(True)
        self.toolbox_btn.clicked.connect(self._toggle_toolbox)
        self.toolbox_btn.hide()

        self.tools_menu_btn = QPushButton("工具", gallery)
        self.tools_menu_btn.setProperty("tier", "primary")
        self.tools_menu_btn.setCursor(Qt.PointingHandCursor)
        self.tools_menu_btn.setToolTip("批量操作、索引和收藏快照")
        tools_menu = QMenu(self.tools_menu_btn)
        tools_menu.addAction("全选 / 取消全选", self._toggle_select_all)
        tools_menu.addAction("全部标为已看", self._mark_all_seen)
        tools_menu.addAction("重建作品库索引", self._rescan)
        tools_menu.addAction("清理失效记录", self.clean_missing_records)
        tools_menu.addAction("重链缺失目录…", self.open_relink_missing_dialog)
        tools_menu.addSeparator()
        tools_menu.addAction("整理范围与标签…", lambda: self.open_organize("filtered"))
        tools_menu.addAction("导出所选 / 全部…", self._export_selected)
        tools_menu.addAction("重命名目录…", self._rename_folder_current)
        tools_menu.addAction("元数据去重…", self._show_duplicates)
        tools_menu.addAction("已删除记录…", self._show_deleted_records)
        tools_menu.addSeparator()
        tools_menu.addAction("导出收藏快照…", self._export_userdata)
        tools_menu.addAction("导入收藏快照…", self._import_userdata)
        self.tools_menu_btn.setMenu(tools_menu)
        self.page_header.add_action(self.tools_menu_btn)
        root.addWidget(self.page_header)

        # Search + Filters
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.search_edit = QLineEdit(gallery)
        self.search_edit.setAccessibleName("搜索作品库")
        self._search_action = self.search_edit.addAction(studio_theme.icon("search", "subtle", 14), QLineEdit.LeadingPosition)
        self._search_timer = QTimer(self, singleShot=True, interval=160, timeout=self._on_debounced_filter)
        self.search_edit.textChanged.connect(lambda _t: self._search_timer.start())
        self.search_edit.returnPressed.connect(self._on_search_return)
        self.search_edit.editingFinished.connect(self._commit_search_history)
        filter_row.addWidget(self.search_edit, 1)

        self.plat_cb = QComboBox(gallery)
        self.plat_cb.addItem("全部平台", None)
        self.plat_cb.currentIndexChanged.connect(self._on_debounced_filter)
        filter_row.addWidget(self.plat_cb)

        self.kind_cb = QComboBox(gallery)
        self.kind_cb.addItem("全部类型", None)
        for k in FILE_KINDS:
            self.kind_cb.addItem(KIND_LABELS[k], k)
        self.kind_cb.currentIndexChanged.connect(self._on_debounced_filter)
        filter_row.addWidget(self.kind_cb)

        self.tag_cb = QComboBox(gallery)
        self.tag_cb.addItem("全部标签", None)
        self.tag_cb.currentIndexChanged.connect(self._on_debounced_filter)
        filter_row.addWidget(self.tag_cb)

        self.sort_cb = QComboBox(gallery)
        self.sort_cb.setObjectName("librarySortCombo")
        self.sort_cb.setToolTip("切换作品排序方式")
        self.sort_cb.addItem("按最近添加", "added")
        self.sort_cb.addItem("按文件大小", "size")
        self.sort_cb.addItem("按发布时间", None)
        self.sort_cb.addItem("按作者名称", "author")
        self.sort_cb.currentIndexChanged.connect(self._on_debounced_filter)
        filter_row.addWidget(self.sort_cb)

        self.fav_btn = QPushButton("只看收藏", gallery)
        self.fav_btn.setProperty("pill", True)
        self.fav_btn.setIcon(studio_theme.icon("star", "warn", 13))
        self.fav_btn.setCheckable(True)
        self.fav_btn.clicked.connect(self.refresh)
        filter_row.addWidget(self.fav_btn)

        self.new_btn = QPushButton("新内容 (0)", gallery)
        self.new_btn.setProperty("pill", True)
        self.new_btn.setCheckable(True)
        self.new_btn.clicked.connect(self.refresh)
        filter_row.addWidget(self.new_btn)

        self.src_chip = QPushButton("", gallery)
        self.src_chip.setProperty("pill", True)
        self.src_chip.clicked.connect(self._clear_src_filter)
        self.src_chip.hide()
        filter_row.addWidget(self.src_chip)
        root.addLayout(filter_row)

        # Instant Multi-Dimension In-Memory Filter Bar (<16ms on 2,000+ items)
        self.instant_filter_bar = QFrame(gallery)
        self.instant_filter_bar.setObjectName("libraryInstantFilterBar")
        ifb_lay = QHBoxLayout(self.instant_filter_bar)
        ifb_lay.setContentsMargins(10, 6, 10, 6)
        ifb_lay.setSpacing(6)

        self._media_kind_lbl = QLabel("类型", self.instant_filter_bar)
        ifb_lay.addWidget(self._media_kind_lbl)

        self._media_kind_group = QButtonGroup(self)
        self._media_kind_group.setExclusive(True)
        self.media_kind_buttons: dict[str, QPushButton] = {}
        _kind_tips = {
            "all": "显示全部媒体类型",
            "video": "筛选视频作品",
            "audio": "筛选音频作品",
            "image": "筛选图片作品",
            "ebook": "筛选电子书文档",
            "archive": "筛选归档压缩包",
        }
        for key, label in MEDIA_KIND_FILTERS:
            btn = QPushButton(label, self.instant_filter_bar)
            btn.setObjectName(f"libraryKindPill_{key}")
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(_kind_tips.get(key, f"筛选{label}"))
            btn.clicked.connect(lambda _checked=False, k=key: self._on_media_kind_pill_clicked(k))
            self._media_kind_group.addButton(btn)
            self.media_kind_buttons[key] = btn
            ifb_lay.addWidget(btn)

        self._ifb_sep = QFrame(self.instant_filter_bar)
        self._ifb_sep.setObjectName("libraryInstantFilterDivider")
        self._ifb_sep.setFixedSize(1, 18)
        ifb_lay.addWidget(self._ifb_sep)

        self.size_bucket_cb = QComboBox(self.instant_filter_bar)
        self.size_bucket_cb.setObjectName("librarySizeBucketCombo")
        self.size_bucket_cb.setToolTip("按文件大小筛选")
        for key, label in SIZE_BUCKET_FILTERS:
            self.size_bucket_cb.addItem(label, key)
        self.size_bucket_cb.currentIndexChanged.connect(self._on_instant_filter_changed)
        ifb_lay.addWidget(self.size_bucket_cb)

        self.existence_cb = QComboBox(self.instant_filter_bar)
        self.existence_cb.setObjectName("libraryExistenceCombo")
        self.existence_cb.setToolTip("按本地状态筛选")
        for key, label in EXISTENCE_FILTERS:
            self.existence_cb.addItem(label, key)
        self.existence_cb.currentIndexChanged.connect(self._on_instant_filter_changed)
        ifb_lay.addWidget(self.existence_cb)

        ifb_lay.addStretch(1)

        self.instant_filter_summary_lbl = QLabel("", self.instant_filter_bar)
        self.instant_filter_summary_lbl.setObjectName("libraryInstantFilterSummary")
        ifb_lay.addWidget(self.instant_filter_summary_lbl)

        self.instant_filter_reset_btn = QPushButton("重置筛选", self.instant_filter_bar)
        self.instant_filter_reset_btn.setObjectName("libraryInstantFilterResetBtn")
        self.instant_filter_reset_btn.setProperty("pill", True)
        self.instant_filter_reset_btn.setCursor(Qt.PointingHandCursor)
        self.instant_filter_reset_btn.setToolTip("清空快速筛选")
        self.instant_filter_reset_btn.clicked.connect(self._reset_instant_filters)
        self.instant_filter_reset_btn.hide()
        ifb_lay.addWidget(self.instant_filter_reset_btn)

        self.relink_missing_btn = QPushButton("重链目录", self.instant_filter_bar)
        self.relink_missing_btn.setObjectName("libraryRelinkMissingBtn")
        self.relink_missing_btn.setProperty("pill", True)
        self.relink_missing_btn.setCursor(Qt.PointingHandCursor)
        self.relink_missing_btn.setToolTip("重链缺失文件目录")
        self.relink_missing_btn.clicked.connect(lambda: self.open_relink_missing_dialog())
        ifb_lay.addWidget(self.relink_missing_btn)

        root.addWidget(self.instant_filter_bar)
        self.model.filter_changed.connect(self._on_model_filter_changed)
        self._apply_instant_filter_bar_theme()

        self.search_history_bar = SearchHistoryBar(gallery, max_visible=8)
        self.search_history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("library", limit=8),
            on_select=self._select_search_history,
            remove_fn=self._remove_search_history,
            clear_fn=self._clear_search_history,
        )
        root.addWidget(self.search_history_bar)

        # Hidden compatibility shell kept for FlowLayout structure contract;
        # batch actions are exclusively surfaced through self.tools_menu_btn ("工具 ▾").
        self.toolbox_card = StudioCard(gallery, padding=(12, 10, 12, 10), spacing=8)
        tb_host = QWidget(self.toolbox_card)
        FlowLayout(tb_host, margin=0, spacing=8)
        self.toolbox_card.body_layout().addWidget(tb_host)
        self.toolbox_section = CollapsibleSection(self.toolbox_card, gallery, expanded=False)
        self.toolbox_card.hide()
        self.toolbox_section.hide()

        # Op progress bar (export / trash / scan)
        self.op_bar = StudioCard(gallery, padding=(12, 8, 12, 8), spacing=6)
        olay = self.op_bar.body_layout()
        orow = QHBoxLayout()
        self.op_lbl = QLabel("", self.op_bar)
        self.op_prog = QProgressBar(self.op_bar)
        self.op_prog.setRange(0, 1000)
        self.op_cancel = QPushButton("取消", self.op_bar)
        self.op_cancel.clicked.connect(self._cancel_op)
        orow.addWidget(self.op_lbl, 1)
        orow.addWidget(self.op_prog, 1)
        orow.addWidget(self.op_cancel)
        olay.addLayout(orow)
        self.op_bar.hide()
        root.addWidget(self.op_bar)

        # Gallery list view + Calm EmptyState stack
        self.gallery_stack = QStackedWidget(gallery)
        self.view = QListView(self.gallery_stack)
        self.view.setViewMode(QListView.IconMode)
        self.view.setResizeMode(QListView.Adjust)
        self.view.setMovement(QListView.Static)
        self.view.setUniformItemSizes(True)
        self.view.setSpacing(8)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setModel(self.model)
        self.delegate = StudioLibraryDelegate(self.view)
        self.delegate.star_clicked.connect(self._on_star_clicked)
        self.delegate.folder_clicked.connect(self._on_folder_clicked)
        self.delegate.toggle_select_triggered.connect(self._toggle_index_selection)
        self.view.setItemDelegate(self.delegate)
        self.view.setMouseTracking(True)
        self.view.doubleClicked.connect(lambda idx: self.open_lightbox(idx.row()))
        self.view.activated.connect(lambda idx: self.open_lightbox(idx.row()))
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._on_context_menu)
        self.view.verticalScrollBar().valueChanged.connect(lambda _v: self._schedule_viewport_sync())
        self.gallery_stack.addWidget(self.view)

        self.empty_state = EmptyState(
            "作品库还是空的",
            "粘贴链接开始首次采集，或导入已有本地作品目录",
            icon_name="grid",
            action_text="去采集",
            on_action=self._on_empty_primary_action,
            secondary_text="导入本地目录",
            on_secondary=self._on_empty_secondary_action,
            parent=self.gallery_stack,
        )
        self.gallery_stack.addWidget(self.empty_state)
        self.loading_skeleton = LibraryGridSkeleton(self.gallery_stack, rows=3)
        self.gallery_stack.addWidget(self.loading_skeleton)
        root.addWidget(self.gallery_stack, 1)

        # Multi-select floating action bar
        self.bulk_bar = QFrame(gallery)
        self.bulk_bar.setObjectName("studioBulkBar")
        lbb = QHBoxLayout(self.bulk_bar)
        lbb.setContentsMargins(14, 8, 14, 8)
        lbb.setSpacing(8)
        self.sel_count_lbl = QLabel("", self.bulk_bar)
        lbb.addWidget(self.sel_count_lbl)
        lbb.addStretch(1)
        for lbl, fn, tier in (
            ("全选已加载", self._select_all_items, "ghost"),
            ("取消选择", self._clear_selection, "ghost"),
            ("收藏", self._toggle_selected_favorite, ""),
            ("编辑标签…", lambda: self.edit_tags(), ""),
            ("整理所选…", lambda: self.open_organize("selected"), ""),
            ("移入回收站", lambda: self.delete_selected(), "danger"),
        ):
            b = QPushButton(lbl, self.bulk_bar)
            if tier:
                b.setProperty("tier", tier)
            b.clicked.connect(fn)
            lbb.addWidget(b)
        self.bulk_bar.hide()
        root.addWidget(self.bulk_bar)

        self.stage_stack.addWidget(gallery)

        # Page 1: Embedded Lightbox Overlay (lazily constructed on first open_lightbox / direct access)
        self._lightbox_placeholder = QWidget(self.stage_stack)
        self.stage_stack.addWidget(self._lightbox_placeholder)

        sc_f = QShortcut(QKeySequence(Qt.Key_F), self.view, lambda: self._toggle_selected_favorite())
        sc_f.setContext(Qt.WidgetWithChildrenShortcut)
        sc_space = QShortcut(QKeySequence(Qt.Key_Space), self.view, self._open_selected_lightbox)
        sc_space.setContext(Qt.WidgetWithChildrenShortcut)
        sc_del = QShortcut(QKeySequence(Qt.Key_Delete), self.view, lambda: self.delete_selected())
        sc_del.setContext(Qt.WidgetWithChildrenShortcut)
        sc_all = QShortcut(QKeySequence.SelectAll, self.view, self._select_all_items)
        sc_all.setContext(Qt.WidgetWithChildrenShortcut)
        self.view.selectionModel().selectionChanged.connect(self._update_bulk_bar)

        host_obj.library_changed.connect(self._on_library_changed)
        _bind_theme_changed(self, "_on_theme_changed")

    def __getattr__(self, name: str):
        if name == "lightbox":
            return self._ensure_lightbox()
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _ensure_lightbox(self) -> LightboxOverlay:
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb):
            return lb
        cls = globals().get("LightboxOverlay")
        if cls is None:
            from .library_lightbox import LightboxOverlay as cls
        lb = cls(self.stage_stack)
        lb.media_backend_created.connect(self._hook_lightbox_player)
        gen_sig = getattr(lb, "playback_generation_changed", None)
        if gen_sig is not None and hasattr(gen_sig, "connect"):
            try:
                gen_sig.connect(self._on_lightbox_playback_generation_changed)
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Lightbox playback_generation_changed hook skipped: %s", exc)
        lb.closed.connect(self._close_lightbox)
        lb.prev_requested.connect(self._lightbox_prev)
        lb.next_requested.connect(self._lightbox_next)
        lb.about_to_change_file.connect(self._on_lightbox_about_to_change_file)
        lb.file_changed.connect(self._on_lightbox_file_changed)
        lb.open_in_cinema_requested.connect(self._handoff_to_cinema)
        lb.enqueue_in_music_requested.connect(self._handoff_to_music)
        lb.favorite_toggled.connect(lambda row: self.set_favorite([row], not bool(row.get("favorite"))))
        lb.tag_added.connect(self._lightbox_add_tag)
        lb.tag_removed.connect(self._lightbox_remove_tag)
        lb.reveal_requested.connect(lambda row, f: self.open_folders([row], select=f))
        lb.trash_requested.connect(lambda row: self.delete_selected([row]))
        lb.popout_viewer_requested.connect(self.open_external_viewer)
        slot = self.__dict__.get("_lightbox_placeholder")
        if slot is not None and _qt_is_valid(slot):
            idx = self.stage_stack.indexOf(slot)
            if idx >= 0:
                self.stage_stack.insertWidget(idx, lb)
                self.stage_stack.removeWidget(slot)
                slot.deleteLater()
                self._lightbox_placeholder = None
            else:
                self.stage_stack.addWidget(lb)
        else:
            self.stage_stack.addWidget(lb)
        self.__dict__["lightbox"] = lb
        self._lightbox_built = True
        return lb

    def _select_search_history(self, query: str) -> None:
        self.search_edit.setText(query)
        self._search_timer.stop()
        self.refresh()

    def _remove_search_history(self, query: str) -> None:
        shared_search_history_store().remove("library", query)
        self.search_history_bar.refresh()

    def _clear_search_history(self) -> None:
        shared_search_history_store().clear("library")
        self.search_history_bar.refresh()

    def _commit_search_history(self) -> None:
        if self._shut:
            return
        kw = self.search_edit.text().strip()
        if len(kw) >= 2 and should_record_query(kw):
            shared_search_history_store().record("library", kw)
            if hasattr(self, "search_history_bar"):
                self.search_history_bar.refresh()

    def _on_search_return(self) -> None:
        self._commit_search_history()
        self._search_timer.stop()
        self.refresh()

    def refresh_search_history(self) -> None:
        if hasattr(self, "search_history_bar"):
            self.search_history_bar.refresh()

    def _apply_instant_filter_bar_theme(self) -> None:
        bar = getattr(self, "instant_filter_bar", None)
        if not _qt_is_valid(bar):
            return
        card_bg = studio_theme.token("card")
        border = studio_theme.token("border")
        divider = studio_theme.token("divider")
        text_col = ensure_wcag_contrast(studio_theme.token("text"), card_bg, min_ratio=4.5)
        muted_col = ensure_wcag_contrast(studio_theme.token("muted"), card_bg, min_ratio=4.5)
        bar.setStyleSheet(
            f"#libraryInstantFilterBar {{ background: {card_bg}; border: 1px solid {border}; border-radius: 10px; }}"
            f"#libraryInstantFilterBar QLabel {{ color: {muted_col}; background: transparent; }}"
            f"#libraryInstantFilterBar QLabel#libraryInstantFilterSummary {{ color: {text_col}; background: transparent; }}"
            f"#libraryInstantFilterDivider {{ background: {divider}; border: none; }}"
        )

    def _on_media_kind_pill_clicked(self, key: str) -> None:
        if self._shut:
            return
        self._on_instant_filter_changed()

    def _selected_media_kind_pill(self) -> str:
        for key, btn in getattr(self, "media_kind_buttons", {}).items():
            if _qt_is_valid(btn) and btn.isChecked():
                return key
        return "all"

    def _on_instant_filter_changed(self, *_args) -> None:
        if self._shut:
            return
        mk = self._selected_media_kind_pill()
        sb = str(self.size_bucket_cb.currentData() or "all") if hasattr(self, "size_bucket_cb") else "all"
        ex = str(self.existence_cb.currentData() or "all") if hasattr(self, "existence_cb") else "all"
        self.model.set_filters(media_kind=mk, size_bucket=sb, existence=ex)
        if ex != "all":
            self.model.probe_source_existence_async()

    def _on_model_filter_changed(self, matched: int, total_loaded: int) -> None:
        if self._shut or not _qt_is_valid(self):
            return
        active = self.model.has_in_memory_filters()
        if hasattr(self, "instant_filter_reset_btn") and _qt_is_valid(self.instant_filter_reset_btn):
            self.instant_filter_reset_btn.setVisible(active)
        if hasattr(self, "instant_filter_summary_lbl") and _qt_is_valid(self.instant_filter_summary_lbl):
            if active:
                ms = float(getattr(self.model, "last_filter_ms", 0.0) or 0.0)
                self.instant_filter_summary_lbl.setText(f"筛选 {matched}/{total_loaded} 条 · {ms:.1f}ms")
            elif total_loaded > 0:
                self.instant_filter_summary_lbl.setText(f"已加载 {total_loaded} 条")
            else:
                self.instant_filter_summary_lbl.setText("")
        if hasattr(self, "gallery_stack") and _qt_is_valid(self.gallery_stack) and not self._skeleton_loading:
            if matched > 0:
                self.gallery_stack.setCurrentWidget(self.view)
            elif total_loaded > 0 or active:
                self._apply_empty_state_mode("filtered_empty", all_items_count=max(total_loaded, self._total))
                self.gallery_stack.setCurrentWidget(self.empty_state)
        self._update_bulk_bar()

    def set_instant_filters(
        self,
        *,
        media_kind: object = _UNSET,
        size_bucket: object = _UNSET,
        existence: object = _UNSET,
    ) -> int:
        """Programmatically set instant filter controls and apply the <16ms in-memory filter."""
        if media_kind is not _UNSET:
            target_mk = "all" if media_kind in (None, "", "all") else str(media_kind).strip().lower()
            btn = self.media_kind_buttons.get(target_mk) or self.media_kind_buttons.get("all")
            if btn is not None and _qt_is_valid(btn):
                btn.blockSignals(True)
                btn.setChecked(True)
                btn.blockSignals(False)
        if size_bucket is not _UNSET and hasattr(self, "size_bucket_cb"):
            target_sb = "all" if size_bucket in (None, "", "all") else str(size_bucket).strip().lower()
            idx = self.size_bucket_cb.findData(target_sb)
            self.size_bucket_cb.blockSignals(True)
            self.size_bucket_cb.setCurrentIndex(max(0, idx))
            self.size_bucket_cb.blockSignals(False)
        if existence is not _UNSET and hasattr(self, "existence_cb"):
            target_ex = "all" if existence in (None, "", "all") else str(existence).strip().lower()
            idx = self.existence_cb.findData(target_ex)
            self.existence_cb.blockSignals(True)
            self.existence_cb.setCurrentIndex(max(0, idx))
            self.existence_cb.blockSignals(False)
        matched = self.model.set_filters(
            media_kind=media_kind,
            size_bucket=size_bucket,
            existence=existence,
        )
        if self.model.active_filters().get("existence") != "all":
            self.model.probe_source_existence_async()
        return matched

    def _reset_instant_filters(self) -> None:
        self.set_instant_filters(media_kind="all", size_bucket="all", existence="all")

    def _sync_stats_badge_layout(self) -> None:
        """Keep stats_badge completely unclipped across DPI scales and narrow widths (e.g. 940x620)."""
        if self._shut or not _qt_is_valid(self) or not _qt_is_valid(getattr(self, "stats_badge", None)):
            return
        left_lay = getattr(self, "_header_left_lay", None)
        trow_lay = getattr(self, "_header_trow_lay", None)
        hdr = getattr(self, "page_header", None)
        if left_lay is None or trow_lay is None or hdr is None or not _qt_is_valid(hdr):
            return
        avail_w = hdr.width()
        if avail_w <= 0:
            avail_w = max(0, self.width() - 48)
        if avail_w <= 0:
            return
        title_w = hdr.title_lbl.sizeHint().width() if hasattr(hdr, "title_lbl") else 66
        badge_w = self.stats_badge.sizeHint().width()
        seg_w = self.view_mode_seg.sizeHint().width() if hasattr(self, "view_mode_seg") else 110
        actions_w = hdr._actions_lay.sizeHint().width() if hasattr(hdr, "_actions_lay") else 300
        row1_needed = title_w + badge_w + seg_w + actions_w + 56
        want_wrap = row1_needed > avail_w if not self._stats_badge_wrapped else row1_needed > (avail_w - 16)
        if want_wrap and not self._stats_badge_wrapped:
            trow_lay.removeWidget(self.stats_badge)
            wrap_row = QHBoxLayout()
            wrap_row.setContentsMargins(0, 0, 0, 0)
            wrap_row.setSpacing(0)
            wrap_row.addWidget(self.stats_badge, 0, Qt.AlignLeft | Qt.AlignVCenter)
            wrap_row.addStretch(1)
            left_lay.addLayout(wrap_row)
            self._stats_badge_wrap_row = wrap_row
            self._stats_badge_wrapped = True
            if hdr.layout() is not None:
                hdr.layout().invalidate()
                hdr.layout().activate()
        elif not want_wrap and self._stats_badge_wrapped:
            wrap_row = self._stats_badge_wrap_row
            if wrap_row is not None:
                wrap_row.removeWidget(self.stats_badge)
                left_lay.removeItem(wrap_row)
                while wrap_row.count():
                    wrap_row.takeAt(0)
                self._stats_badge_wrap_row = None
            trow_lay.insertWidget(1, self.stats_badge, 0, Qt.AlignVCenter)
            self._stats_badge_wrapped = False
            if hdr.layout() is not None:
                hdr.layout().invalidate()
                hdr.layout().activate()

    def _on_theme_changed(self) -> None:
        if self._shut or not _qt_is_valid(self):
            return
        try:
            if _qt_is_valid(getattr(self, "_search_action", None)):
                self._search_action.setIcon(studio_theme.icon("search", "subtle", 14))
            if hasattr(self, "fav_btn") and _qt_is_valid(self.fav_btn):
                self.fav_btn.setIcon(studio_theme.icon("star", "warn", 13))
            self._apply_instant_filter_bar_theme()
            if hasattr(self, "stats_badge") and _qt_is_valid(self.stats_badge):
                self.stats_badge._apply()
            self._sync_stats_badge_layout()
            lb = self.__dict__.get("lightbox")
            if lb is not None and _qt_is_valid(lb) and hasattr(lb, "_refresh_stage_icons"):
                lb._refresh_stage_icons()
            if hasattr(self, "view") and _qt_is_valid(self.view):
                self.view.viewport().update()
        except RuntimeError:
            return

    def focus_item(self, item_id: int, *, fallback_text: str = "", open_lightbox: bool = True) -> bool:
        """Focus (and optionally open in Lightbox) a specific library item by ID, clearing filters if needed."""
        if self._shut or self.lib is None:
            return False
        target_id = int(item_id or 0)
        idx = self.model.index_of_id(target_id) if target_id > 0 else -1
        if idx < 0 and fallback_text:
            self._search_timer.stop()
            self.search_edit.blockSignals(True)
            self.search_edit.setText(str(fallback_text))
            self.search_edit.blockSignals(False)
            self.refresh()
            idx = self.model.index_of_id(target_id) if target_id > 0 else (0 if self.model.rowCount() > 0 else -1)
        if idx < 0 and target_id > 0:
            self._search_timer.stop()
            self._reset_filters()
            idx = self.model.index_of_id(target_id)
        if idx >= 0:
            mi = self.model.index(idx, 0)
            sm = self.view.selectionModel()
            if sm is not None:
                sm.setCurrentIndex(mi, QItemSelectionModel.ClearAndSelect)
            self.view.scrollTo(mi)
            if open_lightbox:
                self.open_lightbox(idx)
            return True
        if fallback_text:
            self._search_timer.stop()
            self.search_edit.blockSignals(True)
            self.search_edit.setText(str(fallback_text))
            self.search_edit.blockSignals(False)
            self.refresh()
        return False

    def _open_selected_lightbox(self) -> None:
        sm = self.view.selectionModel()
        cur = sm.currentIndex() if sm is not None else QModelIndex()
        row = cur.row() if cur.isValid() else 0
        if self.model.rowCount() > row >= 0:
            self.open_lightbox(row)

    @property
    def lib(self):
        return self._host.library

    @property
    def library(self):
        return self._host.library

    @property
    def _lib_problem(self) -> str:
        return str(getattr(self._host, "_lib_problem", "") or "")

    @property
    def s(self):
        return self._host.s

    def _adopt_library(self, lib) -> None:
        adopt_fn = getattr(self._host, "adopt_library", None)
        if callable(adopt_fn):
            adopt_fn(lib)
        else:
            self._host.library = lib
            self._host._lib_problem = ""
        self.refresh()

    def notify(self, text: str, **_kwargs) -> None:
        toast_sig = getattr(self._host, "toast_requested", None)
        if toast_sig is not None and hasattr(toast_sig, "emit"):
            toast_sig.emit(str(text))

    def op_running(self) -> bool:
        return self._op is not None

    def show_new(self, src: str | None = None) -> None:
        self._src_filter = src or None
        if self._src_filter:
            self.src_chip.setText(f"订阅：{src_label(self._src_filter)} ×")
            self.src_chip.show()
            self.new_btn.setChecked(True)
        else:
            self.src_chip.hide()
            self.new_btn.setChecked(True)
        self.stage_stack.setCurrentIndex(0)
        self.refresh()

    def _set_view_mode(self, mode: str) -> None:
        is_list = mode == "list"
        self.delegate.set_view_mode("list" if is_list else "grid")
        self.view.setViewMode(QListView.ListMode if is_list else QListView.IconMode)
        self.view.setSpacing(2 if is_list else 8)
        self.tile_slider.setVisible(not is_list)
        self.view.doItemsLayout()
        self.view.viewport().update()

    def _set_tile_width(self, width: int) -> None:
        self.delegate.set_tile_width(int(width))
        self.view.doItemsLayout()
        self.view.viewport().update()

    def set_sort_mode(self, mode: str | None) -> bool:
        """Select a sort order ('added', 'size', 'date'/None, 'author') on sort_cb and refresh."""
        target = None if mode in (None, "", "date") else str(mode)
        idx = self.sort_cb.findData(target)
        if idx < 0:
            return False
        if self.sort_cb.currentIndex() == idx:
            self.refresh()
        else:
            self.sort_cb.setCurrentIndex(idx)
        return True

    def collect_missing_files(self) -> list[dict]:
        """Collect all indexed file records whose paths no longer exist on disk (read-only)."""
        if self._shut or self.lib is None:
            return []
        plan = plan_orphan_record_cleanup(self.lib)
        return [dict(f) for f in plan.missing_files]

    def relink_missing_files(
        self,
        new_root: str | os.PathLike,
        *,
        apply: bool = False,
        missing_items: list[dict] | None = None,
    ) -> tuple[RelinkPlan, dict | None]:
        """Plan (dry-run) and optionally apply batch missing-file folder relinks by filename + exact byte size."""
        items = list(missing_items) if missing_items is not None else self.collect_missing_files()
        plan = plan_missing_file_relinks(items, new_root)
        if not apply or self._shut or self.lib is None or plan.invalid_root or not plan.matched:
            return plan, None
        receipt = apply_missing_file_relinks(self.lib, plan)
        self.model.invalidate_exists_cache()
        self._populate_filter_combos()
        self.refresh()
        return plan, receipt

    def open_relink_missing_dialog(self, new_root: str | None = None) -> RelinkPlan | None:
        """Interactive dry-run preview & confirmation workflow for batch missing-file folder relinking."""
        if self._shut or self.lib is None:
            if not self._shut:
                self.notify("重链失败：作品库未连接")
            return None
        if self._op is not None:
            self.notify("当前有后台操作正在进行，请稍候再试")
            return None
        missing = self.collect_missing_files()
        if not missing:
            self.notify("未发现缺失文件，无需重链目录")
            return None
        target_root = str(new_root or "").strip()
        if not target_root:
            target_root = QFileDialog.getExistingDirectory(
                self,
                "选择文件迁移后的新根目录",
                str(self._host.s.out_dir or ""),
            )
            if not target_root:
                return None
        plan = plan_missing_file_relinks(missing, target_root)
        if plan.invalid_root:
            self.notify(plan.summary)
            return plan

        dlg = QDialog(self)
        try:
            dlg.setObjectName("libraryRelinkDialog")
            dlg.setWindowTitle("批量重链缺失文件（预检摘要）")
            dlg.resize(680, 440)
            lay = QVBoxLayout(dlg)
            polish_studio_dialog(
                dlg,
                lay,
                "缺失文件重链预检",
                "仅按文件名与精确字节大小唯一匹配，确认前不会改动数据库或磁盘文件",
            )
            preview = QPlainTextEdit(dlg)
            preview.setObjectName("libraryRelinkSummaryView")
            preview.setReadOnly(True)
            preview.setPlainText(plan.summary_text())
            lay.addWidget(preview, 1)

            row = QHBoxLayout()
            apply_btn = QPushButton(f"应用重链（{len(plan.matched)} 项）", dlg)
            apply_btn.setEnabled(bool(plan.matched))
            apply_btn.clicked.connect(dlg.accept)
            cancel_btn = QPushButton("取消", dlg)
            cancel_btn.clicked.connect(dlg.reject)
            style_dialog_buttons(primary=(apply_btn,), pill=(cancel_btn,))
            row.addStretch(1)
            row.addWidget(apply_btn)
            row.addWidget(cancel_btn)
            lay.addLayout(row)

            accepted = dlg.exec() == QDialog.Accepted
        finally:
            dlg.deleteLater()
        if accepted and plan.matched:
            receipt = apply_missing_file_relinks(self.lib, plan)
            self.model.invalidate_exists_cache()
            self._populate_filter_combos()
            self.refresh()
            if receipt.get("error"):
                self.notify(str(receipt["error"]))
            else:
                self.notify(
                    f"已完成重链：{receipt['relinked_files']} 个文件（{receipt['relinked_items']} 个目录更新），"
                    f"跳过 {receipt['skipped']} 项"
                )
        return plan

    def clean_missing_records(self, *, dry_run: bool = False) -> dict[str, int]:
        """Safely prune DB records whose local files no longer exist on disk without ever deleting real files."""
        zero = {"items": 0, "files": 0, "cleaned": 0}
        if self._shut or self.lib is None:
            if not self._shut:
                self._host.toast_requested.emit("清理失败：作品库未连接")
            return zero
        if self._op is not None:
            self._host.toast_requested.emit("当前有后台操作正在进行，请稍候再试")
            return zero
        try:
            plan = plan_orphan_record_cleanup(self.lib)
            if dry_run:
                orphan_items = len(plan.orphan_item_ids) + len(plan.dangling_empty_item_ids)
                missing_files = len(plan.missing_files)
                return {
                    "items": orphan_items,
                    "files": missing_files,
                    "dangling_items": len(plan.dangling_empty_item_ids),
                    "cleaned": orphan_items if orphan_items > 0 else missing_files,
                    "dry_run": 1,
                }
            if not plan.missing_files and not plan.dangling_empty_item_ids:
                self.model.invalidate_exists_cache()
                self._host.toast_requested.emit("未发现失效记录，本地文件均正常")
                return zero
            res = apply_orphan_record_cleanup(self.lib, plan)
            removed_items = int(res.get("items", 0) or 0)
            removed_files = int(res.get("files", 0) or 0)
            cleaned = int(res.get("cleaned", 0) or 0)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            _LOG.warning("Clean missing records failed: %s", exc)
            self._host.toast_requested.emit(f"清理失效记录失败：{exc}")
            return zero
        self.model.invalidate_exists_cache()
        self._populate_filter_combos()
        self.refresh()
        if removed_items > 0:
            self._host.toast_requested.emit(
                f"已清理 {removed_items} 条失效记录（{removed_files} 个缺失文件索引），本地文件未受影响"
            )
        else:
            self._host.toast_requested.emit(
                f"已清理 {removed_files} 条失效文件索引，本地文件未受影响"
            )
        return {"items": removed_items, "files": removed_files, "cleaned": cleaned}

    def _reset_filters(self) -> None:
        self.search_edit.clear()
        self.plat_cb.setCurrentIndex(0)
        self.kind_cb.setCurrentIndex(0)
        self.tag_cb.setCurrentIndex(0)
        self.fav_btn.setChecked(False)
        self.new_btn.setChecked(False)
        self._src_filter = None
        self.src_chip.hide()
        self._reset_instant_filters()
        self.refresh()

    def _clear_src_filter(self) -> None:
        self._src_filter = None
        self.src_chip.hide()
        self.refresh()

    def _apply_filter_combo_options(
        self,
        platform_options: Sequence[tuple[str, int]],
        tag_options: Sequence[tuple[str, int]],
    ) -> None:
        cur_p = self.plat_cb.currentData()
        cur_t = self.tag_cb.currentData()
        self.plat_cb.blockSignals(True)
        self.plat_cb.clear()
        self.plat_cb.addItem("全部平台", None)
        for p, cnt in platform_options:
            self.plat_cb.addItem(f"{_label_platform(p)} ({cnt})", p)
        pi = self.plat_cb.findData(cur_p)
        self.plat_cb.setCurrentIndex(max(0, pi))
        self.plat_cb.blockSignals(False)

        self.tag_cb.blockSignals(True)
        self.tag_cb.clear()
        self.tag_cb.addItem("全部标签", None)
        for tag_name, cnt in tag_options:
            self.tag_cb.addItem(f"#{tag_name} ({cnt})", tag_name)
        ti = self.tag_cb.findData(cur_t)
        self.tag_cb.setCurrentIndex(max(0, ti))
        self.tag_cb.blockSignals(False)
        self._combos_populated = True

    def _populate_filter_combos(self) -> None:
        if self.lib is None:
            return
        try:
            plat_opts = list(self.lib.platform_options())
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            _LOG.warning("Failed to load platform filter options: %s", exc)
            plat_opts = []
        try:
            tag_opts = list(self.lib.all_tags(limit=200))
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            _LOG.warning("Failed to load tag filter options: %s", exc)
            tag_opts = []
        self._apply_filter_combo_options(plat_opts, tag_opts)

    def _current_query(self) -> dict:
        text = self.search_edit.text().strip()
        tag = self.tag_cb.currentData()
        if text.startswith("#") and " " not in text and len(text) > 1 and tag is None:
            tag = text[1:]
            text = ""
        return {
            "text": text,
            "platform": self.plat_cb.currentData(),
            "kind": self.kind_cb.currentData(),
            "tag": tag,
            "favorite": True if self.fav_btn.isChecked() else None,
            "new": True if self.new_btn.isChecked() else None,
            "src": self._src_filter,
            "sort": self.sort_cb.currentData(),
        }

    def _has_active_filters(self) -> bool:
        q = self._current_query()
        return bool(
            q["text"]
            or q["platform"]
            or q["kind"]
            or q["tag"]
            or q["favorite"]
            or q["new"]
            or q["src"]
            or self.model.has_in_memory_filters()
        )

    def _apply_empty_state_mode(self, mode: str, *, all_items_count: int = 0) -> None:
        self._empty_mode = mode
        if mode == "damaged":
            self.empty_state.set_content(
                "作品库索引异常",
                "检测到本地索引损坏或无法读取。恢复索引会保留已有作品文件与收藏快照",
                icon_name="alert-triangle",
                action_text="恢复索引",
                secondary_text="",
            )
        elif mode == "filtered_empty":
            sub = (
                f"作品库共有 {all_items_count} 条作品，清空筛选条件即可查看全部"
                if all_items_count > 0
                else "当前筛选条件下没有匹配内容，可清空筛选或前往采集"
            )
            sec = "" if all_items_count > 0 else "去采集"
            self.empty_state.set_content(
                "没有匹配当前筛选的作品",
                sub,
                icon_name="search",
                action_text="清空筛选条件",
                secondary_text=sec,
            )
        elif mode == "unavailable":
            self.empty_state.set_content(
                "作品库暂不可用",
                "当前未连接作品库索引，可先前往采集任务",
                icon_name="grid",
                action_text="去采集",
                secondary_text="",
            )
        else:
            self.empty_state.set_content(
                "作品库还是空的",
                "粘贴链接开始首次采集，或导入已有本地作品目录",
                icon_name="grid",
                action_text="去采集",
                secondary_text="导入本地目录",
            )

    def _go_capture(self) -> None:
        self.open_capture_requested.emit()
        try:
            win = self.window()
        except RuntimeError:
            win = None
        if win is not None and win is not self:
            sw = getattr(win, "switch_page", None)
            if callable(sw):
                sw("capture")

    def _import_local_directory(self) -> None:
        if self.lib is None or self._op is not None:
            return
        folder = QFileDialog.getExistingDirectory(self, "选择要导入的本地作品目录", str(self._host.s.out_dir or ""))
        if not folder:
            return
        skip = self._host.s.bt_skip_dirs()
        lib = self.lib

        def _work(stop, report):
            return lib.scan(folder, progress_cb=lambda n, msg: report(n, 0, msg), stop=stop, skip=skip)

        self._start_op(_work, "正在导入本地目录作品…", kind="scan")

    def _on_empty_primary_action(self) -> None:
        if self._empty_mode == "damaged":
            self.repair_index_requested.emit()
            self._open_restore()
        elif self._empty_mode == "filtered_empty":
            self._reset_filters()
        else:
            self._go_capture()

    def _on_empty_secondary_action(self) -> None:
        if self._empty_mode == "filtered_empty":
            self._go_capture()
        elif self._empty_mode == "healthy_empty":
            self._import_local_directory()

    def _mark_runtime_library_damaged(self, reason: str) -> None:
        idx = getattr(self._host, "_indexer", None)
        if idx is not None:
            try:
                idx.stop()
            except (RuntimeError, OSError, AttributeError) as exc:
                _LOG.debug("Indexer stop skipped during damage handling: %s", exc)
            self._host._indexer = None
        cur_lib = self.lib
        if cur_lib is not None:
            try:
                close_fn = getattr(cur_lib, "close_all", None) or cur_lib.close
                close_fn()
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                _LOG.debug("Library close skipped during damage handling: %s", exc)
        self._host.library = None
        if reason:
            self._host._lib_problem = reason
        else:
            from ..library_restore import damaged_library

            self._host._lib_problem = damaged_library(library_file()) or "数据库索引损坏"

    @property
    def is_loading(self) -> bool:
        return bool(
            self._skeleton_loading
            or self._query_wk is not None
            or (self._op is not None and self._op_kind == "scan" and self.model.rowCount() == 0)
        )

    def set_loading(self, active: bool) -> None:
        """Explicitly toggle gallery grid shimmer skeleton loading state."""
        if self._shut:
            return
        self._skeleton_loading = bool(active)
        if self._skeleton_loading:
            self.gallery_stack.setCurrentWidget(self.loading_skeleton)
        else:
            self.gallery_stack.setCurrentWidget(self.view if self.model.rowCount() > 0 else self.empty_state)

    def _cancel_async_query(self) -> None:
        self._query_gen += 1
        q_wk = self._query_wk
        self._query_wk = None
        if q_wk is not None and _qt_is_valid(q_wk):
            try:
                q_wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Async query cancel skipped: %s", exc)
            try:
                disconnect_all(q_wk.done)
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Async query signal disconnect skipped: %s", exc)
            release(q_wk)

    def _on_debounced_filter(self, *_args) -> None:
        if self._shut:
            return
        if self._total >= 200 and self.lib is not None:
            self.refresh_async()
        else:
            self.refresh()

    def refresh_async(self, *, populate_combos: bool = False) -> int:
        """Non-blocking async SQLite search/filter displaying grid shimmer skeleton when loading."""
        self._initial_loaded = True
        if self._shut or self.lib is None:
            self.refresh()
            return self._query_gen
        self._cancel_async_query()
        self._query_gen += 1
        gen = self._query_gen
        q = self._current_query()
        lib = self.lib
        want_combos = bool(populate_combos or not self._combos_populated)
        self.restore_banner.hide()
        self.stats_badge.set_badge("筛选中", "accent")
        self.gallery_stack.setCurrentWidget(self.loading_skeleton)

        def _work(stop):
            try:
                if stop():
                    return None
                plat_opts = list(lib.platform_options()) if want_combos else None
                if stop():
                    return None
                tag_opts = list(lib.all_tags(limit=200)) if want_combos else None
                if stop():
                    return None
                rows = lib.search(**q, limit=_PAGE_SIZE)
                if stop():
                    return None
                total = lib.count(
                    text=q["text"],
                    platform=q["platform"],
                    kind=q["kind"],
                    tag=q["tag"],
                    favorite=q["favorite"],
                    new=q["new"],
                    src=q["src"],
                )
                stats = lib.stats()
                n_new = lib.count_new()
                return (rows, total, stats, n_new, plat_opts, tag_opts)
            finally:
                try:
                    lib.close()
                except (sqlite3.Error, OSError, RuntimeError) as exc:
                    _LOG.debug("Async query worker lib.close() skipped: %s", exc)

        q_wk = FnWorker(_work, abandon=True)
        self._query_wk = q_wk
        QObject.connect(
            q_wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=q_wk: self._on_async_query_done(g, wk, res, err),
            Qt.QueuedConnection,
        )
        q_wk.start()
        return gen

    def _on_async_query_done(self, gen: int, q_wk: FnWorker, payload: object, err: object) -> None:
        if q_wk is not None:
            disconnect_all(q_wk.done)
        release(q_wk)
        if self._query_wk is q_wk:
            self._query_wk = None
        if not shiboken6.isValid(self) or self._shut or gen != self._query_gen:
            return
        plat_opts = None
        tag_opts = None
        if err is not None:
            from ...core import userdata

            msg = str(err)
            if userdata.damage_error(msg) or "malformed" in msg.lower() or "not a database" in msg.lower():
                self._mark_runtime_library_damaged(msg)
                self.restore_banner.setVisible(True)
                self.stats_badge.set_badge("索引待恢复", "warn")
                self.model.reset_rows([], has_more=False)
                self._apply_empty_state_mode("damaged")
                self.gallery_stack.setCurrentWidget(self.empty_state)
                self._update_bulk_bar()
                return
            rows, total, stats, n_new = [], 0, {}, 0
        elif isinstance(payload, tuple) and len(payload) == 6:
            rows, total, stats, n_new, plat_opts, tag_opts = payload
        elif isinstance(payload, tuple) and len(payload) == 4:
            rows, total, stats, n_new = payload
        else:
            return
        if plat_opts is not None and tag_opts is not None:
            self._apply_filter_combo_options(plat_opts, tag_opts)
        self._skeleton_loading = False
        sel_ids = {int(r.get("id") or 0) for r in self._selected_rows()}
        self._apply_query_results(rows, total, stats, n_new, sel_ids=sel_ids)

    def _apply_query_results(
        self,
        rows: list[dict],
        total: int,
        stats: dict,
        n_new: int,
        *,
        sel_ids: set[int] | None = None,
    ) -> None:
        self._total = int(total)
        all_items_count = int(stats.get("items") or 0)
        has_more = len(rows) < total and len(rows) == _PAGE_SIZE
        did_reset = self.model.sync_rows(rows, has_more=has_more)
        if did_reset and sel_ids and rows:
            sm = self.view.selectionModel()
            sm.blockSignals(True)
            sel = QItemSelection()
            for r_idx in range(len(rows)):
                rid = int(rows[r_idx].get("id") or 0)
                if rid in sel_ids:
                    mi = self.model.index(r_idx, 0)
                    sel.select(mi, mi)
            if not sel.isEmpty():
                sm.select(sel, QItemSelectionModel.ClearAndSelect)
            sm.blockSignals(False)
        if not self.model.rows:
            if all_items_count > 0 or self._has_active_filters():
                self._apply_empty_state_mode("filtered_empty", all_items_count=all_items_count)
            else:
                self._apply_empty_state_mode("healthy_empty", all_items_count=0)
        if self._skeleton_loading or (self._op is not None and self._op_kind == "scan" and not self.model.rows):
            self.gallery_stack.setCurrentWidget(self.loading_skeleton)
        else:
            self.gallery_stack.setCurrentWidget(self.view if self.model.rows else self.empty_state)
        self.new_btn.setText(f"新内容 ({n_new})")
        self.seen_all_btn.setEnabled(n_new > 0)
        tot_bytes = int(stats.get("bytes") or stats.get("size") or 0)
        tot_files = int(stats.get("files") or 0)
        size_txt = fmt_bytes(tot_bytes) if tot_bytes > 0 else "0 B"
        self.stats_badge.set_badge(f"{total} 条作品 · {tot_files} 文件 · {size_txt}", "accent")
        self._sync_stats_badge_layout()
        self._update_bulk_bar()
        if self.isVisible():
            self._schedule_viewport_sync()

    def refresh(self) -> None:
        if self._shut:
            return
        self._initial_loaded = True
        self._cancel_async_query()
        self._skeleton_loading = False
        if self.lib is None:
            has_prob = bool(self._host._lib_problem)
            self.restore_banner.setVisible(has_prob)
            self.stats_badge.set_badge("索引待恢复" if has_prob else "未连接", "warn")
            self.model.reset_rows([], has_more=False)
            self._apply_empty_state_mode("damaged" if has_prob else "unavailable")
            self.gallery_stack.setCurrentWidget(self.empty_state)
            self._update_bulk_bar()
            return
        if not self._combos_populated:
            self._populate_filter_combos()
        sel_ids = {int(r.get("id") or 0) for r in self._selected_rows()}
        self.restore_banner.hide()
        q = self._current_query()
        try:
            rows = self.lib.search(**q, limit=_PAGE_SIZE)
            total = self.lib.count(
                text=q["text"],
                platform=q["platform"],
                kind=q["kind"],
                tag=q["tag"],
                favorite=q["favorite"],
                new=q["new"],
                src=q["src"],
            )
            stats = self.lib.stats()
            n_new = self.lib.count_new()
        except sqlite3.DatabaseError as exc:
            from ...core import userdata

            msg = str(exc)
            if userdata.damage_error(msg) or "malformed" in msg.lower() or "not a database" in msg.lower():
                self._mark_runtime_library_damaged(msg)
                self.restore_banner.setVisible(True)
                self.stats_badge.set_badge("索引待恢复", "warn")
                self.model.reset_rows([], has_more=False)
                self._apply_empty_state_mode("damaged")
                self.gallery_stack.setCurrentWidget(self.empty_state)
                self._update_bulk_bar()
                return
            rows, total, stats, n_new = [], 0, {}, 0
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            _LOG.warning("Library refresh query failed: %s", exc)
            rows, total, stats, n_new = [], 0, {}, 0
        self._apply_query_results(rows, total, stats, n_new, sel_ids=sel_ids)

    def _toggle_multi_select(self, checked: bool) -> None:
        self.delegate.set_multi_select(checked)
        self.view.viewport().update()
        self._update_bulk_bar()

    def _toggle_index_selection(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        sm = self.view.selectionModel()
        sm.select(index, QItemSelectionModel.Toggle)
        sm.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        self.view.viewport().update()

    def _select_all_items(self) -> None:
        n = self.model.rowCount()
        if n <= 0:
            return
        sm = self.view.selectionModel()
        sel = QItemSelection(self.model.index(0, 0), self.model.index(n - 1, 0))
        sm.select(sel, QItemSelectionModel.ClearAndSelect)
        self.view.viewport().update()

    def _toggle_select_all(self) -> None:
        n = self.model.rowCount()
        if n <= 0:
            return
        if len(self._selected_rows()) >= n:
            self._clear_selection()
        else:
            self._select_all_items()

    def _clear_selection(self) -> None:
        self.view.selectionModel().clearSelection()
        if hasattr(self, "multi_select_btn") and self.multi_select_btn.isChecked():
            self.multi_select_btn.setChecked(False)
        self.view.viewport().update()

    def _update_bulk_bar(self) -> None:
        sel = self._selected_rows()
        multi_on = hasattr(self, "multi_select_btn") and self.multi_select_btn.isChecked()
        show = bool(sel or multi_on)
        self.bulk_bar.setVisible(show)
        if show:
            if sel:
                self.sel_count_lbl.setText(f"已选中 {len(sel)} 条作品")
            else:
                self.sel_count_lbl.setText("点击作品以选择")
        if hasattr(self, "select_all_btn"):
            n = self.model.rowCount()
            self.select_all_btn.setText("取消全选" if n > 0 and len(sel) >= n else "全选")

    def _load_more(self) -> None:
        if self.lib is None or not self.model.rows:
            return
        q = self._current_query()
        after = page_after(self.model.rows[-1], q["sort"])
        try:
            more = self.lib.search(**q, limit=_PAGE_SIZE, after=after)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            _LOG.warning("Library load_more query failed: %s", exc)
            return
        has_more = len(self.model.rows) + len(more) < self._total and len(more) == _PAGE_SIZE
        self.model.append_rows(more, has_more=has_more)

    def _on_library_changed(self) -> None:
        self._populate_filter_combos()
        self.refresh()

    def _selected_rows(self) -> list[dict]:
        rows: list[dict] = []
        seen: set[int] = set()
        for idx in self.view.selectionModel().selectedIndexes():
            r = self.model.row_at(idx.row())
            if r is not None:
                rid = int(r.get("id") or 0)
                if rid not in seen:
                    seen.add(rid)
                    rows.append(r)
        return rows

    def _on_star_clicked(self, row_idx: int) -> None:
        r = self.model.row_at(row_idx)
        if r is not None:
            self.set_favorite([r], not bool(r.get("favorite")))

    def _on_folder_clicked(self, row_idx: int) -> None:
        r = self.model.row_at(row_idx)
        if r is not None:
            self.open_folders([r])

    def _on_thumb_fade_kick(self, key: str, _image: object) -> None:
        if key and str(key) in self.model._pix_loaded_at:
            self._fading_keys.add(str(key))
        if hasattr(self, "_thumb_fade_clock") and self._thumb_fade_clock is not None:
            if self.isVisible() and motion_enabled(self) and (self._fading_keys or self.model._pix_loaded_at):
                self._thumb_fade_clock.set_active(True)

    def _on_thumb_fade_frame(self, _now: float) -> None:
        if not self.isVisible() or not motion_enabled(self):
            self._fading_keys.clear()
            if hasattr(self, "_thumb_fade_clock") and self._thumb_fade_clock is not None:
                self._thumb_fade_clock.set_active(False)
            return
        now = time.perf_counter()
        loaded_at = self.model._pix_loaded_at
        if self._fading_keys:
            candidates = list(self._fading_keys)
        else:
            candidates = [k for k, ts in loaded_at.items() if (now - ts) < 0.24]

        still_fading = False
        repaint_keys: list[str] = []
        for key in candidates:
            ts = loaded_at.get(key)
            if ts is None:
                self._fading_keys.discard(key)
                continue
            repaint_keys.append(key)
            if (now - ts) < 0.24:
                still_fading = True
            else:
                self._fading_keys.discard(key)

        viewport = self.view.viewport()
        vp_rect = viewport.rect()
        dirty = QRegion()
        for key in repaint_keys:
            try:
                row_idx = self.model.index_of_id(int(key))
            except (TypeError, ValueError):
                row_idx = -1
            if row_idx < 0:
                continue
            rect = self.view.visualRect(self.model.index(row_idx, 0))
            if rect.isValid() and not rect.isEmpty() and rect.intersects(vp_rect):
                dirty += rect.adjusted(-2, -2, 2, 2)
        if not dirty.isEmpty():
            viewport.update(dirty)

        if not still_fading and hasattr(self, "_thumb_fade_clock") and self._thumb_fade_clock is not None:
            self._thumb_fade_clock.set_active(False)

    def _schedule_viewport_sync(self) -> None:
        if self._shut or not self.isVisible():
            return
        if not self._viewport_sync_timer.isActive():
            self._viewport_sync_timer.start()

    def _sync_visible_viewport_range(self) -> None:
        if self._shut or not self.isVisible():
            return
        total_rows = self.model.rowCount()
        if total_rows <= 0:
            self.model.set_visible_row_range(0, 23, overscan=6)
            self.model.set_defer_thumb_requests(False)
            return
        vp = self.view.viewport()
        vp_rect = vp.rect()
        if vp_rect.isEmpty():
            self.model.set_visible_row_range(0, min(total_rows - 1, 23), overscan=6)
            self.model.set_defer_thumb_requests(False)
            return
        top_idx = self.view.indexAt(QPoint(16, 16))
        first_row = top_idx.row() if top_idx.isValid() else 0
        tile_w = max(140, int(getattr(self.delegate, "_tile_w", _TILE_W)))
        cols = 1 if self.view.viewMode() == QListView.ListMode else max(1, vp_rect.width() // max(1, tile_w + 10))
        row_h = 68 if self.view.viewMode() == QListView.ListMode else max(160, int(tile_w * 0.75) + 76)
        vis_rows = max(1, (vp_rect.height() + row_h - 1) // row_h + 1)
        last_row = min(total_rows - 1, first_row + cols * vis_rows)
        self.model.set_visible_row_range(first_row, last_row, overscan=max(6, cols * 2))
        self.model.set_defer_thumb_requests(False)
        self.model.probe_visible_existence_async()

    def showEvent(self, event) -> None:  # noqa: N802
        # Defer ThumbLoader thread wakeup during synchronous showEvent (< 16ms frame budget)
        self.model.set_defer_thumb_requests(True)
        super().showEvent(event)
        if not self._shut:
            self._sync_stats_badge_layout()
            if not self._initial_loaded:
                self._initial_loaded = True
                if self.lib is None:
                    self.refresh()
                else:
                    self.refresh_async(populate_combos=True)
            self._viewport_sync_timer.start(0)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if not self._shut:
            self._sync_stats_badge_layout()
            if self.isVisible():
                self._schedule_viewport_sync()

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._viewport_sync_timer.isActive():
            self._viewport_sync_timer.stop()
        self.model.set_defer_thumb_requests(True)
        self._cancel_async_query()
        self._fading_keys.clear()
        clk = getattr(self, "_thumb_fade_clock", None)
        if clk is not None and _qt_is_valid(clk):
            try:
                clk.set_active(False)
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Thumb fade clock deactivate skipped: %s", exc)
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb):
            mp = getattr(lb, "_mp", None)
            has_media_bar = bool(hasattr(lb, "_media_bar") and lb._media_bar.isVisible())
            if mp is not None or has_media_bar or self._active_media_path:
                self.stop_lightbox_playback()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        try:
            self._flush_lightbox_playback()
            self._pos_flusher.flush()
            self._playback_store.flush()
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            _LOG.debug("Playback flush during closeEvent skipped: %s", exc)
        super().closeEvent(event)

    def _toggle_selected_favorite(self) -> None:
        sel = self._selected_rows()
        if not sel:
            return
        all_fav = all(r.get("favorite") for r in sel)
        self.set_favorite(sel, not all_fav)

    # ------------------------------------------------------------------ ViewerDialog host contract & mutations
    def mark_seen(self, rows: list[dict]) -> int:
        if self.lib is None:
            return 0
        targets = [r for r in rows if r and r.get("is_new")]
        if not targets:
            return 0
        ids = [int(r["id"]) for r in targets]
        n = self.lib.mark_seen(ids)
        for r in targets:
            r["is_new"] = 0
        self.model.notify_ids(set(ids))
        n_new = self.lib.count_new()
        self.new_btn.setText(f"新内容 ({n_new})")
        self.seen_all_btn.setEnabled(n_new > 0)
        return n

    def set_favorite(self, rows: list[dict], on: bool) -> int:
        if self.lib is None or not rows:
            if rows and self.lib is None:
                self._host.toast_requested.emit("收藏失败：作品库未连接")
            return 0
        ids = [int(r["id"]) for r in rows if r]
        try:
            n = self.lib.set_favorite(ids, on=bool(on))
        except Exception as exc:
            self._host.toast_requested.emit(f"收藏更新失败：{exc}")
            return 0
        for r in rows:
            if r:
                r["favorite"] = 1 if on else 0
        self.model.notify_ids(set(ids))
        lb = self.__dict__.get("lightbox")
        if self.stage_stack.currentIndex() == 1 and lb is not None and _qt_is_valid(lb):
            lb.refresh_meta()
        self._host.toast_requested.emit("已收藏" if on else "已取消收藏")
        return n

    def edit_tags(self, rows: list[dict] | None = None, text: str | None = None) -> bool:
        if self.lib is None:
            self._host.toast_requested.emit("标签更新失败：作品库未连接")
            return False
        targets = [r for r in (self._selected_rows() if rows is None else rows) if r]
        if not targets:
            self._host.toast_requested.emit("请先选择要编辑标签的作品")
            return False
        common = tag_list(targets[0]) if len(targets) == 1 else []
        if text is None:
            val, ok = studio_prompt(
                self,
                "编辑标签",
                "输入逗号分隔的标签：",
                text=", ".join(common),
                placeholder="例如：4K, 收藏, 教程",
            )
            if not ok:
                return False
            text = val
        wanted = normalize_tags(text)
        ids = [int(r["id"]) for r in targets]
        old_common = set(t.casefold() for t in common)
        new_cf = set(t.casefold() for t in wanted)
        add = [t for t in wanted if t.casefold() not in old_common]
        rem = [t for t in common if t.casefold() not in new_cf]
        try:
            scope = self.lib.capture_scope(rows=targets)
            self.lib.organize_scope(scope, add_tags=add, remove_tags=rem)
            for r in targets:
                r["tags"] = ",".join(self.lib.tags_of(int(r["id"]))) or None
        except Exception as exc:
            self._host.toast_requested.emit(f"编辑标签失败：{exc}")
            return False
        self.model.notify_ids(set(ids))
        self._populate_filter_combos()
        lb = self.__dict__.get("lightbox")
        if self.stage_stack.currentIndex() == 1 and lb is not None and _qt_is_valid(lb):
            lb.refresh_meta()
        return True

    def open_folders(self, rows: list[dict], select: str | None = None) -> int:
        targets = [x for x in rows if x][:5]
        cnt = 0
        for r in targets:
            pick = select or r.get("first_file") or r.get("folder") or ""
            if _reveal_file_or_folder(pick):
                cnt += 1
        if targets and cnt == 0:
            self._host.toast_requested.emit("未能定位文件位置，目标目录或文件已不存在")
        return cnt

    def delete_selected(self, rows: list[dict] | None = None, confirm: bool = True) -> bool:
        if self._shut:
            return False
        if self.lib is None:
            self._host.toast_requested.emit("无法删除：作品库未连接")
            return False
        if self._op is not None:
            self._host.toast_requested.emit("当前有后台操作正在进行，请稍候再试")
            return False
        targets = [r for r in (self._selected_rows() if rows is None else rows) if r]
        if not targets:
            self._host.toast_requested.emit("请先选择要移入回收站的作品")
            return False
        if not trash.available():
            self._host.toast_requested.emit(trash.NO_BIN)
            return False
        ids = [int(r["id"]) for r in targets]
        usage = self.lib.items_usage(ids)
        if confirm:
            if not studio_confirm(
                self,
                "移入回收站",
                f"把选中的 {len(ids)} 条作品（{usage['files']} 个文件，共 {fmt_bytes(usage['bytes'])}）移到回收站？\n\n可在系统回收站还原。",
                ok_text="移入回收站",
                cancel_text="取消",
                danger=True,
                default_ok=False,
            ):
                return False
        if self._viewer is not None and _qt_is_valid(self._viewer):
            try:
                self._viewer.release_media(ids)
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Viewer media release skipped: %s", exc)
        if self.stage_stack.currentIndex() == 1:
            self._close_lightbox()
        lib = self.lib
        return self._start_op(
            lambda stop, report: trash.trash_posts(lib, ids, stop, report),
            f"正在移入回收站（{len(ids)} 条）…",
            kind="trash",
        )

    # ------------------------------------------------------------------ Lightbox & Viewer
    def open_lightbox(self, row_idx: int, *, autoplay: bool = False) -> None:
        r = self.model.row_at(row_idx)
        if r is None or self.lib is None:
            return
        self._flush_lightbox_playback()
        self._current_index = row_idx
        self.mark_seen([r])
        try:
            files = self.lib.files_of(int(r["id"]))
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            _LOG.warning("Failed to list files for item %s: %s", r.get("id"), exc)
            files = []
        lb = self._ensure_lightbox()
        lb.show_row(
            r,
            files,
            has_prev=row_idx > 0,
            has_next=(row_idx + 1 < len(self.model.rows)),
        )
        self._attach_lightbox_playback(autoplay=autoplay)
        self.stage_stack.setCurrentIndex(1)
        lb.setFocus()

    def _close_lightbox(self) -> None:
        self.stop_lightbox_playback()
        self.stage_stack.setCurrentIndex(0)
        try:
            self.view.setFocus()
        except RuntimeError:
            pass

    def _on_lightbox_about_to_change_file(self, _old_path: str) -> None:
        self._flush_lightbox_playback()

    def _on_lightbox_file_changed(self, _new_path: str) -> None:
        if self._in_auto_next_jump:
            return
        self._attach_lightbox_playback(autoplay=False)

    def _handoff_to_cinema(self, path: str) -> None:
        p = str(path or "").strip()
        if not p or not os.path.isfile(p):
            return
        self._flush_lightbox_playback()
        resume_ms = 0
        lb = self.__dict__.get("lightbox")
        mp = getattr(lb, "_mp", None) if _qt_is_valid(lb) else None
        if (
            mp is not None
            and _qt_is_valid(mp)
            and self._active_media_path
            and os.path.normcase(os.path.abspath(self._active_media_path)) == os.path.normcase(os.path.abspath(p))
        ):
            try:
                cur_pos = int(mp.position() or 0)
                if cur_pos >= _RESUME_MIN_MS:
                    resume_ms = cur_pos
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox position read skipped during cinema handoff: %s", exc)
        if resume_ms <= 0:
            resume_ms = self._playback_store.get_resume_ms(p)
        self.stop_lightbox_playback()
        self.open_in_cinema_requested.emit(p, int(resume_ms))

    def _handoff_to_music(self, paths: object) -> None:
        raw_list = [paths] if isinstance(paths, str) else list(paths or ())
        clean = [str(p).strip() for p in raw_list if str(p or "").strip() and os.path.isfile(str(p).strip())]
        if not clean:
            return
        self.stop_lightbox_playback()
        self.enqueue_in_music_requested.emit(clean)

    def _lightbox_prev(self) -> None:
        if self._current_index > 0:
            self.open_lightbox(self._current_index - 1)

    def _lightbox_next(self) -> None:
        if self._current_index + 1 < len(self.model.rows):
            self.open_lightbox(self._current_index + 1)

    @staticmethod
    def _is_playing_state(state) -> bool:
        name = str(getattr(state, "name", "") or "")
        if name:
            return name == "PlayingState"
        try:
            from ..music_player import multimedia

            mm = multimedia()
            if mm is not None:
                qmp_cls, _ = mm
                if state == qmp_cls.PlaybackState.PlayingState:
                    return True
        except (ImportError, RuntimeError, AttributeError, TypeError) as exc:
            _LOG.debug("PlaybackState comparison skipped: %s", exc)
        return str(state) in ("PlayingState", "PlaybackState.PlayingState")

    @staticmethod
    def _is_paused_state(state) -> bool:
        name = str(getattr(state, "name", "") or "")
        if name:
            return name == "PausedState"
        try:
            from ..music_player import multimedia

            mm = multimedia()
            if mm is not None:
                qmp_cls, _ = mm
                if state == qmp_cls.PlaybackState.PausedState:
                    return True
        except (ImportError, RuntimeError, AttributeError, TypeError) as exc:
            _LOG.debug("PlaybackState comparison skipped: %s", exc)
        return str(state) in ("PausedState", "PlaybackState.PausedState")

    def _unhook_lightbox_player(self) -> None:
        old_mp = self._hooked_mp or self._media_hooked_player
        self._hooked_mp = None
        self._media_hooked_player = None
        if old_mp is None or not _qt_is_valid(old_mp):
            return
        for sig_name, slot in (
            ("positionChanged", self._on_lightbox_media_pos),
            ("mediaStatusChanged", self._on_lightbox_media_status),
            ("playbackStateChanged", self._on_lightbox_playback_state_changed),
            ("playback_generation_changed", self._on_lightbox_playback_generation_changed),
        ):
            sig = getattr(old_mp, sig_name, None)
            if sig is not None and hasattr(sig, "disconnect"):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _LOG.debug("Lightbox player signal unhook %s skipped: %s", sig_name, exc)

    def _on_lightbox_playback_generation_changed(self, *args) -> None:
        if self._shut or not _qt_is_valid(self):
            return
        new_mp = None
        if args and args[0] is not None and not isinstance(args[0], (int, str, bool)):
            new_mp = args[0]
        if new_mp is None:
            lb = self.__dict__.get("lightbox")
            if lb is not None and _qt_is_valid(lb):
                new_mp = getattr(lb, "media_player", None) or getattr(lb, "_mp", None)
        if new_mp is None or not _qt_is_valid(new_mp):
            self._unhook_lightbox_player()
            return
        self._hook_lightbox_player(new_mp)

    def _hook_lightbox_player(self, mp) -> None:
        if mp is None or not _qt_is_valid(mp):
            return
        if self._hooked_mp is mp and self._media_hooked_player is mp:
            return
        self._unhook_lightbox_player()
        self._hooked_mp = mp
        self._media_hooked_player = mp
        for sig_name, slot in (
            ("positionChanged", self._on_lightbox_media_pos),
            ("mediaStatusChanged", self._on_lightbox_media_status),
            ("playbackStateChanged", self._on_lightbox_playback_state_changed),
        ):
            sig = getattr(mp, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(slot)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _LOG.debug("Lightbox player signal hook %s skipped: %s", sig_name, exc)
        gen_sig = getattr(mp, "playback_generation_changed", None)
        if gen_sig is not None and hasattr(gen_sig, "connect"):
            try:
                gen_sig.connect(self._on_lightbox_playback_generation_changed)
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Lightbox player playback_generation_changed hook skipped: %s", exc)

    def _media_toggle_play(self) -> None:
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb) and hasattr(lb, "_toggle_media_play"):
            lb._toggle_media_play()

    def _media_play(self) -> None:
        lb = self.__dict__.get("lightbox")
        mp = getattr(lb, "_mp", None) if (lb is not None and _qt_is_valid(lb)) else None
        if mp is not None and _qt_is_valid(mp) and hasattr(mp, "play"):
            try:
                mp.play()
                return
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox media play skipped: %s", exc)
        self._media_toggle_play()

    def _media_next(self) -> None:
        if self.play_next_episode(auto=False):
            return
        lb = self.__dict__.get("lightbox")
        if lb is not None and (lb._file_idx + 1 < len(lb._files)):
            lb._next_file()
        else:
            self._lightbox_next()

    def _media_previous(self) -> None:
        lb = self.__dict__.get("lightbox")
        if lb is not None and lb._file_idx > 0:
            lb._prev_file()
        else:
            self._lightbox_prev()

    def _media_toggle_mute(self) -> None:
        lb = self.__dict__.get("lightbox")
        if lb is not None and hasattr(lb, "_mute_btn"):
            lb._mute_btn.toggle()

    def _media_pause(self) -> None:
        self._pending_autoplay = False
        self._flush_lightbox_playback()
        lb = self.__dict__.get("lightbox")
        mp = getattr(lb, "_mp", None) if (lb is not None and _qt_is_valid(lb)) else None
        if mp is not None and _qt_is_valid(mp) and hasattr(mp, "pause"):
            try:
                mp.pause()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox media pause skipped: %s", exc)

    def _library_media_actions(self) -> dict[str, Callable[[], object]]:
        return {
            "toggle_play": self._media_toggle_play,
            "play": self._media_play,
            "pause": self._media_pause,
            "next": self._media_next,
            "previous": self._media_previous,
            "toggle_mute": self._media_toggle_mute,
            "stop": self.stop_lightbox_playback,
        }

    def _claim_library_focus(self) -> None:
        if self._shut:
            return
        actions = self._library_media_actions()
        try:
            claim_media_focus("library", self.pause_lightbox_playback, actions=actions)
        except TypeError:
            claim_media_focus("library", self.pause_lightbox_playback)
            register_media_actions("library", actions)

    def _on_lightbox_playback_state_changed(self, state) -> None:
        if self._is_playing_state(state):
            self._claim_library_focus()
        elif self._is_paused_state(state):
            return
        else:
            release_media_focus("library")

    def pause_lightbox_playback(self) -> None:
        """Pause active Lightbox media playback when another surface claims media focus."""
        self._pending_autoplay = False
        self._flush_lightbox_playback()
        lb = self.__dict__.get("lightbox")
        mp = getattr(lb, "_mp", None) if (lb is not None and _qt_is_valid(lb)) else None
        if mp is not None and _qt_is_valid(mp) and hasattr(mp, "pause"):
            try:
                mp.pause()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox media pause skipped: %s", exc)
        release_media_focus("library")

    def stop_lightbox_playback(self) -> None:
        """Stop active Lightbox video/audio playback cleanly and release global media focus."""
        self._pending_autoplay = False
        self._pending_resume_ms = 0
        self._flush_lightbox_playback()
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb):
            if hasattr(lb, "stop_media"):
                try:
                    lb.stop_media()
                except (RuntimeError, AttributeError) as exc:
                    _LOG.debug("Lightbox stop_media skipped: %s", exc)
            else:
                mp = getattr(lb, "_mp", None)
                if mp is not None and _qt_is_valid(mp):
                    for fn_name in ("pause", "stop"):
                        fn = getattr(mp, fn_name, None)
                        if callable(fn):
                            try:
                                fn()
                                break
                            except (RuntimeError, AttributeError) as exc:
                                _LOG.debug("Lightbox player %s skipped: %s", fn_name, exc)
        self._active_media_path = ""
        release_media_focus("library")

    def _attach_lightbox_playback(self, *, autoplay: bool = False) -> None:
        lb = self.__dict__.get("lightbox")
        cur_path = ""
        if lb is not None and _qt_is_valid(lb) and hasattr(lb, "_current_file_path"):
            cur_path = str(lb._current_file_path() or "")
        self._active_media_path = cur_path
        self._last_saved_pos_ms = 0
        self._last_saved_ts = 0.0
        self._pending_resume_ms = 0
        self._pending_autoplay = bool(autoplay)

        mp = getattr(lb, "_mp", None) if (lb is not None and _qt_is_valid(lb)) else None
        if mp is not None and _qt_is_valid(mp):
            self._hook_lightbox_player(mp)

        if not cur_path:
            return
        ext = os.path.splitext(cur_path)[1].lower()
        if ext not in _VIDEO_EXTS:
            return
        resume_ms = self._playback_store.get_resume_ms(cur_path)
        if resume_ms > 0 and mp is not None and _qt_is_valid(mp):
            self._pending_resume_ms = resume_ms
            try:
                mp.setPosition(resume_ms)
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox resume setPosition skipped: %s", exc)
            if _qt_is_valid(self._host):
                try:
                    self._host.toast_requested.emit(f"已从 {_fmt_media_ms(resume_ms)} 续播")
                except (RuntimeError, AttributeError) as exc:
                    _LOG.debug("Lightbox resume toast skipped: %s", exc)
        if autoplay and mp is not None and _qt_is_valid(mp):
            self._claim_library_focus()
            try:
                mp.play()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox autoplay start skipped: %s", exc)

    def _flush_lightbox_playback(self) -> None:
        self._pos_flusher.flush()
        cur_path = self._active_media_path
        if not cur_path:
            return
        if os.path.splitext(cur_path)[1].lower() not in _VIDEO_EXTS:
            return
        lb = self.__dict__.get("lightbox")
        if not _qt_is_valid(lb):
            return
        mp = getattr(lb, "_mp", None)
        if mp is None or not _qt_is_valid(mp):
            return
        try:
            pos = int(mp.position() or 0)
            dur = int(getattr(lb, "_media_dur_ms", 0) or mp.duration() or 0)
        except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
            _LOG.debug("Lightbox flush position read skipped: %s", exc)
            return
        if pos >= _RESUME_MIN_MS:
            self._playback_store.save_position(cur_path, pos, dur)
            self._last_saved_pos_ms = pos
            self._last_saved_ts = time.monotonic()

    def _on_lightbox_media_pos(self, pos: int) -> None:
        cur_path = self._active_media_path
        if not cur_path or os.path.splitext(cur_path)[1].lower() not in _VIDEO_EXTS:
            return
        pos_ms = max(0, int(pos or 0))
        if pos_ms < _RESUME_MIN_MS:
            return
        now = time.monotonic()
        if (now - self._last_saved_ts) < 3.0 and abs(pos_ms - self._last_saved_pos_ms) < 5000:
            return
        lb = self.__dict__.get("lightbox")
        dur = int(getattr(lb, "_media_dur_ms", 0) or 0) if _qt_is_valid(lb) else 0
        self._pos_flusher.enqueue(cur_path, pos_ms, dur)
        self._last_saved_pos_ms = pos_ms
        self._last_saved_ts = now

    def _on_lightbox_media_status(self, status) -> None:
        lb = self.__dict__.get("lightbox")
        if not _qt_is_valid(lb):
            return
        mp = getattr(lb, "_mp", None)
        status_name = str(getattr(status, "name", status) or "")
        if status_name in ("LoadedMedia", "BufferedMedia"):
            if self._pending_resume_ms > 0 and mp is not None and _qt_is_valid(mp):
                target_ms = self._pending_resume_ms
                self._pending_resume_ms = 0
                try:
                    mp.setPosition(target_ms)
                except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                    _LOG.debug("Lightbox deferred resume seek skipped: %s", exc)
            if self._pending_autoplay and mp is not None and _qt_is_valid(mp):
                self._pending_autoplay = False
                self._claim_library_focus()
                try:
                    mp.play()
                except (RuntimeError, AttributeError) as exc:
                    _LOG.debug("Lightbox deferred autoplay skipped: %s", exc)
            return
        if status_name == "EndOfMedia":
            cur_path = self._active_media_path
            if cur_path and os.path.splitext(cur_path)[1].lower() in _VIDEO_EXTS:
                self._pos_flusher.flush()
                dur = int(getattr(lb, "_media_dur_ms", 0) or 0)
                self._playback_store.save_position(cur_path, dur or _RESUME_MIN_MS, dur or _RESUME_MIN_MS)
                self.play_next_episode(auto=True)

    def play_next_episode(self, *, auto: bool = False) -> str | None:
        """Auto-detect and play the next video episode in the same post or folder."""
        lb = self.__dict__.get("lightbox")
        if lb is None or not _qt_is_valid(lb):
            return None
        files = list(getattr(lb, "_files", []) or [])
        cur_idx = int(getattr(lb, "_file_idx", 0) or 0)
        for nxt_idx in range(cur_idx + 1, len(files)):
            cand = str((files[nxt_idx] or {}).get("path") or "")
            if cand and os.path.splitext(cand)[1].lower() in _VIDEO_EXTS and os.path.isfile(cand):
                self._in_auto_next_jump = True
                try:
                    lb._jump_file(nxt_idx)
                finally:
                    self._in_auto_next_jump = False
                self._attach_lightbox_playback(autoplay=True)
                msg = f"自动连播下一集：{os.path.basename(cand)}" if auto else f"已切换下一集：{os.path.basename(cand)}"
                if _qt_is_valid(self._host):
                    try:
                        self._host.toast_requested.emit(msg)
                    except (RuntimeError, AttributeError) as exc:
                        _LOG.debug("Next-episode toast skipped: %s", exc)
                return cand

        cur_path = self._active_media_path or (lb._current_file_path() if hasattr(lb, "_current_file_path") else "")
        nxt_path = find_next_episode_in_folder(cur_path)
        if not nxt_path:
            return None

        target_norm = os.path.normcase(os.path.abspath(nxt_path))
        for r_idx, row in enumerate(self.model.rows):
            ff = str(row.get("first_file") or "")
            if ff and os.path.normcase(os.path.abspath(ff)) == target_norm:
                self.open_lightbox(r_idx, autoplay=True)
                msg = f"自动连播下一集：{os.path.basename(nxt_path)}" if auto else f"已切换下一集：{os.path.basename(nxt_path)}"
                if _qt_is_valid(self._host):
                    try:
                        self._host.toast_requested.emit(msg)
                    except (RuntimeError, AttributeError) as exc:
                        _LOG.debug("Next-episode row toast skipped: %s", exc)
                return nxt_path

        fname = os.path.basename(nxt_path)
        if hasattr(lb, "_load_inline_media") and lb._load_inline_media(nxt_path, is_video=True, fname=fname):
            lb._files = [{"path": nxt_path}]
            lb._file_idx = 0
            if hasattr(lb, "file_info_lbl") and _qt_is_valid(lb.file_info_lbl):
                lb.file_info_lbl.setText(f"连播下一集：{fname}")
            self._attach_lightbox_playback(autoplay=True)
            msg = f"自动连播下一集：{fname}" if auto else f"已切换下一集：{fname}"
            if _qt_is_valid(self._host):
                try:
                    self._host.toast_requested.emit(msg)
                except (RuntimeError, AttributeError) as exc:
                    _LOG.debug("Next-episode standalone toast skipped: %s", exc)
            return nxt_path
        return None

    def _lightbox_add_tag(self, row: dict, text: str) -> None:
        if self.lib is None:
            self._host.toast_requested.emit("添加标签失败：作品库未连接")
            return
        added = normalize_tags(text)
        if not added:
            return
        rid = int(row["id"])
        try:
            self.lib.add_tags([rid], added)
            row["tags"] = ",".join(self.lib.tags_of(rid)) or None
        except Exception as exc:
            self._host.toast_requested.emit(f"添加标签失败：{exc}")
            return
        self.model.notify_ids({rid})
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb):
            lb.refresh_meta()
        self._populate_filter_combos()

    def _lightbox_remove_tag(self, row: dict, tag: str) -> None:
        if self.lib is None:
            self._host.toast_requested.emit("移除标签失败：作品库未连接")
            return
        rid = int(row["id"])
        try:
            self.lib.remove_tags([rid], [tag])
            row["tags"] = ",".join(self.lib.tags_of(rid)) or None
        except Exception as exc:
            self._host.toast_requested.emit(f"移除标签失败：{exc}")
            return
        self.model.notify_ids({rid})
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb):
            lb.refresh_meta()
        self._populate_filter_combos()

    def open_external_viewer(self, row: dict | None) -> None:
        if self.lib is None or not self.model.rows:
            return
        from ..viewer import ViewerDialog

        idx = self.model.index_of_id(int(row["id"])) if row else max(0, self._current_index)
        if idx < 0:
            idx = 0
        if self._viewer is not None and _qt_is_valid(self._viewer):
            self._viewer.close()
        v = ViewerDialog(self, self.model.rows, index=idx, query=self._current_query(), total=self._total, parent=self)
        self._viewer = v

        def _on_viewer_finished(_res: int, dlg=v) -> None:
            if self._viewer is dlg:
                self._viewer = None
            if _qt_is_valid(dlg):
                dlg.deleteLater()

        v.finished.connect(_on_viewer_finished)
        v.show()

    # ------------------------------------------------------------------ Context menu & Toolbox operations
    def _on_context_menu(self, pos: QPoint) -> None:
        sel = self._selected_rows()
        if not sel:
            idx = self.view.indexAt(pos)
            r = self.model.row_at(idx.row())
            if r is not None:
                sel = [r]
        if not sel:
            return
        first = sel[0]
        m = QMenu(self)
        try:
            m.addAction("在 Lightbox 舞台查看", lambda: self.open_lightbox(self.model.index_of_id(int(first["id"]))))
            first_path = str(first.get("first_video") or first.get("first_file") or "")
            first_ext = os.path.splitext(first_path)[1].lower() if first_path else ""
            if first_path and os.path.isfile(first_path) and first_ext in _VIDEO_EXTS:
                m.addAction("在影院播放器中打开", lambda p=first_path: self._handoff_to_cinema(p))
            else:
                audio_path = str(first.get("first_file") or "")
                if audio_path and os.path.isfile(audio_path) and os.path.splitext(audio_path)[1].lower() in _AUDIO_EXTS:
                    m.addAction("加入音乐播放队列", lambda p=audio_path: self._handoff_to_music([p]))
            m.addAction("弹出多媒浏览器 (ViewerDialog)", lambda: self.open_external_viewer(first))
            m.addAction("定位到文件夹", lambda: self.open_folders(sel))
            m.addSeparator()
            all_fav = all(r.get("favorite") for r in sel)
            m.addAction("取消收藏" if all_fav else "加入收藏", lambda: self.set_favorite(sel, not all_fav))
            m.addAction("编辑标签…", lambda: self.edit_tags(sel))
            m.addAction("整理所选范围…", lambda: self.open_organize("selected", rows=sel))
            if len(sel) == 1:
                m.addAction("重命名作者目录…", lambda: self._rename_folder_row(first))
            m.addSeparator()
            m.addAction("移入回收站…", lambda: self.delete_selected(sel))
            m.exec(self.view.viewport().mapToGlobal(pos))
        finally:
            m.deleteLater()

    def _toggle_toolbox(self, checked: bool) -> None:
        self.toolbox_card.hide()
        if hasattr(self, "toolbox_section"):
            self.toolbox_section.set_expanded(False, animate=False)
            self.toolbox_section.hide()
        if checked and hasattr(self, "toolbox_btn"):
            self.toolbox_btn.setChecked(False)

    def _mark_all_seen(self) -> None:
        if self.lib is None:
            self._host.toast_requested.emit("操作失败：作品库未连接")
            return
        try:
            self.lib.mark_all_seen()
        except Exception as exc:
            self._host.toast_requested.emit(f"标为已看失败：{exc}")
            return
        self.refresh()
        self._host.toast_requested.emit("已把全部新作品标为已看")

    def open_organize(self, mode: str = "filtered", *, rows: list[dict] | None = None) -> LibraryOrganizeDialog | None:
        if self.lib is None:
            return None
        from ..library_organize import LibraryOrganizeDialog

        captured = list(rows or []) if mode == "selected" else None
        if mode == "selected" and not captured:
            captured = self._selected_rows()
            if not captured:
                self._host.toast_requested.emit("选择至少一个作品")
                return None
        dlg = LibraryOrganizeDialog(
            self.lib,
            query=self._current_query(),
            rows=captured,
            label="所选作品" if mode == "selected" else "当前筛选作品",
            parent=self,
        )
        self._organize_dlg = dlg
        dlg.applied.connect(lambda _rec: self.refresh())
        dlg.finished.connect(lambda _res: setattr(self, "_organize_dlg", None))
        dlg.show()
        return dlg

    def _export_selected(self) -> None:
        if self.lib is None or self._op is not None:
            return
        from ..library_export import export_posts

        rows = self._selected_rows() or self.model.rows
        if not rows:
            self._host.toast_requested.emit("没有可导出的作品")
            return
        dest = QFileDialog.getExistingDirectory(self, "选择导出目标文件夹", str(self._host.s.out_dir or ""))
        if not dest:
            return
        ids = [int(r["id"]) for r in rows]
        lib = self.lib
        self._start_op(
            lambda stop, report: export_posts(lib, ids, dest, keep_tree=True, stop=stop, progress=report),
            f"正在导出 {len(ids)} 条作品…",
            kind="export",
        )

    def _rename_folder_current(self) -> None:
        sel = self._selected_rows()
        if not sel:
            self._host.toast_requested.emit("选择一个作品")
            return
        self._rename_folder_row(sel[0])

    def rename_folder_to(self, row: dict, new_name: str, *, show_modal_alert: bool = False) -> tuple[bool, str]:
        """Rename a post's author folder and surface explicit toast/alert feedback on every failure branch."""
        if self.lib is None:
            why = "作品库未连接"
            self._host.toast_requested.emit(f"重命名失败：{why}")
            return False, why
        old = str((row or {}).get("folder") or "").rstrip("\\/")
        if not old:
            why = "所选作品缺少目录路径"
            self._host.toast_requested.emit(f"重命名失败：{why}")
            return False, why
        stripped = str(new_name or "").strip()
        if not stripped:
            why = "目录名称不能为空"
            self._host.toast_requested.emit(f"重命名失败：{why}")
            return False, why
        cur = os.path.basename(old)
        if stripped == cur:
            why = "新名称与原目录名相同"
            self._host.toast_requested.emit(f"重命名未变更：{why}")
            return False, why
        from ...core import relocate

        new_dir = os.path.join(os.path.dirname(old), stripped)
        sched = getattr(self._host, "sched", None)
        running_cb = (lambda: relocate.running_tasks(sched)) if sched is not None else None
        ok_rn, msg = relocate.rename_folder(
            self.lib,
            old,
            new_dir,
            running=running_cb,
            root=getattr(self._host.s, "out_dir", None),
        )
        if ok_rn:
            try:
                moved_pairs: list[tuple[str, str]] = []
                if os.path.isdir(new_dir):
                    for dirpath, _dirs, fnames in os.walk(new_dir):
                        rel_sub = os.path.relpath(dirpath, new_dir)
                        old_sub = old if rel_sub == "." else os.path.join(old, rel_sub)
                        for fn in fnames:
                            moved_pairs.append((os.path.join(old_sub, fn), os.path.join(dirpath, fn)))
                if moved_pairs:
                    rename_cached(moved_pairs)
            except (OSError, RuntimeError, ValueError) as exc:
                _LOG.warning("Thumbnail cache rename after folder rename skipped: %s", exc)
            self.model.invalidate_exists_cache()
            self.refresh()
            self._host.toast_requested.emit(msg or "目录已重命名")
            return True, msg or "目录已重命名"
        err_msg = msg or "无法重命名该目录"
        self._host.toast_requested.emit(f"重命名失败：{err_msg}")
        if show_modal_alert:
            studio_alert(self, "重命名失败", err_msg, level="warn")
        return False, err_msg

    def _rename_folder_row(self, row: dict) -> None:
        if self.lib is None:
            self._host.toast_requested.emit("重命名失败：作品库未连接")
            return
        old = str((row or {}).get("folder") or "").rstrip("\\/")
        if not old:
            self._host.toast_requested.emit("重命名失败：所选作品缺少目录路径")
            return
        cur = os.path.basename(old)
        new_name, ok = studio_prompt(
            self,
            "重命名目录",
            f"将「{cur}」改名为：",
            text=cur,
            placeholder="输入新的文件夹名称…",
        )
        if not ok:
            return
        self.rename_folder_to(row, new_name, show_modal_alert=True)

    def _show_duplicates(self) -> None:
        if self.lib is None or self._op is not None:
            return
        from ..library_dialog import _DuplicatesDialog

        groups = self.lib.duplicate_groups(names=True)
        if not groups:
            self._host.toast_requested.emit("当前作品库未发现重复文件组")
            return
        dlg = _DuplicatesDialog(groups, str(self._host.s.out_dir or ""), self)
        try:
            def _trash_dups(ids):
                if not ids or self._op is not None or not trash.available():
                    return
                pairs = [(x, k) for x, k in dlg.extra_pairs() if x in set(ids)]
                lib = self.lib
                u = lib.items_usage(ids)
                if not studio_confirm(
                    self,
                    "移走重复作品",
                    f"把 {u['posts']} 份多余副本（{u['files']} 个文件，共 {fmt_bytes(u['bytes'])}）移到回收站？\n\n"
                    "保留的一份会自动继承被移走副本的收藏 / 标签 / 新 状态。",
                    ok_text="移入回收站",
                    cancel_text="取消",
                    danger=True,
                    default_ok=False,
                ):
                    return
                dlg.accept()
                def _work(stop, report):
                    if pairs:
                        lib.hand_over(pairs)
                    return trash.trash_posts(lib, ids, stop, report)
                self._start_op(_work, f"正在清理 {len(ids)} 份重复副本…", kind="trash")

            dlg.trash_requested.connect(_trash_dups)
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _show_deleted_records(self) -> None:
        if self.lib is None:
            return
        recs = trash.deleted_records(self.lib.folders())
        dlg = QDialog(self)
        try:
            dlg.setWindowTitle(f"已删除记录（更新时自动跳过：{len(recs)} 条）")
            dlg.resize(680, 440)
            lay = QVBoxLayout(dlg)
            polish_studio_dialog(
                dlg,
                lay,
                f"已删除记录（{len(recs)} 条）",
                "曾移入回收站的作品会在订阅增量更新时自动跳过；清除后将允许重新下载",
            )
            txt = QPlainTextEdit(dlg)
            txt.setReadOnly(True)
            txt.setPlainText("\n".join(f"{r.get('folder', '')}  |  {r.get('name', '')}" for r in recs[:500]) or "暂无记录")
            lay.addWidget(txt, 1)
            row = QHBoxLayout()
            allow_btn = QPushButton("全部允许重新下载", dlg)
            allow_btn.setEnabled(bool(recs))

            def _allow_all():
                by_folder: dict[str, list[str]] = {}
                for r in recs:
                    by_folder.setdefault(str(r.get("folder") or ""), []).append(str(r.get("name") or ""))
                for folder, names in by_folder.items():
                    if folder:
                        trash.forget_deleted(folder, names=names)
                self._host.toast_requested.emit("已清除已删除屏蔽记录")
                dlg.accept()

            allow_btn.clicked.connect(_allow_all)
            close_btn = QPushButton("关闭", dlg)
            close_btn.clicked.connect(dlg.reject)
            style_dialog_buttons(primary=(allow_btn,), pill=(close_btn,))
            row.addStretch(1)
            row.addWidget(allow_btn)
            row.addWidget(close_btn)
            lay.addLayout(row)
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _export_userdata(self) -> None:
        if self.lib is None:
            return
        from ...core import userdata

        dest, _ = QFileDialog.getSaveFileName(self, "导出收藏与标签快照", "cozone-userdata.json", "JSON (*.json)")
        if not dest:
            return
        try:
            res = userdata.export(self.lib, dest, root=str(self._host.s.out_dir or ""))
            self._host.toast_requested.emit(f"已导出 {res.get('posts', 0)} 条收藏与标签")
        except Exception as exc:
            studio_alert(self, "导出失败", str(exc), level="error")

    def _import_userdata(self) -> None:
        if self.lib is None:
            return
        from ...core import userdata

        src, _ = QFileDialog.getOpenFileName(self, "导入收藏与标签快照", "", "JSON (*.json)")
        if not src:
            return
        try:
            data = userdata.load(src)
            res = userdata.apply(self.lib, data)
            self.refresh()
            self._host.toast_requested.emit(f"已匹配接回 {res.get('matched', 0)} 条收藏/标签")
        except Exception as exc:
            studio_alert(self, "导入失败", str(exc), level="error")

    def _rescan(self) -> None:
        if self.lib is None or self._op is not None:
            return
        out_dir = str(self._host.s.out_dir or "")
        skip = self._host.s.bt_skip_dirs()
        lib = self.lib

        def _work(stop, report):
            return lib.scan(out_dir, progress_cb=lambda n, msg: report(n, 0, msg), stop=stop, skip=skip)

        self._start_op(_work, "正在扫描下载目录重建索引…", kind="scan")

    def _open_restore(self):
        from ..library_restore import open_library_restore

        win = self.window()
        target = win if (win is not None and hasattr(win, "_adopt_library")) else self
        return open_library_restore(target)

    # ------------------------------------------------------------------ Async Operation runner
    def _start_op(self, fn: Callable, title: str, *, kind: str = "") -> bool:
        if self._op is not None or self._shut:
            return False
        from ..library_export import OpWorker
        lib = self.lib
        self._op_kind = str(kind or "")
        if self._op_kind == "scan" and self.model.rowCount() == 0:
            self.gallery_stack.setCurrentWidget(self.loading_skeleton)

        def _wrapped(stop, report):
            try:
                return fn(stop, report)
            finally:
                if lib is not None:
                    try:
                        lib.close()
                    except (sqlite3.Error, OSError, RuntimeError) as exc:
                        _LOG.debug("Op worker lib.close() skipped: %s", exc)

        op_wk = OpWorker(_wrapped)
        self._op = op_wk
        self.op_lbl.setText(title)
        self.op_prog.setRange(0, 0)
        self.op_bar.show()
        op_wk.progress.connect(self._on_op_progress, Qt.QueuedConnection)
        op_wk.done.connect(self._on_op_done, Qt.QueuedConnection)
        op_wk.start()
        return True

    def _on_op_progress(self, cur: int, total: int, msg: str) -> None:
        if self._shut:
            return
        try:
            if total > 0:
                self.op_prog.setRange(0, total)
                self.op_prog.setValue(min(cur, total))
            else:
                self.op_prog.setRange(0, 0)
            if msg:
                self.op_lbl.setText(msg)
        except RuntimeError:
            return

    def _on_op_done(self, result: object, err: str) -> None:
        op_wk = self._op
        op_kind = self._op_kind
        self._op = None
        self._op_kind = ""
        if op_wk is not None:
            release(op_wk)
        if self._shut:
            return
        try:
            self.op_bar.hide()
            if err:
                self._host.toast_requested.emit(f"操作失败：{err}")
            elif isinstance(result, dict):
                if "files" in result and "items" in result:
                    self._host.toast_requested.emit(
                        f"索引完成：扫描 {result.get('files', 0)} 文件，新增 {result.get('items', 0)} 条，清理 {result.get('removed', 0)} 条"
                    )
                elif op_kind == "trash" or ("posts" in result and "failed" in result and "copied" not in result):
                    failed_items = list(result.get("failed") or [])
                    cancelled = bool(result.get("cancelled"))
                    posts_n = int(result.get("posts", 0) or 0)
                    files_n = int(result.get("files", 0) or 0)
                    if failed_items:
                        first_path, first_why = failed_items[0][0], failed_items[0][1]
                        fname = os.path.basename(str(first_path or "")) or str(first_path or "")
                        why_txt = str(first_why or "无法移入回收站")
                        if posts_n == 0 and files_n == 0:
                            self._host.toast_requested.emit(
                                f"移入回收站失败（{len(failed_items)} 个文件未删除）：{fname} — {why_txt}"
                            )
                        else:
                            self._host.toast_requested.emit(
                                f"部分移入回收站：已移走 {posts_n} 条，{len(failed_items)} 个文件失败（{fname}：{why_txt}）"
                            )
                    elif cancelled:
                        self._host.toast_requested.emit(f"已取消移入回收站（已移走 {posts_n} 条作品）")
                    else:
                        self._host.toast_requested.emit(f"已移入回收站：{posts_n} 条作品（{files_n} 个文件）")
                elif op_kind == "export" or ("copied" in result and "failed" in result):
                    failed_items = list(result.get("failed") or [])
                    cancelled = bool(result.get("cancelled"))
                    copied_n = int(result.get("copied", 0) or 0)
                    skipped_n = int(result.get("skipped", 0) or 0)
                    if failed_items:
                        why_txt = str(failed_items[0][1] or "写入失败")
                        if copied_n == 0:
                            self._host.toast_requested.emit(f"导出失败（{len(failed_items)} 个文件）：{why_txt}")
                        else:
                            self._host.toast_requested.emit(
                                f"部分导出完成：已导出 {copied_n} 个文件，{len(failed_items)} 个失败（{why_txt}）"
                            )
                    elif cancelled:
                        self._host.toast_requested.emit(f"导出已取消（已复制 {copied_n} 个文件）")
                    else:
                        tail = f"（跳过相同 {skipped_n} 个）" if skipped_n else ""
                        self._host.toast_requested.emit(f"已导出 {copied_n} 个文件{tail}")
                else:
                    self._host.toast_requested.emit("操作已完成")
            self.model.invalidate_exists_cache()
            self.refresh()
        except RuntimeError:
            return

    def _cancel_op(self) -> None:
        if self._op is not None:
            self._op.cancel()

    def shutdown(self) -> None:
        self._shut = True
        unbind_fn = getattr(self, "_unbind_theme", None)
        if callable(unbind_fn):
            unbind_fn()
        self._unhook_lightbox_player()
        lb = self.__dict__.get("lightbox")
        if lb is not None and _qt_is_valid(lb) and hasattr(lb, "shutdown"):
            try:
                lb.shutdown()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox shutdown skipped: %s", exc)
        lb_unbind = getattr(lb, "_unbind_theme", None) if (lb is not None and _qt_is_valid(lb)) else None
        if callable(lb_unbind):
            lb_unbind()
        self._fading_keys.clear()
        try:
            self.stop_lightbox_playback()
        except (RuntimeError, AttributeError) as exc:
            _LOG.debug("Stop lightbox playback during shutdown skipped: %s", exc)
        try:
            self._pos_flusher.close()
        except (OSError, RuntimeError, ValueError) as exc:
            _LOG.debug("Playback position flusher close during shutdown skipped: %s", exc)
        try:
            self._playback_store.close()
        except (OSError, RuntimeError, ValueError) as exc:
            _LOG.debug("Playback store close during shutdown skipped: %s", exc)
        clk = getattr(self, "_thumb_fade_clock", None)
        if clk is not None and _qt_is_valid(clk):
            try:
                clk.close()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Thumb fade clock close skipped: %s", exc)
            self._thumb_fade_clock = None
        if _qt_is_valid(getattr(self, "_search_timer", None)):
            self._search_timer.stop()
        if _qt_is_valid(getattr(self, "_viewport_sync_timer", None)):
            self._viewport_sync_timer.stop()
        self._cancel_async_query()
        if hasattr(self, "loading_skeleton") and _qt_is_valid(self.loading_skeleton):
            self.loading_skeleton.hide()
        if _qt_is_valid(getattr(self, "model", None)):
            self.model.shutdown()
        if self._viewer is not None and _qt_is_valid(self._viewer):
            try:
                self._viewer.close()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Viewer dialog close skipped: %s", exc)
            self._viewer = None
        if self._organize_dlg is not None and _qt_is_valid(self._organize_dlg):
            try:
                self._organize_dlg.close()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Organize dialog close skipped: %s", exc)
            self._organize_dlg = None
        restore_dlg = getattr(self, "_restore_dlg", None)
        if restore_dlg is not None and _qt_is_valid(restore_dlg):
            try:
                restore_dlg.close()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Restore dialog close skipped: %s", exc)
            self._restore_dlg = None
        if self._op is not None and _qt_is_valid(self._op):
            try:
                self._op.cancel()
                release(self._op)
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("OpWorker shutdown skipped: %s", exc)
            self._op = None
        if _qt_is_valid(getattr(self, "_thumbs", None)):
            try:
                self._thumbs.shutdown(wait_ms=400)
            except (RuntimeError, OSError, AttributeError) as exc:
                _LOG.debug("ThumbLoader shutdown skipped: %s", exc)
