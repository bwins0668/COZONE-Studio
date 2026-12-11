"""Virtualized 60fps Cinema Poster Wall model, HiDPI pre-scaled cache & custom card painter."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import threading
import time
import weakref

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_metadata import resolve_rating_badge
from ...core.cinema_models import CinemaItem, detect_quality_badge
from .theme import mono_font, studio_theme

try:
    from .motion import paint_console_hover as _motion_paint_console_hover
except Exception:
    _motion_paint_console_hover = None


def _paint_console_hover(
    painter: QPainter,
    rect: QRectF,
    hover_t: float,
    cursor_pos: QPointF | None = None,
    *,
    pressed: bool = False,
    focused: bool = False,
    radius: float = 12.0,
) -> None:
    """Delegate to motion.paint_console_hover when available, else render matching 1.5px specular rim + 6% sheen."""
    fn = _motion_paint_console_hover
    if fn is None:
        try:
            from . import motion as _motion_mod
            fn = getattr(_motion_mod, "paint_console_hover", None)
        except Exception:
            fn = None
    if callable(fn):
        try:
            fn(painter, rect, hover_t, cursor_pos, pressed=pressed, focused=focused, radius=radius)
            return
        except Exception:
            pass

    t = max(0.0, min(1.0, float(hover_t)))
    if t <= 0.01 and not focused:
        return
    painter.save()
    painter.setRenderHints(
        QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
        True,
    )
    path = QPainterPath()
    path.addRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    # 6% alpha cursor-tracking radial spotlight sheen inside card
    if t > 0.01:
        painter.save()
        painter.setClipPath(path)
        cx = cursor_pos.x() if cursor_pos is not None else rect.center().x()
        cy = cursor_pos.y() if cursor_pos is not None else (rect.top() + rect.height() * 0.28)
        rad = max(rect.width(), rect.height()) * 0.72
        rg = QRadialGradient(QPointF(cx, cy), rad)
        rg.setColorAt(0.0, QColor(255, 255, 255, int(round(16 * t))))
        rg.setColorAt(0.55, QColor(244, 244, 246, int(round(10 * t))))
        rg.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(rect, rg)
        painter.restore()

    # 1.0px crisp specular rim using neutral Studio console_rim token
    rim_base = studio_theme.color("console_rim")
    rim_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    rim_top = QColor(rim_base)
    rim_top.setAlpha(int(round(88 * max(t, 0.6 if focused else 0.0))))
    rim_mid = QColor(rim_base)
    rim_mid.setAlpha(int(round(46 * max(t, 0.75 if focused else 0.0))))
    rim_bot = QColor(rim_base)
    rim_bot.setAlpha(int(round(20 * t)))
    rim_grad.setColorAt(0.0, rim_top)
    rim_grad.setColorAt(0.5, rim_mid)
    rim_grad.setColorAt(1.0, rim_bot)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(rim_grad, 1.0))
    painter.drawPath(path)

    if focused:
        focus_col = QColor(rim_base)
        focus_col.setAlpha(225 if studio_theme.is_dark else 210)
        painter.setPen(QPen(focus_col, 2.0))
        painter.drawPath(path)
    painter.restore()

_POSTER_H = 232
_CARD_W = 180
_CARD_H = 294
_POSTER_DRAW_W = _CARD_W - 12
_POSTER_DRAW_H = _POSTER_H
_MAX_POSTER_DISK_BYTES = 150 * 1024 * 1024


def _fmt_relative_time(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    diff = max(0.0, time.time() - float(ts))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{int(diff // 60)} 分钟前"
    if diff < 86400:
        return f"{int(diff // 3600)} 小时前"
    days = int(diff // 86400)
    return "昨天" if days == 1 else f"{days} 天前"


def _scale_crop_qimage(img: QImage, target_w: int, target_h: int) -> QImage:
    """Center-crop and smoothly scale a QImage off the UI thread so paint() is a zero-cost blit."""
    if img.isNull() or target_w <= 0 or target_h <= 0:
        return img
    scaled = img.scaled(target_w, target_h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    sx = max(0, (scaled.width() - target_w) // 2)
    sy = max(0, (scaled.height() - target_h) // 2)
    return scaled.copy(sx, sy, min(target_w, scaled.width()), min(target_h, scaled.height()))


class _PosterCache:
    """Bounded in-memory + worker-safe disk LRU cache with pre-scaled HiDPI pixmaps & 10-min negative failure cache."""

    def __init__(self, disk_dir: Path | None = None, max_items: int = 240):
        self._max = max_items
        self._disk = disk_dir
        self._data: OrderedDict[str, QPixmap] = OrderedDict()
        self._mem = self._data
        self._failed: dict[str, float] = {}
        self._writes_since_prune = 0
        self._disk_lock = threading.Lock()

    def _disk_path(self, url: str) -> Path | None:
        if self._disk is None or not url:
            return None
        h = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
        return self._disk / f"{h}.img"

    def has_disk_dir(self) -> bool:
        return self._disk is not None and self._disk.is_dir()

    def has_mem(self, url: str) -> bool:
        """Pure O(1) in-memory membership check (zero disk I/O)."""
        if not url:
            return True
        return url in self._data

    def is_failed(self, url: str) -> bool:
        ts = self._failed.get(url)
        if ts is None:
            return False
        if time.monotonic() - ts > 600.0:
            self._failed.pop(url, None)
            return False
        return True

    def mark_failed(self, url: str) -> None:
        if url:
            if len(self._failed) > 400:
                self._failed.clear()
            self._failed[url] = time.monotonic()

    def clear_memory(self) -> None:
        self._data.clear()
        self._failed.clear()

    def get(self, url: str, *, dpr: float = 1.0) -> QPixmap | None:
        """Pure O(1) RAM LRU lookup — never performs disk I/O or QImage scaling on the GUI thread."""
        _ = dpr
        if not url:
            return None
        pix = self._data.get(url)
        if pix is not None:
            self._data.move_to_end(url)
            return pix
        return None

    def decode_image_bytes(self, raw_bytes: bytes, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe decode and HiDPI crop-scaling from raw poster bytes."""
        if not raw_bytes:
            return None
        img = QImage.fromData(raw_bytes)
        if img.isNull():
            return None
        hi_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        tw = max(1, int(round(_POSTER_DRAW_W * hi_dpr)))
        th = max(1, int(round(_POSTER_DRAW_H * hi_dpr)))
        return _scale_crop_qimage(img, tw, th)

    def load_disk_image(self, url: str, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe disk cache lookup and HiDPI QImage crop-scaling (safe off GUI thread)."""
        dp = self._disk_path(url)
        if dp is None or not dp.is_file():
            return None
        try:
            raw = dp.read_bytes()
        except OSError:
            return None
        if not raw:
            return None
        return self.decode_image_bytes(raw, dpr=dpr)

    def save_disk_bytes(self, url: str, raw_bytes: bytes) -> None:
        """Worker-safe atomic write of raw poster bytes into the disk cache."""
        if not url or not raw_bytes or self._disk is None:
            return
        dp = self._disk_path(url)
        if dp is None:
            return
        tmp: Path | None = None
        try:
            self._disk.mkdir(parents=True, exist_ok=True)
            if dp.exists():
                return
            tmp = dp.with_name(f"{dp.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(raw_bytes)
            os.replace(tmp, dp)
            tmp = None
            with self._disk_lock:
                self._writes_since_prune += 1
                should_prune = self._writes_since_prune >= 25
                if should_prune:
                    self._writes_since_prune = 0
            if should_prune:
                self._prune_disk()
        except OSError:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def put_image(
        self,
        url: str,
        img: QImage | None,
        *,
        dpr: float = 1.0,
        raw_bytes: bytes | None = None,
    ) -> QPixmap | None:
        """Store a pre-scaled QImage into the in-memory QPixmap LRU cache (GUI thread)."""
        if not url or img is None or img.isNull():
            return None
        hi_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        pix = QPixmap.fromImage(img)
        if pix.isNull():
            return None
        pix.setDevicePixelRatio(hi_dpr)
        self.put(url, pix, raw_bytes=raw_bytes)
        return pix

    def put(self, url: str, pix: QPixmap, raw_bytes: bytes | None = None) -> None:
        if not url or pix.isNull():
            return
        self._failed.pop(url, None)
        self._data[url] = pix
        self._data.move_to_end(url)
        while len(self._data) > self._max:
            self._data.popitem(last=False)
        if raw_bytes and self._disk is not None:
            self.save_disk_bytes(url, raw_bytes)

    def _prune_disk(self) -> None:
        if self._disk is None or not self._disk.is_dir():
            return
        try:
            files = [p for p in self._disk.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
            entries: list[tuple[float, int, Path]] = []
            total = 0
            for p in files:
                st = p.stat()
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, p))
            if total <= _MAX_POSTER_DISK_BYTES:
                return
            entries.sort(key=lambda x: x[0])
            for _mt, sz, p in entries:
                try:
                    p.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    pass
                if total <= int(_MAX_POSTER_DISK_BYTES * 0.8):
                    break
        except OSError:
            pass


class _CinemaGridModel(QAbstractListModel):
    """Virtualized list model backing the Cinema poster wall (supports skeleton, streaming & append)."""

    ITEM_ROLE = Qt.UserRole + 1

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._items: list[CinemaItem] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # noqa: N802
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        it = self._items[index.row()]
        if role == Qt.DisplayRole:
            return it.title
        if role == self.ITEM_ROLE:
            return it
        return None

    def all_items(self) -> list[CinemaItem]:
        return [it for it in self._items if it.key != "__skeleton__"]

    def set_items(self, items: list[CinemaItem]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def set_skeletons(self, count: int = 12) -> None:
        skels = [
            CinemaItem(key="__skeleton__", title="", source_id="__skeleton__", source_name="")
            for _ in range(max(1, count))
        ]
        self.set_items(skels)

    def append_item(self, item: CinemaItem) -> None:
        for row, cur in enumerate(self._items):
            if cur.key == "__skeleton__":
                self._items[row] = item
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx)
                return
        if any(cur.key == item.key for cur in self._items):
            return
        row = len(self._items)
        self.beginInsertRows(QModelIndex(), row, row)
        self._items.append(item)
        self.endInsertRows()

    def append_items(self, items: list[CinemaItem]) -> None:
        if not items:
            return
        existing_keys = {cur.key for cur in self._items if cur.key != "__skeleton__"}
        fresh: list[CinemaItem] = []
        for item in items:
            if item.key == "__skeleton__" or item.key in existing_keys:
                continue
            existing_keys.add(item.key)
            fresh.append(item)
        if not fresh:
            return

        first_replaced = -1
        last_replaced = -1
        it_idx = 0
        for row, cur in enumerate(self._items):
            if it_idx >= len(fresh):
                break
            if cur.key == "__skeleton__":
                self._items[row] = fresh[it_idx]
                if first_replaced < 0:
                    first_replaced = row
                last_replaced = row
                it_idx += 1
        if first_replaced >= 0:
            self.dataChanged.emit(self.index(first_replaced, 0), self.index(last_replaced, 0))

        tail = fresh[it_idx:]
        if tail:
            start = len(self._items)
            self.beginInsertRows(QModelIndex(), start, start + len(tail) - 1)
            self._items.extend(tail)
            self.endInsertRows()

    def item_at(self, row: int) -> CinemaItem | None:
        if 0 <= row < len(self._items):
            it = self._items[row]
            return None if it.key == "__skeleton__" else it
        return None

    def notify_url_loaded(self, url: str) -> None:
        if url:
            self.notify_urls_loaded({url})

    def notify_urls_loaded(self, urls: set[str] | list[str]) -> list[QModelIndex]:
        url_set = urls if isinstance(urls, set) else set(urls)
        if not url_set:
            return []
        matched: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if it.poster_url in url_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [Qt.DecorationRole])
                matched.append(idx)
        return matched

    def notify_item_keys_changed(self, keys: set[str] | list[str]) -> list[QModelIndex]:
        key_set = keys if isinstance(keys, set) else set(keys)
        if not key_set:
            return []
        matched: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if it.key in key_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx)
                matched.append(idx)
        return matched


class _CinemaPosterDelegate(QStyledItemDelegate):
    """60fps zero-scale custom painter for Cinema poster cards + Douban rating badges & Console Hover."""

    def __init__(
        self,
        cache: _PosterCache,
        request_poster_fn,
        watchlist_keys_fn,
        parent: QWidget | None = None,
        *,
        rating_lookup_fn=None,
    ):
        super().__init__(parent)
        self._cache = cache
        self._request_poster = request_poster_fn
        self._watchlist_keys = watchlist_keys_fn
        self._rating_lookup = rating_lookup_fn
        self._hover_pos: QPointF | None = None
        self._forced_hover_row: int = -1

    def set_hover_pos(self, pos: QPointF | None) -> None:
        self._hover_pos = pos

    def set_forced_hover_row(self, row: int) -> None:
        self._forced_hover_row = int(row)

    def _resolve_rating(self, it: CinemaItem) -> str:
        direct = str(getattr(it, "rating", "") or "").strip()
        if direct:
            return direct
        if callable(self._rating_lookup):
            try:
                got = str(self._rating_lookup(it) or "").strip()
                if got:
                    return got
            except Exception:
                pass
        return resolve_rating_badge(it.title, remarks=it.remarks)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(_CARD_W, _CARD_H)

    @staticmethod
    def _paint_dark_specular_top_rim(
        painter: QPainter,
        rf: QRectF,
        *,
        radius: float = 12.0,
        alpha: int = 44,
    ) -> None:
        """Render a crisp 1px neutral specular top rim matching StudioCard on dark surfaces."""
        if not studio_theme.is_dark or rf.width() <= radius * 2.0 + 4.0:
            return
        spec = studio_theme.color("console_rim")
        c_zero = QColor(spec)
        c_zero.setAlpha(0)
        c_hi = QColor(spec)
        c_hi.setAlpha(max(0, min(255, int(alpha))))
        x0 = rf.left() + radius
        x1 = rf.right() - radius
        y = rf.top()
        top_g = QLinearGradient(x0, y, x1, y)
        top_g.setColorAt(0.0, c_zero)
        top_g.setColorAt(0.22, c_hi)
        top_g.setColorAt(0.78, c_hi)
        top_g.setColorAt(1.0, c_zero)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(top_g, 1.0))
        painter.drawLine(QPointF(x0, y), QPointF(x1, y))

    def _paint_skeleton(self, painter: QPainter, r: QRect) -> None:
        poster_rect = QRectF(r.left(), r.top(), r.width(), _POSTER_H)
        p_path = QPainterPath()
        p_path.addRoundedRect(poster_rect.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        painter.fillPath(p_path, studio_theme.color("card2"))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(studio_theme.color("border"), 1.0))
        painter.drawPath(p_path)

        bar_col = studio_theme.color("surface")
        bar1 = QPainterPath()
        bar1.addRoundedRect(QRectF(r.left() + 2, poster_rect.bottom() + 9, r.width() * 0.74, 12), 4.0, 4.0)
        painter.fillPath(bar1, bar_col)
        bar2 = QPainterPath()
        bar2.addRoundedRect(QRectF(r.left() + 2, poster_rect.bottom() + 27, r.width() * 0.48, 10), 4.0, 4.0)
        painter.fillPath(bar2, bar_col)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
        it: CinemaItem | None = index.data(_CinemaGridModel.ITEM_ROLE)
        if it is None:
            return
        painter.save()
        painter.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )
        r = option.rect.adjusted(6, 6, -6, -6)
        if it.key == "__skeleton__":
            self._paint_skeleton(painter, r)
            painter.restore()
            return

        hovered = bool(option.state & QStyle.State_MouseOver) or (index.row() == self._forced_hover_row)
        selected = bool(option.state & QStyle.State_Selected)
        has_focus = bool(option.state & QStyle.State_HasFocus)
        if hovered or has_focus:
            r = r.translated(0, -2)

        poster_rect = QRect(r.left(), r.top(), r.width(), _POSTER_H)
        poster_rf = QRectF(poster_rect)
        p_path = QPainterPath()
        p_path.addRoundedRect(poster_rf, 10.0, 10.0)
        painter.save()
        painter.setClipPath(p_path)

        dpr = float(painter.device().devicePixelRatioF()) if hasattr(painter.device(), "devicePixelRatioF") else 1.0
        pix = self._cache.get(it.poster_url, dpr=dpr) if it.poster_url else None
        if pix is not None and not pix.isNull():
            painter.drawPixmap(poster_rf, pix, QRectF(pix.rect()))
        else:
            grad = QLinearGradient(poster_rf.topLeft(), poster_rf.bottomRight())
            grad.setColorAt(0.0, studio_theme.color("card2"))
            grad.setColorAt(1.0, studio_theme.color("surface"))
            painter.fillRect(poster_rf, grad)
            painter.setPen(studio_theme.color("muted"))
            f_ph = QFont(painter.font())
            f_ph.setPointSizeF(9.5)
            f_ph.setBold(True)
            painter.setFont(f_ph)
            painter.drawText(
                poster_rf.adjusted(10.0, 12.0, -10.0, -12.0),
                Qt.AlignCenter | Qt.TextWordWrap,
                it.title[:28],
            )
            if it.poster_url:
                self._request_poster(it.poster_url)

        scrim_h = 48
        scrim_rect = QRect(poster_rect.left(), poster_rect.bottom() - scrim_h + 1, poster_rect.width(), scrim_h)
        scrim = QLinearGradient(scrim_rect.topLeft(), scrim_rect.bottomLeft())
        scrim.setColorAt(0.0, QColor(0, 0, 0, 0))
        scrim.setColorAt(1.0, QColor(6, 6, 8, 208))
        painter.fillRect(scrim_rect, scrim)

        if hovered:
            painter.fillRect(poster_rect, QColor(6, 6, 8, 72))
            cx = float(poster_rect.center().x())
            cy = float(poster_rect.center().y())
            rad = 21.0
            painter.setPen(QPen(QColor(255, 255, 255, 165), 1.5))
            painter.setBrush(QColor(10, 10, 14, 196))
            painter.drawEllipse(QPointF(cx, cy), rad, rad)
            tri = QPolygonF([
                QPointF(cx - 5.0, cy - 8.0),
                QPointF(cx - 5.0, cy + 8.0),
                QPointF(cx + 8.8, cy),
            ])
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#ffffff"))
            painter.drawPolygon(tri)

        rating_val = self._resolve_rating(it)
        in_watchlist = it.key in self._watchlist_keys()
        if it.playable:
            ep_cnt = len(it.routes[0].episodes)
            q_lbl = it.routes[0].quality or ""
            if ep_cnt > 1:
                badge_txt = f"{q_lbl} · {ep_cnt}集" if q_lbl else f"可播 · {ep_cnt}集"
            else:
                badge_txt = f"{q_lbl} · {len(it.routes)}线" if q_lbl else f"可播 · {len(it.routes)}线"
        else:
            badge_txt = (it.category or it.remarks or "影视")[:10]

        # Subtle dark scrim corner badges (no bright 1px pill outlines)
        f_small = QFont(painter.font())
        f_small.setPointSizeF(7.8)
        f_small.setBold(True)
        painter.setFont(f_small)
        fm_small = painter.fontMetrics()
        pill_pad_x = 7
        pill_h = max(20, fm_small.height() + 4)

        rw = 0
        rating_txt = ""
        if rating_val:
            rating_txt = f"★ {rating_val}"
            rating_tw = max(fm_small.horizontalAdvance(rating_txt), fm_small.boundingRect(rating_txt).width())
            rw = max(46, rating_tw + pill_pad_x * 2)

        right_reserve = (rw + 18) if rating_val else (38 if in_watchlist else 14)
        max_left_bw = max(36, poster_rect.width() - right_reserve)
        badge_tw = max(fm_small.horizontalAdvance(badge_txt), fm_small.boundingRect(badge_txt).width())
        bw = max(36, min(max_left_bw, badge_tw + pill_pad_x * 2))
        br = QRect(poster_rect.left() + 7, poster_rect.top() + 7, bw, pill_h)
        br_f = QRectF(br)
        bp = QPainterPath()
        bp.addRoundedRect(br_f, 5.0, 5.0)
        painter.fillPath(bp, QColor(10, 10, 14, 178))
        painter.setPen(QColor("#f5f5f7"))
        avail_badge_w = max(8, bw - pill_pad_x * 2)
        shown_badge = (
            badge_txt
            if badge_tw <= avail_badge_w
            else fm_small.elidedText(badge_txt, Qt.ElideRight, avail_badge_w)
        )
        painter.drawText(br_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_badge)

        if rating_val:
            rr = QRect(poster_rect.left() + poster_rect.width() - rw - 7, poster_rect.top() + 7, rw, pill_h)
            rr_f = QRectF(rr)
            rp = QPainterPath()
            rp.addRoundedRect(rr_f, 5.0, 5.0)
            try:
                is_high_score = float(rating_val) >= 8.0
            except ValueError:
                is_high_score = False
            painter.fillPath(rp, QColor(10, 10, 14, 186))
            painter.setPen(QColor("#E7D8B9") if is_high_score else QColor("#F4F4F6"))
            painter.drawText(rr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, rating_txt)

        if in_watchlist:
            star_top = poster_rect.top() + (7 + pill_h + 5 if rating_val else 7)
            sr = QRect(poster_rect.left() + poster_rect.width() - 27, star_top, 20, 20)
            sr_f = QRectF(sr)
            sp = QPainterPath()
            sp.addRoundedRect(sr_f, 5.0, 5.0)
            painter.fillPath(sp, QColor(245, 245, 247, 232))
            painter.setPen(QColor("#09090b"))
            painter.drawText(sr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, "★")

        tag_txt = " · ".join(b for b in (it.year, it.category) if b)[:14]
        if tag_txt:
            painter.setPen(QColor("#e4e4e7"))
            painter.drawText(
                poster_rf.adjusted(8.0, 0.0, -8.0, -6.0),
                Qt.AlignRight | Qt.AlignBottom | Qt.TextSingleLine,
                tag_txt,
            )
        painter.restore()

        # Subtle 1px hairline seals rounded poster corners cleanly across 100%-200% DPI
        poster_rim_path = QPainterPath()
        poster_rim_path.addRoundedRect(poster_rf.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        poster_rim = QColor(studio_theme.color("console_rim" if studio_theme.is_dark else "border"))
        poster_rim.setAlpha(30 if studio_theme.is_dark else 110)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(poster_rim, 1.0))
        painter.drawPath(poster_rim_path)

        # Hover / focus highlight hugs the full-bleed poster artwork directly
        if hovered or selected or has_focus:
            cpos = (
                self._hover_pos
                if (hovered and self._hover_pos is not None and poster_rf.contains(self._hover_pos))
                else None
            )
            _paint_console_hover(
                painter,
                poster_rf,
                1.0 if hovered else 0.72,
                cpos,
                pressed=False,
                focused=(selected or has_focus),
                radius=10.0,
            )

        title_rect = QRectF(r.left() + 2, poster_rect.bottom() + 8, r.width() - 4, 20)
        f_title = QFont(painter.font())
        f_title.setPointSizeF(9.5)
        f_title.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f_title)
        painter.setPen(studio_theme.color("text"))
        elided_title = painter.fontMetrics().elidedText(it.title, Qt.ElideRight, int(title_rect.width()))
        painter.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_title)

        sub_bits = [b for b in (it.remarks, it.area) if b]
        sub_txt = " · ".join(sub_bits) or it.source_name
        sub_rect = QRectF(r.left() + 2, title_rect.bottom() + 2, r.width() - 4, 18)
        f_sub = QFont(painter.font())
        f_sub.setPointSizeF(8.2)
        f_sub.setBold(False)
        painter.setFont(f_sub)
        painter.setPen(studio_theme.color("muted"))
        elided_sub = painter.fontMetrics().elidedText(sub_txt, Qt.ElideRight, int(sub_rect.width()))
        painter.drawText(sub_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_sub)
        painter.restore()


class _CinemaHeroBanner(QFrame):
    """Design #02 Panoramic Cinematic Hero Stage — monochrome theater banner with Glacier-Cyan motion accents."""

    play_requested = Signal(object)       # CinemaItem
    watchlist_requested = Signal(object)  # CinemaItem

    def __init__(self, cache: _PosterCache, request_poster_fn, watchlist_keys_fn, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("cozoneHeroBanner")
        self.setFixedHeight(232)
        self._cache = cache
        self._request_poster = request_poster_fn
        self._watchlist_keys = watchlist_keys_fn
        self._items: list[CinemaItem] = []
        self._idx = 0
        self._scaled_backdrop_cache: OrderedDict[tuple[tuple[int, int], float, int], QPixmap] = OrderedDict()

        root = QHBoxLayout(self)
        root.setContentsMargins(28, 22, 24, 20)
        root.setSpacing(12)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(8)
        left.addStretch(1)

        self.eyebrow_lbl = QLabel(self)
        self.eyebrow_lbl.hide()
        self.eyebrow_lbl.setFont(mono_font(8.4, bold=True))
        self.eyebrow_lbl.setTextFormat(Qt.PlainText)
        left.addWidget(self.eyebrow_lbl)

        self.title_lbl = QLabel("影院", self)
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setPointSize(22)
        tf.setWeight(QFont.Bold)
        self.title_lbl.setFont(tf)
        left.addWidget(self.title_lbl)

        self.desc_lbl = QLabel("正在加载", self)
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setMaximumWidth(560)
        self.desc_lbl.setTextFormat(Qt.PlainText)
        left.addWidget(self.desc_lbl)

        left.addSpacing(6)
        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 0, 0, 0)
        cta_row.setSpacing(12)

        self.play_btn = QPushButton("播放", self)
        self.play_btn.setFixedHeight(38)
        self.play_btn.setMinimumWidth(134)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.clicked.connect(self._on_play)
        cta_row.addWidget(self.play_btn)

        self.wl_btn = QPushButton("加入追剧", self)
        self.wl_btn.setFixedHeight(38)
        self.wl_btn.setMinimumWidth(118)
        self.wl_btn.setCursor(Qt.PointingHandCursor)
        self.wl_btn.clicked.connect(self._on_wl)
        cta_row.addWidget(self.wl_btn)
        cta_row.addStretch(1)
        left.addLayout(cta_row)
        left.addSpacing(4)
        root.addLayout(left, 1)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.addStretch(1)
        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        self._prev_btn = QPushButton("‹", self)
        self._prev_btn.setFixedSize(30, 30)
        self._prev_btn.setCursor(Qt.PointingHandCursor)
        self._prev_btn.setToolTip("上一部影片")
        self._prev_btn.clicked.connect(lambda: self.step(-1))
        self._next_btn = QPushButton("›", self)
        self._next_btn.setFixedSize(30, 30)
        self._next_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn.setToolTip("下一部影片")
        self._next_btn.clicked.connect(lambda: self.step(1))
        nav_row.addWidget(self._prev_btn)
        nav_row.addWidget(self._next_btn)
        right.addLayout(nav_row)
        root.addLayout(right)

        self._shut = False
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(12_000)
        self._auto_timer.timeout.connect(self._auto_advance)

        self._bind_theme_changed()
        self._apply_styles()

    def _bind_theme_changed(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(*_args) -> None:
            w = ref()
            if w is None or getattr(w, "_shut", False):
                _unbind()
                return
            try:
                from shiboken6 import isValid

                if not isValid(w):
                    _unbind()
                    return
            except (ImportError, TypeError):
                pass
            try:
                w._apply_styles()
            except RuntimeError:
                _unbind()

        self._unbind_theme = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _apply_styles(self, *_args) -> None:
        if self._shut:
            return
        try:
            acc = studio_theme.token("accent") if studio_theme.is_dark else "#f4f4f6"
            self.eyebrow_lbl.setStyleSheet(f"color: {acc}; background: transparent; letter-spacing: 0.6px;")
            self.title_lbl.setStyleSheet("color: #ffffff; background: transparent;")
            self.desc_lbl.setStyleSheet("color: #d4d4d8; background: transparent; font-size: 12.5px;")
            self.play_btn.setStyleSheet(
                f"QPushButton {{ background: #ffffff; color: #09090b; border: 1px solid #ffffff; "
                f"border-radius: 19px; padding: 0 22px; font-weight: 700; font-size: 13px; }} "
                f"QPushButton:hover {{ background: #e4e4e7; border-color: {acc}; }} "
                f"QPushButton:pressed {{ background: #d4d4d8; }}"
            )
            self.wl_btn.setStyleSheet(
                f"QPushButton {{ background: rgba(16, 16, 20, 185); color: #f5f5f7; "
                f"border: 1px solid rgba(255, 255, 255, 0.24); border-radius: 19px; padding: 0 18px; "
                f"font-weight: 600; font-size: 12.5px; }} "
                f"QPushButton:hover {{ background: rgba(255, 255, 255, 0.14); border-color: {acc}; }}"
            )
            nav_qss = (
                f"QPushButton {{ background: rgba(12, 12, 16, 195); color: #e4e4e7; "
                f"border: 1px solid rgba(255, 255, 255, 0.20); border-radius: 15px; padding: 0px; font-size: 15px; }} "
                f"QPushButton:hover {{ border-color: {acc}; color: #ffffff; }}"
            )
            self._prev_btn.setStyleSheet(nav_qss)
            self._next_btn.setStyleSheet(nav_qss)
            self.update()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def current_item(self) -> CinemaItem | None:
        if 0 <= self._idx < len(self._items):
            return self._items[self._idx]
        return None

    def set_items(self, items: list[CinemaItem]) -> None:
        picks = [it for it in items if it.key != "__skeleton__" and it.title][:5]
        if not picks:
            return
        cur = self.current_item()
        self._items = picks
        if cur is not None:
            for i, it in enumerate(picks):
                if it.key == cur.key:
                    self._idx = i
                    break
            else:
                self._idx = 0
        else:
            self._idx = 0
        self._sync_ui()

    def maybe_adopt_stream_item(self, item: CinemaItem) -> None:
        if item.key == "__skeleton__" or not item.title:
            return
        if any(x.key == item.key for x in self._items):
            return
        if len(self._items) < 5:
            self._items.append(item)
            if len(self._items) == 1:
                self._idx = 0
                self._sync_ui()
            else:
                self._prev_btn.setVisible(len(self._items) > 1)
                self._next_btn.setVisible(len(self._items) > 1)
                self.update()

    def step(self, delta: int) -> None:
        if len(self._items) <= 1:
            return
        self._idx = (self._idx + int(delta)) % len(self._items)
        self._sync_ui()

    def _auto_advance(self) -> None:
        if self.isVisible() and len(self._items) > 1 and not self.underMouse():
            self.step(1)

    def shutdown(self) -> None:
        self._shut = True
        self._scaled_backdrop_cache.clear()
        try:
            self._auto_timer.stop()
        except Exception:
            pass
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._shut and not self._auto_timer.isActive():
            self._auto_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        try:
            self._auto_timer.stop()
        except Exception:
            pass
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        try:
            self._auto_timer.stop()
        except Exception:
            pass
        super().closeEvent(event)

    def refresh_watchlist(self) -> None:
        it = self.current_item()
        in_wl = bool(it is not None and it.key in self._watchlist_keys())
        self.wl_btn.setText("已在追剧" if in_wl else "加入追剧")

    def notify_poster_loaded(self, url: str) -> None:
        it = self.current_item()
        if it is not None and it.poster_url == url:
            self.update()

    def _sync_ui(self) -> None:
        it = self.current_item()
        has_multi = len(self._items) > 1
        self._prev_btn.setVisible(has_multi)
        self._next_btn.setVisible(has_multi)
        if it is None:
            self.play_btn.setEnabled(False)
            self.wl_btn.setEnabled(False)
            self.update()
            return
        self.play_btn.setEnabled(True)
        self.wl_btn.setEnabled(True)
        q_lbl = ""
        if it.playable and it.routes:
            q_lbl = it.routes[0].quality or detect_quality_badge(it.remarks)[1] or "1080P"
        bits = []
        hero_rating = resolve_rating_badge(it.title, remarks=it.remarks)
        if hero_rating:
            bits.append(f"★ {hero_rating}")
        if it.year:
            bits.append(it.year)
        if q_lbl:
            bits.append(q_lbl)
        if it.playable:
            bits.append(f"{len(it.routes)} 条线路")
        self.eyebrow_lbl.setText("  ·  ".join(bits))
        self.eyebrow_lbl.setVisible(bool(bits))
        self.title_lbl.setText(it.title if len(it.title) <= 26 else (it.title[:25] + "…"))

        summary_bits = [b for b in (it.category, it.area, it.remarks) if b]
        if it.playable and it.routes:
            episode_count = len(it.routes[0].episodes)
            summary_bits.append(f"共 {episode_count} 集" if episode_count > 1 else "正片直连")
        desc = (it.summary or "").strip()
        if desc:
            self.desc_lbl.setText(desc[:96] + ("…" if len(desc) > 96 else ""))
        else:
            self.desc_lbl.setText(" · ".join(summary_bits))
        self.desc_lbl.setVisible(bool(self.desc_lbl.text()))
        self.refresh_watchlist()
        if it.poster_url:
            self._request_poster(it.poster_url)
        self.update()

    def _on_play(self) -> None:
        it = self.current_item()
        if it is not None:
            self.play_requested.emit(it)

    def _on_wl(self) -> None:
        it = self.current_item()
        if it is not None:
            self.watchlist_requested.emit(it)
            self.refresh_watchlist()

    def _get_scaled_backdrop(self, pix: QPixmap, target_pw: int, target_ph: int, hi_dpr: float) -> QPixmap:
        key = ((target_pw, target_ph), round(hi_dpr, 2), int(pix.cacheKey()))
        cached = self._scaled_backdrop_cache.get(key)
        if cached is not None and not cached.isNull():
            self._scaled_backdrop_cache.move_to_end(key)
            return cached
        scaled = pix.scaled(target_pw, target_ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        src_w = min(target_pw, scaled.width())
        src_h = min(target_ph, scaled.height())
        sx = max(0, int(round((scaled.width() - src_w) * 0.5)))
        sy = max(0, int(round((scaled.height() - src_h) * 0.25)))
        cropped = scaled.copy(sx, sy, max(1, src_w), max(1, src_h))
        cropped.setDevicePixelRatio(hi_dpr)
        self._scaled_backdrop_cache[key] = cropped
        self._scaled_backdrop_cache.move_to_end(key)
        while len(self._scaled_backdrop_cache) > 12:
            self._scaled_backdrop_cache.popitem(last=False)
        return cropped

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rf, 16.0, 16.0)
        p.setClipPath(clip)

        # Pure obsidian cinema canvas
        p.fillRect(rf, QColor("#08080b"))

        # Right-side atmospheric widescreen poster backdrop or noir eclipse art
        it = self.current_item()
        dpr = float(self.devicePixelRatioF() or 1.0)
        pix = self._cache.get(it.poster_url, dpr=dpr) if (it is not None and it.poster_url) else None
        if pix is not None and not pix.isNull():
            # Draw full-bleed HiDPI-scaled poster across the right 62% of the Hero (cached per size/dpr/key)
            art_w = max(360.0, rf.width() * 0.62)
            art_r = QRectF(rf.right() - art_w, rf.top(), art_w, rf.height())
            hi_dpr = max(1.0, min(2.0, dpr))
            target_pw = max(1, int(round(art_w * hi_dpr)))
            target_ph = max(1, int(round(rf.height() * hi_dpr)))
            cropped = self._get_scaled_backdrop(pix, target_pw, target_ph, hi_dpr)
            p.save()
            p.setOpacity(0.52)
            p.drawPixmap(art_r, cropped, QRectF(cropped.rect()))
            p.restore()
        else:
            # Signature monochrome celestial spotlight backdrop
            cx = rf.right() - rf.width() * 0.24
            cy = rf.top() + rf.height() * 0.36
            rad = min(rf.height() * 0.68, 170.0)
            rg = QRadialGradient(QPointF(cx, cy), rad * 1.45)
            rg.setColorAt(0.0, QColor(255, 255, 255, 115))
            rg.setColorAt(0.55, QColor(255, 255, 255, 28))
            rg.setColorAt(1.0, QColor(8, 8, 11, 0))
            p.fillRect(rf, rg)

        # Seamless horizontal & bottom cinema vignette blending backdrop into left editorial text
        hg = QLinearGradient(rf.left(), 0.0, rf.right(), 0.0)
        hg.setColorAt(0.0, QColor(8, 8, 11, 252))
        hg.setColorAt(0.42, QColor(8, 8, 11, 232))
        hg.setColorAt(0.72, QColor(8, 8, 11, 115))
        hg.setColorAt(1.0, QColor(8, 8, 11, 165))
        p.fillRect(rf, hg)

        vg = QLinearGradient(0.0, rf.top(), 0.0, rf.bottom())
        vg.setColorAt(0.0, QColor(8, 8, 11, 70))
        vg.setColorAt(0.65, QColor(8, 8, 11, 10))
        vg.setColorAt(1.0, QColor(6, 6, 8, 225))
        p.fillRect(rf, vg)

        # Subtle slide dots in bottom-right beside ‹ › buttons (always on dark obsidian hero canvas)
        acc = QColor(studio_theme.token("accent") if studio_theme.is_dark else "#f4f4f6")
        n = len(self._items)
        if n > 1:
            dot_x = rf.right() - 104.0 - n * 16.0
            dot_y = rf.bottom() - 36.0
            p.setPen(Qt.NoPen)
            for i in range(n):
                active = i == self._idx
                dw = 18.0 if active else 6.0
                p.setBrush(acc if active else QColor(255, 255, 255, 65))
                p.drawRoundedRect(QRectF(dot_x, dot_y, dw, 5.0), 2.5, 2.5)
                dot_x += dw + 6.0

        # Hairline outer rim + dark specular top rim using neutral Studio tokens
        p.setClipping(False)
        outer_rim = QColor(studio_theme.color("border_strong" if studio_theme.is_dark else "border"))
        outer_rim.setAlpha(185 if studio_theme.is_dark else 210)
        p.setPen(QPen(outer_rim, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(clip)
        if studio_theme.is_dark:
            _CinemaPosterDelegate._paint_dark_specular_top_rim(p, rf, radius=16.0, alpha=48)
        p.end()


class _AutoHeightPosterListView(QListView):
    """Poster grid QListView that auto-expands to full content height and bubbles wheel events to outer QScrollArea."""

    height_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._last_height = 0
        self._last_hover_index = QPersistentModelIndex()

    def wheelEvent(self, event) -> None:  # noqa: N802
        # Never trap mouse wheel inside the grid; let the full-page QScrollArea scroll smoothly!
        event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        super().mouseMoveEvent(event)
        dlg = self.itemDelegate()
        if hasattr(dlg, "set_hover_pos"):
            pos = event.position()
            dlg.set_hover_pos(pos)
            idx = self.indexAt(pos.toPoint())
            vp = self.viewport()
            if self._last_hover_index.isValid():
                prev_idx = QModelIndex(self._last_hover_index)
                if prev_idx != idx:
                    prev_rect = self.visualRect(prev_idx)
                    if prev_rect.isValid():
                        vp.update(prev_rect.adjusted(-4, -4, 4, 4))
            if idx.isValid():
                cur_rect = self.visualRect(idx)
                if cur_rect.isValid():
                    vp.update(cur_rect.adjusted(-4, -4, 4, 4))
            self._last_hover_index = QPersistentModelIndex(idx) if idx.isValid() else QPersistentModelIndex()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        dlg = self.itemDelegate()
        if hasattr(dlg, "set_hover_pos"):
            dlg.set_hover_pos(None)
            if self._last_hover_index.isValid():
                prev_rect = self.visualRect(QModelIndex(self._last_hover_index))
                self._last_hover_index = QPersistentModelIndex()
                if prev_rect.isValid():
                    self.viewport().update(prev_rect.adjusted(-4, -4, 4, 4))
                    return
            self.viewport().update()

    def sync_height(self) -> int:
        m = self.model()
        cnt = m.rowCount() if m is not None else 0
        gs = self.gridSize()
        cell_w = max(120, gs.width() if gs.isValid() and gs.width() > 0 else (_CARD_W + 6))
        cell_h = max(160, gs.height() if gs.isValid() and gs.height() > 0 else (_CARD_H + 6))
        avail_w = max(cell_w, self.viewport().width() or self.width() or (cell_w * 5))
        cols = max(1, avail_w // cell_w)
        rows = max(1, (cnt + cols - 1) // cols) if cnt > 0 else 1
        needed = max(320, rows * cell_h + 16)
        if needed != self._last_height:
            self._last_height = needed
            self.setFixedHeight(needed)
            self.updateGeometry()
            self.height_changed.emit(needed)
        return needed

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.sync_height()
