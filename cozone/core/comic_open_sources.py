"""Open key-free online comic sources and OPDS-PSE 1.2 streaming adapter (v1.1.0 S22).

Expands the comic portal from 2 online sources (WEBTOON, MangaDex) to 9 online sources:
- ``mangadex_zh``: MangaDex Chinese-only column (``zh`` / ``zh-hk`` manga, manhua & manhwa)
- ``archive_manga``: Internet Archive Manga & Light Novels (AdvancedSearch + IIIF / BookReader)
- ``archive_comics``: Internet Archive Classic & Indie Comics (Golden Age / Indie page streaming)
- ``peppercarrot``: Pepper&Carrot open multilingual fantasy webcomic (``cn`` / ``en`` / ``ja`` / ``fr``)
- ``xkcd``: xkcd official JSON API grouped by volumes and curated highlights
- ``wikimedia_comics``: Wikimedia Commons Public Domain Manga & Comics (MediaWiki Action API)
- ``opds_pse``: Standard OPDS 1.2 + PSE (Page Streaming Extension) / Komga / Kavita remote catalog

Security invariants:
- Zero network or disk I/O on module import or source construction.
- Every outbound URL and redirect hop is validated against public HTTP/HTTPS SSRF rules.
- XML feeds reject ``<!DOCTYPE`` / ``<!ENTITY`` declarations before parsing.
- Every downloaded cover and page passes ``check_image`` (magic bytes + 60M-pixel bomb guard).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
import base64
from dataclasses import dataclass
import html
import ipaddress
import json
import re
import threading
import time
from typing import Callable
from urllib.parse import quote, quote_plus, urlencode, urljoin, urlsplit
import xml.etree.ElementTree as ET

from .. import __version__
from . import live_catalog
from .comic_mangadex import (
    CHINESE_LOCALES,
    GENRE_TAGS,
    MAX_TRANSIENT_RETRY_WAIT,
    Limiter,
    MangaDexSource,
    parse_retry_after,
)
from .comic_models import (
    MAX_IMAGE_BYTES,
    MAX_PAGES,
    Cancel,
    Chapter,
    ChapterPage,
    ComicDetail,
    ComicError,
    ComicItem,
    ComicPage,
    PageRef,
    check_image,
    natural_key,
    stop_if,
)

USER_AGENT = f"COZONE/{__version__} (+https://commons.wikimedia.org/wiki/User-Agent_policy)"
MAX_DOC_BYTES = 4 << 20
MAX_COVER_BYTES = 8 << 20
MAX_PAGE_IMAGE_BYTES = min(32 << 20, MAX_IMAGE_BYTES)
PAGE_SIZE = 24
CHAPTER_PAGE_SIZE = 100
MAX_REDIRECTS = 3
PAGE_CDN_MAX_ATTEMPTS = 3
PAGE_CDN_SLOW_TIMEOUT_S = 15.0
PAGE_CDN_TOTAL_BUDGET_S = 45.0
PAGE_CDN_RETRY_BACKOFF_S: tuple[float, ...] = (0.25, 0.60)
PAGE_CDN_MAX_MIRRORS = 4
SLOW_CDN_RETRY_STATUSES = frozenset({408, 500, 502, 503, 504})

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_IA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")
_PC_EP_RE = re.compile(r"^ep([0-9]{1,3})_([A-Za-z0-9_-]{1,120})$")
_PC_HTML_EP_RE = re.compile(r"\b(ep[0-9]{1,3}_[A-Za-z0-9_-]{1,120})\b")
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*?\bsrc=["']([^"']+)["']""", re.IGNORECASE)
_XML_UNSAFE_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_OBFUSCATED_IPV4_PART_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]+|[0-9]+)$")
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".localdomain")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")


@dataclass(frozen=True)
class OnlineSourceSpec:
    key: str
    title: str
    credit: str
    categories: tuple[tuple[str, str], ...]
    allow_custom_url: bool = False


def _clean_text(value: object, limit: int = 300) -> str:
    if isinstance(value, list):
        value = " / ".join(str(x) for x in value if isinstance(x, (str, int, float)))
    if not isinstance(value, str):
        value = str(value) if isinstance(value, (int, float)) else ""
    stripped = re.sub(r"<[^>]*>", " ", value)
    return " ".join(html.unescape(stripped).split())[:limit]


def _encode_token(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_token(token: str) -> str:
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise ComicError("编号无效", "missing")
    pad = "=" * ((4 - len(token) % 4) % 4)
    try:
        return base64.urlsafe_b64decode((token + pad).encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ComicError("编号无效", "missing") from exc


def _is_noncanonical_numeric_host(host: str) -> bool:
    """Detect obfuscated IPv4 notations (decimal/hex/octal/shorthand) that bypass literal IP parsers."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return False
    if not all(_OBFUSCATED_IPV4_PART_RE.fullmatch(p) for p in parts):
        return False
    if len(parts) != 4:
        return True
    # Canonical IPv4 has no leading zero (except '0') and no hex prefix.
    for p in parts:
        if p.lower().startswith("0x") or (len(p) > 1 and p.startswith("0")):
            return True
    return False


def validate_public_comic_url(
    url: str,
    *,
    allow_http: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate syntax, scheme, obfuscated IPv4, internal TLDs, and public-IP SSRF rules before HTTP dispatch."""
    text = str(url or "").strip()
    if not text:
        raise ComicError("地址为空，未连接", "unsafe")
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise ComicError("地址协议不安全，未连接", "unsafe")
    if scheme == "http" and not allow_http:
        raise ComicError("该来源仅允许 HTTPS 公网连接", "unsafe")
    raw_host = (parts.hostname or "").rstrip(".").lower()
    if not raw_host:
        raise ComicError("地址不是安全的公网地址，未连接", "unsafe")
    try:
        literal_ip = ipaddress.ip_address(raw_host)
    except ValueError:
        literal_ip = None
    if literal_ip is None:
        if _is_noncanonical_numeric_host(raw_host):
            raise ComicError("地址不是安全的公网地址，未连接", "unsafe")
        if "." not in raw_host or raw_host == "localhost" or raw_host.endswith(_INTERNAL_SUFFIXES):
            raise ComicError("地址不是安全的公网地址，未连接", "unsafe")
    try:
        checked = live_catalog.validate_public_http_url(text, resolve_dns=resolve_dns)
    except (live_catalog.PublicHTTPURLError, ValueError) as exc:
        raise ComicError("地址不是安全的公网地址，未连接", "unsafe") from exc
    return checked


def resolve_safe_mirror_urls(
    primary_url: str,
    mirrors: Sequence[str] = (),
    *,
    allow_http: bool = False,
    allowed_hosts: frozenset[str] | None = None,
    resolve_dns: bool = False,
    max_mirrors: int = PAGE_CDN_MAX_MIRRORS,
) -> tuple[list[str], ComicError | None]:
    """SSRF-validate primary URL and bounded mirror candidates without making any network requests.

    Primary SSRF violations raise immediately; unsafe mirrors are excluded and reported in the
    returned ``unsafe_mirror_error`` so callers never dial private/loopback/metadata mirrors.
    """
    checked_primary = validate_public_comic_url(primary_url, allow_http=allow_http, resolve_dns=resolve_dns)
    if allowed_hosts is not None:
        p_host = (urlsplit(checked_primary).hostname or "").lower()
        if p_host not in allowed_hosts:
            raise ComicError("图片域名不在安全白名单内", "unsafe")
    cap = max(1, int(max_mirrors))
    candidates: list[str] = [checked_primary]
    unsafe_err: ComicError | None = None
    for raw in mirrors:
        if len(candidates) >= cap:
            break
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            checked = validate_public_comic_url(text, allow_http=allow_http, resolve_dns=resolve_dns)
            if allowed_hosts is not None:
                m_host = (urlsplit(checked).hostname or "").lower()
                if m_host not in allowed_hosts:
                    raise ComicError("备用镜像域名不在安全白名单内", "unsafe")
        except ComicError as exc:
            if unsafe_err is None:
                unsafe_err = exc
            continue
        if checked not in candidates:
            candidates.append(checked)
    return candidates, unsafe_err


class PublicComicHttp:
    """Public-only SSRF-safe HTTP/HTTPS exchange with DNS pinning, zero cookies, no auto-redirects."""

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None) -> None:
        self._proxy_getter = proxy_getter
        self._lock = threading.Lock()
        self._session = None
        self._proxy: str | None = None

    def _get_session(self):
        from http.cookiejar import DefaultCookiePolicy

        from requests.adapters import HTTPAdapter

        from .cinema_proxy import _PublicHTTPAdapter, _PublicProxiedSession, _PublicSession

        proxy = self._proxy_getter() or None
        old_sess = None
        with self._lock:
            if self._session is None or proxy != self._proxy:
                sess = _PublicProxiedSession(proxy) if proxy else _PublicSession()
                sess.trust_env = False
                adapter_cls = HTTPAdapter if proxy else _PublicHTTPAdapter
                sess.mount("https://", adapter_cls(pool_connections=8, pool_maxsize=8))
                sess.mount("http://", adapter_cls(pool_connections=8, pool_maxsize=8))
                sess.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
                sess.headers.clear()
                old_sess = self._session
                self._session, self._proxy = sess, proxy
            active_sess = self._session
        if old_sess is not None:
            try:
                old_sess.close()
            except Exception:  # noqa: BLE001
                pass
        return active_sess

    def close(self) -> None:
        with self._lock:
            sess, self._session = self._session, None
            self._proxy = None
        if sess is not None:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass

    def __call__(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        cancel: Cancel | None = None,
        body: bytes | None = None,
        timeout: float = 25.0,
        referer: str = "",
        accept: str = "*/*",
        allow_http: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        import requests

        checked_url = validate_public_comic_url(url, allow_http=allow_http)
        headers = {"User-Agent": USER_AGENT, "Accept": accept or "*/*"}
        if referer:
            headers["Referer"] = referer
        if body is not None:
            headers["Content-Type"] = "application/json"
        eff_timeout = max(1.0, float(timeout))
        deadline = time.monotonic() + eff_timeout
        stop_if(cancel)
        try:
            resp = self._get_session().request(
                method,
                checked_url,
                headers=headers,
                data=body,
                timeout=(min(8.0, eff_timeout), min(12.0, eff_timeout)),
                stream=True,
                allow_redirects=False,
            )
        except (live_catalog.PublicHTTPURLError, ValueError) as exc:
            raise ComicError("地址不是公网地址，未连接", "unsafe") from exc
        except (requests.RequestException, OSError) as exc:
            msg = str(exc)
            if "Public egress denied" in msg:
                raise ComicError("地址不是公网地址，未连接", "unsafe") from exc
            raise ComicError("网络连接失败，可检查网络或代理后重试", "network") from exc
        try:
            buf = bytearray()
            for chunk in resp.iter_content(65536):
                stop_if(cancel)
                buf += chunk
                if len(buf) > max_bytes:
                    raise ComicError("返回的内容太大", "too_large")
                if time.monotonic() > deadline:
                    raise ComicError("网络响应超时，可重试", "network")
            return resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, bytes(buf)
        except (requests.RequestException, OSError) as exc:
            raise ComicError("网络连接中断，可重试", "network") from exc
        finally:
            resp.close()


class _OpenHttpMixin:
    """Shared SSRF-validated HTTP transport, bounded redirects, rate limiting, and image verification."""

    key: str = ""
    title: str = ""
    online: bool = True
    allow_http: bool = False

    def __init__(
        self,
        proxy_getter: Callable[[], str | None] = lambda: None,
        *,
        http: Callable | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 1,
    ) -> None:
        self._owns_http = http is None
        self._http = http or PublicComicHttp(proxy_getter)
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._limit = Limiter(clock, sleep)
        self._lock = threading.Lock()
        self._blocked_until = 0.0
        self.max_retries = max(0, int(max_retries))

    def close(self) -> None:
        if self._owns_http:
            closer = getattr(self._http, "close", None)
            if callable(closer):
                closer()

    def _sleep_cancel(self, seconds: float, cancel: Cancel | None) -> None:
        end = self._clock() + max(0.0, seconds)
        while True:
            stop_if(cancel)
            left = end - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, 0.1))

    def _check_block(self) -> None:
        with self._lock:
            left = self._blocked_until - self._clock()
        if left > 0:
            mins = max(1, int(left // 60) + 1)
            raise ComicError(f"{self.title} 暂时限制访问，请 {mins} 分钟后再试", "limited")

    def _block(self, seconds: float) -> None:
        with self._lock:
            self._blocked_until = max(self._blocked_until, self._clock() + max(5.0, seconds))

    def _call_http(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        cancel: Cancel | None,
        timeout: float,
        referer: str,
        accept: str,
    ) -> tuple[int, dict[str, str], bytes]:
        if isinstance(self._http, PublicComicHttp):
            return self._http(
                method,
                url,
                max_bytes=max_bytes,
                cancel=cancel,
                timeout=timeout,
                referer=referer,
                accept=accept,
                allow_http=self.allow_http,
            )
        try:
            status, headers, raw = self._http(
                method,
                url,
                max_bytes=max_bytes,
                cancel=cancel,
                timeout=timeout,
                referer=referer,
            )
        except TypeError:
            status, headers, raw = self._http(method, url, max_bytes=max_bytes, cancel=cancel, timeout=timeout)
        if len(raw) > max_bytes:
            raise ComicError("返回的内容太大", "too_large")
        return int(status), {str(k).lower(): str(v) for k, v in (headers or {}).items()}, bytes(raw)

    def _request(
        self,
        url: str,
        *,
        max_bytes: int = MAX_DOC_BYTES,
        cancel: Cancel | None = None,
        timeout: float = 25.0,
        referer: str = "",
        accept: str = "*/*",
        pace: bool = True,
        max_attempts: int | None = None,
        resolve_dns: bool = False,
    ) -> tuple[int, dict[str, str], bytes, str]:
        cur_url = validate_public_comic_url(url, allow_http=self.allow_http, resolve_dns=resolve_dns)
        attempts = max(1, int(max_attempts)) if max_attempts is not None else (1 + self.max_retries)
        for _hop in range(MAX_REDIRECTS + 1):
            status = 0
            headers: dict[str, str] = {}
            body = b""
            for attempt in range(attempts):
                self._check_block()
                if pace:
                    self._limit.wait(cancel)
                stop_if(cancel)
                try:
                    status, headers, body = self._call_http(
                        "GET",
                        cur_url,
                        max_bytes=max_bytes,
                        cancel=cancel,
                        timeout=timeout,
                        referer=referer,
                        accept=accept,
                    )
                except ComicError as exc:
                    if exc.kind == "network" and attempt + 1 < attempts:
                        backoff = PAGE_CDN_RETRY_BACKOFF_S[min(attempt, len(PAGE_CDN_RETRY_BACKOFF_S) - 1)]
                        self._sleep_cancel(backoff, cancel)
                        continue
                    raise
                if status == 429:
                    wait = parse_retry_after(headers, self._wall())
                    if wait is not None and wait <= MAX_TRANSIENT_RETRY_WAIT and attempt + 1 < attempts:
                        self._sleep_cancel(max(0.25, wait), cancel)
                        continue
                    self._block(min(1800.0, max(10.0, 60.0 if wait is None else wait)))
                    self._check_block()
                if status in SLOW_CDN_RETRY_STATUSES and attempt + 1 < attempts:
                    backoff = PAGE_CDN_RETRY_BACKOFF_S[min(attempt, len(PAGE_CDN_RETRY_BACKOFF_S) - 1)]
                    self._sleep_cancel(backoff, cancel)
                    continue
                break
            if status in _REDIRECT_STATUSES:
                loc = headers.get("location", "").strip()
                if not loc:
                    raise ComicError(f"{self.title} 重定向地址缺失", "network")
                next_url = urljoin(cur_url, loc)
                cur_url = validate_public_comic_url(next_url, allow_http=self.allow_http, resolve_dns=resolve_dns)
                continue
            return status, headers, body, cur_url
        raise ComicError(f"{self.title} 重定向次数过多，已停止连接", "unsafe")

    def _get_json(self, url: str, cancel: Cancel | None, *, referer: str = "") -> dict | list:
        status, _headers, body, _final = self._request(
            url,
            max_bytes=MAX_DOC_BYTES,
            cancel=cancel,
            referer=referer,
            accept="application/json,text/plain;q=0.8,*/*;q=0.5",
        )
        if status == 404:
            raise ComicError(f"{self.title} 上找不到这一项", "missing")
        if status == 403:
            raise ComicError(f"{self.title} 暂时拒绝访问", "limited")
        if status != 200:
            raise ComicError(f"{self.title} 暂时不可用（{status}），可稍后重试", "network")
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except (ValueError, RecursionError) as exc:
            raise ComicError(f"{self.title} 返回了无法识别的数据", "network") from exc

    def _fetch_single_checked_image(
        self,
        url: str,
        cancel: Cancel | None,
        *,
        max_bytes: int = MAX_PAGE_IMAGE_BYTES,
        referer: str = "",
        pace: bool = False,
        missing_text: str = "找不到这一页",
        timeout: float = PAGE_CDN_SLOW_TIMEOUT_S,
        max_attempts: int | None = None,
        resolve_dns: bool = False,
    ) -> bytes:
        status, headers, body, _final = self._request(
            url,
            max_bytes=max_bytes,
            cancel=cancel,
            timeout=timeout,
            referer=referer,
            accept="image/avif,image/webp,image/png,image/jpeg,image/*,*/*;q=0.8",
            pace=pace,
            max_attempts=max_attempts,
            resolve_dns=resolve_dns,
        )
        if status == 404:
            raise ComicError(missing_text, "missing")
        if status == 403:
            wait = parse_retry_after(headers, self._wall())
            if wait is not None:
                self._block(min(1800.0, max(10.0, wait)))
                self._check_block()
            raise ComicError("图片暂时取不到，可重试", "network")
        if status != 200:
            raise ComicError("图片暂时取不到，可重试", "network")
        ctype = headers.get("content-type", "").lower()
        head = body[:64].lstrip().lower()
        if "text/html" in ctype or head.startswith((b"<html", b"<!doctype")):
            raise ComicError("远端返回了网页而非图片", "unsupported")
        check_image(body)
        return body

    def _fetch_checked_image_with_fallback(
        self,
        urls: Sequence[str],
        cancel: Cancel | None,
        *,
        max_bytes: int = MAX_PAGE_IMAGE_BYTES,
        referer: str = "",
        pace: bool = False,
        missing_text: str = "找不到这一页",
        per_attempt_timeout: float = PAGE_CDN_SLOW_TIMEOUT_S,
        total_budget_s: float = PAGE_CDN_TOTAL_BUDGET_S,
        max_attempts_per_url: int | None = None,
        allowed_hosts: frozenset[str] | None = None,
        resolve_dns: bool = False,
    ) -> bytes:
        """Fetch an image with bounded slow-CDN retries and SSRF-validated mirror fallback."""
        if not urls:
            raise ComicError(missing_text, "missing")
        candidates, unsafe_mirror_err = resolve_safe_mirror_urls(
            urls[0],
            urls[1:],
            allow_http=self.allow_http,
            allowed_hosts=allowed_hosts,
            resolve_dns=resolve_dns,
            max_mirrors=PAGE_CDN_MAX_MIRRORS,
        )
        eff_attempts = min(
            PAGE_CDN_MAX_ATTEMPTS,
            max(1, int(max_attempts_per_url)) if max_attempts_per_url is not None else (1 + self.max_retries),
        )
        deadline = self._clock() + max(1.0, float(total_budget_s))
        last_err: ComicError | None = None
        for idx, cand_url in enumerate(candidates):
            stop_if(cancel)
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                last_err = ComicError("网络响应超时，可重试", "network")
                break
            attempt_timeout = min(max(1.0, float(per_attempt_timeout)), max(1.0, remaining))
            try:
                return self._fetch_single_checked_image(
                    cand_url,
                    cancel,
                    max_bytes=max_bytes,
                    referer=referer,
                    pace=pace,
                    missing_text=missing_text,
                    timeout=attempt_timeout,
                    max_attempts=eff_attempts,
                    resolve_dns=resolve_dns,
                )
            except ComicError as exc:
                if exc.kind in ("cancelled", "too_large"):
                    raise
                if exc.kind == "unsafe":
                    if idx == 0:
                        raise
                    if unsafe_mirror_err is None:
                        unsafe_mirror_err = exc
                    continue
                last_err = exc
                if idx + 1 < len(candidates):
                    left = deadline - self._clock()
                    if left <= 0.0:
                        break
                    self._sleep_cancel(min(0.15, left), cancel)
        if unsafe_mirror_err is not None:
            raise unsafe_mirror_err
        raise last_err or ComicError("图片暂时取不到，可重试", "network")

    def _fetch_checked_image(
        self,
        url: str,
        cancel: Cancel | None,
        *,
        max_bytes: int = MAX_PAGE_IMAGE_BYTES,
        referer: str = "",
        pace: bool = False,
        missing_text: str = "找不到这一页",
        mirrors: Sequence[str] = (),
        allowed_hosts: frozenset[str] | None = None,
        per_attempt_timeout: float = PAGE_CDN_SLOW_TIMEOUT_S,
        total_budget_s: float = PAGE_CDN_TOTAL_BUDGET_S,
        max_attempts_per_url: int | None = None,
        resolve_dns: bool = False,
    ) -> bytes:
        return self._fetch_checked_image_with_fallback(
            (url, *mirrors),
            cancel,
            max_bytes=max_bytes,
            referer=referer,
            pace=pace,
            missing_text=missing_text,
            per_attempt_timeout=per_attempt_timeout,
            total_budget_s=total_budget_s,
            max_attempts_per_url=max_attempts_per_url,
            allowed_hosts=allowed_hosts,
            resolve_dns=resolve_dns,
        )


# =========================================================================== 1. MangaDex 中文专栏 (mangadex_zh)


MANGADEX_ZH_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("latest", "最新汉化"),
    ("popular", "热门汉化"),
    ("rating", "高分汉化"),
    ("zh_manhua", "国漫专栏"),
    ("kr_manhwa", "韩漫汉化"),
    *((k, label) for k, (label, _uid) in GENRE_TAGS.items()),
)


class MangaDexZhSource(MangaDexSource):
    """MangaDex v5 source strictly pinned to Chinese translations (``zh`` & ``zh-hk``)."""

    key = "mangadex_zh"
    title = "MangaDex 中文"
    online = True
    reading = "single"
    right_to_left = True
    CHINESE_ONLY: tuple[str, ...] = ("zh", "zh-hk")

    def __init__(
        self,
        proxy_getter: Callable[[], str | None] = lambda: None,
        *,
        http=None,
        clock=time.monotonic,
        wall=time.time,
        sleep=time.sleep,
        max_retries: int = 2,
    ) -> None:
        super().__init__(
            proxy_getter,
            http=http,
            clock=clock,
            wall=wall,
            sleep=sleep,
            max_retries=max_retries,
        )
        self.languages = self.CHINESE_ONLY
        self.merge_languages = False
        self.category = "latest"

    def _browse_languages(self) -> list[str]:
        zh = [x for x in self.languages if x.startswith("zh")]
        return zh or list(self.CHINESE_ONLY)

    def browse(self, category: str, page: int, cancel: Cancel) -> ComicPage:
        self.languages = tuple(self._browse_languages())
        cat = (category or "latest").strip().lower()
        if cat == "zh_manhua":
            return self._manga_catalog(
                page,
                cancel,
                order=("followedCount", "desc"),
                languages=self.CHINESE_ONLY,
                original_languages=("zh", "zh-hk"),
            )
        if cat == "kr_manhwa":
            return self._manga_catalog(
                page,
                cancel,
                order=("followedCount", "desc"),
                languages=self.CHINESE_ONLY,
                original_languages=("ko",),
            )
        return super().browse(cat, page, cancel)

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        self.languages = tuple(self._browse_languages())
        return super().search(query, page, cancel)

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        self.languages = tuple(self._browse_languages())
        return super().chapters(comic_id, page, cancel)

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        """Bounded slow-CDN retry with fresh at-home node and official uploads mirror fallback."""
        server = self._server(page.chapter_id, cancel)
        tried_urls: set[str] = set()
        last_err: ComicError | None = None
        for attempt in range(PAGE_CDN_MAX_ATTEMPTS):
            stop_if(cancel)
            if page.name not in server[2]:
                raise ComicError("找不到这一页", "missing")
            quality_path = server[4] if len(server) > 4 else "data"
            base = validate_public_comic_url(server[0], allow_http=False).rstrip("/")
            cand_url = f"{base}/{quality_path}/{server[1]}/{page.name}"
            if cand_url in tried_urls and base != "https://uploads.mangadex.org":
                cand_url = f"https://uploads.mangadex.org/{quality_path}/{server[1]}/{page.name}"
            tried_urls.add(cand_url)
            try:
                return self._picture(cand_url, cancel)
            except ComicError as exc:
                if exc.kind in ("cancelled", "limited", "unsafe", "too_large", "unsupported"):
                    raise
                last_err = exc
                if attempt + 1 >= PAGE_CDN_MAX_ATTEMPTS:
                    break
                backoff = PAGE_CDN_RETRY_BACKOFF_S[min(attempt, len(PAGE_CDN_RETRY_BACKOFF_S) - 1)]
                self._sleep_cancel(backoff, cancel)
                if attempt == 0:
                    try:
                        server = self._server(page.chapter_id, cancel, fresh=True)
                    except ComicError as srv_err:
                        if srv_err.kind in ("cancelled", "limited", "unsafe"):
                            raise
                        # Fall through to official uploads mirror on next attempt
                        server = ("https://uploads.mangadex.org", server[1], server[2], server[3], quality_path)
                else:
                    server = ("https://uploads.mangadex.org", server[1], server[2], server[3], quality_path)
        raise last_err or ComicError("这页暂时取不到，可重试", "network")


# =========================================================================== 2 & 3. Internet Archive Manga & Comics


ARCHIVE_MANGA_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("popular", "热门馆藏"),
    ("latest", "最新收录"),
    ("lightnovel", "插画轻小说"),
    ("artbook", "画集设定集"),
    ("magazine", "漫画期刊"),
)

ARCHIVE_COMICS_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("popular", "热门经典"),
    ("latest", "最新上架"),
    ("golden_age", "黄金时代"),
    ("indie", "独立漫画"),
    ("scifi", "科幻奇幻"),
    ("horror", "悬疑惊悚"),
)


def _archive_id(value: str) -> str:
    text = str(value or "").strip()
    if not _IA_ID_RE.fullmatch(text) or ".." in text:
        raise ComicError("Archive 馆藏编号无效", "missing")
    return text


def _extract_iiif_images(manifest: dict) -> list[str]:
    urls: list[str] = []
    # IIIF Presentation v2: sequences[0].canvases[*].images[0].resource.@id
    for seq in manifest.get("sequences") or []:
        if not isinstance(seq, dict):
            continue
        for canvas in seq.get("canvases") or []:
            if not isinstance(canvas, dict):
                continue
            for img in canvas.get("images") or []:
                res = img.get("resource") if isinstance(img, dict) else None
                if not isinstance(res, dict):
                    continue
                svc = res.get("service")
                svc_id = svc.get("@id") or svc.get("id") if isinstance(svc, dict) else ""
                raw_url = str(res.get("@id") or res.get("id") or "").strip()
                if isinstance(svc_id, str) and svc_id.startswith("https://"):
                    cand = f"{svc_id.rstrip('/')}/full/1400,/0/default.jpg"
                else:
                    cand = raw_url
                if cand.startswith("https://"):
                    urls.append(cand)
                    break
    if urls:
        return urls[:MAX_PAGES]
    # IIIF Presentation v3: items[*].items[0].items[0].body.id
    for canvas in manifest.get("items") or []:
        if not isinstance(canvas, dict):
            continue
        for anno_page in canvas.get("items") or []:
            if not isinstance(anno_page, dict):
                continue
            for anno in anno_page.get("items") or []:
                body = anno.get("body") if isinstance(anno, dict) else None
                if isinstance(body, list) and body:
                    body = body[0]
                if not isinstance(body, dict):
                    continue
                cand = str(body.get("id") or body.get("@id") or "").strip()
                if cand.startswith("https://"):
                    urls.append(cand)
                    break
    return urls[:MAX_PAGES]


class _ArchiveBaseSource(_OpenHttpMixin):
    """Shared Internet Archive AdvancedSearch + Metadata + IIIF/BookReader page-streaming engine."""

    SEARCH_API = "https://archive.org/advancedsearch.php"
    META_API = "https://archive.org/metadata"
    DOWNLOAD_BASE = "https://archive.org/download"
    COVER_BASE = "https://archive.org/services/img"
    IIIF_BASE = "https://iiif.archive.org/iiif"

    collection: str = "manga"
    category_filters: dict[str, str] = {}
    reading: str = "single"
    right_to_left: bool = True

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None, **kwargs) -> None:
        super().__init__(proxy_getter, **kwargs)
        self.category = "popular"
        self._meta_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._page_cache: OrderedDict[str, list[str]] = OrderedDict()

    @staticmethod
    def page_url(comic_id: str) -> str:
        ident = _archive_id(comic_id.split("::vol::", 1)[0])
        return f"https://archive.org/details/{ident}"

    @staticmethod
    def _sanitize_lucene_terms(query: str) -> str:
        cleaned = re.sub(r'["\\()\[\]{}:^~*?!/+-]', " ", query)
        tokens = [tok for tok in cleaned.split() if tok][:8]
        return " AND ".join(f'"{tok}"' for tok in tokens)

    def _build_query(self, query: str) -> str:
        parts = [f"collection:({self.collection})", "mediatype:(texts)"]
        cat_clause = self.category_filters.get(self.category, "")
        if cat_clause:
            parts.append(cat_clause)
        terms = self._sanitize_lucene_terms(query)
        if terms:
            parts.append(f"({terms})")
        return " AND ".join(parts)

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        page = max(1, int(page))
        sort_expr = "publicdate desc" if self.category == "latest" else "downloads desc"
        params = [
            ("q", self._build_query(query)),
            ("fl[]", "identifier"),
            ("fl[]", "title"),
            ("fl[]", "creator"),
            ("fl[]", "year"),
            ("fl[]", "imagecount"),
            ("sort[]", sort_expr),
            ("rows", str(PAGE_SIZE)),
            ("page", str(page)),
            ("output", "json"),
        ]
        data = self._get_json(f"{self.SEARCH_API}?{urlencode(params)}", cancel)
        resp = data.get("response") if isinstance(data, dict) else None
        if not isinstance(resp, dict):
            raise ComicError(f"{self.title} 返回了无法识别的目录", "network")
        docs = resp.get("docs") if isinstance(resp.get("docs"), list) else []
        total = int(resp.get("numFound") or 0) if isinstance(resp.get("numFound"), (int, float)) else len(docs)
        items: list[ComicItem] = []
        for row in docs[:PAGE_SIZE]:
            if not isinstance(row, dict):
                continue
            raw_id = str(row.get("identifier") or "").strip()
            if not _IA_ID_RE.fullmatch(raw_id) or ".." in raw_id:
                continue
            title = _clean_text(row.get("title"), 180) or raw_id
            creator = _clean_text(row.get("creator"), 40)
            year = _clean_text(row.get("year"), 12)
            subtitle = " · ".join(x for x in (creator, year) if x)
            cover = f"{self.COVER_BASE}/{raw_id}"
            items.append(ComicItem(self.key, raw_id, title, cover, subtitle))
        has_next = page * PAGE_SIZE < total and len(items) > 0
        return ComicPage(items, page, has_next, total)

    def _metadata(self, identifier: str, cancel: Cancel) -> dict:
        ident = _archive_id(identifier)
        with self._lock:
            cached = self._meta_cache.get(ident)
        if cached is not None and (self._clock() - cached[0]) < 600.0:
            return cached[1]
        data = self._get_json(f"{self.META_API}/{ident}", cancel)
        if not isinstance(data, dict) or not (data.get("metadata") or data.get("files")):
            raise ComicError(f"{self.title} 未找到该册详情", "missing")
        with self._lock:
            self._meta_cache[ident] = (self._clock(), data)
            self._meta_cache.move_to_end(ident)
            while len(self._meta_cache) > 24:
                self._meta_cache.popitem(last=False)
        return data

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        ident = _archive_id(comic_id)
        data = self._metadata(ident, cancel)
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        title = _clean_text(meta.get("title"), 200) or ident
        desc = _clean_text(meta.get("description"), 2400)
        raw_creators = meta.get("creator")
        if isinstance(raw_creators, list):
            authors = tuple(c for c in (_clean_text(x, 80) for x in raw_creators) if c)
        else:
            c_one = _clean_text(raw_creators, 80)
            authors = (c_one,) if c_one else ()
        raw_subjects = meta.get("subject")
        if isinstance(raw_subjects, list):
            tag_parts = raw_subjects
        elif isinstance(raw_subjects, str):
            tag_parts = re.split(r"[;,]", raw_subjects)
        else:
            tag_parts = []
        tags = tuple(dict.fromkeys(t for t in (_clean_text(x, 36) for x in tag_parts) if t))[:12]
        year = _clean_text(meta.get("year") or meta.get("date"), 12)
        item = ComicItem(self.key, ident, title, f"{self.COVER_BASE}/{ident}", year)
        return ComicDetail(item, desc, authors, tags, self.page_url(ident))

    @staticmethod
    def _parse_int(val: object) -> int:
        try:
            return max(0, int(str(val).strip()))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _direct_image_files(files: list) -> list[str]:
        out: list[str] = []
        for f in files:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or "").strip()
            low = name.lower()
            if (
                not name
                or ".." in name
                or name.startswith("_")
                or "__ia_thumb" in low
                or low.endswith(("_thumb.jpg", "_thumb.png", "_itemimage.jpg", "_itemimage.png"))
            ):
                continue
            src_kind = str(f.get("source") or "original").lower()
            if src_kind == "derivative" and "/" not in name:
                continue
            if low.endswith(_IMAGE_EXTS):
                out.append(name)
        out.sort(key=natural_key)
        return out[:MAX_PAGES]

    @staticmethod
    def _volume_stems(files: list) -> list[str]:
        stems: list[str] = []
        for f in files:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or "").strip()
            low = name.lower()
            if ".." in name or not name:
                continue
            if low.endswith("_jp2.zip"):
                stem = name[:-8]
                if stem and stem not in stems:
                    stems.append(stem)
        stems.sort(key=natural_key)
        return stems

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        ident = _archive_id(comic_id)
        data = self._metadata(ident, cancel)
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        files = data.get("files") if isinstance(data.get("files"), list) else []
        image_count = min(MAX_PAGES, self._parse_int(meta.get("imagecount")))
        stems = self._volume_stems(files)
        chapters: list[Chapter] = []
        if len(stems) >= 2:
            for idx, stem in enumerate(stems, 1):
                label = _clean_text(stem.replace("_", " "), 120) or f"第 {idx} 卷"
                chapters.append(Chapter(f"{ident}::vol::{stem}", label, str(idx), "", "Internet Archive", 0))
        else:
            direct = self._direct_image_files(files)
            pages_n = len(direct) if direct else image_count
            title = _clean_text(meta.get("title"), 120) or "全一册"
            chapters.append(Chapter(ident, f"{title} · 全册", "1", "", "Internet Archive", pages_n))
        page = max(1, int(page))
        start = (page - 1) * CHAPTER_PAGE_SIZE
        chunk = chapters[start:start + CHAPTER_PAGE_SIZE]
        return ChapterPage(chunk, page, start + CHAPTER_PAGE_SIZE < len(chapters), len(chapters))

    def _resolve_chapter_urls(self, chapter_id: str, cancel: Cancel) -> list[str]:
        with self._lock:
            cached = self._page_cache.get(chapter_id)
        if cached is not None:
            return cached

        if "::vol::" in chapter_id:
            raw_ident, stem = chapter_id.split("::vol::", 1)
            ident = _archive_id(raw_ident)
            stem = stem.strip()
            if not stem or ".." in stem:
                raise ComicError("分卷编号无效", "missing")
        else:
            ident = _archive_id(chapter_id)
            stem = ""

        data = self._metadata(ident, cancel)
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        files = data.get("files") if isinstance(data.get("files"), list) else []

        urls: list[str] = []
        # Tier 1: direct original image files inside the item
        if not stem:
            direct = self._direct_image_files(files)
            if direct:
                urls = [f"{self.DOWNLOAD_BASE}/{ident}/{quote(name, safe='/')}" for name in direct]

        # Tier 2: IIIF Presentation Manifest (v2 or v3)
        if not urls:
            iiif_id = f"{ident}${quote(stem, safe='')}" if stem else ident
            try:
                manifest = self._get_json(f"{self.IIIF_BASE}/{iiif_id}/manifest.json", cancel)
                if isinstance(manifest, dict):
                    urls = [
                        validate_public_comic_url(u, allow_http=False)
                        for u in _extract_iiif_images(manifest)
                    ]
            except ComicError as exc:
                if exc.kind in ("cancelled", "unsafe", "limited"):
                    raise

        # Tier 3: Archive BookReader single-page streaming endpoint (/page/n{i}_w1400.jpg)
        if not urls:
            count = min(MAX_PAGES, self._parse_int(meta.get("imagecount")))
            if count <= 0 and (stem or self._volume_stems(files)):
                count = 1
            if count > 0:
                if stem:
                    enc_stem = quote(stem, safe="")
                    urls = [f"{self.DOWNLOAD_BASE}/{ident}/{enc_stem}.zip/page/n{i}_w1400.jpg" for i in range(count)]
                else:
                    urls = [f"{self.DOWNLOAD_BASE}/{ident}/page/n{i}_w1400.jpg" for i in range(count)]

        if not urls:
            raise ComicError("该馆藏暂不支持逐页流式阅读，可点在原站打开", "external")

        with self._lock:
            self._page_cache[chapter_id] = urls
            self._page_cache.move_to_end(chapter_id)
            while len(self._page_cache) > 16:
                self._page_cache.popitem(last=False)
        return urls

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        urls = self._resolve_chapter_urls(chapter_id, cancel)
        return [PageRef(chapter_id, idx, f"p{idx + 1:04d}.jpg") for idx in range(len(urls))]

    def _page_mirror_urls(self, chapter_id: str, primary_url: str, page_index: int) -> list[str]:
        mirrors: list[str] = []
        if "/full/1400,/0/default.jpg" in primary_url:
            mirrors.append(primary_url.replace("/full/1400,/0/default.jpg", "/full/1000,/0/default.jpg"))
        if "_w1400.jpg" in primary_url:
            mirrors.append(primary_url.replace("_w1400.jpg", "_w1000.jpg"))
        if "::vol::" in chapter_id:
            raw_ident, stem = chapter_id.split("::vol::", 1)
            ident = _archive_id(raw_ident)
            if stem.strip() and ".." not in stem:
                br_url = f"{self.DOWNLOAD_BASE}/{ident}/{quote(stem.strip(), safe='')}.zip/page/n{page_index}_w1200.jpg"
                if br_url != primary_url:
                    mirrors.append(br_url)
        else:
            try:
                ident = _archive_id(chapter_id)
                br_url = f"{self.DOWNLOAD_BASE}/{ident}/page/n{page_index}_w1200.jpg"
                if br_url != primary_url:
                    mirrors.append(br_url)
            except ComicError:
                pass
        return mirrors

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        urls = self._resolve_chapter_urls(page.chapter_id, cancel)
        if not 0 <= page.index < len(urls):
            raise ComicError("找不到这一页", "missing")
        primary = urls[page.index]
        mirrors = self._page_mirror_urls(page.chapter_id, primary, page.index)
        return self._fetch_checked_image(
            primary,
            cancel,
            referer="https://archive.org/",
            pace=False,
            mirrors=mirrors,
        )

    def cover(self, url: str, cancel: Cancel) -> bytes:
        checked = validate_public_comic_url(url, allow_http=False)
        host = (urlsplit(checked).hostname or "").lower()
        if not (host == "archive.org" or host.endswith(".archive.org")):
            raise ComicError("封面地址不属于 Archive", "unsafe")
        return self._fetch_checked_image(
            checked,
            cancel,
            max_bytes=MAX_COVER_BYTES,
            referer="https://archive.org/",
            pace=False,
            missing_text="没有封面",
        )


class ArchiveMangaSource(_ArchiveBaseSource):
    key = "archive_manga"
    title = "Archive 日漫库"
    collection = "manga"
    reading = "single"
    right_to_left = True
    category_filters = {
        "lightnovel": "(subject:(light novel) OR title:(light novel))",
        "artbook": "(subject:(artbook) OR title:(artbook) OR subject:(illustration))",
        "magazine": "(subject:(magazine) OR title:(magazine))",
    }


class ArchiveComicsSource(_ArchiveBaseSource):
    key = "archive_comics"
    title = "Archive 欧美漫"
    collection = "comics"
    reading = "single"
    right_to_left = False
    category_filters = {
        "golden_age": "(collection:(golden_age_comics) OR subject:(golden age))",
        "indie": "(subject:(independent) OR subject:(indie) OR subject:(zine))",
        "scifi": "(subject:(science fiction) OR subject:(fantasy))",
        "horror": "(subject:(horror) OR subject:(mystery))",
    }


# =========================================================================== 4. Pepper&Carrot 开源全彩漫画 (peppercarrot)


PEPPERCARROT_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("cn", "简体中文"),
    ("en", "英文原版"),
    ("ja", "日文版"),
    ("fr", "法文原版"),
)

_PEPPERCARROT_ZH_TITLES: dict[int, str] = {
    1: "飞行药水",
    2: "彩虹魔药",
    3: "魔药大赛的秘密原料",
    4: "灵光一闪",
    5: "节日特辑",
    6: "魔药大赛",
    7: "愿望",
    8: "小辣椒的生日派对",
    9: "解药",
    10: "夏日特辑",
    11: "女巫们",
    12: "秋分整理",
    13: "睡衣派对",
    14: "龙牙",
    15: "水晶球",
    16: "山巅贤者",
    17: "崭新起点",
    18: "邂逅",
    19: "污染",
    20: "野餐",
    21: "魔法大赛",
    22: "投票系统",
    23: "抓住机会",
    24: "圣诞树",
}

_PEPPERCARROT_LANG_LABELS: dict[str, str] = {
    "cn": "简体中文",
    "en": "English",
    "ja": "日本語",
    "fr": "Français",
}


@dataclass(frozen=True)
class _PepperEpisode:
    folder: str
    number: int
    slug_title: str
    total_pages: int
    languages: tuple[str, ...]


class PepperCarrotSource(_OpenHttpMixin):
    """Pepper&Carrot open CC-BY 4.0 full-color fantasy webcomic (David Revoy)."""

    key = "peppercarrot"
    title = "小辣椒与胡萝卜"
    online = True
    reading = "strip"
    right_to_left = False

    SITE = "https://www.peppercarrot.com"
    EPISODES_JSON = f"{SITE}/0_sources/episodes.json"
    SOURCES_BASE = f"{SITE}/0_sources"
    ALLOWED_IMG_HOSTS = frozenset({"www.peppercarrot.com", "peppercarrot.com"})

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None, **kwargs) -> None:
        super().__init__(proxy_getter, **kwargs)
        self.category = "cn"
        self._episodes_cache: tuple[float, list[_PepperEpisode]] | None = None
        self._html_pages_cache: OrderedDict[str, list[str]] = OrderedDict()

    def _active_lang(self) -> str:
        cat = str(self.category or "cn").strip().lower()
        return cat if cat in _PEPPERCARROT_LANG_LABELS else "cn"

    @classmethod
    def _cover_for(cls, ep: _PepperEpisode, lang: str) -> str:
        eff_lang = lang if (not ep.languages or lang in ep.languages) else ("en" if "en" in ep.languages else ep.languages[0])
        return f"{cls.SOURCES_BASE}/{ep.folder}/low-res/{eff_lang}_Pepper-and-Carrot_by-David-Revoy_E{ep.number:02d}.jpg"

    @classmethod
    def _episode_display_title(cls, ep: _PepperEpisode, lang: str) -> str:
        if lang == "cn" and ep.number in _PEPPERCARROT_ZH_TITLES:
            return f"第 {ep.number:02d} 集 · {_PEPPERCARROT_ZH_TITLES[ep.number]}"
        clean_slug = ep.slug_title.replace("-", " ").replace("_", " ").strip()
        return f"第 {ep.number:02d} 集 · {clean_slug}" if clean_slug else f"第 {ep.number:02d} 集"

    def _load_episodes(self, cancel: Cancel) -> list[_PepperEpisode]:
        with self._lock:
            cached = self._episodes_cache
        if cached is not None and (self._clock() - cached[0]) < 1800.0:
            return cached[1]

        episodes: list[_PepperEpisode] = []
        # Primary: official 0_sources/episodes.json
        try:
            raw = self._get_json(self.EPISODES_JSON, cancel)
            rows = raw if isinstance(raw, list) else (raw.get("episodes") if isinstance(raw, dict) else [])
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    folder = str(row.get("name") or row.get("folder") or "").strip()
                    m = _PC_EP_RE.fullmatch(folder)
                    if m is None:
                        continue
                    num = int(m.group(1))
                    slug = m.group(2)
                    pages_n = int(row.get("total_pages") or row.get("pages") or 0)
                    langs_raw = row.get("translated_languages") or row.get("languages") or []
                    langs = tuple(str(x).strip().lower() for x in langs_raw if isinstance(x, str) and x.strip())
                    episodes.append(_PepperEpisode(folder, num, slug, max(0, min(200, pages_n)), langs))
        except ComicError as exc:
            if exc.kind in ("cancelled", "unsafe", "limited"):
                raise

        # Fallback: parse HTML directory at https://www.peppercarrot.com/{lang}/
        if not episodes:
            lang = self._active_lang()
            status, _headers, body, _final = self._request(f"{self.SITE}/{lang}/", cancel=cancel)
            if status != 200:
                raise ComicError(f"{self.title} 暂时不可用（{status}），可稍后重试", "network")
            text = body.decode("utf-8", "replace")
            seen: dict[str, _PepperEpisode] = {}
            for m in _PC_HTML_EP_RE.finditer(text):
                folder = m.group(1)
                if folder in seen:
                    continue
                em = _PC_EP_RE.fullmatch(folder)
                if em is None:
                    continue
                seen[folder] = _PepperEpisode(folder, int(em.group(1)), em.group(2), 0, (lang, "en"))
            episodes = list(seen.values())

        if not episodes:
            raise ComicError(f"{self.title} 目录解析为空，可稍后重试", "network")

        episodes.sort(key=lambda e: e.number)
        with self._lock:
            self._episodes_cache = (self._clock(), episodes)
        return episodes

    def page_url(self, comic_id: str) -> str:
        lang = self._active_lang()
        if comic_id.startswith("anthology:"):
            parts = comic_id.split(":", 1)
            eff = parts[1] if parts[1] in _PEPPERCARROT_LANG_LABELS else lang
            return f"{self.SITE}/{eff}/"
        raw_lang, folder = self._parse_work_id(comic_id)
        return f"{self.SITE}/{raw_lang}/webcomic/{folder}.html"

    def _parse_work_id(self, comic_id: str) -> tuple[str, str]:
        text = str(comic_id or "").strip()
        if "/" in text:
            lang_part, folder = text.split("/", 1)
            lang = lang_part if lang_part in _PEPPERCARROT_LANG_LABELS else self._active_lang()
        else:
            lang, folder = self._active_lang(), text
        if _PC_EP_RE.fullmatch(folder) is None:
            raise ComicError("分集编号无效", "missing")
        return lang, folder

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        episodes = self._load_episodes(cancel)
        lang = self._active_lang()
        lang_label = _PEPPERCARROT_LANG_LABELS[lang]
        needle = _clean_text(query, 80).casefold()

        cards: list[ComicItem] = []
        if not needle:
            latest_ep = episodes[-1]
            cards.append(
                ComicItem(
                    self.key,
                    f"anthology:{lang}",
                    f"小辣椒与胡萝卜 · 全集连读（{lang_label}）",
                    self._cover_for(latest_ep, lang),
                    f"共 {len(episodes)} 集 · David Revoy",
                )
            )

        for ep in reversed(episodes):
            title = self._episode_display_title(ep, lang)
            eff_lang = lang if (not ep.languages or lang in ep.languages) else "en"
            sub_parts = [_PEPPERCARROT_LANG_LABELS.get(eff_lang, eff_lang)]
            if ep.total_pages:
                sub_parts.append(f"{ep.total_pages} 页")
            subtitle = " · ".join(sub_parts)
            if needle:
                hay = f"{title} {ep.folder} {ep.number}".casefold()
                if needle not in hay:
                    continue
            cards.append(ComicItem(self.key, f"{eff_lang}/{ep.folder}", title, self._cover_for(ep, eff_lang), subtitle))

        page = max(1, int(page))
        start = (page - 1) * PAGE_SIZE
        chunk = cards[start:start + PAGE_SIZE]
        return ComicPage(chunk, page, start + PAGE_SIZE < len(cards), len(cards))

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        episodes = self._load_episodes(cancel)
        if comic_id.startswith("anthology:"):
            lang = comic_id.split(":", 1)[1]
            if lang not in _PEPPERCARROT_LANG_LABELS:
                lang = self._active_lang()
            label = _PEPPERCARROT_LANG_LABELS[lang]
            item = ComicItem(
                self.key,
                f"anthology:{lang}",
                f"小辣椒与胡萝卜 · 全集连读（{label}）",
                self._cover_for(episodes[-1], lang),
                f"共 {len(episodes)} 集",
            )
            desc = "David Revoy 创作的开源奇幻全彩漫画（CC-BY 4.0），讲述年轻女巫小辣椒与宠物猫胡萝卜在赫尔瓦魔法世界的冒险。"
            return ComicDetail(item, desc, ("David Revoy",), ("奇幻", "搞笑", "全彩", "开源漫画"), self.page_url(comic_id))

        lang, folder = self._parse_work_id(comic_id)
        ep = next((x for x in episodes if x.folder == folder), None)
        if ep is None:
            raise ComicError("未找到这一集", "missing")
        title = self._episode_display_title(ep, lang)
        item = ComicItem(self.key, f"{lang}/{ep.folder}", title, self._cover_for(ep, lang), _PEPPERCARROT_LANG_LABELS.get(lang, lang))
        desc = f"Pepper&Carrot Episode {ep.number} ({ep.slug_title.replace('-', ' ')}) — CC-BY 4.0 开源高清全彩漫画。"
        return ComicDetail(item, desc, ("David Revoy",), ("奇幻", "全彩", "CC-BY"), self.page_url(comic_id))

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        episodes = self._load_episodes(cancel)
        out: list[Chapter] = []
        if comic_id.startswith("anthology:"):
            lang = comic_id.split(":", 1)[1]
            if lang not in _PEPPERCARROT_LANG_LABELS:
                lang = self._active_lang()
            for ep in episodes:
                eff_lang = lang if (not ep.languages or lang in ep.languages) else "en"
                out.append(
                    Chapter(
                        f"{eff_lang}/{ep.folder}",
                        self._episode_display_title(ep, eff_lang),
                        str(ep.number),
                        "zh" if eff_lang == "cn" else eff_lang,
                        "David Revoy",
                        ep.total_pages,
                    )
                )
        else:
            lang, folder = self._parse_work_id(comic_id)
            ep = next((x for x in episodes if x.folder == folder), None)
            if ep is None:
                raise ComicError("未找到这一集", "missing")
            eff_lang = lang if (not ep.languages or lang in ep.languages) else "en"
            out.append(
                Chapter(
                    f"{eff_lang}/{ep.folder}",
                    self._episode_display_title(ep, eff_lang),
                    str(ep.number),
                    "zh" if eff_lang == "cn" else eff_lang,
                    "David Revoy",
                    ep.total_pages,
                )
            )
        page = max(1, int(page))
        start = (page - 1) * CHAPTER_PAGE_SIZE
        chunk = out[start:start + CHAPTER_PAGE_SIZE]
        return ChapterPage(chunk, page, start + CHAPTER_PAGE_SIZE < len(out), len(out))

    def _episode_page_urls(self, chapter_id: str, cancel: Cancel) -> list[str]:
        lang, folder = self._parse_work_id(chapter_id)
        key = f"{lang}/{folder}"
        with self._lock:
            cached = self._html_pages_cache.get(key)
        if cached is not None:
            return cached

        episodes = self._load_episodes(cancel)
        ep = next((x for x in episodes if x.folder == folder), None)
        if ep is None:
            raise ComicError("未找到这一集", "missing")
        eff_lang = lang if (not ep.languages or lang in ep.languages) else "en"

        urls: list[str] = []
        if ep.total_pages > 0:
            urls = [
                f"{self.SOURCES_BASE}/{ep.folder}/low-res/"
                f"{eff_lang}_Pepper-and-Carrot_by-David-Revoy_E{ep.number:02d}P{p:02d}.jpg"
                for p in range(1, ep.total_pages + 1)
            ]
        else:
            viewer_url = f"{self.SITE}/{eff_lang}/webcomic/{ep.folder}.html"
            status, _headers, body, final_url = self._request(viewer_url, cancel=cancel)
            if status != 200:
                raise ComicError("无法读取这一集的页面列表", "network")
            page_html = body.decode("utf-8", "replace")
            for m in _IMG_SRC_RE.finditer(page_html):
                cand = urljoin(final_url, html.unescape(m.group(1)).strip())
                if f"/{ep.folder}/" in cand and re.search(r"E[0-9]{2}P[0-9]{2}\.(?:jpg|png|webp)$", cand, re.I):
                    checked = validate_public_comic_url(cand, allow_http=False)
                    if checked not in urls:
                        urls.append(checked)

        if not urls:
            raise ComicError("这一集暂无可显示的页面", "missing")

        with self._lock:
            self._html_pages_cache[key] = urls
            self._html_pages_cache.move_to_end(key)
            while len(self._html_pages_cache) > 24:
                self._html_pages_cache.popitem(last=False)
        return urls

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        urls = self._episode_page_urls(chapter_id, cancel)
        return [PageRef(chapter_id, idx, f"P{idx + 1:02d}.jpg") for idx in range(len(urls))]

    def _page_mirror_urls(self, primary_url: str) -> list[str]:
        mirrors: list[str] = []
        if "/low-res/" in primary_url:
            mirrors.append(primary_url.replace("/low-res/", "/hi-res/", 1))
            parts = primary_url.rsplit("/low-res/", 1)
            if len(parts) == 2 and "_" in parts[1]:
                lang_prefix, rest = parts[1].split("_", 1)
                if lang_prefix != "en":
                    mirrors.append(f"{parts[0]}/low-res/en_{rest}")
        return mirrors

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        urls = self._episode_page_urls(page.chapter_id, cancel)
        if not 0 <= page.index < len(urls):
            raise ComicError("找不到这一页", "missing")
        primary = urls[page.index]
        return self._fetch_checked_image(
            primary,
            cancel,
            referer=f"{self.SITE}/",
            pace=False,
            mirrors=self._page_mirror_urls(primary),
            allowed_hosts=self.ALLOWED_IMG_HOSTS,
        )

    def cover(self, url: str, cancel: Cancel) -> bytes:
        checked = validate_public_comic_url(url, allow_http=False)
        host = (urlsplit(checked).hostname or "").lower()
        if host not in ("www.peppercarrot.com", "peppercarrot.com"):
            raise ComicError("封面地址不属于 Pepper&Carrot", "unsafe")
        return self._fetch_checked_image(
            checked,
            cancel,
            max_bytes=MAX_COVER_BYTES,
            referer=f"{self.SITE}/",
            pace=False,
            missing_text="没有封面",
        )


# =========================================================================== 5. xkcd 官方极客条漫 (xkcd)


XKCD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("latest", "最新分卷"),
    ("classic", "早期分卷"),
    ("highlights", "经典名篇"),
)

_XKCD_HIGHLIGHTS: tuple[tuple[int, str, str], ...] = (
    (353, "Python", "import antigravity 经典梗出处"),
    (327, "Exploits of a Mom", "Little Bobby Tables 数据库注入"),
    (303, "Compiling", "程序员编译代码时的正当理由"),
    (927, "Standards", "试图统一 14 种标准之后变成了 15 种"),
    (936, "Password Strength", "correct horse battery staple 密码熵"),
    (1053, "Ten Thousand", "每天都有一万人第一次知道某件事"),
    (149, "Sandwich", "sudo make me a sandwich"),
    (386, "Duty Calls", "网上有人说错了，我必须纠正"),
    (323, "Ballmer Peak", "鲍尔默编程峰值曲线"),
    (1172, "Workflow", "每个离谱 Bug 都是某个人的工作流"),
    (1205, "Is It Worth the Time?", "自动化省时速查表"),
    (1, "Barrel - Part 1", "xkcd 创刊第 1 期"),
)

_XKCD_VOL_SIZE = 25


class XkcdSource(_OpenHttpMixin):
    """Official xkcd JSON API source grouped into 25-issue volumes and curated geek highlights."""

    key = "xkcd"
    title = "xkcd 极客条漫"
    online = True
    reading = "single"
    right_to_left = False

    SITE = "https://xkcd.com"
    ALLOWED_IMG_HOSTS = frozenset({"imgs.xkcd.com", "xkcd.com", "www.xkcd.com"})

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None, **kwargs) -> None:
        super().__init__(proxy_getter, **kwargs)
        self.category = "latest"
        self._latest_cache: tuple[float, dict] | None = None
        self._issue_cache: OrderedDict[int, dict] = OrderedDict()

    @staticmethod
    def _valid_nums(lo: int, hi: int) -> list[int]:
        return [n for n in range(max(1, lo), max(1, hi) + 1) if n != 404]

    def _fetch_issue(self, num: int | None, cancel: Cancel) -> dict:
        if num == 404:
            raise ComicError("xkcd #404 是官方彩蛋空期，不存在该期", "missing")
        if num is None:
            with self._lock:
                lat = self._latest_cache
            if lat is not None and (self._clock() - lat[0]) < 600.0:
                return lat[1]
            url = f"{self.SITE}/info.0.json"
        else:
            if num < 1 or num > 200_000:
                raise ComicError("期号超出范围", "missing")
            with self._lock:
                known = self._issue_cache.get(num)
            if known is not None:
                return known
            url = f"{self.SITE}/{num}/info.0.json"

        data = self._get_json(url, cancel, referer=f"{self.SITE}/")
        if not isinstance(data, dict) or not isinstance(data.get("num"), int):
            raise ComicError("xkcd 返回了无法识别的期目数据", "network")
        issue_no = int(data["num"])
        with self._lock:
            self._issue_cache[issue_no] = data
            self._issue_cache.move_to_end(issue_no)
            while len(self._issue_cache) > 128:
                self._issue_cache.popitem(last=False)
            if num is None:
                self._latest_cache = (self._clock(), data)
        return data

    def _validated_img_url(self, data: dict) -> str:
        raw = str(data.get("img") or "").strip()
        checked = validate_public_comic_url(raw, allow_http=False)
        host = (urlsplit(checked).hostname or "").lower()
        if host not in self.ALLOWED_IMG_HOSTS:
            raise ComicError("xkcd 图片域名不在安全白名单内", "unsafe")
        return checked

    @classmethod
    def page_url(cls, comic_id: str) -> str:
        text = str(comic_id or "").strip()
        if text.startswith("issue:"):
            num = text.split(":", 1)[1]
            return f"{cls.SITE}/{num}/" if num.isdecimal() else cls.SITE
        if text.startswith("vol:"):
            rng = text.split(":", 1)[1]
            hi = rng.split("-")[-1]
            return f"{cls.SITE}/{hi}/" if hi.isdecimal() else cls.SITE
        return cls.SITE

    def _build_volumes(self, latest_num: int, latest_cover: str) -> list[ComicItem]:
        vols: list[ComicItem] = []
        lo = 1
        vol_idx = 1
        while lo <= latest_num:
            hi = min(latest_num, lo + _XKCD_VOL_SIZE - 1)
            cover = latest_cover if hi == latest_num else ""
            count = len(self._valid_nums(lo, hi))
            vols.append(
                ComicItem(
                    self.key,
                    f"vol:{lo}-{hi}",
                    f"xkcd 第 {vol_idx} 卷（#{lo} – #{hi}）",
                    cover,
                    f"共 {count} 期",
                )
            )
            lo += _XKCD_VOL_SIZE
            vol_idx += 1
        return vols

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        latest = self._fetch_issue(None, cancel)
        latest_num = max(1, int(latest["num"]))
        try:
            latest_cover = self._validated_img_url(latest)
        except ComicError:
            latest_cover = ""

        q = _clean_text(query, 80).strip()
        num_q = q.lstrip("#")
        if num_q.isdecimal():
            target_no = int(num_q)
            if target_no == 404 or target_no < 1 or target_no > latest_num:
                return ComicPage([], 1, False, 0)
            info = self._fetch_issue(target_no, cancel)
            title = _clean_text(info.get("safe_title") or info.get("title"), 140) or f"#{target_no}"
            year = _clean_text(info.get("year"), 8)
            cov = ""
            try:
                cov = self._validated_img_url(info)
            except ComicError:
                pass
            return ComicPage([ComicItem(self.key, f"issue:{target_no}", f"#{target_no} · {title}", cov, year)], 1, False, 1)

        if q:
            needle = q.casefold()
            hits: list[ComicItem] = []
            seen_nums: set[int] = set()
            for num, h_title, h_sub in _XKCD_HIGHLIGHTS:
                if num <= latest_num and (needle in h_title.casefold() or needle in h_sub.casefold()):
                    hits.append(ComicItem(self.key, f"issue:{num}", f"#{num} · {h_title}", "", h_sub))
                    seen_nums.add(num)
            with self._lock:
                cached_issues = list(self._issue_cache.values())
            for info in cached_issues:
                num = int(info["num"])
                if num in seen_nums:
                    continue
                t = _clean_text(info.get("safe_title") or info.get("title"), 140)
                alt = _clean_text(info.get("alt"), 240)
                if needle in t.casefold() or needle in alt.casefold():
                    cov = ""
                    try:
                        cov = self._validated_img_url(info)
                    except ComicError:
                        pass
                    hits.append(ComicItem(self.key, f"issue:{num}", f"#{num} · {t}", cov, _clean_text(info.get("year"), 8)))
                    seen_nums.add(num)
            for vol in reversed(self._build_volumes(latest_num, latest_cover)):
                if needle in vol.title.casefold():
                    hits.append(vol)
            page = max(1, int(page))
            start = (page - 1) * PAGE_SIZE
            return ComicPage(hits[start:start + PAGE_SIZE], page, start + PAGE_SIZE < len(hits), len(hits))

        if self.category == "highlights":
            cards = [
                ComicItem(
                    self.key,
                    f"issue:{num}",
                    f"#{num} · {h_title}",
                    latest_cover if num == latest_num else "",
                    h_sub,
                )
                for num, h_title, h_sub in _XKCD_HIGHLIGHTS
                if num <= latest_num
            ]
        else:
            vols = self._build_volumes(latest_num, latest_cover)
            cards = list(reversed(vols)) if self.category != "classic" else vols

        page = max(1, int(page))
        start = (page - 1) * PAGE_SIZE
        return ComicPage(cards[start:start + PAGE_SIZE], page, start + PAGE_SIZE < len(cards), len(cards))

    @staticmethod
    def _parse_vol_range(spec: str) -> tuple[int, int]:
        m = re.fullmatch(r"([0-9]{1,6})-([0-9]{1,6})", spec.strip())
        if m is None:
            raise ComicError("分卷编号无效", "missing")
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo < 1 or hi < lo or (hi - lo) > 200:
            raise ComicError("分卷范围无效", "missing")
        return lo, hi

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        text = str(comic_id or "").strip()
        if text.startswith("issue:"):
            num_str = text.split(":", 1)[1]
            if not num_str.isdecimal():
                raise ComicError("期号无效", "missing")
            info = self._fetch_issue(int(num_str), cancel)
            num = int(info["num"])
            t = _clean_text(info.get("safe_title") or info.get("title"), 160) or f"#{num}"
            alt = _clean_text(info.get("alt"), 1200)
            date_s = "-".join(x for x in (_clean_text(info.get("year"), 6), _clean_text(info.get("month"), 4), _clean_text(info.get("day"), 4)) if x)
            cov = ""
            try:
                cov = self._validated_img_url(info)
            except ComicError:
                pass
            item = ComicItem(self.key, f"issue:{num}", f"#{num} · {t}", cov, date_s)
            desc = f"Alt 彩蛋：{alt}" if alt else "Randall Munroe 创作的科学、数学与极客幽默漫画。"
            return ComicDetail(item, desc, ("Randall Munroe",), ("极客", "科学", "编程", "幽默"), self.page_url(comic_id))

        if text.startswith("vol:"):
            lo, hi = self._parse_vol_range(text.split(":", 1)[1])
            top_info = self._fetch_issue(hi if hi != 404 else max(1, hi - 1), cancel)
            cov = ""
            try:
                cov = self._validated_img_url(top_info)
            except ComicError:
                pass
            nums = self._valid_nums(lo, hi)
            item = ComicItem(self.key, text, f"xkcd 合集（#{lo} – #{hi}）", cov, f"共 {len(nums)} 期")
            desc = f"收录 xkcd 第 #{lo} 期至第 #{hi} 期官方高清条漫，支持整卷连续阅读与单期选读。"
            return ComicDetail(item, desc, ("Randall Munroe",), ("极客", "条漫", "合集"), self.page_url(comic_id))

        raise ComicError("编号无效", "missing")

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        text = str(comic_id or "").strip()
        chapters: list[Chapter] = []
        if text.startswith("issue:"):
            num_str = text.split(":", 1)[1]
            if not num_str.isdecimal():
                raise ComicError("期号无效", "missing")
            info = self._fetch_issue(int(num_str), cancel)
            num = int(info["num"])
            t = _clean_text(info.get("safe_title") or info.get("title"), 140) or f"#{num}"
            chapters.append(Chapter(f"issue:{num}", f"#{num} · {t}", str(num), "en", "Randall Munroe", 1))
        elif text.startswith("vol:"):
            lo, hi = self._parse_vol_range(text.split(":", 1)[1])
            nums = self._valid_nums(lo, hi)
            chapters.append(
                Chapter(
                    f"volstrip:{lo}-{hi}",
                    f"本卷连读（#{lo} – #{hi}）",
                    "0",
                    "en",
                    "Randall Munroe",
                    len(nums),
                )
            )
            for n in nums:
                with self._lock:
                    known = self._issue_cache.get(n)
                suffix = f" · {_clean_text(known.get('safe_title') or known.get('title'), 80)}" if known else ""
                chapters.append(Chapter(f"issue:{n}", f"第 #{n} 期{suffix}", str(n), "en", "Randall Munroe", 1))
        else:
            raise ComicError("编号无效", "missing")

        page = max(1, int(page))
        start = (page - 1) * CHAPTER_PAGE_SIZE
        chunk = chapters[start:start + CHAPTER_PAGE_SIZE]
        return ChapterPage(chunk, page, start + CHAPTER_PAGE_SIZE < len(chapters), len(chapters))

    def _chapter_issue_nums(self, chapter_id: str) -> list[int]:
        text = str(chapter_id or "").strip()
        if text.startswith("issue:"):
            num_s = text.split(":", 1)[1]
            if not num_s.isdecimal():
                raise ComicError("期号无效", "missing")
            n = int(num_s)
            if n == 404 or n < 1:
                raise ComicError("不存在这一期", "missing")
            return [n]
        if text.startswith("volstrip:"):
            lo, hi = self._parse_vol_range(text.split(":", 1)[1])
            return self._valid_nums(lo, hi)
        raise ComicError("章节编号无效", "missing")

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        stop_if(cancel)
        nums = self._chapter_issue_nums(chapter_id)
        if len(nums) == 1:
            # Prefetch issue metadata so invalid single issue fails fast
            self._fetch_issue(nums[0], cancel)
        return [PageRef(chapter_id, idx, f"{n}.png") for idx, n in enumerate(nums)]

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        nums = self._chapter_issue_nums(page.chapter_id)
        if not 0 <= page.index < len(nums):
            raise ComicError("找不到这一页", "missing")
        info = self._fetch_issue(nums[page.index], cancel)
        img_url = self._validated_img_url(info)
        return self._fetch_checked_image(
            img_url,
            cancel,
            referer=f"{self.SITE}/",
            pace=False,
            allowed_hosts=self.ALLOWED_IMG_HOSTS,
        )

    def cover(self, url: str, cancel: Cancel) -> bytes:
        checked = validate_public_comic_url(url, allow_http=False)
        host = (urlsplit(checked).hostname or "").lower()
        if host not in self.ALLOWED_IMG_HOSTS:
            raise ComicError("封面地址不属于 xkcd", "unsafe")
        return self._fetch_checked_image(
            checked,
            cancel,
            max_bytes=MAX_COVER_BYTES,
            referer=f"{self.SITE}/",
            pace=False,
            missing_text="没有封面",
        )


# =========================================================================== 6. Wikimedia Commons 公版漫画 (wikimedia_comics)


WIKIMEDIA_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("pd_comics", "公版漫画图册"),
    ("hokusai", "北斋漫画绘卷"),
    ("strips", "经典报刊条漫"),
    ("graphic_novels", "公版插画绘本"),
)

_WIKIMEDIA_CATEGORY_TITLES: dict[str, str] = {
    "pd_comics": "Category:Comic_books_in_the_public_domain",
    "hokusai": "Category:Hokusai_Manga",
    "strips": "Category:Comic_strips_in_the_public_domain",
    "graphic_novels": "Category:Graphic_novels",
}

_WIKIMEDIA_BITMAP_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp", "image/avif"})


class WikimediaComicsSource(_OpenHttpMixin):
    """Wikimedia Commons Public Domain Manga & Comics via keyless MediaWiki Action API."""

    key = "wikimedia_comics"
    title = "维基公版漫画"
    online = True
    reading = "single"
    right_to_left = False

    API = "https://commons.wikimedia.org/w/api.php"
    SITE = "https://commons.wikimedia.org"
    ALLOWED_IMG_HOSTS = frozenset({"upload.wikimedia.org", "commons.wikimedia.org"})

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None, **kwargs) -> None:
        super().__init__(proxy_getter, **kwargs)
        self.category = "pd_comics"
        self._pages_cache: OrderedDict[str, list[str]] = OrderedDict()
        self._page_mirrors_cache: OrderedDict[str, dict[str, list[str]]] = OrderedDict()

    @classmethod
    def page_url(cls, comic_id: str) -> str:
        _, wiki_title = cls._split_id(comic_id)
        return f"{cls.SITE}/wiki/{quote(wiki_title.replace(' ', '_'), safe=':/')}"

    @staticmethod
    def _split_id(comic_id: str) -> tuple[str, str]:
        text = str(comic_id or "").strip()
        if text.startswith("cat:"):
            kind, title = "cat", text[4:].strip()
        elif text.startswith("file:"):
            kind, title = "file", text[5:].strip()
        elif text.startswith("Category:"):
            kind, title = "cat", text
        elif text.startswith("File:"):
            kind, title = "file", text
        else:
            raise ComicError("维基条目编号无效", "missing")
        if not title or len(title) > 300 or "\n" in title or "\r" in title:
            raise ComicError("维基条目编号无效", "missing")
        return kind, title

    @staticmethod
    def _human_title(wiki_title: str) -> str:
        name = wiki_title
        for prefix in ("Category:", "File:"):
            if name.startswith(prefix):
                name = name[len(prefix):]
        name = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name)
        return _clean_text(name.replace("_", " "), 160) or wiki_title

    def _extract_image_url(self, page_obj: dict, *, thumb: bool = True) -> str:
        infos = page_obj.get("imageinfo")
        if not isinstance(infos, list) or not infos or not isinstance(infos[0], dict):
            return ""
        info = infos[0]
        mime = str(info.get("mime") or "").lower()
        cand = str(
            (info.get("thumburl") or info.get("url"))
            if thumb
            else (info.get("url") or info.get("thumburl"))
            or ""
        ).strip()
        if not cand:
            return ""
        # Rasterized thumbs for PDF/DjVu/TIFF are PNG/JPEG even when source mime is application/pdf or image/vnd.djvu
        low_path = urlsplit(cand).path.lower()
        if mime not in _WIKIMEDIA_BITMAP_MIMES and not low_path.endswith(_IMAGE_EXTS):
            return ""
        try:
            checked = validate_public_comic_url(cand, allow_http=False)
        except ComicError:
            return ""
        host = (urlsplit(checked).hostname or "").lower()
        return checked if host in self.ALLOWED_IMG_HOSTS else ""

    def _mw_api(self, params: list[tuple[str, str]], cancel: Cancel) -> dict:
        full_params = [*params, ("format", "json")]
        data = self._get_json(f"{self.API}?{urlencode(full_params)}", cancel, referer=f"{self.SITE}/")
        if not isinstance(data, dict):
            raise ComicError(f"{self.title} 返回了无法识别的内容", "network")
        return data

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        page = max(1, int(page))
        offset = (page - 1) * PAGE_SIZE
        q = _clean_text(query, 100).strip()

        if q:
            data = self._mw_api(
                [
                    ("action", "query"),
                    ("generator", "search"),
                    ("gsrsearch", f"{q} comic OR manga"),
                    ("gsrnamespace", "6|14"),
                    ("gsrlimit", str(PAGE_SIZE)),
                    ("gsroffset", str(offset)),
                    ("prop", "imageinfo|categoryinfo"),
                    ("iiprop", "url|mime"),
                    ("iiurlwidth", "400"),
                ],
                cancel,
            )
        else:
            cat_title = _WIKIMEDIA_CATEGORY_TITLES.get(self.category, _WIKIMEDIA_CATEGORY_TITLES["pd_comics"])
            data = self._mw_api(
                [
                    ("action", "query"),
                    ("generator", "categorymembers"),
                    ("gcmtitle", cat_title),
                    ("gcmtype", "subcat|file"),
                    ("gcmlimit", str(PAGE_SIZE * 2)),
                    ("prop", "imageinfo|categoryinfo"),
                    ("iiprop", "url|mime"),
                    ("iiurlwidth", "400"),
                ],
                cancel,
            )

        q_block = data.get("query") if isinstance(data.get("query"), dict) else {}
        items: list[ComicItem] = []

        pages_map = q_block.get("pages")
        if isinstance(pages_map, dict):
            rows = sorted(
                (v for v in pages_map.values() if isinstance(v, dict)),
                key=lambda r: (0 if r.get("ns") == 14 else 1, natural_key(str(r.get("title") or ""))),
            )
            for row in rows:
                wtitle = str(row.get("title") or "").strip()
                ns = row.get("ns")
                if ns == 14 or wtitle.startswith("Category:"):
                    cinfo = row.get("categoryinfo") if isinstance(row.get("categoryinfo"), dict) else {}
                    files_n = int(cinfo.get("files") or 0)
                    sub_txt = f"图册 · {files_n} 页" if files_n > 0 else "公版图册"
                    items.append(ComicItem(self.key, f"cat:{wtitle}", self._human_title(wtitle), "", sub_txt))
                elif ns == 6 or wtitle.startswith("File:"):
                    thumb = self._extract_image_url(row, thumb=True)
                    if thumb:
                        items.append(ComicItem(self.key, f"file:{wtitle}", self._human_title(wtitle), thumb, "单幅公版画作"))

        # Support plain list=categorymembers / list=search fallback shapes
        if not items:
            raw_list = q_block.get("categorymembers") or q_block.get("search") or []
            if isinstance(raw_list, list):
                for row in raw_list:
                    if not isinstance(row, dict):
                        continue
                    wtitle = str(row.get("title") or "").strip()
                    ns = row.get("ns")
                    if ns == 14 or wtitle.startswith("Category:"):
                        items.append(ComicItem(self.key, f"cat:{wtitle}", self._human_title(wtitle), "", "公版图册"))
                    elif ns == 6 or wtitle.startswith("File:"):
                        items.append(ComicItem(self.key, f"file:{wtitle}", self._human_title(wtitle), "", "公版画作"))

        if q:
            has_next = isinstance(data.get("continue"), dict)
            return ComicPage(items[:PAGE_SIZE], page, has_next, offset + len(items) + (PAGE_SIZE if has_next else 0))

        chunk = items[offset:offset + PAGE_SIZE]
        has_next = (offset + PAGE_SIZE < len(items)) or (page == 1 and isinstance(data.get("continue"), dict) and len(chunk) == PAGE_SIZE)
        return ComicPage(chunk, page, has_next, max(len(items), offset + len(chunk)))

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        kind, wtitle = self._split_id(comic_id)
        stop_if(cancel)
        cover = ""
        sub = "维基共享资源公版图册" if kind == "cat" else "维基共享资源公版图档"
        if kind == "file":
            urls = self._resolve_urls(comic_id, cancel)
            cover = urls[0] if urls else ""
        item = ComicItem(self.key, f"{kind}:{wtitle}", self._human_title(wtitle), cover, sub)
        desc = f"来自 Wikimedia Commons 公共领域馆藏（{wtitle}），免密钥在线高清直读。"
        return ComicDetail(item, desc, ("Wikimedia Commons",), ("公共领域", "公版漫画"), self.page_url(comic_id))

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        kind, wtitle = self._split_id(comic_id)
        urls = self._resolve_urls(f"{kind}:{wtitle}", cancel)
        ch = Chapter(f"{kind}:{wtitle}", f"{self._human_title(wtitle)} · 全册", "1", "", "Wikimedia Commons", len(urls))
        return ChapterPage([ch] if page == 1 else [], max(1, int(page)), False, 1)

    def _resolve_urls(self, chapter_id: str, cancel: Cancel) -> list[str]:
        kind, wtitle = self._split_id(chapter_id)
        norm_id = f"{kind}:{wtitle}"
        with self._lock:
            cached = self._pages_cache.get(norm_id)
        if cached is not None:
            return cached

        urls: list[str] = []
        mirrors_by_url: dict[str, list[str]] = {}
        if kind == "file":
            data = self._mw_api(
                [
                    ("action", "query"),
                    ("titles", wtitle),
                    ("prop", "imageinfo"),
                    ("iiprop", "url|mime"),
                    ("iiurlwidth", "1400"),
                ],
                cancel,
            )
            pages_map = (data.get("query") or {}).get("pages") if isinstance(data.get("query"), dict) else {}
            if isinstance(pages_map, dict):
                for row in pages_map.values():
                    if isinstance(row, dict):
                        u = self._extract_image_url(row, thumb=True)
                        if u:
                            urls.append(u)
                            full_u = self._extract_image_url(row, thumb=False)
                            if full_u and full_u != u:
                                mirrors_by_url[u] = [full_u]
        else:
            data = self._mw_api(
                [
                    ("action", "query"),
                    ("generator", "categorymembers"),
                    ("gcmtitle", wtitle),
                    ("gcmtype", "file"),
                    ("gcmlimit", "200"),
                    ("prop", "imageinfo"),
                    ("iiprop", "url|mime"),
                    ("iiurlwidth", "1400"),
                ],
                cancel,
            )
            pages_map = (data.get("query") or {}).get("pages") if isinstance(data.get("query"), dict) else {}
            if isinstance(pages_map, dict):
                rows = sorted(
                    (r for r in pages_map.values() if isinstance(r, dict)),
                    key=lambda r: natural_key(str(r.get("title") or "")),
                )
                for row in rows:
                    u = self._extract_image_url(row, thumb=True)
                    if u and u not in urls:
                        urls.append(u)
                        full_u = self._extract_image_url(row, thumb=False)
                        if full_u and full_u != u:
                            mirrors_by_url[u] = [full_u]

        if not urls:
            raise ComicError("该公版图册内没有可直接显示的位图页面", "external")

        urls = urls[:MAX_PAGES]
        with self._lock:
            self._pages_cache[norm_id] = urls
            self._pages_cache.move_to_end(norm_id)
            self._page_mirrors_cache[norm_id] = mirrors_by_url
            self._page_mirrors_cache.move_to_end(norm_id)
            while len(self._pages_cache) > 24:
                self._pages_cache.popitem(last=False)
            while len(self._page_mirrors_cache) > 24:
                self._page_mirrors_cache.popitem(last=False)
        return urls

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        urls = self._resolve_urls(chapter_id, cancel)
        return [PageRef(chapter_id, idx, f"p{idx + 1:04d}.jpg") for idx in range(len(urls))]

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        kind, wtitle = self._split_id(page.chapter_id)
        norm_id = f"{kind}:{wtitle}"
        urls = self._resolve_urls(page.chapter_id, cancel)
        if not 0 <= page.index < len(urls):
            raise ComicError("找不到这一页", "missing")
        primary = urls[page.index]
        with self._lock:
            mirrors = list(self._page_mirrors_cache.get(norm_id, {}).get(primary, ()))
        return self._fetch_checked_image(
            primary,
            cancel,
            referer=f"{self.SITE}/",
            pace=False,
            mirrors=mirrors,
            allowed_hosts=self.ALLOWED_IMG_HOSTS,
        )

    def cover(self, url: str, cancel: Cancel) -> bytes:
        checked = validate_public_comic_url(url, allow_http=False)
        host = (urlsplit(checked).hostname or "").lower()
        if host not in self.ALLOWED_IMG_HOSTS:
            raise ComicError("封面地址不属于 Wikimedia", "unsafe")
        return self._fetch_checked_image(
            checked,
            cancel,
            max_bytes=MAX_COVER_BYTES,
            referer=f"{self.SITE}/",
            pace=False,
            missing_text="没有封面",
        )


# =========================================================================== 7. OPDS 1.2 + PSE 远程漫库适配器 (opds_pse)


OPDS_PSE_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("catalog", "漫库主目录"),
    ("latest", "最新上架"),
    ("popular", "热门阅读"),
)

_ATOM_NS = "http://www.w3.org/2005/Atom"
_PSE_NS = "http://vaemendis.net/opds-pse/ns"
_PSE_STREAM_REL = "http://vaemendis.net/opds-pse/stream"
_OPDS_THUMB_REL = "http://opds-spec.org/image/thumbnail"
_OPDS_IMAGE_REL = "http://opds-spec.org/image"
_OPDS_NEW_REL = "http://opds-spec.org/sort/new"
_OPDS_POP_REL = "http://opds-spec.org/sort/popular"


@dataclass(frozen=True)
class _OpdsEntry:
    entry_id: str
    title: str
    summary: str
    authors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str
    web_url: str
    pse_template: str
    pse_count: int
    subfeed_url: str
    pse_mirrors: tuple[str, ...] = ()


@dataclass(frozen=True)
class _OpdsFeed:
    entries: list[_OpdsEntry]
    next_url: str = ""
    search_href: str = ""
    search_type: str = ""
    new_url: str = ""
    popular_url: str = ""


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _safe_parse_xml(raw: bytes) -> ET.Element:
    if _XML_UNSAFE_RE.search(raw[:16384]):
        raise ComicError("OPDS 目录包含不安全 XML 实体声明，已拒绝解析", "unsafe")
    try:
        return ET.fromstring(raw.decode("utf-8-sig", "replace"))
    except ET.ParseError as exc:
        raise ComicError("OPDS 目录 XML 格式无法解析", "unsupported") from exc


def expand_pse_template(template: str, page_index: int) -> str:
    """Expand an OPDS-PSE 1.1 page streaming URI template for 0-based ``page_index``."""
    low = template.lower()
    one_based = "zero_based=false" in low or "one_based=true" in low
    page_num = page_index + 1 if one_based else page_index
    expanded = template.replace("{pageNumber}", str(page_num))
    expanded = expanded.replace("{maxWidth}", "1600").replace("{maxHeight}", "2400")
    # Strip any remaining unhandled RFC 6570 optional query macro like {?maxWidth}
    expanded = re.sub(r"\{\?[^{}]*\}", "", expanded)
    return validate_public_comic_url(expanded, allow_http=True)


class OpdsPseComicSource(_OpenHttpMixin):
    """Standard OPDS 1.2 + Page Streaming Extension (Komga / Kavita / Codex / Ubooquity) comic source."""

    key = "opds_pse"
    title = "OPDS-PSE 漫库"
    online = True
    allow_http = True
    reading = "single"
    right_to_left = False

    def __init__(
        self,
        proxy_getter: Callable[[], str | None] = lambda: None,
        *,
        feed_url: str = "",
        **kwargs,
    ) -> None:
        super().__init__(proxy_getter, **kwargs)
        self.category = "catalog"
        self._feed_url = ""
        self._mirror_bases: tuple[str, ...] = ()
        self._entries_by_token: OrderedDict[str, _OpdsEntry] = OrderedDict()
        self._page_urls_by_key: dict[tuple[str, str, int], str] = {}
        self._search_template_cache: dict[str, str] = {}
        if feed_url.strip():
            self.set_feed_url(feed_url)

    @property
    def feed_url(self) -> str:
        return self._feed_url

    def set_mirror_bases(self, urls: Sequence[str]) -> tuple[str, ...]:
        """Configure SSRF-validated fallback origin bases for OPDS-PSE page streaming."""
        checked_list: list[str] = []
        for raw in urls:
            text = str(raw or "").strip()
            if not text:
                continue
            checked = validate_public_comic_url(text, allow_http=True)
            parts = urlsplit(checked)
            origin = f"{parts.scheme}://{parts.netloc}"
            if origin not in checked_list:
                checked_list.append(origin)
            if len(checked_list) >= PAGE_CDN_MAX_MIRRORS - 1:
                break
        with self._lock:
            self._mirror_bases = tuple(checked_list)
        return self._mirror_bases

    def set_feed_url(self, url: str) -> str:
        cleaned = str(url or "").strip()
        if not cleaned:
            with self._lock:
                self._feed_url = ""
                self._entries_by_token.clear()
                self._page_urls_by_key.clear()
                self._search_template_cache.clear()
            return ""
        checked = validate_public_comic_url(cleaned, allow_http=True)
        with self._lock:
            if checked != self._feed_url:
                self._feed_url = checked
                self._entries_by_token.clear()
                self._page_urls_by_key.clear()
                self._search_template_cache.clear()
        return checked

    def _remember_entry(self, entry: _OpdsEntry) -> str:
        raw_key = entry.pse_template or entry.subfeed_url or entry.entry_id
        token = _encode_token(raw_key)
        with self._lock:
            self._entries_by_token[token] = entry
            self._entries_by_token.move_to_end(token)
            while len(self._entries_by_token) > 512:
                self._entries_by_token.popitem(last=False)
        return token

    def _lookup_entry(self, token: str, cancel: Cancel) -> _OpdsEntry:
        with self._lock:
            found = self._entries_by_token.get(token)
        if found is not None:
            return found
        decoded = _decode_token(token)
        # If token encodes a direct PSE template ``pse|<count>|<template>`` or subfeed URL, reconstruct safely
        if decoded.startswith("pse|"):
            parts = decoded.split("|", 2)
            if len(parts) == 3 and parts[1].isdecimal():
                cnt = min(MAX_PAGES, max(1, int(parts[1])))
                tpl = validate_public_comic_url(parts[2], allow_http=True)
                return _OpdsEntry(decoded, "远程章节", "", (), (), "", "", tpl, cnt, "")
        checked = validate_public_comic_url(decoded, allow_http=True)
        if "{pageNumber}" in checked:
            return _OpdsEntry(checked, "远程章节", "", (), (), "", "", checked, 1, "")
        # Otherwise treat as a sub-feed URL
        _ = cancel
        return _OpdsEntry(checked, "远程系列", "", (), (), "", checked, "", 0, checked)

    def page_url(self, comic_id: str) -> str:
        with self._lock:
            found = self._entries_by_token.get(comic_id)
            base = self._feed_url
        if found is not None and found.web_url:
            return found.web_url
        if found is not None and found.subfeed_url:
            return found.subfeed_url
        return base

    def _parse_atom_feed(self, raw: bytes, base_url: str) -> _OpdsFeed:
        root = _safe_parse_xml(raw)
        if _local_tag(root.tag) != "feed":
            raise ComicError("远端返回的不是有效的 OPDS Atom 目录", "unsupported")

        next_url = ""
        search_href = ""
        search_type = ""
        new_url = ""
        popular_url = ""

        for child in root:
            if _local_tag(child.tag) != "link":
                continue
            rel = str(child.attrib.get("rel") or "").strip()
            href = str(child.attrib.get("href") or "").strip()
            ltype = str(child.attrib.get("type") or "").strip().lower()
            if not href:
                continue
            resolved = urljoin(base_url, href)
            if rel == "next":
                next_url = validate_public_comic_url(resolved, allow_http=True)
            elif rel == "search":
                if "{searchTerms}" in resolved:
                    validate_public_comic_url(resolved.replace("{searchTerms}", "test"), allow_http=True)
                    search_href, search_type = resolved, ltype
                else:
                    search_href = validate_public_comic_url(resolved, allow_http=True)
                    search_type = ltype
            elif rel == _OPDS_NEW_REL:
                new_url = validate_public_comic_url(resolved, allow_http=True)
            elif rel == _OPDS_POP_REL:
                popular_url = validate_public_comic_url(resolved, allow_http=True)

        entries: list[_OpdsEntry] = []
        for elem in root:
            if _local_tag(elem.tag) != "entry":
                continue
            entry_id = ""
            title = ""
            summary = ""
            authors: list[str] = []
            tags: list[str] = []
            cover_url = ""
            full_img_url = ""
            web_url = ""
            pse_template = ""
            pse_mirrors: list[str] = []
            pse_count = 0
            subfeed_url = ""

            for node in elem:
                lname = _local_tag(node.tag)
                if lname == "id":
                    entry_id = _clean_text(node.text or "", 300)
                elif lname == "title":
                    title = _clean_text(node.text or "", 200)
                elif lname in ("summary", "content") and not summary:
                    summary = _clean_text("".join(node.itertext()), 2000)
                elif lname == "author":
                    for sub in node:
                        if _local_tag(sub.tag) == "name":
                            a_name = _clean_text(sub.text or "", 80)
                            if a_name:
                                authors.append(a_name)
                elif lname == "category":
                    term = _clean_text(node.attrib.get("label") or node.attrib.get("term") or "", 40)
                    if term and term not in tags:
                        tags.append(term)
                elif lname == "link":
                    rel = str(node.attrib.get("rel") or "").strip()
                    href = str(node.attrib.get("href") or "").strip()
                    ltype = str(node.attrib.get("type") or "").strip().lower()
                    if not href:
                        continue
                    resolved = urljoin(base_url, href)
                    if rel == _PSE_STREAM_REL or "{pageNumber}" in resolved:
                        probe_url = resolved.replace("{pageNumber}", "0").replace("{maxWidth}", "1600").replace("{maxHeight}", "2400")
                        probe_url = re.sub(r"\{\?[^{}]*\}", "", probe_url)
                        validate_public_comic_url(probe_url, allow_http=True)
                        if not pse_template:
                            pse_template = resolved
                        elif resolved != pse_template and resolved not in pse_mirrors:
                            pse_mirrors.append(resolved)
                        raw_cnt = (
                            node.attrib.get(f"{{{_PSE_NS}}}count")
                            or node.attrib.get("pse:count")
                            or node.attrib.get("count")
                            or "0"
                        )
                        try:
                            parsed_cnt = min(MAX_PAGES, max(0, int(str(raw_cnt).strip())))
                            if parsed_cnt > pse_count:
                                pse_count = parsed_cnt
                        except ValueError:
                            pass
                    elif rel == _OPDS_THUMB_REL or (ltype.startswith("image/") and "thumbnail" in rel):
                        cover_url = validate_public_comic_url(resolved, allow_http=True)
                    elif rel == _OPDS_IMAGE_REL or (ltype.startswith("image/") and not full_img_url):
                        full_img_url = validate_public_comic_url(resolved, allow_http=True)
                    elif "application/atom+xml" in ltype or "application/opds+json" in ltype or rel in ("subsection", "collection"):
                        if rel not in ("self", "up", "start", "search"):
                            subfeed_url = validate_public_comic_url(resolved, allow_http=True)
                    elif rel == "alternate" and ("text/html" in ltype or not ltype):
                        try:
                            web_url = validate_public_comic_url(resolved, allow_http=True)
                        except ComicError:
                            pass

            if not pse_template and not subfeed_url:
                continue
            if pse_template and pse_count <= 0:
                pse_count = 1
            entries.append(
                _OpdsEntry(
                    entry_id=entry_id or title or pse_template or subfeed_url,
                    title=title or "未命名作品",
                    summary=summary,
                    authors=tuple(authors[:6]),
                    tags=tuple(tags[:12]),
                    cover_url=cover_url or full_img_url,
                    web_url=web_url,
                    pse_template=pse_template,
                    pse_count=pse_count,
                    subfeed_url=subfeed_url,
                    pse_mirrors=tuple(pse_mirrors[: PAGE_CDN_MAX_MIRRORS - 1]),
                )
            )

        return _OpdsFeed(
            entries=entries,
            next_url=next_url,
            search_href=search_href,
            search_type=search_type,
            new_url=new_url,
            popular_url=popular_url,
        )

    def _parse_opds2_json(self, raw: bytes, base_url: str) -> _OpdsFeed:
        try:
            doc = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, RecursionError) as exc:
            raise ComicError("OPDS 2.0 JSON 目录无法解析", "unsupported") from exc
        if not isinstance(doc, dict):
            raise ComicError("OPDS 2.0 目录结构无效", "unsupported")

        next_url = ""
        search_href = ""
        for lnk in doc.get("links") or []:
            if not isinstance(lnk, dict):
                continue
            rel = str(lnk.get("rel") or "").strip()
            href = str(lnk.get("href") or "").strip()
            if not href:
                continue
            resolved = urljoin(base_url, href)
            if rel == "next":
                next_url = validate_public_comic_url(resolved, allow_http=True)
            elif rel == "search":
                if "{searchTerms}" in resolved or "{query}" in resolved:
                    probe = resolved.replace("{searchTerms}", "a").replace("{query}", "a")
                    validate_public_comic_url(probe, allow_http=True)
                    search_href = resolved.replace("{query}", "{searchTerms}")

        entries: list[_OpdsEntry] = []
        for pub in [*(doc.get("publications") or []), *(doc.get("navigation") or [])]:
            if not isinstance(pub, dict):
                continue
            meta = pub.get("metadata") if isinstance(pub.get("metadata"), dict) else pub
            raw_title = meta.get("title")
            if isinstance(raw_title, dict):
                title = next((_clean_text(raw_title.get(k), 200) for k in (*CHINESE_LOCALES, "en") if raw_title.get(k)), "")
                title = title or next((_clean_text(v, 200) for v in raw_title.values() if v), "")
            else:
                title = _clean_text(raw_title, 200)
            desc = _clean_text(meta.get("description") or "", 2000)
            cover_url = ""
            for img in pub.get("images") or []:
                if isinstance(img, dict) and img.get("href"):
                    cover_url = validate_public_comic_url(urljoin(base_url, str(img["href"])), allow_http=True)
                    break
            pse_template = ""
            pse_count = 0
            subfeed_url = ""
            for lnk in pub.get("links") or []:
                if not isinstance(lnk, dict) or not lnk.get("href"):
                    continue
                href = urljoin(base_url, str(lnk["href"]))
                rel = str(lnk.get("rel") or "")
                ltype = str(lnk.get("type") or "").lower()
                if "{pageNumber}" in href or rel == _PSE_STREAM_REL:
                    probe = re.sub(r"\{\?[^{}]*\}", "", href.replace("{pageNumber}", "0").replace("{maxWidth}", "1600"))
                    validate_public_comic_url(probe, allow_http=True)
                    pse_template = href
                    props = lnk.get("properties") if isinstance(lnk.get("properties"), dict) else {}
                    pse_count = max(1, min(MAX_PAGES, int(props.get("numberOfPages") or meta.get("numberOfPages") or 1)))
                elif "opds+json" in ltype or "atom+xml" in ltype or not pse_template and pub in (doc.get("navigation") or []):
                    subfeed_url = validate_public_comic_url(href, allow_http=True)
            if pse_template or subfeed_url:
                entries.append(
                    _OpdsEntry(
                        entry_id=str(meta.get("identifier") or title or pse_template or subfeed_url),
                        title=title or "未命名作品",
                        summary=desc,
                        authors=(),
                        tags=(),
                        cover_url=cover_url,
                        web_url="",
                        pse_template=pse_template,
                        pse_count=pse_count,
                        subfeed_url=subfeed_url,
                    )
                )
        return _OpdsFeed(entries=entries, next_url=next_url, search_href=search_href)

    def _fetch_feed(self, url: str, cancel: Cancel) -> _OpdsFeed:
        status, headers, body, final_url = self._request(
            url,
            max_bytes=MAX_DOC_BYTES,
            cancel=cancel,
            accept="application/atom+xml,application/opds+json,application/xml,text/xml;q=0.9,*/*;q=0.5",
        )
        if status == 404:
            raise ComicError("OPDS 漫库目录不存在（404）", "missing")
        if status in (401, 403):
            raise ComicError("该 OPDS 漫库需要认证或拒绝匿名访问", "limited")
        if status != 200:
            raise ComicError(f"OPDS 漫库暂时不可用（{status}），可稍后重试", "network")
        ctype = headers.get("content-type", "").lower()
        stripped = body.lstrip()
        if "json" in ctype or stripped.startswith(b"{"):
            return self._parse_opds2_json(body, final_url)
        return self._parse_atom_feed(body, final_url)

    def _resolve_opensearch_template(self, desc_url: str, cancel: Cancel) -> str:
        with self._lock:
            known = self._search_template_cache.get(desc_url)
        if known:
            return known
        status, _headers, body, final_url = self._request(desc_url, max_bytes=512 << 10, cancel=cancel)
        if status != 200:
            return ""
        root = _safe_parse_xml(body)
        chosen = ""
        for node in root.iter():
            if _local_tag(node.tag).lower() == "url":
                tpl = str(node.attrib.get("template") or "").strip()
                utype = str(node.attrib.get("type") or "").lower()
                if "{searchTerms}" in tpl and ("atom+xml" in utype or "opds" in utype or not chosen):
                    resolved = urljoin(final_url, tpl)
                    probe = re.sub(r"\{[^{}]*\}", "test", resolved)
                    validate_public_comic_url(probe, allow_http=True)
                    chosen = resolved
                    if "atom+xml" in utype or "opds" in utype:
                        break
        if chosen:
            with self._lock:
                self._search_template_cache[desc_url] = chosen
        return chosen

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        base = self._feed_url
        if not base:
            return ComicPage([], 1, False, 0)

        page = max(1, int(page))
        q = _clean_text(query, 100).strip()
        scope_key = (base, self.category, q)

        target_url = ""
        if page > 1:
            with self._lock:
                target_url = self._page_urls_by_key.get((*scope_key[:2], page)) or self._page_urls_by_key.get((f"{base}?q={q}", self.category, page), "")

        local_filter = False
        if not target_url:
            root_feed = self._fetch_feed(base, cancel)
            if q:
                tpl = ""
                if root_feed.search_href:
                    if "{searchTerms}" in root_feed.search_href:
                        tpl = root_feed.search_href
                    else:
                        tpl = self._resolve_opensearch_template(root_feed.search_href, cancel)
                if tpl:
                    search_url = tpl.replace("{searchTerms}", quote_plus(q))
                    search_url = re.sub(r"\{[^{}]*\}", "", search_url)
                    feed = self._fetch_feed(validate_public_comic_url(search_url, allow_http=True), cancel)
                else:
                    feed = root_feed
                    local_filter = True
            elif self.category == "latest" and root_feed.new_url:
                feed = self._fetch_feed(root_feed.new_url, cancel)
            elif self.category == "popular" and root_feed.popular_url:
                feed = self._fetch_feed(root_feed.popular_url, cancel)
            else:
                feed = root_feed
        else:
            feed = self._fetch_feed(target_url, cancel)

        entries = feed.entries
        if local_filter and q:
            needle = q.casefold()
            entries = [
                e for e in entries
                if needle in e.title.casefold()
                or needle in e.summary.casefold()
                or any(needle in a.casefold() for a in e.authors)
            ]

        if feed.next_url and not local_filter:
            next_scope = (f"{base}?q={q}" if q else base, self.category, page + 1)
            with self._lock:
                self._page_urls_by_key[next_scope] = feed.next_url

        items: list[ComicItem] = []
        for entry in entries:
            tok = self._remember_entry(entry)
            sub = f"{entry.pse_count} 页 · 流式直读" if entry.pse_template else "系列目录"
            if entry.authors:
                sub = f"{entry.authors[0]} · {sub}"
            items.append(ComicItem(self.key, tok, entry.title, entry.cover_url, sub))

        has_next = bool(feed.next_url) and not local_filter
        total = (page * len(items) + (PAGE_SIZE if has_next else 0)) if items else 0
        return ComicPage(items, page, has_next, total)

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        entry = self._lookup_entry(comic_id, cancel)
        sub = f"{entry.pse_count} 页" if entry.pse_template else "OPDS 系列"
        item = ComicItem(self.key, comic_id, entry.title, entry.cover_url, sub)
        return ComicDetail(
            item,
            entry.summary or "来自 OPDS-PSE 远程书库的标准流式漫画。",
            entry.authors,
            entry.tags or ("OPDS-PSE",),
            self.page_url(comic_id),
        )

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        entry = self._lookup_entry(comic_id, cancel)
        page = max(1, int(page))
        if entry.pse_template and not entry.subfeed_url:
            ch_tok = _encode_token(f"pse|{entry.pse_count}|{entry.pse_template}")
            self._remember_entry(entry)
            with self._lock:
                self._entries_by_token[ch_tok] = entry
            ch = Chapter(ch_tok, entry.title, "1", "", "OPDS-PSE", entry.pse_count)
            return ChapterPage([ch] if page == 1 else [], page, False, 1)

        if not entry.subfeed_url:
            raise ComicError("该条目未提供 PSE 流式章节链接", "external")

        target_url = entry.subfeed_url
        if page > 1:
            with self._lock:
                target_url = self._page_urls_by_key.get((entry.subfeed_url, "chapters", page), "")
            if not target_url:
                return ChapterPage([], page, False, 0)

        sub_feed = self._fetch_feed(target_url, cancel)
        if sub_feed.next_url:
            with self._lock:
                self._page_urls_by_key[(entry.subfeed_url, "chapters", page + 1)] = sub_feed.next_url

        chapters: list[Chapter] = []
        for idx, sub_entry in enumerate(sub_feed.entries, 1 + (page - 1) * CHAPTER_PAGE_SIZE):
            if not sub_entry.pse_template:
                continue
            ch_tok = _encode_token(f"pse|{sub_entry.pse_count}|{sub_entry.pse_template}")
            with self._lock:
                self._entries_by_token[ch_tok] = sub_entry
                self._entries_by_token.move_to_end(ch_tok)
            chapters.append(
                Chapter(
                    ch_tok,
                    sub_entry.title,
                    str(idx),
                    "",
                    "、".join(sub_entry.authors[:2]),
                    sub_entry.pse_count,
                )
            )
        has_next = bool(sub_feed.next_url)
        total = len(chapters) + (page - 1) * CHAPTER_PAGE_SIZE + (CHAPTER_PAGE_SIZE if has_next else 0)
        return ChapterPage(chapters, page, has_next, total)

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        stop_if(cancel)
        entry = self._lookup_entry(chapter_id, cancel)
        if not entry.pse_template or entry.pse_count <= 0:
            raise ComicError("该章节不支持 OPDS-PSE 逐页流式传输", "external")
        # Validate expansion of page 0 upfront for immediate SSRF verification
        expand_pse_template(entry.pse_template, 0)
        count = min(MAX_PAGES, entry.pse_count)
        return [PageRef(chapter_id, idx, f"page_{idx:04d}") for idx in range(count)]

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        entry = self._lookup_entry(page.chapter_id, cancel)
        if not entry.pse_template or not (0 <= page.index < min(MAX_PAGES, entry.pse_count)):
            raise ComicError("找不到这一页", "missing")
        page_url = expand_pse_template(entry.pse_template, page.index)
        mirrors: list[str] = [expand_pse_template(tpl, page.index) for tpl in entry.pse_mirrors]
        with self._lock:
            mirror_bases = self._mirror_bases
        if mirror_bases:
            p_parts = urlsplit(page_url)
            rel_path = p_parts.path + (f"?{p_parts.query}" if p_parts.query else "")
            for base in mirror_bases:
                cand = f"{base.rstrip('/')}{rel_path}"
                if cand != page_url and cand not in mirrors:
                    mirrors.append(cand)
        return self._fetch_checked_image(page_url, cancel, pace=False, mirrors=mirrors)

    def cover(self, url: str, cancel: Cancel) -> bytes:
        checked = validate_public_comic_url(url, allow_http=True)
        return self._fetch_checked_image(
            checked,
            cancel,
            max_bytes=MAX_COVER_BYTES,
            pace=False,
            missing_text="没有封面",
        )


# =========================================================================== 8. Unified Registry & Metadata


def _webtoon_specs() -> OnlineSourceSpec:
    from .comic_webtoon import CATEGORIES as WT_CATS

    return OnlineSourceSpec(
        key="webtoon",
        title="WEBTOON 繁中",
        credit="官方免费作品，来自 WEBTOON 繁体中文",
        categories=tuple(WT_CATS),
    )


def _mangadex_specs() -> OnlineSourceSpec:
    from .comic_mangadex import CATEGORIES as MD_CATS

    return OnlineSourceSpec(
        key="mangadex",
        title="MangaDex 全球",
        credit="作品信息与图片来自 MangaDex，翻译来自各汉化组",
        categories=tuple(MD_CATS),
    )


def online_source_specs() -> tuple[OnlineSourceSpec, ...]:
    """Ordered descriptors for all 9 online comic sources in COZONE Studio v1.1.0."""
    return (
        _webtoon_specs(),
        _mangadex_specs(),
        OnlineSourceSpec(
            key="mangadex_zh",
            title="MangaDex 中文",
            credit="定向中文汉化专栏（简体/繁体），数据来自 MangaDex 公共接口",
            categories=MANGADEX_ZH_CATEGORIES,
        ),
        OnlineSourceSpec(
            key="archive_manga",
            title="Archive 日漫库",
            credit="馆藏来自 Internet Archive Manga Library（IIIF / BookReader 免解压直读）",
            categories=ARCHIVE_MANGA_CATEGORIES,
        ),
        OnlineSourceSpec(
            key="archive_comics",
            title="Archive 欧美漫",
            credit="馆藏来自 Internet Archive Classic & Indie Comics 公共数字馆藏",
            categories=ARCHIVE_COMICS_CATEGORIES,
        ),
        OnlineSourceSpec(
            key="peppercarrot",
            title="小辣椒与胡萝卜",
            credit="开源全彩奇幻漫画 Pepper&Carrot，作者 David Revoy（CC-BY 4.0）",
            categories=PEPPERCARROT_CATEGORIES,
        ),
        OnlineSourceSpec(
            key="xkcd",
            title="xkcd 极客条漫",
            credit="来自 xkcd.com 官方 JSON 接口，作者 Randall Munroe（CC BY-NC 2.5）",
            categories=XKCD_CATEGORIES,
        ),
        OnlineSourceSpec(
            key="wikimedia_comics",
            title="维基公版漫画",
            credit="公共领域漫画与古典绘卷，来自 Wikimedia Commons MediaWiki 接口",
            categories=WIKIMEDIA_CATEGORIES,
        ),
        OnlineSourceSpec(
            key="opds_pse",
            title="OPDS-PSE 漫库",
            credit="标准 OPDS 1.2 PSE 远程流式漫库（兼容 Komga / Kavita / Codex 公开目录）",
            categories=OPDS_PSE_CATEGORIES,
            allow_custom_url=True,
        ),
    )


def build_open_comic_sources(
    proxy_getter: Callable[[], str | None] = lambda: None,
    *,
    opds_url: str = "",
    http: Callable | None = None,
) -> dict[str, object]:
    """Instantiate the 7 new open comic sources without performing any network I/O."""
    kw = {"http": http} if http is not None else {}
    safe_opds = ""
    if opds_url.strip():
        try:
            safe_opds = validate_public_comic_url(opds_url.strip(), allow_http=True)
        except ComicError:
            safe_opds = ""
    return {
        "mangadex_zh": MangaDexZhSource(proxy_getter, **kw),
        "archive_manga": ArchiveMangaSource(proxy_getter, **kw),
        "archive_comics": ArchiveComicsSource(proxy_getter, **kw),
        "peppercarrot": PepperCarrotSource(proxy_getter, **kw),
        "xkcd": XkcdSource(proxy_getter, **kw),
        "wikimedia_comics": WikimediaComicsSource(proxy_getter, **kw),
        "opds_pse": OpdsPseComicSource(proxy_getter, feed_url=safe_opds, **kw),
    }
