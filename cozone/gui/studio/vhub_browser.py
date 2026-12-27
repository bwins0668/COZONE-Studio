"""Lightweight verification gate, shared ad-blocking profile, and cookie jar for 聚合视频 (vhub).

One persistent ``vhub`` QtWebEngine profile under ``<app_dir>/vhub_web`` is shared
between background catalog/stream helpers and the on-demand :class:`VhubGateDialog`
so Cloudflare clearance and age-gate cookies carry over cleanly.

CRITICAL: This module MUST NEVER import ``PySide6.QtWebEngineCore`` or
``PySide6.QtWebEngineWidgets`` at module top level so Lite builds and headless
unit tests stay 100% import-clean.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit
import warnings
import weakref

from PySide6.QtCore import QDateTime, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtNetwork import QNetworkProxy, QNetworkProxyFactory, QNetworkProxyQuery
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from ...core.media_discovery import redact_url as _core_redact_url
from ...core.settings import app_dir
from ...core.vhub_missav import COVER_UA
from ...core.vhub_models import get_vhub_proxy_url
from .qt_utils import wcag_contrast, wcag_ensure_contrast, wcag_rel_luminance
from .section_kit import ElidedLabel
from .theme import (
    ensure_wcag_contrast as _theme_ensure_wcag_contrast,
    relative_luminance as _theme_relative_luminance,
    studio_theme,
    wcag_contrast_ratio as _theme_wcag_contrast_ratio,
)
from .widgets import EmptyState, _bind_theme_changed, apply_studio_chrome

try:
    from .section_kit import (
        is_qt_valid as _kit_is_qt_valid,
        safe_disconnect as _kit_safe_disconnect,
    )
except ImportError:  # fallback before canonical section_kit lifecycle helpers are present
    _kit_is_qt_valid = None  # type: ignore[assignment]
    _kit_safe_disconnect = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover - typing only
    from PySide6.QtWebEngineCore import QWebEngineProfile

logger = logging.getLogger(__name__)

PROFILE_NAME = "vhub"
_VARIANT_MARKER = "cozone_variant.txt"
_MAX_URL_LENGTH = 8192
_URL_IN_LOG_RE = re.compile(r"""(?:https?|socks5h?)://[^\s<>"']+""", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"""(?i)\b(token|sig|signature|auth|authorization|bearer|key|secret|password|passwd|pwd|cookie|session|sid|cf_clearance|__cf_bm|access_token|auth_key|api_key|apikey|jwt|hmac|ticket|hdnts)\b(\s*[=:]\s*(?:Bearer\s+)?)([^\s&;,"'()\[\]{}]+)"""
)


def redact_sensitive_url(url: str) -> str:
    """Redact credentials, signed paths, query tokens, and fragments from a URL before logging."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low.startswith(("http://", "https://")):
        return _core_redact_url(raw)
    if low.startswith(("socks5://", "socks5h://")):
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").strip()
            if not host:
                return "[redacted]"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = parsed.port
            authority = f"{host}:{port}" if port is not None else host
            return f"{parsed.scheme.lower()}://{authority}/[redacted]"
        except ValueError:
            return "[redacted]"
    if low.startswith("file:") or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()):
        return "[local-path]"
    return "[redacted]"


def redact_log_text(text: str) -> str:
    """Redact embedded URLs and sensitive auth/token/cookie key-values from log text."""
    raw = str(text or "")
    if not raw:
        return ""
    step1 = _URL_IN_LOG_RE.sub(lambda m: redact_sensitive_url(m.group(0)), raw)
    return _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", step1)


def _relative_luminance(color: QColor) -> float:
    return wcag_rel_luminance(color, theme_fn=_theme_relative_luminance)


def _contrast_ratio(fg: QColor, bg: QColor) -> float:
    return wcag_contrast(fg, bg, theme_fn=_theme_wcag_contrast_ratio)


def _ensure_wcag_contrast(fg: QColor, bg: QColor, min_ratio: float = 4.5) -> QColor:
    """Return ``fg`` nudged minimally toward dark/light ink if needed to satisfy ``min_ratio``."""
    out = QColor(fg)
    res = wcag_ensure_contrast(
        out,
        bg,
        min_ratio=min_ratio,
        preserve_alpha=True,
        want_qcolor=True,
        theme_fn=_theme_ensure_wcag_contrast,
        ratio_fn=_contrast_ratio,
    )
    return res if isinstance(res, QColor) else QColor(str(res))

AD_AND_POPUP_DOMAIN_BLOCKLIST: tuple[str, ...] = (
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "adservice.google.com",
    "exoclick.com",
    "exosrv.com",
    "realsrv.com",
    "magsrv.com",
    "pemsrv.com",
    "mndsrv.com",
    "juicyads.com",
    "trafficjunky.net",
    "trafficjunky.com",
    "tsyndicate.com",
    "popads.net",
    "popcash.net",
    "adsterra.com",
    "adsterratech.com",
    "effectivegatecpm.com",
    "highperformanceformat.com",
    "topcreativeformat.com",
    "profitableratecpm.com",
    "myavlive.com",
    "stripchat.com",
    "chaturbate.com",
    "bongacams.com",
    "livejasmin.com",
    "cam4.com",
    "gajukogyxywahu.com",
    "clickadu.com",
    "clickadilla.com",
    "propellerads.com",
    "hilltopads.com",
    "hilltopads.net",
    "adskeeper.com",
    "mgid.com",
    "taboola.com",
    "outbrain.com",
    "adnxs.com",
    "pubmatic.com",
    "rubiconproject.com",
    "openx.net",
    "criteo.com",
    "mc.yandex.ru",
    "histats.com",
    "statcounter.com",
    "hotjar.com",
    "clarity.ms",
    "connect.facebook.net",
    "adspyglass.com",
    "a-ads.com",
    "ero-advertising.com",
    "plugrush.com",
    "trafficstars.com",
    "traffichaus.com",
    "twinrdsyn.com",
    "wpadmngr.com",
    "acscdn.com",
    "onclkds.com",
    "monetag.com",
    "bet365.com",
    "1xbet.com",
    "dtscout.com",
    "bidgear.com",
    "adtng.com",
    "trwl1.com",
)

_AD_HOST_TOKENS: tuple[str, ...] = (
    "adsterra",
    "stripchat",
    "chaturbate",
    "clickadu",
    "propellerads",
    "hilltopads",
    "exoclick",
    "juicyads",
    "trafficjunky",
    "tsyndicate",
    "popads",
    "popcash",
    "myavlive",
    "bongacams",
    "livejasmin",
    "adspyglass",
    "doubleclick",
    "googletagmanager",
    "google-analytics",
)

_FORBIDDEN_HOST_SUFFIXES: tuple[str, ...] = (
    "instagram.com",
    "cdninstagram.com",
    "instagr.am",
    "onion",
)

_FORBIDDEN_HOST_TOKENS: tuple[str, ...] = (
    "lclf",
    "cg51",
    "cgw",
    "hjsq",
    "qysq",
    "51cg",
    "haijiao",
)

_IGNORED_MEDIA_EXTENSIONS: tuple[str, ...] = (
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

_CHALLENGE_TITLE_MARKERS: tuple[str, ...] = (
    "请稍候",
    "請稍候",
    "just a moment",
    "attention required",
    "checking your browser",
    "verify you are human",
    "one more step",
    "security check",
    "ddos-guard",
)

_CHALLENGE_BODY_MARKERS: tuple[str, ...] = (
    "verify you are human",
    "checking if the site connection is secure",
    "checking your browser",
    "enable javascript and cookies to continue",
    "challenges.cloudflare.com",
    "cf-turnstile",
)

_AGE_GATE_MARKERS: tuple[str, ...] = (
    "over 18",
    "i am 18 or older",
    "i am over 18",
    "enter if you are 18",
    "are you 18",
    "age verification",
    "confirm your age",
    "adult content",
    "年满 18",
    "年滿 18",
    "年满18",
    "年滿18",
    "已满18岁",
    "已滿18歲",
    "未满18岁",
    "未滿18歲",
    "满18周岁",
    "滿18週歲",
    "满18岁",
    "滿18歲",
    "18岁以上",
    "18歲以上",
)

_GATE_PROBE_JS = r"""(() => {
    try {
        const body = document.body;
        const text = (body && body.innerText ? body.innerText : '').slice(0, 4096);
        const hasTurnstile = Boolean(
            document.querySelector(
                '.cf-turnstile, #challenge-running, #cf-challenge-running, iframe[src*="challenges.cloudflare.com"]'
            )
        );
        const linkCount = document.querySelectorAll('a[href]').length;
        return JSON.stringify({
            title: String(document.title || ''),
            text: text,
            url: String(location.href || ''),
            readyState: String(document.readyState || ''),
            hasTurnstile: hasTurnstile,
            linkCount: linkCount,
        });
    } catch (_err) {
        return '';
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


def _safe_disconnect(signal: Any, slot: Any = None) -> None:
    if _kit_safe_disconnect is not None:
        _kit_safe_disconnect(signal, slot)
        return
    if signal is None:
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            if slot is None:
                signal.disconnect()
            else:
                signal.disconnect(slot)
    except (RuntimeError, TypeError):
        pass


def _extract_host(url: str) -> str:
    raw = str(url or "").strip()
    if not raw or len(raw) > _MAX_URL_LENGTH:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    return (parsed.hostname or "").strip().lower().rstrip(".")


def is_blocked_ad_url(url: str) -> bool:
    """Return True when ``url`` belongs to a known ad, tracker, cam, or popup domain."""
    host = _extract_host(url)
    if not host:
        return False
    for domain in AD_AND_POPUP_DOMAIN_BLOCKLIST:
        if host == domain or host.endswith("." + domain):
            return True
    return any(token in host for token in _AD_HOST_TOKENS)


def is_forbidden_vhub_url(url: str) -> bool:
    """Return True when ``url`` targets a forbidden host (Instagram, Tor .onion, banned tokens)."""
    host = _extract_host(url)
    if not host:
        return False
    for suffix in _FORBIDDEN_HOST_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return True
    return any(token in host for token in _FORBIDDEN_HOST_TOKENS)


def should_block_vhub_request(url: str) -> bool:
    """Return True if a WebEngine request must be blocked by policy or ad guard."""
    return is_blocked_ad_url(url) or is_forbidden_vhub_url(url)


def is_observable_media_url(url: str) -> bool:
    """Return True for genuine, unblocked HTTP(S) .m3u8 or .mp4 media URLs."""
    raw = str(url or "").strip()
    if not raw or len(raw) > _MAX_URL_LENGTH:
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    if should_block_vhub_request(raw):
        return False
    path = (parsed.path or "").lower()
    query = (parsed.query or "").lower()
    if path.endswith(_IGNORED_MEDIA_EXTENSIONS):
        return False
    if path.endswith((".m3u8", ".mp4")):
        return True
    return ".m3u8" in path or ".mp4" in path or ".m3u8" in query


def is_challenge_interstitial(title: str, body_text: str = "") -> bool:
    """Return True while the page still shows a Cloudflare or anti-bot interstitial."""
    clean_title = str(title or "").strip().lower()
    clean_body = str(body_text or "").strip().lower()
    if not clean_title and not clean_body:
        return True
    if any(marker in clean_title for marker in _CHALLENGE_TITLE_MARKERS):
        return True
    if any(marker in clean_body for marker in _CHALLENGE_BODY_MARKERS):
        return True
    return False


def is_age_gate_page(title: str, body_text: str = "") -> bool:
    """Return True when a short gate page is asking for 18+ age confirmation."""
    clean_body = str(body_text or "").strip()
    if not clean_body:
        return True
    if len(clean_body) >= 1200:
        return False
    combined = f"{str(title or '').lower()}\n{clean_body.lower()}"
    return any(marker in combined for marker in _AGE_GATE_MARKERS)


def webengine_available() -> bool:
    """Dynamic availability check (uncached); never imports WebEngine on Lite."""
    if _is_frozen_lite():
        return False
    for mod_name in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"):
        if mod_name in sys.modules and sys.modules[mod_name] is None:
            return False
    try:  # dynamic import: Lite builds must not fail at import time
        import PySide6.QtWebEngineCore  # noqa: F401
        import PySide6.QtWebEngineWidgets  # noqa: F401
    except (ImportError, OSError, RuntimeError) as exc:
        logger.debug("qtwebengine unavailable: %s", redact_log_text(f"{type(exc).__name__}: {exc}"))
        return False
    return True


_LOOPBACK_HOST_NAMES = frozenset({"", "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_SCOPED_PROXY_LOCK = threading.Lock()
_SCOPED_PROXY_FACTORY: "_LoopbackBypassProxyFactory | None" = None
# Scoped-only legacy aliases; never installed on Qt's global network stack.
_APP_PROXY_FACTORY_LOCK = _SCOPED_PROXY_LOCK
_APP_PROXY_FACTORY: "_LoopbackBypassProxyFactory | None" = None
_GATE_PAGES_LOCK = threading.Lock()
_LIVE_GATE_PAGES: dict[int, tuple[Any, Any, Any]] = {}


def _is_loopback_or_unspecified_host(host: str) -> bool:
    raw = str(host or "").strip().strip("[]").lower().rstrip(".")
    if raw in _LOOPBACK_HOST_NAMES or raw.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_unspecified)


class _LoopbackBypassProxyFactory(QNetworkProxyFactory):
    """Scoped proxy factory that never routes loopback/localhost media through an external proxy."""

    def __init__(self, proxy: QNetworkProxy) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._proxy = QNetworkProxy(proxy)

    def set_proxy(self, proxy: QNetworkProxy) -> None:
        with self._lock:
            self._proxy = QNetworkProxy(proxy)

    def proxy_copy(self) -> QNetworkProxy:
        with self._lock:
            return QNetworkProxy(self._proxy)

    def queryProxy(self, query: QNetworkProxyQuery | None = None) -> list[QNetworkProxy]:  # noqa: N802
        host = ""
        if query is not None:
            try:
                host = str(query.peerHostName() or "").strip()
                if not host:
                    host = str(query.url().host() or "").strip()
            except (RuntimeError, TypeError, AttributeError):
                host = ""
        if _is_loopback_or_unspecified_host(host):
            return [QNetworkProxy(QNetworkProxy.NoProxy)]
        with self._lock:
            return [QNetworkProxy(self._proxy)]


def build_vhub_network_proxy(proxy_url: str | None = None) -> QNetworkProxy | None:
    """Parse a configured vhub proxy URL into a scoped ``QNetworkProxy`` (None if empty/invalid)."""
    raw = str(proxy_url if proxy_url is not None else get_vhub_proxy_url() or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip()
        port = parsed.port
    except ValueError:
        return None
    if not host or port is None or not (1 <= port <= 65535):
        return None
    if scheme in ("http", "https"):
        ptype = QNetworkProxy.ProxyType.HttpProxy
    elif scheme in ("socks5", "socks5h"):
        ptype = QNetworkProxy.ProxyType.Socks5Proxy
    else:
        return None
    qproxy = QNetworkProxy(ptype, host, int(port))
    if parsed.username:
        qproxy.setUser(str(parsed.username))
    if parsed.password:
        qproxy.setPassword(str(parsed.password))
    return qproxy


def make_vhub_proxy_factory(proxy_url: str | None = None) -> _LoopbackBypassProxyFactory | None:
    """Construct a fresh scoped loopback-bypass proxy factory without mutating process-wide Qt state."""
    qproxy = build_vhub_network_proxy(proxy_url)
    if qproxy is None:
        return None
    return _LoopbackBypassProxyFactory(qproxy)


def _attach_scoped_proxy(target: Any, qproxy: QNetworkProxy | None) -> bool:
    """Attach or clear a scoped proxy factory on ``target`` (QNetworkAccessManager or profile) only."""
    if target is None:
        return False
    old_factory = getattr(target, "_vhub_proxy_factory", None)
    new_factory = _LoopbackBypassProxyFactory(qproxy) if qproxy is not None else None
    set_pf = getattr(target, "setProxyFactory", None)
    if callable(set_pf):
        set_pf(new_factory)
    try:
        target._vhub_proxy_factory = new_factory
    except (AttributeError, RuntimeError, TypeError):
        pass
    del old_factory
    return new_factory is not None


def apply_scoped_vhub_proxy(target: Any, proxy_url: str | None = None) -> bool:
    """Configure scoped proxy routing on a single ``QNetworkAccessManager`` or ``QWebEngineProfile``.

    Never modifies process-wide Qt proxy factories or global proxy configuration.
    """
    if target is None:
        return False
    raw = str(proxy_url if proxy_url is not None else get_vhub_proxy_url() or "").strip()
    if not raw:
        _attach_scoped_proxy(target, None)
        return False
    qproxy = build_vhub_network_proxy(raw)
    if qproxy is None:
        return False
    return _attach_scoped_proxy(target, qproxy)


def resolve_vhub_proxy_for_url(
    url: str,
    *,
    profile: Any = None,
    proxy_url: str | None = None,
) -> QNetworkProxy:
    """Resolve the scoped vhub proxy for ``url`` (always NoProxy for loopback/localhost)."""
    query = QNetworkProxyQuery(QUrl(str(url or "").strip()))
    factory: _LoopbackBypassProxyFactory | None = None
    if proxy_url is not None:
        factory = make_vhub_proxy_factory(proxy_url)
    else:
        prof_factory = getattr(profile, "_vhub_proxy_factory", None) if profile is not None else None
        if isinstance(prof_factory, _LoopbackBypassProxyFactory) and _is_valid_qobject(prof_factory):
            factory = prof_factory
        else:
            with _SCOPED_PROXY_LOCK:
                if _SCOPED_PROXY_FACTORY is not None and _is_valid_qobject(_SCOPED_PROXY_FACTORY):
                    factory = _SCOPED_PROXY_FACTORY
    if factory is None:
        return QNetworkProxy(QNetworkProxy.NoProxy)
    resolved = factory.queryProxy(query)
    return resolved[0] if resolved else QNetworkProxy(QNetworkProxy.NoProxy)


def _reset_vhub_network_proxy(*, target: Any = None) -> None:
    """Clear vhub's scoped proxy state (and optional target) without mutating global Qt proxy state."""
    global _SCOPED_PROXY_FACTORY, _APP_PROXY_FACTORY
    with _SCOPED_PROXY_LOCK:
        _SCOPED_PROXY_FACTORY = None
        _APP_PROXY_FACTORY = None
    if target is not None:
        _attach_scoped_proxy(target, None)


def _apply_vhub_network_proxy(proxy_url: str | None = None, *, target: Any = None) -> bool:
    """Update vhub's scoped loopback-bypass proxy state without mutating global Qt network factories."""
    global _SCOPED_PROXY_FACTORY, _APP_PROXY_FACTORY
    raw = str(proxy_url if proxy_url is not None else get_vhub_proxy_url() or "").strip()
    if not raw:
        _reset_vhub_network_proxy(target=target)
        return False
    qproxy = build_vhub_network_proxy(raw)
    if qproxy is None:
        return False
    with _SCOPED_PROXY_LOCK:
        if _SCOPED_PROXY_FACTORY is None or not _is_valid_qobject(_SCOPED_PROXY_FACTORY):
            factory = _LoopbackBypassProxyFactory(qproxy)
            _SCOPED_PROXY_FACTORY = factory
        else:
            _SCOPED_PROXY_FACTORY.set_proxy(qproxy)
        _APP_PROXY_FACTORY = _SCOPED_PROXY_FACTORY
    if target is not None:
        _attach_scoped_proxy(target, qproxy)
    return True


def make_vhub_profile(parent: QObject | None = None) -> "QWebEngineProfile | None":
    """Return the shared persistent vhub profile (None on Lite builds).

    Cookies (Cloudflare clearance, age-gate confirmations) persist under
    ``<app_dir>/vhub_web`` with an honest desktop User-Agent. Proxy handling is
    strictly scoped/profile-local and never mutates process-wide Qt proxy state.
    """
    if not webengine_available():
        return None
    from PySide6.QtWebEngineCore import QWebEngineProfile

    profile = QWebEngineProfile(PROFILE_NAME, parent)
    try:
        profile.setHttpUserAgent(COVER_UA)
        storage = app_dir() / "vhub_web"
        storage.mkdir(parents=True, exist_ok=True)
        profile.setPersistentStoragePath(str(storage))
        profile.setCachePath(str(storage / "cache"))
        if (
            not os.environ.get("PYTEST_CURRENT_TEST")
            and not os.environ.get("VHUB_SMOKE_APP_DIR")
            and "--proxy-server=" not in os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
        ):
            try:
                _apply_vhub_network_proxy(target=profile)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "vhub profile scoped proxy setup skipped: %s",
                    redact_log_text(f"{type(exc).__name__}: {exc}"),
                )
    except BaseException:
        try:
            profile.deleteLater()
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub profile cleanup failed: %s", redact_log_text(str(exc)))
        raise
    return profile


def _is_valid_qobject(obj: Any) -> bool:
    if obj is None:
        return False
    if _kit_is_qt_valid is not None:
        return bool(_kit_is_qt_valid(obj))
    try:
        from shiboken6 import isValid

        return bool(isValid(obj))
    except ImportError:
        return True
    except (RuntimeError, TypeError, AttributeError) as exc:
        logger.debug("shiboken6 validity check failed: %s", redact_log_text(str(exc)))
        return True


def _make_ref(obj: Any) -> Any:
    if obj is None:
        return None
    try:
        return weakref.ref(obj)
    except TypeError:
        return obj


def _deref(ref: Any) -> Any:
    if ref is None:
        return None
    if isinstance(ref, weakref.ReferenceType):
        return ref()
    return ref


def _sync_delete_qobject(obj: Any) -> None:
    if obj is None or not _is_valid_qobject(obj):
        return
    try:
        import shiboken6

        if isinstance(obj, QObject) and shiboken6.isValid(obj):
            shiboken6.delete(obj)
            return
    except ImportError:
        pass
    except (RuntimeError, TypeError, AttributeError) as exc:
        logger.debug("shiboken6 sync delete failed: %s", redact_log_text(str(exc)))
    delete_later = getattr(obj, "deleteLater", None)
    if callable(delete_later):
        try:
            delete_later()
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("qobject deleteLater fallback failed: %s", redact_log_text(str(exc)))


def _register_gate_page(page: Any, view: Any = None, profile: Any = None) -> None:
    if page is None:
        return
    pid = id(page)
    with _GATE_PAGES_LOCK:
        _LIVE_GATE_PAGES[pid] = (_make_ref(page), _make_ref(view), _make_ref(profile))
    destroyed = getattr(page, "destroyed", None)
    if destroyed is not None and hasattr(destroyed, "connect"):
        try:
            destroyed.connect(lambda *_a, _pid=pid: _unregister_gate_page_id(_pid))
        except (RuntimeError, TypeError, AttributeError):
            pass


def _unregister_gate_page_id(pid: int) -> None:
    with _GATE_PAGES_LOCK:
        _LIVE_GATE_PAGES.pop(pid, None)


def _teardown_gate_page_sync(
    page: Any,
    view: Any = None,
    profile: Any = None,
    *,
    detach_profile_guard: bool = False,
    guard: Any = None,
) -> bool:
    """Synchronously detach interceptors, stop loading, and delete a gate QWebEnginePage (+view)."""
    if page is not None:
        _unregister_gate_page_id(id(page))
    destroyed_any = False

    if view is not None and _is_valid_qobject(view):
        _safe_disconnect(getattr(view, "urlChanged", None))
        _safe_disconnect(getattr(view, "loadFinished", None))
        try:
            if hasattr(view, "stop"):
                view.stop()
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub gate view stop failed: %s", redact_log_text(str(exc)))
        try:
            view.hide()
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub gate view hide failed: %s", redact_log_text(str(exc)))

    if page is not None and _is_valid_qobject(page):
        _safe_disconnect(getattr(page, "permissionRequested", None))
        _safe_disconnect(getattr(page, "loadFinished", None))
        _safe_disconnect(getattr(page, "loadStarted", None))
        _safe_disconnect(getattr(page, "urlChanged", None))
        _safe_disconnect(getattr(page, "titleChanged", None))
        try:
            if hasattr(page, "setUrlRequestInterceptor"):
                page.setUrlRequestInterceptor(None)
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub gate page clear interceptor failed: %s", redact_log_text(str(exc)))
        try:
            web_action = getattr(page, "WebAction", None)
            stop_action = getattr(web_action, "Stop", None) if web_action is not None else None
            if stop_action is not None and hasattr(page, "triggerAction"):
                page.triggerAction(stop_action)
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub gate page stop action failed: %s", redact_log_text(str(exc)))
        try:
            if hasattr(page, "setUrl"):
                page.setUrl(QUrl("about:blank"))
        except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
            logger.debug("vhub gate page reset about:blank failed: %s", redact_log_text(str(exc)))
        _sync_delete_qobject(page)
        destroyed_any = True

    if view is not None and _is_valid_qobject(view):
        _sync_delete_qobject(view)

    if detach_profile_guard and profile is not None and _is_valid_qobject(profile):
        eff_guard = guard if guard is not None else getattr(profile, "_vhub_request_guard", None)
        if eff_guard is not None and _is_valid_qobject(eff_guard) and hasattr(eff_guard, "deactivate"):
            try:
                eff_guard.deactivate()
            except (RuntimeError, TypeError, AttributeError) as exc:
                logger.debug("vhub gate guard deactivate failed: %s", redact_log_text(str(exc)))
        try:
            if hasattr(profile, "setUrlRequestInterceptor"):
                profile.setUrlRequestInterceptor(None)
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub gate profile clear interceptor failed: %s", redact_log_text(str(exc)))
        if eff_guard is not None and _is_valid_qobject(eff_guard):
            _sync_delete_qobject(eff_guard)

    return destroyed_any


def cleanup_vhub_webengine_pages() -> int:
    """Synchronously destroy all tracked vhub gate & hidden QWebEnginePage instances before profile teardown."""
    with _GATE_PAGES_LOCK:
        entries = list(_LIVE_GATE_PAGES.values())
        _LIVE_GATE_PAGES.clear()
    cleaned = 0
    for page_ref, view_ref, profile_ref in entries:
        page = _deref(page_ref)
        view = _deref(view_ref)
        profile = _deref(profile_ref)
        if _teardown_gate_page_sync(page, view, profile, detach_profile_guard=True):
            cleaned += 1
    vr_mod = sys.modules.get("cozone.core.vhub_resolver")
    shutdown_hidden = getattr(vr_mod, "shutdown_all_hidden_pages", None) if vr_mod is not None else None
    if callable(shutdown_hidden):
        try:
            extra = shutdown_hidden()
            if isinstance(extra, int):
                cleaned += extra
        except Exception as exc:  # noqa: BLE001
            logger.debug("cleanup_vhub_webengine_pages hidden teardown skipped: %s", redact_log_text(str(exc)))
    return cleaned


def install_vhub_request_guard(
    profile: "QWebEngineProfile | None",
    owner: QObject | None = None,
) -> Any:
    """Install a request interceptor on ``profile`` blocking ad/forbidden hosts and observing media URLs.

    The returned interceptor emits ``media_observed(str)`` for genuine ``.m3u8`` /
    ``.mp4`` URLs and blocks every URL matching :func:`is_blocked_ad_url` or
    :func:`is_forbidden_vhub_url`.
    """
    if profile is None or not webengine_available():
        return None

    existing = getattr(profile, "_vhub_request_guard", None)
    if existing is not None and _is_valid_qobject(existing):
        return existing

    from PySide6.QtCore import Signal as _Signal
    from PySide6.QtWebEngineCore import QWebEngineUrlRequestInterceptor

    class _VhubRequestGuard(QWebEngineUrlRequestInterceptor):
        media_observed = _Signal(str)

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._lock = threading.Lock()
            self._active = True
            self._gen = 0

        @property
        def generation(self) -> int:
            with self._lock:
                return self._gen

        def advance_generation(self) -> int:
            with self._lock:
                self._gen += 1
                return self._gen

        def deactivate(self) -> None:
            with self._lock:
                self._active = False
                self._gen += 1

        def interceptRequest(self, info) -> None:  # noqa: N802 - Qt override
            with self._lock:
                if not self._active:
                    return
                gen = self._gen
            try:
                url = info.requestUrl().toString()
            except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
                logger.debug("vhub guard request url failed: %s", redact_log_text(str(exc)))
                return
            if should_block_vhub_request(url):
                try:
                    info.block(True)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    logger.debug("vhub guard block failed: %s", redact_log_text(str(exc)))
                return
            if is_observable_media_url(url):
                with self._lock:
                    if not self._active or gen != self._gen:
                        return
                try:
                    self.media_observed.emit(url)
                except (RuntimeError, TypeError) as exc:
                    logger.debug("vhub guard media emit failed: %s", redact_log_text(str(exc)))

    guard_parent = profile if isinstance(profile, QObject) else owner
    guard = _VhubRequestGuard(guard_parent)
    try:
        profile.setUrlRequestInterceptor(guard)
    except BaseException:
        try:
            guard.deactivate()
            guard.deleteLater()
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub guard cleanup failed: %s", redact_log_text(str(exc)))
        raise
    try:
        profile._vhub_request_guard = guard
    except (AttributeError, RuntimeError, TypeError) as exc:
        logger.debug("vhub guard cache attr skipped: %s", redact_log_text(str(exc)))
    return guard


#: Backwards-compatible alias kept for callers referencing the v0.94 helper name.
install_m3u8_sniffer = install_vhub_request_guard


def _decode_cookie_bytes(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return bytes(raw).decode("utf-8", errors="ignore")
    except (TypeError, ValueError, RuntimeError) as exc:
        logger.debug("decode cookie bytes fallback: %s", redact_log_text(str(exc)))
        return str(raw)


def _cookie_expired(cookie: Any) -> bool:
    is_session = getattr(cookie, "isSessionCookie", None)
    if callable(is_session):
        try:
            if is_session():
                return False
        except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
            logger.debug("cookie session check failed: %s", redact_log_text(str(exc)))
            return False
    exp_getter = getattr(cookie, "expirationDate", None)
    if callable(exp_getter):
        try:
            exp = exp_getter()
            if exp is not None and exp.isValid():
                return bool(exp <= QDateTime.currentDateTimeUtc())
        except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
            logger.debug("cookie expiry check failed: %s", redact_log_text(str(exc)))
            return False
    return False


class VhubCookieJar(QObject):
    """Thread-safe in-memory mirror of a QtWebEngine profile's cookie store."""

    def __init__(
        self,
        profile: "QWebEngineProfile | None" = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._lock = threading.RLock()
        # (domain_norm, path, name) -> (value, secure)
        self._cookies: dict[tuple[str, str, str], tuple[str, bool]] = {}
        self._cookie_store: Any = None
        if profile is not None:
            self.attach_profile(profile)

    def attach_profile(self, profile: "QWebEngineProfile | None") -> None:
        """Subscribe to ``profile.cookieStore()`` updates and trigger initial cookie sync."""
        self.shutdown()
        if profile is None:
            return
        try:
            store = profile.cookieStore()
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub cookie store lookup failed: %s", redact_log_text(str(exc)))
            return
        if store is None:
            return
        self._cookie_store = store
        try:
            store.cookieAdded.connect(self._on_cookie_added)
            store.cookieRemoved.connect(self._on_cookie_removed)
            load_all = getattr(store, "loadAllCookies", None)
            if callable(load_all):
                load_all()
        except (RuntimeError, TypeError, AttributeError, ValueError, OSError) as exc:
            logger.debug("vhub cookie jar attach skipped: %s", redact_log_text(str(exc)))

    def set_cookie(
        self,
        domain: str,
        name: str,
        value: str,
        *,
        path: str = "/",
        secure: bool = False,
    ) -> None:
        """Store or overwrite one cookie entry (thread-safe; also used by offline tests)."""
        dom = str(domain or "").strip().lower().lstrip(".")
        cname = str(name or "").strip()
        cpath = str(path or "/").strip() or "/"
        if not dom or not cname:
            return
        with self._lock:
            self._cookies[(dom, cpath, cname)] = (str(value or ""), bool(secure))

    def remove_cookie(self, domain: str, name: str, *, path: str = "/") -> None:
        """Remove one cookie entry if present (thread-safe)."""
        dom = str(domain or "").strip().lower().lstrip(".")
        cname = str(name or "").strip()
        cpath = str(path or "/").strip() or "/"
        if not dom or not cname:
            return
        with self._lock:
            self._cookies.pop((dom, cpath, cname), None)

    def cookies_for_url(self, url: str) -> dict[str, str]:
        """Return matching ``{name: value}`` cookies for ``url`` (thread-safe)."""
        raw = str(url or "").strip()
        if not raw:
            return {}
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return {}
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not host:
            return {}
        req_path = parsed.path or "/"
        is_https = scheme == "https"

        matches: list[tuple[int, int, str, str]] = []
        with self._lock:
            for (dom, cpath, cname), (val, secure) in self._cookies.items():
                if secure and not is_https:
                    continue
                if host != dom and not host.endswith("." + dom):
                    continue
                if cpath != "/" and req_path != cpath:
                    prefix = cpath if cpath.endswith("/") else cpath + "/"
                    if not req_path.startswith(prefix):
                        continue
                matches.append((len(dom), len(cpath), cname, val))

        matches.sort(key=lambda entry: (entry[0], entry[1]))
        out: dict[str, str] = {}
        for _dom_len, _path_len, cname, val in matches:
            out[cname] = val
        return out

    def clear(self) -> None:
        with self._lock:
            self._cookies.clear()

    def shutdown(self) -> None:
        store = self._cookie_store
        self._cookie_store = None
        if store is not None:
            _safe_disconnect(getattr(store, "cookieAdded", None), self._on_cookie_added)
            _safe_disconnect(getattr(store, "cookieRemoved", None), self._on_cookie_removed)

    def _on_cookie_added(self, cookie: Any) -> None:
        if cookie is None:
            return
        try:
            domain = str(cookie.domain() or "").strip()
            name = _decode_cookie_bytes(cookie.name())
            path = str(cookie.path() or "/")
            if _cookie_expired(cookie):
                self.remove_cookie(domain, name, path=path)
                return
            value = _decode_cookie_bytes(cookie.value())
            secure = bool(cookie.isSecure()) if callable(getattr(cookie, "isSecure", None)) else False
            self.set_cookie(domain, name, value, path=path, secure=secure)
        except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
            logger.debug("vhub cookie added skipped: %s", redact_log_text(str(exc)))

    def _on_cookie_removed(self, cookie: Any) -> None:
        if cookie is None:
            return
        try:
            domain = str(cookie.domain() or "").strip()
            name = _decode_cookie_bytes(cookie.name())
            path = str(cookie.path() or "/")
            self.remove_cookie(domain, name, path=path)
        except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
            logger.debug("vhub cookie removed skipped: %s", redact_log_text(str(exc)))


class VhubGateDialog(QDialog):
    """On-demand 「站点验证」 dialog for Cloudflare human challenges and age gates.

    Never opened during normal browsing or playback. Blocks popups, mutes audio,
    attaches the shared ad-blocking request guard, and degrades cleanly on Lite.
    """

    verified = Signal(str)
    cancelled = Signal()

    POLL_MS = 900

    def __init__(
        self,
        url: str | QWidget | None = "",
        *,
        kind: str = "cloudflare",
        profile: "QWebEngineProfile | None" = None,
        site_title: str = "",
        parent: QWidget | None = None,
    ) -> None:
        if isinstance(url, QWidget) and parent is None:
            parent = url
            initial_url = ""
        else:
            initial_url = str(url or "").strip()

        super().__init__(parent)
        self.setObjectName("vhubGateDialog")
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setMinimumSize(780, 540)
        self.resize(960, 660)

        self._profile = profile
        self._owns_profile = False
        self._guard: Any = None
        self._page: Any = None
        self._view: Any = None
        self._url = ""
        self._current_url = ""
        self._kind = str(kind or "cloudflare").strip().lower()
        self._site_title = str(site_title or "").strip()
        self._gen = 0
        self._clean_polls = 0
        self._outcome_emitted = False
        self._shut = False
        self._unbind_theme: Callable[[], None] | None = None
        self._cancel_hooks: list[Callable[[], None]] = []
        self._applied_theme: str = ""

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(self.POLL_MS)
        self._poll_timer.timeout.connect(self._poll_page_state)

        self._build_ui()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._sync_header_copy()
        apply_studio_chrome(self, animate=True)

        if initial_url:
            self.load(initial_url, kind=self._kind, site_title=self._site_title)

    # ------------------------------------------------------------------ ui
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)

        self.hint_label = ElidedLabel(self)
        self.hint_label.setObjectName("vhubGateHint")
        self.hint_label.setProperty("role", "muted")
        bar.addWidget(self.hint_label, 1)

        self.done_btn = QPushButton("已完成验证", self)
        self.done_btn.setObjectName("vhubGateDone")
        self.done_btn.setProperty("tier", "primary")
        self.done_btn.setCursor(Qt.PointingHandCursor)
        self.done_btn.setAutoDefault(False)
        self.done_btn.setToolTip("保存验证状态并返回")
        self.done_btn.setAccessibleName("已完成验证")
        self.done_btn.clicked.connect(self.confirm_verified)
        bar.addWidget(self.done_btn)

        self.reload_btn = QPushButton("刷新", self)
        self.reload_btn.setObjectName("vhubGateReload")
        self.reload_btn.setProperty("tier", "ghost")
        self.reload_btn.setCursor(Qt.PointingHandCursor)
        self.reload_btn.setAutoDefault(False)
        self.reload_btn.setToolTip("刷新验证页面")
        self.reload_btn.setAccessibleName("刷新")
        self.reload_btn.clicked.connect(self.reload)
        bar.addWidget(self.reload_btn)

        self.external_btn = QPushButton("系统浏览器", self)
        self.external_btn.setObjectName("vhubGateExternal")
        self.external_btn.setProperty("tier", "ghost")
        self.external_btn.setCursor(Qt.PointingHandCursor)
        self.external_btn.setAutoDefault(False)
        self.external_btn.setToolTip("在系统浏览器打开")
        self.external_btn.setAccessibleName("系统浏览器")
        self.external_btn.clicked.connect(self.open_external)
        bar.addWidget(self.external_btn)

        root.addLayout(bar)

        self._body = QWidget(self)
        self._body.setObjectName("vhubGateBody")
        self._body_lay = QVBoxLayout(self._body)
        self._body_lay.setContentsMargins(0, 0, 0, 0)
        self._body_lay.setSpacing(0)
        root.addWidget(self._body, 1)

        self._lite_placeholder: EmptyState | None = None
        if not webengine_available():
            self._build_lite_fallback()

    def _build_lite_fallback(self) -> None:
        if self._lite_placeholder is not None:
            return
        self.done_btn.setEnabled(False)
        self.reload_btn.setEnabled(False)
        card = EmptyState(
            "需要完整版组件",
            "动态站点验证需要完整版内置浏览器组件；当前精简版可切换静态源，或用系统浏览器查看。",
            icon_name="shield",
            action_text="系统浏览器打开",
            on_action=self.open_external,
            parent=self._body,
        )
        card.setObjectName("vhubGateLiteFallback")
        card.title_lbl.setTextFormat(Qt.PlainText)
        card.sub_lbl.setTextFormat(Qt.PlainText)
        if card.action_btn is not None:
            card.action_btn.setObjectName("vhubGateLiteExternal")
            card.action_btn.setToolTip("在系统浏览器打开")
            card.action_btn.setAccessibleName("系统浏览器打开")
        self._lite_placeholder = card
        self._body_lay.addWidget(card, 1)

    def apply_theme(self) -> None:
        if self._shut:
            return
        bg_c = studio_theme.color("bg")
        surface_c = studio_theme.color("surface")
        hover_c = studio_theme.color("hover")
        accent_c = studio_theme.color("accent")
        accent_hover_c = studio_theme.color("accent_hover")
        border = studio_theme.token("qss_border")
        text_c = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5)
        hint_c = _ensure_wcag_contrast(studio_theme.color("muted"), bg_c, 4.5)
        done_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_c, 4.5)
        done_hover_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_hover_c, 4.5)
        ghost_fg_c = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5)
        ghost_hover_fg_c = _ensure_wcag_contrast(studio_theme.color("text"), hover_c, 4.5)
        self._applied_theme = studio_theme.name
        self.setStyleSheet(
            f"QDialog#vhubGateDialog {{ background: {bg_c.name()}; color: {text_c.name()}; }}"
            f"QWidget#vhubGateBody {{ background: {surface_c.name()}; border: 1px solid {border}; border-radius: 10px; }}"
            f"QLabel#vhubGateHint {{ color: {hint_c.name()}; background: transparent; }}"
            f"QPushButton#vhubGateDone {{ background: {accent_c.name()}; color: {done_fg_c.name()}; "
            f"border: none; border-radius: 7px; padding: 5px 12px; }}"
            f"QPushButton#vhubGateDone:hover {{ background: {accent_hover_c.name()}; color: {done_hover_fg_c.name()}; }}"
            f"QPushButton#vhubGateReload, QPushButton#vhubGateExternal {{ background: transparent; "
            f"color: {ghost_fg_c.name()}; border: 1px solid {border}; border-radius: 7px; padding: 5px 10px; }}"
            f"QPushButton#vhubGateReload:hover, QPushButton#vhubGateExternal:hover {{ "
            f"background: {hover_c.name()}; color: {ghost_hover_fg_c.name()}; }}"
        )

    _apply_theme = apply_theme

    def _sync_header_copy(self) -> None:
        title = f"站点验证 · {self._site_title}" if self._site_title else "站点验证"
        self.setWindowTitle(title)
        if self._kind == "age_gate":
            self.hint_label.setText("请在下方完成年龄确认，完成后自动返回")
        else:
            self.hint_label.setText("请在下方完成站点验证，通过后自动返回")
        self.apply_theme()

    # ------------------------------------------------------------------ public api
    @property
    def url(self) -> str:
        return self._current_url or self._url

    @property
    def generation(self) -> int:
        return self._gen

    def register_cancel_hook(self, cb: Callable[[], None]) -> None:
        """Register a callback invoked immediately if verification is cancelled or dialog shuts down."""
        if not callable(cb):
            return
        if self._shut:
            try:
                cb()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub gate cancel hook skipped: %s", redact_log_text(str(exc)))
            return
        self._cancel_hooks.append(cb)

    def _run_cancel_hooks(self) -> None:
        hooks = list(self._cancel_hooks)
        self._cancel_hooks.clear()
        for cb in hooks:
            try:
                cb()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub gate cancel hook ignored error: %s", redact_log_text(str(exc)))

    def load(self, url: str, *, kind: str | None = None, site_title: str | None = None) -> bool:
        """Load ``url`` in the verification gate; returns False if rejected or shut down."""
        if self._shut:
            return False
        target = str(url or "").strip()
        if not target:
            return False
        try:
            parsed = urlsplit(target)
        except ValueError:
            return False
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        if should_block_vhub_request(target):
            return False

        self._poll_timer.stop()
        if self._view is not None:
            try:
                if hasattr(self._view, "stop"):
                    self._view.stop()
            except (RuntimeError, TypeError, AttributeError):
                pass

        if kind is not None:
            self._kind = str(kind or "cloudflare").strip().lower()
        if site_title is not None:
            self._site_title = str(site_title or "").strip()

        self._url = target
        self._current_url = target
        self._gen += 1
        self._clean_polls = 0
        self._outcome_emitted = False
        self._sync_header_copy()

        if not webengine_available():
            self._poll_timer.stop()
            self._build_lite_fallback()
            return True

        self.done_btn.setEnabled(True)
        self.reload_btn.setEnabled(True)
        self._ensure_view()
        if self._view is not None:
            self._view.load(QUrl(target))
            self._poll_timer.start()
        return True

    open_url = load

    def reload(self) -> None:
        if self._shut or self._view is None or not self._url:
            return
        self._gen += 1
        self._clean_polls = 0
        self._view.reload()
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def open_external(self) -> None:
        target = self.url
        if not target:
            return
        try:
            parsed = urlsplit(target)
        except ValueError:
            return
        if parsed.scheme.lower() in ("http", "https") and not should_block_vhub_request(target):
            QDesktopServices.openUrl(QUrl(target))

    def confirm_verified(self) -> None:
        """Complete verification (called automatically when gate clears or on button click)."""
        if self._shut or self._outcome_emitted:
            return
        self._outcome_emitted = True
        self._cancel_hooks.clear()
        final_url = self.url
        self._stop_active_page()
        self.verified.emit(final_url)
        self.accept()

    def reject(self) -> None:  # noqa: D401 - QDialog override
        self._stop_active_page()
        self._run_cancel_hooks()
        if not self._outcome_emitted and not self._shut:
            self._outcome_emitted = True
            self.cancelled.emit()
        super().reject()

    def hideEvent(self, event) -> None:  # noqa: N802
        try:
            self._poll_timer.stop()
        except (RuntimeError, TypeError) as exc:
            logger.debug("vhub gate timer stop on hide failed: %s", redact_log_text(str(exc)))
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_active_page()
        self._run_cancel_hooks()
        if not self._outcome_emitted and not self._shut:
            self._outcome_emitted = True
            self.cancelled.emit()
        super().closeEvent(event)

    def shutdown(self) -> None:
        """Idempotently stop timers/pages and synchronously release WebEngine pages before profile teardown."""
        if self._shut:
            return
        self._shut = True
        self._gen += 1
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        self._stop_active_page()
        self._run_cancel_hooks()
        _safe_disconnect(getattr(self._poll_timer, "timeout", None), self._poll_page_state)

        page = self._page
        view = self._view
        profile = self._profile
        guard = self._guard
        owns_profile = self._owns_profile
        self._page = None
        self._view = None
        self._guard = None
        if owns_profile:
            self._profile = None
            self._owns_profile = False

        if view is not None:
            _safe_disconnect(getattr(view, "urlChanged", None), self._on_url_changed)
            _safe_disconnect(getattr(view, "loadFinished", None), self._on_load_finished)

        _teardown_gate_page_sync(
            page,
            view,
            profile,
            detach_profile_guard=owns_profile,
            guard=guard,
        )

        if owns_profile and profile is not None and _is_valid_qobject(profile):
            _sync_delete_qobject(profile)

    # ------------------------------------------------------------------ internals
    def _stop_active_page(self) -> None:
        try:
            self._poll_timer.stop()
        except (RuntimeError, TypeError) as exc:
            logger.debug("vhub gate poll timer stop failed: %s", redact_log_text(str(exc)))
        self._gen += 1
        if self._guard is not None and hasattr(self._guard, "advance_generation"):
            try:
                self._guard.advance_generation()
            except (RuntimeError, TypeError, AttributeError):
                pass
        if self._view is not None:
            try:
                if hasattr(self._view, "stop"):
                    self._view.stop()
            except (RuntimeError, TypeError, AttributeError):
                pass
            try:
                self._view.load(QUrl("about:blank"))
            except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
                logger.debug("vhub gate reset view url failed: %s", redact_log_text(str(exc)))

    def _ensure_view(self) -> None:
        if self._view is not None or not webengine_available():
            return
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
        from PySide6.QtWebEngineWidgets import QWebEngineView

        class _GateWebPage(QWebEnginePage):
            def javaScriptConsoleMessage(self, _level, _msg, _line, _src) -> None:  # noqa: N802
                pass

            def createWindow(self, _window_type):  # noqa: N802
                return None

            def acceptNavigationRequest(self, url, _nav_type, is_main_frame):  # noqa: N802
                raw = url.toString()
                if raw == "about:blank":
                    return True
                scheme = url.scheme().lower()
                if is_main_frame and scheme not in ("http", "https"):
                    return False
                if scheme not in ("http", "https", "about", "blob", "data"):
                    return False
                return not should_block_vhub_request(raw)

        if self._profile is None:
            self._profile = make_vhub_profile(self)
            self._owns_profile = self._profile is not None

        if self._profile is not None:
            self._guard = install_vhub_request_guard(self._profile)

        view = QWebEngineView(self._body)
        page: Any = None
        try:
            view.setContextMenuPolicy(Qt.NoContextMenu)
            if self._profile is not None:
                page = _GateWebPage(self._profile, view)
            else:
                page = _GateWebPage(view)
            page.setAudioMuted(True)

            settings = page.settings()
            attr = QWebEngineSettings.WebAttribute
            settings.setUnknownUrlSchemePolicy(
                QWebEngineSettings.UnknownUrlSchemePolicy.DisallowUnknownUrlSchemes
            )
            settings.setAttribute(attr.JavascriptCanOpenWindows, False)
            settings.setAttribute(attr.LocalContentCanAccessFileUrls, False)
            settings.setAttribute(attr.LocalContentCanAccessRemoteUrls, False)
            settings.setAttribute(attr.AllowRunningInsecureContent, False)
            settings.setAttribute(attr.PlaybackRequiresUserGesture, True)

            if hasattr(page, "permissionRequested"):
                page.permissionRequested.connect(lambda req: req.reject())

            view.setPage(page)
            view.urlChanged.connect(self._on_url_changed)
            view.loadFinished.connect(self._on_load_finished)
        except BaseException:
            _teardown_gate_page_sync(page, view)
            raise

        self._page = page
        self._view = view
        _register_gate_page(page, view, self._profile)
        self._body_lay.addWidget(view, 1)
        if self._lite_placeholder is not None:
            self._lite_placeholder.hide()

    def _on_url_changed(self, qurl: QUrl) -> None:
        if self._shut or self._outcome_emitted:
            return
        raw = qurl.toString()
        if raw.startswith(("http://", "https://")) and not should_block_vhub_request(raw):
            self._current_url = raw

    def _on_load_finished(self, ok: bool) -> None:
        if ok and not self._shut and not self._outcome_emitted and self._poll_timer.isActive():
            self._poll_page_state()

    def _poll_page_state(self) -> None:
        if self._shut or self._outcome_emitted or self._page is None:
            self._poll_timer.stop()
            return
        gen = self._gen
        try:
            self._page.runJavaScript(
                _GATE_PROBE_JS,
                lambda payload, g=gen: self._handle_probe_result(payload, gen=g),
            )
        except (RuntimeError, TypeError, AttributeError) as exc:
            logger.debug("vhub gate probe js failed: %s", redact_log_text(str(exc)))

    def _handle_probe_result(self, payload: Any, *, gen: int | None = None) -> bool:
        """Process one DOM probe snapshot; returns True when verification cleared."""
        if self._shut or self._outcome_emitted:
            return False
        if gen is not None and gen != self._gen:
            return False
        if isinstance(payload, str):
            raw = payload.strip()
            if not raw:
                return False
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError) as exc:
                logger.debug("vhub gate probe json invalid: %s", redact_log_text(str(exc)))
                return False
        if not isinstance(payload, dict):
            return False

        title = str(payload.get("title") or "")
        text = str(payload.get("text") or "")
        ready_state = str(payload.get("readyState") or "").lower()
        has_turnstile = bool(payload.get("hasTurnstile"))
        link_count = int(payload.get("linkCount") or 0)
        page_url = str(payload.get("url") or "").strip()

        if page_url.startswith(("http://", "https://")) and not should_block_vhub_request(page_url):
            self._current_url = page_url

        if ready_state not in ("interactive", "complete") or has_turnstile:
            self._clean_polls = 0
            return False
        if is_challenge_interstitial(title, text):
            self._clean_polls = 0
            return False
        if self._kind == "age_gate" and is_age_gate_page(title, text):
            self._clean_polls = 0
            return False
        if len(text.strip()) < 80 and link_count < 6:
            self._clean_polls = 0
            return False

        self._clean_polls += 1
        if self._clean_polls >= 2:
            self.confirm_verified()
            return True
        return False


__all__ = [
    "AD_AND_POPUP_DOMAIN_BLOCKLIST",
    "PROFILE_NAME",
    "VhubCookieJar",
    "VhubGateDialog",
    "_LoopbackBypassProxyFactory",
    "apply_scoped_vhub_proxy",
    "build_vhub_network_proxy",
    "cleanup_vhub_webengine_pages",
    "install_m3u8_sniffer",
    "install_vhub_request_guard",
    "is_age_gate_page",
    "is_blocked_ad_url",
    "is_challenge_interstitial",
    "is_forbidden_vhub_url",
    "is_observable_media_url",
    "make_vhub_profile",
    "make_vhub_proxy_factory",
    "redact_log_text",
    "redact_sensitive_url",
    "resolve_vhub_proxy_for_url",
    "should_block_vhub_request",
    "webengine_available",
]
