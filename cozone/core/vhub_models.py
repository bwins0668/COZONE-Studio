"""Core data models, compliance/SSRF URL guard, and site adapter protocol for 聚合视频 (vhub).

Pure stdlib + ``cozone.core.live_catalog.validate_public_http_url`` only — zero
``PySide6`` or ``QtWebEngine`` imports so both Full and Lite builds remain
completely import-clean and headless-testable.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import html as _html
import ipaddress
import re
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from .live_catalog import PublicHTTPURLError, validate_public_http_url

DEFAULT_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

#: Host suffixes strictly forbidden by project compliance policy (Instagram & darknet).
FORBIDDEN_HOST_SUFFIXES: tuple[str, ...] = (
    "instagram.com",
    "cdninstagram.com",
    "instagr.am",
    ".onion",
)

#: Forbidden site tokens blocked across all vhub URLs (built-in or custom).
FORBIDDEN_SITE_TOKENS: tuple[str, ...] = (
    "lclf",
    "cg51",
    "cgw",
    "hjsq",
    "qysq",
    "51cg",
    "haijiao",
)

#: Mandatory content compliance regex (blocks non-consensual, voyeur, underage, illegal, darknet text).
_FORBIDDEN_TEXT_RE = re.compile(
    r"偷拍|针孔|厕拍|街拍偷|迷奸|强奸|未成年|幼女|萝莉|儿童|小学生|中学生|高中生|乱伦|兽交|人兽|暗网",
    re.IGNORECASE,
)

#: Non-video category labels excluded from video hub category bars/items.
_NON_VIDEO_CATEGORY_RE = re.compile(
    r"小说|美图|图片|资讯",
    re.IGNORECASE,
)

_MACCMS_ENDPOINT_RE = re.compile(
    r"(?:/provide/vod|/api\.php|/api/json\.php|/at/json|[?&]ac=(?:list|detail))",
    re.IGNORECASE,
)

#: Tight per-mirror (connect, read) timeout so dead mirrors fail over rapidly.
DEFAULT_HTTP_TIMEOUT: tuple[float, float] = (4.0, 7.0)

_DIRECT_MEDIA_EXTS: tuple[str, ...] = (
    ".m3u8",
    ".mp4",
    ".m4v",
    ".webm",
    ".mov",
    ".ts",
    ".flv",
)

_AV_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"FC2[-\s]?PPV[-\s]?\d{5,8}"
    r"|[A-Z]{2,6}-\d{2,5}"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_CF_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "請稍候",
    "请稍候",
    "attention required",
    "checking your browser",
    "verify you are human",
    "ddos-guard",
)

_CF_HTML_MARKERS: tuple[str, ...] = (
    "cf-browser-verification",
    "challenges.cloudflare.com",
    "cdn-cgi/challenge-platform",
    "_cf_chl_opt",
    "cf-turnstile",
    "verify you are human",
    "just a moment...",
    "attention required! | cloudflare",
)

_AGE_GATE_MARKERS: tuple[str, ...] = (
    "i am 18 or older",
    "i am over 18",
    "enter if you are 18",
    "are you 18 years",
    "age verification",
    "年满18岁",
    "年滿18歲",
    "已满18岁",
    "已滿18歲",
    "未满18岁",
    "未滿18歲",
    "满18周岁",
    "滿18週歲",
    "adult content warning",
)


def _host_matches_suffix(host: str, suffix: str) -> bool:
    suf = suffix.strip().lower()
    if not suf:
        return False
    if suf.startswith("."):
        bare = suf[1:]
        return host == bare or host.endswith(suf)
    return host == suf or host.endswith("." + suf)


def _is_loopback_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_loopback)


def validate_vhub_url(
    url: str,
    *,
    allow_loopback_for_tests: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate a vhub URL against compliance rules and SSRF public-address checks.

    Rejects:
      * non-HTTP(S) schemes, control characters, backslashes, or embedded credentials;
      * forbidden domains (Instagram, ``.onion``) and forbidden site tokens
        (``lclf``, ``cg51``, ``cgw``, ``hjsq``, ``qysq``, ``51cg``, ``haijiao``);
      * private, reserved, link-local, multicast, and loopback addresses via
        :func:`cozone.core.live_catalog.validate_public_http_url` (unless
        ``allow_loopback_for_tests=True`` for loopback test servers only).
    """
    text = str(url or "").strip()
    if not text or len(text) > 8192 or "\\" in text:
        raise ValueError("请输入有效的 HTTP(S) 地址")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        raise ValueError("URL 包含非法控制字符")
    try:
        parsed = urlsplit(text)
        port = parsed.port
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError("请输入有效的 HTTP(S) 地址") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError("仅支持 http:// 或 https:// 地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL 不允许携带账号或密码")
    if port == 0:
        raise ValueError("URL 端口无效")

    canonical_host = host.rstrip(".").lower()
    if not canonical_host or "%" in canonical_host or len(canonical_host) > 253:
        raise ValueError("URL 主机名无效")

    for suffix in FORBIDDEN_HOST_SUFFIXES:
        if _host_matches_suffix(canonical_host, suffix):
            raise ValueError(f"合规策略禁止访问该域名：{canonical_host}")

    for token in FORBIDDEN_SITE_TOKENS:
        if token in canonical_host:
            raise ValueError(f"合规策略禁止访问该站点：{canonical_host}")

    if allow_loopback_for_tests and _is_loopback_host(canonical_host):
        return text

    try:
        return validate_public_http_url(text, resolve_dns=resolve_dns)
    except PublicHTTPURLError as exc:
        raise ValueError(str(exc)) from exc


def is_compliant_vhub_text(text: str, *, is_category: bool = False) -> bool:
    """Return False if ``text`` contains forbidden compliance tokens or non-video category labels."""
    raw = str(text or "").strip()
    if not raw:
        return True
    if _FORBIDDEN_TEXT_RE.search(raw):
        return False
    if is_category and _NON_VIDEO_CATEGORY_RE.search(raw):
        return False
    return True


_SETTINGS_CACHE_LOCK = threading.Lock()
_SETTINGS_CACHE_KEY: tuple[int, str, int, int] | None = None
_SETTINGS_CACHE_OBJ: Any = None
_HTTP_TLS = threading.local()


def get_vhub_proxy_url() -> str:
    """Read active proxy URL from ``Settings().proxy_for('sites')`` safely; '' if unconfigured."""
    global _SETTINGS_CACHE_KEY, _SETTINGS_CACHE_OBJ
    try:
        from . import settings as _settings_mod

        settings_cls = _settings_mod.Settings
        cfg_path = _settings_mod.app_dir() / "settings.json"
        if cfg_path.is_file():
            st = cfg_path.stat()
            cache_key = (id(settings_cls), str(cfg_path), int(st.st_mtime_ns), int(st.st_size))
            with _SETTINGS_CACHE_LOCK:
                if _SETTINGS_CACHE_KEY == cache_key and _SETTINGS_CACHE_OBJ is not None:
                    s = _SETTINGS_CACHE_OBJ
                else:
                    s = None
            if s is None:
                s = settings_cls.load()
                with _SETTINGS_CACHE_LOCK:
                    _SETTINGS_CACHE_KEY = cache_key
                    _SETTINGS_CACHE_OBJ = s
        else:
            s = settings_cls()
        raw = s.proxy_for("sites")
        val = str(raw).strip() if raw else ""
        if val and _settings_mod.normalize_proxy_url(val) is None:
            return ""
        return val
    except Exception:  # noqa: BLE001
        return ""


def get_vhub_http_session() -> Any:
    """Return a shared thread-local keep-alive ``requests.Session`` (pool size 24)."""
    sess = getattr(_HTTP_TLS, "session", None)
    if sess is None:
        import requests
        from requests.adapters import HTTPAdapter

        sess = requests.Session()
        sess.trust_env = False
        adapter = HTTPAdapter(pool_connections=24, pool_maxsize=24)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        _HTTP_TLS.session = sess
    return sess


def _resolve_http_timeout(timeout: float | tuple[float, float] | None) -> tuple[float, float]:
    if isinstance(timeout, tuple) and len(timeout) == 2:
        return (max(0.5, float(timeout[0])), max(0.5, float(timeout[1])))
    if timeout is None:
        return DEFAULT_HTTP_TIMEOUT
    val = float(timeout)
    if val <= 0 or val >= 10.0:
        return DEFAULT_HTTP_TIMEOUT
    return (min(4.0, val), val)


def is_maccms_endpoint(url: str, adapter: Any = None) -> bool:
    """Return True when ``url`` or ``adapter`` targets a MacCMS VOD API endpoint."""
    if adapter is not None:
        key = str(getattr(adapter, "key", "") or "").lower()
        if key.startswith("maccms_") or "maccms" in type(adapter).__name__.lower():
            return True
    return bool(_MACCMS_ENDPOINT_RE.search(str(url or "")))


def vhub_http_get(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float | tuple[float, float] | None = None,
    session: Any = None,
    is_maccms: bool = False,
) -> Any:
    """Execute an HTTP GET using the thread-local keep-alive session, active proxy, and MacCMS direct fallback."""
    eff_timeout = _resolve_http_timeout(timeout)
    if session is not None:
        return session.get(url, headers=headers, timeout=eff_timeout, stream=True, allow_redirects=True)

    import requests

    sess = get_vhub_http_session()
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    proxy = "" if (host and _is_loopback_host(host)) else get_vhub_proxy_url()
    req_kwargs: dict[str, Any] = {
        "headers": headers,
        "timeout": eff_timeout,
        "stream": True,
        "allow_redirects": True,
    }
    if proxy:
        req_kwargs["proxies"] = {"http": proxy, "https": proxy}

    try:
        sess.cookies.clear()
    except Exception:  # noqa: BLE001
        pass

    try:
        return sess.get(url, **req_kwargs)
    except (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout):
        if proxy and is_maccms:
            req_kwargs["proxies"] = {"http": None, "https": None}
            return sess.get(url, **req_kwargs)
        raise


def is_hls_url(url: str) -> bool:
    """Return True when ``url`` points to an HLS playlist (``.m3u8``)."""
    u = str(url or "").strip()
    if not u:
        return False
    sp = urlsplit(u)
    path = (sp.path or "").lower()
    query = (sp.query or "").lower()
    return ".m3u8" in path or "m3u8" in query


def is_direct_media_url(url: str) -> bool:
    """Return True when ``url`` looks like a direct playable video/HLS stream."""
    u = str(url or "").strip()
    if not u:
        return False
    sp = urlsplit(u)
    if sp.scheme.lower() not in {"http", "https"} or not sp.netloc:
        return False
    path = (sp.path or "").lower()
    query = (sp.query or "").lower()
    if any(path.endswith(ext) for ext in _DIRECT_MEDIA_EXTS):
        return True
    if ".m3u8" in path or ".mp4" in path or "m3u8" in query:
        return True
    return False


def extract_av_code(text: str) -> str:
    """Extract a canonical video code (e.g. ``HMN-916``) from title/slug if present."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    m = _AV_CODE_RE.search(raw)
    if not m:
        return ""
    code = re.sub(r"\s+", "-", m.group(1).upper())
    return code


def detect_challenge_kind(html: str, *, status_code: int = 200, title: str = "") -> str | None:
    """Classify an HTML response as ``'cloudflare'``, ``'age_gate'``, or ``None``."""
    title_low = str(title or "").strip().lower()
    if title_low and any(marker in title_low for marker in _CF_TITLE_MARKERS):
        return "cloudflare"

    body = str(html or "")
    body_low = body.lower()
    if not title_low:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", body[:16_000], re.IGNORECASE | re.S)
        if m_title:
            extracted_title = _html.unescape(m_title.group(1)).strip().lower()
            if any(marker in extracted_title for marker in _CF_TITLE_MARKERS):
                return "cloudflare"

    if status_code in (403, 429, 503):
        if any(marker in body_low for marker in _CF_HTML_MARKERS) or "cloudflare" in body_low:
            return "cloudflare"
    elif len(body) < 40_000 and any(marker in body_low for marker in _CF_HTML_MARKERS):
        return "cloudflare"

    # Age gate: only treat as blocking interstitial when the page is compact
    # and does not already embed a video stream.
    if len(body) < 35_000 and ".m3u8" not in body_low and "<video" not in body_low:
        if any(marker in body_low for marker in _AGE_GATE_MARKERS):
            return "age_gate"
    return None


@dataclass(frozen=True)
class VhubCategory:
    key: str
    label: str
    path_or_tid: str = ""


@dataclass(frozen=True)
class VhubSubtitleTrack:
    lang: str
    label: str
    url: str


@dataclass(frozen=True)
class VhubVideoItem:
    site_key: str
    video_id: str
    title: str
    url: str
    cover_url: str
    duration: str = ""
    badge: str = ""
    code: str = ""
    preview_url: str = ""
    cover_headers: tuple[tuple[str, str], ...] = ()
    direct_play_url: str = ""
    extra_play_urls: tuple[tuple[str, str], ...] = ()

    def cover_headers_dict(self) -> dict[str, str]:
        return {str(k): str(v) for k, v in self.cover_headers if k}


@dataclass(frozen=True)
class VhubCatalogPage:
    site_key: str
    items: tuple[VhubVideoItem, ...]
    page: int = 1
    has_next: bool = False
    categories: tuple[VhubCategory, ...] = ()


def filter_compliant_catalog_page(page: VhubCatalogPage) -> VhubCatalogPage:
    """Return ``page`` with any non-compliant video items or categories removed."""
    items = tuple(
        it
        for it in page.items
        if is_compliant_vhub_text(getattr(it, "title", ""))
        and is_compliant_vhub_text(getattr(it, "badge", ""))
    )
    cats = tuple(
        cat
        for cat in page.categories
        if is_compliant_vhub_text(getattr(cat, "label", ""), is_category=True)
    )
    if len(items) == len(page.items) and len(cats) == len(page.categories):
        return page
    return VhubCatalogPage(
        site_key=page.site_key,
        items=items,
        page=page.page,
        has_next=page.has_next,
        categories=cats,
    )


@dataclass(frozen=True)
class VhubStreamCandidate:
    url: str
    label: str = "高清"
    quality: str = "HD"
    is_hls: bool = True


@dataclass(frozen=True)
class VhubStreamResult:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    is_hls: bool = True
    subtitles: tuple[VhubSubtitleTrack, ...] = ()
    preview_url: str = ""
    candidates: tuple[VhubStreamCandidate, ...] = ()
    title: str = ""
    code: str = ""


class VhubChallengeError(RuntimeError):
    """Raised when a target site requires interactive Cloudflare or age-gate verification."""

    def __init__(self, message: str = "", *, url: str = "", kind: str = "cloudflare") -> None:
        self.url = str(url or "")
        self.kind = str(kind or "cloudflare")
        super().__init__(message or f"站点需要验证（{self.kind}）")


def _get_health_tracker() -> Any:
    """Lazily resolve the shared SiteHealthTracker without circular top-level imports."""
    try:
        from . import vhub_registry

        return vhub_registry.health_tracker()
    except Exception:  # noqa: BLE001
        return None


def _rewrite_url_origin(url: str, base_mirror: str) -> str:
    sp = urlsplit(url)
    mb = urlsplit(base_mirror)
    if not mb.scheme or not mb.netloc:
        return url
    return urlunsplit((mb.scheme, mb.netloc, sp.path, sp.query, sp.fragment))


class VhubSiteAdapter:
    """Base protocol & default HTTP helpers for every 聚合视频 site adapter."""

    key: str = ""
    title: str = ""
    mirrors: tuple[str, ...] = ()
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False
    timeout: float | tuple[float, float] = DEFAULT_HTTP_TIMEOUT

    @property
    def active_base(self) -> str:
        return self.mirrors[0].rstrip("/") if self.mirrors else ""

    def _ordered_mirrors(self) -> tuple[str, ...]:
        raw = tuple(str(m).strip().rstrip("/") for m in (self.mirrors or ()) if str(m or "").strip())
        if not raw:
            base = self.active_base
            return (base,) if base else ()
        if len(raw) <= 1 or not self.key:
            return raw
        tracker = _get_health_tracker()
        if tracker is not None:
            try:
                ordered = tracker.ordered_mirrors(self.key, raw)
                if ordered:
                    return tuple(ordered)
            except Exception:  # noqa: BLE001
                pass
        return raw

    def _matching_mirror_base(self, url: str) -> str:
        if not url or not self.mirrors:
            return ""
        try:
            sp = urlsplit(url)
            u_netloc = (sp.netloc or "").lower()
        except ValueError:
            return ""
        if not u_netloc:
            return ""
        for mirror in self.mirrors:
            clean = str(mirror or "").strip().rstrip("/")
            if not clean:
                continue
            try:
                msp = urlsplit(clean)
            except ValueError:
                continue
            if (msp.netloc or "").lower() == u_netloc:
                return clean
        return ""

    def categories(self) -> list[VhubCategory]:
        return []

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        return (base or self.active_base).rstrip("/")

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        return (base or self.active_base).rstrip("/")

    def fetch_catalog(
        self,
        category: str = "",
        page: int = 1,
        *,
        query: str = "",
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubCatalogPage:
        """Fetch and parse one catalog page over HTTP with SiteHealthTracker mirror failover."""
        bases = self._ordered_mirrors()
        if not bases:
            return VhubCatalogPage(site_key=self.key, items=(), page=max(1, int(page or 1)))
        tracker = _get_health_tracker() if self.key else None
        last_exc: Exception | None = None
        last_challenge: VhubChallengeError | None = None
        for base in bases:
            if stop is not None and stop():
                break
            url = (
                self.build_search_url(query, page=page, base=base)
                if str(query or "").strip()
                else self.build_list_url(category=category, page=page, base=base)
            )
            t0 = time.perf_counter()
            try:
                text, final_url = self._http_get_text(
                    url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=base,
                )
                elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                page_obj = self.parse_catalog_html(text, base_url=final_url or url, page=page)
                if tracker is not None and self.key:
                    tracker.record_success(self.key, base, elapsed_ms)
                return page_obj
            except VhubChallengeError as exc:
                last_challenge = exc
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, base, f"challenge:{exc.kind}")
            except Exception as exc:  # noqa: BLE001 - try next mirror
                if stop is not None and stop():
                    last_exc = exc
                    break
                last_exc = exc
                if tracker is not None and self.key:
                    tracker.record_failure(self.key, base, str(exc)[:120])
        if last_challenge is not None:
            raise last_challenge
        if last_exc is not None:
            raise last_exc
        return VhubCatalogPage(site_key=self.key, items=(), page=max(1, int(page or 1)))

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        return VhubCatalogPage(
            site_key=self.key,
            items=(),
            page=max(1, int(page or 1)),
            has_next=False,
            categories=tuple(self.categories()),
        )

    def catalog_js(self) -> str | None:
        return None

    def parse_catalog_js(
        self,
        payload: Any,
        *,
        base_url: str = "",
        page: int = 1,
    ) -> VhubCatalogPage | None:
        return None

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Tier-1 static stream resolution (direct URL first, then HTTP detail HTML)."""
        if item.direct_play_url:
            allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
            direct = validate_vhub_url(item.direct_play_url, allow_loopback_for_tests=allow_lb)
            candidates: list[VhubStreamCandidate] = [
                VhubStreamCandidate(
                    url=direct,
                    label=item.badge or "高清",
                    quality="HD",
                    is_hls=is_hls_url(direct),
                )
            ]
            seen = {direct}
            for label, extra_url in item.extra_play_urls:
                try:
                    u = validate_vhub_url(extra_url, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    continue
                if u not in seen:
                    seen.add(u)
                    candidates.append(
                        VhubStreamCandidate(
                            url=u,
                            label=str(label or "备用线路"),
                            quality="HD",
                            is_hls=is_hls_url(u),
                        )
                    )
            return VhubStreamResult(
                url=direct,
                headers=self.stream_headers(direct, referer_url=item.url),
                is_hls=is_hls_url(direct),
                preview_url=item.preview_url,
                candidates=tuple(candidates),
                title=item.title,
                code=item.code or extract_av_code(item.title),
            )

        if not item.url:
            return None
        matched_base = self._matching_mirror_base(item.url)
        ordered = self._ordered_mirrors() if (matched_base and len(self.mirrors) > 1) else ()
        tracker = _get_health_tracker() if (ordered and self.key) else None

        if not ordered:
            html_text, final_url = self._http_get_text(
                item.url,
                session=session,
                cookies=cookies,
                stop=stop,
                referer=self.active_base,
            )
            resolved = self.parse_stream_html(html_text, item)
            if resolved is None and final_url and final_url != item.url:
                resolved = self.parse_stream_html(html_text, item)
            return resolved

        # If item.url's mirror has no recorded failures yet, try item.url first;
        # otherwise follow SiteHealthTracker ordered_mirrors for immediate failover.
        item_failed = bool(
            tracker is not None
            and hasattr(tracker, "failure_count")
            and tracker.failure_count(self.key, matched_base) > 0
        )
        attempt_bases = list(ordered)
        if not item_failed and matched_base in attempt_bases:
            attempt_bases.remove(matched_base)
            attempt_bases.insert(0, matched_base)

        last_exc: Exception | None = None
        last_challenge: VhubChallengeError | None = None
        for idx, base in enumerate(attempt_bases):
            if stop is not None and stop():
                break
            target_url = item.url if base == matched_base else _rewrite_url_origin(item.url, base)
            t0 = time.perf_counter()
            try:
                html_text, final_url = self._http_get_text(
                    target_url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=base,
                )
                elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                resolved = self.parse_stream_html(html_text, item)
                if resolved is None and final_url and final_url != target_url:
                    resolved = self.parse_stream_html(html_text, item)
                if tracker is not None and self.key:
                    # Only rank mirror latency when actually failing over or probing primary
                    # mirror, avoiding perturbation of untested mirrors on direct item.url hits.
                    if idx > 0 or item_failed:
                        tracker.record_success(self.key, base, elapsed_ms)
                    else:
                        tracker.record_success(self.key, "", elapsed_ms)
                return resolved
            except VhubChallengeError as exc:
                last_challenge = exc
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, base, f"challenge:{exc.kind}")
            except Exception as exc:  # noqa: BLE001 - try next mirror
                if stop is not None and stop():
                    raise
                last_exc = exc
                if tracker is not None and self.key:
                    tracker.record_failure(self.key, base, str(exc)[:120])
        if last_challenge is not None:
            raise last_challenge
        if last_exc is not None:
            raise last_exc
        return None

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        return None

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url
        headers: dict[str, str] = {"User-Agent": DEFAULT_DESKTOP_UA}
        ref = str(referer_url or self.active_base or "").strip()
        if ref:
            sp = urlsplit(ref)
            if sp.scheme and sp.netloc:
                origin = f"{sp.scheme}://{sp.netloc}"
                headers["Referer"] = ref if (sp.path and sp.path != "/") else f"{origin}/"
                headers["Origin"] = origin
        return headers

    def filter_compliant_catalog(self, page: VhubCatalogPage) -> VhubCatalogPage:
        """Filter out non-compliant titles/categories from a parsed catalog page."""
        return filter_compliant_catalog_page(page)

    # ------------------------------------------------------------------ shared HTTP helper
    def _http_get_text(
        self,
        url: str,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
        referer: str = "",
        max_bytes: int = 4 * 1024 * 1024,
    ) -> tuple[str, str]:
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        safe_url = validate_vhub_url(url, allow_loopback_for_tests=allow_lb)
        if stop is not None and stop():
            raise RuntimeError("已取消")

        headers: dict[str, str] = {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        if referer:
            headers["Referer"] = referer
        if cookies:
            cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)
            if cookie_header:
                headers["Cookie"] = cookie_header

        resp = vhub_http_get(
            safe_url,
            headers=headers,
            timeout=self.timeout,
            session=session,
            is_maccms=is_maccms_endpoint(safe_url, self),
        )
        try:
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(64 * 1024):
                if stop is not None and stop():
                    raise RuntimeError("已取消")
                if chunk:
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= max_bytes:
                        break
            raw = b"".join(chunks)
            status = int(getattr(resp, "status_code", 200) or 200)
            final_url = str(getattr(resp, "url", "") or safe_url)
            encoding = getattr(resp, "encoding", None) or "utf-8"
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()

        if final_url and final_url != safe_url:
            validate_vhub_url(final_url, allow_loopback_for_tests=allow_lb)

        try:
            text = raw.decode(encoding, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")

        challenge = detect_challenge_kind(text, status_code=status)
        if challenge is not None:
            raise VhubChallengeError(f"站点需要验证（{challenge}）", url=final_url or safe_url, kind=challenge)
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        return text, final_url


def normalize_relative_url(raw_url: str, base_url: str = "") -> str:
    """Resolve protocol-relative or path-relative URLs against ``base_url``."""
    u = _html.unescape(str(raw_url or "").strip())
    if not u:
        return ""
    if u.startswith("//"):
        scheme = urlsplit(base_url).scheme if base_url else "https"
        return f"{scheme or 'https'}:{u}"
    if base_url and not u.lower().startswith(("http://", "https://", "data:", "javascript:", "blob:")):
        return urljoin(base_url, u)
    return u


__all__ = [
    "DEFAULT_DESKTOP_UA",
    "DEFAULT_HTTP_TIMEOUT",
    "FORBIDDEN_HOST_SUFFIXES",
    "FORBIDDEN_SITE_TOKENS",
    "VhubCatalogPage",
    "VhubCategory",
    "VhubChallengeError",
    "VhubSiteAdapter",
    "VhubStreamCandidate",
    "VhubStreamResult",
    "VhubSubtitleTrack",
    "VhubVideoItem",
    "detect_challenge_kind",
    "extract_av_code",
    "filter_compliant_catalog_page",
    "get_vhub_http_session",
    "get_vhub_proxy_url",
    "is_compliant_vhub_text",
    "is_direct_media_url",
    "is_hls_url",
    "is_maccms_endpoint",
    "normalize_relative_url",
    "validate_vhub_url",
    "vhub_http_get",
]
