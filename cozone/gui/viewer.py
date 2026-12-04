"""大图浏览 (v0.9): the full-size viewer of 已下载内容 (gui/library_dialog.py).

Opened by a double-click (or Enter / 「大图浏览」) on a post in the list or the grid.  It walks the posts in the
library's order and filter *as they were when it opened*: a snapshot of the loaded rows, further pages fetched
with the same query and keyset paging - so a quiet refresh of the dialog behind it (the background indexer,
a 「新」 post leaving the 新内容 list) never pulls the floor away.

Keys (window-wide shortcuts; Tab still reaches every button and the source link):

    ← / →                 previous / next post          Home / End   first / last post (loaded)
    ↑ / ↓  PgUp / PgDn    previous / next file of a multi-file post (「3 / 9」)
    Enter / Space         video or Live Photo: play / pause in the viewer (system player when it cannot)
    Shift+← / Shift+→     back / forward 5 s            M            静音 / 取消静音
    F                     收藏 / 取消收藏                 Del          删除到回收站…
    Z / double-click      fit <-> 原尺寸 (v0.13)          wheel        posts; zooms around the cursor at 原尺寸
    F11                   fullscreen (v0.13)              S            幻灯片 (v0.13)
    Esc                   leave fullscreen, else close

v0.11 in-app playback (QtMultimedia, :class:`_Player`): a video page starts playing in the window (the ffmpeg
still shows until the first frame), with play / pause, a seek bar, 静音 and 循环 (both remembered in
``ui_state.ini``); a Live Photo plays its motion part muted in a loop.  ←/→ still switch posts.  One player per
window, created on the first video page; leaving the page stops it and releases the file (a delete can move
it to the recycle bin), closing the window deletes it.  When the build has no QtMultimedia, or a file cannot be
decoded, Enter / Space open the system player as before (after an explicit play request that failed, at once).

Pictures are scaled to fit with smooth (high-quality) scaling, EXIF orientation applied
(``QImageReader.setAutoTransform``), and a picture bigger than the window is never decoded at full size
(``setScaledSize`` in the reader's own orientation: the JPEG decoder downsamples a 50 MP photo itself).  A
video shows one frame (ffmpeg, like the grid's thumbnails) under a ▶ mark.  A Live Photo (``<stem>.jpg`` +
``<stem>_live.mov/.mp4``, 微博 / 抖音) is one page: the still, marked LIVE, the motion part plays on Enter.  Files
are in natural order (``_2`` before ``_10``).  The side panel: author, platform, date, caption (文案), tags, the
source link (clickable), file name / size / dimensions, the actions and a key summary.

「新」: a post shown here counts as seen (``host.mark_seen``) - the same rule as opening it with the system
program from the library.  Every action goes through the library dialog (``host``), i.e. the very code path of
its own buttons: 收藏 (``set_favorite``), 编辑标签… (``edit_tags``), 删除到回收站 (``delete_selected``: the same
confirmation and background Recycle-Bin operation; the viewer moves on to the next post), 打开所在文件夹
(``open_folders``: Explorer with the current file selected).

Threads: decoding (and the video frame) runs in parentless :class:`qthreads.FnWorker` s, one at a time - the
current picture first, then the neighbours (next / previous file, next / previous post) so ←/→ is instant -
into a small LRU cache.  ``shutdown()`` (every close path: Esc, ×, 「关闭」, the library closing) drops the
queue, cancels the running job, kills its ffmpeg and hands the threads to ``qthreads.release``; timers are
children of the window.  Nothing outlives it.

v0.13: 原尺寸 (Z / a double-click on the picture): 1:1 around that point, EXIF orientation applied; a drag pans (never
past the picture's edges), the wheel zooms around the cursor (``_Canvas.set_zoom``); not zoomed, the wheel walks the
posts.  The full-size picture (a 3072x4096 JPEG: about 150 ms and 50 MB) is decoded by one worker at a time, outside
the LRU cache, and only one is held (``_full``): ←/→ / ↑/↓ let it go (a picture that fits is its own full size).  F11:
fullscreen without the side panel (its flashes show on the picture); Esc leaves it first, the next Esc closes; the
panel, the margins and the window come back.  S: 幻灯片 - the next post every ``SLIDE_S`` seconds, a video playing in
the window plays once to its end first.
"""
from __future__ import annotations

import os

from PySide6.QtCore import (QEvent, QSettings, QSize, QTimer, QUrl, Qt)
from PySide6.QtGui import (QDesktopServices, QFont, QImage, QKeySequence, QPalette, QShortcut)
from PySide6.QtWidgets import (QAbstractButton, QApplication, QDialog, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QStackedLayout, QVBoxLayout, QWidget)

from ..core import trash
from ..core.library import KIND_LABELS, page_after
from .app import ui_hex
from .qthreads import FnWorker, disconnect_all, release
from .studio.widgets import apply_studio_chrome, style_dialog_buttons
from .task_model import fmt_bytes

# v0.43: the constants/helpers, decoder, canvas and player stack live in sibling modules; re-exported
# here (``X as X``) so ``from cozone.gui.viewer import X`` and the tests' ``viewer.X`` keep working.
from .viewer_media import (
    PAGE as PAGE,
    PREFETCH_ROWS as PREFETCH_ROWS,
    CACHE_MAX as CACHE_MAX,
    VIDEO_FRAME_MAX as VIDEO_FRAME_MAX,
    RESIZE_DELAY_MS as RESIZE_DELAY_MS,
    FLASH_MS as FLASH_MS,
    MARGIN as MARGIN,
    PANEL_W as PANEL_W,
    DEFAULT_SIZE as DEFAULT_SIZE,
    UI_STATE_FILE as UI_STATE_FILE,
    HELP as HELP,
    MAX_ZOOM as MAX_ZOOM,
    ZOOM_STEP as ZOOM_STEP,
    WHEEL_NOTCH as WHEEL_NOTCH,
    SLIDE_S as SLIDE_S,
    ZOOM_HINT as ZOOM_HINT,
    ZOOM_TOO_BIG as ZOOM_TOO_BIG,
    ZOOM_ONLY_PICTURES as ZOOM_ONLY_PICTURES,
    ZOOM_NOT_READY as ZOOM_NOT_READY,
    ZOOM_FAILED as ZOOM_FAILED,
    SLIDE_ON as SLIDE_ON,
    SLIDE_OFF as SLIDE_OFF,
    SLIDE_END as SLIDE_END,
    FULL_HINT as FULL_HINT,
    PLAY_HINT as PLAY_HINT,
    LIVE_HINT as LIVE_HINT,
    SYSTEM_PLAY_HINT as SYSTEM_PLAY_HINT,
    SYSTEM_LIVE_HINT as SYSTEM_LIVE_HINT,
    FAILED_HINT as FAILED_HINT,
    OTHER_HINT as OTHER_HINT,
    OPEN_HINT as OPEN_HINT,
    BUSY_OP as BUSY_OP,
    LAST_POST as LAST_POST,
    FIRST_POST as FIRST_POST,
    FALLBACK_FLASH as FALLBACK_FLASH,
    PLAY_DELAY_MS as PLAY_DELAY_MS,
    SEEK_STEP_MS as SEEK_STEP_MS,
    _NUM as _NUM,
    _label_platform as _label_platform,
    _fmt_date as _fmt_date,
    _tags as _tags,
    natural_key as natural_key,
    build_pages as build_pages,
    fit_size as fit_size,
    read_image_fit as read_image_fit,
    read_image_full as read_image_full,
    _POSTER_SEQ as _POSTER_SEQ,
    video_poster as video_poster,
    fmt_ms as fmt_ms,
)
from .viewer_decode import _Decoder as _Decoder
from .viewer_canvas import _Canvas as _Canvas
from .viewer_player import _Controls as _Controls, _Player as _Player, _SeekSlider as _SeekSlider


# ====================================================================== in-app playback (v0.11)
_MM: object = None              # None = not probed yet, False = unavailable, else the three classes


def multimedia():
    """``(QMediaPlayer, QAudioOutput, QVideoWidget)``, or None when this build has no QtMultimedia (or
    ``OG_INAPP_PLAYER=0``): videos then go to the system player as before.  Probed once."""
    global _MM
    if _MM is None:
        if os.environ.get("OG_INAPP_PLAYER", "1") == "0":
            _MM = False
        else:
            try:
                from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
                from PySide6.QtMultimediaWidgets import QVideoWidget

                _MM = (QMediaPlayer, QAudioOutput, QVideoWidget)
            except Exception:  # noqa: BLE001 - ImportError / "DLL load failed" in a build without it
                _MM = False
    return _MM or None


# ====================================================================== window
class ViewerDialog(QDialog):
    """大图浏览.  ``host`` is the :class:`LibraryDialog` (``lib``, ``mark_seen``, ``set_favorite``, ``edit_tags``,
    ``delete_selected``, ``open_folders``, ``op_running``); ``rows`` its loaded rows (the dicts are shared, so
    in-place edits show on both sides), ``index`` the post to start with, ``query`` / ``total`` the dialog's
    query and match count for paging past the loaded rows."""

    def __init__(self, host, rows: list[dict], index: int = 0, query: dict | None = None, total: int | None = None,
                 parent=None):
        super().__init__(parent)
        self._ready = False                         # changeEvent fires inside setWindowFlags (styled app): wait
        self.host = host
        self.lib = host.lib
        self.rows: list[dict] = list(rows)
        self.query = dict(query or {})
        self.total = max(len(self.rows), int(total if total is not None else len(self.rows)))
        self.kind = self.query.get("kind")
        self.i = max(0, min(int(index), len(self.rows) - 1)) if self.rows else 0
        self.p = 0
        self.pages: list[dict] = []
        self._pages_of_id: dict[int, list[dict]] = {}
        self._shown_id: int | None = None
        self._more: FnWorker | None = None
        self._advance_after_load = False
        self._shut = False
        self.deleted: list[int] = []                  # ids sent to the recycle bin from here (tests)
        # in-app playback (v0.11): the player is created on the first video page
        self.player: _Player | None = None
        self._pending: tuple[str, bool] | None = None   # (file, live) waiting for the play timer
        self._user_play = False                         # the running load was asked for (Enter / Space / ▶)
        self.media_failed: dict[str, str] = {}          # file -> why it could not be played here
        self.fallbacks: list[str] = []                  # files handed to the system player after a failure (tests)
        self._muted, self._loop = self._media_prefs()
        # v0.13 原尺寸 / 全屏 / 幻灯片: one full-size picture at most (``_full``), decoded by ``_full_worker``
        self._full: tuple[str, QImage] | None = None
        self._full_want: str | None = None
        self._full_worker: FnWorker | None = None
        self.full_jobs = 0                              # full-size decodes started (tests)
        self._wheel_acc = 0
        self._normal_geo = None                         # the window's geometry before fullscreen
        self._was_max = False
        self.sliding = False
        self._slide_done: str = ""                      # the video whose end moved the slideshow on
        self.setWindowTitle("大图浏览")
        self.setWindowFlags(Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint | Qt.WindowMinMaxButtonsHint
                            | Qt.WindowCloseButtonHint)
        self.setModal(False)
        self.resize(*DEFAULT_SIZE)
        apply_studio_chrome(self, animate=False)

        self.decoder = _Decoder(self)
        self.decoder.ready.connect(self._decoded)
        # timers first: building the layout below may already resize the canvas (its slot starts _redecode)
        self._redecode = QTimer(self, interval=RESIZE_DELAY_MS, singleShot=True, timeout=self._redecode_current)
        self._flash_timer = QTimer(self, singleShot=True, timeout=self._flash_over)
        self._play_timer = QTimer(self, interval=PLAY_DELAY_MS, singleShot=True, timeout=self._start_pending)
        self._slide_timer = QTimer(self, singleShot=True, timeout=self._slide_tick)
        self.canvas = _Canvas()
        self.canvas.resized.connect(self._schedule_redecode)
        self.canvas.double_clicked.connect(lambda pos: self.toggle_zoom(pos))
        self.canvas.wheeled.connect(self._wheel)

        # ---- side panel
        self.title = QLabel()
        tf = QFont(self.font())
        tf.setPointSizeF(max(10.0, self.font().pointSizeF() * 1.25))
        tf.setBold(True)
        self.title.setFont(tf)
        self.title.setWordWrap(True)
        self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.meta = QLabel()
        self.meta.setWordWrap(True)
        self.position = QLabel()
        self.position.setForegroundRole(QPalette.PlaceholderText)
        self.position.setWordWrap(True)
        cap_head = QLabel("文案")
        cap_head.setForegroundRole(QPalette.PlaceholderText)
        self.caption = QPlainTextEdit()
        self.caption.setReadOnly(True)
        self.caption.setFocusPolicy(Qt.NoFocus)            # the arrow keys always walk the posts
        self.caption.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.caption.setPlaceholderText("暂无文案")
        self.caption.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.tags = QLabel()
        self.tags.setWordWrap(True)
        self.link = QLabel()
        self.link.setTextFormat(Qt.RichText)
        self.link.setOpenExternalLinks(True)
        self.link.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.link.setWordWrap(True)
        self.file_info = QLabel()
        self.file_info.setForegroundRole(QPalette.PlaceholderText)
        self.file_info.setWordWrap(True)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setVisible(False)

        def button(text: str, slot, tip: str = "") -> QPushButton:
            b = QPushButton(text)
            b.setAutoDefault(False)                        # Enter belongs to the picture (play), see keyPressEvent
            b.setDefault(False)
            # a mouse click leaves the keys with the picture (Space / Enter play, not "click the last button
            # again"); Tab still reaches every button and Enter / Space then act on the focused one
            b.setFocusPolicy(Qt.TabFocus)
            if tip:
                b.setToolTip(tip)
            b.clicked.connect(slot)
            return b

        self.btn_prev = button("‹ 上一个", self.prev_post, "上一个作品（←）")
        self.btn_next = button("下一个 ›", self.next_post, "下一个作品（→）")
        self.btn_fav = button("☆ 收藏", self.toggle_favorite, "收藏 / 取消收藏（F）")
        self.btn_tags = button("编辑标签…", self.edit_tags, "用逗号分隔多个标签")
        self.btn_play = button("▶ 播放", self.play, "播放或暂停，失败可用系统播放器")
        self.btn_open = button("用系统程序打开", self.open_external, "用系统程序打开当前文件")
        self.btn_folder = button("打开所在文件夹", self.open_folder, "在资源管理器中选中当前文件")
        self.btn_delete = button("删除到回收站…", self.delete_current,
                                 "移到回收站，含文案（Del）")
        self.btn_close = button("关闭", self.close, "关闭大图浏览（Esc）")
        style_dialog_buttons(
            primary=(self.btn_play,),
            danger=(self.btn_delete,),
            pill=(self.btn_prev, self.btn_next, self.btn_fav, self.btn_tags, self.btn_open, self.btn_folder, self.btn_close),
        )
        cap_head.setProperty("role", "muted")
        self.position.setProperty("role", "muted")
        self.file_info.setProperty("role", "muted")
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(6)
        for n, b in enumerate((self.btn_prev, self.btn_next, self.btn_fav, self.btn_tags, self.btn_play,
                               self.btn_open, self.btn_folder, self.btn_delete)):
            grid.addWidget(b, n // 2, n % 2)
        self.help = QLabel(HELP)
        self.help.setProperty("role", "muted")
        self.help.setWordWrap(True)
        self.help.setForegroundRole(QPalette.PlaceholderText)

        panel = QWidget()
        panel.setFixedWidth(PANEL_W)
        self.panel = panel                                  # (v0.13: hidden in fullscreen)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(4, 0, 0, 0)
        pl.addWidget(self.title)
        pl.addWidget(self.meta)
        pl.addWidget(self.position)
        pl.addSpacing(4)
        pl.addWidget(cap_head)
        pl.addWidget(self.caption, 1)
        pl.addWidget(self.tags)
        pl.addWidget(self.link)
        pl.addWidget(self.file_info)
        pl.addSpacing(4)
        pl.addLayout(grid)
        pl.addWidget(self.status)
        pl.addWidget(self.help)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_row.addWidget(self.btn_close)
        pl.addLayout(close_row)

        # the picture area: the canvas, or the video while one plays, with the playback bar under it
        self.controls = _Controls()
        self.controls.setVisible(False)
        self.controls.btn_mute.setChecked(self._muted)
        self.controls.btn_loop.setChecked(self._loop)
        self.controls.btn_play.clicked.connect(self.play)
        self.controls.btn_mute.toggled.connect(self.set_muted)
        self.controls.btn_loop.toggled.connect(self.set_loop)
        self.controls.slider.sliderMoved.connect(self._seek_to)
        self.media_stack = QStackedLayout()
        self.media_stack.addWidget(self.canvas)
        media = QVBoxLayout()
        media.setContentsMargins(0, 0, 0, 0)
        media.setSpacing(4)
        media.addLayout(self.media_stack, 1)
        media.addWidget(self.controls)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(8)
        lay.addLayout(media, 1)
        lay.addWidget(panel)
        self._lay = lay
        self._apply_colors()

        # keyboard: window-wide shortcuts (also while a button has the focus); Enter / Space: keyPressEvent
        self._shortcuts: list[QShortcut] = []
        for keys, slot in (((Qt.Key_Left,), self.prev_post), ((Qt.Key_Right,), self.next_post),
                           ((Qt.Key_Up, Qt.Key_PageUp), self.prev_file),
                           ((Qt.Key_Down, Qt.Key_PageDown), self.next_file),
                           ((Qt.Key_Home,), self.first_post), ((Qt.Key_End,), self.last_post),
                           ((Qt.Key_F,), self.toggle_favorite), ((Qt.Key_Delete,), self.delete_current),
                           (("Shift+Left",), lambda: self.seek_by(-SEEK_STEP_MS)),
                           (("Shift+Right",), lambda: self.seek_by(SEEK_STEP_MS)),
                           ((Qt.Key_M,), self.toggle_mute),
                           # v0.13: 原尺寸 / 全屏 / 幻灯片
                           ((Qt.Key_Z,), lambda: self.toggle_zoom()), ((Qt.Key_F11,), self.toggle_fullscreen),
                           ((Qt.Key_S,), self.toggle_slideshow)):
            for k in keys:
                sc = QShortcut(QKeySequence(k), self)
                sc.setContext(Qt.WindowShortcut)
                sc.setAutoRepeat(k not in (Qt.Key_F, Qt.Key_Delete, Qt.Key_M, Qt.Key_Z, Qt.Key_F11, Qt.Key_S))
                sc.activated.connect(slot)
                self._shortcuts.append(sc)

        self._started = False                     # the first post is rendered on the first show (real canvas size)
        self._restore_geometry()
        if not self.rows:
            self._render_empty()
        self.canvas.setFocus()
        app = QApplication.instance()
        if app is not None:                       # (disconnected in shutdown)
            app.focusWindowChanged.connect(self._keep_keys)
        self._ready = True

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if not self._started and not self._shut:
            self._started = True
            if self.rows:
                self.show_post(self.i)
            self.canvas.setFocus()

    # ------------------------------------------------------------------ theme / state
    def _apply_colors(self) -> None:
        self.status.setStyleSheet(f"color: {ui_hex('warn')}")

    def changeEvent(self, e) -> None:  # noqa: N802
        super().changeEvent(e)
        if getattr(self, "_ready", False) and \
                e.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self._apply_colors()
            self._render_link()
            self.canvas.update()
        if getattr(self, "_ready", False) and e.type() == QEvent.WindowStateChange and not self._shut \
                and not self.isFullScreen() and not self.panel.isVisible():
            self._restore_chrome()                        # (v0.13: fullscreen left by the system)

    @staticmethod
    def _ui_settings() -> QSettings:
        from ..core.settings import app_dir

        return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)

    def _restore_geometry(self) -> None:
        try:
            geo = self._ui_settings().value("viewer/geometry")
            if geo is not None:
                self.restoreGeometry(geo)
        except Exception:  # noqa: BLE001 - remembering the size must never break the window
            pass

    def _save_geometry(self) -> None:
        try:
            st = self._ui_settings()
            full = self.isFullScreen() and self._normal_geo is not None     # (v0.13: the size before F11)
            st.setValue("viewer/geometry", self._normal_geo if full else self.saveGeometry())
            st.sync()
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def _media_prefs(cls) -> tuple[bool, bool]:
        """(静音, 循环) remembered from the last time (default: sound on, loop on)."""
        try:
            st = cls._ui_settings()
            muted, loop = st.value("viewer/muted", False), st.value("viewer/loop", True)
            return str(muted).lower() in ("true", "1"), str(loop).lower() not in ("false", "0")
        except Exception:  # noqa: BLE001
            return False, True

    def _save_media_prefs(self) -> None:
        try:
            st = self._ui_settings()
            st.setValue("viewer/muted", bool(self._muted))
            st.setValue("viewer/loop", bool(self._loop))
            st.sync()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ current post / file
    @property
    def row(self) -> dict | None:
        return self.rows[self.i] if 0 <= self.i < len(self.rows) else None

    @property
    def page(self) -> dict | None:
        return self.pages[self.p] if 0 <= self.p < len(self.pages) else None

    def pages_of(self, row: dict) -> list[dict]:
        iid = int(row["id"])
        pages = self._pages_of_id.get(iid)
        if pages is None:
            try:
                files = self.lib.files_of(iid)
            except Exception:  # noqa: BLE001 - e.g. the database is locked right now
                files = []
            pages = build_pages(files, self.kind)
            if len(self._pages_of_id) > 256:
                self._pages_of_id.clear()
            self._pages_of_id[iid] = pages
        return pages

    def show_post(self, i: int, page: int = 0) -> None:
        """Show post ``i`` of the walk (clamped) at file ``page`` (negative: from the end)."""
        if self._shut or not self.rows:
            return
        self._unzoom(render=False)                         # (v0.13: the full-size picture goes with its page)
        self.i = max(0, min(int(i), len(self.rows) - 1))
        row = self.rows[self.i]
        self.pages = self.pages_of(row)
        n = len(self.pages)
        self.p = (n + page if page < 0 else page) if n else 0
        self.p = max(0, min(self.p, n - 1)) if n else 0
        if self._shown_id != row["id"]:
            self._shown_id = row["id"]
            if row.get("is_new"):
                try:
                    self.host.mark_seen([row])                # shown = seen (the 「新」 rule)
                except Exception:  # noqa: BLE001
                    pass
        self._render_panel()
        self._render_page()
        self._preload()
        self._maybe_fetch_more()
        self._arm_slide()

    def show_file(self, p: int) -> None:
        if not self.pages:
            return
        self._unzoom(render=False)
        self.p = max(0, min(int(p), len(self.pages) - 1))
        self._render_panel()
        self._render_page()
        self._preload()

    # ---- navigation (keys / buttons)
    def next_post(self) -> None:
        if self.i + 1 < len(self.rows):
            self.show_post(self.i + 1)
        elif self._can_load_more():
            self._advance_after_load = True
            self._maybe_fetch_more(force=True)
            self.flash("正在加载更多作品…", 2000)
        else:
            self.flash(LAST_POST, 2000)

    def prev_post(self) -> None:
        if self.i > 0:
            self.show_post(self.i - 1)
        else:
            self.flash(FIRST_POST, 2000)

    def first_post(self) -> None:
        if self.rows and self.i != 0:
            self.show_post(0)

    def last_post(self) -> None:
        if self.rows and self.i != len(self.rows) - 1:
            self.show_post(len(self.rows) - 1)

    def next_file(self) -> None:
        if self.p + 1 < len(self.pages):
            self.show_file(self.p + 1)

    def prev_file(self) -> None:
        if self.p > 0:
            self.show_file(self.p - 1)

    # ------------------------------------------------------------------ rendering
    def _render_empty(self) -> None:
        self.pages, self.p = [], 0
        self._unzoom(render=False)
        self._stop_media()
        self.controls.setVisible(False)
        self.canvas.set_content(None, message="没有可显示的作品")
        for w in (self.title, self.meta, self.position, self.tags, self.link, self.file_info):
            w.setText("")
        self.caption.setPlainText("")
        for b in (self.btn_prev, self.btn_next, self.btn_fav, self.btn_tags, self.btn_play, self.btn_open,
                  self.btn_folder, self.btn_delete):
            b.setEnabled(False)

    def _counter(self) -> str:
        return f"{self.p + 1} / {len(self.pages)}" if len(self.pages) > 1 else ""

    def _render_panel(self) -> None:
        row = self.row
        if row is None:
            self._render_empty()
            return
        author = row.get("author") or row.get("work_id") or "—"
        self.title.setText(self.title.fontMetrics().elidedText(author, Qt.ElideRight, PANEL_W - 24))
        self.title.setToolTip(author)
        current = self.page
        title = "内容详情" if current and current["kind"] in ("audio", "subtitle", "document") else "大图浏览"
        self.setWindowTitle(f"{title} · {author}")
        parts = (_label_platform(row.get("platform") or ""), _fmt_date(row.get("date") or ""),
                 f"作品ID {row.get('work_id')}" if row.get("work_id") else "")
        self.meta.setText(" · ".join(x for x in parts if x))
        total = max(self.total, len(self.rows))
        pos = f"第 {self.i + 1} / {total} 个作品"
        if len(self.pages) > 1:
            pos += f" · 第 {self.p + 1} / {len(self.pages)} 个文件"
        self.position.setText(pos)
        cap = row.get("caption") or ""
        if self.caption.toPlainText() != cap:
            self.caption.setPlainText(cap)
        tl = _tags(row)
        self.tags.setText("标签：" + ("、".join(tl) if tl else "（无）"))
        self._render_link()
        pg = self.page
        if pg is not None:
            name = self.file_info.fontMetrics().elidedText(os.path.basename(pg["path"]), Qt.ElideMiddle, PANEL_W - 24)
            info = [name, fmt_bytes(pg.get("size") or 0)]
            self.file_info.setToolTip(pg["path"])
            shown = self.decoder.shown_size(pg["path"]) if pg["kind"] == "image" else QSize()
            if pg["kind"] == "image" and shown.isValid() and not shown.isEmpty():
                info.append(f"{shown.width()}×{shown.height()}")
            elif pg["kind"] == "video":
                info.append("视频")
            elif pg["kind"] in KIND_LABELS:
                info.append(KIND_LABELS[pg["kind"]])
            if pg.get("live"):
                info.append("实况照片")
            self.file_info.setText(" · ".join(info))
        else:
            self.file_info.setText("这个作品的文件已不在索引中")
        fav = bool(row.get("favorite"))
        self.btn_fav.setText("★ 已收藏" if fav else "☆ 收藏")
        has_page = pg is not None
        self.btn_play.setEnabled(bool(self._play_target()))
        self.btn_open.setEnabled(has_page)
        self.btn_folder.setEnabled(True)
        self.btn_fav.setEnabled(True)
        self.btn_tags.setEnabled(True)
        self.btn_delete.setEnabled(True)
        self.btn_prev.setEnabled(self.i > 0)
        self.btn_next.setEnabled(self.i + 1 < len(self.rows) or self._can_load_more())

    def _render_link(self) -> None:
        row = self.row
        url = (row or {}).get("url") or ""
        if not url:
            self.link.setText("原链接：（无）")
            self.link.setToolTip("")
            return
        # a URL has no break opportunities: it gets its own line, elided in the middle to the panel's width
        shown = self.link.fontMetrics().elidedText(url, Qt.ElideMiddle, PANEL_W - 24)
        esc = url.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
        txt = shown.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.link.setText(f'原链接：<br><a href="{esc}" style="color:{ui_hex("running")}">{txt}</a>')
        self.link.setToolTip(url)

    def _render_page(self) -> None:
        pg = self.page
        self._sync_media(pg)
        if pg is None:
            self.canvas.set_content(None, message="这个作品的文件已不在索引中（可能已被删除）")
            return
        counter = self._counter()
        path = pg["path"]
        if pg["kind"] not in ("image", "video"):
            label = KIND_LABELS.get(pg["kind"], "文件")
            hint = OTHER_HINT if pg["kind"] == "other" else f"{label}仅显示文件详情；点「用系统程序打开」查看"
            self.canvas.set_content(None, counter=counter, message=os.path.basename(path), hint=hint)
            return
        if not os.path.isfile(path):
            self.canvas.set_content(None, counter=counter, video=pg["kind"] == "video",
                                    message="文件不存在：" + os.path.basename(path))
            return
        box = self.canvas.picture_box()
        hit, img, native, err = self.decoder.lookup(path, box)
        video, live = pg["kind"] == "video", bool(pg.get("live"))
        target, _live = self._media_target(pg)
        failed = self.media_failed.get(target, "") if target else ""
        inapp = bool(target) and multimedia() is not None and not failed
        if video:
            hint = PLAY_HINT if inapp else (FAILED_HINT if failed else SYSTEM_PLAY_HINT)
        elif live:
            hint = LIVE_HINT if inapp else SYSTEM_LIVE_HINT
        else:
            hint = ""
        why = ("程序内无法播放：" + failed) if (failed and video) else ""
        if hit and img is None:
            self.canvas.set_content(None, counter=counter, video=video, live=live,
                                    message=why if video else err, hint=hint or OPEN_HINT)
            return
        if img is not None:
            self.canvas.set_content(img, native, counter=counter, video=video, live=live, message=why, hint=hint)
        else:
            self.canvas.set_content(None, counter=counter, video=video, live=live,
                                    message=why or ("正在读取视频画面…" if video else "正在加载…"), hint=hint)
        if not hit:
            self.decoder.request(path, pg["kind"], box, front=True)

    # ------------------------------------------------------------------ in-app playback (v0.11)
    @staticmethod
    def _media_target(pg: dict | None) -> tuple[str, bool]:
        """(file to play in the window, is it a Live Photo's motion part) of page ``pg``; ('', False) for none."""
        if pg is None:
            return "", False
        if pg.get("live") and pg["kind"] == "image":
            return pg["live"], True
        if pg["kind"] == "video":
            return pg["path"], False
        return "", False

    def _sync_media(self, pg: dict | None) -> None:
        """Called whenever a page is rendered: a new video / Live Photo page starts playing after
        ``PLAY_DELAY_MS`` (fast ←/→ starts nothing), any other page stops the player and lets go of the file."""
        target, live = self._media_target(pg)
        if self.canvas.zoom is not None:                    # (v0.13: a zoomed still - its motion part waits)
            self._stop_media()
            self.controls.setVisible(False)
            return
        current = self.player.path if self.player is not None else ""
        pending = self._pending[0] if self._pending else ""
        if target and target in (current, pending):
            return
        self._stop_media()
        can = (bool(target) and not self._shut and multimedia() is not None and target not in self.media_failed
               and os.path.isfile(target))
        self.controls.setVisible(can)
        if can:
            self.controls.set_live(live)
            self.controls.set_playing(True)
            self.controls.set_position(0, 0)
            self._pending, self._user_play = (target, live), False
            self._play_timer.start()

    def _stop_media(self) -> None:
        """Stop playing (if anything plays) and show the canvas again; the file is released."""
        self._play_timer.stop()
        self._pending = None
        if self.player is not None:
            self.player.release()
        self.btn_play.setText("▶ 播放")
        if self.media_stack.currentWidget() is not self.canvas:
            self.media_stack.setCurrentWidget(self.canvas)

    def release_media(self, item_ids=None) -> None:
        """The library is about to move files away: stop the player (only when it shows one of ``item_ids``)."""
        row = self.row
        if item_ids is None or (row is not None and int(row["id"]) in {int(i) for i in item_ids}):
            self._stop_media()

    def _ensure_player(self) -> _Player | None:
        global _MM
        if self.player is not None:
            return self.player
        mm = multimedia()
        if mm is None:
            return None
        try:
            p = _Player(mm, self)
        except Exception:  # noqa: BLE001 - a broken multimedia installation: back to the system player
            _MM = False
            return None
        if not p.available:                               # no media backend in this build
            p.dispose()
            _MM = False
            return None
        self.player = p
        self.media_stack.addWidget(p.video)
        p.first_frame.connect(self._first_frame)
        p.failed.connect(self._media_error, Qt.QueuedConnection)    # never re-enter the player from its signal
        p.changed.connect(self._update_controls)
        for w in [p.video, *p.video.findChildren(QWidget)]:
            w.installEventFilter(self)                    # a click on the picture = play / pause
        return p

    def _start_pending(self) -> None:
        if self._shut or not self._pending:
            return
        path, live = self._pending
        self._pending = None
        p = self._ensure_player()
        if p is None:                                      # no in-app playback after all
            self.controls.setVisible(False)
            self._render_page()
            if self._user_play:                            # asked for (Enter / Space / ▶): the system player
                self._user_play = False
                self._system_open(path)
            return
        # (v0.13: during a slideshow a video plays once, to its end)
        self._slide_done = ""
        p.load(path, muted=True if live else self._muted, loop=True if live else (self._loop and not self.sliding))
        self._update_controls()

    def _first_frame(self) -> None:
        if self.player is not None and self.player.path and not self._shut:
            if self.canvas.hasFocus():
                # the canvas is about to be hidden: its focus would move into the video widget's embedded native
                # window, which keeps Space / Enter / ←/→ from this dialog on a real desktop -> the dialog keeps it
                self.setFocus(Qt.OtherFocusReason)
            self.media_stack.setCurrentWidget(self.player.video)

    def _keep_keys(self, w) -> None:
        """``focusWindowChanged``: the video's embedded window took the keyboard focus (a click on the picture):
        hand it back to this dialog, whose shortcuts and ``keyPressEvent`` serve the keys."""
        if self._shut or w is None or not self.isVisible() or w is self.windowHandle():
            return
        if self.player is None or self.media_stack.currentWidget() is not self.player.video:
            return
        if any(w is t.windowHandle() for t in QApplication.topLevelWidgets()):
            return                                        # another window of the app (a dialog, the main window)
        self.activateWindow()
        self.setFocus(Qt.OtherFocusReason)

    def _media_error(self, path: str, why: str) -> None:
        if self._shut:
            return
        self.media_failed[path] = why
        if self.player is None or self.player.path != path:
            return
        user = self._user_play
        self._stop_media()
        self.controls.setVisible(False)
        self._render_page()                               # the still with the reason and the system-player hint
        if user:
            self._system_open(path, fallback=True)
        self._arm_slide()                                 # (v0.13: a slideshow does not wait for it)

    def _update_controls(self, *_) -> None:
        p = self.player
        if p is None or not p.path or self._shut:
            return
        self.controls.set_playing(p.playing)
        self.btn_play.setText("⏸ 暂停" if p.playing else "▶ 播放")      # the side panel's button says it too
        self.controls.set_position(p.player.position(), p.player.duration())
        if self.sliding and self._slide_done != p.path and not self._media_target(self.page)[1] \
                and p.player.mediaStatus() == type(p.player).MediaStatus.EndOfMedia:
            self._slide_done = p.path                     # (v0.13) a slideshow moves on once the video ended
            QTimer.singleShot(0, self, self._slide_next)

    def _media_loaded(self) -> bool:
        return self.player is not None and bool(self.player.path)

    def _seek_to(self, ms: int) -> None:
        if self._media_loaded():
            self.player.player.setPosition(int(ms))

    def seek_by(self, ms: int) -> None:
        """Shift+← / Shift+→: jump in the playing video (not in a Live Photo)."""
        _target, live = self._media_target(self.page)
        if self._media_loaded() and not live:
            self.player.seek_by(ms)

    def set_muted(self, on: bool) -> None:
        self._muted = bool(on)
        if self.controls.btn_mute.isChecked() != self._muted:
            self.controls.btn_mute.blockSignals(True)
            self.controls.btn_mute.setChecked(self._muted)
            self.controls.btn_mute.blockSignals(False)
            self.controls.mark_switches()
        _target, live = self._media_target(self.page)
        if self._media_loaded() and not live:
            self.player.audio.setMuted(self._muted)
        self._save_media_prefs()

    def toggle_mute(self) -> None:
        """M: 静音 / 取消静音 (only while a video page shows its bar)."""
        if self.controls.isVisible() and self.controls.btn_mute.isVisible():
            self.set_muted(not self._muted)

    def set_loop(self, on: bool) -> None:
        self._loop = bool(on)
        if self.controls.btn_loop.isChecked() != self._loop:
            self.controls.btn_loop.blockSignals(True)
            self.controls.btn_loop.setChecked(self._loop)
            self.controls.btn_loop.blockSignals(False)
            self.controls.mark_switches()
        _target, live = self._media_target(self.page)
        if self._media_loaded() and not live:
            self.player.set_loop(self._loop)
        self._save_media_prefs()

    @property
    def media_path(self) -> str:
        """The file the player holds right now ('' = none; tests)."""
        return self.player.path if self.player is not None else ""

    def eventFilter(self, obj, e) -> bool:  # noqa: N802 - Qt override
        p = self.player
        if p is not None and e.type() == QEvent.MouseButtonRelease and e.button() == Qt.LeftButton and \
                (obj is p.video or p.video.isAncestorOf(obj)):
            self.play()
            return True
        if p is not None and e.type() == QEvent.Wheel and (obj is p.video or p.video.isAncestorOf(obj)):
            self._wheel(int(e.angleDelta().y()), e.position().toPoint())    # (v0.13) over a video too
            return True
        return super().eventFilter(obj, e)

    def _decoded(self, path: str) -> None:
        pg = self.page
        if pg is not None and pg["path"] == path and not self._shut:
            self._render_page()
            self._render_panel()                          # the dimensions are known now

    def _preload(self) -> None:
        """Queue the neighbours behind the current picture: next / previous file, next / previous post."""
        box = self.canvas.picture_box()
        want: list[dict] = []
        if self.p + 1 < len(self.pages):
            want.append(self.pages[self.p + 1])
        for j in (self.i + 1, self.i - 1):
            if 0 <= j < len(self.rows):
                pages = self.pages_of(self.rows[j])
                if pages:
                    want.append(pages[0])
        if self.p > 0:
            want.append(self.pages[self.p - 1])
        keep = {pg["path"] for pg in want}
        cur = self.page
        if cur is not None:
            keep.add(cur["path"])
        self.decoder.retain(keep)
        for pg in want:
            if pg["kind"] == "image" and os.path.isfile(pg["path"]):
                self.decoder.request(pg["path"], "image", box)

    def _schedule_redecode(self) -> None:
        if not self._shut:
            self._redecode.start()

    def _redecode_current(self) -> None:
        """The window grew: a picture decoded for the smaller size is decoded again (the old one shows meanwhile)."""
        if self._shut:
            return
        pg = self.page
        if pg is not None and pg["kind"] == "image":
            hit, _img, _native, _err = self.decoder.lookup(pg["path"], self.canvas.picture_box())
            if not hit:
                self.decoder.request(pg["path"], "image", self.canvas.picture_box(), front=True)

    # ------------------------------------------------------------------ paging past the loaded rows
    def _can_load_more(self) -> bool:
        return bool(self.rows) and len(self.rows) < self.total

    def _maybe_fetch_more(self, force: bool = False) -> None:
        if self._shut or self._more is not None or not self._can_load_more():
            return
        if not force and self.i < len(self.rows) - PREFETCH_ROWS:
            return
        last = self.rows[-1]
        lib, q = self.lib, dict(self.query)
        after = page_after(last, q.get("sort"))            # keyset of the dialog's sort order

        def run(stop):
            try:
                return lib.search(limit=PAGE, after=after, **q)
            finally:
                lib.close()                               # this worker thread's own sqlite connection

        w = FnWorker(run)
        self._more = w
        w.done.connect(self._more_done)
        w.start()

    def _more_done(self, rows, error) -> None:
        w, self._more = self._more, None
        if w is not None:
            release(w)
        if self._shut:
            return
        if error or not rows:
            self.total = len(self.rows)                   # nothing more to load (or the index shrank)
        else:
            known = {r["id"] for r in self.rows}
            self.rows.extend(r for r in rows if r["id"] not in known)
        advance, self._advance_after_load = self._advance_after_load, False
        if advance and self.i + 1 < len(self.rows):
            self.show_post(self.i + 1)
        else:
            self._render_panel()

    # ------------------------------------------------------------------ actions (the library's code paths)
    def flash(self, text: str, ms: int = FLASH_MS) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))
        if self.isFullScreen():                           # (v0.13: the side panel is hidden: on the picture)
            self.canvas.toast = text
            self.canvas.update()
        if ms > 0:
            self._flash_timer.start(ms)

    def _flash_over(self) -> None:
        self.status.setVisible(False)
        if self.canvas.toast:
            self.canvas.toast = ""
            self.canvas.update()

    def toggle_favorite(self) -> None:
        row = self.row
        if row is None:
            return
        on = not row.get("favorite")
        self.host.set_favorite([row], on)
        self._render_panel()
        self.flash("已收藏" if on else "已取消收藏", 2000)

    def edit_tags(self) -> None:
        row = self.row
        if row is None:
            return
        if self.host.edit_tags([row]):
            self._render_panel()

    def _play_target(self) -> str:
        """What Enter / Space opens: a video, a Live Photo's motion part, or a file the viewer cannot show (an
        unknown type, a picture that failed to decode); '' for a plain picture."""
        pg = self.page
        if pg is None:
            return ""
        if pg.get("live") and pg["kind"] == "image":
            return pg["live"]
        if pg["kind"] in ("video", "other"):
            return pg["path"]
        if pg["kind"] != "image":
            return ""
        hit, img, _native, _err = self.decoder.lookup(pg["path"], self.canvas.picture_box())
        return pg["path"] if hit and img is None else ""

    def play(self) -> bool:
        """Enter / Space / 「▶ 播放」 / a click on the video.  A video or Live Photo plays / pauses in the window
        (a play asked for here that cannot be decoded goes on in the system player at once); without in-app
        playback - or for a file that failed - :meth:`_play_target` opens in the system player / program, as
        does an unknown or undecodable file.  Nothing for a plain picture."""
        target, live = self._media_target(self.page)
        if target and self.zoomed:
            self._unzoom(render=False)                    # (v0.13: the motion part covers the zoomed still)
        if target and multimedia() is not None and target not in self.media_failed:
            if not os.path.isfile(target):
                self.flash("文件不存在：" + os.path.basename(target))
                return False
            if self.player is not None and self.player.path == target:
                self.player.toggle()
                self._update_controls()
                return True
            self._play_timer.stop()                       # not started yet (or stopped): start now, on request
            self._pending, self._user_play = (target, live), True
            self.controls.setVisible(True)
            self._start_pending()
            return True
        target = self._play_target()
        if not target:
            return False
        if not os.path.isfile(target):
            self.flash("文件不存在：" + os.path.basename(target))
            return False
        self._system_open(target)
        return True

    def _system_open(self, path: str, fallback: bool = False) -> None:
        """The system player / program; ``fallback``: after an in-app play failed (flash why)."""
        if fallback:
            self.fallbacks.append(path)
            self.flash(FALLBACK_FLASH)
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def open_external(self) -> bool:
        """「用系统程序打开」: the current file with its default program."""
        pg = self.page
        if pg is None:
            return False
        if not os.path.isfile(pg["path"]):
            self.flash("文件不存在：" + os.path.basename(pg["path"]))
            return False
        QDesktopServices.openUrl(QUrl.fromLocalFile(pg["path"]))
        return True

    def open_folder(self) -> None:
        """「打开所在文件夹」: Explorer with the file shown here selected (the library's own code path)."""
        row, pg = self.row, self.page
        if row is not None:
            self.host.open_folders([row], select=pg["path"] if pg is not None else None)

    def delete_current(self) -> bool:
        """Del: the library's own 「删除到回收站…」 (same confirmation, same background Recycle-Bin operation, never
        a hard delete) for this post, then on to the next one (the previous one at the end; closes when none is
        left).  Returns True when the deletion started."""
        row = self.row
        if row is None:
            return False
        if not trash.available():
            self.flash(trash.NO_BIN, 6000)
            return False
        if getattr(self.host, "op_running", False):
            self.flash(BUSY_OP)
            return False
        self._stop_media()                                # a playing file is locked: let go of it first
        if not self.host.delete_selected([row]):
            self._render_page()                           # declined (or refused: the host said why): play on
            return False
        self.deleted.append(int(row["id"]))
        self._pages_of_id.pop(int(row["id"]), None)
        del self.rows[self.i]
        self.total = max(len(self.rows), self.total - 1)
        self._shown_id = None
        if not self.rows:
            self.flash("这个作品已移到回收站，没有更多作品了", 0)
            self._render_empty()
            QTimer.singleShot(600, self, self.close)
            return True
        self.show_post(min(self.i, len(self.rows) - 1))
        self.flash("已移到回收站（可在回收站还原）", 3000)
        return True

    # ------------------------------------------------------------------ v0.13 原尺寸 (Z / double-click / wheel)
    @property
    def zoomed(self) -> bool:
        return self.canvas.zoom is not None

    def toggle_zoom(self, pos=None) -> bool:
        """Z / a double-click on the picture: fit <-> 原尺寸 (1:1, around ``pos``).  Pictures only."""
        if self.zoomed:
            self._unzoom()
            return True
        return self.zoom_to(1.0, pos)

    def zoom_to(self, scale: float, pos=None) -> bool:
        pg = self.page
        if pg is None or pg["kind"] != "image" or not os.path.isfile(pg["path"]):
            self.flash(ZOOM_ONLY_PICTURES, 2000)
            return False
        hit, img, native, _err = self.decoder.lookup(pg["path"], self.canvas.picture_box())
        shown = self.decoder.shown_size(pg["path"])
        if img is None or not shown.isValid() or shown.isEmpty():
            self.flash(ZOOM_NOT_READY if not hit else ZOOM_FAILED, 2000)
            return False
        self._play_timer.stop()                            # a Live Photo: the still, not its motion part
        self._stop_media()
        self.controls.setVisible(False)
        self.canvas.shown = QSize(shown)
        self.canvas.set_zoom(scale, pos)
        if native:
            self.canvas.full = img                         # decoded at its own size already: nothing more to hold
        else:
            self._request_full(pg["path"])
        self._wheel_acc = 0
        self.flash(ZOOM_HINT, 3000)
        return True

    def zoom_by(self, factor: float, pos=None) -> None:
        """The wheel while zoomed: zoom around the cursor; down to the fitted size means back to fit."""
        if not self.zoomed:
            return
        new = float(self.canvas.zoom) * float(factor)
        if new <= self.canvas.fit_scale() * 1.001:
            self._unzoom()
        else:
            self.canvas.set_zoom(new, pos)

    def _unzoom(self, render: bool = True) -> None:
        if not self.zoomed:
            return
        self.canvas.set_zoom(None)
        self._drop_full()
        self._wheel_acc = 0
        if render:
            self._render_page()                           # (a Live Photo plays its motion part again)

    def _wheel(self, delta: int, pos) -> None:
        """Not zoomed: the wheel walks the posts (down = next); zoomed: it zooms around the cursor."""
        if not delta:
            return
        if self.zoomed:
            self.zoom_by(ZOOM_STEP ** (delta / WHEEL_NOTCH), pos)
            return
        self._wheel_acc += int(delta)
        while self._wheel_acc >= WHEEL_NOTCH:
            self._wheel_acc -= WHEEL_NOTCH
            self.prev_post()
        while self._wheel_acc <= -WHEEL_NOTCH:
            self._wheel_acc += WHEEL_NOTCH
            self.next_post()

    # ---- the one full-size picture
    @property
    def full_image(self) -> QImage | None:
        """The full-size picture held for 原尺寸 (None when none is held; tests)."""
        return self._full[1] if self._full is not None else None

    def _request_full(self, path: str) -> None:
        if self._full is not None and self._full[0] == path:
            self.canvas.full = self._full[1]
            self.canvas.update()
            return
        self._drop_full()
        self._full_want = path
        if self._full_worker is None:                     # one decode at a time: the next waits for it
            self._start_full(path)

    def _start_full(self, path: str) -> None:
        def run(stop):
            if stop():
                return path, None
            return path, read_image_full(path)

        w = FnWorker(run)                                 # no Qt parent: see qthreads.release
        self._full_worker = w
        w.done.connect(self._full_done)
        self.full_jobs += 1
        w.start()

    def _full_done(self, result, error) -> None:
        w, self._full_worker = self._full_worker, None
        if w is not None:
            release(w)
        if self._shut:
            return
        path, img = result if result else (None, None)
        want, pg = self._full_want, self.page
        if path is not None and path == want and self.zoomed and pg is not None and pg["path"] == path:
            self._full_want = None
            if img is not None:
                self._full = (path, img)
                self.canvas.full = img
                self.canvas.update()
            else:
                # (v0.13 final review) beyond Qt's allocation limit (256 MB: a 9000 x 8000 photo, a very long 长图):
                # never the fitted picture blown up under a 「100%」 - back to fit, and say why
                self._unzoom()
                self.flash(ZOOM_TOO_BIG, 4000)
        elif want is not None:
            self._start_full(want)                        # another page asked meanwhile (the old result is dropped)

    def _drop_full(self) -> None:
        """Let go of the full-size picture (a decode still running is dropped when it ends)."""
        self._full = None
        self._full_want = None
        self.canvas.full = None

    # ------------------------------------------------------------------ v0.13 全屏 (F11)
    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self.isFullScreen())

    def set_fullscreen(self, on: bool) -> None:
        """F11: the picture fills the screen, the side panel is hidden; leaving puts the panel, the margins and the
        window (its size, or maximized) back."""
        if bool(on) == self.isFullScreen() or self._shut:
            return
        if on:
            self._normal_geo = self.saveGeometry()
            self._normal_rect = self.geometry()
            self._was_max = self.isMaximized()
            self.panel.setVisible(False)
            self._lay.setContentsMargins(0, 0, 0, 0)
            self._lay.setSpacing(0)
            self.showFullScreen()
            self.flash(FULL_HINT, 2500)
        else:
            self._restore_chrome()
            if self._was_max:
                self.showMaximized()
            else:
                self.showNormal()                         # (Qt puts back the geometry it had)
                rect = getattr(self, "_normal_rect", None)
                if rect is not None and self.geometry() != rect:
                    self.setGeometry(rect)
        self.canvas.setFocus()

    def _restore_chrome(self) -> None:
        """The side panel and the margins back (leaving fullscreen, also by the system: Win+↓ ...)."""
        self.panel.setVisible(True)
        self._lay.setContentsMargins(8, 8, 8, 8)
        self._lay.setSpacing(8)
        self.canvas.toast = ""
        self.canvas.update()

    # ------------------------------------------------------------------ v0.13 幻灯片 (S)
    def toggle_slideshow(self) -> None:
        if self.sliding:
            self.stop_slideshow()
            self.flash(SLIDE_OFF, 2000)
            return
        if not self.rows:
            return
        self.sliding = True
        self._slide_done = ""
        if self._media_loaded() and not self._media_target(self.page)[1]:
            self.player.set_loop(False)                   # a video plays to its end, then the next post
        self._arm_slide()
        self.flash(SLIDE_ON.format(n=SLIDE_S), 3000)

    def stop_slideshow(self) -> None:
        self.sliding = False
        self._slide_timer.stop()
        if self._media_loaded() and not self._media_target(self.page)[1]:
            self.player.set_loop(self._loop)

    def _arm_slide(self) -> None:
        if self.sliding and not self._shut:
            self._slide_timer.start(int(SLIDE_S * 1000))

    def _plays_to_end(self) -> bool:
        """The page shows a video that plays (or is about to play) in the window: the slideshow waits for its end."""
        target, live = self._media_target(self.page)
        if not target or live or target in self.media_failed or multimedia() is None:
            return False
        if self._pending and self._pending[0] == target:
            return True
        if self.media_path != target:
            return False
        mp = self.player.player                           # (it ended before the slideshow started: no end to wait for)
        return mp.mediaStatus() != type(mp).MediaStatus.EndOfMedia

    def _slide_tick(self) -> None:
        if not self.sliding or self._shut:
            return
        if self._plays_to_end():
            return                                        # (_update_controls moves on at its end)
        self._slide_next()

    def _slide_next(self) -> None:
        if not self.sliding or self._shut:
            return
        if self.i + 1 < len(self.rows) or self._can_load_more():
            self.next_post()
            self._arm_slide()
        else:
            self.stop_slideshow()
            self.flash(SLIDE_END, 3000)

    # ------------------------------------------------------------------ keys
    def keyPressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if e.key() == Qt.Key_Escape and self.isFullScreen():
            self.set_fullscreen(False)                    # (v0.13) Esc leaves fullscreen first, the next one closes
            e.accept()
            return
        if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space) and \
                not (e.modifiers() & ~Qt.KeypadModifier):
            fw = QApplication.focusWidget()
            if isinstance(fw, QAbstractButton) and fw.window() is self:
                fw.click()                                # Enter on a focused button acts on that button
            else:
                self.play()
            e.accept()
            return
        super().keyPressEvent(e)

    # ------------------------------------------------------------------ lifetime
    def shutdown(self) -> None:
        """Stop everything that runs for this window - idempotent, never blocks (see the module docstring)."""
        if self._shut:
            return
        self._shut = True
        app = QApplication.instance()
        if app is not None:
            try:
                app.focusWindowChanged.disconnect(self._keep_keys)
            except (RuntimeError, TypeError):
                pass
        self._redecode.stop()
        self._flash_timer.stop()
        self._play_timer.stop()
        self._slide_timer.stop()
        self.sliding = False
        self._pending = None
        self._save_geometry()
        p, self.player = self.player, None                # stopped, the file let go, then deleted
        if p is not None:
            self.media_stack.setCurrentWidget(self.canvas)
            p.dispose()
        self.decoder.shutdown()
        self._drop_full()
        self.canvas.set_zoom(None)
        for name in ("_more", "_full_worker"):
            w = getattr(self, name)
            setattr(self, name, None)
            if w is not None:
                w.cancel()
                disconnect_all(w.done)
                release(w)

    @property
    def running_threads(self) -> int:
        """Worker threads of this window still referenced (tests): 0 after ``shutdown``."""
        return (int(self.decoder._worker is not None) + int(self._more is not None)
                + int(self._full_worker is not None))

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override (Esc / reject / accept end here)
        self.shutdown()
        super().done(r)

    def closeEvent(self, e) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(e)
