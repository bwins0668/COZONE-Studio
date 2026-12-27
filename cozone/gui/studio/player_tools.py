"""Playback tools of the player window: A-B loop, bookmarks, resume memory, stepping, rotation, sleep timer & panel.

Nothing here knows about the portal.  Tools that drive a player take a ``player_getter`` returning a
``CinemaPlayerWidget`` (or None); the others take plain callbacks and milliseconds.  Every tool and UI widget has an
idempotent ``shutdown()`` guarded with ``shiboken6.isValid``.

Privacy: everything is RAM-only by default.  ``ResumeMemory.set_persistent(True)`` stores movie ids and positions only
(no titles, no URLs); switching it off deletes what it stored.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
import errno
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QStyleOptionSlider,
    QWidget,
)

from ...core.db_diag import log_step
from .theme import studio_theme
from .widgets import _bind_theme_changed

try:
    from .widgets import ClickJumpSlider as _WidgetsClickJumpSlider
except ImportError:  # Wave-1 standalone fallback before widgets.ClickJumpSlider merges
    _WidgetsClickJumpSlider = None

try:
    from .widgets import install_click_jump_behavior as _widgets_install_click_jump
except ImportError:
    _widgets_install_click_jump = None

_log = logging.getLogger("cozone.player_tools")

BOOKMARK_FILE = "db_bookmarks.json"
SKIP_TIMING_FILE = "cinema_skip_prefs.json"
SETTING_KEY = "db_player/remember"
AB_MIN_MS = 500
BOOKMARK_MAX = 100
BOOKMARK_MERGE_MS = 1000
RESUME_MAX = 200
RESUME_MIN_MS = 5000
RESUME_TAIL_MS = 15_000
RESUME_DONE_RATIO = 0.95
SKIP_MIN_SEC = 0
SKIP_MAX_SEC = 180
STEP_MS = 40
SUPPORTED_DPI_SCALES: tuple[float, ...] = (1.0, 1.25, 1.5, 2.0)
_DEFAULT_WINDOW_MIN_SIZE = QSize(760, 480)
_DEFAULT_WINDOW_SIZE = QSize(1180, 720)
_SOURCE_ID = "db"
_KEY_RE = re.compile(r"^[A-Za-z0-9:_.-]{1,80}$")

_ATOMIC_PUBLISH_LOCK = threading.Lock()
_BUSY_WINERRORS = (5, 32, 33)
_FULL_WINERRORS = (39, 112)


try:
    from ...core.durable import (
        _file_identity as _durable_file_identity,
        _unlink_if_owned as _durable_unlink_if_owned,
    )
except ImportError:  # pragma: no cover
    _durable_file_identity = None
    _durable_unlink_if_owned = None

try:
    from .motion import _qt_valid as _qt_valid
except ImportError:  # pragma: no cover
    def _qt_valid(obj: object) -> bool:
        """Return True when ``obj`` is non-None and its underlying Qt C++ object is still alive."""
        if obj is None:
            return False
        try:
            from shiboken6 import isValid

            return bool(isValid(obj))
        except (ImportError, TypeError):
            return True


def _is_busy_oserror(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _BUSY_WINERRORS


def _is_disk_full(exc: OSError) -> bool:
    return (
        getattr(exc, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
        or getattr(exc, "winerror", None) in _FULL_WINERRORS
    )


def _file_identity(path: Path | str, *, follow_symlinks: bool = False) -> tuple[int, int] | None:
    if _durable_file_identity is not None:
        return _durable_file_identity(path, follow_symlinks=follow_symlinks)
    try:
        st = os.stat(path, follow_symlinks=follow_symlinks)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def _canonical_path_key(path: Path | str) -> tuple[str, str]:
    p = Path(os.fspath(path))
    try:
        real_parent = os.path.realpath(os.fspath(p.parent))
    except OSError:
        real_parent = os.path.abspath(os.fspath(p.parent))
    return (os.path.normcase(os.path.normpath(real_parent)), p.name.casefold())


def _dir_has_casefold_entry(directory: Path, target_name: str) -> bool:
    if not directory.is_dir():
        return False
    folded = target_name.casefold()
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.casefold() == folded:
                    return True
    except OSError:
        return False
    return False


def _collect_protected_state(
    protected_paths: Iterable[Path | str] | None,
) -> tuple[set[tuple[int, int]], set[tuple[str, str]]]:
    idents: set[tuple[int, int]] = set()
    keys: set[tuple[str, str]] = set()
    for raw in protected_paths or ():
        if not raw:
            continue
        p = Path(os.fspath(raw))
        keys.add(_canonical_path_key(p))
        ident = _file_identity(p, follow_symlinks=True)
        if ident is not None:
            idents.add(ident)
    return idents, keys


def _iter_nonconflicting_candidates(target: Path) -> Iterator[Path]:
    yield target
    stem = target.stem
    suffix = target.suffix
    idx = 2
    while True:
        yield target.with_name(f"{stem} ({idx}){suffix}")
        idx += 1


def _candidate_conflicts(
    candidate: Path,
    protected_idents: set[tuple[int, int]],
    protected_keys: set[tuple[str, str]],
) -> bool:
    if _canonical_path_key(candidate) in protected_keys:
        return True
    if os.path.lexists(candidate):
        return True
    if _dir_has_casefold_entry(candidate.parent, candidate.name):
        return True
    cand_ident = _file_identity(candidate, follow_symlinks=True)
    if cand_ident is not None and cand_ident in protected_idents:
        return True
    return False


def plan_nonconflicting_path(
    dest: Path | str,
    *,
    protected_paths: Sequence[Path | str] = (),
) -> Path:
    """Preview a non-overwriting path without touching or creating directories on disk."""
    target = Path(os.fspath(dest))
    protected_idents, protected_keys = _collect_protected_state(protected_paths)
    for candidate in _iter_nonconflicting_candidates(target):
        if not _candidate_conflicts(candidate, protected_idents, protected_keys):
            return candidate
    return target  # pragma: no cover


def _unlink_if_owned(
    path: Path,
    expected_ident: tuple[int, int] | None,
    *,
    require_empty: bool = False,
) -> None:
    if require_empty:
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            return
        if st.st_size != 0:
            return
        if expected_ident is not None and st.st_ino and (st.st_dev, st.st_ino) != expected_ident:
            return
    if _durable_unlink_if_owned is not None:
        _durable_unlink_if_owned(path, expected_ident)
        return
    if expected_ident is not None:
        cur_ident = _file_identity(path, follow_symlinks=False)
        if cur_ident is not None and cur_ident != expected_ident:
            return
    try:
        os.unlink(path)
    except OSError:
        pass


def _sync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if _is_disk_full(exc):
            raise


def _replace_with_retry(src: Path, dst: Path, *, retries: int = 2, max_wait: float = 0.12) -> None:
    waits = [max_wait * (i + 1) / (retries * (retries + 1) / 2) for i in range(max(0, retries))] if retries > 0 else []
    for attempt in range(len(waits) + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt >= len(waits) or not _is_busy_oserror(exc):
                raise
            time.sleep(waits[attempt])


def _verify_owned_temp(tmp_path: Path, tmp_ident: tuple[int, int] | None, expected_size: int) -> None:
    try:
        st = os.stat(tmp_path, follow_symlinks=False)
    except OSError as exc:
        raise OSError(errno.ENOENT, "临时文件缺失或不可访问", os.fspath(tmp_path)) from exc
    if tmp_ident is not None and st.st_ino and (st.st_dev, st.st_ino) != tmp_ident:
        raise OSError(errno.EEXIST, "临时文件在提交前已被外部替换", os.fspath(tmp_path))
    if st.st_size != expected_size:
        raise OSError(errno.EIO, "临时文件写入长度不匹配", os.fspath(tmp_path))


def atomic_write_bytes(
    dest: Path | str,
    payload: bytes,
    *,
    allow_overwrite: bool = False,
    protected_paths: Sequence[Path | str] = (),
    min_bytes: int = 0,
) -> Path:
    """Write ``payload`` to an owned sibling temp file, verify ``(st_dev, st_ino)``, and publish via ``os.replace``.

    When ``allow_overwrite`` is False, existing files (checked via ``lexists``, casefold sibling lookup,
    ``O_CREAT | O_EXCL`` reservation, and ``(st_dev, st_ino)`` identity) are never overwritten; a unique sibling
    filename is allocated instead.
    """
    data = bytes(payload)
    if len(data) < max(0, int(min_bytes)):
        raise ValueError("写入内容长度不足")

    target = Path(os.fspath(dest))
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(raw_tmp)
    try:
        st = os.fstat(fd)
        tmp_ident: tuple[int, int] | None = (st.st_dev, st.st_ino) if st.st_ino else None
    except OSError:
        tmp_ident = None

    committed = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            _sync_fd(fh.fileno())
    except BaseException:
        _unlink_if_owned(tmp_path, tmp_ident)
        raise

    try:
        _verify_owned_temp(tmp_path, tmp_ident, len(data))
        protected_idents, protected_keys = _collect_protected_state(protected_paths)

        with _ATOMIC_PUBLISH_LOCK:
            if allow_overwrite:
                if os.path.islink(target):
                    raise OSError(errno.EPERM, "拒绝覆盖符号链接目标", os.fspath(target))
                if target.is_dir():
                    raise IsADirectoryError(errno.EISDIR, "目标路径是目录", os.fspath(target))
                target_ident = _file_identity(target, follow_symlinks=False)
                if target_ident is not None and target_ident in protected_idents:
                    raise OSError(errno.EEXIST, "目标文件受保护，拒绝覆盖", os.fspath(target))
                _verify_owned_temp(tmp_path, tmp_ident, len(data))
                _replace_with_retry(tmp_path, target)
                committed = True
                return target

            for candidate in _iter_nonconflicting_candidates(target):
                if _candidate_conflicts(candidate, protected_idents, protected_keys):
                    continue
                try:
                    rfd = os.open(os.fspath(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                except FileExistsError:
                    continue
                try:
                    rst = os.fstat(rfd)
                    slot_ident: tuple[int, int] | None = (rst.st_dev, rst.st_ino) if rst.st_ino else None
                finally:
                    os.close(rfd)
                try:
                    _verify_owned_temp(tmp_path, tmp_ident, len(data))
                    cur_slot = os.stat(candidate, follow_symlinks=False)
                    if slot_ident is not None and cur_slot.st_ino and (cur_slot.st_dev, cur_slot.st_ino) != slot_ident:
                        continue
                    if cur_slot.st_size != 0:
                        continue
                    _replace_with_retry(tmp_path, candidate)
                    committed = True
                    return candidate
                except BaseException:
                    _unlink_if_owned(candidate, slot_ident, require_empty=True)
                    raise
        raise OSError(errno.EEXIST, "无法分配不冲突的输出路径", os.fspath(target))
    finally:
        if not committed:
            _unlink_if_owned(tmp_path, tmp_ident)


def atomic_write_text(
    dest: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    allow_overwrite: bool = False,
    protected_paths: Sequence[Path | str] = (),
    min_bytes: int = 0,
) -> Path:
    """Atomically write UTF-8 (or ``encoding``) text using sibling temp-file + ``(st_dev, st_ino)`` + ``os.replace``."""
    return atomic_write_bytes(
        dest,
        str(text).encode(encoding),
        allow_overwrite=allow_overwrite,
        protected_paths=protected_paths,
        min_bytes=min_bytes,
    )


def _clean_key(key: object) -> str:
    """A storable key: a movie id shape only; anything that could be a title or a URL becomes ''."""
    text = str(key or "").strip()
    return text if _KEY_RE.match(text) else ""


def sanitize_storage_key(raw: object, *, fallback_prefix: str = "vhub") -> str:
    """Return a deterministic ``_KEY_RE``-clean key (``^[A-Za-z0-9:_.-]{1,80}$``).

    Already-clean keys are returned unchanged. Keys containing disallowed characters (slashes,
    spaces, query params, Unicode) or exceeding 80 chars are sanitized to ASCII tokens plus a
    deterministic 12-char SHA-256 digest so distinct items never collide and raw URLs/titles
    never leak to disk.
    """
    text = str(raw or "").strip()
    if text and _KEY_RE.match(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(fallback_prefix or "vhub")).strip("_.-") or "vhub"
    parts = text.split(":", 1)
    if len(parts) == 2:
        site_part = re.sub(r"[^A-Za-z0-9_.-]+", "_", parts[0]).strip("_")[:24]
        id_part = re.sub(r"[^A-Za-z0-9_.-]+", "_", parts[1]).strip("_")[:36]
        head = f"{site_part}:{id_part}" if (site_part and id_part) else (site_part or id_part or prefix)
    else:
        cleaned = re.sub(r"[^A-Za-z0-9:_.-]+", "_", text).strip("_")[:60]
        head = cleaned or prefix
    max_head = 80 - 1 - len(digest)
    head = head[:max_head].rstrip("_:.-") or prefix[:max_head]
    candidate = f"{head}-{digest}"
    if not _KEY_RE.match(candidate):
        candidate = f"vhub:{digest}"
    return candidate


def _ms(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def clamp_skip_seconds(value: object) -> int:
    """Clamp intro/outro skip seconds into the supported 0..180s window."""
    try:
        raw = int(round(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return SKIP_MIN_SEC
    return max(SKIP_MIN_SEC, min(SKIP_MAX_SEC, raw))


def _fmt_tool_ms(ms: int) -> str:
    sec = max(0, int(ms or 0) // 1000)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# --------------------------------------------------------------------------------- multi-monitor / multi-DPI bounds
def _safe_screen_available_rect(screen: object) -> QRect | None:
    if screen is None:
        return None
    fn = getattr(screen, "availableGeometry", None)
    if not callable(fn):
        return None
    try:
        geo = fn()
    except Exception:
        return None
    if isinstance(geo, QRect) and geo.isValid() and geo.width() > 0 and geo.height() > 0:
        return QRect(geo)
    return None


def _safe_screen_dpr(screen: object) -> float:
    if screen is None:
        return 1.0
    fn = getattr(screen, "devicePixelRatio", None)
    if callable(fn):
        try:
            val = float(fn())
            if math.isfinite(val) and 0.5 <= val <= 8.0:
                return val
        except (TypeError, ValueError, RuntimeError):
            pass
    return 1.0


def sanitize_window_geometry_payload(data: object) -> tuple[QRect | None, float | None, bool | None]:
    """Parse persisted window geometry JSON into ``(rect, saved_dpr, on_top)`` safely."""
    if not isinstance(data, dict):
        return None, None, None
    rect: QRect | None = None
    try:
        raw_w = data.get("width")
        raw_h = data.get("height")
        raw_x = data.get("x", 0)
        raw_y = data.get("y", 0)
        if raw_w is not None and raw_h is not None:
            w_f = float(raw_w)
            h_f = float(raw_h)
            x_f = float(raw_x if raw_x is not None else 0)
            y_f = float(raw_y if raw_y is not None else 0)
            if all(math.isfinite(v) for v in (x_f, y_f, w_f, h_f)) and w_f > 0 and h_f > 0:
                rect = QRect(
                    max(-100_000, min(100_000, int(round(x_f)))),
                    max(-100_000, min(100_000, int(round(y_f)))),
                    max(1, min(32_768, int(round(w_f)))),
                    max(1, min(32_768, int(round(h_f)))),
                )
    except (TypeError, ValueError, OverflowError):
        rect = None

    saved_dpr: float | None = None
    if "dpr" in data and data.get("dpr") is not None:
        try:
            d_val = float(data.get("dpr"))
            if math.isfinite(d_val) and 0.5 <= d_val <= 8.0:
                saved_dpr = d_val
        except (TypeError, ValueError, OverflowError):
            saved_dpr = None

    on_top: bool | None = bool(data["on_top"]) if "on_top" in data else None
    return rect, saved_dpr, on_top


def clamp_rect_to_available_screens(
    rect: QRect,
    *,
    screens=None,
    primary_screen=None,
    min_size: QSize = _DEFAULT_WINDOW_MIN_SIZE,
    default_size: QSize = _DEFAULT_WINDOW_SIZE,
    saved_dpr: float | None = None,
) -> QRect:
    """Clamp a window geometry rectangle cleanly inside a visible screen's ``availableGeometry()``.

    Handles secondary monitor unplug and ``100% / 125% / 150% / 200%`` DPI scaling changes so no
    titlebar or corner can ever be restored off-screen.
    """
    live_screens = list(screens) if screens is not None else list(QGuiApplication.screens() or ())
    prim = primary_screen if primary_screen is not None else QApplication.primaryScreen()

    entries: list[tuple[QRect, float]] = []
    for scr in live_screens:
        g = _safe_screen_available_rect(scr)
        if g is not None:
            entries.append((g, _safe_screen_dpr(scr)))

    prim_entry: tuple[QRect, float] | None = None
    pg = _safe_screen_available_rect(prim)
    if pg is not None:
        prim_entry = (pg, _safe_screen_dpr(prim))

    if not entries and prim_entry is not None:
        entries.append(prim_entry)
    if not entries:
        return QRect(rect)

    src = QRect(rect)
    target_entry: tuple[QRect, float] | None = None
    best_area = 0
    if src.isValid() and src.width() > 0 and src.height() > 0:
        for entry in entries:
            inter = src.intersected(entry[0])
            area = max(0, inter.width()) * max(0, inter.height())
            if area > best_area:
                best_area = area
                target_entry = entry
    if target_entry is None:
        target_entry = prim_entry if prim_entry is not None else entries[0]

    target_geo, target_dpr = target_entry
    min_w = min(max(1, int(min_size.width())), target_geo.width())
    min_h = min(max(1, int(min_size.height())), target_geo.height())
    raw_w = int(src.width()) if (src.isValid() and src.width() > 0) else int(default_size.width())
    raw_h = int(src.height()) if (src.isValid() and src.height() > 0) else int(default_size.height())

    if (
        saved_dpr is not None
        and math.isfinite(saved_dpr)
        and 0.5 <= saved_dpr <= 8.0
        and target_dpr > 0.0
        and abs(saved_dpr - target_dpr) >= 0.05
    ):
        # Preserve proportional screen occupancy when logical viewport shrinks on higher DPI scales
        scale_ratio = saved_dpr / target_dpr
        if scale_ratio < 1.0 and (raw_w > target_geo.width() or raw_h > target_geo.height()):
            raw_w = int(round(raw_w * scale_ratio))
            raw_h = int(round(raw_h * scale_ratio))

    w = max(min_w, min(raw_w, target_geo.width()))
    h = max(min_h, min(raw_h, target_geo.height()))
    max_x = target_geo.left() + max(0, target_geo.width() - w)
    max_y = target_geo.top() + max(0, target_geo.height() - h)

    if best_area <= 0 and src.isValid() and not target_geo.contains(src.center()):
        out = QRect(0, 0, w, h)
        out.moveCenter(target_geo.center())
        x = max(target_geo.left(), min(out.left(), max_x))
        y = max(target_geo.top(), min(out.top(), max_y))
    else:
        raw_x = int(src.left()) if src.isValid() else target_geo.left()
        raw_y = int(src.top()) if src.isValid() else target_geo.top()
        x = max(target_geo.left(), min(raw_x, max_x))
        y = max(target_geo.top(), min(raw_y, max_y))
    return QRect(x, y, w, h)


def clamp_widget_to_available_screens(
    widget: QWidget,
    *,
    screens=None,
    primary_screen=None,
    rect: QRect | None = None,
    min_size: QSize | None = None,
    default_size: QSize = _DEFAULT_WINDOW_SIZE,
    saved_dpr: float | None = None,
    apply_geometry: bool = True,
) -> QRect:
    """Clamp a top-level widget's size & position safely inside available screens across DPI/monitor shifts."""
    if not _qt_valid(widget):
        return QRect()
    base_min = min_size if min_size is not None else widget.minimumSize()
    if not base_min.isValid() or base_min.width() <= 0 or base_min.height() <= 0:
        base_min = QSize(max(1, widget.minimumWidth()), max(1, widget.minimumHeight()))
    target_rect = QRect(rect) if rect is not None else QRect(widget.geometry())
    clamped = clamp_rect_to_available_screens(
        target_rect,
        screens=screens,
        primary_screen=primary_screen,
        min_size=base_min,
        default_size=default_size,
        saved_dpr=saved_dpr,
    )
    if apply_geometry and not widget.isFullScreen() and not widget.isMinimized():
        eff_min_w = min(max(1, base_min.width()), max(1, clamped.width()))
        eff_min_h = min(max(1, base_min.height()), max(1, clamped.height()))
        if widget.minimumWidth() != eff_min_w or widget.minimumHeight() != eff_min_h:
            widget.setMinimumSize(eff_min_w, eff_min_h)
        if clamped != widget.geometry():
            widget.setGeometry(clamped)
    return clamped


# ---------------------------------------------------------------------------------------------------- A-B loop
class AbLoop(QObject):
    """``mark(pos)`` sets A, then B, then clears; ``on_position(pos)`` jumps back to A once B is reached."""

    changed = Signal(str)  # "none" | "a" | "ab"

    def __init__(self, set_position: Callable[[int], object], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._set_position: Callable[[int], object] | None = set_position
        self._a: int | None = None
        self._b: int | None = None
        self._shut = False

    @property
    def state(self) -> str:
        return "none" if self._a is None else ("a" if self._b is None else "ab")

    @property
    def points(self) -> tuple[int | None, int | None]:
        return self._a, self._b

    def mark(self, position_ms: int) -> str:
        """Returns the new state.  A second mark closer than 500 ms to A is ignored (state stays "a")."""
        if self._shut or not _qt_valid(self):
            return "none"
        pos = _ms(position_ms)
        if self._a is None:
            self._a = pos
        elif self._b is None:
            if abs(pos - self._a) < AB_MIN_MS:
                return "a"
            self._a, self._b = min(self._a, pos), max(self._a, pos)
        else:
            self._a = self._b = None
        self.changed.emit(self.state)
        return self.state

    def clear(self) -> None:
        if self._a is None and self._b is None:
            return
        self._a = self._b = None
        if not self._shut and _qt_valid(self):
            self.changed.emit("none")

    def on_position(self, position_ms: int) -> bool:
        """Feed every position change; True when it jumped back to A."""
        if self._shut or not _qt_valid(self) or self._a is None or self._b is None or _ms(position_ms) < self._b:
            return False
        cb = self._set_position
        if callable(cb):
            cb(self._a)
        return True

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._a = self._b = None
        self._set_position = None


# --------------------------------------------------------------------------------------------------- bookmarks
class BookmarkList(QObject):
    """Bookmarks (milliseconds) per movie key.  RAM-only unless ``ResumeMemory`` turns persistence on."""

    changed = Signal(str)       # key
    io_error = Signal(str, str) # (diag_code, detail)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._marks: dict[str, list[int]] = {}
        self._path: Path | None = None
        self._shut = False
        self._last_error: str = ""

    @property
    def last_error(self) -> str:
        return self._last_error

    def add(self, key: str, ms: int) -> bool:
        """False when it merges into an existing bookmark (within 1 s) or the key already holds 100."""
        if self._shut or not _qt_valid(self):
            return False
        key = str(key or "")
        marks = self._marks.get(key, [])
        pos = _ms(ms)
        if not key or len(marks) >= BOOKMARK_MAX or any(abs(m - pos) <= BOOKMARK_MERGE_MS for m in marks):
            return False
        self._marks[key] = sorted([*marks, pos])
        self._notify(key)
        return True

    def remove(self, key: str, ms: int) -> bool:
        if self._shut or not _qt_valid(self):
            return False
        marks = self._marks.get(str(key or ""))
        if not marks or _ms(ms) not in marks:
            return False
        marks.remove(_ms(ms))
        if not marks:
            del self._marks[key]
        self._notify(key)
        return True

    def list(self, key: str) -> list[int]:
        return [*self._marks.get(str(key or ""), ())]

    def clear(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        keys = [*self._marks]
        self._marks.clear()
        for key in keys:
            self._notify(key)

    def export_json(
        self,
        dest: Path | str,
        *,
        key: str | None = None,
        allow_overwrite: bool = False,
    ) -> Path:
        """Atomically export bookmarks to ``dest`` without overwriting existing files by default."""
        if key is not None:
            clean = _clean_key(key) or sanitize_storage_key(key, fallback_prefix="bm")
            payload = {clean: self.list(key)}
        else:
            payload = {_clean_key(k): list(v) for k, v in self._marks.items() if _clean_key(k) and v}
        return atomic_write_text(
            dest,
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
            allow_overwrite=allow_overwrite,
            min_bytes=2,
        )

    def _emit_io_error(self, code: str, exc: BaseException) -> None:
        detail = f"{type(exc).__name__}: {exc}"
        self._last_error = f"{code}: {detail}"
        log_step("player", code, False, type(exc).__name__)
        _log.warning("[%s] %s", code, detail)
        if not self._shut and _qt_valid(self):
            try:
                self.io_error.emit(code, detail)
            except RuntimeError:
                pass

    def _notify(self, key: str) -> None:
        self._save()
        if not self._shut and _qt_valid(self):
            self.changed.emit(key)

    # persistence, driven by ResumeMemory
    def _attach_file(self, path: Path) -> None:
        if self._shut:
            return
        self._path = path
        self._load()
        self._save()

    def _detach_file(self) -> bool:
        """Stop saving and delete the file; True when there was one and it is gone."""
        path, self._path = self._path, None
        if path is None:
            return False
        try:
            existed = path.exists()
            path.unlink(missing_ok=True)
            path.with_suffix(".tmp").unlink(missing_ok=True)
            return existed
        except OSError as exc:
            self._emit_io_error("E_BOOKMARKS_DELETE", exc)
            return False

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._emit_io_error("E_BOOKMARKS_LOAD", exc)
            return
        if not isinstance(data, dict):
            return
        for key, marks in data.items():
            clean = _clean_key(key)
            if not clean or not isinstance(marks, (list, tuple)):
                continue
            kept = self._marks.setdefault(clean, [])
            for m in sorted(_ms(v) for v in marks if isinstance(v, int)):
                if len(kept) < BOOKMARK_MAX and all(abs(m - k) > BOOKMARK_MERGE_MS for k in kept):
                    kept.append(m)
            kept.sort()

    def _save(self) -> None:
        if self._shut or self._path is None:
            return
        try:
            data = {_clean_key(k): v for k, v in self._marks.items() if _clean_key(k) and v}
            atomic_write_text(
                self._path,
                json.dumps(data),
                encoding="utf-8",
                allow_overwrite=True,
                min_bytes=2,
            )
            self._last_error = ""
        except OSError as exc:
            self._emit_io_error("E_BOOKMARKS_SAVE", exc)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._path = None
        self._marks.clear()


# ------------------------------------------------------------------------------------------------ resume memory
@dataclass(frozen=True)
class PersistResult:
    """Outcome of ``set_persistent``: what is on now, and what switching off deleted."""

    enabled: bool
    ok: bool = True
    deleted_positions: int = 0
    deleted_bookmarks: bool = False


def _default_dir() -> Path:
    from ...core.db_credentials import default_credentials_path

    return default_credentials_path().parent


def _default_settings():
    from PySide6.QtCore import QSettings

    from ...core.settings import app_dir
    from ..viewer import UI_STATE_FILE

    return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)


class ResumeMemory:
    """Last position per movie key: an LRU of 200 in RAM, optionally mirrored to a private ``CinemaStore``.

    Persistence is off by default and follows the QSettings key ``db_player/remember``.  It covers the bookmarks of
    ``bookmarks`` too.  Only ids and milliseconds are written; the database is separate from the cinema's own one.
    """

    def __init__(self, bookmarks: BookmarkList | None = None, *, base_dir: Path | None = None,
                 settings_factory: Callable[[], object] | None = None) -> None:
        self._bookmarks = bookmarks
        self._base_dir = base_dir
        self._settings_factory = settings_factory or _default_settings
        self._pos: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self._store = None
        self._shut = False
        if self._setting():
            self._enable()

    @property
    def persistent(self) -> bool:
        return self._store is not None

    def get(self, key: str) -> int:
        """Milliseconds to resume at, 0 when there is nothing worth resuming."""
        hit = self._pos.get(str(key or ""))
        return hit[0] if hit is not None else 0

    def put(self, key: str, position_ms: int, duration_ms: int) -> None:
        """Remember; under 5 s is ignored, over 95 % or less than 15 s left forgets the movie."""
        if self._shut:
            return
        key, pos, dur = str(key or ""), _ms(position_ms), _ms(duration_ms)
        if not key or pos < RESUME_MIN_MS:
            return
        if dur > 0 and (pos > dur * RESUME_DONE_RATIO or dur - pos < RESUME_TAIL_MS):
            self.forget(key)
            return
        self._pos[key] = (pos, dur)
        self._pos.move_to_end(key)
        self._write(key, pos, dur)
        while len(self._pos) > RESUME_MAX:
            old, _ = self._pos.popitem(last=False)
            self._erase(old)

    def forget(self, key: str) -> None:
        self._pos.pop(str(key or ""), None)
        self._erase(str(key or ""))

    def set_persistent(self, on: bool) -> PersistResult:
        """Switch disk storage.  On: current RAM data is stored too.  Off: the stored rows and the bookmark file are
        deleted (counts in the result); RAM data stays until the app ends."""
        if self._shut:
            return PersistResult(False, False)
        ok = self._save_setting(bool(on))
        if on:
            if self._store is None and not self._enable():
                self._save_setting(False)
                return PersistResult(False, False)
            return PersistResult(True, ok)
        rows, rows_ok = self._disable()
        return PersistResult(False, ok and rows_ok, rows[0], rows[1])

    def _dir(self) -> Path:
        return Path(self._base_dir) if self._base_dir is not None else _default_dir()

    def _setting(self) -> bool:
        try:
            return str(self._settings_factory().value(SETTING_KEY, "")).lower() in ("1", "true")
        except Exception as exc:  # noqa: BLE001 - a broken settings file means "off"
            log_step("player", "remember_setting", False, type(exc).__name__)
            return False

    def _save_setting(self, on: bool) -> bool:
        try:
            st = self._settings_factory()
            st.setValue(SETTING_KEY, "1" if on else "0")
            st.sync()
            return True
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_setting", False, type(exc).__name__)
            return False

    def _enable(self) -> bool:
        try:
            from ...core.cinema_store import CinemaStore

            self._store = CinemaStore(base_dir=self._dir())
            stored = self._store.list_history(limit=RESUME_MAX)
        except Exception as exc:  # noqa: BLE001 - sqlite / disk
            log_step("player", "remember_on", False, type(exc).__name__)
            self._store = None
            return False
        live, self._pos = self._pos, OrderedDict()
        for row in reversed(stored):
            if row.source_id == _SOURCE_ID:
                self._pos[row.item_key] = (row.position_ms, row.duration_ms)
        for key, value in live.items():
            self._pos[key] = value
            self._pos.move_to_end(key)
            self._write(key, *value)
        while len(self._pos) > RESUME_MAX:
            self._erase(self._pos.popitem(last=False)[0])
        if self._bookmarks is not None:
            self._bookmarks._attach_file(self._dir() / BOOKMARK_FILE)
        return True

    def _disable(self) -> tuple[tuple[int, bool], bool]:
        store, self._store = self._store, None
        marks = self._bookmarks._detach_file() if (self._bookmarks is not None and store is not None) else False
        if store is None:
            return (0, False), True
        count = 0
        try:
            import sqlite3

            conn = sqlite3.connect(str(store.db_path), timeout=5.0)
            try:
                conn.execute("PRAGMA secure_delete=ON")
                count = conn.execute("DELETE FROM watch_history WHERE source_id = ?", (_SOURCE_ID,)).rowcount
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_off", False, type(exc).__name__)
            return (count, marks), False
        return (count, marks), True

    def _write(self, key: str, pos: int, dur: int) -> None:
        clean = _clean_key(key)
        if self._store is None or not clean:
            return
        try:
            from ...core.cinema_models import CinemaItem

            item = CinemaItem(key=clean, title=clean, source_id=_SOURCE_ID, source_name="")
            self._store.record_progress(item, route_name="", episode_index=0, episode_name="", episode_url="",
                                        position_ms=pos, duration_ms=dur)
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_write", False, type(exc).__name__)

    def _erase(self, key: str) -> None:
        clean = _clean_key(key)
        if self._store is None or not clean:
            return
        try:
            self._store.delete_history(clean)
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_erase", False, type(exc).__name__)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        store, self._store = self._store, None
        if store is not None:
            try:
                store.close()
            except Exception as exc:  # noqa: BLE001
                log_step("player", "remember_close", False, type(exc).__name__)
        self._pos.clear()


# --------------------------------------------------------------------------------------------------- frame step
class FrameStepper:
    """Approximate frame stepping: pause, then move by one frame time (40 ms when the rate is unknown)."""

    def __init__(self, player_getter: Callable[[], object | None]) -> None:
        self._get: Callable[[], object | None] = player_getter
        self._shut = False

    def step_ms(self) -> int:
        if self._shut:
            return STEP_MS
        player = self._get()
        if not _qt_valid(player):
            return STEP_MS
        mp = getattr(player, "_mp", None)
        if not _qt_valid(mp):
            return STEP_MS
        try:
            md = mp.metaData()
            fps = float(md.value(md.Key.VideoFrameRate) or 0)
            if 5.0 <= fps <= 240.0:
                return max(1, round(1000 / fps))
        except Exception as exc:  # noqa: BLE001 - no media / no metadata
            _log.debug("[E_STEPPER_FPS] metadata fps lookup fallback: %s", type(exc).__name__)
        return STEP_MS

    def step(self, direction: int = 1) -> int:
        """Step forward (> 0) or backward; returns the new position, -1 when there is nothing to step."""
        if self._shut:
            return -1
        player = self._get()
        if not _qt_valid(player):
            return -1
        mp = getattr(player, "_mp", None)
        if mp is None or not _qt_valid(mp):
            return -1
        try:
            dur = int(mp.duration())
            if dur <= 0:
                return -1
            mp.pause()
            target = int(mp.position()) + (self.step_ms() if direction >= 0 else -self.step_ms())
            target = max(0, min(dur - 1, target))
            mp.setPosition(target)
            return target
        except RuntimeError as exc:  # C++ side gone
            _log.debug("[E_STEPPER_STEP] player object gone during frame step: %s", exc)
            return -1

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._get = lambda: None


# ----------------------------------------------------------------------------------------------- rotate / mirror
class FrameTransform(QObject):
    """Rotation (0/90/180/270) and mirroring by forwarding frames through an intermediate ``QVideoSink``.

    Default state: untouched (the player renders straight into its video widget).  Otherwise ``player._mp`` renders
    into our sink and copies go on to the widget's sink.

    What the owner must do on ``transform_changed``: ``player.video_sink()`` (= ``mp.videoSink()``) is another object
    now, so re-run ``JavdbPlayerHost._attach_media_player_hooks(player._mp)`` and, when the mini window is active,
    ``attach`` it again.  The sink stays alive for the lifetime of this object, so a late disconnect from it is safe.
    Screenshots and the mini window see the ORIGINAL orientation (they read the player's sink).

    It re-applies itself after ``playback_generation_changed`` (new source or a recreated ``_mp``); ``sync()`` forces it.
    """

    transform_changed = Signal(int, bool)  # rotation, mirrored

    def __init__(self, player_getter: Callable[[], object | None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._get = player_getter
        self._rotation = 0
        self._mirrored = False
        self._sink = None
        self._mp = None          # the media player our sink is installed on
        self._target = None
        self._signal_owner = None
        self._shut = False
        self._gen_timer = QTimer(self)
        self._gen_timer.setSingleShot(True)
        self._gen_timer.timeout.connect(self._after_generation)

    @property
    def rotation(self) -> int:
        return self._rotation

    @property
    def mirrored(self) -> bool:
        return self._mirrored

    @property
    def active(self) -> bool:
        return bool(self._rotation or self._mirrored)

    def rotate(self) -> int:
        self._set((self._rotation + 90) % 360, self._mirrored)
        return self._rotation

    def toggle_mirror(self) -> bool:
        self._set(self._rotation, not self._mirrored)
        return self._mirrored

    def reset(self) -> None:
        self._set(0, False)

    def _set(self, rotation: int, mirrored: bool) -> None:
        if self._shut or not _qt_valid(self) or (rotation, mirrored) == (self._rotation, self._mirrored):
            return
        self._rotation, self._mirrored = rotation, mirrored
        self.sync()
        if self._sink is not None and _qt_valid(self._sink) and self._mp is not None and _qt_valid(self._mp):
            self._forward(self._sink.videoFrame())  # a paused picture turns at once
        self.transform_changed.emit(rotation, mirrored)

    def sync(self) -> None:
        """Make the player's output match the current state (idempotent)."""
        if self._shut or not _qt_valid(self):
            return
        player = self._get()
        if not _qt_valid(player):
            self._mp = self._target = None
            return
        self._watch(player)
        mp = getattr(player, "_mp", None)
        widget = getattr(player, "_video_widget", None)
        if mp is None or widget is None or not _qt_valid(mp) or not _qt_valid(widget):
            self._mp = self._target = None
            return
        try:
            if self.active:
                if self._sink is None:
                    from PySide6.QtMultimedia import QVideoSink

                    self._sink = QVideoSink(self)
                    self._sink.videoFrameChanged.connect(self._forward)
                self._target = widget.videoSink()
                if mp.videoSink() is not self._sink:
                    frame = mp.videoSink().videoFrame() if mp.videoSink() is not None else None
                    self._mp = mp
                    mp.setVideoSink(self._sink)
                    if frame is not None and frame.isValid() and not self._sink.videoFrame().isValid():
                        self._sink.setVideoFrame(frame)
                self._mp = mp
            elif self._mp is not None:
                self._restore(mp, widget)
        except RuntimeError as exc:
            log_step("player", "transform", False, str(exc))
            self._mp = self._target = None

    def _restore(self, mp, widget) -> None:
        self._mp = self._target = None
        if not _qt_valid(mp) or not _qt_valid(widget):
            return
        if self._sink is not None and _qt_valid(self._sink) and mp.videoSink() is self._sink:
            frame = self._sink.videoFrame()
            mp.setVideoOutput(widget)
            if frame.isValid():
                widget.videoSink().setVideoFrame(frame)

    def _forward(self, frame) -> None:
        target = self._target
        if self._shut or not _qt_valid(self) or target is None or not _qt_valid(target) or frame is None or not frame.isValid():
            return
        try:
            from PySide6.QtMultimedia import QtVideo, QVideoFrame

            copy = QVideoFrame(frame)
            copy.setRotation(QtVideo.Rotation(self._rotation))
            copy.setMirrored(self._mirrored)
            target.setVideoFrame(copy)
        except RuntimeError:  # the widget went away first
            self._target = None

    def _watch(self, player) -> None:
        sig = getattr(player, "playback_generation_changed", None)
        if sig is None or player is self._signal_owner or not _qt_valid(player):
            return
        self._unwatch()
        sig.connect(self._on_generation)
        self._signal_owner = player

    def _unwatch(self) -> None:
        owner, self._signal_owner = self._signal_owner, None
        if owner is not None and _qt_valid(owner):
            try:
                owner.playback_generation_changed.disconnect(self._on_generation)
            except (RuntimeError, TypeError):
                pass

    def stop_timers(self) -> None:
        """Stop pending deferred generation resync timer cleanly (0% idle CPU)."""
        if _qt_valid(self._gen_timer):
            try:
                self._gen_timer.stop()
            except RuntimeError:
                pass

    def _on_generation(self, _generation: int = 0) -> None:
        if self._shut or not self.active or not _qt_valid(self) or not _qt_valid(self._gen_timer):
            return
        # emitted before play_episode creates / re-targets the media player: look once it has returned
        self._gen_timer.start(0)

    def _after_generation(self) -> None:
        if self._shut or not _qt_valid(self) or not self.active:
            return
        before = self._mp
        self.sync()
        if self._mp is not before and self._mp is not None:
            self.transform_changed.emit(self._rotation, self._mirrored)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self.stop_timers()
        if _qt_valid(self._gen_timer):
            try:
                self._gen_timer.timeout.disconnect(self._after_generation)
            except (RuntimeError, TypeError):
                pass
        self._unwatch()
        self._rotation, self._mirrored = 0, False
        if self._mp is not None:
            player = self._get()
            if _qt_valid(player):
                try:
                    mp, widget = getattr(player, "_mp", None), getattr(player, "_video_widget", None)
                    if mp is not None and widget is not None:
                        self._restore(mp, widget)
                except RuntimeError:
                    pass
        if self._sink is not None and _qt_valid(self._sink):
            try:
                self._sink.videoFrameChanged.disconnect(self._forward)
            except (RuntimeError, TypeError):
                pass
        self._mp = self._target = None


# --------------------------------------------------------------------------------------------------- sleep timer
class SleepTimer(QObject):
    """``set(minutes)``, ``set("end")`` (fires on ``notify_finished()``) or ``set(0)`` = off; fires once."""

    tick = Signal(int)       # remaining seconds, 0 when off, -1 in "end" mode
    changed = Signal(str)    # "off" | "timer" | "end"

    def __init__(self, on_fire: Callable[[], object], parent: QObject | None = None, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(parent)
        self._on_fire: Callable[[], object] | None = on_fire
        self._clock = clock
        self._deadline = 0.0
        self._mode = "off"
        self._shut = False
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)

    @property
    def mode(self) -> str:
        return self._mode

    def set(self, value: float | str) -> None:
        if self._shut or not _qt_valid(self):
            return
        if _qt_valid(self._timer):
            self._timer.stop()
        if value == "end":
            self._mode = "end"
        else:
            try:
                minutes = float(value)
            except (TypeError, ValueError):
                minutes = 0.0
            self._mode = "timer" if minutes > 0 else "off"
            if self._mode == "timer" and _qt_valid(self._timer):
                self._deadline = self._clock() + minutes * 60
                self._timer.start()
        self.changed.emit(self._mode)
        self.tick.emit(self.remaining())

    def remaining(self) -> int:
        if self._mode == "timer":
            return max(0, int(self._deadline - self._clock() + 0.999))
        return -1 if self._mode == "end" else 0

    def notify_finished(self) -> bool:
        """The video ended; True when the "end" mode fired (the owner must not start the next title)."""
        if self._shut or not _qt_valid(self) or self._mode != "end":
            return False
        self._fire()
        return True

    def _on_tick(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        left = self.remaining()
        if self._mode == "timer" and left <= 0:
            self._fire()
        else:
            self.tick.emit(left)

    def _fire(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        cb = self._on_fire
        self.set(0)
        if callable(cb):
            cb()

    def pause_timer(self) -> None:
        """Stop periodic countdown ticks while hidden/idle without discarding armed mode/deadline."""
        if _qt_valid(self._timer):
            try:
                self._timer.stop()
            except RuntimeError:
                pass

    def resume_timer(self) -> None:
        """Resume periodic countdown ticks if an active timed sleep deadline is still armed."""
        if self._shut or not _qt_valid(self) or self._mode != "timer":
            return
        if self.remaining() <= 0:
            self._fire()
            return
        if _qt_valid(self._timer) and not self._timer.isActive():
            try:
                self._timer.start()
            except RuntimeError:
                pass

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._mode = "off"
        self._on_fire = None
        self.pause_timer()
        if _qt_valid(self._timer):
            try:
                self._timer.timeout.disconnect(self._on_tick)
            except (RuntimeError, TypeError):
                pass


# ---------------------------------------------------------------------------------------- intro / outro skip memory
class IntroOutroMemory(QObject):
    """Per-series intro & outro skip durations (0..180 s), optionally persisted atomically with sanitized keys."""

    changed = Signal(str, int, int)  # (sanitized_key, intro_sec, outro_sec)
    io_error = Signal(str, str)      # (diag_code, detail)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        storage_path: Path | str | None = None,
    ) -> None:
        super().__init__(parent)
        self._timings: dict[str, tuple[int, int]] = {}
        self._path: Path | None = None
        self._shut = False
        self._last_error = ""
        if storage_path is not None:
            self.attach_file(storage_path)

    @property
    def last_error(self) -> str:
        return self._last_error

    @staticmethod
    def normalize_key(raw_key: object) -> str:
        text = str(raw_key or "").strip()
        if not text:
            return ""
        return _clean_key(text) or sanitize_storage_key(text, fallback_prefix="series")

    def has_entry(self, key: object) -> bool:
        norm = self.normalize_key(key)
        return bool(norm and norm in self._timings)

    def get(self, key: object) -> tuple[int, int]:
        norm = self.normalize_key(key)
        if not norm:
            return (0, 0)
        return self._timings.get(norm, (0, 0))

    def get_intro(self, key: object) -> int:
        return self.get(key)[0]

    def get_outro(self, key: object) -> int:
        return self.get(key)[1]

    def set_intro(self, key: object, seconds: object) -> int:
        cur_intro, cur_outro = self.get(key)
        new_intro = clamp_skip_seconds(seconds)
        if new_intro != cur_intro or not self.has_entry(key):
            self.set_timings(key, new_intro, cur_outro)
        return new_intro

    def set_outro(self, key: object, seconds: object) -> int:
        cur_intro, cur_outro = self.get(key)
        new_outro = clamp_skip_seconds(seconds)
        if new_outro != cur_outro or not self.has_entry(key):
            self.set_timings(key, cur_intro, new_outro)
        return new_outro

    def set_timings(self, key: object, intro_sec: object, outro_sec: object) -> tuple[int, int]:
        if self._shut or not _qt_valid(self):
            return (0, 0)
        norm = self.normalize_key(key)
        intro = clamp_skip_seconds(intro_sec)
        outro = clamp_skip_seconds(outro_sec)
        if not norm:
            return (intro, outro)
        prev = self._timings.get(norm)
        if intro == 0 and outro == 0:
            if prev is None:
                return (0, 0)
            self._timings.pop(norm, None)
        else:
            if prev == (intro, outro):
                return (intro, outro)
            self._timings[norm] = (intro, outro)
        self._save()
        if not self._shut and _qt_valid(self):
            self.changed.emit(norm, intro, outro)
        return (intro, outro)

    def clear(self, key: object = "") -> None:
        if self._shut or not _qt_valid(self):
            return
        raw = str(key or "").strip()
        if raw:
            norm = self.normalize_key(raw)
            if norm and norm in self._timings:
                self._timings.pop(norm, None)
                self._save()
                self.changed.emit(norm, 0, 0)
            return
        if not self._timings:
            return
        keys = list(self._timings)
        self._timings.clear()
        self._save()
        for norm in keys:
            if not self._shut and _qt_valid(self):
                self.changed.emit(norm, 0, 0)

    def attach_file(self, path: Path | str | None) -> None:
        if self._shut:
            return
        self._path = Path(path) if path is not None else None
        if self._path is not None:
            self._load()

    def detach_file(self, *, delete_disk: bool = False) -> bool:
        path, self._path = self._path, None
        if path is None or not delete_disk:
            return False
        try:
            existed = path.exists()
            path.unlink(missing_ok=True)
            return existed
        except OSError as exc:
            self._emit_io_error("E_SKIP_PREFS_DELETE", exc)
            return False

    def _emit_io_error(self, code: str, exc: BaseException) -> None:
        detail = f"{type(exc).__name__}: {exc}"
        self._last_error = f"{code}: {detail}"
        log_step("player", code, False, type(exc).__name__)
        _log.warning("[%s] %s", code, detail)
        if not self._shut and _qt_valid(self):
            try:
                self.io_error.emit(code, detail)
            except RuntimeError:
                pass

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._emit_io_error("E_SKIP_PREFS_LOAD", exc)
            return
        if not isinstance(data, dict):
            return
        for key, raw_val in data.items():
            clean = _clean_key(key)
            if not clean:
                continue
            intro = outro = 0
            if isinstance(raw_val, (list, tuple)) and len(raw_val) >= 2:
                intro = clamp_skip_seconds(raw_val[0])
                outro = clamp_skip_seconds(raw_val[1])
            elif isinstance(raw_val, dict):
                intro = clamp_skip_seconds(raw_val.get("intro", 0))
                outro = clamp_skip_seconds(raw_val.get("outro", 0))
            if intro > 0 or outro > 0:
                self._timings[clean] = (intro, outro)

    def _save(self) -> None:
        if self._shut or self._path is None:
            return
        try:
            payload = {
                _clean_key(k): [int(v[0]), int(v[1])]
                for k, v in self._timings.items()
                if _clean_key(k) and (v[0] > 0 or v[1] > 0)
            }
            atomic_write_text(
                self._path,
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
                allow_overwrite=True,
                min_bytes=2,
            )
            self._last_error = ""
        except OSError as exc:
            self._emit_io_error("E_SKIP_PREFS_SAVE", exc)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._path = None
        self._timings.clear()


# ------------------------------------------------------------------ click-to-jump + wheel fine-step slider fallback
def _slider_value_for_point(slider: QSlider, pos_x: float, pos_y: float) -> int:
    """Map a local widget point directly to a slider value using QStyle groove/handle geometry."""
    opt = QStyleOptionSlider()
    slider.initStyleOption(opt)
    style = slider.style()
    groove = style.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, slider)
    handle = style.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, slider)
    if slider.orientation() == Qt.Vertical:
        if groove.height() <= 0:
            groove = slider.rect()
        handle_h = max(0, min(handle.height(), max(0, groove.height() - 1)))
        span_min = groove.y() + handle_h // 2
        span_len = max(1, groove.height() - handle_h)
        pos = max(0, min(span_len, int(round(pos_y)) - span_min))
        return QStyle.sliderValueFromPosition(
            slider.minimum(), slider.maximum(), pos, span_len, not opt.upsideDown
        )
    if groove.width() <= 0:
        groove = slider.rect()
    handle_w = max(0, min(handle.width(), max(0, groove.width() - 1)))
    span_min = groove.x() + handle_w // 2
    span_len = max(1, groove.width() - handle_w)
    pos = max(0, min(span_len, int(round(pos_x)) - span_min))
    return QStyle.sliderValueFromPosition(
        slider.minimum(), slider.maximum(), pos, span_len, opt.upsideDown
    )


def _apply_slider_wheel_step(slider: QSlider, event, wheel_step: int | None = None) -> bool:
    """Apply fine-step mouse wheel adjustment to ``slider``, honoring singleStep and invertedControls."""
    if not slider.isEnabled() or slider.maximum() <= slider.minimum():
        return False
    angle = event.angleDelta()
    delta = angle.y() if angle.y() != 0 else angle.x()
    if delta != 0:
        notches = delta / 120.0
        steps = int(notches) if abs(notches) >= 1.0 else (1 if delta > 0 else -1)
    else:
        pixel = event.pixelDelta()
        pdelta = pixel.y() if pixel.y() != 0 else pixel.x()
        if pdelta == 0:
            return False
        steps = 1 if pdelta > 0 else -1
    step_unit = int(wheel_step) if (wheel_step is not None and int(wheel_step) > 0) else max(1, int(slider.singleStep()))
    if slider.invertedControls():
        steps = -steps
    target = max(slider.minimum(), min(slider.maximum(), slider.value() + steps * step_unit))
    slider.setValue(target)
    event.accept()
    return True


class _LocalClickJumpSlider(QSlider):
    """Click-to-jump + smooth drag + wheel fine-step QSlider (Wave-1 fallback for widgets.ClickJumpSlider)."""

    jump_committed = Signal(int)

    def __init__(
        self,
        orientation: Qt.Orientation | QWidget | None = Qt.Horizontal,
        parent: QWidget | None = None,
        *,
        wheel_step: int | None = None,
    ) -> None:
        if isinstance(orientation, QWidget) and parent is None:
            parent = orientation
            orientation = Qt.Horizontal
        elif orientation is None:
            orientation = Qt.Horizontal
        super().__init__(orientation, parent)
        self._wheel_step: int = int(wheel_step) if (wheel_step is not None and int(wheel_step) > 0) else 0
        self._press_dragging: bool = False
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

    def set_wheel_step(self, step: int | None) -> None:
        self._wheel_step = int(step) if (step is not None and int(step) > 0) else 0

    def wheel_step(self) -> int:
        return self._wheel_step if self._wheel_step > 0 else max(1, int(self.singleStep()))

    def value_for_point(self, x: float, y: float = 0.0) -> int:
        return _slider_value_for_point(self, x, y)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.isEnabled() and self.maximum() > self.minimum():
            pt = event.position() if hasattr(event, "position") else event.pos()
            val = _slider_value_for_point(self, float(pt.x()), float(pt.y()))
            self._press_dragging = True
            self.setSliderDown(True)
            self.setSliderPosition(val)
            if self.hasTracking() and self.value() != val:
                self.setValue(val)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if (
            self._press_dragging
            and (event.buttons() & Qt.LeftButton)
            and self.isEnabled()
            and self.maximum() > self.minimum()
        ):
            pt = event.position() if hasattr(event, "position") else event.pos()
            val = _slider_value_for_point(self, float(pt.x()), float(pt.y()))
            self.setSliderPosition(val)
            if self.hasTracking() and self.value() != val:
                self.setValue(val)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._press_dragging:
            self._press_dragging = False
            pt = event.position() if hasattr(event, "position") else event.pos()
            val = _slider_value_for_point(self, float(pt.x()), float(pt.y()))
            self.setSliderPosition(val)
            if self.value() != val:
                self.setValue(val)
            self.setSliderDown(False)
            self.jump_committed.emit(val)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if _apply_slider_wheel_step(self, event, self._wheel_step or None):
            self.jump_committed.emit(self.value())
            return
        super().wheelEvent(event)


class _ClickJumpEventFilter(QObject):
    """Idempotent event filter adding click-to-jump + drag + wheel fine-step to any existing QSlider."""

    def __init__(self, slider: QSlider, *, wheel_step: int | None = None) -> None:
        super().__init__(slider)
        self._slider = slider
        self._wheel_step = int(wheel_step) if (wheel_step is not None and int(wheel_step) > 0) else 0
        self._dragging = False

    def set_wheel_step(self, step: int | None) -> None:
        self._wheel_step = int(step) if (step is not None and int(step) > 0) else 0

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        slider = self._slider
        if obj is not slider or not _qt_valid(slider) or event is None:
            return False
        etype = event.type()
        if etype == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.LeftButton and slider.isEnabled() and slider.maximum() > slider.minimum():
                pt = event.position() if hasattr(event, "position") else event.pos()
                val = _slider_value_for_point(slider, float(pt.x()), float(pt.y()))
                self._dragging = True
                slider.setSliderDown(True)
                slider.setSliderPosition(val)
                if slider.hasTracking() and slider.value() != val:
                    slider.setValue(val)
                event.accept()
                return True
        elif etype == QEvent.Type.MouseMove:
            if (
                self._dragging
                and (event.buttons() & Qt.LeftButton)
                and slider.isEnabled()
                and slider.maximum() > slider.minimum()
            ):
                pt = event.position() if hasattr(event, "position") else event.pos()
                val = _slider_value_for_point(slider, float(pt.x()), float(pt.y()))
                slider.setSliderPosition(val)
                if slider.hasTracking() and slider.value() != val:
                    slider.setValue(val)
                event.accept()
                return True
        elif etype == QEvent.Type.MouseButtonRelease:
            if event.button() == Qt.LeftButton and self._dragging:
                self._dragging = False
                pt = event.position() if hasattr(event, "position") else event.pos()
                val = _slider_value_for_point(slider, float(pt.x()), float(pt.y()))
                slider.setSliderPosition(val)
                if slider.value() != val:
                    slider.setValue(val)
                slider.setSliderDown(False)
                event.accept()
                return True
        elif etype == QEvent.Type.Wheel:
            if _apply_slider_wheel_step(slider, event, self._wheel_step or None):
                return True
        return False


ClickJumpSlider = _WidgetsClickJumpSlider if _WidgetsClickJumpSlider is not None else _LocalClickJumpSlider


def install_click_jump_behavior(slider: QSlider, *, wheel_step: int | None = None) -> QSlider:
    """Attach click-to-jump + wheel fine-step behavior to ``slider`` (delegating to widgets when available)."""
    if _widgets_install_click_jump is not None:
        try:
            res = _widgets_install_click_jump(slider, wheel_step=wheel_step)
        except TypeError:
            res = _widgets_install_click_jump(slider)
        return res if isinstance(res, QSlider) else slider
    if isinstance(slider, _LocalClickJumpSlider):
        if wheel_step is not None:
            slider.set_wheel_step(wheel_step)
        return slider
    existing = getattr(slider, "_og_click_jump_filter", None)
    if isinstance(existing, _ClickJumpEventFilter) and _qt_valid(existing):
        if wheel_step is not None:
            existing.set_wheel_step(wheel_step)
        return slider
    flt = _ClickJumpEventFilter(slider, wheel_step=wheel_step)
    slider.installEventFilter(flt)
    slider.setCursor(Qt.PointingHandCursor)
    slider.setMouseTracking(True)
    setattr(slider, "_og_click_jump_filter", flt)
    return slider


# -------------------------------------------------------------------------------- unified v1.4.0 + v1.5.0 key hints
UNIFIED_PLAYER_KEY_HINTS: tuple[tuple[str, str], ...] = (
    ("M", "静音"),
    ("B", "书签"),
    ("X", "减速"),
    ("C", "加速"),
    ("Z", "重置1.0x"),
)

PRO_VIDEO_KEY_HINTS: tuple[tuple[str, str], ...] = (
    ("S", "截图到剪贴板"),
    ("A", "画面比例"),
    ("[/]", "字幕±0.1s"),
    ("Shift+[/]", "字幕±0.5s"),
    ("\\", "字幕归零"),
    ("Ctrl+[/]", "音画±0.1s"),
    ("Ctrl+\\", "音画归零"),
)

ALL_PLAYER_KEY_HINTS: tuple[tuple[str, str], ...] = (
    UNIFIED_PLAYER_KEY_HINTS + PRO_VIDEO_KEY_HINTS
)

UNIFIED_PLAYER_TOOLTIPS: dict[str, str] = {
    "mute": "静音切换 (M)",
    "bookmark": "添加进度书签 (B)",
    "speed_down": "减速播放 (X)",
    "speed_up": "加速播放 (C)",
    "speed_reset": "重置1.0x倍速 (Z)",
    "speed": "X减速 C加速 Z重置1.0x",
    "screenshot": "截图到剪贴板 (S)",
    "aspect": "切换画面比例 (A)",
    "sub_offset": "字幕±0.1s ([/])",
    "sub_offset_coarse": "字幕±0.5s (Shift+[/])",
    "sub_offset_reset": "字幕归零 (\\)",
    "audio_offset": "音画±0.1s (Ctrl+[/])",
    "audio_offset_reset": "音画归零 (Ctrl+\\)",
    "ab_loop": "A-B 区间循环状态",
    "transform": "画面旋转与镜像状态",
    "sleep": "定时休眠状态",
    "skip": "片头片尾跳过状态",
    "keys": "M静音 B书签 X/C调速 Z重置",
    "pro_keys": "S截图 A比例 [/]字幕 Ctrl音画",
}


def format_unified_key_hint(action: str) -> str:
    """Return a concise unified v1.4.0/v1.5.0 shortcut tooltip (<= 20 non-whitespace chars) for ``action``."""
    return UNIFIED_PLAYER_TOOLTIPS.get(str(action or "").strip().lower(), "")


# ---------------------------------------------------------------------------------------- 4-theme tools panel
def player_tools_theme_tokens() -> dict[str, str]:
    """Return dynamic 4-theme surface/ink/badge tokens for player tools (WCAG >= 4.5:1 across all 4 modes)."""
    t = studio_theme.token
    return {
        "theme": studio_theme.name,
        "surface": t("surface"),
        "card": t("card"),
        "card2": t("card2"),
        "text": t("text"),
        "muted": t("muted"),
        "border": t("border"),
        "border_strong": t("border_strong"),
        "hover": t("hover"),
        "pressed": t("pressed"),
        "badge_bg": t("card2"),
        "badge_fg": t("text"),
        "accent": t("accent"),
        "accent_bg": t("accent_bg"),
    }


class PlayerToolsPanel(QFrame):
    """Compact 4-theme status and quick-control strip for A-B loop, bookmarks, skip intro/outro, transform & sleep."""

    skip_timings_changed = Signal(int, int)  # (intro_sec, outro_sec)
    key_hint_selected = Signal(str)          # unified key token ("M" | "B" | "X" | "C" | "Z")

    def __init__(
        self,
        *,
        ab_loop: AbLoop | None = None,
        bookmarks: BookmarkList | None = None,
        frame_transform: FrameTransform | None = None,
        sleep_timer: SleepTimer | None = None,
        intro_outro: IntroOutroMemory | None = None,
        series_key: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("playerToolsPanel")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._ab_loop = ab_loop
        self._bookmarks = bookmarks
        self._frame_transform = frame_transform
        self._sleep_timer = sleep_timer
        self._intro_outro = intro_outro
        self._series_key = IntroOutroMemory.normalize_key(series_key) or "series:default"
        self._local_skip: tuple[int, int] = (0, 0)
        self._syncing_skip_controls = False
        self._shut = False
        self._theme_bound = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(6)

        self.header_lbl = QLabel("播放工具", self)
        self.header_lbl.setObjectName("playerToolsHeader")
        self.header_lbl.setTextFormat(Qt.PlainText)
        self.header_lbl.setToolTip("M静音 B书签 X/C调速 Z重置")
        lay.addWidget(self.header_lbl)

        self.ab_badge = QLabel("A-B 关闭", self)
        self.ab_badge.setObjectName("playerToolsBadge")
        self.ab_badge.setTextFormat(Qt.PlainText)
        self.ab_badge.setFixedHeight(24)
        self.ab_badge.setAlignment(Qt.AlignCenter)
        self.ab_badge.setToolTip("A-B 区间循环状态")
        lay.addWidget(self.ab_badge)

        self.bm_badge = QLabel("书签 0", self)
        self.bm_badge.setObjectName("playerToolsBadge")
        self.bm_badge.setTextFormat(Qt.PlainText)
        self.bm_badge.setFixedHeight(24)
        self.bm_badge.setAlignment(Qt.AlignCenter)
        self.bm_badge.setToolTip("添加进度书签 (B)")
        lay.addWidget(self.bm_badge)

        self.xform_badge = QLabel("画面 0°", self)
        self.xform_badge.setObjectName("playerToolsBadge")
        self.xform_badge.setTextFormat(Qt.PlainText)
        self.xform_badge.setFixedHeight(24)
        self.xform_badge.setAlignment(Qt.AlignCenter)
        self.xform_badge.setToolTip("画面旋转与镜像状态")
        lay.addWidget(self.xform_badge)

        self.sleep_badge = QLabel("休眠 关闭", self)
        self.sleep_badge.setObjectName("playerToolsBadge")
        self.sleep_badge.setTextFormat(Qt.PlainText)
        self.sleep_badge.setFixedHeight(24)
        self.sleep_badge.setAlignment(Qt.AlignCenter)
        self.sleep_badge.setToolTip("定时休眠状态")
        lay.addWidget(self.sleep_badge)

        self.skip_badge = QLabel("跳头尾 关", self)
        self.skip_badge.setObjectName("playerToolsBadge")
        self.skip_badge.setTextFormat(Qt.PlainText)
        self.skip_badge.setFixedHeight(24)
        self.skip_badge.setAlignment(Qt.AlignCenter)
        self.skip_badge.setToolTip("片头片尾跳过状态")
        lay.addWidget(self.skip_badge)

        lay.addStretch(1)

        self.intro_lbl = QLabel("片头", self)
        self.intro_lbl.setObjectName("playerToolsHeader")
        self.intro_lbl.setTextFormat(Qt.PlainText)
        lay.addWidget(self.intro_lbl)

        self.intro_spin = QSpinBox(self)
        self.intro_spin.setObjectName("playerToolsSpin")
        self.intro_spin.setRange(SKIP_MIN_SEC, SKIP_MAX_SEC)
        self.intro_spin.setSingleStep(5)
        self.intro_spin.setSuffix("s")
        self.intro_spin.setFixedHeight(26)
        self.intro_spin.setMinimumWidth(56)
        self.intro_spin.setMaximumWidth(68)
        self.intro_spin.setToolTip("跳过片头秒数（0-180s）")
        self.intro_spin.setAccessibleName("跳过片头秒数")
        self.intro_spin.valueChanged.connect(self._on_skip_spin_changed)
        lay.addWidget(self.intro_spin)

        self.outro_lbl = QLabel("片尾", self)
        self.outro_lbl.setObjectName("playerToolsHeader")
        self.outro_lbl.setTextFormat(Qt.PlainText)
        lay.addWidget(self.outro_lbl)

        self.outro_spin = QSpinBox(self)
        self.outro_spin.setObjectName("playerToolsSpin")
        self.outro_spin.setRange(SKIP_MIN_SEC, SKIP_MAX_SEC)
        self.outro_spin.setSingleStep(5)
        self.outro_spin.setSuffix("s")
        self.outro_spin.setFixedHeight(26)
        self.outro_spin.setMinimumWidth(56)
        self.outro_spin.setMaximumWidth(68)
        self.outro_spin.setToolTip("跳过片尾秒数（0-180s）")
        self.outro_spin.setAccessibleName("跳过片尾秒数")
        self.outro_spin.valueChanged.connect(self._on_skip_spin_changed)
        lay.addWidget(self.outro_spin)

        ico_sz = QSize(14, 14)
        self.rotate_btn = QPushButton("旋转", self)
        self.rotate_btn.setObjectName("playerToolsBtn")
        self.rotate_btn.setIconSize(ico_sz)
        self.rotate_btn.setFixedHeight(26)
        self.rotate_btn.setCursor(Qt.PointingHandCursor)
        self.rotate_btn.setToolTip("旋转画面 90°")
        self.rotate_btn.clicked.connect(self._on_rotate_clicked)
        lay.addWidget(self.rotate_btn)

        self.mirror_btn = QPushButton("镜像", self)
        self.mirror_btn.setObjectName("playerToolsBtn")
        self.mirror_btn.setIconSize(ico_sz)
        self.mirror_btn.setFixedHeight(26)
        self.mirror_btn.setCursor(Qt.PointingHandCursor)
        self.mirror_btn.setToolTip("水平镜像画面")
        self.mirror_btn.clicked.connect(self._on_mirror_clicked)
        lay.addWidget(self.mirror_btn)

        self.clear_ab_btn = QPushButton("清循环", self)
        self.clear_ab_btn.setObjectName("playerToolsBtn")
        self.clear_ab_btn.setFixedHeight(26)
        self.clear_ab_btn.setCursor(Qt.PointingHandCursor)
        self.clear_ab_btn.setToolTip("清除 A-B 循环")
        self.clear_ab_btn.clicked.connect(self._on_clear_ab_clicked)
        lay.addWidget(self.clear_ab_btn)

        self.keys_btn = QPushButton("热键", self)
        self.keys_btn.setObjectName("playerToolsBtn")
        self.keys_btn.setFixedHeight(26)
        self.keys_btn.setCursor(Qt.PointingHandCursor)
        self.keys_btn.setToolTip("M静音 B书签 X/C调速 Z重置")
        self.keys_btn.setAccessibleName("播放快捷键提示")
        self.keys_btn.clicked.connect(self._open_keys_menu)
        lay.addWidget(self.keys_btn)

        self.pro_keys_btn = QPushButton("音画键", self)
        self.pro_keys_btn.setObjectName("playerToolsBtn")
        self.pro_keys_btn.setFixedHeight(26)
        self.pro_keys_btn.setCursor(Qt.PointingHandCursor)
        self.pro_keys_btn.setToolTip("S截图 A比例 [/]字幕 Ctrl音画")
        self.pro_keys_btn.setAccessibleName("音画控制快捷键")
        self.pro_keys_btn.clicked.connect(self._open_pro_keys_menu)
        lay.addWidget(self.pro_keys_btn)

        self._bind_tools()
        self._theme_bound = True
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.refresh_state()

    def _bind_tools(self) -> None:
        if self._ab_loop is not None and _qt_valid(self._ab_loop):
            self._ab_loop.changed.connect(self._on_tool_state_changed)
        if self._bookmarks is not None and _qt_valid(self._bookmarks):
            self._bookmarks.changed.connect(self._on_tool_state_changed)
        if self._frame_transform is not None and _qt_valid(self._frame_transform):
            self._frame_transform.transform_changed.connect(self._on_tool_state_changed)
        if self._sleep_timer is not None and _qt_valid(self._sleep_timer):
            self._sleep_timer.changed.connect(self._on_tool_state_changed)
            self._sleep_timer.tick.connect(self._on_tool_state_changed)
        if self._intro_outro is not None and _qt_valid(self._intro_outro):
            self._intro_outro.changed.connect(self._on_tool_state_changed)

    def _unbind_tools(self) -> None:
        for obj, sig_name in (
            (self._ab_loop, "changed"),
            (self._bookmarks, "changed"),
            (self._frame_transform, "transform_changed"),
            (self._sleep_timer, "changed"),
            (self._sleep_timer, "tick"),
            (self._intro_outro, "changed"),
        ):
            if obj is not None and _qt_valid(obj):
                sig = getattr(obj, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(self._on_tool_state_changed)
                    except (RuntimeError, TypeError):
                        pass

    def set_series_key(self, series_key: object) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._series_key = IntroOutroMemory.normalize_key(series_key) or "series:default"
        self.refresh_state()

    def skip_timings(self) -> tuple[int, int]:
        if self._intro_outro is not None and _qt_valid(self._intro_outro):
            return self._intro_outro.get(self._series_key)
        return self._local_skip

    def set_skip_timings(
        self,
        intro_sec: object,
        outro_sec: object,
        *,
        emit_change: bool = True,
    ) -> tuple[int, int]:
        if self._shut or not _qt_valid(self):
            return (0, 0)
        intro = clamp_skip_seconds(intro_sec)
        outro = clamp_skip_seconds(outro_sec)
        self._local_skip = (intro, outro)
        if self._intro_outro is not None and _qt_valid(self._intro_outro):
            self._intro_outro.set_timings(self._series_key, intro, outro)
        self._syncing_skip_controls = True
        try:
            if _qt_valid(self.intro_spin) and self.intro_spin.value() != intro:
                self.intro_spin.setValue(intro)
            if _qt_valid(self.outro_spin) and self.outro_spin.value() != outro:
                self.outro_spin.setValue(outro)
        finally:
            self._syncing_skip_controls = False
        self.refresh_state()
        if emit_change:
            self.skip_timings_changed.emit(intro, outro)
        return (intro, outro)

    def _on_skip_spin_changed(self, _val: int = 0) -> None:
        if self._shut or self._syncing_skip_controls or not _qt_valid(self):
            return
        intro = clamp_skip_seconds(self.intro_spin.value())
        outro = clamp_skip_seconds(self.outro_spin.value())
        self._local_skip = (intro, outro)
        if self._intro_outro is not None and _qt_valid(self._intro_outro):
            self._intro_outro.set_timings(self._series_key, intro, outro)
        self.refresh_state()
        self.skip_timings_changed.emit(intro, outro)

    def _on_rotate_clicked(self) -> None:
        if not self._shut and self._frame_transform is not None and _qt_valid(self._frame_transform):
            self._frame_transform.rotate()

    def _on_mirror_clicked(self) -> None:
        if not self._shut and self._frame_transform is not None and _qt_valid(self._frame_transform):
            self._frame_transform.toggle_mirror()

    def _on_clear_ab_clicked(self) -> None:
        if not self._shut and self._ab_loop is not None and _qt_valid(self._ab_loop):
            self._ab_loop.clear()

    @staticmethod
    def unified_key_hints(*, include_pro: bool = False) -> tuple[tuple[str, str], ...]:
        """Return unified player shortcut bindings (v1.4.0 core by default, or all v1.5.0 with include_pro=True)."""
        return ALL_PLAYER_KEY_HINTS if include_pro else UNIFIED_PLAYER_KEY_HINTS

    @staticmethod
    def pro_video_key_hints() -> tuple[tuple[str, str], ...]:
        """Return v1.5.0 pro video shortcut bindings (screenshot, aspect, subtitle & audio sync)."""
        return PRO_VIDEO_KEY_HINTS

    @staticmethod
    def all_player_key_hints() -> tuple[tuple[str, str], ...]:
        """Return combined v1.4.0 + v1.5.0 player shortcut bindings."""
        return ALL_PLAYER_KEY_HINTS

    def _open_keys_menu(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QMenu

        from .widgets_dialogs import exec_and_cleanup_menu

        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
        for key, desc in UNIFIED_PLAYER_KEY_HINTS:
            act = menu.addAction(f"{key}  {desc}")
            act.triggered.connect(lambda _c=False, k=key: self.key_hint_selected.emit(k))
        exec_and_cleanup_menu(menu, self.keys_btn.mapToGlobal(QPoint(0, self.keys_btn.height())))

    def _open_pro_keys_menu(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QMenu

        from .widgets_dialogs import exec_and_cleanup_menu

        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
        for key, desc in PRO_VIDEO_KEY_HINTS:
            act = menu.addAction(f"{key}  {desc}")
            act.triggered.connect(lambda _c=False, k=key: self.key_hint_selected.emit(k))
        exec_and_cleanup_menu(menu, self.pro_keys_btn.mapToGlobal(QPoint(0, self.pro_keys_btn.height())))

    def _on_tool_state_changed(self, *_args) -> None:
        self.refresh_state()

    def refresh_state(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        if self._ab_loop is not None and _qt_valid(self._ab_loop):
            st = self._ab_loop.state
            pa, pb = self._ab_loop.points
            if st == "ab":
                self.ab_badge.setText(f"A-B {_fmt_tool_ms(pa or 0)}-{_fmt_tool_ms(pb or 0)}")
            elif st == "a":
                self.ab_badge.setText(f"A 点 {_fmt_tool_ms(pa or 0)}")
            else:
                self.ab_badge.setText("A-B 关闭")
        if self._bookmarks is not None and _qt_valid(self._bookmarks):
            total = sum(len(v) for v in self._bookmarks._marks.values())
            self.bm_badge.setText(f"书签 {total}")
        if self._frame_transform is not None and _qt_valid(self._frame_transform):
            rot = self._frame_transform.rotation
            mir = " · 镜像" if self._frame_transform.mirrored else ""
            self.xform_badge.setText(f"画面 {rot}°{mir}")
        if self._sleep_timer is not None and _qt_valid(self._sleep_timer):
            mode = self._sleep_timer.mode
            if mode == "end":
                self.sleep_badge.setText("休眠 播完停播")
            elif mode == "timer":
                mins = max(1, int(round(self._sleep_timer.remaining() / 60.0)))
                self.sleep_badge.setText(f"休眠 {mins}分")
            else:
                self.sleep_badge.setText("休眠 关闭")
        intro_s, outro_s = self.skip_timings()
        if intro_s > 0 or outro_s > 0:
            self.skip_badge.setText(f"跳过 {intro_s}s/{outro_s}s")
        else:
            self.skip_badge.setText("跳头尾 关")
        self._syncing_skip_controls = True
        try:
            if _qt_valid(self.intro_spin) and self.intro_spin.value() != intro_s:
                self.intro_spin.setValue(intro_s)
            if _qt_valid(self.outro_spin) and self.outro_spin.value() != outro_s:
                self.outro_spin.setValue(outro_s)
        finally:
            self._syncing_skip_controls = False

    def apply_theme(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        toks = player_tools_theme_tokens()
        self.setStyleSheet(
            f"QFrame#playerToolsPanel {{"
            f"  background: {toks['surface']};"
            f"  border: 1px solid {toks['border_strong']};"
            f"  border-radius: 10px;"
            f"}}"
            f"QLabel#playerToolsHeader {{"
            f"  color: {toks['muted']};"
            f"  font-size: 12px;"
            f"  font-weight: 600;"
            f"  background: transparent;"
            f"}}"
            f"QLabel#playerToolsBadge {{"
            f"  background: {toks['badge_bg']};"
            f"  color: {toks['badge_fg']};"
            f"  border: 1px solid {toks['border']};"
            f"  border-radius: 6px;"
            f"  padding: 2px 8px;"
            f"  font-size: 12px;"
            f"  font-weight: 500;"
            f"}}"
            f"QPushButton#playerToolsBtn {{"
            f"  background: {toks['card2']};"
            f"  color: {toks['text']};"
            f"  border: 1px solid {toks['border']};"
            f"  border-radius: 6px;"
            f"  padding: 0 8px;"
            f"  font-size: 12px;"
            f"}}"
            f"QPushButton#playerToolsBtn:hover {{"
            f"  background: {toks['hover']};"
            f"  border-color: {toks['border_strong']};"
            f"}}"
            f"QPushButton#playerToolsBtn:pressed {{"
            f"  background: {toks['pressed']};"
            f"}}"
            f"QSpinBox#playerToolsSpin {{"
            f"  background: {toks['card2']};"
            f"  color: {toks['text']};"
            f"  border: 1px solid {toks['border']};"
            f"  border-radius: 6px;"
            f"  padding: 1px 6px;"
            f"  font-size: 12px;"
            f"}}"
            f"QSpinBox#playerToolsSpin:focus {{"
            f"  border-color: {toks['accent']};"
            f"}}"
        )
        self.rotate_btn.setIcon(studio_theme.icon("rotate_cw", "text", 14))
        self.mirror_btn.setIcon(studio_theme.icon("flip_h", "text", 14))
        self.update()

    def clamp_to_available_screen(
        self,
        *,
        screens=None,
        primary_screen=None,
        rect: QRect | None = None,
        saved_dpr: float | None = None,
    ) -> QRect:
        """Clamp a standalone PlayerToolsPanel cleanly inside available screens across monitor unplug/DPI changes."""
        hint = self.minimumSizeHint()
        floor = QSize(max(240, min(hint.width(), 520)), max(36, min(hint.height(), 120)))
        return clamp_widget_to_available_screens(
            self,
            screens=screens,
            primary_screen=primary_screen,
            rect=rect,
            min_size=floor,
            default_size=QSize(max(floor.width(), self.sizeHint().width()), max(floor.height(), self.sizeHint().height())),
            saved_dpr=saved_dpr,
            apply_geometry=self.isWindow(),
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._unbind_tools()
        if self._theme_bound:
            self._theme_bound = False
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()
        self._ab_loop = None
        self._bookmarks = None
        self._frame_transform = None
        self._sleep_timer = None
        self._intro_outro = None


__all__ = [
    "ALL_PLAYER_KEY_HINTS",
    "AbLoop",
    "BookmarkList",
    "ClickJumpSlider",
    "FrameStepper",
    "FrameTransform",
    "IntroOutroMemory",
    "PRO_VIDEO_KEY_HINTS",
    "PersistResult",
    "PlayerToolsPanel",
    "ResumeMemory",
    "SleepTimer",
    "BOOKMARK_FILE",
    "SETTING_KEY",
    "SKIP_MAX_SEC",
    "SKIP_MIN_SEC",
    "SKIP_TIMING_FILE",
    "SUPPORTED_DPI_SCALES",
    "UNIFIED_PLAYER_KEY_HINTS",
    "UNIFIED_PLAYER_TOOLTIPS",
    "atomic_write_bytes",
    "atomic_write_text",
    "clamp_rect_to_available_screens",
    "clamp_skip_seconds",
    "clamp_widget_to_available_screens",
    "format_unified_key_hint",
    "install_click_jump_behavior",
    "plan_nonconflicting_path",
    "player_tools_theme_tokens",
    "sanitize_storage_key",
    "sanitize_window_geometry_payload",
]
