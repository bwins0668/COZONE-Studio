"""Dedicated clean embedded web player for official TV pages & webcam fallbacks.

Replaces MediaCapturePanel (网页嗅探) inside LiveHubPage so official live pages and
webcam fallbacks NEVER display sniffer controls ("分析页面", "录制播放", "尚未分析",
"保存所选"), NEVER hit the 300s / 4096-request sniffer timeout, NEVER trigger YouTube
Error 153 (injects a valid Referer on YouTube embed requests), and properly mute/pause
when switching channels or yielding media focus.
"""

from __future__ import annotations

from html import escape as _html_escape
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...core.live_youtube_resolver import is_youtube_live_embed_url

_LOG = logging.getLogger("cozone.live.web_player")


def _bold_font(pt: float) -> QFont:
    f = QFont()
    f.setPointSizeF(pt)
    f.setWeight(QFont.DemiBold)
    return f

try:
    from PySide6.QtWebEngineCore import (
        QWebEnginePage,
        QWebEngineProfile,
        QWebEngineSettings,
        QWebEngineUrlRequestInterceptor,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView

    _HAS_WEBENGINE = True
except ImportError:  # Lite build or environment without PySide6-WebEngine
    QWebEnginePage = None  # type: ignore[assignment]
    QWebEngineProfile = None  # type: ignore[assignment]
    QWebEngineSettings = None  # type: ignore[assignment]
    QWebEngineUrlRequestInterceptor = object  # type: ignore[assignment,misc]
    QWebEngineView = None  # type: ignore[assignment]
    _HAS_WEBENGINE = False


_YT_EMBED_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "googlevideo.com",
})


def _prepare_embed_url(url: str) -> str:
    """Normalize YouTube embed URLs for clean autoplay without sniffer noise."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
    except ValueError:
        return raw
    host = (sp.hostname or "").lower()
    if host in {"youtube.com", "www.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"}:
        if (sp.path or "").startswith("/embed/"):
            qs = dict(parse_qsl(sp.query, keep_blank_values=True))
            qs.setdefault("autoplay", "1")
            qs.setdefault("playsinline", "1")
            qs.setdefault("rel", "0")
            return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(qs), ""))
    return raw


if _HAS_WEBENGINE:

    class _LiveRefererInterceptor(QWebEngineUrlRequestInterceptor):
        """Attach Referer on YouTube embed requests to avoid YouTube Error 153."""

        def interceptRequest(self, info) -> None:  # noqa: N802 (Qt override)
            try:
                host = (info.requestUrl().host() or "").lower()
                if host in _YT_EMBED_HOSTS or host.endswith(".googlevideo.com") or host.endswith(".youtube.com"):
                    info.setHttpHeader(b"Referer", b"https://cozone.app/")
            except Exception:
                pass


class LiveWebPlayerWidget(QFrame):
    """Lightweight live official/webcam web stage with zero 网页嗅探 UI."""

    external_open_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None, *, enable_webengine: bool | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("studioLiveWebPlayer")
        self._browser_supported = _HAS_WEBENGINE if enable_webengine is None else bool(enable_webengine and _HAS_WEBENGINE)
        self._current_url = ""
        self._current_title = ""
        self._muted = False
        self._closed = False
        self._profile = None
        self._interceptor = None
        self._page = None
        self._view = None

        # Hidden thin compatibility shim so existing callers/tests inspecting
        # panel.url_edit.setText(url) + panel.open_in_browser() work seamlessly.
        self.url_edit = QLineEdit(self)
        self.url_edit.hide()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Minimal top toolbar: channel title + status + reload + mute + open externally
        bar = QFrame(self)
        bar.setObjectName("studioLiveWebBar")
        bar.setFixedHeight(36)
        bar_lay = QHBoxLayout(bar)
        bar_lay.setContentsMargins(10, 4, 10, 4)
        bar_lay.setSpacing(8)

        self._badge_lbl = QLabel("官方网页播放", bar)
        self._badge_lbl.setFont(_bold_font(8.5))
        self._badge_lbl.setProperty("role", "subtle")
        bar_lay.addWidget(self._badge_lbl)

        self._title_lbl = QLabel("", bar)
        self._title_lbl.setFont(_bold_font(9.5))
        self._title_lbl.setTextFormat(Qt.PlainText)
        bar_lay.addWidget(self._title_lbl, 1)

        self._state_lbl = QLabel("", bar)
        self._state_lbl.setProperty("role", "muted")
        self._state_lbl.setTextFormat(Qt.PlainText)
        bar_lay.addWidget(self._state_lbl)

        self._reload_btn = QPushButton("刷新", bar)
        self._reload_btn.setProperty("pill", True)
        self._reload_btn.setFixedHeight(24)
        self._reload_btn.setCursor(Qt.PointingHandCursor)
        self._reload_btn.clicked.connect(self.reload_page)
        bar_lay.addWidget(self._reload_btn)

        self._mute_btn = QPushButton("静音", bar)
        self._mute_btn.setProperty("pill", True)
        self._mute_btn.setCheckable(True)
        self._mute_btn.setFixedHeight(24)
        self._mute_btn.setCursor(Qt.PointingHandCursor)
        self._mute_btn.toggled.connect(self.set_muted)
        bar_lay.addWidget(self._mute_btn)

        self._ext_btn = QPushButton("外部浏览器", bar)
        self._ext_btn.setProperty("tier", "ghost")
        self._ext_btn.setFixedHeight(24)
        self._ext_btn.setCursor(Qt.PointingHandCursor)
        self._ext_btn.clicked.connect(self.open_external)
        bar_lay.addWidget(self._ext_btn)

        lay.addWidget(bar)

        if self._browser_supported:
            self._init_webengine(lay)
        else:
            self._fallback_card = QFrame(self)
            fb_lay = QVBoxLayout(self._fallback_card)
            fb_lay.setAlignment(Qt.AlignCenter)
            fb_lay.setSpacing(10)
            self._fb_title = QLabel("当前精简版未内置网页播放引擎", self._fallback_card)
            self._fb_title.setFont(_bold_font(12.0))
            self._fb_title.setAlignment(Qt.AlignCenter)
            fb_lay.addWidget(self._fb_title)
            self._fb_sub = QLabel("可点击下方按钮在系统浏览器中打开该官方直播页。", self._fallback_card)
            self._fb_sub.setProperty("role", "muted")
            self._fb_sub.setAlignment(Qt.AlignCenter)
            self._fb_sub.setWordWrap(True)
            fb_lay.addWidget(self._fb_sub)
            fb_btn = QPushButton("在系统浏览器中打开", self._fallback_card)
            fb_btn.setProperty("tier", "primary")
            fb_btn.setCursor(Qt.PointingHandCursor)
            fb_btn.clicked.connect(self.open_external)
            fb_lay.addWidget(fb_btn, 0, Qt.AlignCenter)
            lay.addWidget(self._fallback_card, 1)
            self._reload_btn.hide()
            self._mute_btn.hide()

    def _init_webengine(self, lay: QVBoxLayout) -> None:
        if QWebEngineProfile is None or QWebEngineView is None or QWebEnginePage is None or QWebEngineSettings is None:
            return
        self._profile = QWebEngineProfile(self)
        self._interceptor = _LiveRefererInterceptor(self)
        self._profile.setUrlRequestInterceptor(self._interceptor)
        self._view = QWebEngineView(self)
        self._page = QWebEnginePage(self._profile, self._view)
        self._view.setPage(self._page)

        settings = self._view.settings()
        settings.setAttribute(QWebEngineSettings.JavascriptEnabled, True)
        settings.setAttribute(QWebEngineSettings.PlaybackRequiresUserGesture, False)
        settings.setAttribute(QWebEngineSettings.FullScreenSupportEnabled, True)
        settings.setAttribute(QWebEngineSettings.LocalStorageEnabled, True)
        settings.setAttribute(QWebEngineSettings.PluginsEnabled, False)

        self._view.loadStarted.connect(self._on_load_started)
        self._view.loadFinished.connect(self._on_load_finished)
        lay.addWidget(self._view, 1)

    def _on_load_started(self) -> None:
        if not self._closed:
            self._state_lbl.setText("加载中…")

    def _on_load_finished(self, ok: bool) -> None:
        if self._closed:
            return
        cur = self._view.url().toString() if self._view is not None else ""
        if cur in {"", "about:blank"}:
            self._state_lbl.setText("")
            return
        self._state_lbl.setText("已就绪" if ok else "页面加载失败，可点外部浏览器")

    def set_channel_title(self, title: str) -> None:
        self._current_title = str(title or "").strip()
        if self._current_title:
            self._title_lbl.setText(self._current_title)

    def load_channel(self, title: str, url: str) -> None:
        """Load a live official or webcam URL into the clean embedded stage."""
        self._current_title = str(title or "").strip()
        self._current_url = str(url or "").strip()
        self._title_lbl.setText(self._current_title or self._current_url)
        self.url_edit.setText(self._current_url)
        self.open_in_browser()

    def open_in_browser(self) -> None:
        """Load the URL currently set on ``url_edit`` (test-compatible entry point)."""
        raw = self.url_edit.text().strip() or self._current_url
        if not raw:
            return
        self._current_url = raw
        if not self._current_title:
            self._title_lbl.setText(raw)
        prepared = _prepare_embed_url(raw)
        if self._view is not None and self._page is not None:
            self._page.setAudioMuted(self._muted)
            self._state_lbl.setText("加载中…")
            if is_youtube_live_embed_url(prepared):
                safe_src = _html_escape(prepared, quote=True)
                iframe_html = (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                    "<style>html,body{margin:0;padding:0;width:100%;height:100%;"
                    "background:rgb(0,0,0);overflow:hidden;}"
                    "iframe{width:100%;height:100%;border:0;display:block;}</style></head>"
                    f"<body><iframe src='{safe_src}' "
                    "referrerpolicy='strict-origin-when-cross-origin' "
                    "allow='accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; fullscreen' "
                    "allowfullscreen></iframe></body></html>"
                )
                self._view.setHtml(iframe_html, QUrl("https://famelack.com/"))
            else:
                self._view.setUrl(QUrl(prepared))
        else:
            self._state_lbl.setText("请在系统浏览器打开")

    def reload_page(self) -> None:
        if self._view is not None:
            if self._current_url and self._view.url().toString() in {"", "about:blank"}:
                self.open_in_browser()
            else:
                self._view.reload()

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._mute_btn.isChecked() != self._muted:
            self._mute_btn.blockSignals(True)
            self._mute_btn.setChecked(self._muted)
            self._mute_btn.blockSignals(False)
        self._mute_btn.setText("已静音" if self._muted else "静音")
        if self._page is not None:
            try:
                self._page.setAudioMuted(self._muted)
            except Exception:
                pass

    def open_external(self) -> None:
        target = self._current_url or self.url_edit.text().strip()
        if not target:
            return
        self.external_open_requested.emit(target)
        try:
            QDesktopServices.openUrl(QUrl(target))
        except Exception:
            _LOG.debug("Failed to open external live URL %s", target, exc_info=True)

    def pause_playback(self) -> None:
        """Silence and pause any playing media inside the embedded page (focus yield)."""
        if self._page is None or self._closed:
            return
        try:
            self._page.setAudioMuted(True)
            self._page.runJavaScript(
                "(() => { document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); } catch(e){} }); })()"
            )
        except Exception:
            pass

    def cancel_capture(self) -> None:
        """Stop playback immediately and unload the page to free audio/CPU/RAM."""
        if self._closed:
            return
        if self._page is not None:
            try:
                self._page.setAudioMuted(True)
            except Exception:
                pass
        if self._view is not None:
            try:
                self._view.stop()
                self._view.setUrl(QUrl("about:blank"))
            except Exception:
                pass
        self._state_lbl.setText("")

    def close_capture(self) -> None:
        """Tear down embedded WebEngine resources cleanly on page shutdown."""
        if self._closed:
            return
        self._closed = True
        if self._page is not None:
            try:
                self._page.setAudioMuted(True)
            except Exception:
                pass
        if self._view is not None:
            try:
                self._view.stop()
                self._view.setUrl(QUrl("about:blank"))
                self._view.setPage(None)
            except Exception:
                pass
        if self._profile is not None:
            try:
                self._profile.setUrlRequestInterceptor(None)
            except Exception:
                pass
