"""In-memory big-image gallery of the portal detail panel (v0.90 L2).

``DbGalleryOverlay`` covers its parent widget.  Images come from the caller's callbacks only
(``pixmap_for`` / ``request``): nothing here fetches, and nothing is ever written to disk.
"""
from __future__ import annotations

import logging
import warnings
import weakref
from collections.abc import Callable

import shiboken6
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from .library_lightbox import _LightboxImageStage
from .theme import studio_theme

__all__ = ["DbGalleryOverlay"]

_log = logging.getLogger("cozone.db")
_STEP_KEYS = {Qt.Key_Left: -1, Qt.Key_Right: 1}


class _GalleryStage(_LightboxImageStage):
    """The lightbox image stage without its 320px floor and with a fit <-> 1:1 double click."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(0)
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if self.has_image and event.button() == Qt.LeftButton:
            at_fit = abs(self.zoom_factor - 1.0) < 0.01
            self.set_zoom(self.fit_1to1_factor() if at_fit else 1.0)
        event.accept()


class DbGalleryOverlay(QWidget):
    """Full-cover image viewer inside ``parent``; callback driven, RAM only."""

    closed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("dbGallery")
        self.setFocusPolicy(Qt.StrongFocus)
        self._host = parent
        self._urls: list[str] = []
        self._index = 0
        self._failed: set[str] = set()
        self._requested: set[str] = set()
        self._pixmap_for: Callable[[str], QPixmap | None] | None = None
        self._request: Callable[[str], None] | None = None
        self._open = False
        self._shut = False
        self._prev_focus: weakref.ref | None = None
        self._theme_unbind: Callable[[], None] | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(6)
        top = QHBoxLayout()
        self.counter_lbl = QLabel("", self)
        self.counter_lbl.setObjectName("dbGalleryCounter")
        self.counter_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        top.addWidget(self.counter_lbl)
        top.addStretch(1)
        self.close_btn = self._button("x", "关闭大图 (Esc)", self.close_gallery)
        top.addWidget(self.close_btn)
        root.addLayout(top)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.prev_btn = self._button("chevron_left", "上一张 (←)", lambda: self.step(-1))
        self.next_btn = self._button("chevron_right", "下一张 (→)", lambda: self.step(1))
        self.stage = _GalleryStage(self)
        # the app style gives labels equal claims on spare height: the image must get all of it
        self.stage.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        row.addWidget(self.prev_btn)
        row.addWidget(self.stage, 1)
        row.addWidget(self.next_btn)
        root.addLayout(row, 1)

        self.retry_btn = QPushButton("重试", self)
        self.retry_btn.setObjectName("dbGalleryRetry")
        self.retry_btn.setAccessibleName("重新加载这张图片")
        self.retry_btn.setAutoDefault(False)
        self.retry_btn.setCursor(Qt.PointingHandCursor)
        self.retry_btn.clicked.connect(self.retry)
        self.retry_btn.installEventFilter(self)
        self.retry_btn.hide()
        root.addWidget(self.retry_btn, 0, Qt.AlignHCenter)

        self._bind_theme_signal()
        self._apply_theme()
        parent.installEventFilter(self)
        self.hide()

    def _bind_theme_signal(self) -> None:
        if self._shut or self._theme_unbind is not None or not shiboken6.isValid(self):
            return
        self_ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                try:
                    studio_theme.theme_changed.disconnect(_on_theme)
                except (RuntimeError, TypeError):
                    pass

        def _on_theme(*_args) -> None:
            view = self_ref()
            if view is None or view._shut or not shiboken6.isValid(view):
                _unbind()
                return
            view._apply_theme()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (RuntimeError, TypeError):
            pass
        self._theme_unbind = _unbind

    def _unbind_theme_signal(self) -> None:
        unbind, self._theme_unbind = self._theme_unbind, None
        if callable(unbind):
            unbind()

    def _button(self, icon: str, name: str, slot: Callable[[], object]) -> QPushButton:
        btn = QPushButton(self)
        btn.setProperty("galleryIcon", icon)
        btn.setFixedSize(34, 34)
        btn.setAutoDefault(False)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(name)
        btn.setAccessibleName(name)
        btn.clicked.connect(lambda _checked=False: slot())
        btn.installEventFilter(self)
        return btn

    # ---------------------------------------------------------------- public API
    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def current_url(self) -> str:
        return self._urls[self._index] if self._open and self._urls else ""

    def open(
        self,
        urls: list[str],
        index: int,
        pixmap_for: Callable[[str], QPixmap | None],
        request: Callable[[str], None],
    ) -> bool:
        """Show ``urls[index]`` (index is clamped); False when there is nothing to show."""
        clean = [str(u).strip() for u in urls or () if str(u or "").strip()]
        if self._shut or not clean:
            return False
        if not self._open:
            fw = QApplication.focusWidget()
            self._prev_focus = weakref.ref(fw) if fw is not None and fw is not self else None
        try:
            idx = int(index)
        except (TypeError, ValueError):
            idx = 0
        self._urls = clean
        self._index = max(0, min(len(clean) - 1, idx))
        self._pixmap_for, self._request = pixmap_for, request
        self._failed.clear()
        self._requested.clear()
        self._open = True
        self._bind_theme_signal()
        self._apply_theme()
        self.setGeometry(self._host.rect())
        self.show()
        self.raise_()
        self.setFocus(Qt.OtherFocusReason)
        self._show_current()
        return True

    def notify_loaded(self, url: str) -> None:
        self._requested.discard(url)
        self._failed.discard(url)
        if self._open and url == self.current_url and not self.stage.has_image:
            self._show_current()

    def notify_failed(self, url: str) -> None:
        self._requested.discard(url)
        if not self._open:
            return
        self._failed.add(url)
        if url == self.current_url and not self.stage.has_image:
            self._show_current()

    def step(self, delta: int) -> None:
        target = self._index + int(delta)
        if self._open and 0 <= target < len(self._urls):
            self._index = target
            self._show_current()

    def retry(self) -> None:
        if not self._open:
            return
        self._failed.discard(self.current_url)
        self._requested.discard(self.current_url)
        self.setFocus(Qt.OtherFocusReason)  # the retry button is about to hide
        self._show_current()

    def close_gallery(self) -> None:
        if not self._open:
            return
        self._open = False
        self._drop()
        self.hide()
        ref, self._prev_focus = self._prev_focus, None
        prev = ref() if ref is not None else None
        if prev is not None and shiboken6.isValid(prev) and prev.isVisible():
            prev.setFocus(Qt.OtherFocusReason)
        self.closed.emit()

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        was_open, self._open = self._open, False
        self._drop()
        self._prev_focus = None
        self._unbind_theme_signal()
        if shiboken6.isValid(self._host):
            self._host.removeEventFilter(self)
        self.hide()
        if was_open:
            self.closed.emit()

    # ---------------------------------------------------------------- internals
    def _drop(self) -> None:
        self.stage.setPixmap(QPixmap())
        self._urls = []
        self._index = 0
        self._failed.clear()
        self._requested.clear()
        self._pixmap_for = self._request = None

    def _lookup(self, url: str) -> QPixmap | None:
        try:
            pix = self._pixmap_for(url) if self._pixmap_for is not None else None
        except Exception as exc:  # noqa: BLE001 - a broken callback must be a visible failure
            _log.warning("[gallery] pixmap_for failed: %s", type(exc).__name__)
            self._failed.add(url)
            return None
        return pix if pix is not None and not pix.isNull() else None

    def _ask(self, url: str) -> None:
        if self._request is None or url in self._requested or url in self._failed:
            return
        self._requested.add(url)
        try:
            self._request(url)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[gallery] request failed: %s", type(exc).__name__)
            self._requested.discard(url)
            self._failed.add(url)

    def _show_current(self) -> None:
        url = self.current_url
        if not url:
            return
        pix = self._lookup(url)
        if pix is None:
            self._ask(url)
            if self.current_url != url:
                return
            if url not in self._failed:
                pix = self._lookup(url)  # request() may have answered synchronously
        failed = pix is None and url in self._failed
        if pix is not None:
            self._failed.discard(url)
            self.stage.set_source_pixmap(pix)
        else:
            self.stage.setPixmap(QPixmap())
            self.stage.setText("图片加载失败" if failed else "正在加载图片…")
        n = len(self._urls)
        self.counter_lbl.setText(f"{self._index + 1} / {n}")
        self.retry_btn.setVisible(failed)
        for btn, enabled in ((self.prev_btn, self._index > 0), (self.next_btn, self._index < n - 1)):
            if not enabled and btn.hasFocus():
                self.setFocus(Qt.OtherFocusReason)
            btn.setEnabled(enabled)
        # neighbours after this event: a synchronous request() must not recurse into this paint
        QTimer.singleShot(0, self, self._prefetch)

    def _prefetch(self) -> None:
        for i in (self._index + 1, self._index - 1):
            if self._open and 0 <= i < len(self._urls) and self._lookup(self._urls[i]) is None:
                self._ask(self._urls[i])

    def _apply_theme(self, *_args) -> None:
        if self._shut or not shiboken6.isValid(self):
            return
        # Image stage ground is dark in every theme (bg in dark, text in light),
        # so foreground/accent/chrome are resolved purely from active theme tokens.
        fg_role = "text" if studio_theme.is_dark else "accent_fg"
        fg_tok = studio_theme.token(fg_role)
        fg_col = studio_theme.color(fg_role)
        accent_tok = studio_theme.token("accent" if studio_theme.is_dark else "surface")
        btn_bg_col = studio_theme.color("card2" if studio_theme.is_dark else "text")
        btn_bg_alpha = 204 if studio_theme.is_dark else 212
        border_alpha = 64 if studio_theme.is_dark else 76
        disabled_alpha = 24 if studio_theme.is_dark else 30
        for btn in (self.prev_btn, self.next_btn, self.close_btn):
            if shiboken6.isValid(btn):
                btn.setIcon(studio_theme.icon(str(btn.property("galleryIcon")), role=fg_role, size=16))
        self.setStyleSheet(
            f"QLabel {{ color: {fg_tok}; background: transparent; border: none; font-size: 13px; }}"
            f"QPushButton {{ color: {fg_tok};"
            f" background: rgba({btn_bg_col.red()},{btn_bg_col.green()},{btn_bg_col.blue()},{btn_bg_alpha});"
            f" padding: 0px;"
            f" border: 1px solid rgba({fg_col.red()},{fg_col.green()},{fg_col.blue()},{border_alpha});"
            " border-radius: 8px; }"
            "QPushButton#dbGalleryRetry { padding: 7px 18px; }"
            f"QPushButton:hover, QPushButton:focus {{ border-color: {accent_tok}; }}"
            f"QPushButton:disabled {{ border-color: rgba({fg_col.red()},{fg_col.green()},{fg_col.blue()},{disabled_alpha});"
            " background: transparent; }"
        )
        self.update()

    # ---------------------------------------------------------------- events
    def _handle_key(self, event) -> bool:
        if event.key() == Qt.Key_Escape:
            self.close_gallery()
        elif event.key() in _STEP_KEYS:
            self.step(_STEP_KEYS[event.key()])
        else:
            return False
        event.accept()
        return True

    def event(self, e) -> bool:
        etype = e.type()
        if etype == QEvent.DeferredDelete:
            self._unbind_theme_signal()
        # window-level QShortcuts (Esc, arrows) must not fire behind the open gallery
        if etype == QEvent.ShortcutOverride and self._open:
            if e.key() == Qt.Key_Escape or e.key() in _STEP_KEYS:
                e.accept()
                return True
        return super().event(e)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._unbind_theme_signal()
        if self._open:
            self.close_gallery()
        super().closeEvent(event)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        etype = event.type()
        if obj is self._host:
            if etype == QEvent.Resize and self._open:
                self.setGeometry(self._host.rect())
        elif etype == QEvent.KeyPress and self._open and self._handle_key(event):
            return True  # QPushButton would turn the arrows into focus moves
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if not self._handle_key(event):
            super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.accept()  # never scroll the page behind

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        col = studio_theme.color("bg") if studio_theme.is_dark else studio_theme.color("text")
        col.setAlpha(240)
        p.fillRect(self.rect(), col)
        p.end()
