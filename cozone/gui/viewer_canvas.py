"""大图浏览的画布 (从 gui/viewer.py 拆出, v0.43)。

``_Canvas``: 适应窗口居中显示的图片，带 「3 / 9」 计数、LIVE、视频 ▶ 圆盘与提示行；v0.13 的
原尺寸缩放/拖动/滚轮缩放与全屏 toast 都在这里。``viewer.py`` 重新导出 ``_Canvas``。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from .app import ui_color
from .viewer_media import MARGIN, MAX_ZOOM, fit_size


class _Canvas(QWidget):
    """The picture, fitted (smooth scaling, never enlarged beyond its own size) and centred on a neutral backdrop,
    with its overlays: the 「3 / 9」 counter, LIVE, a ▶ disc for videos and a message line.

    v0.13 zoom: ``zoom`` = device px per picture px (None = fit to the window).  The picture point ``center`` is at the
    middle of the view; a left-button drag pans (never past the picture's edges), the viewer zooms around the cursor
    (:meth:`set_zoom`).  ``full`` is the picture at its own size (EXIF orientation applied) once it is decoded - until
    then the fitted ``image`` is drawn scaled up.  ``shown`` = the picture's own size.  ``toast``: a short message on
    the picture (the side panel is hidden in fullscreen)."""

    resized = Signal()
    double_clicked = Signal(QPoint)         # v0.13: fit <-> 1:1 at this point
    wheeled = Signal(int, QPoint)           # v0.13: wheel angle (y) at this point

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAccessibleName("图片")
        self.image: QImage | None = None
        self.native = True
        self.counter = ""
        self.video = False
        self.live = False
        self.message = ""
        self.hint = ""
        self.toast = ""
        self._pix: QPixmap | None = None
        self._pix_key: tuple | None = None
        self.zoom: float | None = None
        self.full: QImage | None = None
        self.shown = QSize()
        self.center = QPointF()
        self._drag: tuple[QPointF, QPointF] | None = None

    # ---- v0.13 zoom
    def _dpr(self) -> float:
        return max(1.0, float(self.devicePixelRatioF()))

    def fit_scale(self) -> float:
        """Device px per picture px of the fitted picture (never above 1: a small picture keeps its size)."""
        s, box = self.shown, self.picture_box()
        if not s.isValid() or s.isEmpty():
            return 1.0
        return min(1.0, box.width() / s.width(), box.height() / s.height())

    def _view_center(self) -> QPointF:
        return QRectF(self.contentsRect()).center()

    def picture_point(self, pos) -> QPointF:
        """The picture point (picture px) under the widget point ``pos`` (logical px), zoomed or fitted."""
        pos, vc, dpr = QPointF(pos), self._view_center(), self._dpr()
        if self.zoom is not None:
            return self.center + (pos - vc) * (dpr / self.zoom)
        fs = self.fit_scale()
        size = QSizeF(self.shown.width() * fs / dpr, self.shown.height() * fs / dpr)
        tl = vc - QPointF(size.width() / 2, size.height() / 2)
        return (pos - tl) * (dpr / fs)

    def set_zoom(self, scale: float | None, at=None) -> None:
        """Zoom to ``scale`` (clamped between fit and ``MAX_ZOOM``) keeping the picture point under ``at`` (a widget
        point; default the middle) where it is; None = back to fit (``full`` is let go)."""
        if scale is None:
            self.zoom, self.full, self._drag = None, None, None
            self.unsetCursor()
            self.update()
            return
        if not self.shown.isValid() or self.shown.isEmpty():
            return
        scale = max(self.fit_scale(), min(MAX_ZOOM, float(scale)))
        at = QPointF(at) if at is not None else self._view_center()
        p = self.picture_point(at)
        self.zoom = scale
        self.center = p - (at - self._view_center()) * (self._dpr() / scale)
        self._clamp()
        self._sync_cursor()
        self.update()

    def pan(self, dx: float, dy: float) -> None:
        """Move the picture by (dx, dy) logical px (a drag to the right shows more of its left side)."""
        if self.zoom is None:
            return
        self.center -= QPointF(dx, dy) * (self._dpr() / self.zoom)
        self._clamp()
        self.update()

    def view_in_picture(self) -> QRectF:
        """The part of the picture the view shows (picture px; tests)."""
        dpr, z = self._dpr(), self.zoom or self.fit_scale()
        r = QRectF(self.contentsRect())
        w, h = r.width() * dpr / z, r.height() * dpr / z
        if self.zoom is None:
            return QRectF(0, 0, self.shown.width(), self.shown.height())
        return QRectF(self.center.x() - w / 2, self.center.y() - h / 2, w, h).intersected(
            QRectF(0, 0, self.shown.width(), self.shown.height()))

    def pannable(self) -> bool:
        if self.zoom is None:
            return False
        r, dpr = QRectF(self.contentsRect()), self._dpr()
        return (self.shown.width() * self.zoom / dpr > r.width() + 0.5
                or self.shown.height() * self.zoom / dpr > r.height() + 0.5)

    def _clamp(self) -> None:
        """Never past the picture's edges: a picture bigger than the view covers it, a smaller one is centred."""
        if self.zoom is None:
            return
        r, dpr = QRectF(self.contentsRect()), self._dpr()
        out = []
        for c, length, view in ((self.center.x(), self.shown.width(), r.width() * dpr / self.zoom),
                                (self.center.y(), self.shown.height(), r.height() * dpr / self.zoom)):
            out.append(length / 2 if length <= view else max(view / 2, min(length - view / 2, c)))
        self.center = QPointF(*out)

    def _sync_cursor(self) -> None:
        if self._drag is not None:
            self.setCursor(Qt.ClosedHandCursor)
        elif self.pannable():
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.unsetCursor()

    def mousePressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if self.zoom is not None and e.button() == Qt.LeftButton:
            self._drag = (QPointF(e.position()), QPointF(self.center))
            self._sync_cursor()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._drag is not None and self.zoom is not None:
            start, c0 = self._drag
            self.center = c0 - (QPointF(e.position()) - start) * (self._dpr() / self.zoom)
            self._clamp()
            self.update()
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._drag is not None and e.button() == Qt.LeftButton:
            self._drag = None
            self._sync_cursor()
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            self._drag = None
            self.double_clicked.emit(e.position().toPoint())
            e.accept()
            return
        super().mouseDoubleClickEvent(e)

    def wheelEvent(self, e) -> None:  # noqa: N802
        self.wheeled.emit(int(e.angleDelta().y()), e.position().toPoint())
        e.accept()

    def set_content(self, image: QImage | None, native: bool = True, counter: str = "", video: bool = False,
                    live: bool = False, message: str = "", hint: str = "") -> None:
        if image is not self.image:
            self._pix, self._pix_key = None, None
        self.image, self.native = image, bool(native)
        self.counter, self.video, self.live, self.message, self.hint = counter, video, live, message, hint
        self.update()

    def picture_box(self) -> QSize:
        """The area a picture may use, in device pixels (what the decoder is asked for)."""
        dpr = max(1.0, float(self.devicePixelRatioF()))
        r = self.contentsRect().adjusted(MARGIN, MARGIN, -MARGIN, -MARGIN)
        return QSize(max(1, int(r.width() * dpr)), max(1, int(r.height() * dpr)))

    def displayed_size(self) -> QSize:
        """Device-pixel size of the picture as painted now (tests)."""
        pm = self._pixmap()
        return pm.size() if pm is not None else QSize()

    def _pixmap(self) -> QPixmap | None:
        img = self.image
        if img is None or img.isNull():
            return None
        box = self.picture_box()
        target = fit_size(img.size(), box, upscale=not self.native)
        key = (id(img), target.width(), target.height())
        if self._pix is None or self._pix_key != key:
            scaled = img if target == img.size() else img.scaled(target, Qt.KeepAspectRatio,
                                                                  Qt.SmoothTransformation)
            pm = QPixmap.fromImage(scaled)
            pm.setDevicePixelRatio(max(1.0, float(self.devicePixelRatioF())))
            self._pix, self._pix_key = pm, key
        return self._pix

    def resizeEvent(self, e) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(e)
        if self.zoom is not None:
            self.zoom = max(self.fit_scale(), self.zoom)
            self._clamp()
            self._sync_cursor()
        self.resized.emit()

    def _paint_zoomed(self, p: QPainter) -> QRect:
        """The visible part of the picture at ``zoom`` (from ``full``, or the fitted image scaled up meanwhile)."""
        img = self.full if self.full is not None and not self.full.isNull() else self.image
        if img is None or img.isNull() or not self.shown.isValid() or self.shown.isEmpty():
            return QRect()
        dpr, z = self._dpr(), float(self.zoom)
        vc, view = self._view_center(), QRectF(self.contentsRect())
        w, h = view.width() * dpr / z, view.height() * dpr / z
        src = QRectF(self.center.x() - w / 2, self.center.y() - h / 2, w, h).intersected(
            QRectF(0, 0, self.shown.width(), self.shown.height()))
        if src.isEmpty():
            return QRect()
        target = QRectF(vc + (src.topLeft() - self.center) * (z / dpr), src.size() * (z / dpr))
        sx, sy = img.width() / self.shown.width(), img.height() / self.shown.height()
        p.drawImage(target, img, QRectF(src.x() * sx, src.y() * sy, src.width() * sx, src.height() * sy))
        return target.toAlignedRect()

    @staticmethod
    def _pill(p: QPainter, rect: QRect, text: str, font: QFont, anchor: str) -> None:
        f = QFont(font)
        f.setPointSizeF(max(8.0, font.pointSizeF() * 0.95))
        f.setBold(True)
        p.setFont(f)
        fm = p.fontMetrics()
        w, h = fm.horizontalAdvance(text) + 16, fm.height() + 6
        if anchor == "right":
            r = QRect(rect.right() - w - 10, rect.top() + 10, w, h)
        elif anchor == "top":                                   # v0.13: a toast, top middle
            w = min(w, max(40, rect.width() - 220))
            r = QRect(rect.center().x() - w // 2, rect.top() + 10, w, h)
            text = fm.elidedText(text, Qt.ElideRight, w - 16)
        elif anchor == "bottom":                                # v0.13: the zoom, bottom left
            r = QRect(rect.left() + 10, rect.bottom() - h - 10, w, h)
        else:
            r = QRect(rect.left() + 10, rect.top() + 10, w, h)
        plate = ui_color("badge_bg")
        plate.setAlpha(190)
        p.setPen(Qt.NoPen)
        p.setBrush(plate)
        p.drawRoundedRect(r, h / 2, h / 2)
        p.setPen(ui_color("badge_fg"))
        p.drawText(r, Qt.AlignCenter, text)

    def paintEvent(self, e) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.fillRect(self.rect(), ui_color("thumb_bg"))
        area = self.contentsRect()
        pic = QRect()
        pm = self._pixmap() if self.zoom is None else None
        if self.zoom is not None:
            pic = self._paint_zoomed(p)
        elif pm is not None:
            sz = pm.deviceIndependentSize().toSize()
            pic = QRect(QPoint(0, 0), sz)
            pic.moveCenter(area.center())
            p.drawPixmap(pic.topLeft(), pm)
        has_pic = not pic.isNull()
        if self.video:
            d = 76
            disc = QRect(0, 0, d, d)
            disc.moveCenter(area.center())
            mark = ui_color("video_mark")
            mark.setAlpha(160)
            p.setPen(QPen(QColor(255, 255, 255, 220), 2.0))
            p.setBrush(mark)
            p.drawEllipse(QRectF(disc).adjusted(1, 1, -1, -1))
            f = QFont(self.font())
            f.setPointSizeF(max(14.0, self.font().pointSizeF() * 2.6))
            p.setFont(f)
            p.setPen(QColor("white"))
            p.drawText(disc.adjusted(5, 0, 0, 0), Qt.AlignCenter, "▶")
        lines = [t for t in (self.message, self.hint) if t]
        if lines:
            f = QFont(self.font())
            f.setPointSizeF(max(9.0, self.font().pointSizeF() * 1.1))
            p.setFont(f)
            fm = p.fontMetrics()
            text = "\n".join(lines)
            w = min(area.width() - 40, max(fm.horizontalAdvance(t) for t in lines) + 28)
            h = fm.lineSpacing() * len(lines) + 14
            box = QRect(0, 0, max(40, w), h)
            if not has_pic and not self.video:
                box.moveCenter(area.center())
            else:
                box.moveCenter(QPoint(area.center().x(), area.bottom() - h // 2 - 16))
            plate = ui_color("badge_bg")
            plate.setAlpha(200)
            p.setPen(Qt.NoPen)
            p.setBrush(plate)
            p.drawRoundedRect(box, 8, 8)
            p.setPen(ui_color("badge_fg"))
            p.drawText(box, Qt.AlignCenter, text)
        if self.counter:
            self._pill(p, area, self.counter, self.font(), "right")
        if self.live:
            self._pill(p, area, "LIVE", self.font(), "left")
        if self.zoom is not None:
            self._pill(p, area, f"{round(self.zoom * 100)}%", self.font(), "bottom")
        if self.toast:
            self._pill(p, area, self.toast, self.font(), "top")
        p.end()