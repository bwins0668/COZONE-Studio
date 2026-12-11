"""Virtualized live channel list."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
import time

from PySide6.QtCore import QAbstractListModel, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QLabel, QListView, QStyle, QStyledItemDelegate, QWidget

from .theme import mono_font, studio_theme

try:
    from .motion import paint_console_hover as _paint_console_hover
except Exception:  # pragma: no cover - optional when motion.py lacks console hover
    _paint_console_hover = None

ROLE_CHANNEL = Qt.UserRole + 1
ROLE_STATUS_TEXT = Qt.UserRole + 2
ROLE_STATUS_KEY = Qt.UserRole + 3
ROLE_FAVORITE = Qt.UserRole + 4
ROLE_RESOLUTION = Qt.UserRole + 5
ROLE_TOOLTIP = Qt.UserRole + 6
ROLE_ACTIVE = Qt.UserRole + 7


@dataclass(frozen=True)
class VirtualChannelRow:
    channel: object
    status_key: str
    status_label: str
    resolution: str
    is_favorite: bool
    is_active: bool
    tooltip: str
    epg_now: str = ""
    epg_progress: float = -1.0
    logo_bytes: bytes | None = None
    requires_proxy: bool = False
    line_count: int = 1
    category_label: str = ""

    @property
    def display_text(self) -> str:
        return f"[{self.status_label}] {self.channel.name} · {self.channel.country}"


class _VirtualItemProxy:
    """Lightweight QListWidgetItem-compatible adapter for VirtualChannelListView."""

    def __init__(self, row_index: int, row: VirtualChannelRow) -> None:
        self._row_index = row_index
        self._row = row

    def data(self, role: int = Qt.UserRole):
        if role == Qt.UserRole:
            return self._row.channel.key
        if role == Qt.DisplayRole:
            return self._row.display_text
        if role == Qt.ToolTipRole:
            return self._row.tooltip
        return None


def _row_visual_equal(a: VirtualChannelRow, b: VirtualChannelRow) -> bool:
    """Compare painted row fields without triggering lazy tooltip evaluation."""
    return (
        getattr(a.channel, "key", None) == getattr(b.channel, "key", None)
        and a.status_key == b.status_key
        and a.status_label == b.status_label
        and a.resolution == b.resolution
        and a.is_favorite == b.is_favorite
        and a.is_active == b.is_active
        and a.epg_now == b.epg_now
        and a.epg_progress == b.epg_progress
        and a.logo_bytes == b.logo_bytes
        and a.requires_proxy == b.requires_proxy
        and a.line_count == b.line_count
        and a.category_label == b.category_label
    )


class LiveChannelListModel(QAbstractListModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._rows: list[VirtualChannelRow] = []

    def set_rows(self, rows: list[VirtualChannelRow]) -> bool:
        """Replace model rows. Returns True if a structural model reset occurred, False if updated in place."""
        new_rows = list(rows)
        old_rows = self._rows
        if len(new_rows) == len(old_rows):
            same_order = all(
                getattr(o.channel, "key", None) == getattr(n.channel, "key", None)
                for o, n in zip(old_rows, new_rows)
            )
            if same_order:
                first_changed = -1
                last_changed = -1
                for idx, (o, n) in enumerate(zip(old_rows, new_rows)):
                    if not _row_visual_equal(o, n):
                        if first_changed < 0:
                            first_changed = idx
                        last_changed = idx
                self._rows = new_rows
                if first_changed >= 0:
                    self.dataChanged.emit(self.index(first_changed, 0), self.index(last_changed, 0))
                return False
        self.beginResetModel()
        self._rows = new_rows
        self.endResetModel()
        return True

    def row_at(self, idx: int) -> VirtualChannelRow | None:
        if 0 <= idx < len(self._rows):
            return self._rows[idx]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = self._rows[index.row()]
        if role == Qt.DisplayRole:
            return row.display_text
        if role == Qt.UserRole:
            return row.channel.key
        if role == Qt.ToolTipRole or role == ROLE_TOOLTIP:
            return row.tooltip
        if role == ROLE_CHANNEL:
            return row.channel
        if role == ROLE_STATUS_TEXT:
            return row.status_label
        if role == ROLE_STATUS_KEY:
            return row.status_key
        if role == ROLE_FAVORITE:
            return row.is_favorite
        if role == ROLE_RESOLUTION:
            return row.resolution
        if role == ROLE_ACTIVE:
            return row.is_active
        return None


class LiveChannelDelegate(QStyledItemDelegate):
    """Monochrome Design #02 + Pearl-Platinum custom row renderer (zero QWidget allocations)."""

    ROW_HEIGHT = 48
    STAR_WIDTH = 30
    MAX_LOGO_CACHE = 128

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._logo_cache: OrderedDict[str, QPixmap] = OrderedDict()

    def _resolve_logo_pixmap(self, key: str, raw: bytes | None) -> QPixmap | None:
        if not key:
            return None
        cached = self._logo_cache.get(key)
        if cached is not None:
            self._logo_cache.move_to_end(key)
            return None if cached.isNull() else cached
        if not raw:
            return None
        pm = QPixmap()
        ok = pm.loadFromData(raw)
        stored = pm if (ok and not pm.isNull()) else QPixmap()
        self._logo_cache[key] = stored
        self._logo_cache.move_to_end(key)
        while len(self._logo_cache) > self.MAX_LOGO_CACHE:
            self._logo_cache.popitem(last=False)
        return None if stored.isNull() else stored

    def sizeHint(self, _option, _index) -> QSize:  # noqa: N802
        return QSize(260, self.ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        row: VirtualChannelRow | None = index.model().row_at(index.row()) if hasattr(index.model(), "row_at") else None
        if row is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        c_text = studio_theme.color("text")
        c_muted = studio_theme.color("muted")
        c_subtle = studio_theme.color("subtle")
        c_accent = studio_theme.color("accent")
        c_accent_bg = studio_theme.color("accent_bg")
        c_card2 = studio_theme.color("card2")
        c_hover = studio_theme.color("hover")
        c_sel = studio_theme.color("sel")
        c_border_strong = studio_theme.color("border_strong")
        c_ok = studio_theme.color("ok")
        c_track = studio_theme.color("track")

        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        is_dead_row = row.status_key in {"failed", "restricted", "auth_required"}
        if is_dead_row and not row.is_active:
            painter.setOpacity(0.55)

        if row.is_active or selected:
            bg = QColor(c_accent_bg if row.is_active else c_sel)
            border = QColor(c_accent if row.is_active else c_border_strong)
            border.setAlpha(72 if row.is_active else 96)
            painter.setBrush(bg)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(rect, 6, 6)
            if row.is_active:
                painter.setBrush(c_accent)
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(
                    QRectF(rect.left() + 1.0, rect.top() + 8.0, 2.0, max(12.0, rect.height() - 16.0)),
                    1.0,
                    1.0,
                )
            if _paint_console_hover is not None:
                try:
                    _paint_console_hover(
                        painter,
                        QRectF(rect),
                        0.85 if hovered else 0.45,
                        None,
                        pressed=False,
                        focused=selected,
                        radius=6.0,
                    )
                except Exception:
                    pass
        elif hovered:
            painter.setBrush(c_hover)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(rect, 6, 6)
            if _paint_console_hover is not None:
                try:
                    _paint_console_hover(
                        painter,
                        QRectF(rect),
                        1.0,
                        None,
                        pressed=False,
                        focused=False,
                        radius=6.0,
                    )
                except Exception:
                    pass

        # Theme-aware status dot
        dot_cx = rect.left() + 8
        dot_cy = rect.center().y()
        if row.status_key in {"verified", "web"}:
            painter.setBrush(c_ok)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 3.0, 3.0)
        elif row.status_key == "reachable":
            painter.setBrush(c_muted)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 3.0, 3.0)
        elif row.status_key in {"unstable", "failed", "restricted", "auth_required"}:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(c_subtle, 1.2))
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 2.8, 2.8)
        else:
            painter.setBrush(c_subtle)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 2.8, 2.8)

        # Tabular 3-digit channel number (001..999)
        num_idx = index.row() + 1
        num_text = f"{num_idx:03d}" if num_idx <= 999 else str(num_idx)
        num_rect = QRect(rect.left() + 14, rect.top(), 26, rect.height())
        nf = mono_font(7.8)
        nf.setWeight(QFont.DemiBold if row.is_active else QFont.Normal)
        painter.setFont(nf)
        painter.setPen(c_accent if row.is_active else c_subtle)
        painter.drawText(num_rect, Qt.AlignCenter, num_text)

        # 26x18 flat tonal station logo tile (borderless)
        tile_rect = QRect(rect.left() + 43, rect.center().y() - 9, 26, 18)
        painter.setBrush(c_card2)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(tile_rect, 4, 4)
        pm = self._resolve_logo_pixmap(str(getattr(row.channel, "key", "") or ""), row.logo_bytes)
        if pm is not None:
            scaled = pm.scaled(24, 16, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            px = tile_rect.x() + (tile_rect.width() - scaled.width()) // 2
            py = tile_rect.y() + (tile_rect.height() - scaled.height()) // 2
            painter.drawPixmap(px, py, scaled)
        else:
            monogram = re.sub(r"\s+", "", str(getattr(row.channel, "name", "") or ""))[:2].upper() or "TV"
            mf = QFont(option.font)
            mf.setPointSizeF(7.5)
            mf.setWeight(QFont.DemiBold)
            painter.setFont(mf)
            painter.setPen(c_muted)
            painter.drawText(tile_rect, Qt.AlignCenter, monogram)

        # Star hit-zone on far right
        star_rect = QRect(rect.right() - self.STAR_WIDTH, rect.top(), self.STAR_WIDTH, rect.height())
        star_font = QFont(option.font)
        star_base = star_font.pointSizeF() if star_font.pointSizeF() > 0 else 10.0
        star_font.setPointSizeF(max(10.0, star_base + 1.0))
        painter.setFont(star_font)
        painter.setPen(c_accent if row.is_favorite else c_subtle)
        painter.drawText(star_rect, Qt.AlignCenter, "★" if row.is_favorite else "☆")

        right_edge = star_rect.left() - 4

        # At most one subtle borderless 4K badge before star
        res_low = str(row.resolution or "").lower()
        if "2160" in res_low or "4k" in res_low:
            bf = QFont(option.font)
            bf.setPointSizeF(7.5)
            bf.setBold(True)
            painter.setFont(bf)
            bw = QFontMetrics(bf).horizontalAdvance("4K") + 10
            brect = QRect(right_edge - bw, rect.top() + 6, bw, 17)
            painter.setBrush(c_accent_bg)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(brect, 4, 4)
            painter.setPen(c_accent)
            painter.drawText(brect, Qt.AlignCenter, "4K")
            right_edge = brect.left() - 6

        text_left = rect.left() + 75
        text_width = max(40, right_edge - text_left)

        # Top text line: channel name + country
        top_rect = QRect(text_left, rect.top() + 5, text_width, 20)
        tf = QFont(option.font)
        tf.setWeight(QFont.DemiBold if row.is_active else QFont.Normal)
        painter.setFont(tf)
        fg = c_subtle if is_dead_row else c_text
        painter.setPen(fg)
        title_str = f"{row.channel.name} · {row.channel.country}" if row.channel.country else str(row.channel.name)
        elided_title = QFontMetrics(tf).elidedText(title_str, Qt.ElideRight, top_rect.width())
        painter.drawText(top_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_title)

        # Second text line: clean dot-separated muted metadata (分类 · 3线 · EPG) with zero micro-pills
        meta_bits: list[str] = []
        cat_txt = str(row.category_label or "").strip()
        if cat_txt:
            meta_bits.append(cat_txt)
        if row.line_count > 1:
            meta_bits.append(f"{int(row.line_count)}线")
        if row.requires_proxy:
            meta_bits.append("需代理")
        elif row.status_key == "web":
            meta_bits.append("网页")
        has_epg = bool(row.epg_now and row.epg_now != "暂无节目单")
        if has_epg:
            meta_bits.append(row.epg_now)
        sub_text = " · ".join(meta_bits) if meta_bits else "暂无节目单"

        epg_rect = QRect(text_left, rect.top() + 25, max(40, star_rect.left() - 6 - text_left), 16)
        ef = QFont(option.font)
        base_pt = option.font.pointSizeF() if option.font.pointSizeF() > 0 else 9.5
        ef.setPointSizeF(max(7.8, base_pt - 1.2))
        painter.setFont(ef)
        painter.setPen(c_muted if (has_epg or meta_bits) else c_subtle)
        elided_sub = QFontMetrics(ef).elidedText(sub_text, Qt.ElideRight, epg_rect.width())
        painter.drawText(epg_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_sub)

        # Bottom 2px hairline progress bar when 0.0 <= row.epg_progress <= 1.0
        if 0.0 <= row.epg_progress <= 1.0:
            bar_w = max(40, star_rect.left() - 6 - text_left)
            bar_y = rect.bottom() - 4
            painter.setPen(Qt.NoPen)
            painter.setBrush(c_track)
            painter.drawRoundedRect(QRect(text_left, bar_y, bar_w, 2), 1, 1)
            fill_w = int(round(bar_w * row.epg_progress))
            if fill_w > 0:
                painter.setBrush(c_accent)
                painter.drawRoundedRect(QRect(text_left, bar_y, max(2, fill_w), 2), 1, 1)

        painter.restore()


class VirtualChannelListView(QListView):
    """Drop-in virtualized QListView with QListWidget-compatible helper API and star click hit-test."""

    itemClicked = Signal(object)
    itemDoubleClicked = Signal(object)
    favorite_toggled = Signal(object)  # LiveChannel
    channel_hovered = Signal(object)   # LiveChannel
    channel_focused = Signal(object)   # LiveChannel

    def __init__(self, parent: QWidget | None = None, *, shared_model: LiveChannelListModel | None = None) -> None:
        super().__init__(parent)
        self._suppress_auto_scroll = False
        self._programmatic_scroll = False
        self._last_user_scroll_ts = 0.0
        self._compat_widgets: dict[int, QWidget] = {}
        self._last_hover_row = -1
        self._model = shared_model if shared_model is not None else LiveChannelListModel(self)
        self.setModel(self._model)
        self._delegate = LiveChannelDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(LiveChannelDelegate.ROW_HEIGHT)
        self.setSelectionMode(QListView.SingleSelection)
        self.verticalScrollBar().sliderPressed.connect(self._mark_user_scroll)
        self.verticalScrollBar().sliderMoved.connect(self._mark_user_scroll)

    @property
    def channel_model(self) -> LiveChannelListModel:
        return self._model

    def _mark_user_scroll(self, *_args) -> None:
        self._last_user_scroll_ts = time.monotonic()

    def is_user_browsing(self, *, window_sec: float = 4.0) -> bool:
        """True while the user has scrolled away from the top, is dragging the scrollbar, or just scrolled."""
        vbar = self.verticalScrollBar()
        if vbar is not None and (vbar.value() > 0 or vbar.isSliderDown()):
            return True
        return self._last_user_scroll_ts > 0.0 and (time.monotonic() - self._last_user_scroll_ts) < window_sec

    def reset_browsing_anchor(self) -> None:
        """Explicitly return scroll to top (used on user filter/region changes)."""
        self._last_user_scroll_ts = 0.0
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        self._programmatic_scroll = True
        prev_block = vbar.blockSignals(True)
        try:
            vbar.setValue(0)
        finally:
            vbar.blockSignals(prev_block)
            self._programmatic_scroll = False

    def scrollTo(self, index: QModelIndex, hint=QListView.EnsureVisible) -> None:  # noqa: N802
        if getattr(self, "_suppress_auto_scroll", False):
            return
        super().scrollTo(index, hint)

    def wheelEvent(self, event) -> None:  # noqa: N802
        self._last_user_scroll_ts = time.monotonic()
        super().wheelEvent(event)

    def snapshot_scroll_state(self) -> tuple[int, str, int]:
        """Capture (vbar_px, top_visible_channel_key, top_row_y_offset) prior to a list update."""
        vbar = self.verticalScrollBar()
        val = int(vbar.value()) if vbar is not None else 0
        first_idx = self.indexAt(QPoint(4, 4))
        if first_idx.isValid():
            row = self._model.row_at(first_idx.row())
            anchor_key = str(getattr(row.channel, "key", "") or "") if row is not None else ""
            top_offset = int(self.visualRect(first_idx).top())
            return (val, anchor_key, top_offset)
        return (val, "", 0)

    def restore_scroll_state(self, state: tuple[int, str, int]) -> None:
        """Restore vertical scroll position anchored to the previously top-visible channel."""
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        saved_val, anchor_key, top_offset = state
        target_val = 0
        if saved_val > 0:
            if anchor_key:
                for idx, row in enumerate(self._model._rows):
                    if str(getattr(row.channel, "key", "") or "") == anchor_key:
                        if self.verticalScrollMode() == QListView.ScrollPerPixel:
                            target_val = max(0, idx * LiveChannelDelegate.ROW_HEIGHT - top_offset)
                        else:
                            target_val = idx
                        break
                else:
                    target_val = saved_val
            else:
                target_val = saved_val
            target_val = max(0, min(target_val, int(vbar.maximum())))
        self._programmatic_scroll = True
        prev_block = vbar.blockSignals(True)
        try:
            if vbar.value() != target_val:
                vbar.setValue(target_val)
        finally:
            vbar.blockSignals(prev_block)
            self._programmatic_scroll = False

    def set_rows(
        self,
        rows: list[VirtualChannelRow],
        selected_key: str = "",
        *,
        preserve_scroll: bool = True,
        scroll_to_selected: bool = False,
        update_model: bool = True,
    ) -> None:
        self._compat_widgets.clear()
        scroll_state = self.snapshot_scroll_state() if preserve_scroll else (0, "", 0)
        prev_item = self.currentItem()
        prev_current_key = str(prev_item.data(Qt.UserRole) or "") if prev_item is not None else ""

        reset_occurred = False
        self._suppress_auto_scroll = not scroll_to_selected
        try:
            if update_model:
                reset_occurred = bool(self._model.set_rows(rows))
            if reset_occurred or not preserve_scroll:
                self._last_hover_row = -1

            target_key = selected_key or (prev_current_key if preserve_scroll else "")
            matched_idx = -1
            if target_key:
                for idx, r in enumerate(self._model._rows):
                    if r.channel.key == target_key:
                        matched_idx = idx
                        break

            if matched_idx >= 0:
                if reset_occurred or self.currentRow() != matched_idx:
                    self.setCurrentRow(matched_idx)
            elif self._model._rows:
                vbar = self.verticalScrollBar()
                at_top = vbar is None or (vbar.value() == 0 and not vbar.isSliderDown())
                if not preserve_scroll or (at_top and self.currentRow() < 0):
                    self.setCurrentRow(0)
        finally:
            self._suppress_auto_scroll = False

        if scroll_to_selected and selected_key:
            for idx, r in enumerate(self._model._rows):
                if r.channel.key == selected_key:
                    self.scrollTo(self._model.index(idx, 0), QListView.PositionAtCenter)
                    break
        elif preserve_scroll:
            if reset_occurred or (scroll_state[0] > 0 and self.verticalScrollBar().value() != scroll_state[0]):
                self.restore_scroll_state(scroll_state)
        else:
            self.reset_browsing_anchor()

    def clear(self) -> None:
        self._compat_widgets.clear()
        self._last_hover_row = -1
        self._model.set_rows([])

    def count(self) -> int:
        return self._model.rowCount()

    def currentRow(self) -> int:  # noqa: N802
        idx = self.currentIndex()
        return idx.row() if idx.isValid() else -1

    def setCurrentRow(self, row: int) -> None:  # noqa: N802
        if 0 <= row < self.count():
            self.setCurrentIndex(self._model.index(row, 0))
        else:
            self.clearSelection()

    def item(self, row: int) -> _VirtualItemProxy | None:
        r = self._model.row_at(row)
        return _VirtualItemProxy(row, r) if r is not None else None

    def currentItem(self) -> _VirtualItemProxy | None:  # noqa: N802
        return self.item(self.currentRow())

    def setCurrentItem(self, proxy: _VirtualItemProxy | None) -> None:  # noqa: N802
        if proxy is not None:
            self.setCurrentRow(proxy._row_index)

    def itemWidget(self, proxy: _VirtualItemProxy | None) -> QWidget | None:  # noqa: N802
        """On-demand compatibility shim for tests inspecting QLabel text/toolTip."""
        if proxy is None:
            return None
        w = self._compat_widgets.get(proxy._row_index)
        if w is None:
            w = QWidget(self)
            lbl = QLabel(proxy._row.display_text, w)
            lbl.setToolTip(proxy._row.tooltip)
            self._compat_widgets[proxy._row_index] = w
        return w

    def _is_star_hit(self, pos: QPoint, index: QModelIndex) -> bool:
        rect = self.visualRect(index)
        return pos.x() >= rect.right() - LiveChannelDelegate.STAR_WIDTH - 4

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        idx = self.indexAt(pos)
        if idx.isValid():
            if idx.row() != self._last_hover_row:
                self._last_hover_row = idx.row()
                row = self._model.row_at(idx.row())
                if row is not None:
                    self.channel_hovered.emit(row.channel)
        else:
            self._last_hover_row = -1
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._last_hover_row = -1
        super().leaveEvent(event)

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:  # noqa: N802
        super().currentChanged(current, previous)
        if current.isValid():
            row = self._model.row_at(current.row())
            if row is not None:
                self.channel_focused.emit(row.channel)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid():
                row = self._model.row_at(idx.row())
                if row is not None and self._is_star_hit(pos, idx):
                    self.setCurrentRow(idx.row())
                    self.favorite_toggled.emit(row.channel)
                    event.accept()
                    return
                super().mousePressEvent(event)
                proxy = self.item(idx.row())
                if proxy is not None:
                    self.itemClicked.emit(proxy)
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and not self._is_star_hit(pos, idx):
                proxy = self.item(idx.row())
                if proxy is not None:
                    self.itemDoubleClicked.emit(proxy)
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)
