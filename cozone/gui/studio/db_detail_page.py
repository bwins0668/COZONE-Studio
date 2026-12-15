"""The DB detail side panel (v0.90, plan E): one movie next to the poster wall, or on the full page.

    dbDetailTopBar     番号 · 上一部 / 下一部 / 放大 / 关闭
    dbDetailScroll     dbDetailHeader  封面 + 标题 + 一行元数据
                       dbDetailGallery 预览图横条
                       fold sections:  dbDetailMeta 影片信息 / dbDetailMagnets 磁力链接 /
                                       dbDetailReviews 评论 / dbDetailLists 相关片单 /
                                       dbDetailRelated 相关推荐 (+ dbDetailActorMovies TA 还出演过)
    dbDetailActions    在线播放 / 预告片 / 想看 / 看过 (fixed at the bottom)

Client seam (duck-typed, dicts or attr objects):

    client.movie_detail(movie_id) -> detail        (dict or object; rich fields, all optional)
    client.movie_reviews(movie_id, page=1, limit=20) -> list[Review]   (username, content, score,
        likes_count, created_at, status_title)
    client.movie_magnets(movie_id) -> list[Magnet]  (name, hash, size(MiB), cnsub, hd, files_count,
        created_at, magnet_uri; pikpak_url optional)
    client.related_lists(movie_id) -> list[RelatedList]  (id, name, movies_count, views_count)

Loading is lazy: the detail first; magnets, reviews and related lists only once their section is
unfolded (magnets are unfolded by default).  An ``UNAUTHENTICATED``-shaped error becomes the 登录提示.
Reviews use paging: a full page (``len == limit``) means 加载更多.  Images stay in memory.

States: ``page.state`` is "loading" | "error" | "content"; ``page.error_kind`` is
"unauth" | "empty" | "error" | "".  ``reload()`` re-runs the load, ``shutdown()`` releases everything.
"""
from __future__ import annotations

import logging
from pathlib import Path
import weakref
from collections.abc import Callable

from PySide6.QtCore import QAbstractAnimation, QObject, QRectF, SIGNAL, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..qthreads import FnWorker, release
from .db_detail_sections import (
    ClickableFrame,
    ClickableLabel,
    CoverLabel,
    DetailToastPill,
    ElidedLabel,
    FoldSection,
    LOCAL_CACHE_BADGE_TEXT,
    MemImages,
    as_float as _as_float,
    as_int as _as_int,
    ensure_wcag_fg,
    err_kind as _err_kind,
    err_text as _err_text,
    extract_clean_movie_code,
    field as _field,
    fmt_score,
    fmt_size as _fmt_size,
    fmt_stars as _fmt_stars,
    fmt_time as _fmt_time,
    img_large as _img_large,
    img_url as _img_url,
    names as _names,
    normalize_detail as _normalize_detail,
    plain as _plain,
)
from .motion import ShimmerSkeleton, motion_enabled
from .theme import studio_theme
from .widgets import FlowLayout, PillSegment

try:
    from ...core.db_diag import log_step
except ImportError:  # pragma: no cover - diagnostics are optional
    def log_step(chain, step, ok=True, detail=""):  # type: ignore[misc]
        return None

_log = logging.getLogger(__name__)

__all__ = ["DbDetailPage", "DbDetailPanel", "REVIEW_PAGE_SIZE", "STATUS_WANT_WATCH", "STATUS_WATCHED"]

REVIEW_PAGE_SIZE = 20
STATUS_WANT_WATCH = "want_watch"
STATUS_WATCHED = "watched"

_ERR_UNAUTH_TEXT = "未登录或会话已过期，请登录"
_BIG_LOADING_TEXT = "正在加载大图…"
_COVER_W, _COVER_H = 760, 480
_CONTENT_MAX_W = 1120
_MAGNET_INITIAL_CAP = 30
_SORTS = (("", "默认排序"), ("desc", "大小 ↓"), ("asc", "大小 ↑"))
_CROSS_SEARCH_TIP = "在聚合视频中按番号检索直连正片"


class _DbDetailShimmerSkeleton(ShimmerSkeleton):
    """Animated detail-layout shimmer placeholder (0% idle CPU when hidden)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 4) -> None:
        super().__init__(parent, rows=rows, card_height=46)
        self.setObjectName("dbDetailSkeletonShimmer")
        self.setMinimumHeight(220)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def is_animating(self) -> bool:
        clock_active = bool(self._clock_binding is not None and self._clock_binding.active)
        anim_running = bool(self._anim.state() == QAbstractAnimation.Running)
        return clock_active or anim_running

    def shutdown(self) -> None:
        binding = getattr(self, "_clock_binding", None)
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
            self._clock_binding = None
        try:
            if self._anim.state() == QAbstractAnimation.Running:
                self._anim.stop()
        except RuntimeError:
            pass
        self.hide()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = float(self.width())
        h = float(self.height())
        if w < 80.0 or h < 80.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        card_col = studio_theme.color("card")
        block_col = studio_theme.color("card2")
        border_col = studio_theme.color("border")
        hi_col = QColor(studio_theme.color("text" if studio_theme.is_dark else "surface"))
        hi_col.setAlpha(24 if studio_theme.is_dark else 116)
        animate_shimmer = motion_enabled(self)

        avail_w = max(100.0, w - 4.0)
        cover_h = min(196.0, max(116.0, round(min(avail_w, 460.0) * 0.44)))
        cover_r = QRectF(2.0, 4.0, avail_w, cover_h).adjusted(0.5, 0.5, -0.5, -0.5)
        title_r = QRectF(2.0, cover_r.bottom() + 12.0, avail_w * 0.78, 16.0)
        meta_r = QRectF(2.0, title_r.bottom() + 8.0, avail_w * 0.54, 11.0)

        p.setBrush(block_col)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(cover_r, 10.0, 10.0)

        p.setPen(Qt.NoPen)
        p.setBrush(block_col)
        p.drawRoundedRect(title_r, 5.0, 5.0)
        p.drawRoundedRect(meta_r, 4.5, 4.5)

        shapes: list[tuple[QRectF, float]] = [
            (cover_r, 10.0),
            (title_r, 5.0),
            (meta_r, 4.5),
        ]

        y = meta_r.bottom() + 16.0
        for idx in range(self._rows):
            if y + 36.0 > h:
                break
            row_r = QRectF(2.0, y, avail_w, float(self._card_h)).adjusted(0.5, 0.5, -0.5, -0.5)
            p.setBrush(card_col)
            p.setPen(QPen(border_col, 1.0))
            p.drawRoundedRect(row_r, 8.0, 8.0)

            bar1_w = max(56.0, (avail_w - 32.0) * (0.48 - (idx % 3) * 0.08))
            bar2_w = max(44.0, (avail_w - 32.0) * (0.28 + (idx % 2) * 0.12))
            bar1 = QRectF(row_r.left() + 14.0, row_r.top() + 11.0, bar1_w, 11.0)
            bar2 = QRectF(row_r.left() + 14.0, row_r.top() + 27.0, bar2_w, 8.5)
            p.setPen(Qt.NoPen)
            p.setBrush(block_col)
            p.drawRoundedRect(bar1, 4.5, 4.5)
            p.drawRoundedRect(bar2, 4.0, 4.0)
            shapes.append((bar1, 4.5))
            shapes.append((bar2, 4.0))
            y += float(self._card_h) + 8.0

        if animate_shimmer:
            cx = 2.0 + self._phase * avail_w
            span = max(64.0, avail_w * 0.32)
            grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
            trans = QColor(hi_col)
            trans.setAlpha(0)
            grad.setColorAt(0.0, trans)
            grad.setColorAt(0.5, hi_col)
            grad.setColorAt(1.0, trans)
            p.setPen(Qt.NoPen)
            p.setBrush(grad)
            for rect_item, rad in shapes:
                p.drawRoundedRect(rect_item, rad, rad)

        p.end()


class DbDetailPage(QWidget):
    """The detail panel — see the module docstring for the client seam and the layout."""

    request_play = Signal(object)          # movie_id
    request_enqueue = Signal(object)       # movie_id
    review_action = Signal(object, str)    # movie_id, "want_watch" | "watched"
    request_preview = Signal(str)          # preview_video_url
    request_login = Signal()
    request_movie = Signal(str)            # movie id of a related card
    request_prev = Signal()
    request_next = Signal()
    request_expand = Signal(bool)          # wanted: full page or side panel
    request_close = Signal()
    request_send_magnet = Signal(str)      # magnet uri; the controller asks for confirmation
    request_cross_portal_search = Signal(str)  # clean catalog code (e.g. "DEMO-101")
    detail_loaded = Signal(object, object) # (movie_id, raw_detail_payload)
    context_changed = Signal()             # context_snapshot() has new content
    copy_toast_shown = Signal(str)         # toast copy text for copy/link confirmations

    _SECTION_ORDER = (
        "dbDetailHeader", "dbDetailGallery", "dbDetailMeta", "dbDetailMagnets",
        "dbDetailReviews", "dbDetailLists", "dbDetailRelated",
    )

    def __init__(self, client, movie_id, parent: QWidget | None = None, *, item=None,
                 image_fetcher: Callable[[str], bytes] | None = None,
                 load_ui: bool = True,
                 cached_path: str | Path | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dbDetailPage")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setMinimumSize(360, 240)
        self.setFocusPolicy(Qt.StrongFocus)
        self.client = client
        self.movie_id = movie_id
        self.item = item
        self._load_ui = bool(load_ui)

        self._closed = False
        self.state = "loading"             # "loading" | "error" | "content"
        self.error_kind = ""               # "unauth" | "empty" | "error" | ""
        self._detail: dict | object | None = None
        self._raw_detail: object | None = None
        self._number = ""
        self._title = ""
        self._preview_video_url = ""
        self._preview_urls: list[str] = []    # thumbs
        self._large_urls: list[str] = []      # big images, same order
        self._load_gen = 0
        self._loaded_sections: set[str] = set()
        self._can_play = True
        self._play_busy = False
        self._local_cache_path = ""
        self._full = False
        self._meta_keys: list[QLabel] = []
        self._copy_restore_timers: list[QTimer] = []
        self._reviews: list = []
        self._review_page = 0
        self._review_has_more = False
        self._review_loading = False
        self._magnets: list = []
        self._magnet_sort = 0
        self._magnets_expanded = False
        self._lists: list = []
        self._related: list = []
        self._actor_movies: list = []
        self._img_bindings: list = []       # (widget, url, w, h): refreshed when the image lands
        self._cover_url = ""
        self._workers: list[FnWorker] = []
        self._gallery = None
        self._pending_url = ""

        self._images = MemImages(image_fetcher, self)
        self._images.loaded.connect(self._on_image_loaded)
        self._images.failed.connect(self._on_image_failed)

        self._build_ui()
        self._bind_theme()
        self._apply_qss()
        if cached_path is not None:
            self.set_local_cache_path(cached_path)
        if self._load_ui:
            self._reload()
        else:
            self._set_state("loading")

    # ── public API ──
    def current_movie_code(self) -> str:
        """Return the clean uppercase catalog code (e.g. ``DEMO-101``) of the open movie."""
        return extract_clean_movie_code(
            self._detail,
            self.item,
            fallback_number=self._number or self._number_label.text(),
        )
    def reload(self) -> None:
        self._reload()

    def show_notice(self, text: str, level: str = "info") -> None:
        """A visible line at the top of the panel in every state; empty text hides it."""
        clean = str(text or "").strip()
        self._notice.setText(clean)
        self._notice.setProperty("level", level if level in ("info", "warn", "err") else "info")
        self._notice.style().unpolish(self._notice)
        self._notice.style().polish(self._notice)
        self._notice.setVisible(bool(clean))

    def set_play_busy(self, busy: bool) -> None:
        self._play_busy = bool(busy)
        self._sync_play_btn()

    @property
    def local_cache_path(self) -> str:
        return self._local_cache_path

    @property
    def is_locally_cached(self) -> bool:
        return bool(self._local_cache_path)

    def set_local_cache_path(self, path: str | Path | None) -> bool:
        """Show or hide the instant local-cache badge when a verified cached video exists."""
        raw = str(path or "").strip()
        resolved = ""
        if raw:
            try:
                p = Path(raw)
                if p.is_file() and p.stat().st_size > 0:
                    resolved = str(p)
            except OSError:
                resolved = ""
        self._local_cache_path = resolved
        if hasattr(self, "_cache_badge"):
            self._cache_badge.setVisible(bool(resolved))
        self._sync_play_btn()
        return bool(resolved)

    def flash_copy_toast(self, text: str, *, level: str = "ok") -> None:
        """Show a non-blocking copy confirmation toast anchored over the detail panel."""
        if self._closed or not hasattr(self, "_toast"):
            return
        self._toast.flash(text, level=level)
        if self._toast.last_message:
            self.copy_toast_shown.emit(self._toast.last_message)

    def set_nav_enabled(self, prev: bool, next: bool) -> None:  # noqa: A002 - the agreed seam
        self._prev_btn.setEnabled(bool(prev))
        self._next_btn.setEnabled(bool(next))

    def set_expanded_mode(self, full: bool) -> None:
        """Side panel or full page: only the look (the caller resizes); nothing is emitted."""
        self._full = bool(full)
        self._expand_btn.setToolTip("还原为侧栏" if self._full else "放大为整页")
        self._expand_btn.setAccessibleName(self._expand_btn.toolTip())
        self._expand_btn.setProperty("on", self._full)
        self._expand_btn.style().unpolish(self._expand_btn)
        self._expand_btn.style().polish(self._expand_btn)
        self._header_box.setDirection(QBoxLayout.LeftToRight if self._full else QBoxLayout.TopToBottom)
        self._cover_label.setMaximumWidth(520 if self._full else 16777215)
        self._play_btn.setMaximumWidth(320 if self._full else 16777215)
        self._actions_h.setStretch(self._actions_h.count() - 1, 1 if self._full else 0)
        m = 32 if self._full else 18
        self._inner_lay.setContentsMargins(m, 4, m, 18)

    @property
    def expanded_mode(self) -> bool:
        return self._full

    def section(self, key: str) -> FoldSection:
        return self._folds[key]

    def set_section_expanded(self, key: str, on: bool, *, animate: bool = True) -> None:
        self._folds[key].set_expanded(on, animate=animate)

    def context_snapshot(self) -> dict:
        """What the player window may show beside the video; only what is already loaded."""
        return {
            "reviews": tuple(self._reviews),
            "magnets": tuple(self._magnets),
            "preview_urls": tuple(self._preview_urls),
            "pixmap_for": self._images.any_pixmap,
        }

    def consume_escape(self) -> bool:
        """True when Esc closed something inside the panel (the big-image gallery)."""
        if self._gallery_open():
            self._gallery.close_gallery()
            return True
        if self._pending_url:
            self._pending_url = ""
            self._clear_loading_notice()
            return True
        return False

    def close_gallery(self) -> None:
        """Close any open big-image gallery overlay and clear pending image loads."""
        self._pending_url = ""
        self._clear_loading_notice()
        if self._gallery_open():
            try:
                self._gallery.close_gallery()
            except RuntimeError:
                pass

    def on_leave(self) -> None:
        """Called when the hosting section is left so overlays never linger."""
        self.close_gallery()

    def shutdown(self) -> None:
        """Cancel every worker and let the panel go (call before dropping the widget)."""
        self._closed = True
        self._raw_detail = None
        timers, self._copy_restore_timers = self._copy_restore_timers, []
        for tmr in timers:
            try:
                tmr.stop()
                tmr.deleteLater()
            except RuntimeError:
                pass
        toast = getattr(self, "_toast", None)
        if toast is not None:
            toast.shutdown()
        self._drop_workers()
        self._images.shutdown()
        skel = getattr(self, "loading_skeleton", None)
        if skel is not None:
            skel.shutdown()
        if self._unbind_theme is not None:
            self._unbind_theme()
            self._unbind_theme = None
        g, self._gallery = self._gallery, None
        if g is not None:
            try:
                g.shutdown()
                g.deleteLater()
            except RuntimeError:
                pass

    def closeEvent(self, e) -> None:  # noqa: N802 - Qt override
        self.shutdown()
        super().closeEvent(e)

    def keyPressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if e.key() == Qt.Key_Escape and self.consume_escape():
            e.accept()
            return
        super().keyPressEvent(e)

    def resizeEvent(self, e) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(e)
        toast = getattr(self, "_toast", None)
        if toast is not None and toast.isVisible():
            toast.place()

    # ── UI construction ──
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_topbar())
        self._notice = _plain("", "dbDetailNotice", wrap=True)
        self._notice.hide()
        root.addWidget(self._notice)
        # loading / error / content: the stack is outside the scroll area, so the error and the
        # skeleton always fill the visible panel whatever the content's height is
        self._stack = QStackedWidget(self)
        self._stack.setObjectName("dbDetailStack")
        self._stack.addWidget(self._build_skeleton())
        self._stack.addWidget(self._build_error())
        scroll = QScrollArea()
        scroll.setObjectName("dbDetailScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("dbDetailRoot")
        lay = self._inner_lay = QHBoxLayout(inner)
        lay.setContentsMargins(18, 4, 18, 18)
        lay.setSpacing(0)
        lay.addStretch(1)
        content = self._build_content()
        content.setMaximumWidth(_CONTENT_MAX_W)
        lay.addWidget(content, 10000)
        lay.addStretch(1)
        scroll.setWidget(inner)
        self._scroll = scroll
        self._stack.addWidget(scroll)
        root.addWidget(self._stack, 1)
        root.addWidget(self._build_actions())
        self._toast = DetailToastPill(self)

    def _icon_btn(self, name: str, tip: str, signal) -> QPushButton:
        b = QPushButton()
        b.setObjectName(name)
        b.setFixedSize(32, 32)
        b.setIconSize(QSize(15, 15))
        b.setCursor(Qt.PointingHandCursor)
        b.setToolTip(tip)
        b.setAccessibleName(tip)
        b.setAutoDefault(False)
        b.clicked.connect(lambda: signal())
        return b

    def _build_topbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("dbDetailTopBar")
        bar.setFixedHeight(46)
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 0, 10, 0)
        h.setSpacing(4)
        self._back_btn = QPushButton("← 返回", bar)
        self._back_btn.setObjectName("dbDetailBackBtn")
        self._back_btn.setFixedHeight(28)
        self._back_btn.setCursor(Qt.PointingHandCursor)
        self._back_btn.setToolTip("返回列表")
        self._back_btn.setAccessibleName("返回列表")
        self._back_btn.setAutoDefault(False)
        h.addWidget(self._back_btn)
        self._number_label = ElidedLabel("", "dbDetailNumber")
        self._number_label.clicked.connect(self._copy_movie_number)
        hint = str(_field(self.item, "title") or "").strip()
        first_tok = hint.split(" ")[0] if hint else ""
        if "javdb" in first_tok.lower():
            first_tok = next((tok for tok in hint.split() if "javdb" not in tok.lower()), "")
        self._number_label.setText(first_tok)
        h.addWidget(self._number_label, 1)
        self._prev_btn = self._icon_btn("dbDetailPrevBtn", "上一部", self.request_prev.emit)
        self._next_btn = self._icon_btn("dbDetailNextBtn", "下一部", self.request_next.emit)
        self._expand_btn = self._icon_btn("dbDetailExpandBtn", "放大为整页",
                                          lambda: self.request_expand.emit(not self._full))
        self._close_btn = self._icon_btn("dbDetailCloseBtn", "关闭（Esc）", self.request_close.emit)
        self._back_btn.clicked.connect(self._close_btn.click)
        for b in (self._prev_btn, self._next_btn, self._expand_btn, self._close_btn):
            h.addWidget(b)
        self.set_nav_enabled(False, False)
        return bar

    def _build_skeleton(self) -> QWidget:
        w = QWidget()
        w.setObjectName("dbDetailSkeleton")
        v = QVBoxLayout(w)
        v.setContentsMargins(18, 14, 18, 18)
        v.setSpacing(10)
        lbl = QLabel("正在加载详情…")
        lbl.setObjectName("dbDetailSkeletonText")
        lbl.setTextFormat(Qt.PlainText)
        lbl.setAlignment(Qt.AlignCenter)
        v.addWidget(lbl)
        self.loading_skeleton = _DbDetailShimmerSkeleton(w, rows=4)
        v.addWidget(self.loading_skeleton, 1)
        return w

    def _build_error(self) -> QWidget:
        w = QWidget()
        w.setObjectName("dbDetailError")
        v = QVBoxLayout(w)
        v.setContentsMargins(18, 0, 18, 0)
        v.setSpacing(10)
        v.addStretch(1)
        self._error_icon = QLabel()
        self._error_icon.setObjectName("dbDetailErrorIcon")
        self._error_icon.setFixedSize(36, 36)
        self._error_icon.setAlignment(Qt.AlignCenter)
        v.addWidget(self._error_icon, 0, Qt.AlignCenter)
        self._error_text = QLabel("")
        self._error_text.setObjectName("dbDetailErrorText")
        self._error_text.setWordWrap(True)
        self._error_text.setTextFormat(Qt.PlainText)
        self._error_text.setAlignment(Qt.AlignCenter)
        v.addWidget(self._error_text)
        self._retry_btn = QPushButton("重新加载")
        self._retry_btn.setObjectName("dbDetailRetryBtn")
        self._retry_btn.clicked.connect(self._reload)
        wrap = QHBoxLayout()
        wrap.addStretch(1)
        self._login_btn = QPushButton("登录账号")
        self._login_btn.setObjectName("dbDetailLoginBtn")
        self._login_btn.setCursor(Qt.PointingHandCursor)
        self._login_btn.clicked.connect(lambda: self.request_login.emit())
        self._login_btn.hide()
        wrap.addWidget(self._login_btn)
        wrap.addWidget(self._retry_btn)
        wrap.addStretch(1)
        v.addLayout(wrap)
        v.addStretch(2)
        return w

    def _build_content(self) -> QWidget:
        self._content = QWidget()
        self._content.setObjectName("dbDetailContent")
        lay = self._content_layout = QVBoxLayout(self._content)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self._folds: dict[str, FoldSection] = {}
        lay.addWidget(self._build_header())
        lay.addWidget(self._build_gallery())
        for key, title, name, build in (
            ("meta", "影片信息", "dbDetailMeta", self._build_meta),
            ("magnets", "磁力链接", "dbDetailMagnets", self._build_magnets),
            ("reviews", "评论", "dbDetailReviews", self._build_reviews),
            ("lists", "相关片单", "dbDetailLists", self._build_lists),
            ("related", "相关推荐", "dbDetailRelated", self._build_related),
        ):
            sec = FoldSection(key, title, name)
            self._folds[key] = sec
            build(sec.body_layout)
            sec.toggled.connect(self._on_fold_toggled)
            lay.addWidget(sec)
        lay.addStretch(1)
        return self._content

    # 封面 + 标题 + 一行元数据
    def _build_header(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("dbDetailHeader")
        box = self._header_box = QBoxLayout(QBoxLayout.TopToBottom, frame)
        box.setContentsMargins(0, 0, 0, 12)
        box.setSpacing(12)
        self._cover_label = CoverLabel()
        self._cover_label.clicked.connect(self._on_cover_clicked)
        self._cover_label.setObjectName("dbDetailCover")
        box.addWidget(self._cover_label, 1)
        texts = QWidget()
        texts.setObjectName("dbDetailHeadline")
        v = QVBoxLayout(texts)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        self._title_label = _plain("", "dbDetailTitle", wrap=True)
        v.addWidget(self._title_label)
        self._meta_line = _plain("", "dbDetailMetaLine", wrap=True)
        v.addWidget(self._meta_line)
        badge_row = QHBoxLayout()
        badge_row.setContentsMargins(0, 0, 0, 0)
        badge_row.setSpacing(6)
        self._cache_badge = ClickableLabel(LOCAL_CACHE_BADGE_TEXT)
        self._cache_badge.setObjectName("dbDetailCacheBadge")
        self._cache_badge.setTextFormat(Qt.PlainText)
        self._cache_badge.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self._cache_badge.setCursor(Qt.PointingHandCursor)
        self._cache_badge.setToolTip("已缓存本地，可直接播放")
        self._cache_badge.setAccessibleName("已本地缓存，可直接播放")
        self._cache_badge.clicked.connect(lambda: self.request_play.emit(self.movie_id))
        self._cache_badge.hide()
        self.local_cache_badge = self._cache_badge
        badge_row.addWidget(self._cache_badge)
        badge_row.addStretch(1)
        v.addLayout(badge_row)
        v.addStretch(1)
        box.addWidget(texts, 1)
        return frame

    def _build_gallery(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("dbDetailGallery")
        v = QVBoxLayout(frame)
        v.setContentsMargins(0, 0, 0, 8)
        self._gallery_scroll = self._build_strip("dbDetailGallery", 112)
        v.addWidget(self._gallery_scroll)
        self._gallery_frame = frame
        return frame

    def _build_meta(self, lay: QVBoxLayout) -> None:
        table = QFrame()
        table.setObjectName("dbDetailMetaTable")
        tv = QVBoxLayout(table)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(6)
        self._meta_rows: list[tuple[QWidget, QLabel]] = []
        for title, name in (
            ("发布日期", "dbDetailRelease"), ("时长", "dbDetailDuration"), ("评分", "dbDetailScore"),
            ("导演", "dbDetailDirector"), ("片商", "dbDetailMaker"), ("发行", "dbDetailPublisher"),
            ("系列", "dbDetailSeries"), ("演员", "dbDetailActors"),
        ):
            tv.addWidget(self._meta_row(title, _plain("", name, wrap=True)))
        tags_host = QWidget()
        tags_host.setObjectName("dbDetailTagsHost")
        self._tags_flow = FlowLayout(tags_host, 0, 6)
        self._tags_host = tags_host
        self._tags_row = self._key_row("标签", tags_host)
        tv.addWidget(self._tags_row)
        tv.addWidget(self._meta_row("简介", _plain("", "dbDetailSummary", wrap=True)))
        lay.addWidget(table)

    def _meta_row(self, title: str, val: QLabel) -> QWidget:
        row = self._key_row(title, val)
        self._meta_rows.append((row, val))
        return row

    def _key_row(self, title: str, val: QWidget) -> QWidget:
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        key = QLabel(title)
        key.setObjectName("dbDetailKey")
        key.setFixedWidth(60)
        self._meta_keys.append(key)
        h.addWidget(key, 0, Qt.AlignTop)
        h.addWidget(val, 1)
        return row

    def _list_host(self, lay: QVBoxLayout, name: str, spacing: int) -> QVBoxLayout:
        host = QWidget()
        host.setObjectName(name)
        v = QVBoxLayout(host)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(spacing)
        lay.addWidget(host)
        return v

    def _status_row(self, lay: QVBoxLayout, key: str, msg_name: str) -> tuple[QLabel, QPushButton]:
        """The section's message line plus the button that gets out of an error (重试 / 登录账号)."""
        msg = _plain("", msg_name, wrap=True)
        msg.hide()
        lay.addWidget(msg)
        btn = QPushButton("重试")
        btn.setObjectName("dbDetailSectionRetryBtn")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setProperty("login", False)
        btn.clicked.connect(lambda: self.request_login.emit() if btn.property("login")
                            else self._load_section(key))
        btn.hide()
        lay.addWidget(btn, 0, Qt.AlignLeft)
        return msg, btn

    def _build_magnets(self, lay: QVBoxLayout) -> None:
        bar = QWidget()
        bar.setObjectName("dbDetailMagnetBar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        self._magnet_filter = PillSegment([("all", "全部"), ("cnsub", "中字"), ("hd", "高清")], bar)
        self._magnet_filter.changed.connect(self._on_magnet_filter_changed)
        h.addWidget(self._magnet_filter)
        h.addStretch(1)
        self._magnet_sort_btn = QPushButton(_SORTS[0][1])
        self._magnet_sort_btn.setObjectName("dbDetailMagnetSortBtn")
        self._magnet_sort_btn.setCursor(Qt.PointingHandCursor)
        self._magnet_sort_btn.clicked.connect(self._cycle_magnet_sort)
        h.addWidget(self._magnet_sort_btn)
        bar.hide()
        self._magnet_bar = bar
        lay.addWidget(bar)
        self._magnets_v = self._list_host(lay, "dbDetailMagnetsList", 0)
        self._magnets_msg, self._magnets_retry = self._status_row(lay, "magnets", "dbDetailMagnetsMsg")
        self._magnets_more_btn = QPushButton("")
        self._magnets_more_btn.setObjectName("dbDetailMagnetsMoreBtn")
        self._magnets_more_btn.setCursor(Qt.PointingHandCursor)
        self._magnets_more_btn.setAutoDefault(False)
        self._magnets_more_btn.clicked.connect(self._expand_all_magnets)
        self._magnets_more_btn.hide()
        lay.addWidget(self._magnets_more_btn, 0, Qt.AlignLeft)

    def _build_reviews(self, lay: QVBoxLayout) -> None:
        self._reviews_v = self._list_host(lay, "dbDetailReviewsList", 0)
        self._reviews_msg, self._reviews_retry = self._status_row(lay, "reviews", "dbDetailReviewsMsg")
        self._more_btn = QPushButton("加载更多评论")
        self._more_btn.setObjectName("dbDetailMoreBtn")
        self._more_btn.setCursor(Qt.PointingHandCursor)
        self._more_btn.clicked.connect(self._load_more_reviews)
        self._more_btn.hide()
        lay.addWidget(self._more_btn, 0, Qt.AlignLeft)

    def _build_lists(self, lay: QVBoxLayout) -> None:
        self._lists_v = self._list_host(lay, "dbDetailListsList", 0)
        self._lists_msg, self._lists_retry = self._status_row(lay, "lists", "dbDetailListsMsg")

    def _build_related(self, lay: QVBoxLayout) -> None:
        self._related_scroll = self._build_strip("dbDetailRelated", 156)
        lay.addWidget(self._related_scroll)
        self._related_msg = _plain("暂无相关推荐", "dbDetailRelatedMsg", wrap=True)
        lay.addWidget(self._related_msg)
        frame = QFrame()
        frame.setObjectName("dbDetailActorMovies")
        v = QVBoxLayout(frame)
        v.setContentsMargins(0, 6, 0, 0)
        v.setSpacing(8)
        t = QLabel("TA 还出演过")
        t.setObjectName("dbDetailSectionTitle")
        v.addWidget(t)
        self._actor_scroll = self._build_strip("dbDetailActor", 156)
        v.addWidget(self._actor_scroll)
        self._actor_frame = frame
        lay.addWidget(frame)

    def _build_strip(self, scroll_name: str, height: int) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setObjectName(f"{scroll_name}Scroll")
        scroll.setWidgetResizable(True)     # the inner widget follows its cards
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFixedHeight(height)
        scroll.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        inner = QWidget()
        inner.setObjectName("dbDetailStripInner")
        h = QHBoxLayout(inner)
        h.setContentsMargins(0, 0, 8, 0)
        h.setSpacing(10)
        h.addStretch(1)
        scroll.setWidget(inner)
        return scroll

    # the fixed bottom bar (2-tier hierarchy: primary play row + secondary/tertiary actions; fits 360px cleanly)
    def _build_actions(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("dbDetailActions")
        v = QVBoxLayout(frame)
        v.setContentsMargins(14, 10, 14, 12)
        v.setSpacing(6)
        self._play_hint = _plain("", "dbDetailPlayHint", wrap=True)
        self._play_hint.hide()
        v.addWidget(self._play_hint)

        def button(text: str, name: str, slot, *, height: int = 32) -> QPushButton:
            b = QPushButton(text)
            b.setObjectName(name)
            b.setCursor(Qt.PointingHandCursor)
            b.setAutoDefault(False)
            b.setFixedHeight(height)
            b.clicked.connect(lambda: slot())
            return b

        # Row 1: Primary playback CTA + optional preview CTA
        h = QHBoxLayout()
        h.setSpacing(8)
        self._play_btn = button(
            "在线播放", "dbDetailPlayBtn", lambda: self.request_play.emit(self.movie_id), height=36
        )
        self._play_btn.setIconSize(QSize(13, 13))
        h.addWidget(self._play_btn, 1)
        self._preview_btn = button(
            "预告片", "dbDetailPreviewBtn",
            lambda: self._preview_video_url and self.request_preview.emit(self._preview_video_url),
            height=36,
        )
        h.addWidget(self._preview_btn)
        h.addStretch(0)
        self._actions_h = h
        v.addLayout(h)

        # Row 2: Secondary queue + cross-portal search actions + tertiary ghost watch-status toggles
        h2 = QHBoxLayout()
        h2.setSpacing(6)
        self._queue_btn = button(
            "加入队列", "dbDetailQueueBtn", lambda: self.request_enqueue.emit(self.movie_id), height=32
        )
        h2.addWidget(self._queue_btn)
        self._cross_search_btn = button(
            "聚合源搜正片", "dbDetailCrossSearchBtn", self._on_cross_search_clicked, height=32
        )
        self._cross_search_btn.setIconSize(QSize(13, 13))
        self._cross_search_btn.setToolTip(_CROSS_SEARCH_TIP)
        self._cross_search_btn.setAccessibleName("聚合源搜正片")
        self.cross_search_btn = self._cross_search_btn
        h2.addWidget(self._cross_search_btn)
        h2.addStretch(1)
        self._want_btn = button(
            "想看", "dbDetailWantBtn",
            lambda: self.review_action.emit(self.movie_id, STATUS_WANT_WATCH),
            height=32,
        )
        h2.addWidget(self._want_btn)
        self._watched_btn = button(
            "看过", "dbDetailWatchedBtn",
            lambda: self.review_action.emit(self.movie_id, STATUS_WATCHED),
            height=32,
        )
        h2.addWidget(self._watched_btn)
        v.addLayout(h2)

        frame.hide()
        self._actions = frame
        return frame

    def _on_cross_search_clicked(self) -> None:
        code = self.current_movie_code()
        if code:
            self.request_cross_portal_search.emit(code)

    def _sync_play_btn(self) -> None:
        has_local = bool(self._local_cache_path)
        playable = self._can_play or has_local
        if self._play_busy:
            self._play_btn.setText("正在解析播放源…")
        elif has_local:
            self._play_btn.setText("本地直放")
        else:
            self._play_btn.setText("在线播放")
        self._play_btn.setEnabled(playable and not self._play_busy)
        self._queue_btn.setEnabled(self._play_btn.isEnabled())
        self._cross_search_btn.setEnabled(bool(self.current_movie_code()))
        hint = "" if playable else "该影片暂不支持在线播放"
        self._play_btn.setToolTip("直接播放本地缓存视频" if (has_local and not self._play_busy) else hint)
        self._play_hint.setText(hint)
        self._play_hint.setVisible(bool(hint))

    # ── loading ──
    def _drop_workers(self) -> None:
        workers, self._workers = self._workers, []
        for wk in workers:
            try:
                wk.cancel()
                release(wk)
            except RuntimeError:
                pass

    def _reload(self) -> None:
        if self._closed:
            return
        self._drop_workers()
        self._load_gen += 1
        self.show_notice("")
        self._clear_dynamic()
        self._set_state("loading")
        self._spawn_worker(lambda stop: self.client.movie_detail(self.movie_id),
                           self._on_detail_done, step="movie_detail")

    def _on_fold_toggled(self, key: str, on: bool) -> None:
        if on and self.state == "content":
            self._load_section(key)

    def _load_section(self, key: str) -> None:
        """First unfold of a lazy section (or its 重试): one request, never twice in flight."""
        if self._closed or key in self._loaded_sections:
            return
        specs = {
            "magnets": (lambda stop: self.client.movie_magnets(self.movie_id), self._on_magnets_done,
                        "magnets", self._magnets_msg, self._magnets_retry),
            "reviews": (lambda stop: self.client.movie_reviews(self.movie_id, page=1, limit=REVIEW_PAGE_SIZE),
                        self._on_reviews_done, "reviews", self._reviews_msg, self._reviews_retry),
            "lists": (lambda stop: self.client.related_lists(self.movie_id), self._on_lists_done,
                      "related_lists", self._lists_msg, self._lists_retry),
        }
        if key not in specs:
            return
        fn, done, step, msg, btn = specs[key]
        self._loaded_sections.add(key)
        msg.setText("正在加载…")
        msg.show()
        btn.hide()
        self._spawn_worker(fn, done, step=step)

    def _section_failed(self, key: str, err, what: str, login_text: str, msg: QLabel, btn: QPushButton) -> None:
        self._loaded_sections.discard(key)       # unfolding again or 重试 asks once more
        unauth = _err_kind(err) == "unauth"
        msg.setText(login_text if unauth else f"{what}加载失败：{_err_text(err)}")
        msg.show()
        btn.setText("登录账号" if unauth else "重试")
        btn.setProperty("login", unauth)
        btn.show()

    def _spawn_worker(self, fn, on_done, *, step: str) -> FnWorker:
        """The studio FnWorker pattern: fn(stop) + done(res, err) + release()."""
        worker = FnWorker(fn, abandon=True)     # network calls: leaving the panel never waits for one
        self._workers.append(worker)
        gen = self._load_gen

        def _handle(res, err, wk=worker) -> None:
            self._release_worker(wk)
            if self._closed or gen != self._load_gen:
                return
            log_step("detail", step, err is None, "" if err is None else str(err))
            try:
                on_done(res, err)
            except Exception as exc:  # noqa: BLE001 - a render failure must be seen, not swallowed
                _log.exception("detail panel: rendering %s failed", step)
                log_step("detail", step + "_render", False, type(exc).__name__)
                if step == "movie_detail":
                    self._set_state("error", "error", f"详情显示失败：{_err_text(exc)}")
                else:
                    self.show_notice("部分内容显示失败，请重新打开影片", "err")

        # queued explicitly on self: ``done`` is emitted in the worker thread
        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, _handle, Qt.QueuedConnection)
        worker.start()
        return worker

    def _release_worker(self, wk: FnWorker) -> None:
        if wk in self._workers:
            self._workers.remove(wk)
        release(wk)

    def _set_state(self, state: str, kind: str = "", text: str = "") -> None:
        self.state = state
        self.error_kind = kind
        self._actions.setVisible(state == "content")
        if state == "loading":
            self._stack.setCurrentIndex(0)
        elif state == "error":
            self._error_text.setText(text)
            self._login_btn.setVisible(kind == "unauth")
            self._stack.setCurrentIndex(1)
        else:
            self._stack.setCurrentIndex(2)

    def _clear_dynamic(self) -> None:
        """Drop everything rebuilt on each load (the section frames and the fixed widgets stay)."""
        self._detail = None
        self._raw_detail = None
        self._loaded_sections.clear()
        self._reviews, self._magnets, self._lists = [], [], []
        self._related, self._actor_movies = [], []
        self._preview_urls, self._large_urls = [], []
        self._review_page = 0
        self._review_has_more = False
        self._review_loading = False
        self._img_bindings = []
        self._pending_url = ""
        if self._gallery_open():
            self._gallery.close_gallery()
        self._cover_label.setPixmap(QPixmap())
        for lay in (self._reviews_v, self._magnets_v, self._lists_v):
            self._clear_layout(lay)
        for scroll in (self._gallery_scroll, self._related_scroll, self._actor_scroll):
            self._clear_strip(scroll)
        for w in (self._reviews_msg, self._magnets_msg, self._lists_msg, self._reviews_retry,
                  self._magnets_retry, self._lists_retry, self._magnet_bar, self._more_btn,
                  self._magnets_more_btn):
            w.hide()
        self._magnet_filter.set_current("all")
        self._magnet_sort = 0
        self._magnets_expanded = False
        self._magnet_sort_btn.setText(_SORTS[0][1])
        self._reset_more_btn()
        for sec in self._folds.values():
            sec.set_summary("")

    @staticmethod
    def _clear_layout(lay) -> None:
        while lay.count():
            w = lay.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    @staticmethod
    def _clear_strip(scroll: QScrollArea) -> None:
        inner = scroll.widget().layout()
        while inner.count() > 1:  # keep the trailing stretch
            w = inner.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    # ── loaders' done handlers (all on the UI thread) ──
    def _on_detail_done(self, res, err) -> None:
        if err is not None:
            kind = _err_kind(err)
            text = _ERR_UNAUTH_TEXT if kind == "unauth" else f"详情加载失败：{_err_text(err)}"
            self._set_state("error", kind, text)
            return
        detail = None if res is None else _normalize_detail(res)
        if detail is None or (isinstance(detail, (dict, list, tuple)) and not detail):
            self._set_state("error", "empty", "未找到影片，可能已下架")
            return
        self._detail = detail
        self._raw_detail = res
        self._render_detail()
        self._set_state("content")
        for key, sec in self._folds.items():
            if sec.expanded:
                self._load_section(key)
        self.detail_loaded.emit(self.movie_id, res)
        self.context_changed.emit()

    def _on_reviews_done(self, res, err) -> None:
        if err is not None:
            self._section_failed("reviews", err, "评论", "登录账号后可查看评论",
                                 self._reviews_msg, self._reviews_retry)
            return
        rows = list(res or [])
        self._reviews.extend(rows)
        self._review_has_more = len(rows) >= REVIEW_PAGE_SIZE
        for r in rows:
            self._reviews_v.addWidget(self._review_row(r))
        self._review_page += 1
        self._reset_more_btn()
        self._more_btn.setVisible(self._review_has_more)
        self._reviews_msg.setText("暂无评论")
        self._reviews_msg.setVisible(not self._reviews)
        self._sync_summaries()
        self.context_changed.emit()

    def _on_magnets_done(self, res, err) -> None:
        if err is not None:
            self._section_failed("magnets", err, "磁力", "登录账号后可查看磁力链接",
                                 self._magnets_msg, self._magnets_retry)
            return
        self._magnets = list(res or [])
        self._magnets_expanded = False
        self._magnet_bar.setVisible(bool(self._magnets))
        self._render_magnet_rows()
        self._sync_summaries()
        self.context_changed.emit()

    def _on_lists_done(self, res, err) -> None:
        if err is not None:
            self._section_failed("lists", err, "相关片单", "登录账号后可查看相关片单",
                                 self._lists_msg, self._lists_retry)
            return
        self._lists = list(res or [])
        for rl in self._lists:
            self._lists_v.addWidget(self._list_card(rl))
        self._lists_msg.setText("暂无相关片单")
        self._lists_msg.setVisible(not self._lists)
        self._sync_summaries()

    # ── renderers ──
    def _render_detail(self) -> None:
        d = self._detail

        def text(key: str) -> str:
            v = _field(d, key)
            return "" if v is None else str(v).strip()

        self._number = text("number") or text("number_letter")
        self._title = text("title") or text("origin_title")
        self._number_label.setText(self._number or "—")
        self._number_label.set_clickable(bool(self._number))
        self._number_label.setToolTip("点击复制番号" if self._number else "")
        self._title_label.setText(self._title or "未命名影片")

        self._cover_url = text("cover_url") or text("thumb_url")
        self._bind_image(self._cover_label, self._cover_url, _COVER_W, _COVER_H)

        release_txt = text("release_date").replace("T", " ")[:16]
        dur = _as_int(_field(d, "duration"), 0)
        dur_txt = f"{dur} 分钟" if dur > 0 else ""
        score_txt = fmt_score(_field(d, "score"))
        actors = "、".join(_names(_field(d, "actors")))
        for name, value in (
            ("dbDetailRelease", release_txt), ("dbDetailDuration", dur_txt), ("dbDetailScore", score_txt),
            ("dbDetailDirector", text("director_name")), ("dbDetailMaker", text("maker_name")),
            ("dbDetailPublisher", text("publisher_name")), ("dbDetailSeries", text("series_name")),
            ("dbDetailActors", actors), ("dbDetailSummary", text("summary")),
        ):
            self._set_meta(name, value)
        line = [release_txt, dur_txt, f"评分 {score_txt}" if score_txt else "",
                text("maker_name"), text("series_name")]
        self._meta_line.setText(" · ".join(x for x in line if x))
        self._meta_line.setVisible(any(line))

        tags = _names(_field(d, "tags"))
        self._clear_layout(self._tags_flow)
        for t in tags:
            self._tags_flow.addWidget(_plain(t, "dbDetailTag"))
        self._tags_host.updateGeometry()
        self._tags_row.setVisible(bool(tags))

        self._can_play = bool(_field(d, "can_play", True))
        self._sync_play_btn()

        pv = self._preview_video_url = text("preview_video_url")
        self._preview_btn.setVisible(bool(pv))
        self._cover_label.setToolTip("播放预告片" if pv else "查看大图" if self._cover_url else "")
        self._cover_label.setCursor(Qt.PointingHandCursor if pv or self._cover_url else Qt.ArrowCursor)

        pairs = [(_img_url(x), _img_large(x)) for x in (_field(d, "preview_images") or [])]
        pairs = [(a, b or a) for a, b in pairs if a]
        self._preview_urls = [a for a, _ in pairs]
        self._large_urls = [b for _, b in pairs]
        self._render_gallery()

        self._related = list(_field(d, "related") or _field(d, "relative_movies") or [])
        self._actor_movies = list(_field(d, "actor_movies") or [])
        self._render_strip_cards(self._related_scroll, self._related,
                                 "dbDetailRelatedCard", "dbDetailRelatedThumb")
        self._render_strip_cards(self._actor_scroll, self._actor_movies,
                                 "dbDetailActorCard", "dbDetailActorThumb")
        self._related_scroll.setVisible(bool(self._related))
        self._related_msg.setVisible(not self._related and not self._actor_movies)
        self._actor_frame.setVisible(bool(self._actor_movies))
        self._folds["related"].setVisible(bool(self._related or self._actor_movies))
        self._sync_summaries()

    def _sync_summaries(self) -> None:
        """The line a folded section shows; counts come from the detail until the section is loaded."""
        d = self._detail
        director = str(_field(d, "director_name") or "").strip()
        actors = "、".join(_names(_field(d, "actors")))
        info = [f"导演 {director}" if director else "", actors]
        self._folds["meta"].set_summary(" · ".join(x for x in info if x))

        if "magnets" in self._loaded_sections and (self._magnets or not self._magnets_msg.text() == "正在加载…"):
            ms = self._magnets
            biggest = max((_as_float(_field(m, "size")) for m in ms), default=0.0)
            cn = sum(bool(_field(m, "cnsub")) for m in ms)
            hd = sum(bool(_field(m, "hd")) for m in ms)
            bits = [f"{len(ms)} 条", f"中字 {cn}" if cn else "", f"高清 {hd}" if hd else "",
                    f"最大 {_fmt_size(biggest)}" if biggest > 0 else ""]
            self._folds["magnets"].set_summary(" · ".join(x for x in bits if x) if ms else "暂无")
        else:
            n = _as_int(_field(d, "magnets_count"), 0)
            self._folds["magnets"].set_summary(f"{n} 条" if n else "展开查看")

        n = max(_as_int(_field(d, "reviews_count"), 0), len(self._reviews))
        if "reviews" in self._loaded_sections and self._review_page and not self._reviews:
            self._folds["reviews"].set_summary("暂无")
        else:
            bits = [f"{n} 条" if n else "展开查看"]
            first = next((str(_field(r, "content") or "").strip() for r in self._reviews
                          if str(_field(r, "content") or "").strip()), "")
            if first:
                bits.append(f"「{' '.join(first.split())[:40]}」")
            self._folds["reviews"].set_summary(" · ".join(bits))

        if self._lists:
            top = max(self._lists, key=lambda x: _as_int(_field(x, "views_count"), 0))
            name = str(_field(top, "name") or "").strip()
            self._folds["lists"].set_summary(f"{len(self._lists)} 个片单" + (f" · 最热「{name}」" if name else ""))
        else:
            empty = "lists" in self._loaded_sections and self._lists_msg.text() == "暂无相关片单"
            self._folds["lists"].set_summary("暂无" if empty else "展开查看")

        bits = [f"{len(self._related)} 部" if self._related else "",
                f"TA 还出演过 {len(self._actor_movies)} 部" if self._actor_movies else ""]
        self._folds["related"].set_summary(" · ".join(x for x in bits if x))

    def _set_meta(self, name: str, text: str) -> None:
        for row, val in self._meta_rows:
            if val.objectName() == name:
                val.setText(text)
                row.setVisible(bool(text))
                return

    def _render_gallery(self) -> None:
        self._gallery_frame.setVisible(bool(self._preview_urls))
        self._clear_strip(self._gallery_scroll)
        inner = self._gallery_scroll.widget().layout()
        for i, url in enumerate(self._preview_urls):
            thumb = ClickableLabel()
            thumb.setObjectName("dbDetailThumb")
            thumb.setFixedSize(138, 94)
            thumb.setAlignment(Qt.AlignCenter)
            thumb.setCursor(Qt.PointingHandCursor)
            thumb.clicked.connect(lambda idx=i: self._open_gallery(idx))
            thumb.setToolTip(f"预览图 {i + 1} / {len(self._preview_urls)}")
            inner.insertWidget(inner.count() - 1, thumb)
            self._bind_image(thumb, url, 132, 88)

    def _render_strip_cards(self, scroll: QScrollArea, items: list, card_name: str, thumb_name: str) -> None:
        self._clear_strip(scroll)
        inner = scroll.widget().layout()
        for it in items:
            number = str(_field(it, "number") or _field(it, "number_letter") or "").strip()
            title = str(_field(it, "title") or "").strip()
            card = ClickableFrame()
            card.setCursor(Qt.PointingHandCursor)
            card.setToolTip(f"{number} {title}".strip())
            mid = str(_field(it, "id") or _field(it, "vod_id") or "").strip()
            card.clicked.connect(lambda m=mid: m and self.request_movie.emit(m))
            card.setObjectName(card_name)
            card.setFixedSize(128, 138)
            v = QVBoxLayout(card)
            v.setContentsMargins(4, 4, 4, 4)
            v.setSpacing(2)
            thumb = QLabel()
            thumb.setObjectName(thumb_name)
            thumb.setFixedSize(118, 78)
            thumb.setAlignment(Qt.AlignCenter)
            v.addWidget(thumb)
            v.addWidget(ElidedLabel(number, "dbDetailCardNumber"))
            v.addWidget(_plain(title, "dbDetailCardTitle", wrap=True), 1)
            inner.insertWidget(inner.count() - 1, card)
            self._bind_image(thumb, _img_url(it), 114, 76)

    def _review_row(self, r) -> QFrame:
        item = QFrame()
        item.setObjectName("dbDetailReviewItem")
        v = QVBoxLayout(item)
        v.setContentsMargins(2, 10, 2, 10)
        v.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(8)
        name = ElidedLabel(str(_field(r, "username") or "匿名"), "dbDetailReviewUser")
        top.addWidget(name, 1)
        stars = QLabel(_fmt_stars(_field(r, "score")))
        stars.setObjectName("dbDetailReviewStars")
        top.addWidget(stars)
        status = str(_field(r, "status_title") or "").strip()
        if status:
            top.addWidget(_plain(status, "dbDetailChip"))
        likes = _as_int(_field(r, "likes_count"), 0)
        if likes > 0:
            top.addWidget(_plain(f"👍 {likes}", "dbDetailReviewLikes"))
        top.addWidget(_plain(_fmt_time(_field(r, "created_at")), "dbDetailReviewTime"))
        v.addLayout(top)
        v.addWidget(_plain(str(_field(r, "content") or "").strip(), "dbDetailReviewBody", wrap=True))
        return item

    def _reset_more_btn(self) -> None:
        self._more_btn.setEnabled(True)
        self._more_btn.setText("加载更多评论")

    def _load_more_reviews(self) -> None:
        if self._review_loading or not self._review_has_more:
            return
        self._review_loading = True
        self._more_btn.setEnabled(False)
        self._more_btn.setText("加载中…")
        page = self._review_page + 1

        def _done(res, err) -> None:
            self._review_loading = False
            if err is not None:
                self._reset_more_btn()
                self._reviews_msg.setText(f"评论加载失败：{_err_text(err)}")
                self._reviews_msg.show()
                return
            self._on_reviews_done(res, None)

        self._spawn_worker(
            lambda stop: self.client.movie_reviews(self.movie_id, page=page, limit=REVIEW_PAGE_SIZE),
            _done, step="reviews_more")

    # ── magnets ──
    def _on_magnet_filter_changed(self, _key: str) -> None:
        self._magnets_expanded = False
        self._render_magnet_rows()

    def _cycle_magnet_sort(self) -> None:
        self._magnet_sort = (self._magnet_sort + 1) % len(_SORTS)
        self._magnet_sort_btn.setText(_SORTS[self._magnet_sort][1])
        self._magnets_expanded = False
        self._render_magnet_rows()

    def visible_magnets(self) -> list:
        key = self._magnet_filter.current
        rows = [m for m in self._magnets if key == "all" or bool(_field(m, key))]
        order = _SORTS[self._magnet_sort][0]
        if order:
            rows.sort(key=lambda m: _as_float(_field(m, "size")), reverse=order == "desc")
        return rows

    def _render_magnet_rows(self) -> None:
        for key, label in (("all", "全部"), ("cnsub", "中字"), ("hd", "高清")):
            n = sum(1 for m in self._magnets if key == "all" or bool(_field(m, key)))
            self._magnet_filter.set_label(key, f"{label} {n}")
        self._clear_layout(self._magnets_v)
        rows = self.visible_magnets()
        shown = rows if self._magnets_expanded else rows[:_MAGNET_INITIAL_CAP]
        for m in shown:
            self._magnets_v.addWidget(self._magnet_row(m))
        remaining = len(rows) - len(shown)
        if remaining > 0:
            self._magnets_more_btn.setText(f"展开其余 {remaining} 条")
            self._magnets_more_btn.show()
        else:
            self._magnets_more_btn.hide()
        self._magnets_msg.setText("无匹配的磁力链接" if self._magnets else "暂无磁力链接")
        self._magnets_msg.setVisible(not rows)

    def _expand_all_magnets(self) -> None:
        if self._magnets_expanded:
            return
        self._magnets_expanded = True
        rows = self.visible_magnets()
        already = self._magnets_v.count()
        for m in rows[already:]:
            self._magnets_v.addWidget(self._magnet_row(m))
        self._magnets_more_btn.hide()

    def _magnet_row(self, m) -> QFrame:
        item = QFrame()
        item.setObjectName("dbDetailMagnetItem")
        v = QVBoxLayout(item)
        v.setContentsMargins(2, 10, 2, 10)
        v.setSpacing(5)
        v.addWidget(_plain(str(_field(m, "name") or "").strip(), "dbDetailMagnetName", wrap=True))
        files_n = _as_int(_field(m, "files_count"), 0)
        bits = [_fmt_size(_field(m, "size")), f"{files_n} 个文件" if files_n > 0 else "",
                _fmt_time(_field(m, "created_at"))]
        info = QHBoxLayout()
        info.setSpacing(8)
        info.addWidget(ElidedLabel(" · ".join(x for x in bits if x), "dbDetailMagnetMeta"), 1)
        for on, text, name in ((_field(m, "cnsub"), "中字", "dbDetailChipSub"),
                               (_field(m, "hd"), "高清", "dbDetailChipHd")):
            if on:
                info.addWidget(_plain(text, name))
        pikpak_url = str(_field(m, "pikpak_url") or "").strip()
        if pikpak_url:
            pk = ClickableLabel("PikPak")
            pk.setObjectName("dbDetailChipPikpak")
            pk.setTextFormat(Qt.PlainText)
            pk.setCursor(Qt.PointingHandCursor)
            pk.setToolTip("复制网盘链接")
            pk.clicked.connect(lambda u=pikpak_url: self._copy_link(u, "已复制网盘链接"))
            info.addWidget(pk)
        v.addLayout(info)
        uri = str(_field(m, "magnet_uri") or "").strip()
        acts = QHBoxLayout()
        acts.setSpacing(8)
        acts.addStretch(1)
        send = QPushButton("发送到下载")
        send.setObjectName("dbDetailSendBtn")
        send.setCursor(Qt.PointingHandCursor)
        send.setEnabled(bool(uri))
        send.clicked.connect(lambda _c=False, u=uri: self.request_send_magnet.emit(u))
        acts.addWidget(send)
        copy = QPushButton("复制")
        copy.setObjectName("dbDetailCopyBtn")
        copy.setCursor(Qt.PointingHandCursor)
        copy.setToolTip("复制磁力链接")
        copy.setEnabled(bool(uri))
        copy.setProperty("magnet_uri", uri)
        copy.clicked.connect(lambda _c=False, btn=copy, u=uri: self._copy_magnet(btn, u))
        acts.addWidget(copy)
        v.addLayout(acts)
        return item

    def _copy_movie_number(self) -> None:
        code = self._number or self.current_movie_code()
        if not code:
            return
        QApplication.clipboard().setText(code)
        self.flash_copy_toast(f"已复制番号 {code}", level="ok")

    def _copy_link(self, url: str, toast_text: str) -> None:
        clean = str(url or "").strip()
        if not clean:
            return
        QApplication.clipboard().setText(clean)
        self.flash_copy_toast(toast_text, level="ok")

    def _copy_magnet(self, btn: QPushButton, uri: str) -> None:
        if not uri:
            return
        QApplication.clipboard().setText(uri)
        btn.setText("已复制 ✓")
        btn.setProperty("copied", True)
        st = btn.style()
        if st is not None:
            st.unpolish(btn)
            st.polish(btn)
        self.flash_copy_toast("已复制磁力链接", level="ok")

        tmr = QTimer(self)
        tmr.setSingleShot(True)
        self._copy_restore_timers.append(tmr)

        def _restore() -> None:
            if tmr in self._copy_restore_timers:
                self._copy_restore_timers.remove(tmr)
            try:
                tmr.deleteLater()
            except RuntimeError:
                pass
            if self._closed:
                return
            try:
                btn.setText("复制")
                btn.setProperty("copied", False)
                bst = btn.style()
                if bst is not None:
                    bst.unpolish(btn)
                    bst.polish(btn)
            except RuntimeError:
                pass

        tmr.timeout.connect(_restore)
        tmr.start(1500)

    def _list_card(self, rl) -> QFrame:
        card = QFrame()
        card.setObjectName("dbDetailListCard")
        v = QVBoxLayout(card)
        v.setContentsMargins(2, 10, 2, 10)
        v.setSpacing(3)
        v.addWidget(_plain(str(_field(rl, "name") or "").strip(), "dbDetailListName", wrap=True))
        v.addWidget(_plain(
            f"{_as_int(_field(rl, 'movies_count'), 0)} 部影片 · {_as_int(_field(rl, 'views_count'), 0)} 次浏览",
            "dbDetailListMeta"))
        return card

    # ── images ──
    def _bind_image(self, widget, url: str, w: int, h: int) -> None:
        if not url:
            return
        self._img_bindings.append((widget, url, w, h))
        pm = self._images.pixmap(url, w, h, self.devicePixelRatioF())
        if pm is not None:
            widget.setPixmap(pm)

    def _on_image_loaded(self, url: str) -> None:
        if self._closed:
            return
        for widget, u, w, h in self._img_bindings:
            if u == url:
                pm = self._images.pixmap(u, w, h, self.devicePixelRatioF())
                if pm is not None:
                    try:
                        widget.setPixmap(pm)
                    except RuntimeError:
                        pass
        if self._gallery_open():
            self._gallery.notify_loaded(url)
        if url == self._pending_url:
            self._show_pending()

    def _on_image_failed(self, url: str) -> None:
        if self._closed or not url:
            return
        if self._gallery_open():
            self._gallery.notify_failed(url)
        if url == self._pending_url:
            self._pending_url = ""
            log_step("detail", "big_image", False, "load failed")
            self.show_notice("大图加载失败，请重试", "warn")

    # ── big images (db_gallery, memory only) ──
    def _gallery_open(self) -> bool:
        if self._gallery is None:
            return False
        try:
            v = self._gallery.is_open
            return bool(v() if callable(v) else v)
        except RuntimeError:
            return False

    def _open_gallery(self, idx: int) -> None:
        if 0 <= idx < len(self._large_urls):
            self._open_big(self._large_urls[idx])

    def _on_cover_clicked(self) -> None:
        if self._preview_video_url:
            self.request_preview.emit(self._preview_video_url)
        elif self._cover_url:
            self._open_big(self._cover_url)

    def _open_big(self, url: str) -> None:
        """Open ``url`` as soon as it is there; the others load while the gallery is open."""
        self._pending_url = url
        if self._images.full(url) is not None:
            self._show_pending()
            return
        self.show_notice(_BIG_LOADING_TEXT, "info")
        self._images.retry(url)

    def _clear_loading_notice(self) -> None:
        if self._notice.text() == _BIG_LOADING_TEXT:
            self.show_notice("")

    def _show_pending(self) -> None:
        url, self._pending_url = self._pending_url, ""
        self._clear_loading_notice()
        if not url:
            return
        urls = list(self._large_urls) if url in self._large_urls else [url]
        try:
            if self._gallery is None:
                from .db_gallery import DbGalleryOverlay

                self._gallery = DbGalleryOverlay(self.window())
                self._gallery.closed.connect(self._on_gallery_closed)
            self._gallery.open(urls, urls.index(url), self._images.full, self._images.retry)
        except Exception as exc:  # noqa: BLE001 - never a silent dead click
            _log.exception("detail panel: big image failed")
            log_step("detail", "big_image", False, type(exc).__name__)
            self.show_notice("无法打开大图", "warn")

    def _on_gallery_closed(self) -> None:
        if not self._closed:
            self.setFocus()

    # ── theme / QSS ──
    def _bind_theme(self) -> None:
        self_ref = weakref.ref(self)

        def _on_theme(_name: str = "") -> None:
            pg = self_ref()
            if pg is None:
                _unbind()
                return
            try:
                pg._apply_qss()
            except RuntimeError:
                _unbind()

        def _unbind() -> None:
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        studio_theme.theme_changed.connect(_on_theme)
        self._unbind_theme = _unbind

    def _build_stylesheet(self) -> str:
        t = studio_theme.token
        r = studio_theme.metric("card_r")
        scale = max(85, min(150, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
        ok_fg = ensure_wcag_fg(t("ok"), t("ok_bg"), min_ratio=5.5)

        def _px(base: int) -> int:
            return max(9, int(round(base * scale)))

        f11, f12, f13, f14, f17 = _px(11), _px(12), _px(13), _px(14), _px(17)
        return f"""
            QWidget#dbDetailPage {{
                background-color: {t('bg')};
            }}
            QScrollArea#dbDetailScroll, QScrollArea#dbDetailGalleryScroll,
            QScrollArea#dbDetailRelatedScroll, QScrollArea#dbDetailActorScroll {{
                border: none; background: transparent;
            }}
            QWidget#dbDetailRoot, QWidget#dbDetailContent, QWidget#dbDetailStripInner,
            QWidget#dbDetailStack, QWidget#dbDetailSkeleton, QWidget#dbDetailError,
            QWidget#dbDetailTagsHost, QWidget#dbDetailHeadline, QWidget#dbDetailMagnetBar,
            QWidget#dbDetailFoldBody, QWidget#dbDetailFoldClip,
            QWidget#dbDetailReviewsList, QWidget#dbDetailMagnetsList, QWidget#dbDetailListsList {{
                background: transparent;
            }}
            QFrame#dbDetailHeader, QFrame#dbDetailGallery, QFrame#dbDetailActorMovies,
            QFrame#dbDetailMetaTable {{
                background-color: transparent; border: none;
            }}
            QFrame#dbDetailMeta, QFrame#dbDetailMagnets, QFrame#dbDetailReviews,
            QFrame#dbDetailLists, QFrame#dbDetailRelated {{
                background: transparent; border: none; border-top: 1px solid {t('divider')};
            }}
            QFrame#dbDetailTopBar {{
                background: transparent; border: none; border-bottom: 1px solid {t('divider')};
            }}
            QFrame#dbDetailActions {{
                background-color: {t('surface')}; border: none; border-top: 1px solid {t('divider')};
            }}
            QPushButton#dbDetailFoldHeader {{
                background: transparent; border: 1px solid transparent; border-radius: {r}px; padding: 0px;
            }}
            QPushButton#dbDetailFoldHeader:hover {{ background-color: {t('hover')}; }}
            QPushButton#dbDetailFoldHeader:focus {{ border: 1px solid {t('border_strong')}; }}
            QLabel#dbDetailFoldChevron {{ background: transparent; border: none; }}
            QLabel#dbDetailFoldSummary, QLabel#dbDetailMetaLine, QLabel#dbDetailRelatedMsg {{
                color: {t('muted')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QPushButton#dbDetailBackBtn {{
                color: {t('text')}; background: transparent;
                border: 1px solid transparent; border-radius: 8px;
                padding: 0px 8px; font-size: {f12}px;
            }}
            QPushButton#dbDetailBackBtn:hover {{ background-color: {t('hover')}; }}
            QPushButton#dbDetailBackBtn:focus {{ border: 1px solid {t('border_strong')}; }}
            QPushButton#dbDetailPrevBtn, QPushButton#dbDetailNextBtn, QPushButton#dbDetailExpandBtn,
            QPushButton#dbDetailCloseBtn {{
                background: transparent; border: 1px solid transparent; border-radius: 8px; padding: 0px;
            }}
            QPushButton#dbDetailPrevBtn:hover, QPushButton#dbDetailNextBtn:hover,
            QPushButton#dbDetailExpandBtn:hover, QPushButton#dbDetailCloseBtn:hover,
            QPushButton#dbDetailExpandBtn[on="true"] {{ background-color: {t('hover')}; }}
            QPushButton#dbDetailPrevBtn:focus, QPushButton#dbDetailNextBtn:focus,
            QPushButton#dbDetailExpandBtn:focus, QPushButton#dbDetailCloseBtn:focus {{
                border: 1px solid {t('border_strong')};
            }}
            QFrame#dbDetailSkeletonBar {{
                background-color: {t('card2')};
                border: none; border-radius: 8px;
            }}
            QLabel#dbDetailSkeletonText {{
                color: {ensure_wcag_fg(t('muted'), t('bg'))}; font-size: {f13}px;
                background: transparent; border: none;
            }}
            QLabel#dbDetailErrorIcon {{
                background: transparent; border: none;
            }}
            QLabel#dbDetailErrorText {{
                color: {t('text')}; font-size: {f14}px; background: transparent; border: none;
            }}
            QLabel#dbDetailSectionTitle {{
                color: {t('text')}; font-size: {f13}px; font-weight: bold;
                background: transparent; border: none;
            }}
            QLabel#dbDetailNumber {{
                color: {t('muted')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailTitle {{
                color: {t('text')}; font-size: {f17}px; font-weight: bold;
                background: transparent; border: none;
            }}
            QLabel#dbDetailKey {{
                color: {t('muted')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailValue, QLabel#dbDetailRelease, QLabel#dbDetailDuration,
            QLabel#dbDetailScore, QLabel#dbDetailDirector, QLabel#dbDetailMaker,
            QLabel#dbDetailSeries, QLabel#dbDetailPublisher, QLabel#dbDetailActors {{
                color: {t('text')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailSummary {{
                color: {t('muted')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailTag {{
                color: {t('text')}; background-color: {t('accent_bg')};
                border: none; border-radius: 9px; padding: 2px 9px; font-size: {f11}px;
            }}
            QLabel#dbDetailChip {{
                color: {t('muted')}; background-color: {t('card2')};
                border: 1px solid {t('qss_border')}; border-radius: 8px;
                padding: 1px 8px; font-size: {f11}px;
            }}
            QLabel#dbDetailChipSub {{
                color: {t('warn')}; background-color: {t('warn_bg')};
                border: none; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
            }}
            QLabel#dbDetailChipHd {{
                color: {t('ok')}; background-color: {t('ok_bg')};
                border: none; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
            }}
            QLabel#dbDetailChipPikpak {{
                color: {t('accent_fg')}; background-color: {t('accent')};
                border: none; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
            }}
            QLabel#dbDetailCacheBadge {{
                color: {ok_fg}; background-color: {t('ok_bg')};
                border: 1px solid {t('border')}; border-radius: 9px;
                padding: 2px 10px; font-size: {f11}px; font-weight: 600;
            }}
            QLabel#dbDetailCover {{
                background-color: transparent; border: none;
            }}
            QLabel#dbDetailThumb, QLabel#dbDetailRelatedThumb, QLabel#dbDetailActorThumb {{
                background-color: {t('card2')};
                border: none; border-radius: 8px;
            }}
            QFrame#dbDetailRelatedCard, QFrame#dbDetailActorCard {{
                background-color: {t('card2')};
                border: 1px solid {t('qss_border')}; border-radius: 8px;
            }}
            QLabel#dbDetailCardNumber {{
                color: {t('muted')}; font-size: {f11}px; background: transparent; border: none;
            }}
            QLabel#dbDetailCardTitle {{
                color: {t('text')}; font-size: {f11}px; background: transparent; border: none;
            }}
            QLabel#dbDetailReviewUser {{
                color: {t('text')}; font-size: {f12}px; font-weight: bold;
                background: transparent; border: none;
            }}
            QLabel#dbDetailReviewStars {{
                color: {t('accent')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailReviewTime, QLabel#dbDetailReviewLikes {{
                color: {t('muted')}; font-size: {f11}px; background: transparent; border: none;
            }}
            QLabel#dbDetailReviewBody {{
                color: {t('text')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailPlayHint, QLabel#dbDetailReviewsMsg, QLabel#dbDetailMagnetsMsg, QLabel#dbDetailListsMsg {{
                color: {t('muted')}; font-size: {f12}px; background: transparent; border: none;
            }}
            QLabel#dbDetailMagnetName {{
                color: {t('text')}; font-size: {f12}px; font-weight: bold;
                background: transparent; border: none;
            }}
            QLabel#dbDetailMagnetMeta {{
                color: {t('muted')}; font-size: {f11}px; background: transparent; border: none;
            }}
            QFrame#dbDetailMagnetItem, QFrame#dbDetailReviewItem, QFrame#dbDetailListCard {{
                background-color: transparent;
                border: none; border-bottom: 1px solid {t('divider')}; border-radius: 0px;
            }}
            QLabel#dbDetailListName {{
                color: {t('text')}; font-size: {f12}px; font-weight: bold;
                background: transparent; border: none;
            }}
            QLabel#dbDetailListMeta {{
                color: {t('muted')}; font-size: {f11}px; background: transparent; border: none;
            }}
            QLabel#dbDetailNotice {{
                color: {t('text')}; background-color: {t('card2')}; font-size: {f13}px;
                border: 1px solid {t('qss_border')}; border-left: 3px solid {t('accent')};
                border-radius: 8px; padding: 8px 14px;
            }}
            QLabel#dbDetailNotice[level="warn"] {{
                background-color: {t('warn_bg')}; border-left: 3px solid {t('warn')};
            }}
            QLabel#dbDetailNotice[level="err"] {{
                background-color: {t('err_bg')}; border-left: 3px solid {t('err')};
            }}
            QPushButton#dbDetailPlayBtn, QPushButton#dbDetailLoginBtn {{
                color: {t('accent_fg')}; background-color: {t('accent')};
                border: none; border-radius: 8px; padding: 0px 14px;
                font-size: {f13}px; font-weight: bold;
            }}
            QPushButton#dbDetailPlayBtn:hover, QPushButton#dbDetailLoginBtn:hover {{
                background-color: {t('accent_hover')};
            }}
            QPushButton#dbDetailPlayBtn:disabled {{
                color: {t('muted')}; background-color: {t('card2')};
            }}
            QPushButton#dbDetailPreviewBtn, QPushButton#dbDetailQueueBtn, QPushButton#dbDetailCrossSearchBtn {{
                color: {ensure_wcag_fg(t('text'), t('card2'))}; background-color: {t('card2')};
                border: 1px solid {t('qss_border')}; border-radius: 8px;
                padding: 0px 10px; font-size: {f12}px; font-weight: 500;
            }}
            QPushButton#dbDetailPreviewBtn:hover, QPushButton#dbDetailQueueBtn:hover,
            QPushButton#dbDetailCrossSearchBtn:hover {{
                background-color: {t('hover')}; border: 1px solid {t('qss_border_strong')};
            }}
            QPushButton#dbDetailWantBtn, QPushButton#dbDetailWatchedBtn {{
                color: {t('muted')}; background-color: transparent;
                border: 1px solid transparent; border-radius: 8px;
                padding: 0px 10px; font-size: {f12}px; font-weight: 500;
            }}
            QPushButton#dbDetailWantBtn:hover, QPushButton#dbDetailWatchedBtn:hover {{
                background-color: {t('hover')}; color: {t('text')};
            }}
            QPushButton#dbDetailMagnetSortBtn, QPushButton#dbDetailSectionRetryBtn, QPushButton#dbDetailSendBtn,
            QPushButton#dbDetailMoreBtn, QPushButton#dbDetailMagnetsMoreBtn,
            QPushButton#dbDetailRetryBtn, QPushButton#dbDetailCopyBtn {{
                color: {t('text')}; background-color: {t('card2')};
                border: 1px solid {t('qss_border')}; border-radius: 8px;
                padding: 4px 10px; font-size: {f12}px;
            }}
            QPushButton#dbDetailMagnetSortBtn:hover, QPushButton#dbDetailSectionRetryBtn:hover,
            QPushButton#dbDetailSendBtn:hover, QPushButton#dbDetailMoreBtn:hover,
            QPushButton#dbDetailMagnetsMoreBtn:hover, QPushButton#dbDetailRetryBtn:hover,
            QPushButton#dbDetailCopyBtn:hover {{
                background-color: {t('hover')}; border: 1px solid {t('qss_border_strong')};
            }}
            QPushButton#dbDetailCopyBtn[copied="true"] {{
                color: {ok_fg}; background-color: {t('ok_bg')};
                border: 1px solid {t('border_strong')};
            }}
            QPushButton#dbDetailSendBtn:disabled, QPushButton#dbDetailQueueBtn:disabled,
            QPushButton#dbDetailCrossSearchBtn:disabled,
            QPushButton#dbDetailWantBtn:disabled, QPushButton#dbDetailWatchedBtn:disabled,
            QPushButton#dbDetailPreviewBtn:disabled, QPushButton#dbDetailMoreBtn:disabled,
            QPushButton#dbDetailMagnetsMoreBtn:disabled, QPushButton#dbDetailRetryBtn:disabled,
            QPushButton#dbDetailCopyBtn:disabled {{
                color: {t('disabled')}; border: 1px solid {t('qss_border')};
            }}
            """

    def _apply_qss(self, *_args) -> None:
        self.setStyleSheet(self._build_stylesheet())
        scale = max(100, min(150, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
        key_w = 60 if scale <= 1.05 else max(60, int(round(62 * scale)))
        for key_lbl in self._meta_keys:
            try:
                key_lbl.setFixedWidth(key_w)
            except RuntimeError:
                pass
        self._error_icon.setPixmap(studio_theme.pixmap("alert", "warn", 28))
        play_fg = ensure_wcag_fg(studio_theme.token("accent_fg"), studio_theme.token("accent"))
        self._play_btn.setIcon(studio_theme.icon("play", size=13, color_override=play_fg))
        cross_fg = ensure_wcag_fg(studio_theme.token("text"), studio_theme.token("card2"))
        self._cross_search_btn.setIcon(studio_theme.icon("search", size=13, color_override=cross_fg))
        for btn, icon in ((self._prev_btn, "chevron_left"), (self._next_btn, "chevron_right"),
                          (self._expand_btn, "maximize_fit"), (self._close_btn, "x")):
            btn.setIcon(studio_theme.icon(icon, "muted", 15))
        for sec in self._folds.values():
            sec.refresh_icon()
        if hasattr(self, "_toast"):
            self._toast.apply_theme()
        if hasattr(self, "loading_skeleton"):
            self.loading_skeleton.update()
        self._cover_label.update()


DbDetailPanel = DbDetailPage
