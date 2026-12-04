"""Library gallery virtual model and thumbnail card delegate."""
from __future__ import annotations

from collections import OrderedDict
import math
import os
import subprocess
import sys
import time

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPointF, QRect, QRectF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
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
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from ...core.library import author_label
from ..library_presentation import _fmt_date, _label_platform, tag_list, thumb_source, type_badge
from ..task_model import fmt_bytes
from ..thumbs import ThumbLoader
from .motion import motion_enabled
from .theme import mono_font, platform_accent, studio_theme
from .widgets import paint_checkbox_indicator


_PAGE_SIZE = 160
_TILE_W = 196
_TILE_IMG_H = 148
_TILE_H = 212
_ROLE_ROW = Qt.UserRole
_ROLE_THUMB_STATE = Qt.UserRole + 1


def _reveal_file_or_folder(path: str) -> bool:
    p = os.path.normpath(str(path or ""))
    if not p:
        return False
    if sys.platform == "win32" and os.path.isfile(p):
        try:
            exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "explorer.exe")
            subprocess.Popen(f'"{exe}" /select,"{p}"')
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

    def _rebuild_id_index(self) -> None:
        self._id_to_row = {int(r.get("id") or 0): i for i, r in enumerate(self.rows)}

    def reset_rows(self, rows: list[dict], *, has_more: bool = False) -> None:
        self.beginResetModel()
        self.rows = list(rows or [])
        self._rebuild_id_index()
        self._has_more = bool(has_more)
        self._loader.cancel_all()
        self._pending.clear()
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
        self._pending.clear()
        self._failed.clear()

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
                self._pending.add(key)
                self._loader.request(key, src)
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
        if role == Qt.ToolTipRole:
            author = author_label(r)
            plat = _label_platform(r.get("platform") or "")
            dt = _fmt_date(r.get("date") or "")
            cap = (r.get("caption") or "")[:180]
            return "\n".join(x for x in (f"{plat} · {author} · {dt}", cap) if x)
        return None

    def _on_thumb_ready(self, key: str, image: object) -> None:
        self._pending.discard(key)
        if isinstance(image, QImage) and not image.isNull():
            self._pix[key] = QPixmap.fromImage(image)
            self._pix_loaded_at[key] = time.perf_counter()
            # Keep memory bounded for very large libraries
            if len(self._pix) > 500:
                oldest = next(iter(self._pix))
                if oldest != key:
                    self._pix.pop(oldest, None)
                    self._pix_loaded_at.pop(oldest, None)
        else:
            self._failed.add(key)
        try:
            idx = self.index_of_id(int(key))
        except ValueError:
            idx = -1
        if idx >= 0:
            mi = self.index(idx, 0)
            self.dataChanged.emit(mi, mi, [Qt.DecorationRole, _ROLE_THUMB_STATE])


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

        dark = studio_theme.is_dark
        card = option.rect.adjusted(5, 4, -5, -4)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        bg = QColor(studio_theme.token("sel" if selected else ("hover" if hovered else "card")))
        border = QColor(studio_theme.token("accent" if (selected or hovered) else "border"))
        if hovered and not selected:
            border.setAlpha(170)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.5 if selected else (1.2 if hovered else 1.0)))
        painter.drawRoundedRect(QRectF(card), 12, 12)
        if dark:
            painter.setPen(QPen(QColor(255, 255, 255, 32 if hovered else 14), 1.0))
            painter.drawLine(card.left() + 12, card.top() + 1, card.right() - 12, card.top() + 1)

        pix = index.data(Qt.DecorationRole)
        thumb_state = index.data(_ROLE_THUMB_STATE)
        plat = str(r.get("platform") or "")
        accent = QColor(platform_accent(plat, studio_theme.name))
        fm = QFontMetrics(option.font)
        dpr = float(option.widget.devicePixelRatioF()) if option.widget is not None else 1.0

        if self._view_mode == "list":
            chk_r = self._check_rect(card)
            paint_checkbox_indicator(painter, QRectF(chk_r), checked=selected, hovered=hovered)
            thumb_r = QRect(chk_r.right() + 10, card.top() + 5, 48, 48)
            painter.save()
            painter.setBrush(QColor(studio_theme.token("card2")))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(QRectF(thumb_r), 8, 8)
            if isinstance(pix, QPixmap) and not pix.isNull():
                scaled = self._get_scaled_pixmap(pix, thumb_r.width(), thumb_r.height(), dpr)
                painter.setClipRect(thumb_r)
                painter.drawPixmap(thumb_r, scaled)
            else:
                painter.setPen(QColor(studio_theme.token("muted")))
                painter.drawText(thumb_r, Qt.AlignCenter, (type_badge(r) or "MEDIA")[:4])
            painter.restore()

            tx = thumb_r.right() + 12
            tw = max(80, card.right() - tx - 46)
            painter.setBrush(accent)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(tx, card.top() + 13, 8, 8)

            tf = QFont(option.font)
            tf.setWeight(QFont.DemiBold)
            painter.setFont(tf)
            painter.setPen(QColor(studio_theme.token("text")))
            author = author_label(r) or r.get("work_id") or "未命名"
            cap = (r.get("caption") or "").replace("\n", " ").strip()
            headline = f"{author} — {cap}" if cap else author
            painter.drawText(QRect(tx + 14, card.top() + 7, tw - 14, 20), Qt.AlignVCenter | Qt.AlignLeft,
                             QFontMetrics(tf).elidedText(headline, Qt.ElideRight, tw - 14))

            painter.setFont(mono_font(8.3))
            painter.setPen(QColor(studio_theme.token("muted")))
            sub_txt = f"{_label_platform(plat)} · {r.get('n_files', 0)} 文件 · {fmt_bytes(int(r.get('size') or 0))}"
            tags = tag_list(r)
            if tags:
                sub_txt += "  " + " ".join(f"#{t}" for t in tags[:3])
            painter.drawText(QRect(tx, card.top() + 30, tw, 18), Qt.AlignVCenter | Qt.AlignLeft,
                             fm.elidedText(sub_txt, Qt.ElideRight, tw))

            srect = self._star_rect(card)
            fav = bool(r.get("favorite"))
            _paint_vector_star(painter, QRectF(srect), filled=fav, color=QColor("#fbbf24" if fav else studio_theme.token("muted")))
            painter.restore()
            return

        # Thumbnail stage (Grid mode with crisp rounded clip path corners & async alpha fade-in)
        img_h = self._tile_img_h()
        img_rect = QRect(card.left() + 1, card.top() + 1, card.width() - 2, img_h)
        stage_bg = QColor("#0d111a" if dark else "#ebeef5")
        painter.save()
        clip_path = QPainterPath()
        clip_path.addRoundedRect(QRectF(img_rect), 11.0, 11.0)
        painter.setClipPath(clip_path)
        painter.setBrush(stage_bg)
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
                vig.setColorAt(0.0, QColor(0, 0, 0, 80))
                vig.setColorAt(1.0, QColor(0, 0, 0, 0))
                painter.setBrush(vig)
                painter.drawRect(QRectF(img_rect.left(), img_rect.top(), img_rect.width(), 44.0))
        else:
            if thumb_state == "pending":
                sk = QColor(studio_theme.token("card2"))
                painter.setBrush(sk)
                painter.drawRoundedRect(QRectF(img_rect.adjusted(18, 28, -18, -36)), 8, 8)
            badge_txt = type_badge(r) or (_label_platform(plat)[:4] or "MEDIA")
            painter.setPen(QColor(studio_theme.token("muted")))
            f = QFont(option.font)
            f.setBold(True)
            painter.setFont(f)
            painter.drawText(img_rect, Qt.AlignCenter, badge_txt)
        painter.restore()

        # Bottom-right media type pill on thumbnail
        m_badge = type_badge(r)
        if m_badge:
            mb_f = mono_font(7.6, bold=True)
            mb_w = max(32, QFontMetrics(mb_f).horizontalAdvance(m_badge) + 12)
            mb_r = QRect(img_rect.right() - mb_w - 6, img_rect.bottom() - 24, mb_w, 18)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 155))
            painter.drawRoundedRect(QRectF(mb_r), 6, 6)
            painter.setPen(QColor("#f8fafc"))
            painter.setFont(mb_f)
            painter.drawText(mb_r, Qt.AlignCenter, m_badge)

        # Top-left vector star pill
        srect = self._star_rect(card)
        fav = bool(r.get("favorite"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 145 if dark else 120))
        painter.drawRoundedRect(QRectF(srect), 8, 8)
        _paint_vector_star(painter, QRectF(srect), filled=fav, color=QColor("#fbbf24" if fav else "#e2e8f0"))

        # Bottom-left quick folder action pill revealed on card hover (never collides with m_badge bottom-right)
        if hovered:
            frect = self._folder_rect(card)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 150 if dark else 130))
            painter.drawRoundedRect(QRectF(frect), 7, 7)
            fpix = studio_theme.pixmap("folder", color_override="#f8fafc", size=13)
            if not fpix.isNull():
                painter.drawPixmap(frect.center().x() - 6, frect.center().y() - 6, 13, 13, fpix)

        # Top-right Checkbox + shifted 新 pill
        show_chk = bool(selected or hovered or self._multi_select)
        if r.get("is_new"):
            nrect = QRect(card.right() - (56 if show_chk else 34), card.top() + 8, 26, 20)
            painter.setBrush(QColor(studio_theme.token("err")))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(QRectF(nrect), 8, 8)
            painter.setPen(QColor("#ffffff"))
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
                dark_backdrop=True,
            )

        # Bottom metadata
        meta = QRect(card.left() + 10, card.top() + img_h + 8, card.width() - 20, card.height() - img_h - 14)
        painter.setBrush(accent)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(meta.left(), meta.top() + 4, 8, 8)

        painter.setPen(QColor(studio_theme.token("text")))
        tf = QFont(option.font)
        tf.setWeight(QFont.DemiBold)
        painter.setFont(tf)
        author = author_label(r) or r.get("work_id") or "未命名"
        title_r = QRect(meta.left() + 14, meta.top(), meta.width() - 14, 20)
        painter.drawText(title_r, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(author, Qt.ElideRight, title_r.width()))

        painter.setFont(mono_font(8.2))
        painter.setPen(QColor(studio_theme.token("muted")))
        sub_txt = f"{_label_platform(plat)} · {r.get('n_files', 0)} 文件 · {fmt_bytes(int(r.get('size') or 0))}"
        sub_r = QRect(meta.left(), meta.top() + 23, meta.width(), 18)
        painter.drawText(sub_r, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(sub_txt, Qt.ElideRight, sub_r.width()))

        tags = tag_list(r)
        if tags:
            painter.setFont(option.font)
            painter.setPen(QColor(studio_theme.token("accent")))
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
