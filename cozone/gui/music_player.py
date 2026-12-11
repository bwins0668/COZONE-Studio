"""音乐页的在线播放：封面缓存、匿名网关/来源解析、底部播放条。

播放条只负责“给一个地址就播”，不搜索、不下载；解析器在后台线程里向青听
匿名网关要一个可流式播放的直链（普通来源则读取详情后挑公开音频文件）。
任何失败都直接显示来源给出的原因，不会伪造地址或用试听片段冒充整曲。
"""
from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QUrl, SIGNAL, Signal
from PySide6.QtGui import QIcon, QImage, QPainter, QPalette, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QSizePolicy, QSlider, QStyle,
                               QStyleOptionSlider, QToolButton, QVBoxLayout)

from ..core.aggregation_models import DownloadOption
from ..core.music_playback import (MODES, PREFERENCES, PlaybackError, QING_SOURCES, level_label, order_for,
                                   pick_stream_option)
from ..core.qing_gateway import QingGatewayError, shared_gateway
from .qthreads import FnWorker, disconnect_all, release
_MULTIMEDIA = None              # None = 未探测；False = 不可用；否则 (QMediaPlayer, QAudioOutput)
_USER_AGENT = (b'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
               b'(KHTML, like Gecko) Chrome/126.0 Safari/537.36')
MAX_COVER_BYTES = 2 * 1024 * 1024
MAX_COVERS = 400
MAX_COVER_ACTIVE = 6
MAX_COVER_MARKS = 2000      # 失败/重试记忆的上限：FIFO 淘汰，长时间浏览不无限增长
COVER_TIMEOUT_MS = 12000


def _studio_icon(name: str, role: str = 'text', size: int = 16, fallback: QIcon | None = None) -> QIcon:
    try:
        from .studio.theme import studio_theme

        icon = studio_theme.icon(name, role=role, size=size)
        if not icon.isNull():
            return icon
    except Exception:
        pass
    return fallback if fallback is not None else QIcon()


def multimedia():
    """``(QMediaPlayer, QAudioOutput)``；当前构建没有 QtMultimedia 时为 None（只探测一次）。"""
    global _MULTIMEDIA
    if _MULTIMEDIA is None:
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

            _MULTIMEDIA = (QMediaPlayer, QAudioOutput)
        except Exception as exc:  # noqa: BLE001 - 精简构建里 DLL 可能缺失
            logging.getLogger(__name__).warning("QtMultimedia import failed: %s", exc)
            _MULTIMEDIA = False
    return _MULTIMEDIA or None


def fmt_ms(value) -> str:
    seconds = max(0, int(value or 0)) // 1000
    return (f'{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}' if seconds >= 3600
            else f'{seconds // 60}:{seconds % 60:02d}')


def thumb_url(url, px: int = 120) -> str:
    """把一张专辑封面换成缩略图地址；不认识的站点原样返回。"""
    if not isinstance(url, str):
        return ''
    url = url.strip()
    if not url.startswith(('http://', 'https://')) or len(url) > 4096:
        return ''
    if 'music.126.net' in url:
        if re.search(r'[?&]param=\d+y\d+', url):
            return url
        return url + ('&' if '?' in url else '?') + f'param={px}y{px}'
    if 'gtimg.cn' in url:
        return re.sub(r'T002R\d+x\d+M000', f'T002R{px}x{px}M000', url)
    if '/star/albumcover/' in url or '/stdmusic/' in url:
        return re.sub(r'(/(?:star/albumcover|stdmusic)/)\d{2,4}/', rf'\g<1>{px}/', url, count=1)
    return url


def rounded(pixmap: QPixmap, px: int, radius: int = 6) -> QPixmap:
    """等比裁切到正方形并画成圆角；空图返回空。"""
    if pixmap is None or pixmap.isNull():
        return pixmap
    scaled = pixmap.scaled(px, px, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    canvas = QPixmap(px, px)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.Antialiasing)
    path_rect = canvas.rect().adjusted(0, 0, -1, -1)
    painter.setClipRect(path_rect)
    painter.drawPixmap((px - scaled.width()) // 2, (px - scaled.height()) // 2, scaled)
    painter.end()
    mask = QPixmap(px, px)
    mask.fill(Qt.transparent)
    painter = QPainter(mask)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(Qt.black)
    painter.setPen(Qt.NoPen)
    painter.drawRoundedRect(path_rect, radius, radius)
    painter.end()
    canvas.setMask(mask.mask())
    return canvas


def placeholder_cover(parent, px: int) -> QPixmap:
    """没有封面时的占位图：圆角底色 + 音符。"""
    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    palette = parent.palette()
    fill = palette.color(QPalette.AlternateBase)
    text = palette.color(QPalette.PlaceholderText)
    painter.setBrush(fill)
    painter.setPen(Qt.NoPen)
    radius = max(3, px // 10)
    painter.drawRoundedRect(pixmap.rect().adjusted(0, 0, -1, -1), radius, radius)
    font = parent.font()
    font.setPixelSize(max(10, int(px * 0.46)))
    painter.setFont(font)
    painter.setPen(text)
    painter.drawText(pixmap.rect(), Qt.AlignCenter, '♪')
    painter.end()
    return pixmap


class CoverCache(QObject):
    """共享的专辑封面缓存：缩略图异步下载、并发有界、失败记住不再重试。

    三块记忆都是有界的：``_images`` 按 LRU 淘汰（最近用过的封面留得久），
    ``_failed`` / ``_retried`` 按 FIFO 淘汰，上限 :data:`MAX_COVER_MARKS`。
    """

    loaded = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._manager = QNetworkAccessManager(self)
        self._images = OrderedDict()
        self._scaled = {}
        self._failed = OrderedDict()
        self._retried = OrderedDict()
        self._closed = False
        self._queued = set()
        self._queue = deque()
        self._active = {}
        self._placeholders = {}

    def request(self, url, *, front=False):
        url = thumb_url(url)
        if not url or url in self._images or url in self._failed or url in self._queued or url in self._active:
            return
        self._queued.add(url)
        if front:
            self._queue.appendleft(url)
        else:
            self._queue.append(url)
        self._pump()

    def pixmap(self, url, px: int):
        """已缓存的缩略图；还没下载完时返回占位图并自动排入下载。"""
        url = thumb_url(url)
        image = self._images.get(url) if url else None
        if image is None:
            if url:
                self.request(url)
            return QPixmap()
        self._images.move_to_end(url)      # LRU：刚用过的封面最后被淘汰
        key = (url, int(px))
        scaled = self._scaled.get(key)
        if scaled is None:
            scaled = QPixmap.fromImage(image).scaled(int(px), int(px), Qt.KeepAspectRatioByExpanding,
                                                     Qt.SmoothTransformation)
            self._scaled[key] = scaled
        return scaled

    def _pump(self):
        while self._queue and len(self._active) < MAX_COVER_ACTIVE:
            url = self._queue.popleft()
            self._queued.discard(url)
            request = QNetworkRequest(QUrl(url))
            request.setRawHeader(b'User-Agent', _USER_AGENT)
            request.setRawHeader(b'Referer', b'https://music.163.com/')
            try:
                request.setTransferTimeout(COVER_TIMEOUT_MS)
            except AttributeError:  # 旧版 Qt：没有单请求超时，靠回复自然结束
                pass
            reply = self._manager.get(request)
            self._active[url] = reply
            reply.finished.connect(lambda url=url, reply=reply: self._finished(url, reply))

    def _finished(self, url, reply):
        if self._closed:
            return
        self._active.pop(url, None)
        data = b''
        try:
            if reply.error() == QNetworkReply.NetworkError.NoError:
                data = bytes(reply.read(MAX_COVER_BYTES))
        except (RuntimeError, TypeError):
            data = b''
        finally:
            reply.deleteLater()
        image = QImage.fromData(data) if data else QImage()
        if image.isNull():
            if url not in self._retried:
                # 封面 CDN 偶尔会先回一个空/错页，给一次优先重试，避免永久占位。
                self._mark(self._retried, url)
                self._queued.add(url)
                self._queue.appendleft(url)
            else:
                self._mark(self._failed, url)
        else:
            self._images[url] = image
            self._images.move_to_end(url)
            while len(self._images) > MAX_COVERS:      # LRU：最久未用的先淘汰
                oldest, _ = self._images.popitem(last=False)
                for key in [key for key in self._scaled if key[0] == oldest]:
                    self._scaled.pop(key, None)
            self.loaded.emit(url)
        self._pump()

    @staticmethod
    def _mark(table, url):
        """失败/重试记忆：记一条并按 FIFO 淘汰最旧的，保持在 MAX_COVER_MARKS 内。"""
        table[url] = None
        while len(table) > MAX_COVER_MARKS:
            table.popitem(last=False)

    def close(self):
        self._closed = True
        for reply in tuple(self._active.values()):
            try:
                reply.abort()
                reply.deleteLater()
            except RuntimeError:
                pass
        self._active.clear()
        self._queue.clear()
        self._queued.clear()

    def stats(self):
        return dict(cached=len(self._images), failed=len(self._failed), active=len(self._active),
                    queued=len(self._queue))


def _short_error(text) -> str:
    message = str(text or '').strip()
    for prefix in ('PlaybackError: ', 'QingGatewayError: ', 'MusicProviderError: ', 'MediaTransportError: '):
        if message.startswith(prefix):
            message = message[len(prefix):]
            break
    return message[:200] or '无法在线播放'


def resolve_playback(item, preference, providers, gateway, *, proxy=None, stop=None, timeout=12, fresh=False):
    """后台线程里解析一条可播放地址，返回 ``(url, 档位说明)``；失败抛 :class:`PlaybackError`。

    ``fresh=True`` 让网关绕过直链缓存重新解析（播放地址失效后的一次重试）。
    """
    source = QING_SOURCES.get(item.provider_id)
    if source is not None and gateway is not None:
        last = ''
        deadline = time.monotonic() + 30.0      # 四档串行解析的总预算
        for level in order_for(preference):
            if callable(stop) and stop():
                raise PlaybackError('已取消播放')
            left = deadline - time.monotonic()
            if left <= 1:
                break
            try:
                extra = {'fresh': True} if fresh else {}
                data = gateway.resolve(source, item.item_id, level, cancel=stop,
                                       timeout=min(float(timeout), left), **extra)
            except QingGatewayError as error:
                last = str(error)
                continue
            url = data.get('url') if isinstance(data, dict) else None
            if isinstance(url, str) and url.startswith(('http://', 'https://')) and len(url) <= 4096:
                return url, level_label(level)
            last = '青听音乐网关没有返回播放地址'
        raise PlaybackError(last or '该曲目没有可播放的完整文件')
    provider = providers.get(item.provider_id) if isinstance(providers, dict) else None
    if provider is None:
        raise PlaybackError('该来源已停用，无法在线播放；可先在来源管理中启用')
    try:
        options = provider.detail(item, timeout=max(15.0, float(timeout)), proxy=proxy)
    except (PlaybackError, QingGatewayError, ValueError) as error:
        raise PlaybackError(_short_error(error)) from None
    option = pick_stream_option(options, preference)
    if option is not None:
        return option.url, level_label('auto' if preference == 'auto' else preference)
    if item.provider_id == 'cnhifi_music':
        for candidate in options if isinstance(options, (tuple, list)) else ():
            if (isinstance(candidate, DownloadOption) and not candidate.redacted and candidate.url
                    and 'cnhifi:audition_stream' in candidate.evidence):
                parsed = urlsplit(candidate.url)
                if parsed.scheme in ('http', 'https') and parsed.hostname:
                    return candidate.url, '站内试听'
    raise PlaybackError('来源没有返回可直接播放的公开音频文件')


class PlaybackResolver(QObject):
    """一次只解析一首；新的请求会取消旧请求。"""

    resolved = Signal(int, object, str, str)     # 请求号、条目、地址、档位说明
    failed = Signal(int, str)

    def __init__(self, *, registry=None, proxy=None, parent=None, gateway_factory=None):
        super().__init__(parent)
        self._providers = {}
        try:
            for provider in registry.providers() if registry is not None else ():
                self._providers[provider.info.id] = provider
        except (AttributeError, TypeError, ValueError):
            self._providers = {}
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._gateway_factory = gateway_factory or shared_gateway
        self._request = 0
        self._worker = None
        self._item = None
        self._closed = False

    @property
    def provider_count(self):
        return len(self._providers)

    def set_context(self, *, registry=None, proxy=None):
        """Update cached providers and proxy after source/proxy settings change."""
        if self._closed:
            return
        self.cancel()
        if registry is not None:
            providers = {}
            try:
                for provider in registry.providers():
                    providers[provider.info.id] = provider
            except (AttributeError, TypeError, ValueError):
                providers = {}
            self._providers = providers
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None

    def play(self, item, preference='auto', *, fresh=False):
        if self._closed:
            raise RuntimeError('playback resolver is closed')
        self._cancel()
        self._request += 1
        request = self._request
        self._item = item
        gateway = self._gateway_factory(self._proxy) if item.provider_id in QING_SOURCES else None
        if fresh and gateway is not None:
            # 重解析先清掉这首的缓存直链（全部档位），再逐档向网关要新地址。
            invalidate = getattr(gateway, 'invalidate', None)
            if callable(invalidate):
                invalidate(QING_SOURCES[item.provider_id], item.item_id)
        providers, proxy = self._providers, self._proxy

        def job(stop):
            return resolve_playback(item, preference, providers, gateway, proxy=proxy, stop=stop, fresh=fresh)

        worker = self._worker = FnWorker(job, abandon=True)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error, request=request: self._done(request, result, error),
            Qt.QueuedConnection,
        )
        worker.start()
        return request

    def _done(self, request, result, error):
        if self._closed or request != self._request:
            return
        worker, self._worker = self._worker, None
        if worker is not None:
            # done 发出于 run() 末尾，QThread 可能还没结束：交给 release 而不是丢引用。
            disconnect_all(worker.done, worker.finished)
            release(worker)
        if error is not None:
            self.failed.emit(request, _short_error(error))
            return
        if (not isinstance(result, tuple) or len(result) != 2
                or not isinstance(result[0], str) or not isinstance(result[1], str)):
            self.failed.emit(request, '来源没有返回可播放地址')
            return
        self.resolved.emit(request, self._item, result[0], result[1])

    def cancel(self):
        self._request += 1
        self._cancel()

    def _cancel(self):
        worker, self._worker = self._worker, None
        if worker is None:
            return
        disconnect_all(worker.done, worker.finished)
        try:
            worker.cancel()
        except RuntimeError:
            pass
        release(worker)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()


class _ClickSlider(QSlider):
    """点击滑轨即跳到该位置，而不是翻一页。"""

    def mousePressEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            option = QStyleOptionSlider()
            self.initStyleOption(option)
            style = self.style()
            groove = style.subControlRect(QStyle.CC_Slider, option, QStyle.SC_SliderGroove, self)
            handle = style.subControlRect(QStyle.CC_Slider, option, QStyle.SC_SliderHandle, self)
            pos = event.position().toPoint()
            if not handle.contains(pos):
                span = max(1, groove.width() - handle.width())
                x = pos.x() - groove.x() - handle.width() // 2
                value = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), max(0, min(span, x)), span)
                self.setValue(value)
                self.sliderMoved.emit(value)
        super().mousePressEvent(event)


class _ElidedLabel(QLabel):
    """单行标签：按当前宽度省略尾部，不把窗口撑宽。"""

    def __init__(self, text='', parent=None):
        super().__init__(parent)
        self._full = ''
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text):  # noqa: N802 - Qt API
        self._full = str(text or '')
        self._refresh()

    def fullText(self):  # noqa: N802 - 仅测试/工具读取
        return self._full

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self):
        width = max(10, self.width() - 2)
        super().setText(self.fontMetrics().elidedText(self._full, Qt.ElideRight, width))


class MusicPlayerBar(QFrame):
    """底部播放条：封面、曲名、上一首/播放/下一首、进度、音量、音质和播放模式。"""

    prev_requested = Signal()
    next_requested = Signal()
    track_finished = Signal()
    track_failed = Signal()             # 这一首彻底失败（含一次重解析）；页面按播放模式步进
    playback_error = Signal(str)        # 播放中出错：页面可绕过缓存重解析一次
    quality_changed = Signal(str)
    play_state_changed = Signal(bool)
    track_state_changed = Signal()
    position_pct_changed = Signal(float)
    notice = Signal(str)

    def __init__(self, parent=None, *, cover_cache=None):
        super().__init__(parent)
        self.setObjectName('musicPlayerBar')
        self.setFrameShape(QFrame.NoFrame)
        self.setFixedHeight(94)
        self.item = None
        self.cover_url = ''
        self._url = ''
        self._duration = 0
        self._resume = 0
        self._end_emitted = False
        self._error_notified = False
        self._level = 'auto'
        self._mm = multimedia()
        self._covers = cover_cache
        self._build()
        self._connect()
        if self._mm is None:
            self.set_notice('当前构建没有 QtMultimedia，只能下载，不能在线播放')

    # ---- 界面 ----
    def _build(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 14, 8)
        layout.setSpacing(12)

        self.cover = QLabel(self)
        self.cover.setFixedSize(56, 56)
        self.cover.setScaledContents(False)
        self.cover.setPixmap(placeholder_cover(self, 56))
        layout.addWidget(self.cover, 0, Qt.AlignVCenter)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(3)
        self.title = _ElidedLabel('还没有播放歌曲', self)
        font = self.title.font()
        font.setWeight(font.Weight.DemiBold)
        font.setPointSizeF(font.pointSizeF() + 1)
        self.title.setFont(font)
        self.subtitle = _ElidedLabel('双击结果里的歌曲，或点右侧“播放”', self)
        self.subtitle.setForegroundRole(QPalette.PlaceholderText)
        self.status = _ElidedLabel('', self)
        self.status.setForegroundRole(QPalette.PlaceholderText)
        self.status.setVisible(False)
        info.addWidget(self.title)
        info.addWidget(self.subtitle)
        info.addWidget(self.status)
        layout.addLayout(info, 2)

        center = QVBoxLayout()
        center.setContentsMargins(0, 0, 0, 0)
        center.setSpacing(2)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(10)
        self.btn_prev = QToolButton(self)
        self.btn_prev.setProperty('pill', True)
        self.btn_prev.setIconSize(QSize(15, 15))
        self.btn_prev.setFixedSize(30, 30)
        self.btn_prev.setStyleSheet('padding: 0px; border-radius: 15px;')
        self.btn_prev.setToolTip('上一首')
        self.btn_play = QToolButton(self)
        self.btn_play.setObjectName('musicPlayButton')
        self.btn_play.setProperty('tier', 'primary')
        self.btn_play.setIconSize(QSize(18, 18))
        self.btn_play.setFixedSize(38, 38)
        self.btn_play.setToolTip('播放 / 暂停')
        self.btn_next = QToolButton(self)
        self.btn_next.setProperty('pill', True)
        self.btn_next.setIconSize(QSize(15, 15))
        self.btn_next.setFixedSize(30, 30)
        self.btn_next.setStyleSheet('padding: 0px; border-radius: 15px;')
        self.btn_next.setToolTip('下一首')
        for button in (self.btn_prev, self.btn_play, self.btn_next):
            button.setCursor(Qt.PointingHandCursor)
            button.setFocusPolicy(Qt.NoFocus)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_prev)
        buttons.addWidget(self.btn_play)
        buttons.addWidget(self.btn_next)
        buttons.addStretch(1)
        self.seek = _ClickSlider(Qt.Horizontal, self)
        self.seek.setObjectName('musicSeek')
        self.seek.setRange(0, 0)
        self.seek.setToolTip('拖动或点击跳转')
        self.seek.setFocusPolicy(Qt.NoFocus)
        self.time_now = QLabel('0:00', self)
        self.time_total = QLabel('0:00', self)
        for label in (self.time_now, self.time_total):
            label.setForegroundRole(QPalette.PlaceholderText)
            label.setMinimumWidth(40)
            label.setAlignment(Qt.AlignCenter)
        seek_row = QHBoxLayout()
        seek_row.setContentsMargins(0, 0, 0, 0)
        seek_row.setSpacing(6)
        seek_row.addWidget(self.time_now)
        seek_row.addWidget(self.seek, 1)
        seek_row.addWidget(self.time_total)
        center.addLayout(buttons)
        center.addLayout(seek_row)
        layout.addLayout(center, 3)

        side = QVBoxLayout()
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(4)
        self.quality = QComboBox(self)
        self.quality.setObjectName('musicQuality')
        for key, name in PREFERENCES:
            self.quality.addItem(name, key)
        self.quality.setToolTip('来源缺少所选音质时自动降档')
        self.quality.setFixedWidth(132)
        self.quality.setFocusPolicy(Qt.NoFocus)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(6)
        self.btn_mode = QToolButton(self)
        self.btn_mode.setObjectName('musicMode')
        self.btn_mode.setProperty('pill', True)
        self.btn_mode.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.btn_mode.setIconSize(QSize(13, 13))
        self.btn_mode.setText(MODES[0][1][:2])
        self.btn_mode.setToolTip('播放模式：' + MODES[0][1])
        self.btn_mode.setMinimumWidth(62)
        self.btn_mode.setFixedHeight(26)
        self.btn_mode.setFocusPolicy(Qt.NoFocus)
        self.btn_mode.setCursor(Qt.PointingHandCursor)
        self.btn_mute = QToolButton(self)
        self.btn_mute.setProperty('pill', True)
        self.btn_mute.setIconSize(QSize(15, 15))
        self.btn_mute.setFixedSize(28, 28)
        self.btn_mute.setStyleSheet('padding: 0px; border-radius: 14px;')
        self.btn_mute.setCheckable(True)
        self.btn_mute.setToolTip('静音')
        self.btn_mute.setFocusPolicy(Qt.NoFocus)
        self.btn_mute.setCursor(Qt.PointingHandCursor)
        self.volume = QSlider(Qt.Horizontal, self)
        self.volume.setRange(0, 100)
        self.volume.setValue(70)
        self.volume.setFixedWidth(78)
        self.volume.setToolTip('音量')
        self.volume.setFocusPolicy(Qt.NoFocus)
        bottom.addWidget(self.btn_mode)
        bottom.addWidget(self.btn_mute)
        bottom.addWidget(self.volume)
        side.addWidget(self.quality, 0, Qt.AlignRight)
        side.addLayout(bottom)
        layout.addLayout(side, 0)

        self._mode_index = 0
        self._refresh_icons()

    def _apply_play_icon(self, playing: bool) -> None:
        sp = QStyle.SP_MediaPause if playing else QStyle.SP_MediaPlay
        self.btn_play.setIcon(_studio_icon('pause' if playing else 'play', 'accent_fg', 17, self.style().standardIcon(sp)))

    def _apply_mute_icon(self, muted: bool) -> None:
        sp = QStyle.SP_MediaVolumeMuted if muted else QStyle.SP_MediaVolume
        self.btn_mute.setIcon(_studio_icon('volume_mute' if muted else 'volume', 'text', 15, self.style().standardIcon(sp)))

    def _apply_mode_visual(self) -> None:
        mode, name = MODES[self._mode_index]
        icon_name = {'one': 'repeat', 'shuffle': 'shuffle'}.get(mode, 'list')
        self.btn_mode.setIcon(_studio_icon(icon_name, 'muted', 13))
        self.btn_mode.setText(name[:2])

    def _refresh_icons(self) -> None:
        self.btn_prev.setIcon(_studio_icon('skip_back', 'text', 15, self.style().standardIcon(QStyle.SP_MediaSkipBackward)))
        self.btn_next.setIcon(_studio_icon('skip_forward', 'text', 15, self.style().standardIcon(QStyle.SP_MediaSkipForward)))
        self._apply_play_icon(self.playing)
        self._apply_mute_icon(self.btn_mute.isChecked())
        self._apply_mode_visual()

    def mini_state(self) -> tuple[str, str, bool, bool]:
        """Return (title, subtitle, playing, has_track) for the global Studio Mini-Now-Playing pill."""
        return (self.title.fullText(), self.subtitle.fullText(), self.playing, self.item is not None)

    @property
    def progress_pct(self) -> float:
        dur = max(0, int(self._duration or 0))
        if dur <= 0:
            return 0.0
        pos = max(0, int(self.position() or 0))
        return max(0.0, min(100.0, 100.0 * pos / dur))

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self._refresh_icons()

    def _connect(self):
        self.btn_prev.clicked.connect(lambda: self.prev_requested.emit())
        self.btn_next.clicked.connect(lambda: self.next_requested.emit())
        self.btn_play.clicked.connect(self.toggle)
        self.seek.sliderMoved.connect(self._seek_to)
        self.volume.valueChanged.connect(self._volume_changed)
        self.btn_mute.toggled.connect(self._mute_changed)
        self.btn_mode.clicked.connect(self.cycle_mode)
        self.quality.currentIndexChanged.connect(self._quality_changed)
        if self._mm is None:
            for widget in (self.btn_prev, self.btn_play, self.btn_next, self.seek, self.quality, self.btn_mode):
                widget.setEnabled(False)
            return
        media_player, audio_output = self._mm
        self.player = media_player(self)
        self.audio = audio_output(self)
        self.player.setAudioOutput(self.audio)
        self.audio.setVolume(0.7)
        from .audio_routing import follow_default_audio_output

        follow_default_audio_output(self.audio, player=self.player)
        self.player.positionChanged.connect(self._position_changed)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.playbackStateChanged.connect(self._state_changed)
        self.player.mediaStatusChanged.connect(self._status_changed)
        self.player.errorOccurred.connect(self._error)

    # ---- 状态 ----
    @property
    def preference(self):
        return self._level

    @property
    def mode(self):
        return MODES[self._mode_index][0]

    @property
    def mode_name(self):
        return MODES[self._mode_index][1]

    @property
    def playing(self):
        if self._mm is None or not self._url:
            return False
        return self.player.playbackState() == type(self.player).PlaybackState.PlayingState

    @property
    def has_source(self):
        return bool(self._url) and self._mm is not None

    @property
    def available(self):
        return self._mm is not None

    def set_notice(self, text):
        text = str(text or '').strip()
        self.status.setText(text)
        self.status.setVisible(bool(text))
        if text:
            self.notice.emit(text)

    def clear_notice(self):
        self.status.setText('')
        self.status.setVisible(False)

    def set_subtitle(self, text):
        self.subtitle.setText(text)

    def set_quality(self, level):
        level = str(level or 'auto')
        index = self.quality.findData(level)
        if index >= 0 and index != self.quality.currentIndex():
            self.quality.blockSignals(True)
            self.quality.setCurrentIndex(index)
            self.quality.blockSignals(False)
        self._level = level if index >= 0 else 'auto'

    def cycle_mode(self):
        self._mode_index = (self._mode_index + 1) % len(MODES)
        mode, name = MODES[self._mode_index]
        self._apply_mode_visual()
        self.btn_mode.setToolTip('播放模式：' + name)
        return mode

    def _quality_changed(self, _index):
        level = self.quality.currentData() or 'auto'
        if level != self._level:
            self._level = level
            self.quality_changed.emit(level)

    def _volume_changed(self, value):
        if self._mm is None:
            return
        self.audio.setVolume(max(0, min(100, int(value))) / 100.0)
        if self.btn_mute.isChecked() and value > 0:
            self.btn_mute.setChecked(False)

    def _mute_changed(self, muted):
        if self._mm is None:
            return
        self.audio.setMuted(bool(muted))
        self._apply_mute_icon(bool(muted))
        self.btn_mute.setToolTip('取消静音' if muted else '静音')

    def _state_changed(self, state):
        playing = state == type(self.player).PlaybackState.PlayingState
        self._apply_play_icon(playing)
        self.btn_play.setToolTip('暂停' if playing else '播放')
        self.play_state_changed.emit(playing)
        self.track_state_changed.emit()

    def _position_changed(self, position):
        if not self.seek.isSliderDown():
            self.seek.setValue(max(0, int(position)))
        self.time_now.setText(fmt_ms(position))
        dur = max(0, int(self._duration or 0))
        if dur > 0:
            self.position_pct_changed.emit(max(0.0, min(100.0, 100.0 * max(0, int(position)) / dur)))

    def _duration_changed(self, duration):
        duration = max(0, int(duration or 0))
        self._duration = duration
        self.seek.setRange(0, duration)
        self.time_total.setText(fmt_ms(duration))
        self.position_pct_changed.emit(self.progress_pct)

    def _status_changed(self, status):
        statuses = type(self.player).MediaStatus
        if status == statuses.LoadedMedia and self._resume:
            self.player.setPosition(min(self._resume, max(0, self._duration)))
            self._resume = 0
        if status == statuses.EndOfMedia and not self._end_emitted:
            self._end_emitted = True
            self.track_finished.emit()

    def _error(self, error, message):
        if error == type(self.player).Error.NoError:
            return
        self._apply_play_icon(False)
        text = str(message)[:120] or '来源链接失效或网络受限'
        self.set_notice('无法在线播放：' + text)
        # 同一个地址只上报一次：页面负责“绕过缓存重解析一次”，仍失败再 track_failed。
        if self._url and not self._error_notified:
            self._error_notified = True
            self.playback_error.emit(text)

    def fail_track(self, message=''):
        """这一首彻底播放失败（重解析也没救回来）：提示并发 track_failed。"""
        self._apply_play_icon(False)
        if message:
            self.set_notice('无法在线播放：' + str(message)[:160])
        self.track_failed.emit()
        self.track_state_changed.emit()

    def _seek_to(self, value):
        if self._mm is not None and self._url:
            self.player.setPosition(max(0, int(value)))

    # ---- 播放 ----
    def show_item(self, item, label=''):
        """只更新播放条上的曲目信息（封面/标题/副标题），不动正在播放的声音。"""
        self.item = item
        self.title.setText(item.title if item is not None else '')
        parts = []
        if item is not None:
            if item.creators:
                parts.append('、'.join(item.creators))
            if item.album:
                parts.append(item.album)
        if label:
            parts.append(label)
        self.set_subtitle(' · '.join(parts) or '未知歌手')
        self.clear_notice()
        self.cover_url = thumb_url(getattr(item, 'artwork_url', ''))
        self._refresh_cover()
        self.time_total.setText(fmt_ms(int(getattr(item, 'duration', 0) or 0) * 1000) if item is not None else '0:00')
        self.track_state_changed.emit()

    def set_track(self, item, url, label='', *, resume_ms=0):
        """显示并播放一首歌；``url`` 为空时只更新信息。"""
        self._url = str(url or '')
        self._end_emitted = False
        self._error_notified = False
        self._duration = 0
        self._resume = max(0, int(resume_ms or 0))
        self.show_item(item, label)
        self.seek.setRange(0, 0)
        self.time_now.setText('0:00')
        if self._mm is None or not self._url:
            return
        self.player.setSource(QUrl(self._url))
        self.player.play()
        self.track_state_changed.emit()

    def _refresh_cover(self):
        if self._covers is not None and self.cover_url:
            self._covers.request(self.cover_url, front=True)
        pixmap = self._covers.pixmap(self.cover_url, 120) if self._covers is not None else QPixmap()
        if pixmap is None or pixmap.isNull():
            pixmap = placeholder_cover(self, 56)
        self.cover.setPixmap(rounded(pixmap, 56, 8))

    def cover_loaded(self, url):
        if self._url and thumb_url(url) == self.cover_url:
            self._refresh_cover()

    def toggle(self):
        if self._mm is None or not self._url:
            return
        if self.playing:
            self.player.pause()
            return
        if self.player.mediaStatus() == type(self.player).MediaStatus.EndOfMedia:
            self.player.setPosition(0)
            self._end_emitted = False
        self.player.play()

    def restart(self):
        if self._mm is None or not self._url:
            return
        self.player.setPosition(0)
        self._end_emitted = False
        self.player.play()

    def position(self):
        return self.player.position() if self._mm is not None and self._url else 0

    def set_volume(self, percent):
        self.volume.setValue(max(0, min(100, int(percent))))

    def stop(self):
        self._end_emitted = True
        self._url = ''
        if self._mm is not None:
            try:
                self.player.stop()
                self.player.setSource(QUrl())
            except RuntimeError:
                pass
        self._apply_play_icon(False)
        self.item = None
        self.track_state_changed.emit()

    def release(self):
        """关闭页面时放开音频文件：清地址后同步 setSource(QUrl())（与查看器同一做法）。"""
        self._end_emitted = True
        self._url = ''
        self.item = None
        if self._mm is not None:
            try:
                self.player.stop()
            except RuntimeError:
                pass
            try:
                self.player.setSource(QUrl())
            except RuntimeError:
                pass
        self.track_state_changed.emit()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        self.release()
        super().closeEvent(event)


__all__ = ['CoverCache', 'MAX_COVERS', 'MAX_COVER_MARKS', 'MusicPlayerBar', 'PlaybackResolver', 'fmt_ms',
           'multimedia', 'placeholder_cover', 'resolve_playback', 'rounded', 'thumb_url']
