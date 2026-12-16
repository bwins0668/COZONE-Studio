"""User-authorized CNHiFi (www.cnhifi.com / hr.cnhifi.net / hires.cnhifi.net) VIP session & public mirror helpers.

Security & Anti-Risk-Control design ("避免安全风控"):
1. Plaintext phone/password is used ONLY in RAM during a single login POST and never
   written to disk, logs, exceptions, or diagnostics bundles. Only masked phone ID
   and site-issued session cookies are persisted under Windows DPAPI.
2. Strict serial pacing lock: max 1 concurrent HTTP request, >=2.5s + jitter cooldown
   between live requests, bounded TTL RAM cache for search/detail pages, and zero
   background batch prefetching.
3. Daily soft request budget + automatic 30-minute circuit breaker on 403/429/WAF/
   blacklist warnings, refusing retries until cooldown expires or user resets.
4. Official multi-mirror cookie preservation: session cookies (``acc``, ``uid``,
   ``PHPSESSID``, etc.) are preserved across all verified CNHiFi mirrors
   (``www.cnhifi.com`` <-> ``hr.cnhifi.net`` <-> ``hires.cnhifi.net``) and never
   leaked to third-party or broken-SSL alias hosts.
"""
from __future__ import annotations

from collections import OrderedDict
from .legacy_names import legacy_schema
from datetime import date
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
import ipaddress
import json
import logging
import math
from pathlib import Path
import random
import re
import socket
import threading
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit

from . import media_transport as T

_log = logging.getLogger("cozone.cnhifi_account")

ORIGIN = "https://hires.cnhifi.net"
HOST = "hires.cnhifi.net"
PUBLIC_ORIGIN = "https://www.cnhifi.com"
MIRROR_ORIGINS: tuple[str, ...] = (
    "https://www.cnhifi.com",
    "https://hr.cnhifi.net",
    "https://hires.cnhifi.net",
)
DISPLAY_NAME = "CNHiFi 母带库 (cnhifi.com / hr.cnhifi.net)"
ALIAS_HOSTS: tuple[str, ...] = (
    "www.cnhifi.com",
    "cnhifi.com",
    "hr.cnhifi.net",
    "hires.cnhifi.net",
    "cnhifi.net",
    "www.cnhifi.net",
    "cnhires.com",
    "www.cnhires.com",
)
OFFICIAL_HOSTS: tuple[str, ...] = (
    "www.cnhifi.com",
    "cnhifi.com",
    "hr.cnhifi.net",
    "hires.cnhifi.net",
    "cnhifi.net",
    "www.cnhifi.net",
)
_OFFICIAL_HOST_SET = frozenset(OFFICIAL_HOSTS)
_ALIAS_HOST_SET = frozenset(ALIAS_HOSTS)
LOGIN_URL = ORIGIN + "/user/?action=login"
USER_URL = ORIGIN + "/user/?action=user"
MAX_COOKIES = 48
MAX_STATE_SECONDS = 30 * 86400
MIRROR_PROBE_TTL = 600.0
PUBLIC_CACHE_TTL = 180.0
PUBLIC_SHOW_CACHE_TTL = 300.0
MAX_PUBLIC_CACHE = 48

SCHEMA = "cozone.cnhifi-account.v1"
STORE_FILENAME = "cnhifi_account.bin"

DEFAULT_MIN_INTERVAL = 2.5
DEFAULT_JITTER = 0.6
DEFAULT_MAX_DAILY = 180
DEFAULT_RISK_COOLDOWN = 30 * 60.0
SEARCH_CACHE_TTL = 300.0
SHOW_CACHE_TTL = 900.0
MAX_SEARCH_CACHE = 24
MAX_SHOW_CACHE = 64

_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_PHONE = re.compile(r"1[3-9]\d{9}\Z")
_ITEM_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_BROWSE_CAT = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
_COOKIE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_AUTH_COOKIES = frozenset(("acc", "uid"))
_STATE_KEYS = frozenset(("name", "value", "expires"))
_VIP_RE = re.compile(r"会员级别[:：]?\s*(?:<[^>]+>\s*)*([^<\r\n]{2,24})", re.I)
MAX_PERSISTED_COOLDOWN = 24 * 3600.0

# Module-wide anti-risk-control pacing: login workers and active_account() build separate instances,
# so the 'one live request at a time + >=2.5s spacing' contract must live at module scope.
_IO_LOCK = threading.Lock()
_LAST_IO_AT = 0.0
# One writer at a time for the DPAPI store; a stale instance must not clobber a newer login.
_STORE_LOCK = threading.RLock()
_MIRROR_LOCK = threading.Lock()
_ACTIVE_MIRROR: str = ""
_ACTIVE_MIRROR_AT: float = 0.0
_PUBLIC_CACHE_LOCK = threading.Lock()
_PUBLIC_CACHE: OrderedDict[str, tuple[float, T.MetadataResponse]] = OrderedDict()


def _reset_pacing_state() -> None:
    """Test hook: forget the module-wide last-request timestamp (no live request may run)."""
    global _LAST_IO_AT
    _LAST_IO_AT = 0.0


def reset_mirror_cache() -> None:
    """Clear cached active mirror probe & public HTML RAM cache."""
    global _ACTIVE_MIRROR, _ACTIVE_MIRROR_AT
    with _MIRROR_LOCK:
        _ACTIVE_MIRROR = ""
        _ACTIVE_MIRROR_AT = 0.0
    with _PUBLIC_CACHE_LOCK:
        _PUBLIC_CACHE.clear()


def _extract_clean_hostname(host_or_url: str) -> str:
    raw = str(host_or_url or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        try:
            return (urlsplit(raw).hostname or "").strip().lower()
        except ValueError:
            return ""
    raw = raw.lstrip(".")
    if not raw:
        return ""
    if "/" in raw or ":" in raw or "?" in raw or "#" in raw:
        try:
            return (urlsplit("https://" + raw).hostname or "").strip().lower()
        except ValueError:
            return ""
    return raw


def is_cnhifi_official_host(hostname: str) -> bool:
    """Return True if ``hostname`` (or full URL) is an official CNHiFi mirror host eligible for cookies.

    Matches ``www.cnhifi.com``, ``cnhifi.com``, ``hr.cnhifi.net``, ``hires.cnhifi.net``,
    ``cnhifi.net``, and ``www.cnhifi.net`` (including cookie domain strings such as
    ``.cnhifi.net`` / ``.cnhifi.com``). Legacy ``cnhires.com`` aliases with mismatched
    TLS certificates return False so VIP cookies are never sent there.
    """
    host = _extract_clean_hostname(hostname)
    return bool(host) and host in _OFFICIAL_HOST_SET


def is_cnhifi_alias_host(hostname: str) -> bool:
    """Return True if ``hostname`` (or URL) matches any known CNHiFi or legacy CNHiRes alias."""
    host = _extract_clean_hostname(hostname)
    return bool(host) and host in _ALIAS_HOST_SET


def _normalize_official_origin(origin_or_url: str) -> str:
    raw = str(origin_or_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    try:
        sp = urlsplit(raw)
    except ValueError:
        return ""
    host = (sp.hostname or "").lower()
    if sp.scheme.lower() not in ("http", "https") or not is_cnhifi_official_host(host):
        return ""
    if host == "cnhifi.com":
        host = "www.cnhifi.com"
    return f"https://{host}"


def _resolve_public_ips(host: str) -> None:
    """Verify ``host`` resolves only to global/public IP addresses (SSRF guard)."""
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not infos:
        raise CnhifiAccountError("CNHiFi 镜像域名解析失败", code="network")
    for _fam, _st, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if not ip_obj.is_global or ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local:
            raise CnhifiAccountError("拒绝访问非公网地址", code="ssrf_blocked")


def _build_public_url(origin: str, endpoint: str, params: dict) -> str:
    """Build a validated public CNHiFi URL for browse/search/show on ``origin``."""
    base = _normalize_official_origin(origin)
    _need(bool(base), "CNHiFi 镜像地址无效")
    if endpoint == "browse":
        _spec("browse", params, origin=base)
        cat = str(params.get("cat") or params.get("category") or "").strip().lower()
        page_raw = params.get("page")
        page = int(page_raw) if isinstance(page_raw, int) else (int(str(page_raw).strip()) if str(page_raw or "").strip().isdigit() else 1)
        if base == PUBLIC_ORIGIN and cat in ("hires", "hires24", "24bit"):
            return f"{base}/hires/" + (f"?page={page}" if page > 1 else "")
        if base == PUBLIC_ORIGIN and cat in ("dsd", "wav", "master"):
            return f"{base}/class/" + (f"?page={page}" if page > 1 else "")
        if base == PUBLIC_ORIGIN and cat in ("free", "audition"):
            return f"{base}/free-audition/" + (f"?page={page}" if page > 1 else "")
        if base == PUBLIC_ORIGIN and cat in ("classical", "古典"):
            return f"{base}/hires/?keyworks={quote('古典乐')}"
        if base == PUBLIC_ORIGIN and cat in ("jazz", "爵士"):
            return f"{base}/hires/?keyworks={quote('爵士乐')}"
        if base == PUBLIC_ORIGIN and cat in ("pop", "mandopop", "流行"):
            return f"{base}/hires/?keyworks={quote('流行乐')}"
        if base == PUBLIC_ORIGIN and cat in ("global", "欧美"):
            return f"{base}/class/?ID={quote('欧美')}"
        url, _m, _b = _spec("browse", params, origin=base)
        return url
    url, _m, _b = _spec(endpoint, params, origin=base)
    return url


def _safe_public_get(
    sess,
    start_url: str,
    headers: dict[str, str],
    *,
    timeout: float,
    max_bytes: int,
    cancel=None,
    deadline: float | None = None,
    proxy: str | None = None,
) -> tuple[str, int, dict[str, str], bytes]:
    """Perform a redirect-validated HTTPS GET strictly across official CNHiFi hosts."""
    current = start_url
    for _hop in range(6):
        if deadline is not None:
            T._check(cancel, deadline)
        sp = urlsplit(current)
        host = (sp.hostname or "").lower()
        if sp.scheme.lower() != "https" or not is_cnhifi_official_host(host):
            raise CnhifiAccountError("CNHiFi 公开页面重定向至非官方域名", code="invalid_redirect")
        if not proxy:
            _resolve_public_ips(host)
        rem = timeout if deadline is None else max(0.5, min(timeout, deadline - time.monotonic()))
        hop_headers = dict(headers)
        hop_headers["Referer"] = f"https://{host}/"
        r = sess.get(current, headers=hop_headers, timeout=rem, allow_redirects=False, stream=True)
        try:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = str(r.headers.get("Location") or "").strip()
                if not loc:
                    raise CnhifiAccountError("CNHiFi 重定向缺少目标地址", code="invalid_redirect")
                next_url = urljoin(current, loc)
                next_sp = urlsplit(next_url)
                if next_sp.scheme.lower() != "https" or not is_cnhifi_official_host(next_sp.hostname or ""):
                    raise CnhifiAccountError("CNHiFi 公开页面重定向至非官方域名", code="invalid_redirect")
                current = next_url
                continue
            chunks: list[bytes] = []
            total = 0
            for chunk in r.iter_content(chunk_size=16384):
                if deadline is not None:
                    T._check(cancel, deadline)
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    if max_bytes <= 65536:
                        chunks.append(chunk[: max(0, max_bytes - (total - len(chunk)))])
                        break
                    raise CnhifiAccountError("CNHiFi 页面体积超过限制", code="oversize")
                chunks.append(chunk)
            return current, int(r.status_code), dict(r.headers), b"".join(chunks)
        finally:
            r.close()
    raise CnhifiAccountError("CNHiFi 公开页面重定向次数过多", code="invalid_redirect")


def _probe_single_mirror(mirror: str, *, timeout: float = 5.0, proxy: str | None = None) -> tuple[bool, str, bool]:
    """Return ``(ok, final_origin, is_public_catalog)`` for one official CNHiFi mirror."""
    import requests

    norm = _normalize_official_origin(mirror)
    if not norm:
        return False, "", False
    sess = requests.Session()
    sess.trust_env = False
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    headers = {
        "User-Agent": _AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": norm + "/",
    }
    try:
        final_url, status, _hdrs, head_bytes = _safe_public_get(
            sess,
            norm + "/",
            headers,
            timeout=max(1.0, min(float(timeout), 10.0)),
            max_bytes=32768,
            proxy=proxy,
        )
        final_sp = urlsplit(final_url)
        final_host = (final_sp.hostname or "").lower()
        safety = inspect_response_safety(head_bytes, final_url, endpoint="browse")
        if safety in ("rate_limit", "captcha"):
            return False, "", False
        final_origin = f"https://{final_host}"
        is_public = status == 200 and safety != "logged_out" and ("/user/" not in final_sp.path.lower())
        return status == 200, final_origin, is_public
    finally:
        sess.close()


def probe_active_mirror(
    *,
    mirrors: tuple[str, ...] = MIRROR_ORIGINS,
    probe_fn=None,
    timeout: float = 5.0,
    proxy: str | None = None,
    force: bool = False,
    now=None,
) -> str:
    """Probe official CNHiFi mirrors in priority order and return the active live origin.

    Priority order: ``("https://www.cnhifi.com", "https://hr.cnhifi.net", "https://hires.cnhifi.net")``.
    Caches default live probes for ``MIRROR_PROBE_TTL`` seconds; falls back safely to the first
    valid mirror when offline.
    """
    global _ACTIVE_MIRROR, _ACTIVE_MIRROR_AT
    now_ts = time.monotonic() if now is None else float(now())
    valid_mirrors = tuple(m for m in (_normalize_official_origin(x) for x in mirrors) if m)
    if not valid_mirrors:
        return PUBLIC_ORIGIN

    if probe_fn is None and not force:
        with _MIRROR_LOCK:
            if _ACTIVE_MIRROR and _ACTIVE_MIRROR in valid_mirrors and (now_ts - _ACTIVE_MIRROR_AT) < MIRROR_PROBE_TTL:
                return _ACTIVE_MIRROR

    fallback_live = ""
    for mirror in valid_mirrors:
        try:
            if probe_fn is not None:
                res = probe_fn(mirror)
                if res is True:
                    return mirror
                if isinstance(res, str):
                    cand = _normalize_official_origin(res)
                    if cand:
                        return cand
                elif isinstance(res, dict):
                    status = int(res.get("status", res.get("status_code", 0)) or 0)
                    ok = bool(res.get("ok")) or status in (200, 301, 302, 303, 307, 308)
                    if ok:
                        cand = _normalize_official_origin(str(res.get("url") or mirror)) or mirror
                        return cand
                elif res is not None and not isinstance(res, bool):
                    status = int(getattr(res, "status", getattr(res, "status_code", 0)) or 0)
                    if status in (200, 301, 302, 303, 307, 308):
                        cand = _normalize_official_origin(str(getattr(res, "url", "") or mirror)) or mirror
                        return cand
            else:
                ok, final_origin, is_public = _probe_single_mirror(mirror, timeout=timeout, proxy=proxy)
                if ok and is_public and final_origin:
                    with _MIRROR_LOCK:
                        _ACTIVE_MIRROR = final_origin
                        _ACTIVE_MIRROR_AT = now_ts
                    return final_origin
                if ok and final_origin and not fallback_live:
                    fallback_live = final_origin
        except (OSError, ValueError, RuntimeError, T.MediaTransportError, CnhifiAccountError):
            continue
        except Exception as exc:  # noqa: BLE001
            # Do not swallow pytest AssertionError network guards in tests
            if isinstance(exc, AssertionError):
                raise
            continue

    if fallback_live:
        if probe_fn is None:
            with _MIRROR_LOCK:
                _ACTIVE_MIRROR = fallback_live
                _ACTIVE_MIRROR_AT = now_ts
        return fallback_live
    return valid_mirrors[0]


def fetch_public_cnhifi_page(
    endpoint: str,
    params: dict | None = None,
    *,
    mirrors: tuple[str, ...] = MIRROR_ORIGINS,
    cancel=None,
    timeout: float = 12.0,
    proxy: str | None = None,
    use_cache: bool = True,
    http_get=None,
) -> T.MetadataResponse:
    """Fetch a public CNHiFi browse/search/show HTML page without requiring VIP cookies.

    Tries live official mirrors in order (``https://www.cnhifi.com`` first, then
    ``https://hr.cnhifi.net`` and ``https://hires.cnhifi.net``), enforcing strict official-host
    and public-IP SSRF validation, bounded 1 MiB body size, and short TTL RAM caching.
    """
    import requests

    params = {} if params is None else dict(params)
    if endpoint not in ("browse", "search", "show"):
        raise CnhifiAccountError("公开浏览仅支持 browse/search/show 接口")
    _spec(endpoint, params, origin=PUBLIC_ORIGIN)

    valid_mirrors = tuple(m for m in (_normalize_official_origin(x) for x in mirrors) if m) or MIRROR_ORIGINS
    cache_key = json.dumps([endpoint, sorted(params.items()), list(valid_mirrors)], ensure_ascii=False)
    ttl = PUBLIC_SHOW_CACHE_TTL if endpoint == "show" else PUBLIC_CACHE_TTL
    now_m = time.monotonic()
    if use_cache and http_get is None:
        with _PUBLIC_CACHE_LOCK:
            hit = _PUBLIC_CACHE.get(cache_key)
            if hit is not None and (now_m - hit[0]) < ttl:
                _PUBLIC_CACHE.move_to_end(cache_key)
                return hit[1]

    deadline = now_m + T._timeout(timeout, 60)
    last_err: Exception | None = None
    saw_logged_out = False

    for mirror in valid_mirrors:
        T._check(cancel, deadline)
        target_url = _build_public_url(mirror, endpoint, params)
        target_host = (urlsplit(target_url).hostname or "").lower()
        if not is_cnhifi_official_host(target_host):
            continue
        headers = {
            "User-Agent": _AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": f"{mirror}/search/" if endpoint == "show" else f"{mirror}/",
        }
        try:
            if http_get is not None:
                raw_resp = http_get(target_url, headers=headers, timeout=max(1.0, deadline - time.monotonic()))
                if isinstance(raw_resp, T.MetadataResponse):
                    resp_obj = raw_resp
                else:
                    r_url = str(getattr(raw_resp, "url", "") or target_url)
                    r_body = getattr(raw_resp, "body", None)
                    if r_body is None:
                        r_body = getattr(raw_resp, "content", b"")
                    if isinstance(r_body, str):
                        r_body = r_body.encode("utf-8", "replace")
                    r_status = int(getattr(raw_resp, "status", getattr(raw_resp, "status_code", 200)) or 200)
                    r_headers = dict(getattr(raw_resp, "headers", {}) or {})
                    r_ct = str(getattr(raw_resp, "content_type", "") or r_headers.get("Content-Type", "text/html"))
                    resp_obj = T.MetadataResponse(r_url, bytes(r_body), r_ct, r_status, r_headers, False, len(r_body))
            else:
                sess = requests.Session()
                sess.trust_env = False
                if proxy:
                    sess.proxies = {"http": proxy, "https": proxy}
                try:
                    final_url, status, r_headers, body = _safe_public_get(
                        sess,
                        target_url,
                        headers,
                        timeout=12.0,
                        max_bytes=1024 * 1024,
                        cancel=cancel,
                        deadline=deadline,
                        proxy=proxy,
                    )
                    if status in (403, 429):
                        raise CnhifiAccountError("CNHiFi 公开访问触发频率限制，请稍后重试。", code="rate_limit")
                    ct = str(r_headers.get("Content-Type", "text/html"))
                    resp_obj = T.MetadataResponse(final_url, body, ct, status, r_headers, False, len(body))
                finally:
                    sess.close()

            final_sp = urlsplit(resp_obj.url)
            if final_sp.scheme.lower() != "https" or not is_cnhifi_official_host(final_sp.hostname or ""):
                raise CnhifiAccountError("CNHiFi 公开页面重定向至非官方域名", code="invalid_redirect")
            safety = inspect_response_safety(resp_obj.body, resp_obj.url, endpoint=endpoint)
            if safety in ("rate_limit", "captcha"):
                raise CnhifiAccountError("检测到 CNHiFi 安全验证或频率保护，请稍后重试。", code=safety)
            if safety == "logged_out":
                saw_logged_out = True
                continue
            if resp_obj.status != 200:
                last_err = CnhifiAccountError(f"CNHiFi 镜像返回状态 {resp_obj.status}", code="http_error")
                continue

            if use_cache and http_get is None:
                with _PUBLIC_CACHE_LOCK:
                    _PUBLIC_CACHE[cache_key] = (time.monotonic(), resp_obj)
                    _PUBLIC_CACHE.move_to_end(cache_key)
                    while len(_PUBLIC_CACHE) > MAX_PUBLIC_CACHE:
                        _PUBLIC_CACHE.popitem(last=False)
            return resp_obj
        except CnhifiAccountError as exc:
            if exc.code in ("rate_limit", "captcha", "invalid_redirect", "ssrf_blocked"):
                raise
            last_err = exc
            continue
        except T.MediaCancelled:
            raise
        except (requests.RequestException, OSError, T.MediaTransportError) as exc:
            last_err = exc
            continue

    if saw_logged_out and last_err is None:
        raise CnhifiAccountError("该镜像当前需要登录 CNHiFi 账号访问。", code="logged_out")
    if isinstance(last_err, CnhifiAccountError):
        raise last_err
    raise CnhifiAccountError(f"暂时无法连接 CNHiFi 官网镜像：{last_err or '网络不可用'}", code="network")


def _disk_key_of(path: Path) -> tuple[int, int] | None:
    """File identity used to detect a store changed by another instance since our last read/write."""
    try:
        stat = path.stat()
    except (OSError, ValueError):
        return None
    return (stat.st_mtime_ns, stat.st_size)


class CnhifiAccountError(T.MediaTransportError):
    """A CNHiFi account or risk-control error; messages never leak raw credentials."""

    def __init__(self, message: str, *, code: str = "error"):
        super().__init__(message)
        self.code = code


def _need(condition: bool, message: str = "CNHiFi 会话策略无效", *, code: str = "error") -> None:
    if not condition:
        raise CnhifiAccountError(message, code=code)


def mask_phone(phone: str) -> str:
    raw = str(phone or "").strip()
    if _PHONE.fullmatch(raw):
        return f"{raw[:3]}****{raw[-4:]}"
    if len(raw) >= 4:
        return f"{raw[:2]}****{raw[-2:]}"
    return "VIP 账号" if raw else ""


def _canonical_target_host(host: str) -> str:
    low = host.lower()
    if low in ("www.cnhifi.com", "cnhifi.com"):
        return "www.cnhifi.com"
    if low == "hr.cnhifi.net":
        return "hr.cnhifi.net"
    if low == "hires.cnhifi.net":
        return "hires.cnhifi.net"
    # Legacy aliases (cnhires.com, www.cnhires.com, cnhifi.net, www.cnhifi.net) preserve HOST
    return HOST


def _clean_cnhifi_path(path: str) -> str:
    if not path:
        return ""
    cleaned = re.sub(r"^/\./+", "/", path)
    if cleaned.startswith("./"):
        cleaned = "/" + cleaned[2:]
    return cleaned


def canonicalize_cnhires_url(url_or_host: str, *, origin: str | None = None) -> str:
    """Canonicalize CNHiFi / CNHiRes URLs and relative ``./show/?id=...`` links cleanly.

    - Preserves live official mirror hosts (``www.cnhifi.com``, ``hr.cnhifi.net``, ``hires.cnhifi.net``)
      and upgrades ``cnhifi.com`` -> ``www.cnhifi.com`` over HTTPS.
    - Maps legacy ``cnhires.com`` / ``www.cnhires.com`` aliases to ``https://hires.cnhifi.net`` to solve
      their SSL hostname mismatch while preserving path, query, and fragment.
    - Resolves relative ``./show/?id=...``, ``/show/?id=...``, and ``show/?id=...`` album links against
      ``origin`` (defaulting to ``https://www.cnhifi.com``).
    - Non-CNHiFi URLs are returned stripped and unchanged.
    """
    raw = str(url_or_host or "").strip()
    if not raw:
        return ""
    if raw.startswith(("./show/", "/show/", "show/?", "./show?", "/show?")):
        base = _normalize_official_origin(origin or "") or PUBLIC_ORIGIN
        joined = urljoin(base.rstrip("/") + "/", raw)
        try:
            sp = urlsplit(joined)
        except ValueError:
            return raw
        return urlunsplit(("https", (sp.hostname or "www.cnhifi.com").lower(), _clean_cnhifi_path(sp.path or ""), sp.query, sp.fragment))
    if "://" not in raw:
        # Handle bare host or host/path (e.g. "cnhires.com", "www.cnhifi.com/show/?id=123")
        candidate = "https://" + raw.lstrip("/")
        try:
            sp = urlsplit(candidate)
        except ValueError:
            return raw
        host = (sp.hostname or "").lower()
        if host in _ALIAS_HOST_SET:
            path = _clean_cnhifi_path(sp.path or "")
            if path == "/" and not sp.query and not sp.fragment and "/" not in raw:
                path = ""
            return urlunsplit(("https", _canonical_target_host(host), path, sp.query, sp.fragment))
        return raw
    try:
        sp = urlsplit(raw)
    except ValueError:
        return raw
    if sp.scheme.lower() not in ("http", "https"):
        return raw
    host = (sp.hostname or "").lower()
    if host not in _ALIAS_HOST_SET:
        return raw
    return urlunsplit(("https", _canonical_target_host(host), _clean_cnhifi_path(sp.path or ""), sp.query, sp.fragment))


def _bounded_text(value: object, maximum: int) -> str:
    _need(
        isinstance(value, str)
        and 0 < len(value) <= maximum
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )
    return value  # type: ignore[return-value]


def _valid_cookie_value(value: object) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return False
    return not any(ord(c) < 32 or ord(c) >= 127 or c in ";\r\n" for c in value)


def _spec(endpoint: str, params: dict, *, origin: str | None = None) -> tuple[str, str, bytes | None]:
    """Pure exact endpoint/form schema; re-validated independently inside worker."""
    _need(isinstance(endpoint, str) and isinstance(params, dict) and all(isinstance(k, str) for k in params))
    if origin is None or origin == "":
        base_origin = ORIGIN
    else:
        sp_o = urlsplit(str(origin).strip())
        o_host = (sp_o.hostname or "").lower()
        _need(
            sp_o.scheme.lower() == "https"
            and is_cnhifi_official_host(o_host)
            and (sp_o.path or "") in ("", "/")
            and not sp_o.query
            and not sp_o.fragment,
            "CNHiFi 接口域名不受信任",
        )
        base_origin = f"https://{o_host}"
    login_url = f"{base_origin}/user/?action=login"
    user_url = f"{base_origin}/user/?action=user"
    if endpoint == "login_page":
        _need(not params)
        return login_url, "GET", None
    if endpoint == "login":
        _need(set(params) <= {"phone", "password", "remember"} and {"phone", "password"} <= set(params))
        phone = _bounded_text(params["phone"], 32).strip()
        password = _bounded_text(params["password"], 256)
        _need(_PHONE.fullmatch(phone) is not None, "请输入有效的 11 位手机号码", code="invalid_input")
        form = {
            "user_login": phone,
            "user_pass": password,
            "remember": "1" if params.get("remember", True) else "0",
        }
        body = urlencode(form).encode("utf-8")
        _need(len(body) <= 1024)
        return login_url, "POST", body
    if endpoint == "user":
        _need(not params)
        return user_url, "GET", None
    if endpoint == "search":
        _need(set(params) <= {"key"})
        query = _bounded_text(params.get("key", ""), 160).strip()
        _need(bool(query), "请输入搜索关键词", code="invalid_input")
        url = f"{base_origin}/search/?key={quote(query)}"
        _need(len(url) <= 2048)
        return url, "GET", None
    if endpoint == "show":
        _need(set(params) == {"id"})
        item_id = _bounded_text(params["id"], 64).strip()
        _need(_ITEM_ID.fullmatch(item_id) is not None, "CNHiFi 专辑编号无效")
        return f"{base_origin}/show/?id={item_id}", "GET", None
    if endpoint == "browse":
        _need(set(params) <= {"category", "cat", "page"})
        raw_cat = params.get("cat")
        if raw_cat is None or raw_cat == "":
            raw_cat = params.get("category")
        cat = ""
        if raw_cat is not None and raw_cat != "":
            if isinstance(raw_cat, int) and not isinstance(raw_cat, bool):
                _need(0 <= raw_cat <= 999999, "CNHiFi 分类参数无效", code="invalid_input")
                cat = str(raw_cat)
            else:
                cat = _bounded_text(raw_cat, 32).strip()
                _need(_BROWSE_CAT.fullmatch(cat) is not None, "CNHiFi 分类参数无效", code="invalid_input")
        page: int | None = None
        if "page" in params and params["page"] is not None and params["page"] != "":
            raw_page = params["page"]
            if isinstance(raw_page, bool):
                raise CnhifiAccountError("CNHiFi 页码参数无效", code="invalid_input")
            if isinstance(raw_page, int):
                page = raw_page
            elif isinstance(raw_page, str) and raw_page.strip().isdigit():
                page = int(raw_page.strip())
            else:
                raise CnhifiAccountError("CNHiFi 页码参数无效", code="invalid_input")
            _need(1 <= page <= 999, "CNHiFi 页码超出范围", code="invalid_input")
        query_items: list[tuple[str, str]] = []
        if cat and cat.lower() not in ("latest", "home", "index", "all"):
            query_items.append(("cat", cat))
        if page is not None and page > 1:
            query_items.append(("page", str(page)))
        url = f"{base_origin}/?{urlencode(query_items)}" if query_items else f"{base_origin}/"
        _need(len(url) <= 2048)
        return url, "GET", None
    raise CnhifiAccountError("不支持的 CNHiFi 接口端点")


def _state(value, *, now: float | None = None) -> list[dict]:
    now_ts = time.time() if now is None else float(now)
    _need(isinstance(value, list) and len(value) <= MAX_COOKIES, "CNHiFi 会话状态无效")
    result: list[dict] = []
    seen: set[str] = set()
    for row in value:
        _need(
            isinstance(row, dict)
            and set(row) == _STATE_KEYS
            and isinstance(row["name"], str)
            and _COOKIE_NAME.fullmatch(row["name"]) is not None
            and _valid_cookie_value(row["value"])
            and type(row["expires"]) in (int, float)
            and 0 < row["expires"] <= now_ts + MAX_STATE_SECONDS + 300,
            "CNHiFi 会话状态无效",
        )
        if row["name"] in seen:
            continue
        seen.add(row["name"])
        if row["expires"] > now_ts:
            result.append({"name": row["name"], "value": row["value"], "expires": float(row["expires"])})
    return result


def _merge_cookies(state: list[dict], response, url: str, now: float | None = None) -> list[dict]:
    now_ts = time.time() if now is None else float(now)
    if not is_cnhifi_official_host(urlsplit(url).hostname or ""):
        return _state(state, now=now_ts)
    result = {row["name"]: row for row in _state(state, now=now_ts)}
    headers = response.headers.get_all("Set-Cookie", [])
    _need(len(headers) <= MAX_COOKIES, "CNHiFi 响应 Cookie 数量超过上限")
    for raw in headers:
        if not isinstance(raw, str) or len(raw) > 4096:
            continue
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except CookieError:
            continue
        for name, morsel in parsed.items():
            if not _COOKIE_NAME.fullmatch(name):
                continue
            domain = morsel["domain"].lower().removeprefix(".")
            if domain and not is_cnhifi_official_host(domain):
                continue
            # Official CNHiFi mirror cookies only; any path on those hosts is acceptable because
            # the worker re-attaches the jar manually across hires/hr/www mirror redirects.
            path = (morsel["path"] or "").strip()
            if len(path) > 1024 or (path and not path.startswith("/")):
                continue
            value = morsel.value
            if not value or not _valid_cookie_value(value):
                result.pop(name, None)
                continue
            expires = now_ts + MAX_STATE_SECONDS
            try:
                if morsel["max-age"]:
                    expires = min(expires, now_ts + int(morsel["max-age"]))
                elif morsel["expires"]:
                    expires = min(expires, parsedate_to_datetime(morsel["expires"]).timestamp())
            except (ValueError, TypeError, OverflowError):
                continue
            if expires <= now_ts:
                result.pop(name, None)
            else:
                result[name] = {"name": name, "value": value, "expires": float(expires)}
    return list(result.values())[:MAX_COOKIES]


def inspect_response_safety(raw_body: bytes, final_url: str = "", *, endpoint: str = "") -> str | None:
    """Detect site warnings, bans, rate limits, or expired login states.

    Returns one of: ``None`` (clean), ``"rate_limit"``, ``"logged_out"``,
    ``"bad_credentials"``, or ``"captcha"``.
    """
    text = raw_body.decode("utf-8", "replace") if isinstance(raw_body, bytes) else str(raw_body or "")
    low = text.lower()
    url_low = str(final_url or "").lower()

    if (
        "cloudflare" in low and ("just a moment" in low or "cf-chl-" in low or "turnstile" in low)
        or "verify you are human" in low
    ):
        return "captcha"
    if any(
        marker in text
        for marker in ("黑名单", "永久删号", "过于频繁", "异常访问", "访问频率", "请求过快", "已被限制")
    ) and "VIP会员中心" not in text:
        return "rate_limit"
    if endpoint == "login" and any(marker in text for marker in ("密码错误", "账号不存在", "手机号不存在", "登录失败")):
        return "bad_credentials"
    if "action=logout" in url_low or "alert('请登录')" in text or "alert(\"请登录\")" in text:
        return "logged_out"
    if endpoint in ("search", "show", "user", "browse") and (
        "<title>访问受限</title>" in text
        or ("/user/" in url_low and "action=login" in url_low)
        or ("请登录后再操作" in text and "/user/?action=login" in text)
        or ("<form id=\"regForm\"" in text and "action=\"?action=login\"" in text and "会员级别" not in text)
    ):
        return "logged_out"
    return None


def parse_vip_summary(raw_body: bytes) -> dict[str, object]:
    """Extract logged-in VIP badge & safety state from /user/?action=user HTML."""
    text = raw_body.decode("utf-8", "replace") if isinstance(raw_body, bytes) else str(raw_body or "")
    safety = inspect_response_safety(raw_body, endpoint="user")
    if safety in ("logged_out", "rate_limit", "captcha"):
        return {"authenticated": False, "vip_level": "", "safety": safety}
    m = _VIP_RE.search(text)
    vip_level = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    authed = ("会员级别" in text or "退出登录" in text or "?action=logout" in text) and "alert('请登录')" not in text
    return {"authenticated": bool(authed), "vip_level": vip_level, "safety": None}


def worker_policy(request: dict) -> dict:
    """Worker-side validation; no files, network or profile reads."""
    _need(request.get("operation") == "metadata" and "user_agent" not in request)
    _need(
        set(request)
        <= {
            "operation",
            "url",
            "referer",
            "max_bytes",
            "io_timeout",
            "proxy",
            "timeout",
            "allow_loopback",
            "fixture_scope",
            "_fixture_origins",
            "cnhifi_session",
        }
    )
    value = request["cnhifi_session"]
    _need(
        isinstance(value, dict)
        and set(value) == {"policy", "endpoint", "params", "state"}
        and value["policy"] == "cnhifi"
    )
    raw_req_url = str(request.get("url") or "")
    req_origin = ORIGIN
    try:
        sp_req = urlsplit(raw_req_url)
    except ValueError:
        sp_req = None
    if sp_req is not None and sp_req.scheme.lower() == "https" and is_cnhifi_official_host(sp_req.hostname or ""):
        req_origin = f"https://{(sp_req.hostname or '').lower()}"
    url, method, body = _spec(value["endpoint"], value["params"], origin=req_origin)
    _need(request.get("url") == url and request.get("referer") == "")
    return {
        "policy": "cnhifi",
        "endpoint": value["endpoint"],
        "url": url,
        "method": method,
        "body": body,
        "state": _state(value["state"]),
        "capture_redirect": value["endpoint"] == "login",
    }


def worker_headers(policy: dict, current: str) -> dict[str, str]:
    try:
        sp = urlsplit(str(current or "").strip())
    except ValueError:
        return {}
    host = (sp.hostname or "").lower()
    if sp.scheme.lower() not in ("http", "https") or not is_cnhifi_official_host(host):
        return {}
    current_origin = f"https://{host}"
    endpoint = policy.get("endpoint", "")
    referer = (
        f"{current_origin}/user/?action=login"
        if endpoint == "login"
        else (f"{current_origin}/search/" if endpoint == "show" else current_origin + "/")
    )
    headers = {
        "User-Agent": _AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer,
    }
    sent = [row["name"] + "=" + row["value"] for row in _state(policy["state"])]
    if sent:
        headers["Cookie"] = "; ".join(sent)
    if policy.get("method") == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Origin"] = current_origin
    return headers


def worker_response(policy: dict, response, current: str) -> None:
    policy["state"] = _merge_cookies(policy["state"], response, current)


def worker_result(policy: dict, _body: bytes) -> list[dict]:
    return _state(policy["state"])


def _exchange(
    endpoint: str,
    params: dict,
    state: list[dict],
    cancel,
    deadline: float,
    proxy,
    *,
    origin: str | None = None,
):
    if origin:
        candidate_origins = (_normalize_official_origin(origin) or ORIGIN,)
    else:
        primary = probe_active_mirror(proxy=proxy)
        candidate_origins = tuple(dict.fromkeys((primary, *MIRROR_ORIGINS)))

    last_exc: Exception | None = None
    for idx, cand_origin in enumerate(candidate_origins):
        url, _method, _body = _spec(endpoint, params, origin=cand_origin)
        T._check(cancel, deadline)
        request = {
            "operation": "metadata",
            "url": url,
            "referer": "",
            "max_bytes": T.MAX_METADATA_BYTES,
            "io_timeout": 12.0,
            "proxy": proxy,
            "cnhifi_session": {"policy": "cnhifi", "endpoint": endpoint, "params": params, "state": state},
        }
        try:
            result = T._run_owned(request, cancel=cancel, deadline=deadline)
            allowed = (200, 302, 303) if endpoint == "login" else (200,)
            _need(type(result.get("status")) is int and result["status"] in allowed, "CNHiFi 响应状态超出预期")
            body = T.base64.b64decode(result["body"], validate=True)
            _need(len(body) <= T.MAX_METADATA_BYTES and result.get("body_truncated") is False)
            new_state = _state(result.get("public_session_state"))
            response = T.MetadataResponse(
                result["url"], body, result["content_type"], result["status"], result["headers"], False, result["total_bytes"]
            )
            return response, new_state
        except T.MediaCancelled:
            raise
        except T.MediaTransportError as exc:
            status = getattr(exc, "status", None)
            msg = str(exc)
            if (type(status) is int and status in (403, 429)) or "403" in msg or "429" in msg or "频繁" in msg:
                raise
            last_exc = exc
            if idx + 1 >= len(candidate_origins):
                raise
    assert last_exc is not None
    raise last_exc


class _Secrets:
    def __init__(self):
        from .legacy_names import LEGACY_CNHIFI_ENTROPY
        from .proxy_secrets import DPAPISecrets

        class _CnhifiSecrets(DPAPISecrets):
            _entropy = b"COZONE/cnhifi-account/v1"
            _legacy_entropy = LEGACY_CNHIFI_ENTROPY

        self._impl = _CnhifiSecrets()

    def protect(self, value: bytes) -> str:
        return self._impl.protect(value)

    def unprotect(self, value: str) -> bytes:
        return self._impl.unprotect(value)


class CnhifiAccount:
    """User-authorized CNHiFi VIP account; DPAPI cookies, serial pacing & risk-control fuse."""

    def __init__(
        self,
        root=None,
        *,
        exchange=None,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        jitter: float = DEFAULT_JITTER,
        max_daily: int = DEFAULT_MAX_DAILY,
        monotonic=None,
        now=None,
        sleep=None,
    ):
        self._lock = threading.RLock()
        self._root = Path(root) if root is not None else None
        self._exchange = exchange if exchange is not None else _exchange
        self._min_interval = max(0.0, float(min_interval))
        self._jitter = max(0.0, float(jitter))
        self._max_daily = max(1, int(max_daily))
        self._monotonic = monotonic or time.monotonic
        self._now = now or time.time
        self._sleep = sleep or time.sleep

        self._state: list[dict] = []
        self._account_mask: str = ""
        self._vip_level: str = ""
        self._saved_at: float = 0.0
        self._disk_key: tuple[int, int] | None = None
        self._cooldown_until: float = 0.0
        self._daily_date: str = ""
        self._daily_requests: int = 0
        self._search_cache: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._show_cache: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._load()

    def _path(self) -> Path:
        return self._root / STORE_FILENAME if self._root is not None else _store_path()

    def _today(self) -> str:
        return date.fromtimestamp(self._now()).isoformat()

    def _sync_daily(self) -> None:
        today = self._today()
        if self._daily_date != today:
            self._daily_date = today
            self._daily_requests = 0

    def _persisted_cooldown(self, value: object) -> float:
        """Accept only a plausible future cooldown stamp; corrupt/huge values must not lock the account."""
        if type(value) not in (int, float):
            return 0.0
        cooldown = float(value)
        if not math.isfinite(cooldown) or cooldown <= 0.0:
            return 0.0
        return cooldown if cooldown <= self._now() + MAX_PERSISTED_COOLDOWN else 0.0

    def _load(self) -> None:
        path = self._path()
        with _STORE_LOCK:
            key = _disk_key_of(path)
            raw = b""
            if key is not None:
                try:
                    raw = path.read_bytes()
                except OSError:
                    key, raw = None, b""
        # Remember the observed identity even when decryption/JSON fails, so an explicit later
        # write can replace a corrupt store instead of being skipped as stale.
        self._disk_key = key
        if key is None or len(raw) > 128 * 1024:
            return
        try:
            data = json.loads(_Secrets().unprotect(raw.decode("ascii")))
            if not isinstance(data, dict) or data.get("schema") not in (SCHEMA, legacy_schema(SCHEMA)):
                return
            cookies = _state(data.get("cookies", []), now=self._now())
            cooldown = self._persisted_cooldown(data.get("cooldown_until"))
            with self._lock:
                self._account_mask = str(data.get("account_mask") or "")[:64]
                self._vip_level = str(data.get("vip_level") or "")[:32]
                self._state = cookies
                self._cooldown_until = cooldown
                self._daily_date = str(data.get("daily_date") or "")[:16]
                self._daily_requests = max(0, int(data.get("daily_requests") or 0))
                self._sync_daily()
        except (OSError, ValueError, TypeError, RuntimeError):
            return

    def _persist(self, *, force: bool = False) -> bool:
        """Write the DPAPI store atomically; False when another instance changed it meanwhile.

        A stale instance (its _disk_key no longer matches the file) must not overwrite a newer
        login or cooldown, so callers treat that as a best-effort persistence failure.
        """
        from .proxy_secrets import private_write

        with self._lock:
            self._sync_daily()
            payload = json.dumps(
                {
                    "schema": SCHEMA,
                    "account_mask": self._account_mask,
                    "vip_level": self._vip_level,
                    "cookies": self._state,
                    "cooldown_until": self._cooldown_until,
                    "daily_date": self._daily_date,
                    "daily_requests": self._daily_requests,
                },
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("utf-8")
        protected = _Secrets().protect(payload).encode("ascii")
        path = self._path()
        with _STORE_LOCK:
            if not force and _disk_key_of(path) != self._disk_key:
                return False
            private_write(path, protected)
            self._disk_key = _disk_key_of(path)
        self._saved_at = self._monotonic()
        return True

    @property
    def account_label(self) -> str:
        with self._lock:
            return self._account_mask

    @property
    def vip_level(self) -> str:
        with self._lock:
            return self._vip_level

    @property
    def logged_in(self) -> bool:
        now_ts = self._now()
        with self._lock:
            active = _state(self._state, now=now_ts)
            names = {row["name"] for row in active}
            return bool(names & _AUTH_COOKIES)

    def same_origin_cookie_header(self, url: str) -> str:
        """Return Cookie header strictly for official CNHiFi mirror URLs (no budget cost)."""
        try:
            sp = urlsplit(str(url or "").strip())
        except ValueError:
            return ""
        if sp.scheme.lower() not in ("http", "https") or not is_cnhifi_official_host(sp.hostname or ""):
            return ""
        now_ts = self._now()
        with self._lock:
            active = _state(self._state, now=now_ts)
            names = {row["name"] for row in active}
            if not (names & _AUTH_COOKIES):
                return ""
            return "; ".join(f"{row['name']}={row['value']}" for row in active if row.get("name"))

    @property
    def cooldown_remaining(self) -> float:
        with self._lock:
            return max(0.0, self._cooldown_until - self._now())

    @property
    def daily_requests(self) -> int:
        with self._lock:
            self._sync_daily()
            return self._daily_requests

    @property
    def max_daily(self) -> int:
        return self._max_daily

    def reset_risk_cooldown(self) -> None:
        """User-initiated fuse reset. Always persisted, including when no account is logged in."""
        with self._lock:
            self._cooldown_until = 0.0
            try:
                if not self._persist():
                    # The store changed underneath us: refresh it, re-apply the explicit reset
                    # and force this one write so a restart cannot resurrect the cooldown.
                    self._load()
                    self._cooldown_until = 0.0
                    self._persist(force=True)
            except (OSError, ValueError, RuntimeError):
                pass
        invalidate_active()

    def reset_cooldown(self) -> None:
        """Backward-compatible alias of reset_risk_cooldown."""
        self.reset_risk_cooldown()

    def clear_cache(self) -> None:
        with self._lock:
            self._search_cache.clear()
            self._show_cache.clear()

    def logout(self) -> None:
        with self._lock:
            self._state = []
            self._account_mask = ""
            self._vip_level = ""
            self._cooldown_until = 0.0
            self._search_cache.clear()
            self._show_cache.clear()
        try:
            self._path().unlink(missing_ok=True)
        except OSError:
            pass
        with _STORE_LOCK:
            self._disk_key = None
        invalidate_active()

    def _check_deadline(self, cancel, deadline: float) -> None:
        stopped = cancel() if callable(cancel) else cancel.is_set() if cancel is not None else False
        if stopped:
            raise T.MediaCancelled("媒体请求已取消")
        if self._monotonic() >= deadline:
            raise T.MediaTransportError("媒体请求超过总时限")

    def _pace(self, cancel, deadline: float) -> None:
        if (self._min_interval <= 0 and self._jitter <= 0) or _LAST_IO_AT <= 0:
            return
        delay = self._min_interval + (random.uniform(0.0, self._jitter) if self._jitter > 0 else 0.0)
        wait_until = _LAST_IO_AT + delay
        while True:
            self._check_deadline(cancel, deadline)
            rem = wait_until - self._monotonic()
            if rem <= 0:
                return
            self._sleep(min(0.05, rem))

    def _trip_cooldown(self, seconds: float = DEFAULT_RISK_COOLDOWN) -> None:
        with self._lock:
            self._cooldown_until = self._now() + max(60.0, float(seconds))
            try:
                self._persist()
            except (OSError, ValueError, RuntimeError):
                pass
        invalidate_active()

    def _clear_auth_cookies(self) -> None:
        with self._lock:
            self._state = [r for r in self._state if r["name"] not in _AUTH_COOKIES]
            self._vip_level = ""
            self._search_cache.clear()
            self._show_cache.clear()
            try:
                self._persist()
            except (OSError, ValueError, RuntimeError):
                pass
        invalidate_active()

    def _assert_cooldown(self) -> None:
        rem = self.cooldown_remaining
        if rem > 0:
            mins = max(1, int((rem + 59) // 60))
            raise CnhifiAccountError(
                f"已触发 CNHiFi 防风控安全保护，请求暂停中（约剩 {mins} 分钟）；请稍后重试或手动在网页确认。",
                code="cooldown",
            )

    def _assert_daily_available(self, endpoint: str) -> None:
        """Fast pre-check before pacing so daily-capped requests fail without sleeping."""
        if endpoint not in ("search", "show", "browse"):
            return
        with self._lock:
            self._sync_daily()
            if self._daily_requests >= self._max_daily:
                raise CnhifiAccountError(
                    f"今日 CNHiFi 检索/详情次数已达安全保护上限（{self._max_daily} 次），请明日继续或直接在官网浏览。",
                    code="daily_cap",
                )

    def _reserve_daily(self, endpoint: str) -> None:
        """Check and increment one search/show/browse slot atomically (called after pacing succeeds)."""
        if endpoint not in ("search", "show", "browse"):
            return
        with self._lock:
            self._sync_daily()
            if self._daily_requests >= self._max_daily:
                raise CnhifiAccountError(
                    f"今日 CNHiFi 检索/详情次数已达安全保护上限（{self._max_daily} 次），请明日继续或直接在官网浏览。",
                    code="daily_cap",
                )
            self._daily_requests += 1

    def _assert_safe_to_request(self, endpoint: str) -> None:
        self._assert_cooldown()
        self._reserve_daily(endpoint)

    def _run_io(
        self,
        endpoint: str,
        params: dict,
        state: list[dict],
        *,
        cancel,
        deadline: float,
        proxy,
        count_daily: bool = False,
    ):
        global _LAST_IO_AT
        with _IO_LOCK:
            self._pace(cancel, deadline)
            self._check_deadline(cancel, deadline)
            if count_daily:
                self._reserve_daily(endpoint)
            now_m = self._monotonic()
            ex_deadline = now_m + max(0.05, deadline - now_m)
            try:
                resp, new_state = self._exchange(endpoint, params, state, cancel, ex_deadline, proxy)
            except T.MediaTransportError as exc:
                status = getattr(exc, "status", None)
                msg = str(exc)
                limited = (type(status) is int and status in (403, 429)) or "403" in msg or "429" in msg or "频繁" in msg
                if limited:
                    self._trip_cooldown()
                    raise CnhifiAccountError(
                        "CNHiFi 返回访问受限或频率限制（403/429），已自动熔断暂停 30 分钟以保护 VIP 账号。",
                        code="rate_limit",
                    ) from None
                raise
            finally:
                _LAST_IO_AT = self._monotonic()
        return resp, new_state

    def login(self, phone: str, password: str, *, cancel=None, timeout: float = 45, proxy=None) -> str:
        raw_phone = str(phone or "").strip()
        _need(_PHONE.fullmatch(raw_phone) is not None, "请输入有效的 11 位手机号码", code="invalid_input")
        _need(isinstance(password, str) and 1 <= len(password) <= 256, "请输入密码（不超过 256 字符）", code="invalid_input")
        masked = mask_phone(raw_phone)
        rem = self.cooldown_remaining
        if rem > 0:
            mins = max(1, int((rem + 59) // 60))
            raise CnhifiAccountError(
                f"CNHiFi 防风控冷却保护中（约剩 {mins} 分钟），暂时不能登录；请稍后重试，"
                "确需继续请在账号窗口点“解除冷却保护”。",
                code="cooldown",
            )
        deadline = self._monotonic() + T._timeout(timeout, 120)

        with self._lock:
            state = _state(self._state, now=self._now())
        try:
            resp_page, state = self._run_io("login_page", {}, state, cancel=cancel, deadline=deadline, proxy=proxy)
            safety_page = inspect_response_safety(resp_page.body, resp_page.url, endpoint="login_page")
            if safety_page in ("rate_limit", "captcha"):
                self._trip_cooldown()
                raise CnhifiAccountError(
                    "CNHiFi 登录页检测到站点安全验证或风控拦截，已自动熔断暂停 30 分钟；请稍后到网页确认。",
                    code=safety_page,
                )
            resp_post, state = self._run_io(
                "login",
                {"phone": raw_phone, "password": password, "remember": True},
                state,
                cancel=cancel,
                deadline=deadline,
                proxy=proxy,
            )
        finally:
            raw_phone = ""
            password = ""

        safety_post = inspect_response_safety(resp_post.body, resp_post.url, endpoint="login")
        if safety_post == "bad_credentials":
            raise CnhifiAccountError("CNHiFi 账号不存在或密码错误，未登录", code="bad_credentials")
        if safety_post in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("登录阶段检测到站点安全验证或风控拦截，已暂停请求；请稍后到网页确认。", code=safety_post)

        resp_user, state = self._run_io("user", {}, state, cancel=cancel, deadline=deadline, proxy=proxy)
        info = parse_vip_summary(resp_user.body)
        if info["safety"] in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("核验会员中心时检测到站点风控或验证码拦截，已自动熔断暂停 30 分钟。", code=str(info["safety"]))
        if not info["authenticated"] and not ({"acc", "uid"} & {r["name"] for r in state}):
            raise CnhifiAccountError("未能建立 CNHiFi 会员会话，请检查手机号与密码是否正确", code="bad_credentials")

        persisted = False
        with self._lock:
            self._state = state
            self._account_mask = masked
            self._vip_level = str(info.get("vip_level") or "")
            self._cooldown_until = 0.0
            self._search_cache.clear()
            self._show_cache.clear()
            try:
                persisted = bool(self._persist())
            except (OSError, ValueError, RuntimeError) as exc:
                _log.warning("CNHiFi DPAPI 会话持久化失败，已保留当前内存会话：%s", exc)
                persisted = False
        invalidate_active()
        if not persisted and self._root is None:
            _activate_ram_session(self)
        return f"{masked}（{self._vip_level}）" if self._vip_level else masked

    def account_status(self, *, cancel=None, timeout: float = 25, proxy=None) -> dict[str, object]:
        deadline = self._monotonic() + T._timeout(timeout, 90)
        with self._lock:
            logged = self.logged_in
            state = _state(self._state, now=self._now())
        if not logged:
            return {
                "authenticated": False,
                "vip_level": "",
                "account": self._account_mask,
                "cooldown_remaining": self.cooldown_remaining,
                "daily_requests": self.daily_requests,
                "max_daily": self._max_daily,
            }
        self._assert_safe_to_request("user")
        resp, new_state = self._run_io("user", {}, state, cancel=cancel, deadline=deadline, proxy=proxy)
        info = parse_vip_summary(resp.body)
        if info["safety"] in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("检测到站方风控或验证码提示，已自动暂停请求 30 分钟。", code=str(info["safety"]))
        if not info["authenticated"]:
            self._clear_auth_cookies()
            return {
                "authenticated": False,
                "vip_level": "",
                "account": self._account_mask,
                "cooldown_remaining": 0.0,
                "daily_requests": self.daily_requests,
                "max_daily": self._max_daily,
            }
        with self._lock:
            self._state = new_state
            self._vip_level = str(info.get("vip_level") or self._vip_level)
            try:
                self._persist()
            except (OSError, ValueError, RuntimeError):
                pass
        return {
            "authenticated": True,
            "vip_level": self._vip_level,
            "account": self._account_mask,
            "cooldown_remaining": self.cooldown_remaining,
            "daily_requests": self.daily_requests,
            "max_daily": self._max_daily,
        }

    def fetch(self, endpoint: str, params: dict | None = None, *, cancel=None, timeout: float = 25, proxy=None,
              use_cache: bool = True):
        params = {} if params is None else dict(params)
        _spec(endpoint, params)
        if endpoint not in ("search", "show", "user", "browse"):
            raise CnhifiAccountError("不允许直接调用该接口")
        if not self.logged_in:
            raise CnhifiAccountError("CNHiFi 未登录；请先在音乐工坊或账号中心登录个人账号", code="needs_auth")
        self._assert_cooldown()

        cache_key = json.dumps([endpoint, sorted(params.items())], ensure_ascii=False)
        now_m = self._monotonic()
        if use_cache and endpoint in ("search", "show", "browse"):
            with self._lock:
                bucket = self._show_cache if endpoint == "show" else self._search_cache
                ttl = SHOW_CACHE_TTL if endpoint == "show" else SEARCH_CACHE_TTL
                entry = bucket.get(cache_key)
                if entry is not None and now_m - entry[0] < ttl:
                    bucket.move_to_end(cache_key)
                    return entry[1]

        # Fast pre-check before pacing; actual increment happens inside _IO_LOCK AFTER _pace() succeeds.
        self._assert_daily_available(endpoint)

        deadline = now_m + T._timeout(timeout, 120)
        with self._lock:
            state = _state(self._state, now=self._now())

        response, new_state = self._run_io(
            endpoint, params, state, cancel=cancel, deadline=deadline, proxy=proxy, count_daily=True
        )
        safety = inspect_response_safety(response.body, response.url, endpoint=endpoint)
        if safety in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("触发 CNHiFi 安全风控或验证码保护，已自动熔断暂停 30 分钟。", code=safety)
        if safety == "logged_out":
            self._clear_auth_cookies()
            raise CnhifiAccountError("CNHiFi 登录会话已过期或未授权，请重新登录账号", code="logged_out")

        with self._lock:
            self._state = new_state
            if use_cache and endpoint in ("search", "show", "browse"):
                bucket = self._show_cache if endpoint == "show" else self._search_cache
                cap = MAX_SHOW_CACHE if endpoint == "show" else MAX_SEARCH_CACHE
                bucket[cache_key] = (self._monotonic(), response)
                bucket.move_to_end(cache_key)
                while len(bucket) > cap:
                    bucket.popitem(last=False)
            if self._monotonic() - self._saved_at >= 30:
                try:
                    self._persist()
                except (OSError, ValueError, RuntimeError):
                    pass
        return response


def _store_path() -> Path:
    from .settings import app_dir

    return app_dir() / STORE_FILENAME


_ACTIVE: CnhifiAccount | None = None
_ACTIVE_KEY: tuple[int, int] | None = None
_ACTIVE_RAM_ONLY: bool = False
_ACTIVE_LOCK = threading.Lock()


def invalidate_active() -> None:
    global _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY
    with _ACTIVE_LOCK:
        _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY = None, None, False


def _activate_ram_session(account: CnhifiAccount) -> None:
    """Keep a freshly logged-in RAM session active when DPAPI disk persistence failed."""
    global _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY
    with _ACTIVE_LOCK:
        _ACTIVE = account
        _ACTIVE_KEY = _disk_key_of(_store_path())
        _ACTIVE_RAM_ONLY = True


def active_account() -> CnhifiAccount | None:
    """Return persisted DPAPI-protected CNHiFi session for current Windows user, or None."""
    global _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY
    with _ACTIVE_LOCK:
        key = _disk_key_of(_store_path())
        if _ACTIVE is not None and _ACTIVE_RAM_ONLY:
            if key == _ACTIVE_KEY and _ACTIVE.logged_in:
                return _ACTIVE
            _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY = None, None, False
        if key is None:
            _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY = None, None, False
            return None
        if _ACTIVE is None or _ACTIVE_KEY != key:
            try:
                _ACTIVE = CnhifiAccount()
            except (OSError, ValueError, RuntimeError):
                _ACTIVE = None
            _ACTIVE_KEY = key
            _ACTIVE_RAM_ONLY = False
        return _ACTIVE


__all__ = [
    "ALIAS_HOSTS",
    "CnhifiAccount",
    "CnhifiAccountError",
    "DEFAULT_MAX_DAILY",
    "DEFAULT_MIN_INTERVAL",
    "DEFAULT_RISK_COOLDOWN",
    "DISPLAY_NAME",
    "HOST",
    "LOGIN_URL",
    "MIRROR_ORIGINS",
    "OFFICIAL_HOSTS",
    "ORIGIN",
    "PUBLIC_ORIGIN",
    "SCHEMA",
    "STORE_FILENAME",
    "USER_URL",
    "active_account",
    "canonicalize_cnhires_url",
    "fetch_public_cnhifi_page",
    "inspect_response_safety",
    "invalidate_active",
    "is_cnhifi_alias_host",
    "is_cnhifi_official_host",
    "mask_phone",
    "parse_vip_summary",
    "probe_active_mirror",
    "reset_mirror_cache",
    "worker_headers",
    "worker_policy",
    "worker_response",
    "worker_result",
]
