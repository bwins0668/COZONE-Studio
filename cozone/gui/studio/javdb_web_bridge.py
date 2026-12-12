"""Lazy, hardened QtWebEngine bridge for the isolated JavDB workspace.

CRITICAL: This module MUST NEVER import ``PySide6.QtWebEngineCore`` or
``PySide6.QtWebEngineWidgets`` at module top level so Lite builds and headless
unit tests can import it cleanly without loading Chromium DLLs.
"""
from __future__ import annotations

import logging
from pathlib import Path
import re
import sys
import threading
from typing import Any
from urllib.parse import urlsplit
import weakref

from PySide6.QtCore import QEvent, QByteArray, QObject, QSize, QUrl, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...core.javdb_models import HOME_URL, LOGIN_URL, STATE_MESSAGES, JavdbPageState
from ...core.javdb_session import ALLOWED_SITE_HOSTS, JavdbSessionStore, redact_sensitive_text
from .theme import mono_font, studio_theme
from .widgets import EmptyState, _bind_theme_changed

_log = logging.getLogger("cozone.db.bridge")
_REDACT_MARK = "[REDACTED]"
_READY_TEXT = "官方站点"
_LOADING_TEXT = "正在加载 · 官方站点"
_LOAD_FAILED_TEXT = "页面未能加载"
_VARIANT_MARKER = "cozone_variant.txt"
_ALLOWED_SUBFRAME_SCHEMES = frozenset({"https", "about", "blob", "data"})
_MAX_URL_LENGTH = 8192
_MAX_HTML_SNAPSHOT_CHARS = 3 * 1024 * 1024
_MAX_OBSERVED_MEDIA = 128

_RE_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")
_SENSITIVE_KEY_CORE = (
    r"(?:cf_clearance|authorization|password|session|cookies|cookie|secret|"
    r"token|auth|passwd|pass|pwd|jwt|signature|sign|sig|apikey|key)"
)
_SENSITIVE_CAMEL = (
    r"(?:accessToken|refreshToken|authToken|apiKey|clientSecret|sessionId|userPass|userPassword)"
)
_SENSITIVE_KEY_NAME = (
    rf"(?:(?:_?[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*[_-]|_)?{_SENSITIVE_KEY_CORE}"
    rf"(?:[_-][A-Za-z0-9]+)*|{_SENSITIVE_CAMEL})"
)
_RE_AUTH_SCHEME = re.compile(
    r"(?i)\b((?:Bearer|Basic|Digest|Token)[ \t]+)(?!\[REDACTED\])([^\s\"';,<>)\]]+)"
)
_RE_BARE_JWT = re.compile(
    r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]+)?"
)
_RE_QUERY_SECRET = re.compile(
    rf"(?i)([?&#])({_SENSITIVE_KEY_NAME})(=)([^&#\s\"'<>)\]]+)"
)
_RE_DQUOTED_KV_SECRET = re.compile(
    rf'(?i)(?<![A-Za-z0-9_-])("?{_SENSITIVE_KEY_NAME}"?\s*[:=]\s*")(?!\[REDACTED\])(?:[^"\\]|\\.)*(")'
)
_RE_SQUOTED_KV_SECRET = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])('?{_SENSITIVE_KEY_NAME}'?\s*[:=]\s*')(?!\[REDACTED\])(?:[^'\\]|\\.)*(')"
)
_RE_INLINE_KV_SECRET = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])({_SENSITIVE_KEY_NAME}(?:\s*=\s*|\s*:\s*(?!//)))(?!\[REDACTED\])([^\s,;}}\])&\"'<>#]+)"
)


def redact_portal_text(text: Any) -> str:
    """Strictly redact query params, headers, JWTs, and inline secrets to ``[REDACTED]``."""
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    out = redact_sensitive_text(raw)
    out = _RE_AUTH_SCHEME.sub(r"\1" + _REDACT_MARK, out)
    out = _RE_BARE_JWT.sub(_REDACT_MARK, out)
    out = _RE_QUERY_SECRET.sub(r"\1\2\3" + _REDACT_MARK, out)
    out = _RE_DQUOTED_KV_SECRET.sub(r"\1" + _REDACT_MARK + r"\2", out)
    out = _RE_SQUOTED_KV_SECRET.sub(r"\1" + _REDACT_MARK + r"\2", out)
    out = _RE_INLINE_KV_SECRET.sub(r"\1" + _REDACT_MARK, out)
    return out


def redact_portal_url(url: Any) -> str:
    """Redact credentials, tokens, and sensitive query/fragment parameters in a URL."""
    if isinstance(url, QUrl):
        raw = url.toString(QUrl.FullyEncoded)
    else:
        raw = "" if url is None else str(url)
    return redact_portal_text(raw)

_IGNORED_MEDIA_EXTENSIONS = (
    ".ts",
    ".m4s",
    ".cmfv",
    ".cmfa",
    ".frag",
    ".key",
    ".vtt",
    ".srt",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".js",
    ".mjs",
    ".woff",
    ".woff2",
    ".ttf",
    ".map",
    ".json",
    ".html",
    ".htm",
)

_PREVIEW_URL_RE = re.compile(
    r"(?:^|[/._\-?&=%])(?:preview|trailer|sample|teaser)(?:$|[/._\-?&=%0-9])",
    re.IGNORECASE,
)

# Runs in QWebEngineScript.ScriptWorldId.ApplicationWorld on official JavDB pages.
_PROBE_JS = """(() => {
    try {
        const text = (document.body && document.body.innerText ? document.body.innerText : '').slice(0, 4096);
        const title = String(document.title || '');
        const regionBlocked =
            /access to this site is prohibited in the country where your internet is located/i.test(text)
            || /(?:由於版權限制|由于版权限制).{0,80}(?:禁止|限制).{0,80}(?:國家|国家|地區|地区)/s.test(text)
            || /(?:禁止|不向).{0,32}(?:您所在的國家|您所在的国家|當前地區|当前地区)/s.test(text);
        const humanChallenge = !regionBlocked && (
            /just a moment/i.test(title)
            || /checking if the site connection is secure|checking your browser/i.test(text)
            || /verify you are human|attention required!\\s*\\|\\s*cloudflare/i.test(text)
            || Boolean(document.querySelector('.cf-turnstile, iframe[src*="challenges.cloudflare.com"]'))
        );
        const hasMovieCards = Boolean(document.querySelector('.movie-list .item, .movie-list a.box'));
        const ageGate = !regionBlocked && !humanChallenge && !hasMovieCards && (
            Boolean(document.querySelector('.over18-modal, a[href*="/over18"], form[action*="/over18"]'))
            || (/over\\s*18|年滿\\s*18|年满\\s*18|18\\s*[歲岁]/i.test(text)
                && /enter|進入|进入|confirm|確認|确认/i.test(text))
        );
        const signOutEl = document.querySelector(
            'a[href*="/users/sign_out"], a[href*="/logout"], a[href*="/user_sessions"][data-method="delete"]'
        );
        const profileEl = document.querySelector(
            'a[href*="/users/profile"], a[href*="/users/watched_videos"], .navbar-item.has-dropdown .navbar-link'
        );
        const authenticated = Boolean(signOutEl || document.querySelector('a[href*="/users/profile"]'));
        const accountHint = authenticated && profileEl
            ? String(profileEl.textContent || '').trim().slice(0, 80)
            : '';
        const loginForm = !authenticated && Boolean(
            document.querySelector('form[action*="/user_sessions"]')
            || /^\\/(?:login|user_sessions)/i.test(location.pathname || '')
        );
        const media = [];
        const seen = new Set();
        const pushMedia = (raw, isPreview) => {
            if (!raw || typeof raw !== 'string') return;
            let u = raw.trim();
            if (u.startsWith('//')) u = 'https:' + u;
            if (!u.startsWith('https://') || u.length > 4096) return;
            const key = (isPreview ? 'P:' : 'F:') + u;
            if (seen.has(key) || media.length >= 16) return;
            seen.add(key);
            media.push({ url: u, preview: Boolean(isPreview) });
        };
        document.querySelectorAll('video, video source').forEach((el) => {
            const videoEl = el.tagName === 'VIDEO' ? el : el.closest('video');
            const idCls = ((videoEl && (videoEl.id + ' ' + videoEl.className)) || '')
                + ' ' + (el.id || '') + ' ' + (el.className || '');
            const isPrev = /preview|trailer|sample|teaser/i.test(idCls);
            const src = el.getAttribute('src')
                || el.getAttribute('data-src')
                || (el.tagName === 'VIDEO' ? el.currentSrc : '');
            if (src) pushMedia(src, isPrev);
        });
        document.querySelectorAll('[data-stream-url],[data-hls-url],[data-play-url],[data-video-url]').forEach((el) => {
            const idCls = (el.id || '') + ' ' + (el.className || '');
            const isPrev = /preview|trailer|sample|teaser/i.test(idCls);
            for (const attr of ['data-stream-url', 'data-hls-url', 'data-play-url', 'data-video-url']) {
                const v = el.getAttribute(attr);
                if (v) pushMedia(v, isPrev);
            }
        });
        return {
            region_blocked: regionBlocked,
            human_challenge: humanChallenge,
            age_gate: ageGate,
            authenticated: authenticated,
            account_hint: accountHint,
            login_form: loginForm,
            media: media,
        };
    } catch (_err) {
        return null;
    }
})()"""


def _is_frozen_lite() -> bool:
    """Return True when running from a frozen PyInstaller Lite bundle."""
    if not getattr(sys, "frozen", False):
        return False
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return False
    try:
        marker = Path(base, _VARIANT_MARKER).read_text("utf-8").strip().lower()
    except OSError:
        return False
    return marker == "lite"


def webengine_available() -> bool:
    """Check dynamically whether QtWebEngineCore and QtWebEngineWidgets can be loaded.

    Never caches True statically so tests monkeypatching
    ``sys.modules["PySide6.QtWebEngineCore"] = None`` or frozen Lite markers
    always observe immediate degradation.
    """
    if _is_frozen_lite():
        return False
    for mod_name in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"):
        if mod_name in sys.modules and sys.modules[mod_name] is None:
            return False
    try:
        import PySide6.QtWebEngineCore  # noqa: F401
        import PySide6.QtWebEngineWidgets  # noqa: F401
    except (ImportError, OSError):
        return False
    return True


def _alive(obj: Any) -> bool:
    if obj is None:
        return False
    try:
        from shiboken6 import isValid

        return bool(isValid(obj))
    except ImportError:
        return True


def _safe_disconnect(signal: Any, slot: Any) -> None:
    try:
        signal.disconnect(slot)
    except (RuntimeError, TypeError):
        pass


def _sync_delete_qobject(obj: Any) -> None:
    """Synchronously destroy a live C++ QObject (falling back to deleteLater for non-Qt stubs)."""
    if obj is None:
        return
    if isinstance(obj, QObject):
        try:
            import shiboken6
        except ImportError:
            pass
        else:
            try:
                if shiboken6.isValid(obj):
                    shiboken6.delete(obj)
            except (RuntimeError, TypeError):
                pass
            return
    if _alive(obj):
        delete_later = getattr(obj, "deleteLater", None)
        if callable(delete_later):
            try:
                delete_later()
            except RuntimeError:
                pass


def _is_site_url(url: QUrl) -> bool:
    """Return True iff *url* targets official https://[www.]javdb.com:443 without userinfo."""
    if not isinstance(url, QUrl) or not url.isValid():
        return False
    raw = url.toString(QUrl.FullyEncoded)
    if not raw or len(raw) > _MAX_URL_LENGTH:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in raw):
        return False
    return (
        url.scheme() == "https"
        and url.host().lower() in ALLOWED_SITE_HOSTS
        and not url.userInfo()
        and url.port(443) == 443
    )


def _looks_like_media_url(raw_url: str) -> bool:
    """Fast, pure-string pre-filter safe to run on Chromium's IO thread."""
    if not isinstance(raw_url, str) or not 12 <= len(raw_url) <= _MAX_URL_LENGTH:
        return False
    if not raw_url.startswith("https://"):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() or ch == "\\" for ch in raw_url):
        return False
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return False
    path = (parsed.path or "").lower()
    if not path or path.endswith(_IGNORED_MEDIA_EXTENSIONS):
        return False
    return path.endswith((".m3u8", ".mp4")) or ".m3u8" in path or ".mp4" in path


def _is_preview_media_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    target = f"{parsed.path or ''}?{parsed.query or ''}"
    return bool(_PREVIEW_URL_RE.search(target))


def _is_safe_public_media_url(url: str) -> bool:
    from ...core.javdb_transport import is_safe_public_https_url

    return bool(is_safe_public_https_url(url, resolve_dns=False))


class JavdbWebBridge(QWidget):
    """Hardened, ephemeral-profile QtWebEngine bridge with graceful Lite degradation."""

    page_state_changed = Signal(str, str)
    auth_changed = Signal(bool, str)
    media_url_observed = Signal(str, bool)
    html_snapshot_ready = Signal(str, str, int)
    fullscreen_requested = Signal(object)
    sync_requested = Signal()
    media_handoff_requested = Signal(str, bool)
    import_cookies_requested = Signal()
    open_external_requested = Signal()

    def __init__(
        self,
        session_store: JavdbSessionStore,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent if isinstance(parent, QWidget) else None)
        self.setObjectName("javdbWebBridge")
        self._session_store = session_store
        self._available = False
        self._shut = False
        self._generation = 0
        self._app_world_id = 1
        self._last_auth_state: tuple[bool, str] | None = None
        self._observed_media: set[tuple[str, bool]] = set()
        self._latest_media: tuple[str, bool] | None = None
        self._address_is_secure = True
        self._view: Any = None
        self._page: Any = None
        self._profile: Any = None
        self._interceptor: Any = None
        self._cookie_store: Any = None
        self._action_links: list[tuple[Any, Any]] = []
        self._unbind_theme: Any = None
        self._media_ui_connected = False

        self._toolbar: QFrame | None = None
        self._back_btn: QPushButton | None = None
        self._forward_btn: QPushButton | None = None
        self._reload_btn: QPushButton | None = None
        self._home_btn: QPushButton | None = None
        self._address_box: QFrame | None = None
        self._url_icon_lbl: QLabel | None = None
        self._url_input: QLineEdit | None = None
        self._sync_btn: QPushButton | None = None
        self._handoff_btn: QPushButton | None = None
        self._lite_empty_state: EmptyState | None = None

        self.toolbar: QFrame | None = None
        self.back_btn: QPushButton | None = None
        self.forward_btn: QPushButton | None = None
        self.reload_btn: QPushButton | None = None
        self.home_btn: QPushButton | None = None
        self.address_box: QFrame | None = None
        self.url_input: QLineEdit | None = None
        self.sync_btn: QPushButton | None = None
        self.handoff_btn: QPushButton | None = None
        self.lite_empty_state: EmptyState | None = None

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)

        self._init_webengine()
        if self._available:
            self._build_toolbar()
            self.media_url_observed.connect(self._on_media_observed_ui)
            self._media_ui_connected = True
        else:
            self._build_lite_fallback()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    @staticmethod
    def _make_nav_button(
        parent: QWidget,
        *,
        object_name: str,
        tooltip: str,
        accessible_name: str,
    ) -> QPushButton:
        btn = QPushButton("", parent)
        btn.setObjectName(object_name)
        btn.setProperty("tier", "ghost")
        btn.setFixedSize(32, 32)
        btn.setIconSize(QSize(15, 15))
        btn.setStyleSheet("QPushButton { padding: 0px; }")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setAutoDefault(False)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(accessible_name)
        return btn

    def _build_toolbar(self) -> None:
        toolbar = QFrame(self)
        toolbar.setObjectName("studioSurfaceCard")
        bar_lay = QHBoxLayout(toolbar)
        bar_lay.setContentsMargins(10, 6, 10, 6)
        bar_lay.setSpacing(6)

        back_btn = self._make_nav_button(
            toolbar,
            object_name="javdbWebBack",
            tooltip="后退",
            accessible_name="后退",
        )
        forward_btn = self._make_nav_button(
            toolbar,
            object_name="javdbWebForward",
            tooltip="前进",
            accessible_name="前进",
        )
        reload_btn = self._make_nav_button(
            toolbar,
            object_name="javdbWebReload",
            tooltip="刷新当前页面",
            accessible_name="刷新",
        )
        home_btn = self._make_nav_button(
            toolbar,
            object_name="javdbWebHome",
            tooltip="回到首页",
            accessible_name="回到首页",
        )

        self._wire_nav_action(back_btn, "back")
        self._wire_nav_action(forward_btn, "forward")
        self._wire_nav_action(reload_btn, "reload")
        home_btn.clicked.connect(self.open_home)

        bar_lay.addWidget(back_btn)
        bar_lay.addWidget(forward_btn)
        bar_lay.addWidget(reload_btn)
        bar_lay.addWidget(home_btn)

        address_box = QFrame(toolbar)
        address_box.setObjectName("cinemaSearchBox")
        address_box.setFixedHeight(32)
        addr_lay = QHBoxLayout(address_box)
        addr_lay.setContentsMargins(8, 0, 8, 0)
        addr_lay.setSpacing(6)

        url_icon_lbl = QLabel(address_box)
        url_icon_lbl.setObjectName("javdbWebAddressIcon")
        url_icon_lbl.setFixedSize(16, 16)
        url_icon_lbl.setAlignment(Qt.AlignCenter)
        url_icon_lbl.setStyleSheet("background: transparent; border: none;")
        addr_lay.addWidget(url_icon_lbl)

        url_input = QLineEdit(address_box)
        url_input.setObjectName("javdbWebAddress")
        url_input.setFixedHeight(30)
        url_input.setMinimumWidth(160)
        url_input.setFont(mono_font())
        url_input.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0px; }")
        url_input.setText("")
        url_input.setAccessibleName("官方站点地址栏")
        url_input.setToolTip("只允许官方 HTTPS 地址")
        url_input.returnPressed.connect(self._on_address_submitted)
        addr_lay.addWidget(url_input, 1)
        bar_lay.addWidget(address_box, 1)

        sync_btn = QPushButton("同步到影院", toolbar)
        sync_btn.setObjectName("javdbWebSync")
        sync_btn.setProperty("tier", "primary")
        sync_btn.setFixedHeight(32)
        sync_btn.setIconSize(QSize(15, 15))
        sync_btn.setStyleSheet("QPushButton { padding: 0px 12px; }")
        sync_btn.setCursor(Qt.PointingHandCursor)
        sync_btn.setAutoDefault(False)
        sync_btn.setToolTip("同步网页会话和目录")
        sync_btn.setAccessibleName("同步到影院")
        sync_btn.clicked.connect(self._on_sync_clicked)
        bar_lay.addWidget(sync_btn)

        handoff_btn = QPushButton("影院播放", toolbar)
        handoff_btn.setObjectName("javdbWebHandoff")
        handoff_btn.setProperty("pill", True)
        handoff_btn.setFixedHeight(32)
        handoff_btn.setIconSize(QSize(15, 15))
        handoff_btn.setStyleSheet("QPushButton { padding: 0px 12px; }")
        handoff_btn.setCursor(Qt.PointingHandCursor)
        handoff_btn.setAutoDefault(False)
        handoff_btn.setEnabled(False)
        handoff_btn.setToolTip("检测到视频后可移交")
        handoff_btn.setAccessibleName("移交影院播放器")
        handoff_btn.clicked.connect(self._on_handoff_clicked)
        bar_lay.addWidget(handoff_btn)

        self._toolbar = self.toolbar = toolbar
        self._back_btn = self.back_btn = back_btn
        self._forward_btn = self.forward_btn = forward_btn
        self._reload_btn = self.reload_btn = reload_btn
        self._home_btn = self.home_btn = home_btn
        self._address_box = self.address_box = address_box
        self._url_icon_lbl = url_icon_lbl
        self._url_input = self.url_input = url_input
        self._sync_btn = self.sync_btn = sync_btn
        self._handoff_btn = self.handoff_btn = handoff_btn

        self._layout.insertWidget(0, toolbar, 0)

    def _wire_nav_action(self, btn: QPushButton, action_name: str) -> None:
        action = self.page_action(action_name)
        btn.clicked.connect(lambda _checked=False, name=action_name: self._trigger_page_action(name))
        if action is None:
            btn.setEnabled(False)
            return
        btn.setEnabled(bool(action.isEnabled()))
        ref = weakref.ref(self)

        def _sync_state() -> None:
            w = ref()
            if w is None or w._shut:
                return
            if _alive(btn) and _alive(action):
                try:
                    btn.setEnabled(bool(action.isEnabled()))
                except RuntimeError:
                    return
                w._refresh_icons()

        action.changed.connect(_sync_state)
        self._action_links.append((action, _sync_state))

    def _trigger_page_action(self, action_name: str) -> None:
        if not self.is_available:
            return
        action = self.page_action(action_name)
        if action is not None and _alive(action) and action.isEnabled():
            action.trigger()

    def _build_lite_fallback(self) -> None:
        card = EmptyState(
            "精简版无内置浏览器",
            "可在浏览器登录官网并导入 Cookie，"
            "或继续浏览目录。内置浏览和播放移交需完整版。",
            icon_name="layers",
            action_text="导入 Cookie",
            on_action=self._on_lite_import_clicked,
            secondary_text="在浏览器打开",
            on_secondary=self._on_lite_external_clicked,
            parent=self,
        )
        card.title_lbl.setTextFormat(Qt.PlainText)
        card.sub_lbl.setTextFormat(Qt.PlainText)
        if card.action_btn is not None:
            card.action_btn.setObjectName("javdbBridgeLiteImport")
            card.action_btn.setFixedHeight(32)
            card.action_btn.setAccessibleName("导入 Cookie")
        if card.secondary_btn is not None:
            card.secondary_btn.setObjectName("javdbBridgeLiteExternal")
            card.secondary_btn.setFixedHeight(32)
            card.secondary_btn.setAccessibleName("在浏览器打开")
        self._lite_empty_state = self.lite_empty_state = card
        self._layout.addWidget(card, 1)

    def apply_theme(self) -> None:
        """Apply current 4-theme tokens to bridge chrome and refresh toolbar icons."""
        if self._shut:
            return
        bg = studio_theme.token("bg")
        card = studio_theme.token("card")
        inp = studio_theme.token("input")
        border = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        text = studio_theme.token("text")
        self.setStyleSheet(
            f"QWidget#javdbWebBridge {{ background: {bg}; color: {text}; }}"
            f"QFrame#studioSurfaceCard {{ background: {card}; border: 1px solid {border}; border-radius: 10px; }}"
            f"QFrame#cinemaSearchBox {{ background: {inp}; border: 1px solid {border_strong}; border-radius: 8px; }}"
            f"QLineEdit#javdbWebAddress {{ background: transparent; border: none; color: {text}; padding: 0px; }}"
        )
        if self._available:
            self._refresh_icons()

    @staticmethod
    def sanitize_console_message(level: Any, message: Any, line: Any = 0, source: Any = "") -> str:
        """Redact sensitive tokens from a WebEngine JS console message and log a safe debug trace."""
        safe_msg = _RE_CTRL_CHARS.sub(" ", redact_portal_text(message)).strip()
        safe_src = _RE_CTRL_CHARS.sub(" ", redact_portal_url(source)).strip()
        try:
            line_no = int(line or 0)
        except (TypeError, ValueError):
            line_no = 0
        formatted = f"console[{level}] {safe_src}:{line_no} {safe_msg}".strip()
        _log.debug("%s", formatted)
        return formatted

    def _log_bridge_event(self, step: str, detail: Any = "", *, level: int = logging.DEBUG) -> str:
        safe_step = _RE_CTRL_CHARS.sub(" ", redact_portal_text(step)).strip() or "bridge"
        safe_detail = _RE_CTRL_CHARS.sub(" ", redact_portal_text(detail)).strip()
        line = f"[bridge] {safe_step} | {safe_detail}" if safe_detail else f"[bridge] {safe_step}"
        _log.log(level, "%s", line)
        return line

    def _emit_page_state(self, state_code: str, display_text: str) -> None:
        if self._shut:
            return
        safe_code = _RE_CTRL_CHARS.sub(" ", redact_portal_text(state_code)).strip()
        safe_text = _RE_CTRL_CHARS.sub(" ", redact_portal_text(display_text)).strip()
        self.page_state_changed.emit(safe_code, safe_text)

    def _refresh_icons(self) -> None:
        if self._shut:
            return
        nav_specs = (
            (self._back_btn, "chevron_left"),
            (self._forward_btn, "chevron_right"),
            (self._reload_btn, "sync"),
            (self._home_btn, "globe"),
        )
        for btn, icon_name in nav_specs:
            if btn is not None and _alive(btn):
                role = "text" if btn.isEnabled() else "disabled"
                btn.setIcon(studio_theme.icon(icon_name, role, 15))
        if self._url_icon_lbl is not None and _alive(self._url_icon_lbl):
            prefix_icon = "shield" if self._address_is_secure else "globe"
            self._url_icon_lbl.setPixmap(studio_theme.pixmap(prefix_icon, "muted", 14))
        if self._sync_btn is not None and _alive(self._sync_btn):
            pri_fg = "#09090b" if studio_theme.is_dark else "#ffffff"
            self._sync_btn.setIcon(
                studio_theme.icon("check", "accent_fg", 15, color_override=pri_fg)
            )
        if self._handoff_btn is not None and _alive(self._handoff_btn):
            role = "text" if self._handoff_btn.isEnabled() else "disabled"
            self._handoff_btn.setIcon(studio_theme.icon("film", role, 15))

    def _set_address_url(self, url: QUrl) -> None:
        if self._shut or self._url_input is None or not _alive(self._url_input):
            return
        is_official = _is_site_url(url)
        self._address_is_secure = is_official
        if is_official:
            display = redact_portal_url(url)
        else:
            display = _READY_TEXT
        if self._url_input.text() != display:
            self._url_input.setText(display)
            self._url_input.setCursorPosition(0)
        if self._url_icon_lbl is not None and _alive(self._url_icon_lbl):
            prefix_icon = "shield" if is_official else "globe"
            self._url_icon_lbl.setPixmap(studio_theme.pixmap(prefix_icon, "muted", 14))

    def _sync_address_bar(self) -> None:
        if not self.is_available:
            return
        self._set_address_url(self.current_url())

    @Slot()
    def _on_address_submitted(self) -> None:
        if self._shut or not self.is_available or self._url_input is None:
            return
        raw = self._url_input.text().strip()
        if not raw:
            self._sync_address_bar()
            return
        raw_low = raw.lower()
        if raw.startswith("/") and not raw.startswith("//"):
            candidate = f"https://javdb.com{raw}"
        elif "://" not in raw and (
            raw_low in ("javdb.com", "www.javdb.com")
            or raw_low.startswith(("javdb.com/", "www.javdb.com/"))
        ):
            candidate = f"https://{raw}"
        else:
            candidate = raw
        if not self.open_url(candidate):
            self._sync_address_bar()

    @Slot(QUrl)
    def _on_url_changed(self, url: QUrl) -> None:
        if self._shut:
            return
        self._set_address_url(url)

    @Slot()
    def _on_sync_clicked(self) -> None:
        if self._shut or not self.is_available:
            return
        self.sync_requested.emit()

    @Slot()
    def _on_handoff_clicked(self) -> None:
        if self._shut or self._latest_media is None:
            return
        stream_url, is_preview = self._latest_media
        self.media_handoff_requested.emit(stream_url, is_preview)

    @Slot()
    def _on_lite_import_clicked(self) -> None:
        if self._shut:
            return
        self.import_cookies_requested.emit()

    @Slot()
    def _on_lite_external_clicked(self) -> None:
        if self._shut:
            return
        self.open_external_requested.emit()

    @Slot(str, bool)
    def _on_media_observed_ui(self, stream_url: str, is_preview: bool) -> None:
        if self._shut:
            return
        clean = str(stream_url or "").strip()
        if not clean:
            return
        preview_flag = bool(is_preview)
        prev = self._latest_media
        if prev is None or (prev[1] and not preview_flag) or prev[1] == preview_flag:
            self._latest_media = (clean, preview_flag)
        if self._handoff_btn is not None and _alive(self._handoff_btn):
            cur_preview = self._latest_media[1]
            self._handoff_btn.setEnabled(True)
            self._handoff_btn.setText("播放预告片" if cur_preview else "移交影院")
            self._handoff_btn.setToolTip(
                "移交当前预告片"
                if cur_preview
                else "移交当前视频"
            )
            self._refresh_icons()

    def _clear_observed_media_ui(self) -> None:
        self._latest_media = None
        if self._handoff_btn is not None and _alive(self._handoff_btn):
            self._handoff_btn.setEnabled(False)
            self._handoff_btn.setText("影院播放")
            self._handoff_btn.setToolTip("检测到视频后可移交")
            self._refresh_icons()

    def _init_webengine(self) -> None:
        if not webengine_available():
            return
        try:
            from PySide6.QtWebEngineCore import (
                QWebEnginePage,
                QWebEngineProfile,
                QWebEngineScript,
                QWebEngineSettings,
                QWebEngineUrlRequestInterceptor,
            )
            from PySide6.QtWebEngineWidgets import QWebEngineView
        except (ImportError, OSError):
            return

        class SitePage(QWebEnginePage):
            def javaScriptConsoleMessage(self, level, message, line, source):  # noqa: N802
                # Never forward raw page console output or URLs into Qt's default app log.
                self._last_console_event = JavdbWebBridge.sanitize_console_message(
                    level, message, line, source
                )

            def acceptNavigationRequest(self, url, _navigation_type, is_main_frame):  # noqa: N802
                if is_main_frame:
                    return _is_site_url(url)
                return url.scheme() in _ALLOWED_SUBFRAME_SCHEMES

        class _MediaUrlInterceptor(QWebEngineUrlRequestInterceptor):
            media_observed = Signal(str)

            def __init__(self, parent: QObject | None = None) -> None:
                super().__init__(parent)
                self._lock = threading.Lock()
                self._active = True

            def deactivate(self) -> None:
                with self._lock:
                    self._active = False

            def interceptRequest(self, info) -> None:  # noqa: N802
                with self._lock:
                    if not self._active:
                        return
                try:
                    raw = info.requestUrl().toString(QUrl.FullyEncoded)
                except Exception:
                    return
                if _looks_like_media_url(raw):
                    self.media_observed.emit(raw)

        view = QWebEngineView(self)
        view.setContextMenuPolicy(Qt.NoContextMenu)

        # Unnamed profile is strictly off-the-record (ephemeral RAM-only).
        profile = QWebEngineProfile(self)
        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.MemoryHttpCache)
        profile.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.NoPersistentCookies
        )

        page = SitePage(profile, view)
        # Keep profile owned by page so Qt always destroys QWebEnginePage's private
        # adapter before its QObject children (profile + interceptor), even if view
        # is reparented into a tab container by the caller.
        profile.setParent(page)
        view.setPage(page)

        interceptor = _MediaUrlInterceptor(profile)
        profile.setUrlRequestInterceptor(interceptor)
        interceptor.media_observed.connect(self._on_intercepted_media_url, Qt.QueuedConnection)
        profile.downloadRequested.connect(self._on_download_requested)

        settings = page.settings()
        attr = QWebEngineSettings.WebAttribute
        settings.setUnknownUrlSchemePolicy(
            QWebEngineSettings.UnknownUrlSchemePolicy.DisallowUnknownUrlSchemes
        )
        settings.setAttribute(attr.LocalContentCanAccessFileUrls, False)
        settings.setAttribute(attr.LocalContentCanAccessRemoteUrls, False)
        settings.setAttribute(attr.AllowRunningInsecureContent, False)
        settings.setAttribute(attr.PlaybackRequiresUserGesture, True)
        settings.setAttribute(attr.FullScreenSupportEnabled, True)

        if hasattr(page, "permissionRequested"):
            page.permissionRequested.connect(self._on_permission_requested)
        elif hasattr(page, "featurePermissionRequested"):
            page.featurePermissionRequested.connect(
                lambda origin, feature, p=page: p.setFeaturePermission(
                    origin,
                    feature,
                    QWebEnginePage.PermissionPolicy.PermissionDeniedByUser,
                )
            )
        page.newWindowRequested.connect(self._on_new_window_requested)
        page.fullScreenRequested.connect(self._on_fullscreen_requested)

        cookie_store = profile.cookieStore()
        if cookie_store is not None:
            cookie_store.cookieAdded.connect(self._on_cookie_added)
            cookie_store.cookieRemoved.connect(self._on_cookie_removed)

        view.loadStarted.connect(self._on_load_started)
        view.loadFinished.connect(self._on_load_finished)
        view.urlChanged.connect(self._on_url_changed)

        self._view = view
        self._page = page
        self._profile = profile
        self._interceptor = interceptor
        self._cookie_store = cookie_store
        self._app_world_id = int(QWebEngineScript.ScriptWorldId.ApplicationWorld.value)
        self._layout.addWidget(view, 1)
        self._available = True

    def childEvent(self, event) -> None:  # noqa: N802
        if (
            event is not None
            and event.type() == QEvent.ChildRemoved
            and self._view is not None
            and event.child() is self._view
        ):
            self.hide()
        super().childEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    @property
    def is_available(self) -> bool:
        return bool(
            self._available
            and not self._shut
            and _alive(self._view)
            and _alive(self._page)
        )

    def view_widget(self) -> QWidget | None:
        if not self.is_available:
            return None
        return self._view

    def toolbar_widget(self) -> QFrame | None:
        if not self.is_available or not _alive(self._toolbar):
            return None
        return self._toolbar

    def set_toolbar_visible(self, visible: bool) -> None:
        if self._toolbar is not None and _alive(self._toolbar):
            self._toolbar.setVisible(bool(visible))

    def latest_media_url(self) -> tuple[str, bool] | None:
        return self._latest_media

    def page_action(self, name: str) -> Any:
        if not self.is_available or self._page is None:
            return None
        web_action = self._page.WebAction
        mapping = {
            "back": web_action.Back,
            "forward": web_action.Forward,
            "reload": web_action.Reload,
            "exit_fullscreen": web_action.ExitFullScreen,
        }
        action_id = mapping.get(str(name or "").strip().lower())
        if action_id is None:
            return None
        return self._page.action(action_id)

    def open_login(self) -> None:
        if not self.is_available:
            return
        target = QUrl(LOGIN_URL)
        self._view.load(target)
        self._set_address_url(target)

    def open_home(self) -> None:
        if not self.is_available:
            return
        target = QUrl(HOME_URL)
        self._view.load(target)
        self._set_address_url(target)

    def open_url(self, url: str | QUrl) -> bool:
        if not self.is_available:
            return False
        if isinstance(url, QUrl):
            target = url
        elif isinstance(url, str):
            target = QUrl(url.strip())
        else:
            return False
        if not _is_site_url(target):
            return False
        self._view.load(target)
        self._set_address_url(target)
        return True

    def current_url(self) -> QUrl:
        if not self.is_available:
            return QUrl()
        return self._view.url()

    def request_html(self, req_id: int = 0) -> None:
        if not self.is_available:
            return
        current_gen = self._generation
        target_req_id = int(req_id)

        def _on_html(html: str) -> None:
            if self._shut or current_gen != self._generation or not self.is_available:
                return
            final_url = self.current_url().toString(QUrl.FullyEncoded)
            snapshot = str(html or "")
            if len(snapshot) > _MAX_HTML_SNAPSHOT_CHARS:
                snapshot = snapshot[:_MAX_HTML_SNAPSHOT_CHARS]
            self.html_snapshot_ready.emit(final_url, snapshot, target_req_id)

        self._page.toHtml(_on_html)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._available = False
        self._generation += 1
        self._observed_media.clear()
        self._latest_media = None

        theme_unbind = self._unbind_theme
        self._unbind_theme = None
        if callable(theme_unbind):
            theme_unbind()

        if self._media_ui_connected:
            self._media_ui_connected = False
            _safe_disconnect(self.media_url_observed, self._on_media_observed_ui)

        action_links = list(self._action_links)
        self._action_links.clear()
        for action, slot in action_links:
            if action is not None and _alive(action):
                _safe_disconnect(action.changed, slot)

        interceptor = self._interceptor
        profile = self._profile
        page = self._page
        view = self._view
        cookie_store = self._cookie_store

        self._interceptor = None
        self._profile = None
        self._page = None
        self._view = None
        self._cookie_store = None

        if interceptor is not None:
            interceptor.deactivate()
            _safe_disconnect(interceptor.media_observed, self._on_intercepted_media_url)

        if profile is not None and _alive(profile):
            try:
                profile.setUrlRequestInterceptor(None)
            except RuntimeError:
                pass
            _safe_disconnect(profile.downloadRequested, self._on_download_requested)

        if cookie_store is not None and _alive(cookie_store):
            _safe_disconnect(cookie_store.cookieAdded, self._on_cookie_added)
            _safe_disconnect(cookie_store.cookieRemoved, self._on_cookie_removed)

        if page is not None and _alive(page):
            if hasattr(page, "setUrlRequestInterceptor"):
                try:
                    page.setUrlRequestInterceptor(None)
                except (RuntimeError, TypeError):
                    pass
            if hasattr(page, "permissionRequested"):
                _safe_disconnect(page.permissionRequested, self._on_permission_requested)
            _safe_disconnect(page.newWindowRequested, self._on_new_window_requested)
            _safe_disconnect(page.fullScreenRequested, self._on_fullscreen_requested)

        if view is not None and _alive(view):
            _safe_disconnect(view.loadStarted, self._on_load_started)
            _safe_disconnect(view.loadFinished, self._on_load_finished)
            _safe_disconnect(view.urlChanged, self._on_url_changed)
            try:
                view.stop()
            except RuntimeError:
                pass
            if view.parent() is self:
                self._layout.removeWidget(view)
            view.hide()

        if page is not None and _alive(page):
            web_action = getattr(page, "WebAction", None)
            stop_action = getattr(web_action, "Stop", None) if web_action is not None else None
            if stop_action is not None and hasattr(page, "triggerAction"):
                try:
                    page.triggerAction(stop_action)
                except (RuntimeError, TypeError):
                    pass
            if hasattr(page, "setUrl"):
                try:
                    page.setUrl(QUrl("about:blank"))
                except (RuntimeError, TypeError):
                    pass

        # Unparent profile before synchronous page teardown so QWebEngineProfile strictly
        # outlives QWebEnginePage and never dies inside ~QWebEnginePage() / QApplication exit.
        if profile is not None and _alive(profile):
            set_parent = getattr(profile, "setParent", None)
            if callable(set_parent):
                try:
                    set_parent(None)
                except (RuntimeError, TypeError):
                    pass

        _sync_delete_qobject(page)
        _sync_delete_qobject(view)
        _sync_delete_qobject(interceptor)
        _sync_delete_qobject(profile)

        if self._toolbar is not None and _alive(self._toolbar):
            self._toolbar.setEnabled(False)
        if self._lite_empty_state is not None and _alive(self._lite_empty_state):
            self._lite_empty_state.setEnabled(False)

    @Slot(object)
    def _on_download_requested(self, request: Any) -> None:
        try:
            request.cancel()
        except Exception as exc:
            self._log_bridge_event("download_cancel", f"{type(exc).__name__}: {exc}")

    @Slot(object)
    def _on_permission_requested(self, permission: Any) -> None:
        try:
            permission.deny()
        except Exception as exc:
            self._log_bridge_event("permission_deny", f"{type(exc).__name__}: {exc}")

    @Slot(object)
    def _on_new_window_requested(self, request: Any) -> None:
        if self._shut or not _alive(self._page):
            return
        try:
            if request.isUserInitiated() and _is_site_url(request.requestedUrl()):
                request.openIn(self._page)
        except Exception as exc:
            self._log_bridge_event("new_window", f"{type(exc).__name__}: {exc}")

    @Slot(object)
    def _on_fullscreen_requested(self, request: Any) -> None:
        if self._shut:
            return
        self.fullscreen_requested.emit(request)

    @Slot(object)
    def _on_cookie_added(self, cookie: Any) -> None:
        if self._shut:
            return
        try:
            norm_domain = str(cookie.domain() or "").strip().lstrip(".").lower()
            if norm_domain not in ALLOWED_SITE_HOSTS:
                return
            name = bytes(cookie.name()).decode("utf-8", errors="ignore").strip()
            value = bytes(cookie.value()).decode("utf-8", errors="ignore").strip()
            if not name:
                return
            path = str(cookie.path() or "/").strip() or "/"
            expires: float | None = None
            if not cookie.isSessionCookie():
                exp_dt = cookie.expirationDate()
                if exp_dt is not None and exp_dt.isValid():
                    expires = float(exp_dt.toSecsSinceEpoch())
            had_session = self._session_store.has_session_cookie()
            accepted = self._session_store.set_cookie(
                name,
                value,
                norm_domain,
                path=path,
                secure=bool(cookie.isSecure()),
                http_only=bool(cookie.isHttpOnly()),
                expires=expires,
            )
            if accepted:
                has_session = self._session_store.has_session_cookie()
                if has_session != had_session:
                    self._emit_auth_if_changed(has_session, self._session_store.account_hint)
        except Exception as exc:
            self._log_bridge_event("cookie_added", f"{type(exc).__name__}: {exc}")

    def sync_cookies_to_webengine(self) -> int:
        """Write all cookies from ``JavdbSessionStore`` into QtWebEngine's cookie store.

        Returns the number of cookies that were synced.
        """
        if not self.is_available or self._cookie_store is None:
            return 0
        try:
            from PySide6.QtNetwork import QNetworkCookie
        except ImportError:
            return 0

        cookies = self._session_store.all_cookies()
        synced = 0
        javdb_url = QUrl("https://javdb.com/")
        www_url = QUrl("https://www.javdb.com/")

        for entry in cookies:
            if not entry.name or not entry.value:
                continue
            try:
                cookie = QNetworkCookie(
                    QByteArray(entry.name.encode("utf-8")),
                    QByteArray(entry.value.encode("utf-8")),
                )
                domain = str(entry.domain or "javdb.com").lstrip(".").lower()
                cookie.setDomain(domain)
                cookie.setPath(entry.path or "/")
                cookie.setSecure(bool(entry.secure))
                cookie.setHttpOnly(bool(entry.http_only))
                if entry.expires is not None and int(entry.expires or 0) > 0:
                    from PySide6.QtCore import QDateTime

                    cookie.setExpirationDate(QDateTime.fromSecsSinceEpoch(int(entry.expires)))
                # QWebEngineCookieStore only exposes setCookie(); apply it to the
                # canonical origins this bridge is allowed to navigate to.
                self._cookie_store.setCookie(cookie, javdb_url)
                if domain == "javdb.com":
                    # also cover the www host variant used by some pages
                    www_cookie = QNetworkCookie(
                        QByteArray(entry.name.encode("utf-8")),
                        QByteArray(entry.value.encode("utf-8")),
                    )
                    www_cookie.setDomain("www.javdb.com")
                    www_cookie.setPath(entry.path or "/")
                    www_cookie.setSecure(bool(entry.secure))
                    www_cookie.setHttpOnly(bool(entry.http_only))
                    if entry.expires is not None and int(entry.expires or 0) > 0:
                        from PySide6.QtCore import QDateTime

                        www_cookie.setExpirationDate(
                            QDateTime.fromSecsSinceEpoch(int(entry.expires))
                        )
                    self._cookie_store.setCookie(www_cookie, www_url)
                synced += 1
            except Exception as exc:
                self._log_bridge_event("sync_cookie", f"{type(exc).__name__}: {exc}")
                continue

        return synced

    def set_proxy_config(self, proxy_mode: str, custom_proxy: str) -> None:
        """Accept workspace proxy configuration for the browser bridge.

        QtWebEngine's Chromium network stack does not expose a per-profile
        runtime proxy in PySide6, and changing the application-wide proxy here
        would hijack the rest of the app's downloads.  The embedded browser
        therefore keeps following the system proxy (which honors the app-level
        "global" mode), and this method stays a safe no-op instead of crashing
        with ``AttributeError`` on the nonexistent ``setProxyConfig`` API.
        """
        if not self.is_available:
            return
        # Deliberately inert; see docstring. Direct/custom workspace proxies
        # still fully apply to the catalog/detail/API pipeline (JavdbTransport
        # and JavdbApiClient), only the embedded browser tab is unaffected.
        _ = (proxy_mode, custom_proxy)

    @Slot(object)
    def _on_cookie_removed(self, cookie: Any) -> None:
        if self._shut:
            return
        try:
            norm_domain = str(cookie.domain() or "").strip().lstrip(".").lower()
            if norm_domain not in ALLOWED_SITE_HOSTS:
                return
            name = bytes(cookie.name()).decode("utf-8", errors="ignore").strip()
            if not name:
                return
            had_session = self._session_store.has_session_cookie()
            removed = self._session_store.remove_cookie(name, domain=norm_domain)
            if removed:
                has_session = self._session_store.has_session_cookie()
                if has_session != had_session:
                    if not has_session:
                        self._session_store.set_account_hint("")
                    self._emit_auth_if_changed(has_session, self._session_store.account_hint)
        except Exception as exc:
            self._log_bridge_event("cookie_removed", f"{type(exc).__name__}: {exc}")

    @Slot(str)
    def _on_intercepted_media_url(self, raw_url: str) -> None:
        self._handle_observed_media(raw_url, force_preview=False)

    def _handle_observed_media(self, raw_url: str, *, force_preview: bool = False) -> None:
        if self._shut or not isinstance(raw_url, str):
            return
        clean_url = raw_url.strip()
        if clean_url.startswith("//"):
            clean_url = f"https:{clean_url}"
        if not _is_safe_public_media_url(clean_url):
            return
        is_preview = bool(force_preview or _is_preview_media_url(clean_url))
        key = (clean_url, is_preview)
        if key in self._observed_media or len(self._observed_media) >= _MAX_OBSERVED_MEDIA:
            return
        self._observed_media.add(key)
        self.media_url_observed.emit(clean_url, is_preview)

    def _emit_auth_if_changed(self, authenticated: bool, account_hint: str) -> None:
        safe_hint = _RE_CTRL_CHARS.sub(" ", redact_portal_text(account_hint)).strip()
        state = (bool(authenticated), safe_hint)
        if state != self._last_auth_state:
            self._last_auth_state = state
            self.auth_changed.emit(state[0], state[1])

    @Slot()
    def _on_load_started(self) -> None:
        if self._shut:
            return
        self._generation += 1
        self._observed_media.clear()
        self._clear_observed_media_ui()
        self._emit_page_state("loading", _LOADING_TEXT)

    @Slot(bool)
    def _on_load_finished(self, ok: bool) -> None:
        if self._shut:
            return
        self._generation += 1
        if not ok:
            self._log_bridge_event("load_finished", "network_error", level=logging.WARNING)
            self._emit_page_state(
                JavdbPageState.NETWORK_ERROR.value,
                _LOAD_FAILED_TEXT,
            )
            return
        self._emit_page_state(JavdbPageState.OK.value, _READY_TEXT)
        if not self.is_available:
            return
        self._sync_address_bar()
        if not _is_site_url(self._view.url()):
            return
        current = self._generation

        def checked(result: Any) -> None:
            self._handle_probe_result(current, result)

        self._page.runJavaScript(_PROBE_JS, self._app_world_id, checked)

    def _handle_probe_result(self, generation: int, result: Any) -> None:
        if self._shut or generation != self._generation:
            return
        if result is True:
            self._emit_page_state(
                JavdbPageState.REGION_BLOCKED.value,
                STATE_MESSAGES[JavdbPageState.REGION_BLOCKED],
            )
            return
        if not isinstance(result, dict):
            return

        if result.get("region_blocked"):
            self._emit_page_state(
                JavdbPageState.REGION_BLOCKED.value,
                STATE_MESSAGES[JavdbPageState.REGION_BLOCKED],
            )
        elif result.get("human_challenge"):
            self._emit_page_state(
                JavdbPageState.HUMAN_CHALLENGE_REQUIRED.value,
                STATE_MESSAGES[JavdbPageState.HUMAN_CHALLENGE_REQUIRED],
            )
        elif result.get("age_gate"):
            self._emit_page_state(
                JavdbPageState.AGE_GATE_REQUIRED.value,
                STATE_MESSAGES[JavdbPageState.AGE_GATE_REQUIRED],
            )
        elif result.get("login_form") and not result.get("authenticated"):
            self._emit_page_state(
                JavdbPageState.UNAUTHENTICATED.value,
                STATE_MESSAGES[JavdbPageState.UNAUTHENTICATED],
            )

        authenticated = bool(result.get("authenticated"))
        raw_hint = str(result.get("account_hint") or "").strip()
        if authenticated:
            if raw_hint:
                self._session_store.set_account_hint(raw_hint)
            self._emit_auth_if_changed(True, self._session_store.account_hint)
        elif result.get("login_form"):
            self._session_store.set_account_hint("")
            self._emit_auth_if_changed(False, "")

        media_items = result.get("media")
        if isinstance(media_items, list):
            for entry in media_items[:16]:
                if not isinstance(entry, dict):
                    continue
                raw_url = entry.get("url")
                if isinstance(raw_url, str) and raw_url:
                    self._handle_observed_media(
                        raw_url,
                        force_preview=bool(entry.get("preview")),
                    )


__all__ = [
    "JavdbWebBridge",
    "redact_portal_text",
    "redact_portal_url",
    "webengine_available",
]
