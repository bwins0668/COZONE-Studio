"""大图浏览的程序内播放栈 (从 gui/viewer.py 拆出, v0.43)。

``_SeekSlider`` (点击跳转的进度条)、``_Controls`` (▶/⏸、进度、时间、静音/循环) 与 ``_Player``
(一个窗口一个 ``QMediaPlayer``)。``_Player`` 的媒体类由 ``ViewerDialog._ensure_player`` 注入
(``_Player(classes, ...)``)，本模块不探测 QtMultimedia、不碰 ``viewer._MM``。``viewer.py`` 重新导出这三个名字。
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QUrl, Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QSlider, QStyle, QStyleOptionSlider, QToolButton, QWidget)

from .qthreads import disconnect_all
from .viewer_media import fmt_ms


class _SeekSlider(QSlider):
    """A seek bar: a click on the groove jumps there (and can be dragged on), not one page step."""

    def mousePressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if e.button() == Qt.LeftButton and self.maximum() > self.minimum():
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            st = self.style()
            groove = st.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
            handle = st.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
            pos = e.position().toPoint()
            if not handle.contains(pos):
                span = max(1, groove.width() - handle.width())
                x = pos.x() - groove.x() - handle.width() // 2
                v = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), max(0, min(span, x)), span)
                self.setValue(v)
                self.sliderMoved.emit(v)
        super().mousePressEvent(e)


class _Controls(QWidget):
    """The bar under a video: ▶ / ⏸, the seek bar, the time, 静音 and 循环.  A Live Photo shows a short note
    instead of the seek bar and the switches (it always plays muted in a loop)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.btn_play = QToolButton()
        self.btn_play.setText("⏸")
        self.btn_play.setToolTip("播放 / 暂停（空格）")
        self.btn_play.setAccessibleName("播放或暂停")
        self.slider = _SeekSlider(Qt.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.setToolTip("跳转（Shift+←/→ 快退或快进）")
        self.slider.setAccessibleName("播放进度")
        self.time = QLabel(fmt_ms(0) + " / " + fmt_ms(0))
        self.time.setForegroundRole(QPalette.PlaceholderText)
        self.live = QLabel("实况照片 · 静音循环播放")
        self.live.setForegroundRole(QPalette.PlaceholderText)
        self.btn_mute = QToolButton()
        self.btn_mute.setText("静音")
        self.btn_mute.setCheckable(True)
        self.btn_mute.setToolTip("切换静音（M），记住设置")
        self.btn_loop = QToolButton()
        self.btn_loop.setText("循环")
        self.btn_loop.setCheckable(True)
        self.btn_loop.setToolTip("循环播放，记住设置")
        for b in (self.btn_mute, self.btn_loop):
            b.setObjectName("mediaSwitch")                # app QSS: an accent fill while on (gui/app.py)
            b.toggled.connect(lambda *_: self.mark_switches())
        for w in (self.btn_play, self.slider, self.btn_mute, self.btn_loop):
            w.setFocusPolicy(Qt.NoFocus)                  # the keys stay with the window (←/→ switch posts)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(self.btn_play)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.live, 1)
        lay.addWidget(self.time)
        lay.addWidget(self.btn_mute)
        lay.addWidget(self.btn_loop)
        self.set_live(False)

    def set_live(self, live: bool) -> None:
        self.live.setVisible(live)
        for w in (self.slider, self.time, self.btn_mute, self.btn_loop):
            w.setVisible(not live)

    def set_playing(self, playing: bool) -> None:
        self.btn_play.setText("⏸" if playing else "▶")

    def mark_switches(self) -> None:
        """「✓ 静音」 / 「✓ 循环」 while on: the checked shade alone is hardly visible in either theme."""
        for b, name in ((self.btn_mute, "静音"), (self.btn_loop, "循环")):
            b.setText(("✓ " if b.isChecked() else "") + name)

    def set_position(self, pos: int, dur: int) -> None:
        if dur >= 0 and self.slider.maximum() != dur:
            self.slider.setRange(0, max(0, int(dur)))
        if not self.slider.isSliderDown():
            self.slider.setValue(max(0, int(pos)))
        self.time.setText(f"{fmt_ms(pos)} / {fmt_ms(dur)}")


class _Player(QObject):
    """One ``QMediaPlayer`` (+ audio output + ``QVideoWidget``) for a viewer window; plays one file at a time.

    ``load(path, muted, loop)`` starts it, ``release()`` stops it and lets go of the file (``setSource(QUrl())``),
    ``dispose()`` deletes everything.  Signals: ``first_frame`` (the first picture of the file arrived - the
    window shows the video then), ``failed(path, message)`` (Chinese), ``changed`` (state / position)."""

    first_frame = Signal()
    failed = Signal(str, str)
    changed = Signal()

    def __init__(self, classes, parent=None):
        super().__init__(parent)
        media_player, audio_output, video_widget = classes
        self.player = media_player(self)
        self.audio = audio_output(self)
        self.player.setAudioOutput(self.audio)
        from .audio_routing import follow_default_audio_output

        follow_default_audio_output(self.audio, player=self.player)
        self.video = video_widget()
        self.video.setFocusPolicy(Qt.NoFocus)
        self.video.setAccessibleName("视频")
        self.player.setVideoOutput(self.video)
        self.path = ""
        self.frames = 0                                   # frames of the current file seen (tests)
        self._loop = False
        self.video.videoSink().videoFrameChanged.connect(self._frame)
        self.player.errorOccurred.connect(self._error)
        self.player.playbackStateChanged.connect(lambda *_: self.changed.emit())
        self.player.positionChanged.connect(lambda *_: self.changed.emit())
        self.player.durationChanged.connect(lambda *_: self.changed.emit())
        self.player.mediaStatusChanged.connect(self._status)

    @property
    def available(self) -> bool:
        try:
            return bool(self.player.isAvailable())
        except (AttributeError, RuntimeError):
            return False

    @property
    def playing(self) -> bool:
        return self.player.playbackState() == type(self.player).PlaybackState.PlayingState

    def load(self, path: str, muted: bool, loop: bool) -> None:
        self.path, self.frames = path, 0
        self.audio.setMuted(bool(muted))
        self.set_loop(loop)
        self.player.setSource(QUrl.fromLocalFile(path))
        self.player.play()

    def set_loop(self, loop: bool) -> None:
        self._loop = bool(loop)
        mp = type(self.player)
        self.player.setLoops(mp.Loops.Infinite if loop else mp.Loops.Once)

    def toggle(self) -> None:
        if self.playing:
            self.player.pause()
        else:
            if self.player.mediaStatus() == type(self.player).MediaStatus.EndOfMedia:
                self.player.setPosition(0)
            self.player.play()

    def seek_by(self, ms: int) -> None:
        dur = max(0, self.player.duration())
        self.player.setPosition(max(0, min(dur, self.player.position() + int(ms))))

    def release(self) -> None:
        """Stop and let go of the file (it can be moved / deleted afterwards)."""
        if self.path:
            self.path = ""
            self.player.setSource(QUrl())

    def dispose(self) -> None:
        self.release()
        from .audio_routing import unfollow_default_audio_output

        unfollow_default_audio_output(self.audio)
        disconnect_all(self.player.errorOccurred, self.player.playbackStateChanged, self.player.positionChanged,
                       self.player.durationChanged, self.player.mediaStatusChanged,
                       self.video.videoSink().videoFrameChanged)
        self.player.setVideoOutput(None)
        self.video.deleteLater()
        self.player.deleteLater()
        self.audio.deleteLater()
        self.deleteLater()

    # ---- slots
    def _frame(self, frame) -> None:
        if not self.path or not frame.isValid():
            return
        self.frames += 1
        if self.frames == 1:
            self.first_frame.emit()

    def _error(self, error, text: str = "") -> None:
        mp = type(self.player)
        if not self.path or error == mp.Error.NoError:
            return
        why = {mp.Error.FormatError: "格式不支持或文件已损坏", mp.Error.ResourceError: "无法读取文件",
               mp.Error.AccessDeniedError: "没有权限读取文件"}.get(error, "解码失败")
        self.failed.emit(self.path, why)

    def _status(self, status) -> None:
        mp = type(self.player)
        if self.path and status == mp.MediaStatus.InvalidMedia:
            self._error(mp.Error.FormatError)
        self.changed.emit()