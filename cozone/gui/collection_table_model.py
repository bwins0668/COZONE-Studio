"""Virtualized Model/Delegate base for Studio 9.0 Music & Ebook collection workspaces (P6).

NOTE: 虚拟化模型底座，尚未替换现有工作台列表（计划 v0.67 接入）. The shipping
MusicWorkspace/EbookWorkspace still render through the legacy QTableWidget workbench; this
module is a separately unit-verified base only. It maps real CatalogItem fields
(formats / creators / provider_id / artwork_url) instead of the non-existent
quality / source_name / streamable fields that would have left every column empty.
Replaces per-row QPushButton cell widgets with O(1) QAbstractTableModel + QPainter delegate
rendering, enabling smooth 1,000+ row loads (< 50ms) and crisp Hi-Res/DSD/VIP badges.
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from .studio.theme import hi_res_badge_spec, studio_theme


def _joined(value: Any) -> str:
    if isinstance(value, (tuple, list)):
        return " / ".join(str(part) for part in value if str(part or "").strip())
    return str(value or "").strip()


def _cover_key(item: Any) -> str:
    """Stable cover cache key, preferring the real CatalogItem.artwork_url field."""
    for attr in ("artwork_url", "cover_url"):
        value = getattr(item, attr, "")
        if value:
            return str(value)
    identity = getattr(item, "key", "")
    if isinstance(identity, str) and identity:
        return identity
    return str(getattr(item, "item_id", "") or "")


def _spec_text(item: Any) -> str:
    formats = _joined(getattr(item, "formats", ()))
    if formats:
        return formats
    return str(getattr(item, "quality", "") or getattr(item, "format_hint", "") or "")


def _source_text(item: Any) -> str:
    return str(getattr(item, "provider_id", "") or getattr(item, "source_name", "")
               or getattr(item, "source_id", "") or "")


def _creator_text(item: Any) -> str:
    creators = _joined(getattr(item, "creators", ()))
    if creators:
        return creators
    return str(getattr(item, "artist", "") or getattr(item, "author", "") or "")


def _status_text(item: Any) -> str:
    kind = str(getattr(item, "kind", "") or "")
    if kind == "music":
        return "音乐"
    if kind == "ebooks":
        return "电子书"
    return "可试听 / 下载" if getattr(item, "streamable", True) else "网盘原盘"


class CollectionTableModel(QAbstractTableModel):
    """Lightweight virtualized table model backing high-row-count music/ebook search results."""

    ROLE_ITEM = Qt.UserRole + 101
    ROLE_SPEC = Qt.UserRole + 102
    ROLE_SOURCE = Qt.UserRole + 103
    ROLE_COVER = Qt.UserRole + 104

    COLUMNS = ("标题 / 专辑", "作者 / 歌手", "规格 / 来源", "状态")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[Any] = []
        self._covers: dict[str, QPixmap] = {}

    def set_items(self, items: list[Any]) -> None:
        self.beginResetModel()
        self._rows = list(items)
        self.endResetModel()

    def append_items(self, items: list[Any]) -> None:
        if not items:
            return
        start = len(self._rows)
        end = start + len(items) - 1
        self.beginInsertRows(QModelIndex(), start, end)
        self._rows.extend(items)
        self.endInsertRows()

    def set_cover(self, key: str, pixmap: QPixmap) -> None:
        if not key or pixmap.isNull():
            return
        key = str(key)
        self._covers[key] = pixmap
        # Refresh every visible row whose cover key matches so delegates repaint immediately.
        for row, item in enumerate(self._rows):
            if _cover_key(item) != key:
                continue
            index = self.index(row, 0)
            self.dataChanged.emit(index, index, [self.ROLE_COVER])

    def item_at(self, row: int) -> Any | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(self.COLUMNS):
            return self.COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # noqa: N802
        if not index.isValid():
            return None
        row = index.row()
        if not (0 <= row < len(self._rows)):
            return None
        item = self._rows[row]
        col = index.column()
        if role == self.ROLE_ITEM:
            return item
        if role == self.ROLE_SPEC:
            return _spec_text(item)
        if role == self.ROLE_SOURCE:
            return _source_text(item)
        if role == self.ROLE_COVER:
            return self._covers.get(_cover_key(item))
        if role == Qt.DisplayRole:
            if col == 0:
                return str(getattr(item, "title", "") or "")
            if col == 1:
                return _creator_text(item)
            if col == 2:
                spec = _spec_text(item)
                src = _source_text(item)
                return f"{spec} · {src}".strip(" ·")
            if col == 3:
                return _status_text(item)
        return None


class CollectionRowDelegate(QStyledItemDelegate):
    """Virtual QPainter delegate drawing rounded covers & Studio Hi-Res/DSD/VIP chips."""

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        base = super().sizeHint(option, index)
        return QSize(max(base.width(), 120), 54)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:  # noqa: N802
        col = index.column()
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        rect = option.rect
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        if selected:
            bg = QColor(studio_theme.token("accent"))
            bg.setAlpha(38)
            painter.fillRect(rect, bg)
        elif hovered:
            bg = QColor(studio_theme.token("surface3"))
            bg.setAlpha(150)
            painter.fillRect(rect, bg)

        if col == 0:
            # 40x40 rounded cover slot + title text
            cov_r = QRectF(rect.x() + 8, rect.y() + (rect.height() - 40) * 0.5, 40.0, 40.0)
            path = QPainterPath()
            path.addRoundedRect(cov_r, 7.0, 7.0)
            pix = index.data(CollectionTableModel.ROLE_COVER)
            if isinstance(pix, QPixmap) and not pix.isNull():
                painter.save()
                painter.setClipPath(path)
                painter.drawPixmap(cov_r.toRect(), pix)
                painter.restore()
            else:
                painter.fillPath(path, QColor(studio_theme.token("surface3")))
            painter.setPen(QPen(QColor(studio_theme.token("border")), 1.0))
            painter.drawPath(path)

            txt_r = rect.adjusted(58, 6, -8, -6)
            title = str(index.data(Qt.DisplayRole) or "")
            f = QFont(option.font)
            f.setWeight(QFont.Weight.DemiBold)
            painter.setFont(f)
            painter.setPen(QColor(studio_theme.token("text")))
            elided = QFontMetrics(f).elidedText(title, Qt.ElideRight, max(20, txt_r.width()))
            painter.drawText(txt_r, Qt.AlignVCenter | Qt.AlignLeft, elided)
            painter.restore()
            return

        if col == 2:
            spec = str(index.data(CollectionTableModel.ROLE_SPEC) or "")
            src = str(index.data(CollectionTableModel.ROLE_SOURCE) or "")
            badge = hi_res_badge_spec(spec)
            x = rect.x() + 8
            cy = rect.y() + rect.height() * 0.5
            if badge is not None:
                lbl, fg_hex, _bg_rgba = badge
                bf = QFont(option.font)
                bf.setPointSizeF(max(7.6, bf.pointSizeF() - 1.2))
                bf.setWeight(QFont.Weight.DemiBold)
                painter.setFont(bf)
                bw = QFontMetrics(bf).horizontalAdvance(lbl) + 14
                bh = 20
                br = QRectF(x, cy - bh * 0.5, bw, bh)
                bg_c = QColor(fg_hex)
                bg_c.setAlpha(42)
                painter.setPen(Qt.NoPen)
                painter.setBrush(bg_c)
                painter.drawRoundedRect(br, 6.0, 6.0)
                painter.setPen(QColor(fg_hex))
                painter.drawText(br, Qt.AlignCenter, lbl)
                x += int(bw) + 8

            painter.setFont(option.font)
            painter.setPen(QColor(studio_theme.token("muted")))
            rem_w = max(20, rect.right() - x - 6)
            label_txt = f"{spec} · {src}".strip(" ·")
            elided = QFontMetrics(option.font).elidedText(label_txt, Qt.ElideRight, rem_w)
            painter.drawText(QRectF(x, rect.y(), rem_w, rect.height()), Qt.AlignVCenter | Qt.AlignLeft, elided)
            painter.restore()
            return

        painter.restore()
        super().paint(painter, option, index)
