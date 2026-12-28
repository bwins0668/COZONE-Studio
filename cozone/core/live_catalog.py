from __future__ import annotations

import bisect
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import asdict, dataclass
import functools
import hashlib
import ipaddress
import os
import queue
import re
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

from .aggregation_http import fetch_document
from .live_health import LiveHealth, LiveHealthStatus

_DEFAULT_FETCH_DOCUMENT = fetch_document
_ORIG_GETADDRINFO = socket.getaddrinfo
_DNS_CACHE_MAX_ENTRIES = 2048
_DNS_POSITIVE_TTL_SEC = 300.0
_DNS_NEGATIVE_TTL_SEC = 30.0
_DNS_RESOLVE_POOL_WORKERS = 6
_DNS_CACHE_LOCK = threading.Lock()
_DNS_TTL_CACHE: OrderedDict[
    tuple[str, int],
    tuple[float, tuple[tuple[int, int, int, tuple], ...] | None, str | None],
] = OrderedDict()
_DNS_POOL_LOCK = threading.Lock()
_DNS_RESOLVE_POOL: _BoundedDaemonDnsPool | None = None
MAX_CHANNELS = 5000
MAX_PLAYLIST_BYTES = 4 * 1024 * 1024
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) COZONE-Live/1.0"
_ATTRIBUTE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def _runtime_fetch_document(url: str, **kwargs):
    """Dispatch catalog/M3U fetches via in-process pooled HTTP unless fetch_document was monkeypatched."""
    if fetch_document is not _DEFAULT_FETCH_DOCUMENT:
        return fetch_document(url, **kwargs)
    try:
        from .public_pooled_http import fetch_pooled_document
    except ImportError:
        fetch_pooled_document = None
    if callable(fetch_pooled_document):
        return fetch_pooled_document(url, **kwargs)
    return _DEFAULT_FETCH_DOCUMENT(url, **kwargs)


class LiveCatalogError(ValueError):
    pass


class PublicHTTPURLError(ValueError):
    """An HTTP(S) URL is malformed or does not resolve exclusively to public addresses."""


def _public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        # Python 3.12 treats some site-local and transition addresses as global;
        # they are not safe public egress destinations.
        if (
            address.is_site_local
            or address.sixtofour is not None
            or address.teredo is not None
            or address in ipaddress.ip_network("64:ff9b::/96")
        ):
            raise PublicHTTPURLError("URL 不是公开地址")
    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        raise PublicHTTPURLError("URL 不是公开地址")


class _BoundedDaemonDnsPool:
    """Shared bounded daemon-thread pool for DNS deadline resolution (never blocks process exit)."""

    def __init__(self, max_workers: int, *, thread_name_prefix: str = "og-dns-budget") -> None:
        self._max_workers = max(1, int(max_workers))
        self._prefix = str(thread_name_prefix)
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[Future, Callable[[], object]]] = queue.SimpleQueue()
        self._threads: set[threading.Thread] = set()
        self._pending_count: int = 0
        self._busy_workers: int = 0
        self._next_id: int = 0

    def submit(self, fn: Callable[..., object], *args, **kwargs) -> Future:
        fut: Future = Future()

        def _call() -> object:
            return fn(*args, **kwargs)

        spawn_thread: threading.Thread | None = None
        with self._lock:
            self._pending_count += 1
            self._queue.put((fut, _call))
            if (
                self._pending_count + self._busy_workers > len(self._threads)
                and len(self._threads) < self._max_workers
            ):
                self._next_id += 1
                spawn_thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self._prefix}-{self._next_id}",
                    daemon=True,
                )
                self._threads.add(spawn_thread)
        if spawn_thread is not None:
            spawn_thread.start()
        return fut

    def _worker_loop(self) -> None:
        while True:
            fut, fn = self._queue.get()
            with self._lock:
                self._pending_count = max(0, self._pending_count - 1)
                self._busy_workers += 1
            try:
                if fut.set_running_or_notify_cancel():
                    try:
                        res = fn()
                    except BaseException as exc:  # noqa: BLE001 - forwarded via Future
                        fut.set_exception(exc)
                    else:
                        fut.set_result(res)
            finally:
                with self._lock:
                    self._busy_workers = max(0, self._busy_workers - 1)


def _get_dns_resolve_pool() -> _BoundedDaemonDnsPool:
    """Lazily initialize the shared bounded 6-thread daemon pool for DNS deadline resolution."""
    global _DNS_RESOLVE_POOL
    pool = _DNS_RESOLVE_POOL
    if pool is not None:
        return pool
    with _DNS_POOL_LOCK:
        if _DNS_RESOLVE_POOL is None:
            _DNS_RESOLVE_POOL = _BoundedDaemonDnsPool(
                max_workers=_DNS_RESOLVE_POOL_WORKERS,
                thread_name_prefix="og-dns-budget",
            )
        return _DNS_RESOLVE_POOL


def clear_dns_cache() -> None:
    """Clear the bounded in-process DNS TTL cache."""
    with _DNS_CACHE_LOCK:
        _DNS_TTL_CACHE.clear()


def _dns_cache_get(cache_key: tuple[str, int], now: float):
    with _DNS_CACHE_LOCK:
        entry = _DNS_TTL_CACHE.get(cache_key)
        if entry is None:
            return False, None, None
        expires_at, rows, err_msg = entry
        if now >= expires_at:
            _DNS_TTL_CACHE.pop(cache_key, None)
            return False, None, None
        _DNS_TTL_CACHE.move_to_end(cache_key)
        return True, rows, err_msg


def _dns_cache_put(
    cache_key: tuple[str, int],
    *,
    rows: tuple[tuple[int, int, int, tuple], ...] | None,
    err_msg: str | None,
    ttl_sec: float,
    now: float,
) -> None:
    with _DNS_CACHE_LOCK:
        _DNS_TTL_CACHE[cache_key] = (now + ttl_sec, rows, err_msg)
        _DNS_TTL_CACHE.move_to_end(cache_key)
        if len(_DNS_TTL_CACHE) > _DNS_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _r, _e) in _DNS_TTL_CACHE.items() if exp <= now]
            for k in expired:
                _DNS_TTL_CACHE.pop(k, None)
            while len(_DNS_TTL_CACHE) > _DNS_CACHE_MAX_ENTRIES:
                _DNS_TTL_CACHE.popitem(last=False)


def _resolve_with_deadline(host: str, port: int, deadline: float):
    """getaddrinfo with a hard wall-clock cap using a shared bounded 6-thread daemon pool."""
    remaining = deadline - time.monotonic()
    if remaining <= 0.1:
        raise PublicHTTPURLError("URL 主机名解析超时")
    pool = _get_dns_resolve_pool()
    fut = pool.submit(
        socket.getaddrinfo,
        host,
        port,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    try:
        return fut.result(timeout=max(0.05, remaining))
    except (FutureTimeoutError, TimeoutError):
        fut.cancel()
        raise PublicHTTPURLError("URL 主机名解析超时") from None
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, AssertionError):
            raise
        raise PublicHTTPURLError("URL 主机名解析失败") from None


def _default_egress_deadline() -> float | None:
    cp = sys.modules.get("cozone.core.cinema_proxy")
    if cp is None:
        return None
    fn = getattr(cp, "_current_egress_deadline", None)
    if callable(fn):
        return fn()
    ed = getattr(cp, "_EGRESS_DEADLINE", None)
    val = getattr(ed, "value", None)
    return float(val) if isinstance(val, (int, float)) else None


def resolve_public_addresses(host: str, port: int, *, deadline: float | None = None) -> tuple[tuple[int, int, int, tuple], ...]:
    """Resolve every address and return socket rows suitable for DNS-pinned connections.

    Any non-public answer rejects the whole host, including mixed public/private
    answers. Literal addresses are returned directly; hostnames are resolved once
    here and callers must connect to a returned numeric address rather than resolve
    the hostname again.
    """
    if deadline is None:
        deadline = _default_egress_deadline()
    if not isinstance(host, str) or not host or len(host) > 253 or "%" in host:
        raise PublicHTTPURLError("URL 主机名无效")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise PublicHTTPURLError("URL 端口无效")
    host = host.rstrip(".")
    if not host or any(ord(char) <= 32 or ord(char) == 127 for char in host):
        raise PublicHTTPURLError("URL 主机名无效")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        _public_address(literal)
        if literal.version == 6:
            row = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, (str(literal), port, 0, 0))
        else:
            row = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (str(literal), port))
        return (row,)
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise PublicHTTPURLError("URL 主机名解析失败") from None

    # Bypass DNS TTL cache completely whenever socket.getaddrinfo has been monkeypatched (tests).
    use_cache = socket.getaddrinfo is _ORIG_GETADDRINFO
    cache_key = (host.lower(), port)
    if use_cache:
        hit, cached_rows, cached_err = _dns_cache_get(cache_key, time.monotonic())
        if hit:
            if cached_rows is not None:
                return cached_rows
            raise PublicHTTPURLError(cached_err or "URL 主机名解析失败")

    if deadline is not None and (deadline - time.monotonic()) <= 0.1:
        raise PublicHTTPURLError("URL 主机名解析超时")

    try:
        if deadline is not None:
            rows = _resolve_with_deadline(host, port, deadline)
        else:
            rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except PublicHTTPURLError as exc:
        if use_cache:
            _dns_cache_put(cache_key, rows=None, err_msg=str(exc), ttl_sec=_DNS_NEGATIVE_TTL_SEC, now=time.monotonic())
        raise
    except (OSError, UnicodeError):
        if use_cache:
            _dns_cache_put(
                cache_key,
                rows=None,
                err_msg="URL 主机名解析失败",
                ttl_sec=_DNS_NEGATIVE_TTL_SEC,
                now=time.monotonic(),
            )
        raise PublicHTTPURLError("URL 主机名解析失败") from None

    try:
        if not rows or len(rows) > 64:
            raise PublicHTTPURLError("URL 主机名解析结果无效")
        checked: list[tuple[int, int, int, tuple]] = []
        for family, kind, proto, _canonname, address in rows:
            if (
                family not in (socket.AF_INET, socket.AF_INET6)
                or kind != socket.SOCK_STREAM
                or proto != socket.IPPROTO_TCP
                or not isinstance(address, tuple)
                or len(address) < 2
                or address[1] != port
            ):
                raise PublicHTTPURLError("URL 主机名解析结果无效")
            if family == socket.AF_INET6 and (len(address) != 4 or address[2] or address[3]):
                raise PublicHTTPURLError("不允许带作用域的 IPv6 地址")
            try:
                resolved = ipaddress.ip_address(address[0])
            except ValueError:
                raise PublicHTTPURLError("URL 主机名解析结果无效") from None
            _public_address(resolved)
            row = (family, kind, proto, address)
            if row not in checked:
                checked.append(row)
        result = tuple(checked)
    except PublicHTTPURLError as exc:
        if use_cache:
            _dns_cache_put(cache_key, rows=None, err_msg=str(exc), ttl_sec=_DNS_NEGATIVE_TTL_SEC, now=time.monotonic())
        raise

    if use_cache:
        _dns_cache_put(cache_key, rows=result, err_msg=None, ttl_sec=_DNS_POSITIVE_TTL_SEC, now=time.monotonic())
    return result


def validate_public_http_url(
    value: str,
    *,
    resolve_dns: bool = True,
    deadline: float | None = None,
) -> str:
    """Return a public HTTP(S) URL or raise :class:`PublicHTTPURLError`.

    This performs syntax/literal checks and (when ``resolve_dns=True``) DNS
    authorization. Network callers must additionally pin the validated DNS
    answer at socket connect time; this function alone is not a rebinding-safe
    transport.
    """
    text = str(value or "").strip()
    if (
        len(text) > 8192
        or not _URL.fullmatch(text)
        or "\\" in text
        or any(ord(char) <= 32 or ord(char) == 127 for char in text)
    ):
        raise PublicHTTPURLError("请输入有效的 HTTP(S) 地址")
    try:
        parsed = urlsplit(text)
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        host = parsed.hostname
    except ValueError:
        raise PublicHTTPURLError("请输入有效的 HTTP(S) 地址") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
    ):
        raise PublicHTTPURLError("请输入有效的 HTTP(S) 地址")
    canonical_host = host.rstrip(".").lower()
    if (
        not canonical_host
        or "%" in canonical_host
        or len(canonical_host) > 253
        or canonical_host == "localhost"
        or canonical_host.endswith((".localhost", ".local", ".internal", ".lan"))
    ):
        raise PublicHTTPURLError("URL 不是公开地址")
    if resolve_dns:
        eff_deadline = deadline if deadline is not None else _default_egress_deadline()
        if eff_deadline is not None:
            resolve_public_addresses(host, port, deadline=eff_deadline)
        else:
            resolve_public_addresses(host, port)
    else:
        try:
            literal = ipaddress.ip_address(canonical_host)
        except ValueError:
            literal = None
        if literal is not None:
            _public_address(literal)
    return text


@dataclass(frozen=True, slots=True)
class LiveChannel:
    key: str
    name: str
    provider: str
    country: str
    language: str
    category: str
    url: str
    source_type: str
    logo: str = ""
    group: str = ""
    availability: str = "unknown"
    auth_required: bool = False
    premium: bool = False
    notes: str = ""
    referrer: str = ""
    user_agent: str = ""
    tvg_id: str = ""
    backup_urls: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "LiveChannel":
        allowed = set(cls.__dataclass_fields__)
        data = {key: item for key, item in value.items() if key in allowed}
        if "country" in data:
            data["country"] = normalize_region_name(data["country"])
        if "backup_urls" in data and not isinstance(data["backup_urls"], tuple):
            raw_b = data["backup_urls"]
            data["backup_urls"] = tuple(str(u) for u in raw_b) if isinstance(raw_b, (list, tuple)) else ()
        return cls(**data)


@dataclass(frozen=True)
class LiveSource:
    key: str
    name: str
    region: str
    description: str
    playlist_url: str
    website: str = ""
    default_country: str = "国际"
    playlist_urls: tuple[str, ...] = ()
    filter_keywords: tuple[str, ...] = ()

    @property
    def urls(self) -> tuple[str, ...]:
        if self.playlist_urls:
            return self.playlist_urls
        return (self.playlist_url,) if self.playlist_url else ()


_WEB_LIVE_HOSTS = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
    "twitch.tv", "www.twitch.tv", "dailymotion.com", "www.dailymotion.com",
})
_NOISE_TAG_RE = re.compile(r"\s*(?:\[(?:Geo-blocked|Not 24/7)\]|[ⓎⒼⓈ])\s*", re.IGNORECASE)
_LOCALIZE_SUFFIX_RE = re.compile(
    r"\s*(?:\(\s*(?:\d{3,4}[pi]|f?hd|sd|uhd|4k)\s*\)|\d{3,4}[pi]|4k|f?hd|uhd|sd)+\s*$",
    re.IGNORECASE,
)
_JUNK_LIVE_RE = re.compile(
    r"(?:(?:19\d{2}|20[0-2]\d)\s*年?\s*春晚|历届春晚|往届春晚|往年春晚)",
    re.IGNORECASE,
)

_REGION_NAME_MAP: dict[str, str] = {
    "中国台湾": "台湾",
    "tw": "台湾",
    "twn": "台湾",
    "taiwan": "台湾",
    "中国香港": "香港",
    "hk": "香港",
    "hkg": "香港",
    "hong kong": "香港",
    "中国澳门": "澳门",
    "mo": "澳门",
    "mac": "澳门",
    "macau": "澳门",
    "macao": "澳门",
    "cn": "中国大陆",
    "chn": "中国大陆",
    "jp": "日本",
    "jpn": "日本",
    "kr": "韩国",
    "kor": "韩国",
    "sg": "新加坡",
    "sgp": "新加坡",
    "us": "美国",
    "usa": "美国",
    "gb": "英国",
    "uk": "英国",
}

_BILINGUAL_CHANNEL_MAP: dict[str, str] = {
    # Mainland provincial satellite TVs
    "zhejiang satellite tv": "浙江卫视",
    "zhejiang tv": "浙江卫视",
    "hunan satellite tv": "湖南卫视",
    "hunan tv": "湖南卫视",
    "jiangsu satellite tv": "江苏卫视",
    "jiangsu tv": "江苏卫视",
    "dragon tv": "东方卫视",
    "shanghai dragon tv": "东方卫视",
    "dongfang satellite tv": "东方卫视",
    "guangdong satellite tv": "广东卫视",
    "guangdong tv": "广东卫视",
    "beijing satellite tv": "北京卫视",
    "beijing tv": "北京卫视",
    "brtv": "北京卫视",
    "shenzhen satellite tv": "深圳卫视",
    "shenzhen tv": "深圳卫视",
    "shandong satellite tv": "山东卫视",
    "shandong tv": "山东卫视",
    "sichuan satellite tv": "四川卫视",
    "sichuan tv": "四川卫视",
    "hubei satellite tv": "湖北卫视",
    "hubei tv": "湖北卫视",
    "anhui satellite tv": "安徽卫视",
    "anhui tv": "安徽卫视",
    "tianjin satellite tv": "天津卫视",
    "tianjin tv": "天津卫视",
    "liaoning satellite tv": "辽宁卫视",
    "liaoning tv": "辽宁卫视",
    "chongqing satellite tv": "重庆卫视",
    "chongqing tv": "重庆卫视",
    "southeastern satellite tv": "东南卫视",
    "southeast satellite tv": "东南卫视",
    "southeast tv": "东南卫视",
    "fujian southeast tv": "东南卫视",
    "yunnan satellite tv": "云南卫视",
    "yunnan tv": "云南卫视",
    "guizhou satellite tv": "贵州卫视",
    "guizhou tv": "贵州卫视",
    "guangxi satellite tv": "广西卫视",
    "guangxi tv": "广西卫视",
    "heilongjiang satellite tv": "黑龙江卫视",
    "heilongjiang tv": "黑龙江卫视",
    "jilin satellite tv": "吉林卫视",
    "jilin tv": "吉林卫视",
    "yanbian satellite tv": "延边卫视",
    "yanbian tv": "延边卫视",
    "henan satellite tv": "河南卫视",
    "henan tv": "河南卫视",
    "hebei satellite tv": "河北卫视",
    "hebei tv": "河北卫视",
    "jiangxi satellite tv": "江西卫视",
    "jiangxi tv": "江西卫视",
    "shanxi satellite tv": "山西卫视",
    "shaanxi satellite tv": "陕西卫视",
    "gansu satellite tv": "甘肃卫视",
    "qinghai satellite tv": "青海卫视",
    "ningxia satellite tv": "宁夏卫视",
    "xinjiang satellite tv": "新疆卫视",
    "tibet satellite tv": "西藏卫视",
    "xizang satellite tv": "西藏卫视",
    "inner mongolia satellite tv": "内蒙古卫视",
    "hainan satellite tv": "海南卫视",
    "xiamen star tv": "厦门卫视",
    "greater bay area satellite tv": "大湾区卫视",
    # Mainland CCTV English descriptors
    "cctv-1 general": "CCTV-1 综合",
    "cctv 1 general": "CCTV-1 综合",
    "cctv-2 finance": "CCTV-2 财经",
    "cctv-3 variety": "CCTV-3 综艺",
    "cctv-4 international": "CCTV-4 中文国际",
    "cctv-4 asia": "CCTV-4 中文国际",
    "cctv-5 sports": "CCTV-5 体育",
    "cctv-5+ sports plus": "CCTV-5+ 体育赛事",
    "cctv-6 movie": "CCTV-6 电影",
    "cctv-7 defense & military": "CCTV-7 国防军事",
    "cctv-8 drama": "CCTV-8 电视剧",
    "cctv-9 documentary": "CCTV-9 纪录",
    "cctv-10 science & education": "CCTV-10 科教",
    "cctv-11 opera": "CCTV-11 戏曲",
    "cctv-12 society & law": "CCTV-12 社会与法",
    "cctv-13 news": "CCTV-13 新闻",
    "cctv-14 children": "CCTV-14 少儿",
    "cctv-15 music": "CCTV-15 音乐",
    "cctv-16 olympic": "CCTV-16 奥林匹克",
    "cctv-17 agriculture": "CCTV-17 农业农村",
    # Hong Kong / Macau / Taiwan English iptv-org names
    "celestial movies": "天映频道 Celestial Movies",
    "celestial classic movies": "天映经典频道 Celestial Classic Movies",
    "phoenix chinese": "凤凰中文",
    "phoenix chinese channel": "凤凰中文",
    "phoenix infonews": "凤凰资讯",
    "phoenix infonews channel": "凤凰资讯",
    "phoenix hong kong": "凤凰香港",
    "phoenix hong kong channel": "凤凰香港",
    "tvb jade": "翡翠台",
    "tvb pearl": "明珠台",
    "tvb news": "无线新闻台",
    "tvb news channel": "无线新闻台",
    "ftv news": "民视新闻台",
    "formosa tv news": "民视新闻台",
    "ttv news": "台视新闻台",
    "set news": "三立新闻台",
    "ebc news": "东森新闻台",
    "tvbs news": "TVBS 新闻台",
    "cti news": "中天新闻台",
    "cts news": "华视新闻台",
    "da ai tv": "大爱电视",
    "daai tv": "大爱电视",
    "beautiful life tv": "人间卫视 Beautiful Life",
    "hakka tv": "客家电视台",
    "good tv": "好消息 GOOD TV",
    "tdm ou mun": "澳视澳门",
    "tdm information": "澳门资讯",
    "tdm informacao": "澳门资讯",
    "macau lotus tv": "澳门莲花卫视",
    "lotus tv": "澳门莲花卫视",
}

_IPV6_EGRESS_LOCK = threading.Lock()
_IPV6_EGRESS_CACHE: bool | None = None


def normalize_region_name(value: str) -> str:
    """Normalize country/region labels; strips '中国' prefix only from 台湾/香港/澳门."""
    text = _clean(value, 64)
    if not text:
        return ""
    return _REGION_NAME_MAP.get(text.casefold(), text)


def localize_channel_name(name: str, country: str = "") -> str:
    """Map common English iptv-org Mainland/HK/TW/MO channel names to Chinese display names."""
    del country  # reserved for future disambiguation
    cleaned = _clean(name, 256)
    if not cleaned:
        return ""
    direct = _BILINGUAL_CHANNEL_MAP.get(cleaned.casefold())
    if direct:
        return direct
    stripped = _LOCALIZE_SUFFIX_RE.sub("", cleaned).strip()
    if stripped and stripped != cleaned:
        hit = _BILINGUAL_CHANNEL_MAP.get(stripped.casefold())
        if hit:
            return hit
    return cleaned


def _is_junk_live_channel(name: str, group: str = "") -> bool:
    hay = f"{name or ''} {group or ''}"
    return bool(_JUNK_LIVE_RE.search(hay))


def _is_literal_ipv6_url(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip()
        if not host:
            return False
        return ipaddress.ip_address(host).version == 6
    except ValueError:
        return False


def has_public_ipv6_egress() -> bool:
    """Return True if the host appears to have a public IPv6 route (cached; instant True under pytest)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    global _IPV6_EGRESS_CACHE
    with _IPV6_EGRESS_LOCK:
        if _IPV6_EGRESS_CACHE is not None:
            return _IPV6_EGRESS_CACHE
    ok = False
    sock = None
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("2606:4700:4700::1111", 53))
        local_ip = sock.getsockname()[0]
        addr = ipaddress.ip_address(local_ip.split("%", 1)[0])
        ok = bool(addr.is_global and not addr.is_private and not addr.is_link_local and not addr.is_loopback)
    except OSError:
        ok = False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    with _IPV6_EGRESS_LOCK:
        _IPV6_EGRESS_CACHE = ok
    return ok


MAINLAND_VERIFIED_CHANNELS: tuple[LiveChannel, ...] = (
    # ---- 央视 CCTV / CGTN（v0.83 IPv4 4x2.2s 滑窗实测） ----
    LiveChannel(
        key="cn-cctv1-1", name="CCTV-1 综合", provider="大陆精选", country="中国大陆",
        language="中文", category="综合", url="http://38.75.136.137:98/gslb/dsdqbv/cctv1hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视一套高清（v0.83 滑窗实测 531ms）",
    ),
    LiveChannel(
        key="cn-cctv1-2", name="CCTV-1 综合 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="综合", url="http://74.91.26.218:82/live/cctv1hd.m3u8",
        source_type="hls", notes="央视一套高清备用线路（v0.83 滑窗实测 640ms）",
    ),
    LiveChannel(
        key="cn-cctv2-1", name="CCTV-2 财经", provider="大陆精选", country="中国大陆",
        language="中文", category="财经", url="http://204.12.221.218:8181/3m1080p/cctv2.m3u8",
        source_type="hls", notes="央视二套财经高清（v0.83 滑窗实测 609ms）",
    ),
    LiveChannel(
        key="cn-cctv2-2", name="CCTV-2 财经 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="财经", url="http://74.91.26.218:82/live/cctv2hd.m3u8",
        source_type="hls", notes="央视二套财经备用线路（v0.83 滑窗实测 609ms）",
    ),
    LiveChannel(
        key="cn-cctv3-1", name="CCTV-3 综艺", provider="大陆精选", country="中国大陆",
        language="中文", category="文艺", url="http://69.30.245.50/live/cctv3.m3u8",
        source_type="hls", notes="央视三套综艺高清（v0.83 滑窗实测 609ms）",
    ),
    LiveChannel(
        key="cn-cctv3-2", name="CCTV-3 综艺 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="文艺", url="http://74.91.26.218:82/live/cctv3hd.m3u8",
        source_type="hls", notes="央视三套综艺备用线路（v0.83 滑窗实测 610ms）",
    ),
    LiveChannel(
        key="cn-cctv4-1", name="CCTV-4 中文国际", provider="大陆精选", country="中国大陆",
        language="中文", category="综合", url="http://173.208.212.130:8181/1080p/cctv4.m3u8",
        source_type="hls", notes="央视四套中文国际 1080P（v0.83 滑窗实测 610ms）",
    ),
    LiveChannel(
        key="cn-cctv4-2", name="CCTV-4 中文国际 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="综合", url="http://107.150.60.122/live/cctv4hd.m3u8",
        source_type="hls", notes="央视四套中文国际备用线路（v0.83 滑窗实测 625ms）",
    ),
    LiveChannel(
        key="cn-cctv5-1", name="CCTV-5 体育", provider="大陆精选", country="中国大陆",
        language="中文", category="体育", url="http://107.150.60.122/live/cctv5hd.m3u8",
        source_type="hls", notes="央视五套体育高清（v0.83 滑窗实测 625ms）",
    ),
    LiveChannel(
        key="cn-cctv5p-1", name="CCTV-5+ 体育赛事", provider="大陆精选", country="中国大陆",
        language="中文", category="体育", url="http://38.75.136.137:98/gslb/dsdqbv/cctv5p.m3u8?auth=test20251009",
        source_type="hls", notes="央视体育赛事高清流（v0.83 滑窗实测 547ms）",
    ),
    LiveChannel(
        key="cn-cctv6-1", name="CCTV-6 电影", provider="大陆精选", country="中国大陆",
        language="中文", category="影视", url="http://74.91.26.218:82/live/cctv6hd.m3u8",
        source_type="hls", notes="央视电影频道高清（v0.83 滑窗实测 594ms）",
    ),
    LiveChannel(
        key="cn-cctv7-1", name="CCTV-7 国防军事", provider="大陆精选", country="中国大陆",
        language="中文", category="科教", url="http://74.91.26.218:82/live/cctv7hd.m3u8",
        source_type="hls", notes="央视国防军事频道高清（v0.83 滑窗实测 609ms）",
    ),
    LiveChannel(
        key="cn-cctv8-1", name="CCTV-8 电视剧", provider="大陆精选", country="中国大陆",
        language="中文", category="影视", url="http://63.141.230.178:82/gslb/zbdq5.m3u8?id=cctv8k",
        source_type="hls", notes="央视电视剧频道（v0.83 滑窗实测）",
    ),
    LiveChannel(
        key="cn-cctv8-2", name="CCTV-8 电视剧 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="影视", url="http://124.165.251.82:85/tsfile/live/0008_1.m3u8?key=txiptv&playlive=1&authid=0",
        source_type="hls", notes="央视电视剧频道备用线路（v1.0 实测 421ms）",
    ),
    LiveChannel(
        key="cn-cctv8k-1", name="CCTV-8K 超高清", provider="大陆精选", country="中国大陆",
        language="中文", category="综合", url="http://192.151.150.154/live/cctv8k.m3u8",
        source_type="hls", notes="央视 8K 超高清频道（v0.83 滑窗实测 640ms）",
    ),
    LiveChannel(
        key="cn-cctv9-1", name="CCTV-9 纪录", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录片", url="http://192.151.150.154/live/cctv9hd.m3u8",
        source_type="hls", notes="央视纪录频道高清（v1.0 实测 765ms）",
    ),
    LiveChannel(
        key="cn-cctv9-2", name="CCTV-9 纪录 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录片", url="http://107.150.60.122/live/cctv9hd.m3u8",
        source_type="hls", notes="央视纪录频道备用线路（v0.83 滑窗实测 608ms）",
    ),
    LiveChannel(
        key="cn-cctv10-1", name="CCTV-10 科教", provider="大陆精选", country="中国大陆",
        language="中文", category="科教", url="http://38.75.136.137:98/gslb/dsdqbv/cctv10hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视科教频道高清（v0.83 滑窗实测 563ms）",
    ),
    LiveChannel(
        key="cn-cctv11-1", name="CCTV-11 戏曲", provider="大陆精选", country="中国大陆",
        language="中文", category="文艺", url="http://74.91.26.218:82/live/cctv11hd.m3u8",
        source_type="hls", notes="央视戏曲频道高清（v0.83 滑窗实测 639ms）",
    ),
    LiveChannel(
        key="cn-cctv12-1", name="CCTV-12 社会与法", provider="大陆精选", country="中国大陆",
        language="中文", category="科教", url="http://38.75.136.137:98/gslb/dsdqbv/cctv12hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视社会与法频道高清（v0.83 滑窗实测 578ms）",
    ),
    LiveChannel(
        key="cn-cctv13-1", name="CCTV-13 新闻", provider="大陆精选", country="中国大陆",
        language="中文", category="新闻", url="http://38.75.136.137:98/gslb/dsdqbv/cctv13hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视新闻频道高清（v0.83 滑窗实测 563ms）",
    ),
    LiveChannel(
        key="cn-cctv13-2", name="CCTV-13 新闻 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="新闻", url="http://74.91.26.218:82/live/cctv13hd.m3u8",
        source_type="hls", notes="央视新闻频道备用线路（v0.83 滑窗实测 610ms）",
    ),
    LiveChannel(
        key="cn-cctv13-3", name="CCTV-13 新闻 线路3", provider="大陆精选", country="中国大陆",
        language="中文", category="新闻", url="http://ali-m-l.cztv.com/channels/lantian/channel21/1080p.m3u8",
        source_type="hls", notes="央视新闻频道 1080P 备用线 3（v1.0 实测 515ms）",
    ),
    LiveChannel(
        key="cn-cctv14-1", name="CCTV-14 少儿", provider="大陆精选", country="中国大陆",
        language="中文", category="少儿", url="http://38.75.136.137:98/gslb/dsdqbv/cctv14hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视少儿频道高清（v0.83 滑窗实测 547ms）",
    ),
    LiveChannel(
        key="cn-cctv15-1", name="CCTV-15 音乐", provider="大陆精选", country="中国大陆",
        language="中文", category="文艺", url="http://38.75.136.137:98/gslb/dsdqbv/cctv15hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视音乐频道高清（v0.83 滑窗实测 515ms）",
    ),
    LiveChannel(
        key="cn-cctv16-1", name="CCTV-16 奥林匹克", provider="大陆精选", country="中国大陆",
        language="中文", category="体育", url="http://38.75.136.137:98/gslb/dsdqbv/cctv16hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视奥林匹克频道高清（v0.83 滑窗实测 563ms）",
    ),
    LiveChannel(
        key="cn-cctv17-1", name="CCTV-17 农业农村", provider="大陆精选", country="中国大陆",
        language="中文", category="科教", url="http://38.75.136.137:98/gslb/dsdqbv/cctv17hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视农业农村频道高清（v0.83 滑窗实测 547ms）",
    ),
    LiveChannel(
        key="cn-cgtn-en", name="CGTN 英语 1080P", provider="大陆精选", country="中国大陆",
        language="英语", category="新闻", url="https://amg00405-rakutentv-cgtn-rakuten-i9tar.amagi.tv/master.m3u8",
        source_type="hls", notes="CGTN 英语国际新闻 1080P 官方流（v0.83 滑窗实测）",
    ),
    LiveChannel(
        key="cn-cgtn-en-2", name="CGTN 英语 线路2", provider="大陆精选", country="中国大陆",
        language="英语", category="新闻", url="https://english-livebkali.cgtn.com/live/encgtn_0.m3u8",
        source_type="hls", notes="CGTN 英语频道官方备用流（v1.0 实测 469ms）",
    ),
    LiveChannel(
        key="cn-cgtn-fr", name="CGTN 法语 1080P", provider="大陆精选", country="中国大陆",
        language="法语", category="新闻", url="https://francais-liveali.cgtn.com/hls/LSvev95OuFZtKLc6CeKEFYXj220802LSTeV6PO0Ut9r71Uq3k5goCA220802cd/playlist.m3u8",
        source_type="hls", notes="CGTN 法语频道官方流（v0.83 滑窗实测 671ms）",
    ),
    LiveChannel(
        key="cn-cgtn-es", name="CGTN 西语 1080P", provider="大陆精选", country="中国大陆",
        language="西班牙语", category="新闻", url="https://espanol-liveali.cgtn.com/hls/LSveOGBaBw41Ea7ukkVAUdKQ220802LSTexu6xAuFH8VZNBLE1ZNEa220802cd/playlist.m3u8",
        source_type="hls", notes="CGTN 西语频道官方流（v0.83 滑窗实测 640ms）",
    ),
    LiveChannel(
        key="cn-cgtn-ru", name="CGTN 俄语 1080P", provider="大陆精选", country="中国大陆",
        language="俄语", category="新闻", url="https://russian-liveali.cgtn.com/hls/LSvexABhNipibK5KRuUkvHZ7220802LSTeze9o8tdFXMHsb1VosgoT220802cd/playlist.m3u8",
        source_type="hls", notes="CGTN 俄语频道官方流（v0.83 滑窗实测 625ms）",
    ),
    LiveChannel(
        key="cn-cgtn-ar", name="CGTN 阿语 1080P", provider="大陆精选", country="中国大陆",
        language="阿拉伯语", category="新闻", url="https://arabic-liveali.cgtn.com/hls/LSveq57bErWLinBnxosqjisZ220802LSTefTAS9zc9mpU08y3np9TH220802cd/playlist.m3u8",
        source_type="hls", notes="CGTN 阿拉伯语频道官方流（v0.83 滑窗实测 640ms）",
    ),
    # ---- 省级卫视（v0.83 IPv4 4x2.2s 滑窗实测） ----
    LiveChannel(
        key="cn-sat-dragon-4k", name="东方卫视 4K", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://bp-resource-dfl.bestv.cn/148/3/video.m3u8",
        source_type="hls", notes="上海东方卫视 4K 百视通源（v0.83 滑窗实测 360ms） | 原名: Dragon TV",
    ),
    LiveChannel(
        key="cn-sat-dragon-2", name="东方卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://38.75.136.137:98/gslb/dsdqbv/dfwshd.m3u8?auth=test20251009",
        source_type="hls", notes="上海东方卫视高清备用线（v0.83 滑窗实测 563ms） | 原名: Dragon TV",
    ),
    LiveChannel(
        key="cn-sat-hunan", name="湖南卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://74.91.26.218:82/live/hnwshd.m3u8",
        source_type="hls", notes="湖南卫视高清流（v1.0 实测 828ms） | 原名: Hunan Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-zhejiang-1", name="浙江卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="https://ali-m-l.cztv.com/channels/lantian/channel001/1080p.m3u8",
        source_type="hls", notes="浙江卫视 1080P 蓝天源（v1.0 实测 391ms） | 原名: Zhejiang Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-zhejiang-2", name="浙江卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://ali-m-l.cztv.com/channels/lantian/channel001/1080p.m3u8",
        source_type="hls", notes="浙江卫视 1080P 备用线（v1.0 实测 532ms） | 原名: Zhejiang Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-jiangsu-4k", name="江苏卫视 4K", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://8.138.7.223/tv/jsws4k.php",
        source_type="hls", notes="江苏卫视 4K 高清流（v0.83 滑窗实测 875ms） | 原名: Jiangsu Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-guangdong", name="广东卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="https://h5cul1yar48um3t.wcetv.com/hls/gdsatellite.m3u8",
        source_type="hls", notes="广东卫视高清流（v0.83 滑窗实测 547ms） | 原名: Guangdong Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-guangdong-2", name="广东卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="https://h5cul1yar48um3t.wcetv.com/hls/gdtv.m3u8",
        source_type="hls", notes="广东卫视国际备用线（v1.0 实测 594ms） | 原名: Guangdong Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-beijing", name="北京卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://63.141.230.178:82/gslb/zbdq5.m3u8?id=bjwshd",
        source_type="hls", notes="北京卫视高清流（v0.83 滑窗实测 938ms） | 原名: Beijing Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-shenzhen", name="深圳卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/szwshd.m3u8",
        source_type="hls", notes="深圳卫视高清流（v0.83 滑窗实测 640ms） | 原名: Shenzhen Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-hebei-1", name="河北卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://event.pull.hebtv.com/jishi/weishi_tingyun.m3u8",
        source_type="hls", notes="河北卫视官方高清流（v1.0 实测 530ms） | 原名: Hebei Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-hebei-2", name="河北卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="https://event.pull.hebtv.com/live/live101.m3u8",
        source_type="hls", notes="河北卫视官方备用流（v0.83 滑窗实测 734ms）",
    ),
    LiveChannel(
        key="cn-sat-anhui-1", name="安徽卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/ahwshd.m3u8",
        source_type="hls", notes="安徽卫视高清流（v0.83 滑窗实测 610ms） | 原名: Anhui Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-anhui-2", name="安徽卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://38.75.136.137:98/gslb/dsdqbv/ahwshd.m3u8?auth=test20251009",
        source_type="hls", notes="安徽卫视高清备用线（v1.0 实测 671ms）",
    ),
    LiveChannel(
        key="cn-sat-henan", name="河南卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/hawshd.m3u8",
        source_type="hls", notes="河南卫视高清流（v0.83 滑窗实测 610ms） | 原名: Henan Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-hubei", name="湖北卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/hbwshd.m3u8",
        source_type="hls", notes="湖北卫视高清流（v0.83 滑窗实测 640ms） | 原名: Hubei Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-jilin", name="吉林卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://221.7.175.154:8445/tsfile/live/1014_1.m3u8?key=txiptv&playlive=1&authid=0",
        source_type="hls", notes="吉林卫视高码率流（v0.83 滑窗实测 265ms） | 原名: Jilin Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-hlj", name="黑龙江卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/hljwshd.m3u8",
        source_type="hls", notes="黑龙江卫视高清流（v0.83 滑窗实测 640ms） | 原名: Heilongjiang Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-guangxi", name="广西卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/gxwshd.m3u8",
        source_type="hls", notes="广西卫视高清流（v0.83 滑窗实测 640ms） | 原名: Guangxi Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-hainan", name="海南卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://38.75.136.137:98/gslb/dsdqbv/hnwshd.m3u8?auth=test20251009",
        source_type="hls", notes="海南卫视高清流（v1.0 实测 688ms） | 原名: Hainan Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-hainan-2", name="海南卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/lywshd.m3u8",
        source_type="hls", notes="海南卫视备用线（v1.0 实测 780ms） | 原名: Hainan Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-shaanxi", name="陕西卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://107.150.60.122/live/snwshd.m3u8",
        source_type="hls", notes="陕西卫视高清流（v0.83 滑窗实测 656ms） | 原名: Shaanxi Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-shanxi", name="山西卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://63.141.230.178:82/gslb/zbdq5.m3u8?id=sxwshd",
        source_type="hls", notes="山西卫视高清流（v0.83 滑窗实测） | 原名: Shanxi Satellite TV",
    ),
    LiveChannel(
        key="cn-sat-xiamen", name="厦门卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="卫视", url="http://192.151.150.154/live/xmws.m3u8",
        source_type="hls", notes="厦门卫视高清流（v0.83 滑窗实测 610ms）",
    ),
    # ---- v1.1.0 S12 实网探活扩容（央视多备线 / 数字高清专台 / 全球财经与省市公开流） ----
    LiveChannel(
        key="cn-s12-cctv4-3", name="CCTV-4 中文国际 线路3", provider="大陆精选", country="中国大陆",
        language="中文", category="综合频道", url="http://74.91.26.218:82/live/cctv4hd.m3u8",
        source_type="hls", notes="央视四套中文国际高清备用线 3（v1.1.0 实测 828ms）", tvg_id="CCTV4Asia.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv4-eu", name="CCTV-4 中文国际 线路4", provider="大陆精选", country="中国大陆",
        language="中文", category="综合频道", url="https://r.eu.cdn-redge.media/livehls/oeu/mt/live/cctv_4/live.livx/playlist.m3u8",
        source_type="hls", notes="央视四套欧洲公开备用线 4（v1.1.0 实测）", tvg_id="CCTV4Europe.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv6-2", name="CCTV-6 电影 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="影视剧场", url="http://69.30.245.50/live/cctv6.m3u8",
        source_type="hls", notes="央视电影频道高清备用线 2（v1.1.0 实测 812ms）", tvg_id="CCTV6.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv8-3", name="CCTV-8 电视剧 线路3", provider="大陆精选", country="中国大陆",
        language="中文", category="影视剧场", url="http://74.91.26.218:82/live/cctv8hd.m3u8",
        source_type="hls", notes="央视电视剧频道高清备用线 3（v1.1.0 实测 875ms）", tvg_id="CCTV8.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv10-2", name="CCTV-10 科教 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录科教", url="http://74.91.26.218:82/live/cctv10hd.m3u8",
        source_type="hls", notes="央视科教频道高清备用线 2（v1.1.0 实测 1062ms）", tvg_id="CCTV10.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv12-2", name="CCTV-12 社会与法 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录科教", url="http://74.91.26.218:82/live/cctv12hd.m3u8",
        source_type="hls", notes="央视社会与法高清备用线 2（v1.1.0 实测 1094ms）", tvg_id="CCTV12.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv14-2", name="CCTV-14 少儿 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="动漫少儿", url="http://74.91.26.218:82/live/cctv14hd.m3u8",
        source_type="hls", notes="央视少儿频道 1080P 备用线 2（v1.1.0 实测 1171ms）", tvg_id="CCTV14.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv15-2", name="CCTV-15 音乐 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="音乐生活", url="http://74.91.26.218:82/live/cctv15hd.m3u8",
        source_type="hls", notes="央视音乐频道高清备用线 2（v1.1.0 实测 1092ms）", tvg_id="CCTV15.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv17-2", name="CCTV-17 农业农村 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录科教", url="http://74.91.26.218:82/live/cctv17hd.m3u8",
        source_type="hls", notes="央视农业农村 1080P 备用线 2（v1.1.0 实测 766ms）", tvg_id="CCTV17.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cgtn-biz", name="CGTN Global Biz (1080p)", provider="大陆精选", country="中国大陆",
        language="英语", category="财经商业", url="https://fastlive.cctvplus.com/out/v1/2b3d8a0c805d437f9dc85b764c2ac599/index.m3u8",
        source_type="hls", notes="CGTN 全球财经 1080P 官方流（v1.1.0 实测 1421ms）", tvg_id="CGTNGlobalBiz.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv-sjdl", name="CCTV 世界地理 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录科教", url="http://38.75.136.137:98/gslb/dsdqpub/sjdl.m3u8?auth=testpub",
        source_type="hls", notes="央视世界地理 1080P 纪录频道（v1.1.0 实测 562ms）", tvg_id="CCTVWorldGeography.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-cctv-fyjc", name="CCTV 风云剧场 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="影视剧场", url="http://38.75.136.137:98/gslb/dsdqpub/fyjc.m3u8?auth=testpub",
        source_type="hls", notes="央视风云剧场 1080P 频道（v1.1.0 实测 718ms）", tvg_id="CCTVStormTheater.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv-dyjc", name="CCTV 第一剧场 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="影视剧场", url="http://38.75.136.137:98/gslb/dsdqpub/dyjc.m3u8?auth=testpub",
        source_type="hls", notes="央视第一剧场 1080P 频道（v1.1.0 实测 781ms）", tvg_id="CCTVTheFirstTheater.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv-hjjc", name="CCTV 怀旧剧场 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="影视剧场", url="http://38.75.136.137:98/gslb/dsdqpub/hjjc.m3u8?auth=testpub",
        source_type="hls", notes="央视怀旧剧场 1080P 频道（v1.1.0 实测 781ms）", tvg_id="CCTVNostalgiaTheater.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv-fyyy", name="CCTV 风云音乐 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="音乐生活", url="http://38.75.136.137:98/gslb/dsdqpub/fyyy.m3u8?auth=testpub",
        source_type="hls", notes="央视风云音乐 1080P 频道（v1.1.0 实测 765ms）", tvg_id="CCTVStormMusic.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv-fyzq", name="CCTV 风云足球 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="体育赛事", url="http://38.75.136.137:98/gslb/dsdqpub/fyzq.m3u8?auth=testpub",
        source_type="hls", notes="央视风云足球 1080P 频道（v1.1.0 实测 812ms）", tvg_id="CCTVStormFootball.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cctv-ystq", name="CCTV 央视台球 (1080p)", provider="大陆精选", country="中国大陆",
        language="中文", category="体育赛事", url="http://38.75.136.137:98/gslb/dsdqpub/ystq.m3u8?auth=testpub",
        source_type="hls", notes="央视台球 1080P 频道（v1.1.0 实测 733ms）", tvg_id="CCTVBilliards.cn@HD",
    ),
    LiveChannel(
        key="cn-s12-cetv3", name="CETV-3 中国教育三台", provider="大陆精选", country="中国大陆",
        language="中文", category="纪录科教", url="http://38.75.136.137:98/gslb/dsdqpub/cetv3.m3u8?auth=testpub",
        source_type="hls", notes="中国教育电视台三套（v1.1.0 实测 577ms）", tvg_id="CETV3.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-xiamen-2", name="厦门卫视 线路2", provider="大陆精选", country="中国大陆",
        language="中文", category="综合频道", url="http://ip1.xiaomidadi.cn:8004/pull/7PXtTuHrH6KsOblC/hls.m3u8",
        source_type="hls", notes="厦门卫视公开备用线 2（v1.1.0 实测 218ms）", tvg_id="XiamenStarTVChina.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-straits", name="海峡卫视", provider="大陆精选", country="中国大陆",
        language="中文", category="综合频道", url="http://ip1.xiaomidadi.cn:8004/pull/Jz1noGIw0vdIts18/hls.m3u8",
        source_type="hls", notes="福建海峡卫视公开流（v1.1.0 实测 296ms）", tvg_id="FujianStraitsTV.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-guangzhou", name="广州综合", provider="大陆精选", country="中国大陆",
        language="粤语 / 中文", category="综合频道", url="https://tencentplaybusiness.gztv.com/live/zonghes.m3u8",
        source_type="hls", notes="广州广播电视台综合频道官方流（v1.1.0 实测 702ms）", tvg_id="GuangzhouTV.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-neimenggu", name="内蒙古卫视", provider="大陆精选", country="中国大陆",
        language="中文 / 蒙语", category="综合频道", url="https://cdn4.skygo.mn/live/disk1/NeigMGL/HLSv3-FTA/NeigMGL.m3u8",
        source_type="hls", notes="内蒙古卫视公开流（v1.1.0 实测 656ms）", tvg_id="NeiMonggolTV.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-kangba", name="康巴卫视", provider="大陆精选", country="中国大陆",
        language="中文 / 藏语", category="综合频道", url="http://110.185.237.164:8888/hls/30/index.m3u8",
        source_type="hls", notes="康巴卫视公开流（v1.1.0 实测 312ms）", tvg_id="KangbaTV.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-harbin-news", name="哈尔滨新闻综合", provider="大陆精选", country="中国大陆",
        language="中文", category="新闻资讯", url="https://stream.hrbtv.net/xwzh/playlist.m3u8",
        source_type="hls", notes="哈尔滨电视台新闻综合官方流（v1.1.0 实测 764ms）", tvg_id="HarbinComprehensiveNewsChannel.cn@SD",
    ),
    LiveChannel(
        key="cn-s12-harbin-movie", name="哈尔滨影视", provider="大陆精选", country="中国大陆",
        language="中文", category="影视剧场", url="https://stream.hrbtv.net/yspd/playlist.m3u8",
        source_type="hls", notes="哈尔滨电视台影视频道官方流（v1.1.0 实测 672ms）", tvg_id="HarbinMovieChannel.cn@SD",
    ),
)

REGIONAL_VERIFIED_CHANNELS: dict[str, tuple[LiveChannel, ...]] = {
    "tw": (
        LiveChannel(
            key='reg-tw-tvbs-news', name='TVBS 新闻台', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='http://61.221.215.25:8800/hls/9/index.m3u8', source_type='hls', notes='台湾精选（v1.0 实测 140ms）', tvg_id='TVBS新闻台',
        ),
        LiveChannel(
            key='reg-tw-ftv-news-2', name='民视新闻台 线路2', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='http://38.64.72.148/hls/modn/list/4012/playlist.m3u8', source_type='hls', notes='民视新闻 1080P 备用线（v1.0 实测 875ms）', tvg_id='民视新闻台',
        ),
        LiveChannel(
            key='reg-tw-ftv-news-3', name='民视新闻台 线路3', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='http://38.64.72.148/hls/modn/list/4012/chunklist1.m3u8', source_type='hls', notes='民视新闻备用线 3（v1.0 实测 734ms）', tvg_id='民视新闻台',
        ),
        LiveChannel(
            key='reg-tw-ebc-super-2', name='东森超视 线路2', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://38.64.72.148/hls/modn/list/2013/playlist.m3u8', source_type='hls', notes='东森超视 1080P 备用线（v1.0 实测 1047ms）', tvg_id='东森超视',
        ),
        LiveChannel(
            key='reg-tw-ebc-super-3', name='东森超视 线路3', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://38.64.72.148/hls/modn/list/2013/chunklist0.m3u8', source_type='hls', notes='东森超视备用线 3（v1.0 实测 734ms）', tvg_id='东森超视',
        ),
        LiveChannel(
            key='reg-tw-ebc-us-2', name='东森美洲 线路2', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://38.64.72.148/hls/modn/list/2015/playlist.m3u8', source_type='hls', notes='东森美洲 1080P 备用线（v1.0 实测 828ms）',
        ),
        LiveChannel(
            key='reg-tw-ebc-us-3', name='东森美洲 线路3', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://38.64.72.148/hls/modn/list/2015/chunklist1.m3u8', source_type='hls', notes='东森美洲备用线 3（v1.0 实测 703ms）',
        ),
        LiveChannel(
            key='reg-tw-wxtv', name='唯心电视 WXTV', provider='台湾精选', country='台湾',
            language='中文', category='文化', url='https://mobile.ccdntech.com/transcoder/_definst_/vod164_Live/live/chunklist_w1177047531.m3u8', source_type='hls', notes='台湾唯心电视公开流（v0.83 滑窗实测 452ms）',
        ),
        LiveChannel(
            key='reg-tw-fd713ad9df', name='纬来精采', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://61.221.215.25:8800/hls/48/index.m3u8', source_type='hls', logo='https://gitee.com/suxuang/epglogo/raw/master/gangaotai/Weilai7.png', notes='台湾精选（v0.86 实测 77ms）', tvg_id='纬来精采',
        ),
        LiveChannel(
            key='reg-tw-d3b8dd3a64', name='三立戏剧', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://61.221.215.25:8800/hls/41/index.m3u8', source_type='hls', notes='台湾精选（v0.86 实测 94ms）', tvg_id='三立戏剧',
        ),
        LiveChannel(
            key='reg-tw-d6479424e8', name='人间卫视', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://61.216.67.119:1935/bltvhd/bltv1/chunklist_w1266569526.m3u', source_type='hls', logo='https://gitee.com/suxuang/TVlogo/raw/main/img/BLTV.png', notes='台湾精选（v0.86 实测 280ms）',
        ),
        LiveChannel(
            key='reg-tw-bltv-2', name='人间卫视 线路2', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://5ddce30eb4b55.streamlock.net/bltvhd/bltv1/chunklist_w511254805.m3u8', source_type='hls', logo='https://gitee.com/suxuang/TVlogo/raw/main/img/BLTV.png', notes='人间卫视公开备用线 2（v1.0 实测 328ms）',
        ),
        LiveChannel(
            key='reg-tw-bltv-3', name='人间卫视 线路3', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='http://61.216.67.119:1935/bltvhd/bltv1/playlist.m3u8', source_type='hls', logo='https://gitee.com/suxuang/TVlogo/raw/main/img/BLTV.png', notes='人间卫视公开备用线 3（v1.0 实测 640ms）',
        ),
        LiveChannel(
            key='reg-tw-719d14f871', name='大爱电视', provider='台湾精选', country='台湾',
            language='中文', category='纪录科教', url='https://pull.daaiplus.com/live-DAAIPLUS/live-DAAIPLUS_HD.m3u8', source_type='hls', logo='https://i.imgur.com/YC7JCHo.png', notes='台湾精选（v0.86 实测 546ms）', tvg_id='DAAITV.id@SD',
        ),
        LiveChannel(
            key='reg-tw-daai-2', name='大爱电视 线路2', provider='台湾精选', country='台湾',
            language='中文', category='纪录科教', url='https://pull.daaiplus.com/live-DAAIPLUS/live-DAAIPLUS_SD.m3u8', source_type='hls', logo='https://i.imgur.com/YC7JCHo.png', notes='大爱电视官方备用线（v1.0 实测 1109ms）', tvg_id='DAAITV.id@SD',
        ),
        LiveChannel(
            key='reg-tw-1504e2da0a', name='Supreme Master TV (720p)', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://lbs-us1.suprememastertv.com/720p.m3u8', source_type='hls', logo='https://i.imgur.com/kFMHayP.png', notes='台湾精选（v0.86 实测 829ms）', tvg_id='SupremeMasterTV.tw@SD',
        ),
        LiveChannel(
            key='reg-tw-ac2803d320', name='NTD TV Asia-Pacific', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://live.ntdtv.com/aplive200/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/iyFXcDy.png', notes='台湾精选（v0.86 实测 1015ms）', tvg_id='NTDTVAsiaPacific.us@SD',
        ),
        LiveChannel(
            key='reg-tw-yt-tvbs', name='TVBS 新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@TVBSNEWS01/live', source_type='youtube_live', notes='TVBS 新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-yt-ebc', name='东森新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@newsebc/live', source_type='youtube_live', notes='东森新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-yt-ftv', name='民视新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@FTV_News/live', source_type='youtube_live', notes='民视新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-yt-set', name='三立新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@setn/live', source_type='youtube_live', notes='三立新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-yt-cts', name='华视新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@CTS_NEWS/live', source_type='youtube_live', notes='华视新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-yt-pts', name='公视新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@PNNPTS/live', source_type='youtube_live', notes='公视新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-yt-mnews', name='镜新闻 24H 官方直播', provider='台湾精选', country='台湾',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@mnews-tw/live', source_type='youtube_live', notes='镜新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-tw-s12-ntd-cn', name='NTD TV Asia-Pacific 线路2', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://live.ntdtv.com/cnlive900/playlist.m3u8', source_type='hls', notes='华语综合公开流备用线（v1.1.0 实测 156ms）', tvg_id='NTDTVChina.us@SD',
        ),
        LiveChannel(
            key='reg-tw-s12-ntd-hd', name='NTD TV 华语高清 (1080p)', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://ntd02.akamaized.net/HD-NY/index.m3u8', source_type='hls', notes='Akamai 1080P 华语综合公开流（v1.1.0 实测 921ms）', tvg_id='NTDTV.us@East',
        ),
        LiveChannel(
            key='reg-tw-s12-wcetv', name='银视网华语综合 WCETV', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://h5cul1yar48um3t.wcetv.com/hls/wcetv318.m3u8', source_type='hls', notes='海外华语综合公开流（v1.1.0 实测 608ms）', tvg_id='WCETVDigitalChannel318.us@SD',
        ),
        LiveChannel(
            key='reg-tw-s12-angel-cn', name='Angel TV 华语台 (720p)', provider='台湾精选', country='台湾',
            language='中文', category='综合频道', url='https://janya-digimix.akamaized.net/vglive-sk-999451/chinese/ngrp:angelchinese_all/playlist.m3u8', source_type='hls', notes='Akamai 华语文化公开流（v1.1.0 实测 1343ms）', tvg_id='AngelTV.in@Chinese',
        ),
    ),
    "hk": (
        LiveChannel(
            key='reg-hk-hoytv', name='HOY TV 77台', provider='香港精选', country='香港',
            language='粤语', category='综合', url='http://r.jdshipin.com/sFw4S', source_type='hls', notes='香港 HOY TV 综合台（v0.83 滑窗实测 578ms）',
        ),
        LiveChannel(
            key='reg-hk-hoytv-2', name='HOY TV 77台 线路2', provider='香港精选', country='香港',
            language='粤语', category='综合', url='http://php.jdshipin.com/TVOD/iptv.php?id=hoytv', source_type='hls', notes='香港 HOY TV 综合台备用线（v1.0 实测 938ms）',
        ),
        LiveChannel(
            key='reg-hk-pearl-1', name='明珠台 1080P', provider='香港精选', country='香港',
            language='英语', category='综合', url='http://r.jdshipin.com/jUx8K', source_type='hls', notes='TVB 明珠台 1080P（v0.83 滑窗实测）',
        ),
        LiveChannel(
            key='reg-hk-pearl-2', name='明珠台 线路2', provider='香港精选', country='香港',
            language='英语', category='综合', url='http://php.jdshipin.com/TVOD/iptv.php?id=mzt2', source_type='hls', notes='TVB 明珠台 1080P 备用线（v0.83 滑窗实测）',
        ),
        LiveChannel(
            key='reg-hk-tvb-ent', name='TVB 娱乐新闻台', provider='香港精选', country='香港',
            language='粤语', category='新闻', url='http://php.jdshipin.com/TVOD/iptv.php?id=tvbylxw', source_type='hls', notes='TVB 娱乐新闻台（v0.83 滑窗实测）',
        ),
        LiveChannel(
            key='reg-hk-phoenix-cn-2', name='凤凰中文 线路2', provider='香港精选', country='香港',
            language='中文', category='综合', url='http://r.jdshipin.com/cCCzW', source_type='hls', notes='凤凰卫视中文台备用线（v0.83 滑窗实测）',
        ),
        LiveChannel(
            key='reg-hk-8d63029a7f', name='凤凰中文台', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://101.35.240.114:88/phenix.php?id=fhzw', source_type='stream', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/凤凰中文台.png', notes='香港精选（v0.86 实测 594ms）', user_agent='iPhone', tvg_id='凤凰中文',
        ),
        LiveChannel(
            key='reg-hk-phoenix-info-3', name='凤凰资讯 线路3', provider='香港精选', country='香港',
            language='中文', category='新闻资讯', url='http://101.35.240.114:88/phenix.php?id=fhzx', source_type='stream', notes='凤凰卫视资讯台备用线 3（v1.0 实测 500ms）', user_agent='iPhone', tvg_id='凤凰资讯',
        ),
        LiveChannel(
            key='reg-hk-04dfe8bc6c', name='TVB翡翠台 1080P', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://php.jdshipin.com:8880/TVOD/iptv.php?id=fct3', source_type='hls', logo='https://live.fanmingming.cn/tv/翡翠台.png', notes='香港精选（v0.86 实测 764ms）', tvg_id='TVB翡翠台',
        ),
        LiveChannel(
            key='reg-hk-7ffecf0eb8', name='无线新闻', provider='香港精选', country='香港',
            language='粤语 / 中文', category='新闻资讯', url='https://h5cdn3.kylintv.tv/live/tvbnews_iphone.m3u8', source_type='hls', logo='https://www.xn--rgv465a.top/tvlogo/无线新闻.png', notes='香港精选（v0.86 实测 984ms）', tvg_id='无线新闻台',
        ),
        LiveChannel(
            key='reg-hk-tvb-news-2', name='无线新闻 线路2', provider='香港精选', country='香港',
            language='粤语 / 中文', category='新闻资讯', url='http://r.jdshipin.com/CkuBd', source_type='hls', notes='无线新闻备用线 2（v1.0 实测 686ms）', tvg_id='无线新闻台',
        ),
        LiveChannel(
            key='reg-hk-0e5cc8565a', name='TVB Plus', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/ndGgS', source_type='hls', notes='香港精选（v0.86 实测 985ms）',
        ),
        LiveChannel(
            key='reg-hk-d1539ca263', name='ViuTV', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/vSJvl', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/ViuTV.png', notes='香港精选（v0.86 实测 1061ms）',
        ),
        LiveChannel(
            key='reg-hk-viutv-2', name='ViuTV 线路2', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://php.jdshipin.com/TVOD/iptv.php?id=viutv', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/ViuTV.png', notes='ViuTV 1080i 备用线 2（v1.0 实测 1265ms）',
        ),
        LiveChannel(
            key='reg-hk-viutv-3', name='ViuTV 线路3', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://php.jdshipin.com/TVOD/iptv.php?id=viutv2', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/ViuTV.png', notes='ViuTV 1080i 备用线 3（v1.0 实测 1108ms）',
        ),
        LiveChannel(
            key='reg-hk-ad4f3fd644', name='华丽翡翠台', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/thuYX', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/华丽翡翠台.png', notes='香港精选（v0.86 实测 1219ms）',
        ),
        LiveChannel(
            key='reg-hk-4283fc0384', name='凤凰香港', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/yDoTN', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/凤凰香港台.png', notes='香港精选（v0.86 实测 1281ms）',
        ),
        LiveChannel(
            key='reg-hk-phoenix-hk-2', name='凤凰香港 线路2', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/NfC0f', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/凤凰香港台.png', notes='凤凰香港备用线 2（v1.0 实测 1953ms）',
        ),
        LiveChannel(
            key='reg-hk-eceb3262aa', name='凤凰香港台', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://php.jdshipin.com/TVOD/iptv.php?id=fhhk', source_type='hls', logo='https://live.fanmingming.cn/tv/凤凰香港频道.png', notes='香港精选（v0.86 实测 2047ms）',
        ),
        LiveChannel(
            key='reg-hk-6de7ed8a51', name='无线新闻台', provider='香港精选', country='香港',
            language='粤语 / 中文', category='新闻资讯', url='http://php.jdshipin.com/TVOD/iptv.php?id=wxxw', source_type='hls', logo='https://live.fanmingming.cn/tv/无线新闻台.png', notes='香港精选（v0.86 实测 2170ms）',
        ),
        LiveChannel(
            key='reg-hk-rthk31-2', name='港台电视 31 线路2', provider='香港精选', country='香港',
            language='粤语', category='综合频道', url='https://rthklive1-lh.akamaihd.net/i/rthk31_1@167495/master.m3u8', source_type='hls', notes='港台电视 31 官方 Akamai 备用流（v1.0 实测 250ms）', tvg_id='RTHKTV31',
        ),
        LiveChannel(
            key='reg-hk-rthk32-1', name='港台电视 32', provider='香港精选', country='香港',
            language='粤语', category='新闻资讯', url='http://php.jdshipin.com:8880/TVOD/iptv.php?id=rthk32', source_type='hls', notes='港台电视 32 实时资讯流（v1.0 实测 875ms）', tvg_id='RTHKTV32',
        ),
        LiveChannel(
            key='reg-hk-rthk32-2', name='港台电视 32 线路2', provider='香港精选', country='香港',
            language='粤语', category='新闻资讯', url='https://cdn5.163189.xyz/live/rthk32/stream.m3u8', source_type='hls', notes='港台电视 32 备用线 2（v1.0 实测 1438ms）', tvg_id='RTHKTV32',
        ),
        LiveChannel(
            key='reg-hk-4b7d5b039b', name='美亚C+', provider='香港精选', country='香港',
            language='粤语 / 中文', category='综合频道', url='http://ottproxy2.ist.ooo/livehls/MOB-U1-NO/03.m3u8', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/logo/美亚C.png', notes='香港精选（v0.86 实测 109ms）', tvg_id='美亚C+',
        ),
        LiveChannel(
            key='reg-hk-bloomberg-asia', name='Bloomberg TV Asia (720p)', provider='香港精选', country='香港',
            language='英语', category='财经商业', url='https://bloomberg.com/media-manifest/streams/asia.m3u8', source_type='hls', notes='彭博亚洲财经公开流（v1.0 实测 765ms）',
        ),
        LiveChannel(
            key='reg-hk-yt-phoenix', name='凤凰卫视官方 24H 直播', provider='香港精选', country='香港',
            language='中文', category='新闻资讯', url='https://www.youtube.com/@phoenixtv/live', source_type='youtube_live', notes='凤凰卫视 YouTube 原生直播',
        ),
        LiveChannel(
            key='reg-hk-s12-kix', name='KIX 动作电影台 (1080p)', provider='香港精选', country='香港',
            language='粤语 / 英语', category='影视剧场', url='https://freem3u.xyz/api/live/play.m3u8?vid=9901', source_type='hls', notes='香港 KIX 1080P 动作影剧公开流（v1.1.0 实测 1718ms）', tvg_id='KIX.hk@SD',
        ),
        LiveChannel(
            key='reg-hk-s12-bloomberg-asia-2', name='Bloomberg TV Asia 线路2', provider='香港精选', country='香港',
            language='英语', category='财经商业', url='https://bloomberg.com/media-manifest/streams/asia-event.m3u8', source_type='hls', notes='彭博亚洲财经官方备用流（v1.1.0 实测 952ms）', tvg_id='BloombergTV.us@AsiaLiveEvent',
        ),
        LiveChannel(
            key='reg-hk-s12-closeup-cn', name='Close-Up China 人文纪实 (1080p)', provider='香港精选', country='香港',
            language='英语 / 中文', category='纪录科教', url='https://fastlive.cctvplus.com/out/v1/8b4721e0e55f41c0b6dc1f62a79f4a2d/index.m3u8', source_type='hls', notes='人文纪实 1080P 公开流（v1.1.0 实测 812ms）', tvg_id='CloseUpChina.cn@SD',
        ),
        LiveChannel(
            key='reg-hk-s12-discover-cn', name='Discovering China 探索纪实 (1080p)', provider='香港精选', country='香港',
            language='英语 / 中文', category='纪录科教', url='https://fastlive.cctvplus.com/out/v1/8442c3bfd4c64a3984389328f6087879/index.m3u8', source_type='hls', notes='自然与文化探索 1080P 公开流（v1.1.0 实测 1014ms）', tvg_id='DiscoveringChina.cn@SD',
        ),
        LiveChannel(
            key='reg-hk-s12-china-travel', name='China Travel 环球文旅 (1080p)', provider='香港精选', country='香港',
            language='英语 / 中文', category='音乐生活', url='https://fastlive.cctvplus.com/out/v1/ca6f9297b7314a63959435028af287fc/index.m3u8', source_type='hls', notes='文旅风光 1080P 公开流（v1.1.0 实测 1172ms）', tvg_id='ChinaTravel.cn@SD',
        ),
    ),
    "mo": (
        LiveChannel(
            key='reg-mo-c127f435ce', name='澳视澳门', provider='澳门精选', country='澳门',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/n2YZI', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/澳视澳门.png', notes='澳门精选（v0.86 实测 875ms）',
        ),
        LiveChannel(
            key='reg-mo-oumun-2', name='澳视澳门 线路2', provider='澳门精选', country='澳门',
            language='粤语 / 中文', category='综合频道', url='http://php.jdshipin.com:8880/TVOD/iptv.php?id=asam', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/澳视澳门.png', notes='澳视澳门备用线路 2（v1.0 实测 1813ms）',
        ),
        LiveChannel(
            key='reg-mo-a58673309f', name='澳视卫星', provider='澳门精选', country='澳门',
            language='粤语 / 中文', category='综合频道', url='http://r.jdshipin.com/QFhCq', source_type='hls', logo='https://gitee.com/suxuang/logo/raw/master/mylogo/澳视卫星.png', notes='澳门精选（v0.86 实测 952ms）',
        ),
        LiveChannel(
            key='reg-mo-a75d29999b', name='澳门卫视', provider='澳门精选', country='澳门',
            language='粤语 / 中文', category='综合频道', url='http://php.jdshipin.com:8880/TVOD/iptv.php?id=as', source_type='hls', logo='https://gitee.com/suxuang/epglogo/raw/master/gangaotai/Aoshi1.png', notes='澳门精选（v0.86 实测 1046ms）', tvg_id='澳门卫视',
        ),
    ),
    "jp": (
        LiveChannel(
            key='reg-jp-nhk-g', name='NHK 综合 JOJG 1080i', provider='日本精选', country='日本',
            language='日语', category='综合', url='https://tv-stream-test.daydreamer-json.cc/fe8bf835820fb530467f75a9cb761504/master.m3u8', source_type='hls', notes='NHK 综合高清流（v0.83 滑窗实测 703ms）',
        ),
        LiveChannel(
            key='reg-jp-nhk-g-2', name='NHK 综合 JOJG 线路2', provider='日本精选', country='日本',
            language='日语', category='综合', url='https://tv-stream-test.daydreamer-json.cc/fe8bf835820fb530467f75a9cb761504/hevc/playlist.m3u8', source_type='hls', notes='NHK 综合高清备用线路 2（v1.0 实测 125ms）',
        ),
        LiveChannel(
            key='reg-jp-nhkworld-2', name='NHK WORLD-JAPAN 线路2', provider='日本精选', country='日本',
            language='英语 / 多语言', category='新闻资讯', url='https://masterpl.hls.nhkworld.jp/hls/w/live/smarttv.m3u8', source_type='hls', notes='NHK WORLD-JAPAN 1080P 官方备用线（v1.0 实测 109ms）',
        ),
        LiveChannel(
            key='reg-jp-nhkworld-3', name='NHK WORLD-JAPAN 线路3', provider='日本精选', country='日本',
            language='英语 / 多语言', category='新闻资讯', url='https://nhk.lls.pbs.org/index.m3u8', source_type='hls', notes='NHK WORLD-JAPAN 北美 PBS 1080P 备用线（v1.0 实测 905ms）',
        ),
        LiveChannel(
            key='reg-jp-cnnj', name='CNNj (1080p)', provider='日本精选', country='日本',
            language='日语 / 英语', category='新闻资讯', url='http://103.255.250.188:5002/cs16.m3u8?channel=zhongying&gid=cs16&token=guoziyun', source_type='hls', notes='CNNj 日本新闻频道（v1.0 实测 467ms）',
        ),
        LiveChannel(
            key='reg-jp-mtv', name='MTV Japan', provider='日本精选', country='日本',
            language='日语', category='音乐 · 娱乐', url='http://103.255.250.188:5002/cs18.m3u8?channel=zhongying&gid=cs18&token=guoziyun', source_type='hls', notes='MTV 日本频道（v0.83 滑窗实测 156ms）',
        ),
        LiveChannel(
            key='reg-jp-cn', name='Cartoon Network Japan HD', provider='日本精选', country='日本',
            language='日语', category='少儿 · 动漫', url='http://103.255.250.188:5002/cs25.m3u8?channel=zhongying&gid=cs25&token=guoziyun', source_type='hls', notes='卡通频道日本高清（v0.83 滑窗实测 172ms）',
        ),
        LiveChannel(
            key='reg-jp-disney', name='Disney Channel Japan', provider='日本精选', country='日本',
            language='日语', category='少儿 · 动漫', url='http://103.255.250.188:5002/bs24.m3u8?channel=zhongying&gid=bs24&token=guoziyun', source_type='hls', notes='迪士尼日本频道（v0.83 滑窗实测 172ms）',
        ),
        LiveChannel(
            key='reg-jp-gstv', name='GSTV 720P', provider='日本精选', country='日本',
            language='日语', category='生活 · 购物', url='https://japaneast.av.mk.io/mediakindcdn-mediakind/ca01a143-f823-4432-b670-c22ff9643ce4/index.qfm/manifest(format=m3u8-cmaf)', source_type='hls', notes='GSTV 日本官方 CMAF 流（v0.83 滑窗实测 172ms）',
        ),
        LiveChannel(
            key='reg-jp-yts', name='YTS 山形电视 1080i', provider='日本精选', country='日本',
            language='日语', category='综合', url='https://tv-stream-test.daydreamer-json.cc/stream/407fd00ebd2a059c9cd1ea3fa7156097/master.m3u8', source_type='hls', notes='YTS Yamagata TV 高清流（v0.83 滑窗实测 218ms）',
        ),
        LiveChannel(
            key='reg-jp-shopch', name='Shop Channel 日本 1080P', provider='日本精选', country='日本',
            language='日语', category='生活 · 购物', url='https://stream3.shopch.jp/HLS/master.m3u8', source_type='hls', notes='Shop Channel 官方流（v0.83 滑窗实测 655ms）',
        ),
        LiveChannel(
            key='reg-jp-shopch-2', name='Shop Channel 日本 线路2', provider='日本精选', country='日本',
            language='日语', category='生活 · 购物', url='http://stream1.shopch.jp/HLS/out2/prog_index.m3u8', source_type='hls', notes='Shop Channel 官方备用流（v1.0 实测 125ms）',
        ),
        LiveChannel(
            key='reg-jp-ba2fa5747e', name='TV Tokyo', provider='日本精选', country='日本',
            language='日语', category='综合频道', url='https://tvtokyo.mov3.co/hls/tvtokyo.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/c/c1/TV_Tokyo_%28Japanese%29_2023.svg/960px-TV_Tokyo_%28Japanese%29_2023.svg.png', notes='日本精选（v0.86 实测 1734ms）', referrer='https://mov3.co/', tvg_id='TVTokyo.jp@JOTXDTV',
        ),
        LiveChannel(
            key='reg-jp-4ae146d909', name='Nippon TV', provider='日本精选', country='日本',
            language='日语', category='综合频道', url='https://ntv5.mov3.co/hls/ntv.m3u8', source_type='hls', logo='https://i.imgur.com/IxD8V5X.png', notes='日本精选（v0.86 实测 1750ms）', referrer='https://mov3.co/', tvg_id='NipponTV.jp@JOAXDTV',
        ),
        LiveChannel(
            key='reg-jp-c3204fde46', name='TV Asahi', provider='日本精选', country='日本',
            language='日语', category='综合频道', url='https://tvasahi.mov3.co/hls/tvasahi.m3u8', source_type='hls', logo='https://i.imgur.com/YCqB5Kj.png', notes='日本精选（v0.86 实测 1875ms）', referrer='https://mov3.co/', tvg_id='TVAsahi.jp@JOEXDTV',
        ),
        LiveChannel(
            key='reg-jp-4068b31504', name='Fuji TV', provider='日本精选', country='日本',
            language='日语', category='综合频道', url='https://fujitv4.mov3.co/hls/fujitv.m3u8', source_type='hls', logo='https://i.imgur.com/sEWDmMD.png', notes='日本精选（v0.86 实测 1905ms）', referrer='https://mov3.co/', tvg_id='FujiTV.jp@JOCXDTV',
        ),
        LiveChannel(
            key='reg-jp-dd710f9ff4', name='TV-U Yamagata (1080i)', provider='日本精选', country='日本',
            language='日语', category='综合频道', url='https://tv-stream-test.daydreamer-json.cc/stream/1668b5a43560598b385ccf33fd2d5f43/master.m3u8', source_type='hls', logo='https://i.imgur.com/9yZe76d.png', notes='日本精选（v0.86 实测 1281ms）', tvg_id='TVUYamagata.jp@JOWIDTV',
        ),
        LiveChannel(
            key='reg-jp-856b7d7c2f', name='Sakuranbo TV (1080i)', provider='日本精选', country='日本',
            language='日语', category='综合频道', url='https://tv-stream-test.daydreamer-json.cc/stream/bd2dd29080c36c9b01338d329156febe/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/a/a8/SAY_logo_1997.svg', notes='日本精选（v0.86 实测 1344ms）', tvg_id='SakuranboTV.jp@JOCYDTV',
        ),
        LiveChannel(
            key='reg-jp-yt-ann', name='ANNnewsCH 24H 官方直播', provider='日本精选', country='日本',
            language='日语', category='新闻资讯', url='https://www.youtube.com/@ANNnewsCH/live', source_type='youtube_live', notes='朝日电视台 ANN 新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-jp-yt-tbs', name='TBS NEWS DIG 24H 官方直播', provider='日本精选', country='日本',
            language='日语', category='新闻资讯', url='https://www.youtube.com/@tbsnewsdig/live', source_type='youtube_live', notes='TBS NEWS DIG YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-jp-yt-ntv24', name='日テレNEWS24 官方直播', provider='日本精选', country='日本',
            language='日语', category='新闻资讯', url='https://www.youtube.com/@ntv_news/live', source_type='youtube_live', notes='日本电视台 NEWS24 YouTube 原生直播',
        ),
        LiveChannel(
            key='reg-jp-yt-fnn', name='FNNプライムオンライン 官方直播', provider='日本精选', country='日本',
            language='日语', category='新闻资讯', url='https://www.youtube.com/@FNNnewsCH/live', source_type='youtube_live', notes='富士新闻网 FNN YouTube 原生直播',
        ),
        LiveChannel(
            key='reg-jp-yt-wni', name='Weathernews LiVE 24H 官方直播', provider='日本精选', country='日本',
            language='日语', category='新闻资讯', url='https://www.youtube.com/@weathernews/live', source_type='youtube_live', notes='Weathernews 气象新闻 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-jp-yt-ytv', name='読売テレビニュース 官方直播', provider='日本精选', country='日本',
            language='日语', category='新闻资讯', url='https://www.youtube.com/@ytv_news/live', source_type='youtube_live', notes='读卖电视台新闻 YouTube 原生直播',
        ),
        LiveChannel(
            key='reg-jp-s12-nhkworld-5', name='NHK WORLD-JAPAN 线路5', provider='日本精选', country='日本',
            language='英语 / 多语言', category='新闻资讯', url='https://fta.ektv.in/live/417/master.m3u8', source_type='hls', notes='NHK WORLD-JAPAN 1080P 备用线 5（v1.1.0 实测 812ms）', tvg_id='NHKWorldJapan.jp@SD',
        ),
        LiveChannel(
            key='reg-jp-s12-nhkworld-6', name='NHK WORLD-JAPAN 线路6', provider='日本精选', country='日本',
            language='英语 / 多语言', category='新闻资讯', url='http://170.83.16.50/NHK_WORLD/index.m3u8', source_type='hls', notes='NHK WORLD-JAPAN 720P 备用线 6（v1.1.0 实测 1110ms）', tvg_id='NHKWorldJapan.jp@HD',
        ),
        LiveChannel(
            key='reg-jp-s12-nhkworld-7', name='NHK WORLD-JAPAN 线路7', provider='日本精选', country='日本',
            language='英语 / 多语言', category='新闻资讯', url='https://freem3u.xyz/api/live/play.m3u8?vid=106', source_type='hls', notes='NHK WORLD-JAPAN 1080P 备用线 7（v1.1.0 实测 1656ms）', tvg_id='NHKWorldJapan.jp@HD',
        ),
    ),
    "kr": (
        LiveChannel(
            key='reg-kr-ebs2', name='EBS 2TV', provider='韩国精选', country='韩国',
            language='韩语', category='教育 · 少儿', url='https://ebsonair.ebs.co.kr/ebs2familypc/familypc1m/playlist.m3u8', source_type='hls', notes='EBS 2TV 官方教育流（v0.83 滑窗实测 406ms）',
        ),
        LiveChannel(
            key='reg-kr-ebs1-2', name='EBS 1TV 线路2', provider='韩国精选', country='韩国',
            language='韩语', category='教育 · 少儿', url='https://ebsonair.ebs.co.kr/groundwavefamilypc/familypc1m/playlist.m3u8', source_type='hls', notes='EBS 1TV 地面波官方备用流（v1.0 实测 296ms）',
        ),
        LiveChannel(
            key='reg-kr-ebs-plus1', name='EBS Plus 1', provider='韩国精选', country='韩国',
            language='韩语', category='教育 · 少儿', url='https://ebsonair.ebs.co.kr/plus1familypc/familypc1m/playlist.m3u8', source_type='hls', notes='EBS Plus 1 官方流（v0.83 滑窗实测 421ms）',
        ),
        LiveChannel(
            key='reg-kr-ebs-plus2', name='EBS Plus 2', provider='韩国精选', country='韩国',
            language='韩语', category='教育 · 少儿', url='https://ebsonair.ebs.co.kr/plus2familypc/familypc1m/playlist.m3u8', source_type='hls', notes='EBS Plus 2 官方教育流（v1.0 实测 328ms）',
        ),
        LiveChannel(
            key='reg-kr-kbs-world', name='KBS World (720p)', provider='韩国精选', country='韩国',
            language='韩语 / 英语', category='综合频道', url='https://stream8.cinerama.uz/1448/playlist.m3u8', source_type='hls', notes='KBS World 国际频道（v1.0 实测 1391ms）', tvg_id='KBSWorld.kr',
        ),
        LiveChannel(
            key='reg-kr-tvchosun1', name='TV Chosun (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://onair.cdn.tvchosun.com/origin1/_definst_/tvchosun_s1/playlist.m3u8', source_type='hls', notes='TV Chosun 综合频道（v1.0 实测 547ms）',
        ),
        LiveChannel(
            key='reg-kr-tbs-seoul', name='TBS TV (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='新闻资讯', url='https://cdntv.tbs.seoul.kr/tbs/tbs_tv_web.smil/playlist.m3u8', source_type='hls', notes='首尔交通放送 TBS TV 官方流（v1.0 实测 407ms）',
        ),
        LiveChannel(
            key='reg-kr-ktv', name='KTV 国民放送 (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='新闻资讯', url='https://hlive.ktv.go.kr/live/klive_h.stream/playlist.m3u8', source_type='hls', notes='韩国 KTV 国民放送 1080P 官方流（v1.0 实测 485ms）',
        ),
        LiveChannel(
            key='reg-kr-ubc', name='UBC TV', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://stream.ubc.co.kr/hls/ubctvstream/index.m3u8', source_type='hls', notes='蔚山放送 UBC 公开流（v1.0 实测 405ms）',
        ),
        LiveChannel(
            key='reg-kr-kbc', name='KBC TV', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://vod.ikbc.co.kr/KBCTV/tv/playlist.m3u8', source_type='hls', notes='光州放送 KBC 公开流（v1.0 实测 469ms）',
        ),
        LiveChannel(
            key='reg-kr-gsshop', name='GS My Shop 720P', provider='韩国精选', country='韩国',
            language='韩语', category='生活 · 购物', url='https://gstv-myshop.gsshop.com/myshop_hd/myshop_hd.stream/playlist.m3u8', source_type='hls', notes='GS Shop 官方公开流（v0.83 滑窗实测 250ms）',
        ),
        LiveChannel(
            key='reg-kr-lotte', name='Lotte Home Shopping 720P', provider='韩国精选', country='韩国',
            language='韩语', category='生活 · 购物', url='https://pchlslivesw.lotteimall.com/live/livestream/lotteimalllive_mp4.m3u8', source_type='hls', notes='乐天购物官方流（v0.83 滑窗实测 250ms）',
        ),
        LiveChannel(
            key='reg-kr-eb0a460ad8', name='EBS 키즈', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://ebsonairios.ebs.co.kr/ebsutablet500k/_definst_/tablet500k/chunklist_w1965791004.m3u8?zshijd', source_type='hls', notes='韩国精选（v0.86 实测 78ms）',
        ),
        LiveChannel(
            key='reg-kr-28ac8eac5d', name='韩国EBS 儿童频道', provider='韩国精选', country='韩国',
            language='韩语', category='动漫少儿', url='http://ebsonairios.ebs.co.kr/ebsutablet500k/_definst_/tablet500k/chunklist_w1965791004.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 78ms）',
        ),
        LiveChannel(
            key='reg-kr-26e168118a', name='韩国EBS 少儿频道', provider='韩国精选', country='韩国',
            language='韩语', category='动漫少儿', url='http://ebsonairios.ebs.co.kr/ebsutablet500k/tablet500k/playlist.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 109ms）',
        ),
        LiveChannel(
            key='reg-kr-b41bfce924', name='TV Chosun 2 (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://onair2.cdn.tvchosun.com/origin2/_definst_/tvchosun_s3/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/Ev5JoBJ.png', notes='韩国精选（v0.86 实测 125ms）', referrer='http://broadcast.tvchosun.com/onair/on2.cstv', tvg_id='TVChosun2.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-47c04a1f48', name='EBS+ 1', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://ebsonairios.ebs.co.kr/plus1tablet500k/tablet500k/plus1tablet500k.index.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 125ms）',
        ),
        LiveChannel(
            key='reg-kr-31c9e7791f', name='KBS LiveCam DokDo', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://kbs-dokdo.gscdn.com/dokdo_300/dokdo_300.stream/playlist.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 125ms）',
        ),
        LiveChannel(
            key='reg-kr-7e256197e0', name='EBS Kids (400p)', provider='韩国精选', country='韩国',
            language='韩语', category='动漫少儿', url='https://ebsonair.ebs.co.kr/ebsufamilypc/familypc1m/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/62oo8Bx.png', notes='韩国精选（v0.86 实测 610ms）', tvg_id='EBSKids.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-0d6fa1c182', name='EBS English (400p)', provider='韩国精选', country='韩国',
            language='韩语', category='纪录科教', url='https://ebsonair.ebs.co.kr/plus3familypc/familypc1m/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/5wLJzb0.png', notes='韩国精选（v0.86 实测 671ms）', tvg_id='EBSEnglish.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-92a87680d9', name='MBC Bollywood (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://shd-gcp-live.edgenextcdn.net/live/bitmovin-mbc-bollywood/546eb40d7dcf9a209255dd2496903764/index.m3u8', source_type='hls', logo='https://i.imgur.com/TTAGFHG.png', notes='韩国精选（v0.86 实测 735ms）', tvg_id='MBCBollywood.ae@SD',
        ),
        LiveChannel(
            key='reg-kr-f14f21ce3f', name='Swaraj Express SMBC (576p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://d1msejlow1t3l4.cloudfront.net/fta/swarajexpresssmbc/playlist.m3u8', source_type='hls', logo='https://jiotvimages.cdn.jio.com/dare_images/images/SMBC_TV.png', notes='韩国精选（v0.86 实测 750ms）', tvg_id='SwarajExpressSMBC.in@SD',
        ),
        LiveChannel(
            key='reg-kr-d4935961c4', name='MBC FM (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://dbbv9umqcd7cs.cloudfront.net/out/v1/db15b75c3cc0400c91961468d6a232ac/index.m3u8', source_type='hls', logo='https://i.imgur.com/lF8UxvR.png', notes='韩国精选（v0.86 实测 860ms）', tvg_id='MBCFM.ae@SD',
        ),
        LiveChannel(
            key='reg-kr-50a43e6d0d', name='EBS HD (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://rpn.bozztv.com/ebstv/ebstv/index.m3u8', source_type='hls', logo='https://i.imgur.com/zqbK2IB.png', notes='韩国精选（v0.86 实测 2062ms）', tvg_id='EBS.us@HD',
        ),
        LiveChannel(
            key='reg-kr-8bc124a8cc', name='RUTC TV (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='纪录科教', url='http://d26sxnc75smwvh.cloudfront.net/livehttporigin/rutclive_720p2.stream/playlist.m3u8', source_type='hls', logo='https://i.ibb.co/yPDhKBp/rutc-logo.jpg', notes='韩国精选（v0.86 实测 109ms）', tvg_id='RUTCTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-bfaa1c5bbe', name='Arirang Radio (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://amdlive-ch01.ctnd.com.edgesuite.net/arirang_3ch/smil:arirang_3ch.smil/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/dtfiG9k.png', notes='韩国精选（v0.86 实测 155ms）', tvg_id='ArirangRadio.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-aae6db32ff', name='BBS 불교 방송', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://bbstv.clouducs.com:1935/bbstv-live/livestream/chunklist.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 155ms）',
        ),
        LiveChannel(
            key='reg-kr-30380f4001', name='KCTV 광주', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://119.77.96.184:1935/chn05/chn05/chunklist_w1306745753.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 171ms）',
        ),
        LiveChannel(
            key='reg-kr-arirang-rad-2', name='Arirang Radio 线路2', provider='韩国精选', country='韩国',
            language='韩语 / 英语', category='综合频道', url='https://amdlive-ch02-ctnd-com.akamaized.net/arirang_3ch/smil:arirang_3ch.smil/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/dtfiG9k.png', notes='Arirang Radio 官方备用线（v1.0 实测 811ms）', tvg_id='ArirangRadio.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-72aa9ae31b', name='HLDQ-DTV (406p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://61.85.197.53:1935/jtv_live/myStream/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/byss0Ld.png', notes='韩国精选（v0.86 实测 264ms）', tvg_id='HLDQDTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-4b4c3e150b', name='HLDR-DTV (540p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://1.222.207.80:1935/live/cjbtv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/zVunmpQ.png', notes='韩国精选（v0.86 实测 280ms）', tvg_id='HLDRDTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-45a4916a62', name='HLAM-DTV (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://vod.mpmbc.co.kr:1935/live/encoder-tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/5oraHc0.png', notes='韩国精选（v0.86 实测 295ms）', tvg_id='HLAMDTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-18b612598d', name='HLAO-DTV (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://211.33.246.4:32954/cj_live/myStream.sdp/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/uR0gScb.png', notes='韩国精选（v0.86 实测 297ms）', tvg_id='HLAODTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-378417f9d7', name='Gugak TV', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://mgugaklive.nowcdn.co.kr/gugakvideo/gugakvideo.stream/playlist.m3u8', source_type='hls', notes='韩国精选（v0.86 实测 297ms）',
        ),
        LiveChannel(
            key='reg-kr-74969b1660', name='KCTV (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://119.77.96.184:1935/chn05/chn05/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/IHkZpaI.png', notes='韩国精选（v0.86 实测 311ms）', tvg_id='KCTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-15fe56bb98', name='HLCG-DTV (360p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='http://61.82.49.4:1935/live/_definst_/tv.stream/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/ABdmZMc.png', notes='韩国精选（v0.86 实测 312ms）', tvg_id='HLCGDTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-arirang-un', name='Arirang UN (1080p)', provider='韩国精选', country='韩国',
            language='英语 / 韩语', category='新闻资讯', url='https://amdlive-ch02-ctnd-com.akamaized.net/arirang_2ch/smil:arirang_2ch.smil/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/Jdy3WNm.png', notes='阿里郎联合国国际新闻官方 Akamai 流（v1.1.0 实测 235ms）', tvg_id='ArirangUN.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-arirang-6', name='Arirang TV 线路6', provider='韩国精选', country='韩国',
            language='英语 / 韩语', category='新闻资讯', url='https://freem3u.xyz/api/live/play.m3u8?vid=111', source_type='hls', logo='https://i.imgur.com/Asu5pE9.png', notes='Arirang TV 1080P 备用线 6（v1.1.0 实测 1594ms）', tvg_id='ArirangTV.kr@HD',
        ),
        LiveChannel(
            key='reg-kr-s12-gugbang', name='Gugbang TV 国防放送 (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='纪录科教', url='http://mediaworks.dema.mil.kr:1935/live_edge/cudo.sdp/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/f1tz5fg.png', notes='韩国国防放送 1080P 官方流（v1.1.0 实测 500ms）', tvg_id='GugbangTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-gugak-2', name='Gugak TV 线路2', provider='韩国精选', country='韩国',
            language='韩语', category='音乐生活', url='https://mgugaklive.nowcdn.co.kr/gugakvideo/gugakvideo.stream/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/Ey7Htm8.png', notes='韩国国乐放送 1080P HTTPS 官方备用流（v1.1.0 实测 578ms）', tvg_id='GugakTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-btn', name='BTN TV (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://btn.nowcdn.co.kr/btn/btnlive2m/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/sOoS7RQ.png', notes='韩国 BTN 1080P 官方流（v1.1.0 实测 577ms）', tvg_id='BTNTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-wbc', name='WBC TV 福祉放送 (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='综合频道', url='https://hls.midibus.kinxcdn.com/live/ch_19b36d47/19b81079d4dfc4f7/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/IkFev3L.png', notes='韩国 WBC 1080P 官方流（v1.1.0 实测 608ms）', tvg_id='WBCTV.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-oun', name='OUN 韩国放送大学 (1080p)', provider='韩国精选', country='韩国',
            language='韩语', category='纪录科教', url='https://live.knou.ac.kr/knou1/live1/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/7s6JtcU.png', notes='韩国国立放送通信大学官方教育流（v1.1.0 实测 921ms）', tvg_id='OUN.kr@SD',
        ),
        LiveChannel(
            key='reg-kr-s12-nbs', name='NBS 韩国农业放送 (720p)', provider='韩国精选', country='韩国',
            language='韩语', category='纪录科教', url='https://media.joycorp.co.kr:4443/live/ngrp:live_all/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pOSroOE.png', notes='NBS 公开高清流（v1.1.0 实测 453ms）', tvg_id='NBS.kr@SD',
        ),
    ),
    "sg": (
        LiveChannel(
            key='reg-sg-ch5', name='新传媒 5频道 720P', provider='新加坡精选', country='新加坡',
            language='英语', category='综合频道', url='https://cdn.qd.je/163189/ch5', source_type='hls', notes='新加坡新传媒 Channel 5 公开流（v1.0 实测 1500ms）',
        ),
        LiveChannel(
            key='reg-sg-chu', name='新传媒 U频道 720P', provider='新加坡精选', country='新加坡',
            language='中文', category='综合', url='https://cdn.qd.je/163189/chu', source_type='hls', notes='新加坡华语 U 频道（v0.83 滑窗实测 344ms）',
        ),
        LiveChannel(
            key='reg-sg-cna-5', name='CNA 亚洲新闻台 线路5', provider='新加坡精选', country='新加坡',
            language='英语', category='新闻资讯', url='https://mumt05.tangotv.in/87NeALx2CNA/index.m3u8', source_type='hls', notes='CNA 亚洲新闻台国际备用线 5（v1.0 实测 1219ms）',
        ),
        LiveChannel(
            key='reg-sg-cna-6', name='CNA 亚洲新闻台 线路6', provider='新加坡精选', country='新加坡',
            language='英语', category='新闻资讯', url='https://freem3u.xyz/api/live/play.m3u8?vid=112', source_type='hls', notes='CNA 亚洲新闻台 1080P 备用线 6（v1.0 实测 1344ms）',
        ),
        LiveChannel(
            key='reg-sg-cartoonito', name='Cartoonito Asia HD', provider='新加坡精选', country='新加坡',
            language='英语', category='少儿', url='http://cdn4.skygo.mn/live/disk1/Boomerang/HLSv3-FTA/Boomerang.m3u8', source_type='hls', notes='亚洲卡通频道 720P（v0.83 滑窗实测 234ms）',
        ),
        LiveChannel(
            key='reg-sg-cn-asia', name='Cartoon Network Asia (720p)', provider='新加坡精选', country='新加坡',
            language='英语', category='动漫少儿', url='https://cdn4.skygo.mn/live/disk1/Cartoon_Network/HLSv3-FTA/Cartoon_Network.m3u8', source_type='hls', notes='亚洲卡通网络频道（v1.0 实测 922ms）',
        ),
        LiveChannel(
            key='reg-sg-cnbc-asia', name='CNBC Asia HD (1080p)', provider='新加坡精选', country='新加坡',
            language='英语', category='财经商业', url='https://freem3u.xyz/api/live/play.m3u8?vid=9855', source_type='hls', notes='CNBC 亚洲财经高清流（v1.0 实测 1297ms）',
        ),
        LiveChannel(
            key='reg-sg-yt-cna', name='CNA 24H 官方直播', provider='新加坡精选', country='新加坡',
            language='英语', category='新闻资讯', url='https://www.youtube.com/@channelnewsasia/live', source_type='youtube_live', notes='CNA 亚洲新闻台 YouTube 原生 24 小时直播',
        ),
        LiveChannel(
            key='reg-sg-s12-kcm', name='KCM Asia (1080p)', provider='新加坡精选', country='新加坡',
            language='英语 / 中文', category='影视剧场', url='https://cdn-apse1-prod.tsv2.amagi.tv/linear/amg02159-kcglobalmediasi-kcm-asia-hls-sooka-sooka/playlist.m3u8', source_type='hls', notes='新加坡 KC Global 亚洲影剧 1080P 公开流（v1.1.0 实测）', tvg_id='KCM.sg@SD',
        ),
    ),
    "my": (
        LiveChannel(
            key='reg-my-tv1', name='TV1 (Malaysia) (1080p)', provider='马来西亚精选', country='马来西亚',
            language='马来语 / 英语', category='综合频道', url='https://d25tgymtnqzu8s.cloudfront.net/smil:tv1/playlist.m3u8?id=1', source_type='hls', notes='马来西亚 RTM TV1 官方流（v1.0 实测 344ms）', referrer='https://rtm-player.glueapi.io/', tvg_id='TV1.my@SD',
        ),
        LiveChannel(
            key='reg-my-0fe0d88e4f', name='TV2 (Malaysia) (1080p)', provider='马来西亚精选', country='马来西亚',
            language='马来语 / 英语', category='综合频道', url='https://d25tgymtnqzu8s.cloudfront.net/smil:tv2/playlist.m3u8?id=2', source_type='hls', logo='https://i.imgur.com/LGEdeyJ.png', notes='马来西亚精选（v0.86 实测 625ms）', referrer='https://rtm-player.glueapi.io/', tvg_id='TV2.my@SD',
        ),
        LiveChannel(
            key='reg-my-766e5f6fe5', name='Okey (1080p)', provider='马来西亚精选', country='马来西亚',
            language='马来语 / 英语', category='综合频道', url='https://d25tgymtnqzu8s.cloudfront.net/smil:okey/playlist.m3u8?id=3', source_type='hls', logo='https://i.imgur.com/V2jREQ5.png', notes='马来西亚精选（v0.86 实测 640ms）', referrer='https://rtm-player.glueapi.io/', tvg_id='Okey.my@SD',
        ),
        LiveChannel(
            key='reg-my-5f9519c6eb', name='Berita RTM (1080p)', provider='马来西亚精选', country='马来西亚',
            language='马来语 / 英语', category='新闻资讯', url='https://d25tgymtnqzu8s.cloudfront.net/smil:berita/playlist.m3u8?id=5', source_type='hls', logo='https://i.imgur.com/1Xzxsgl.png', notes='马来西亚精选（v0.86 实测 717ms）', referrer='https://rtm-player.glueapi.io/', tvg_id='BeritaRTM.my@SD',
        ),
        LiveChannel(
            key='reg-my-yt-awani', name='Astro AWANI 24H 官方直播', provider='马来西亚精选', country='马来西亚',
            language='马来语 / 英语', category='新闻资讯', url='https://www.youtube.com/@astroawani/live', source_type='youtube_live', notes='马来西亚 Astro AWANI 原生 24 小时新闻直播',
        ),
        LiveChannel(
            key='reg-my-yt-bernama', name='Bernama TV 官方直播', provider='马来西亚精选', country='马来西亚',
            language='马来语 / 英语', category='新闻资讯', url='https://www.youtube.com/@BernamaTV/live', source_type='youtube_live', notes='马新社 Bernama TV 原生直播',
        ),
    ),
    "us": (
        LiveChannel(
            key='reg-us-6c8344df6d', name='ABC KAAL (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01942-amg01942c6-stirr-us-10178.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 1625ms）', tvg_id='ABC.us@KAAL',
        ),
        LiveChannel(
            key='reg-us-90a7336502', name='ABC WDIO-DT (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01942-amg01942c3-stirr-us-10196.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/ZQ5uRhr.png', notes='美国精选（v0.86 实测 1625ms）', tvg_id='ABC.us@WDIODT',
        ),
        LiveChannel(
            key='reg-us-64f5536b78', name='ABC News Live 8 (1080p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://abcnews-livestreams.akamaized.net/out/v1/b95119c72ad7477ca49c4d9dfd1271d5/abcn-live-08-cmaf-manifest/abcn-live-08-index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/6/63/ABC_News_Live_logo_2021.svg/960px-ABC_News_Live_logo_2021.svg.png', notes='美国精选（v0.86 实测 1640ms）', tvg_id='ABCNewsLive8.us@SD',
        ),
        LiveChannel(
            key='reg-us-1b2505548a', name='ABC KTRK-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c18-vizio-us-10901.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 1686ms）', tvg_id='ABC.us@KTRKTV',
        ),
        LiveChannel(
            key='reg-us-8fcb802838', name='ABC KXXV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c28-vizio-us-10893.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 1828ms）', tvg_id='ABC.us@KXXV',
        ),
        LiveChannel(
            key='reg-us-e4dd29805b', name='ABC WEWS-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c1-vizio-us-10865.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/sUonBr6.png', notes='美国精选（v0.86 实测 1890ms）', tvg_id='ABC.us@WEWSTV',
        ),
        LiveChannel(
            key='reg-us-612b3a13a6', name='ABC KSTP-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01942-amg01942c2-stirr-us-10173.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 1905ms）', tvg_id='ABC.us@KSTPTV',
        ),
        LiveChannel(
            key='reg-us-0add5905d0', name='ABC WCPO-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c29-vizio-us-10903.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/8/87/WCPO-TV_logo_2020.png/500px-WCPO-TV_logo_2020.png', notes='美国精选（v0.86 实测 2000ms）', tvg_id='ABC.us@WCPOTV',
        ),
        LiveChannel(
            key='reg-us-04e914ae7a', name='ABC KIVI-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c5-vizio-us-10929.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2014ms）', tvg_id='ABC.us@KIVITV',
        ),
        LiveChannel(
            key='reg-us-db198766be', name='ABC WMAR-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c22-vizio-us-10908.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2014ms）', tvg_id='ABC.us@WMARTV',
        ),
        LiveChannel(
            key='reg-us-5aa10f3d9f', name='ABC WTXL-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c38-vizio-us-10917.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2014ms）', tvg_id='ABC.us@WTXLTV',
        ),
        LiveChannel(
            key='reg-us-e0a9138e0c', name='ABC KGTV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c6-vizio-us-10897.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2031ms）', tvg_id='ABC.us@KGTV',
        ),
        LiveChannel(
            key='reg-us-b7eca68384', name='ABC KATC (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c4-vizio-us-10920.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2062ms）', tvg_id='ABC.us@KATC',
        ),
        LiveChannel(
            key='reg-us-e68b0ffdbb', name='ABC WTVQ-DT (720p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://townnews.g-mana.live/media/14d1fd2c-0548-4803-80ad-6657831a7981/main.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2062ms）', tvg_id='ABC.us@WTVQDT',
        ),
        LiveChannel(
            key='reg-us-90c185d53b', name='ABC KGUN-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c3-vizio-us-10813.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2077ms）', tvg_id='ABC.us@KGUNTV',
        ),
        LiveChannel(
            key='reg-us-3ff3c0e6d4', name='ABC KERO-TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://amg01438-amg01438c13-vizio-us-10921.playouts.now.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2109ms）', tvg_id='ABC.us@KEROTV',
        ),
        LiveChannel(
            key='reg-us-bloomberg', name='Bloomberg TV US (720p)', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://bloomberg.com/media-manifest/streams/us.m3u8', source_type='hls', notes='彭博美国财经频道官方流（v1.0 实测 500ms）', tvg_id='BloombergTV.us',
        ),
        LiveChannel(
            key='reg-us-nbc-news', name='NBC News NOW (1080p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://d1bl6tskrpq9ze.cloudfront.net/hls/master.m3u8?ads.xumo_channelId=99984003', source_type='hls', notes='NBC News NOW 1080P 公开流（v1.0 实测 733ms）', tvg_id='NBCNewsNOW.us@SD',
        ),
        LiveChannel(
            key='reg-us-abc-live-2', name='ABC News Live (1080p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://abcnews-livestreams.akamaized.net/out/v1/d2152c41f0834ad585e5157619b5887b/abcn-live-02-cmaf-manifest/abcn-live-02-index.m3u8', source_type='hls', notes='ABC News Live 2 官方 CMAF 流（v1.0 实测 1344ms）', tvg_id='ABCNewsLive.us@SD',
        ),
        LiveChannel(
            key='reg-us-newsmax', name='Newsmax TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://nmxlive.akamaized.net/hls/live/529965/Live_1/index.m3u8', source_type='hls', notes='Newsmax TV 1080P 官方流（v1.0 实测 922ms）',
        ),
        LiveChannel(
            key='reg-us-fox-livenow', name='FOX Live Now (720p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://fox-foxnewsnow-vizio.amagi.tv/playlist.m3u8', source_type='hls', notes='FOX Live Now 新闻公开流（v1.0 实测 1500ms）',
        ),
        LiveChannel(
            key='reg-us-weathernation', name='WeatherNation (720p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://d2ferbiwcx1539.cloudfront.net/v1/master/3722c60a815c199d9c0ef36c5b73da68a62b09d1/cc-8zd06wicndthf-ssai-prd/WNNationalSamsung/WNNationalSamsung.m3u8', source_type='hls', notes='美国气象新闻频道（v1.0 实测 1359ms）',
        ),
        LiveChannel(
            key='reg-us-cheddar', name='Cheddar News (1080p)', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://hls.livecdn.io/cheddar.com/cheddar/playlist.m3u8', source_type='hls', notes='Cheddar 商业科技频道（v1.0 实测 1796ms）',
        ),
        LiveChannel(
            key='reg-us-pbskids-1', name='PBS Kids (720p)', provider='美国精选', country='美国',
            language='英语', category='动漫少儿', url='https://livestream.pbskids.org/out/v1/14507d931bbe48a69287e4850e53443c/est.m3u8', source_type='hls', notes='PBS Kids 少儿公开流（v1.0 实测 796ms）',
        ),
        LiveChannel(
            key='reg-us-pbskids-2', name='PBS Kids 线路2', provider='美国精选', country='美国',
            language='英语', category='动漫少儿', url='https://livestream.pbskids.org/out/v1/11f2e6b73eaa4887b3746cb863960e79/pst.m3u8', source_type='hls', notes='PBS Kids 西岸备用线（v1.0 实测 890ms）',
        ),
        LiveChannel(
            key='reg-us-5d8a716ec9', name='ABC WWAY (720p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://townnews.g-mana.live/media/027a05c7-43b6-49eb-ad10-a0c0f10a0754/main.m3u8', source_type='hls', logo='https://i.imgur.com/pvXZ8DX.png', notes='美国精选（v0.86 实测 2125ms）', tvg_id='ABC.us@WWAY',
        ),
        LiveChannel(
            key='reg-us-1e56dcc65e', name='ABC KITV (720p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://fuel-streaming-prod01.fuelmedia.io/v1/sem/c4067ddc-0e67-4928-b7ec-624481f721a6.m3u8', source_type='hls', logo='https://i.imgur.com/pj0O5nu.png', notes='美国精选（v0.86 实测 3546ms）', tvg_id='ABC.us@KITV',
        ),
        LiveChannel(
            key='reg-us-53a0141fbf', name='Al Horreya TV (1080p)', provider='美国精选', country='美国',
            language='英语', category='纪录科教', url='http://media.smc-host.com:1935/alhorreya.tv/mp4:alhorreya3/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/EK75DMJ.png', notes='美国精选（v0.86 实测 562ms）', tvg_id='AlHorreyaTV.us@SD',
        ),
        LiveChannel(
            key='reg-us-fc2f34d56f', name='3ABN Latino (1080p)', provider='美国精选', country='美国',
            language='英语', category='纪录科教', url='http://138.59.177.78:9999/play/a0a3/index.m3u8', source_type='hls', logo='https://i.imgur.com/Ugb4AFo.png', notes='美国精选（v0.86 实测 765ms）', tvg_id='3ABNLatino.us@SD',
        ),
        LiveChannel(
            key='reg-us-b6b6028156', name='Access 19 (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://reflect-montgomerycommunitymedia.cablecast.tv/live-8/live/stream-3/live.m3u8', source_type='hls', logo='https://i.imgur.com/7F4LJMT.png', notes='美国精选（v0.86 实测 938ms）', tvg_id='Access19.us@SD',
        ),
        LiveChannel(
            key='reg-us-bc2beba114', name='Access 4 PAC (480p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://reflect-channel18vod-springfield-il-us.cablecast.tv/live-16/live/stream-4/live.m3u8', source_type='hls', logo='https://i.imgur.com/DQu3gES.png', notes='美国精选（v0.86 实测 1000ms）', tvg_id='Access4PAC.us@SD',
        ),
        LiveChannel(
            key='reg-us-2591aad870', name='ABN Urdu (540p)', provider='美国精选', country='美国',
            language='英语', category='纪录科教', url='https://mediaserver.abnvideos.com/streams/abnurdu.m3u8', source_type='hls', logo='https://i.imgur.com/Y9ScPIl.png', notes='美国精选（v0.86 实测 1093ms）', tvg_id='ABNUrdu.us@SD',
        ),
        LiveChannel(
            key='reg-us-s12-bloomberg-2', name='Bloomberg TV US 线路2', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='http://23.237.104.106:8080/USA_BLOOMBERG/index.m3u8', source_type='hls', logo='https://i.imgur.com/OuogLHx.png', notes='彭博美国财经 1080P 备用线 2（v1.1.0 实测 639ms）', tvg_id='BloombergTV.us@US',
        ),
        LiveChannel(
            key='reg-us-s12-bloomberg-4k', name='Bloomberg TV + 4K (2160p)', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://d8975dc3.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/U2Ftc3VuZy1nYl9CbG9vbWJlcmdUVlBsdXNfSExT/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/OuogLHx.png', notes='彭博财经 4K UHD 3840x2160 超高清公开流（v1.1.0 实测 1610ms）', tvg_id='BloombergTV.us@Plus',
        ),
        LiveChannel(
            key='reg-us-s12-bloomberg-orig', name='Bloomberg Originals (1080p)', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://bloomberg.com/media-manifest/streams/qt.m3u8', source_type='hls', notes='彭博商业纪实官方 1080P 流（v1.1.0 实测 1031ms）', tvg_id='BloombergOriginals.us@US',
        ),
        LiveChannel(
            key='reg-us-s12-bloomberg-orig-2', name='Bloomberg Originals 线路2', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://86fdc85a.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/TEctZ2JfQmxvb21iZXJnT3JpZ2luYWxzX0hMUw/playlist.m3u8', source_type='hls', notes='彭博商业纪实 1080P 备用线 2（v1.1.0 实测 1311ms）', tvg_id='BloombergOriginals.us@SD',
        ),
        LiveChannel(
            key='reg-us-s12-bloomberg-pol', name='Bloomberg TV Politics (720p)', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://bloomberg.com/media-manifest/streams/politics.m3u8', source_type='hls', logo='https://i.imgur.com/OuogLHx.png', notes='彭博政经直播官方流（v1.1.0 实测 1218ms）', tvg_id='BloombergTV.us@PoliticsLiveEvent',
        ),
        LiveChannel(
            key='reg-us-s12-yahoo-fin', name='Yahoo! Finance (1080p)', provider='美国精选', country='美国',
            language='英语', category='财经商业', url='https://d1ewctnvcwvvvu.cloudfront.net/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/43oHsHL.png', notes='雅虎财经 24h 市场直播 CloudFront 1080P（v1.1.0 实测 1077ms）', tvg_id='YahooFinance.us@SD',
        ),
        LiveChannel(
            key='reg-us-s12-cbs-sac', name='CBS News Sacramento (720p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://lineup.cbsivideo.com/playout/c1ed69db-6b71-4581-a937-a70ab4089f8a/index.m3u8', source_type='hls', logo='https://i.imgur.com/0e1kSGX.png', notes='CBS 新闻直播官方流（v1.1.0 实测 1593ms）', tvg_id='CBSNewsSacramento.us@SD',
        ),
        LiveChannel(
            key='reg-us-s12-cbs-bal', name='CBS News Baltimore (720p)', provider='美国精选', country='美国',
            language='英语', category='新闻资讯', url='https://lineup.cbsivideo.com/playout/8877a7d5-b094-4ac8-bc72-75a5fed68e5b/index.m3u8', source_type='hls', logo='https://i.imgur.com/jy3UfCe.png', notes='CBS 新闻直播东岸官方流（v1.1.0 实测 1750ms）', tvg_id='CBSNewsBaltimore.us@SD',
        ),
        LiveChannel(
            key='reg-us-s12-pbs-kqed', name='PBS KQED (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://kqeddt2.lls.pbs.org/kqeddt2-hls.m3u8', source_type='hls', logo='https://i.imgur.com/8c8isLj.png', notes='美国公共电视网 PBS 旧金山 1080P 官方流（v1.1.0 实测 702ms）', tvg_id='PBS.us@KQED',
        ),
        LiveChannel(
            key='reg-us-s12-pbs-wedq', name='PBS WEDQ (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://wedqdt4.lls.pbs.org/wedqdt4-hls.m3u8', source_type='hls', logo='https://i.imgur.com/8c8isLj.png', notes='美国公共电视网 PBS WEDQ 1080P 官方流（v1.1.0 实测 718ms）', tvg_id='PBS.us@WEDQ',
        ),
        LiveChannel(
            key='reg-us-s12-pbs-kvie', name='PBS KVIE (1080p)', provider='美国精选', country='美国',
            language='英语', category='综合频道', url='https://kviedt2.lls.pbs.org/kviedt2-hls.m3u8', source_type='hls', logo='https://i.imgur.com/8c8isLj.png', notes='美国公共电视网 PBS KVIE 1080P 官方流（v1.1.0 实测 733ms）', tvg_id='PBS.us@KVIE',
        ),
        LiveChannel(
            key='reg-us-s12-pbskids-3', name='PBS Kids 线路3', provider='美国精选', country='美国',
            language='英语', category='动漫少儿', url='https://livestream.pbskids.org/out/v1/aa31792fee094b24b09045483f04d150/hast.m3u8', source_type='hls', logo='https://i.imgur.com/ambc9le.png', notes='PBS Kids 官方备用线 3（v1.1.0 实测 907ms）', tvg_id='PBSKidsHawaii.us@SD',
        ),
    ),
    "gb": (
        LiveChannel(
            key='reg-gb-218a2f1f0e', name='BBC News', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://vs-hls-push-ww-live.akamaized.net/x=4/i=urn:bbc:pips:service:bbc_news_channel_hd/t=3840/v=pv14/b=5070016/main.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/a/a2/BBC_News_2022_%28Alt%29.svg/500px-BBC_News_2022_%28Alt%29.svg.png', notes='英国精选（v0.86 实测 812ms）', tvg_id='BBCNews.uk',
        ),
        LiveChannel(
            key='reg-gb-bbc-news-2', name='BBC News 线路2', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='http://23.237.104.106:8080/USA_BBC_NEWS/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/a/a2/BBC_News_2022_%28Alt%29.svg/500px-BBC_News_2022_%28Alt%29.svg.png', notes='BBC News 1080P 备用线 2（v1.0 实测 641ms）', tvg_id='BBCNews.uk',
        ),
        LiveChannel(
            key='reg-gb-bbc-news-3', name='BBC News 线路3', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://stream8.cinerama.uz/1251/tracks-v1a1/mono.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/a/a2/BBC_News_2022_%28Alt%29.svg/500px-BBC_News_2022_%28Alt%29.svg.png', notes='BBC News 欧洲备用线 3（v1.0 实测 1453ms）', tvg_id='BBCNews.uk',
        ),
        LiveChannel(
            key='reg-gb-skynews-1', name='Sky News', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://dash4.antik.sk/live/test_skynews/playlist.m3u8', source_type='hls', notes='Sky News 英国新闻频道（v1.0 实测 969ms）', tvg_id='SkyNews.uk',
        ),
        LiveChannel(
            key='reg-gb-skynews-2', name='Sky News 线路2', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://skynewsau-live.akamaized.net/hls/live/2002689/skynewsau-extra1/master.m3u8', source_type='hls', notes='Sky News 国际备用线（v1.0 实测 1469ms）', tvg_id='SkyNews.uk',
        ),
        LiveChannel(
            key='reg-gb-talktv', name='TalkTV (1080p)', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://488f4ce4.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/TEctZ2JfVGFsa19ITFM/playlist.m3u8', source_type='hls', notes='英国 TalkTV 1080P 公开流（v1.0 实测 1125ms）', tvg_id='TalkTV.uk',
        ),
        LiveChannel(
            key='reg-gb-58b72f0d65', name='BBC Asian Network', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://lsn.lv/bbcradio.m3u8?station=bbc_asian_network&bitrate=320000', source_type='hls', logo='https://experiencersinternational.github.io/tvsetup/tvg-ico/bbcasiannet-epg.png', notes='英国精选（v0.86 实测 1203ms）', tvg_id='BBCRadioAsianNetwork.uk',
        ),
        LiveChannel(
            key='reg-gb-c110eeab56', name='GB News', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://live-gbnews.simplestreamcdn.com/live5/gbnews/bitrate1.isml/manifest.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/en/thumb/3/35/GB_News_Logo.svg/500px-GB_News_Logo.svg.png', notes='英国精选（v0.86 实测 1500ms）', tvg_id='GBNews.uk',
        ),
        LiveChannel(
            key='reg-gb-c0d6c0f277', name='BBC Radio 3', provider='英国精选', country='英国',
            language='英语', category='广播电台', url='https://lsn.lv/bbcradio.m3u8?station=bbc_radio_three&bitrate=320000', source_type='hls', logo='https://experiencersinternational.github.io/tvsetup/tvg-ico/bbcrd3-epg.png', notes='英国精选（v0.86 实测 1984ms）', tvg_id='BBCRadio3.uk',
        ),
        LiveChannel(
            key='reg-gb-09e8431e54', name='BBC Radio 5 Live', provider='英国精选', country='英国',
            language='英语', category='广播电台', url='https://lsn.lv/bbcradio.m3u8?station=bbc_radio_five_live&bitrate=320000', source_type='hls', logo='https://experiencersinternational.github.io/tvsetup/tvg-ico/bbcrd5l-epg.png', notes='英国精选（v0.86 实测 2000ms）', tvg_id='BBCRadio5Live.uk',
        ),
        LiveChannel(
            key='reg-gb-af0012bf13', name='Bloomberg TV', provider='英国精选', country='英国',
            language='英语', category='财经商业', url='https://bloomberg.com/media-manifest/streams/eu.m3u8', source_type='hls', logo='https://d2n0069hmnqmmx.cloudfront.net/epgdata/1.0/newchanlogos/512/512/skychb1074.png', notes='英国精选（v0.86 实测 2219ms）', tvg_id='BloombergTVEurope.uk',
        ),
        LiveChannel(
            key='reg-gb-29648dbcc0', name='BBC Radio 6 Music', provider='英国精选', country='英国',
            language='英语', category='广播电台', url='https://lsn.lv/bbcradio.m3u8?station=bbc_6music&bitrate=320000', source_type='hls', logo='https://experiencersinternational.github.io/tvsetup/tvg-ico/bbcrd6-epg.png', notes='英国精选（v0.86 实测 2453ms）', tvg_id='BBCRadio6Music.uk',
        ),
        LiveChannel(
            key='reg-gb-f3b28763a4', name='BBC Radio 1Xtra', provider='英国精选', country='英国',
            language='英语', category='广播电台', url='https://lsn.lv/bbcradio.m3u8?station=bbc_1xtra&bitrate=320000', source_type='hls', logo='https://experiencersinternational.github.io/tvsetup/tvg-ico/bbcrd1x-epg.png', notes='英国精选（v0.86 实测 2484ms）', tvg_id='BBCRadio1Xtra.uk',
        ),
        LiveChannel(
            key='reg-gb-92bebeea2a', name='BBC News South Asia (720p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://mumbai-edge.smartplaytv.in/BBCNews/index.m3u8', source_type='hls', notes='英国精选（v0.86 实测 859ms）', tvg_id='BBCNews.uk@SouthAsia',
        ),
        LiveChannel(
            key='reg-gb-f2784eab89', name='BBC News North America (576p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://tvsen1.aynaott.com/shn6jGTk/index.m3u8', source_type='hls', notes='英国精选（v0.86 实测 1235ms）', tvg_id='BBCNews.uk@NorthAmerica',
        ),
        LiveChannel(
            key='reg-gb-b9a82f8242', name='BBC Two HD (720p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://n-5-1.eu.cdn-redge.media/livehls/oeu/mt/live/bbc_two/live.livx/playlist.m3u8', source_type='hls', notes='英国精选（v0.86 实测 1390ms）', tvg_id='BBCTwo.uk@HD',
        ),
        LiveChannel(
            key='reg-gb-656d354d52', name='BBC News UK HD (720p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://n-5-1.eu.cdn-redge.media/livehls/oeu/mt/live/bbc_news/live.livx/playlist.m3u8', source_type='hls', notes='英国精选（v0.86 实测 1422ms）', tvg_id='BBCNews.uk@UKHD',
        ),
        LiveChannel(
            key='reg-gb-a9db8ae790', name='Bloomberg TV EMEA Live Event (720p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://bloomberg.com/media-manifest/streams/eu-event.m3u8', source_type='hls', notes='英国精选（v0.86 实测 2546ms）', tvg_id='BloombergTV.us@EMEALiveEvent',
        ),
        LiveChannel(
            key='reg-gb-5727013dcf', name='BBC One (720p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://r.eu.cdn-redge.media/livehls/oeu/mt/live/bbc_one/live.livx/playlist.m3u8', source_type='hls', notes='英国精选（v0.86 实测 6156ms）', tvg_id='BBCOne.uk@London',
        ),
        LiveChannel(
            key='reg-gb-c29d01ea33', name='BBC Four (720p)', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://r.eu.cdn-redge.media/livehls/oeu/mt/live/bbc_four/live.livx/playlist.m3u8', source_type='hls', notes='英国精选（v0.86 实测 6187ms）', tvg_id='BBCFour.uk@UK',
        ),
        LiveChannel(
            key='reg-gb-91947d736f', name='Arirang World', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='http://amdlive.ctnd.com.edgesuite.net/arirang_1ch/smil:arirang_1ch.smil/chunklist_b2256000_sleng.m3u8', source_type='hls', logo='https://raw.githubusercontent.com/tv-logo/tv-logos/67cfa9368d2d135744732a3aed3baecb3fadcf13/countries/international/arirang-int.png', notes='英国精选（v0.86 实测 78ms）', tvg_id='ArirangWorld.kr',
        ),
        LiveChannel(
            key='reg-gb-364bb7ff90', name='TRT World', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://dash2.antik.sk/live/test_trt_world_atktv/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/2/27/TRT_World.svg/500px-TRT_World.svg.png', notes='英国精选（v0.86 实测 1125ms）', tvg_id='TRTWorld.tr',
        ),
        LiveChannel(
            key='reg-gb-trtworld-2', name='TRT World 线路2', provider='英国精选', country='英国',
            language='英语', category='新闻资讯', url='https://mumbai-edge.smartplaytv.in/TRTWorld/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/2/27/TRT_World.svg/500px-TRT_World.svg.png', notes='TRT World 备用线 2（v1.0 实测 1046ms）', tvg_id='TRTWorld.tr',
        ),
        LiveChannel(
            key='reg-gb-now70s', name='Now 70s', provider='英国精选', country='英国',
            language='英语', category='音乐生活', url='https://lightning-now70s-samsungnz.amagi.tv/playlist.m3u8', source_type='hls', notes='Now 70s 经典音乐频道（v1.0 实测 953ms）',
        ),
        LiveChannel(
            key='reg-gb-46d689197b', name='Now 80s', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://lightning-now80s-samsunguk.amagi.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/8paz37m.png', notes='英国精选（v0.86 实测 1312ms）', tvg_id='Now80s.uk',
        ),
        LiveChannel(
            key='reg-gb-0a1938b164', name='TJC', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://cdn-shop-lc-01.akamaized.net/Content/HLS_HLS/Live/channel(TJCOTT)/index.m3u8', source_type='hls', logo='https://i.imgur.com/fk5rEje.png', notes='英国精选（v0.86 实测 1375ms）', tvg_id='TJC.uk',
        ),
        LiveChannel(
            key='reg-gb-4d5b393086', name='Now Rock', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://lightning-now90s-samsungnz.amagi.tv/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/en/8/89/NOW_Rock_logo.png', notes='英国精选（v0.86 实测 1375ms）', tvg_id='NowRock.uk',
        ),
        LiveChannel(
            key='reg-gb-a11dd48287', name='Pop', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://amg01753-narrativeentert-popkids-lggb-xyy5k.amagi.tv/ts-eu-w1-n2/playlist/amg01753-narrativeentert-popkids-lggb/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/en/thumb/3/36/Pop_UK_TV_Logo_%282015%29.svg/500px-Pop_UK_TV_Logo_%282015%29.svg.png', notes='英国精选（v0.86 实测 1500ms）', tvg_id='Pop.uk',
        ),
        LiveChannel(
            key='reg-gb-78e9fd8ef7', name='True Crime', provider='英国精选', country='英国',
            language='英语', category='综合频道', url='https://b6cca454.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/U2Ftc3VuZy1nYl9UcnVlQ3JpbWVVS2Zyb21DQlNSZWFsaXR5X0hMUw/playlist.m3u8', source_type='hls', logo='https://raw.githubusercontent.com/dp247/mediaportal-uk-logos/master/TV/True-Crime-UK.png', notes='英国精选（v0.86 实测 1702ms）', tvg_id='TrueCrime.uk',
        ),
    ),
    "eu": (
        LiveChannel(
            key='reg-eu-fr24-en', name='France 24 英语 1080P', provider='欧洲精选', country='法国',
            language='英语', category='新闻资讯', url='https://freem3u.xyz/api/live/play.m3u8?vid=96', source_type='hls', notes='France 24 英语新闻频道（v1.0 实测 1391ms）', tvg_id='France24.fr@English',
        ),
        LiveChannel(
            key='reg-eu-fr24-ar', name='France 24 阿语 1080P', provider='欧洲精选', country='法国',
            language='阿拉伯语', category='新闻资讯', url='https://live.france24.com/hls/live/2037222-b/F24_AR_HI_HLS/master_5000.m3u8', source_type='hls', notes='France 24 阿语官方流（v1.0 实测 764ms）',
        ),
        LiveChannel(
            key='reg-eu-tv5monde', name='TV5Monde Info (1080p)', provider='欧洲精选', country='法国',
            language='法语', category='新闻资讯', url='https://ott.tv5monde.com/Content/HLS/Live/channel(info)/index.m3u8', source_type='hls', notes='法国 TV5Monde Info 官方流（v1.0 实测 2421ms）',
        ),
        LiveChannel(
            key='reg-eu-france3', name='France 3 (1080p)', provider='欧洲精选', country='法国',
            language='法语', category='综合频道', url='http://89.187.185.76:8080/France3/index.m3u8', source_type='hls', notes='法国公共电视三台（v1.0 实测 500ms）',
        ),
        LiveChannel(
            key='reg-eu-m6', name='M6 (1080p)', provider='欧洲精选', country='法国',
            language='法语', category='综合频道', url='http://99.27.51.147:8080/M6/index.m3u8', source_type='hls', notes='法国 M6 综合频道（v1.0 实测 703ms）',
        ),
        LiveChannel(
            key='reg-eu-tagesschau24', name='Tagesschau24 (720p)', provider='欧洲精选', country='德国',
            language='德语', category='新闻资讯', url='https://tagesschau.akamaized.net/hls/live/2020115/tagesschau/tagesschau_1/master.m3u8', source_type='hls', notes='德国 ARD Tagesschau24 新闻官方流（v1.0 实测 1280ms）', tvg_id='tagesschau24.de',
        ),
        LiveChannel(
            key='reg-eu-wdr', name='WDR Fernsehen (720p)', provider='欧洲精选', country='德国',
            language='德语', category='综合频道', url='https://wdrfs247.akamaized.net/hls/live/681509/wdr_msl4_fs247/index.m3u8', source_type='hls', notes='西德意志广播电视官方流（v1.0 实测 2063ms）',
        ),
        LiveChannel(
            key='reg-eu-c1155ccb98', name='AXN Black (Germany)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='影视剧场', url='http://46.244.99.71:8181/stream/35/index.m3u8', source_type='hls', logo='https://i.imgur.com/Peo1QiZ.png', notes='欧洲精选（v0.86 实测 514ms）', user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36', tvg_id='AXNBlack.de@SD',
        ),
        LiveChannel(
            key='reg-eu-697f97d736', name='AXN White (Germany)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='影视剧场', url='http://46.244.99.71:8181/stream/50/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/6/68/AXN_White_logo_%282015%29.svg', notes='欧洲精选（v0.86 实测 546ms）', user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36', tvg_id='AXNWhite.de@HD',
        ),
        LiveChannel(
            key='reg-eu-9b58b9b2b7', name='3sat', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://dash4.antik.sk/live/test_drei_sat_tizen/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/8/81/3sat_2019.svg/960px-3sat_2019.svg.png', notes='欧洲精选（v0.86 实测 921ms）', tvg_id='3sat.de@SD',
        ),
        LiveChannel(
            key='reg-eu-dac7766d9a', name='kabel eins', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综艺娱乐', url='https://dash4.antik.sk/live/test_kabel_eins_tizen/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/6pulSHZ.png', notes='欧洲精选（v0.86 实测 1014ms）', tvg_id='kabeleins.de@SD',
        ),
        LiveChannel(
            key='reg-eu-8d7542025a', name='hr-fernsehen HD', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://dash4.antik.sk/live/test_hr_tizen/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/ea/HR-Fernsehen_Logo_2023.svg/960px-HR-Fernsehen_Logo_2023.svg.png', notes='欧洲精选（v0.86 实测 1030ms）', tvg_id='hrfernsehen.de@HD',
        ),
        LiveChannel(
            key='reg-eu-313ebea561', name='arte (Germany) HD', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综艺娱乐', url='https://dash4.antik.sk/live/test_arte_avc_25p/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/ecXMjNl.png', notes='欧洲精选（v0.86 实测 1062ms）', tvg_id='arte.de@HD',
        ),
        LiveChannel(
            key='reg-eu-5268d41522', name='KiKA HD', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='动漫少儿', url='https://dash4.antik.sk/live/test_kika_tizen/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/vZdNp5S.png', notes='欧洲精选（v0.86 实测 1141ms）', tvg_id='KiKA.de@HD',
        ),
        LiveChannel(
            key='reg-eu-1af0ffc7b8', name='kabel eins Doku (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='纪录科教', url='https://s6.hopslan.com/dokuX/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/0/07/Kabel_eins_Doku_Logo_2016.svg/960px-Kabel_eins_Doku_Logo_2016.svg.png', notes='欧洲精选（v0.86 实测 1234ms）', tvg_id='kabeleinsDoku.de@SD',
        ),
        LiveChannel(
            key='reg-eu-6dffbbff9b', name='KiKA (1080p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='动漫少儿', url='https://kikahls.akamaized.net/hls/live/2022690/livetvkika_ww/master.m3u8', source_type='hls', logo='https://i.imgur.com/vZdNp5S.png', notes='欧洲精选（v0.86 实测 1359ms）', tvg_id='KiKA.de@SD',
        ),
        LiveChannel(
            key='reg-eu-kika-3', name='KiKA 线路3', provider='欧洲精选', country='德国',
            language='德语', category='动漫少儿', url='https://kikageohls.akamaized.net/hls/live/2022693/livetvkika_de/master.m3u8', source_type='hls', logo='https://i.imgur.com/vZdNp5S.png', notes='KiKA 德国官方备用流（v1.0 实测 2094ms）', tvg_id='KiKA.de@SD',
        ),
        LiveChannel(
            key='reg-eu-1d8665489d', name='MDR Fernsehen Thuringen', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://dash4.antik.sk/live/test_mdr_tizen/playlist.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/6/61/MDR_Logo_2017.svg/960px-MDR_Logo_2017.svg.png', notes='欧洲精选（v0.86 实测 1359ms）', tvg_id='MDRFernsehen.de@Thuringen',
        ),
        LiveChannel(
            key='reg-eu-ed318000d1', name='hr-fernsehen (1080p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://hrhls.akamaized.net/hls/live/2024525/hrhls/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/ea/HR-Fernsehen_Logo_2023.svg/960px-HR-Fernsehen_Logo_2023.svg.png', notes='欧洲精选（v0.86 实测 1406ms）', tvg_id='hrfernsehen.de@SD',
        ),
        LiveChannel(
            key='reg-eu-hr-3', name='hr-fernsehen 线路3', provider='欧洲精选', country='德国',
            language='德语', category='综合频道', url='https://hrhlsde.akamaized.net/hls/live/2024526/hrhlsde/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/ea/HR-Fernsehen_Logo_2023.svg/960px-HR-Fernsehen_Logo_2023.svg.png', notes='hr-fernsehen 官方备用流（v1.0 实测 2061ms）', tvg_id='hrfernsehen.de@SD',
        ),
        LiveChannel(
            key='reg-eu-5ae59c0495', name='ARD-alpha (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='纪录科教', url='https://mcdn.br.de/br/fs/ard_alpha/hls/de/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/4/4b/ARD_alpha.svg/960px-ARD_alpha.svg.png', notes='欧洲精选（v0.86 实测 1688ms）', tvg_id='ARDalpha.de@SD',
        ),
        LiveChannel(
            key='reg-eu-496b944833', name='Das Erste HD (1080p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://daserste-live.ard-mcdn.de/daserste/live/hls/int/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/d/d1/ARD_Dachmarke_2014.svg/960px-ARD_Dachmarke_2014.svg.png', notes='欧洲精选（v0.86 实测 1796ms）', tvg_id='DasErste.de@HD',
        ),
        LiveChannel(
            key='reg-eu-e2aee25716', name='NDR Fernsehen Schleswig Holstein (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://mcdn.ndr.de/ndr/hls/ndr_fs/ndr_sh/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/e9/Logo_NDR_Fernsehen_2017.svg/960px-Logo_NDR_Fernsehen_2017.svg.png', notes='欧洲精选（v0.86 实测 3188ms）', tvg_id='NDRFernsehen.de@SchleswigHolstein',
        ),
        LiveChannel(
            key='reg-eu-d2534c1f04', name='NDR Fernsehen Niedersachsen (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://mcdn.ndr.de/ndr/hls/ndr_fs/ndr_nds/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/e9/Logo_NDR_Fernsehen_2017.svg/960px-Logo_NDR_Fernsehen_2017.svg.png', notes='欧洲精选（v0.86 实测 3203ms）', tvg_id='NDRFernsehen.de@Niedersachsen',
        ),
        LiveChannel(
            key='reg-eu-85c5fbe52b', name='NDR Fernsehen (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://mcdn.ndr.de/ndr/hls/ndr_fs/ndr_hh/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/e9/Logo_NDR_Fernsehen_2017.svg/960px-Logo_NDR_Fernsehen_2017.svg.png', notes='欧洲精选（v0.86 实测 3390ms）', tvg_id='NDRFernsehen.de@Hamburg',
        ),
        LiveChannel(
            key='reg-eu-ndr-2', name='NDR Fernsehen 线路2', provider='欧洲精选', country='德国',
            language='德语', category='综合频道', url='https://ndrint.akamaized.net/hls/live/2020766/ndr_int/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/e9/Logo_NDR_Fernsehen_2017.svg/960px-Logo_NDR_Fernsehen_2017.svg.png', notes='NDR 国际 1080P 备用流（v1.0 实测 1359ms）', tvg_id='NDRFernsehen.de@Hamburg',
        ),
        LiveChannel(
            key='reg-eu-26ec51cba0', name='NDR Fernsehen Mecklenburg Vorpommern (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综合频道', url='https://mcdn.ndr.de/ndr/hls/ndr_fs/ndr_mv/master.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/e/e9/Logo_NDR_Fernsehen_2017.svg/960px-Logo_NDR_Fernsehen_2017.svg.png', notes='欧洲精选（v0.86 实测 3422ms）', tvg_id='NDRFernsehen.de@MecklenburgVorpommern',
        ),
        LiveChannel(
            key='reg-eu-4a0b0f87bd', name='Eurosport 2 Germany', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='体育赛事', url='http://46.244.99.71:8181/stream/74/index.m3u8', source_type='hls', logo='https://i.imgur.com/f56dHgR.png', notes='欧洲精选（v0.86 实测 546ms）', user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36', tvg_id='Eurosport2.fr@Germany',
        ),
        LiveChannel(
            key='reg-eu-a53951ee70', name='Folx Music Television', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='音乐生活', url='https://folxapp.b-cdn.net/1080p/index.m3u8', source_type='hls', logo='https://i.imgur.com/ze04puX.png', notes='欧洲精选（v0.86 实测 859ms）', tvg_id='FolxMusicTelevision.de@SD',
        ),
        LiveChannel(
            key='reg-eu-fb887da895', name='Adria Music Television', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='音乐生活', url='https://adriaapp.b-cdn.net/1080p/index.m3u8', source_type='hls', logo='https://i.imgur.com/QoDpnKg.png', notes='欧洲精选（v0.86 实测 952ms）', tvg_id='AdriaMusicTelevision.de@SD',
        ),
        LiveChannel(
            key='reg-eu-1934182e69', name='Grjngo Western Movies (720p)', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='影视剧场', url='https://amogonetworx-grjngo-3-dk.samsung.wurl.tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/wFqhK3p.png', notes='欧洲精选（v0.86 实测 969ms）', tvg_id='GrjngoWesternMovies.de@SD',
        ),
        LiveChannel(
            key='reg-eu-e7b86a11a3', name='Nick/Comedy Central +1', provider='欧洲精选', country='德国',
            language='法语 / 德语', category='综艺娱乐', url='http://90.183.52.46:4000/play/a046/index.m3u8', source_type='hls', logo='https://i.imgur.com/08ZUI9k.png', notes='欧洲精选（v0.86 实测 1014ms）', tvg_id='NickComedyCentralPlus1.de@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-bfmtv', name='BFM TV (1080p)', provider='欧洲精选', country='法国',
            language='法语', category='新闻资讯', url='https://n-5-2.eu.cdn-redge.media/livehls/oeu/mt/live/bfm_tv/live.livx/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/YJCcczD.png', notes='法国 BFM TV 24h 新闻 1080P 流（v1.1.0 实测 1843ms）', tvg_id='BFMTV.fr@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-bfm-tech', name='BFM Tech & Co (1080p)', provider='欧洲精选', country='法国',
            language='法语', category='财经商业', url='https://ncdn-live-bfm.pfd.sfr.net/shls/LIVE$BFM_TECHANDCO/index.m3u8?end=END&start=LIVE', source_type='hls', logo='https://i.imgur.com/FQ0FpXV.png', notes='法国 BFM 科技与商业 1080P 流（v1.1.0 实测）', tvg_id='BFMTechCo.fr@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-motorvision', name='Motorvision HD (1080p)', provider='欧洲精选', country='德国',
            language='德语 / 英语', category='体育赛事', url='https://mvg-mv.otteravision.com/mvg/mv/mv_1080p.m3u8', source_type='hls', logo='https://i.imgur.com/v4kj8pI.png', notes='德国汽车运动频道 1080P 流（v1.1.0 实测 281ms）', tvg_id='Motorvision.de@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-euronews-fr', name='Euronews 法语 (720p)', provider='欧洲精选', country='法国',
            language='法语', category='新闻资讯', url='https://2f6c5bf4.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/UmxheHhUVi1ldV9FdXJvbmV3c0ZyYW5jYWlzX0hMUw/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/8t9mdg9.png', notes='Euronews 法语新闻公开流（v1.1.0 实测 2031ms）', tvg_id='EuronewsFrench.fr@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-euronews-it', name='Euronews 意语 (720p)', provider='欧洲精选', country='法国',
            language='意大利语', category='新闻资讯', url='https://acb6ca89.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/UmxheHhUVi1ldV9FdXJvbmV3c0l0YWxpYW5vX0hMUw/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/8t9mdg9.png', notes='Euronews 意大利语新闻公开流（v1.1.0 实测 2078ms）', tvg_id='EuronewsItalian.fr@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-euronews-ru', name='Euronews 俄语 (720p)', provider='欧洲精选', country='法国',
            language='俄语', category='新闻资讯', url='https://cdn-euronews.akamaized.net/live/eds/euronews-ru/25071/index.m3u8', source_type='hls', logo='https://i.imgur.com/8t9mdg9.png', notes='Euronews 俄语 Akamai 官方流（v1.1.0 实测 2233ms）', tvg_id='EuronewsRussian.fr@SD',
        ),
        LiveChannel(
            key='reg-eu-s12-euronews-es', name='Euronews 西语 (1080p)', provider='欧洲精选', country='法国',
            language='西班牙语', category='新闻资讯', url='https://iptv.bitred.cl/euronews/index.m3u8', source_type='hls', logo='https://i.imgur.com/8t9mdg9.png', notes='Euronews 西班牙语新闻流（v1.1.0 实测 2437ms）', tvg_id='EuronewsSpanish.fr@SD',
        ),
    ),
    "ca_au": (
        LiveChannel(
            key='reg-ca_au-1496704b9f', name='Hamdard TV (1080p)', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='https://tv.hamdardtv.com/hamdard/index.m3u8', source_type='hls', logo='https://i.ibb.co/JcD2xck/logo-hamda.png', notes='加澳精选（v0.86 实测 1109ms）', tvg_id='HamdardTV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-daee04d932', name='CityNews Toronto (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='https://citynewsregional.akamaized.net/hls/live/1024052/Regional_Live_7/master.m3u8', source_type='hls', logo='https://m.media-amazon.com/images/I/51Icdznow+L.png', notes='加澳精选（v0.86 实测 1344ms）', tvg_id='CityNewsToronto.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-0298a227a8', name='CNN (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='https://tvsen6.aynaott.com/cnn/index.m3u8', source_type='hls', logo='https://jiotvimages.cdn.jio.com/dare_images/images/CNN.png', notes='加澳精选（v0.86 实测 1375ms）', tvg_id='CNN.us@SD',
        ),
        LiveChannel(
            key='reg-ca_au-7bd2c0218d', name='CityNews Vancouver (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='https://citynewsregional.akamaized.net/hls/live/1024054/Regional_Live_9/master.m3u8', source_type='hls', logo='https://m.media-amazon.com/images/I/51Icdznow+L.png', notes='加澳精选（v0.86 实测 1405ms）', tvg_id='CityNewsVancouver.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-19c084680d', name='CityNews Calgary (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='https://citynewsregional.akamaized.net/hls/live/1024053/Regional_Live_8/master.m3u8', source_type='hls', logo='https://m.media-amazon.com/images/I/51Icdznow+L.png', notes='加澳精选（v0.86 实测 1546ms）', tvg_id='CityNewsCalgary.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-9b92bef0c5', name='CityNews Edmonton', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='https://citynewsregional.akamaized.net/hls/live/1024053/Regional_Live_8/Video-2Mbps.m3u8', source_type='hls', logo='https://m.media-amazon.com/images/I/51Icdznow+L.png', notes='加澳精选（v0.86 实测 1844ms）', tvg_id='CityNewsEdmonton.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-icirdi', name='ICI RDI (720p)', provider='加澳精选', country='加拿大',
            language='法语', category='新闻资讯', url='https://rcavlive.akamaized.net/hls/live/704025/xcanrdi/master.m3u8', source_type='hls', notes='加拿大广播公司 ICI RDI 新闻台（v1.0 实测 1608ms）',
        ),
        LiveChannel(
            key='reg-ca_au-icitele', name='ICI Télé HD (720p)', provider='加澳精选', country='加拿大',
            language='法语', category='综合频道', url='https://rcavlive.akamaized.net/hls/live/696615/xcancbft/master.m3u8', source_type='hls', notes='加拿大广播公司法语综合台（v1.0 实测 1672ms）',
        ),
        LiveChannel(
            key='reg-ca_au-toronto360', name='Toronto 360 TV (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='综合频道', url='http://cdn3.toronto360.tv:8081/toronto360/hd/playlist.m3u8', source_type='hls', notes='多伦多本地综合频道（v1.0 实测 905ms）',
        ),
        LiveChannel(
            key='reg-ca_au-10bold', name='10 Bold Australia', provider='加澳精选', country='澳大利亚',
            language='英语', category='综合频道', url='https://dce3793146fef017.mediapackage.us-west-2.amazonaws.com/out/v1/55cdf73af7894775ba6de8f57482b66a/CMAF_HLS/index.m3u8', source_type='hls', notes='澳大利亚 10 Bold 综合频道（v1.0 实测 1063ms）',
        ),
        LiveChannel(
            key='reg-ca_au-c31', name='C31 Melbourne', provider='加澳精选', country='澳大利亚',
            language='英语', category='综合频道', url='https://d1k6kax80wecy5.cloudfront.net/RLnAKY/index.m3u8', source_type='hls', notes='墨尔本公共电视台 C31（v1.0 实测 1203ms）',
        ),
        LiveChannel(
            key='reg-ca_au-59267ac7aa', name='GurSikh Sabha TV (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='纪录科教', url='http://cdn12.henico.net:8080/live/gsctv/index.m3u8', source_type='hls', logo='https://i.imgur.com/2EKCtQm.png', notes='加澳精选（v0.86 实测 280ms）', tvg_id='GurSikhSabhaTV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-11d2a5e498', name='Dukh Nivaran (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='纪录科教', url='http://cdn12.henico.net:8080/live/dncal/index.m3u8', source_type='hls', logo='https://i.imgur.com/Zh60l1x.png', notes='加澳精选（v0.86 实测 282ms）', tvg_id='DukhNivaran.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-398c1b52bc', name='HLN (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='新闻资讯', url='http://23.237.104.106:8080/USA_HLN/index.m3u8', source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/4/4f/HLN_%28TV_network%29_2017_logo.svg/960px-HLN_%28TV_network%29_2017_logo.svg.png', notes='加澳精选（v0.86 实测 484ms）', tvg_id='HLN.us@SD',
        ),
        LiveChannel(
            key='reg-ca_au-0cb7a1564f', name='Az Star TV (1080p)', provider='加澳精选', country='加拿大',
            language='英语', category='综合频道', url='http://live.azstartv.com/azstar/smil:azstar.smil/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/di3XX5L.png', notes='加澳精选（v0.86 实测 515ms）', tvg_id='AzStarTV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-52bd999015', name='Canada One (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='综合频道', url='http://cdn8.live247stream.com/canadaone/tv/playlist.m3u8', source_type='hls', notes='加澳精选（v0.86 实测 530ms）', tvg_id='CanadaOne.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-22a598dd87', name='Gaunda Punjab TV (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='综合频道', url='http://cdn6.live247stream.com/gaundapunjab/tv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/ArRZRM3.png', notes='加澳精选（v0.86 实测 546ms）', tvg_id='GaundaPunjabTV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-67bd79173c', name='5AAB TV (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='综艺娱乐', url='http://158.69.124.9:1935/5aabtv/5aabtv/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/jrGrfof.png', notes='加澳精选（v0.86 实测 1000ms）', tvg_id='5AABTV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-1b97e9df13', name='Autentic History (1080p)', provider='加澳精选', country='加拿大',
            language='英语', category='纪录科教', url='https://9e754fa707344ccca6d84955c8fcaf36.mediatailor.us-east-1.amazonaws.com/v1/master/44f73ba4d03e9607dcd9bebdcb8494d86964f1d8/RlaxxTV-eu_AutenticHistory/playlist.m3u8', source_type='hls', logo='https://d3b6luslimvglo.cloudfront.net/images/79/rlaxximages/channels-rescaled/icon-white/autentichistory_white.png', notes='加澳精选（v0.86 实测 1046ms）', tvg_id='AutenticHistory.de@SD',
        ),
        LiveChannel(
            key='reg-ca_au-4d399c5ab4', name='Autentic Travel (1080p)', provider='加澳精选', country='加拿大',
            language='英语', category='音乐生活', url='https://cb0c87cc605942ff9766a4e6744bbadc.mediatailor.us-east-1.amazonaws.com/v1/master/44f73ba4d03e9607dcd9bebdcb8494d86964f1d8/RlaxxTV-eu_AutenticTravel/playlist.m3u8', source_type='hls', logo='https://d3b6luslimvglo.cloudfront.net/images/79/rlaxximages/channels-rescaled/icon-white/autentictravel_white.png', notes='加澳精选（v0.86 实测 1046ms）', tvg_id='AutenticTravel.de@SD',
        ),
        LiveChannel(
            key='reg-ca_au-d2879a6967', name='Deshi TV (720p)', provider='加澳精选', country='加拿大',
            language='英语', category='综合频道', url='https://deshitv.deshitv24.net/live/myStream/playlist.m3u8', source_type='hls', logo='https://i.imgur.com/PzqzgMm.png', notes='加澳精选（v0.86 实测 1172ms）', tvg_id='DeshiTV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-b4977c9a1f', name='FEVA TV (1080p)', provider='加澳精选', country='加拿大',
            language='英语', category='综艺娱乐', url='https://d3c1w351ahk83d.cloudfront.net/scheduler/scheduleMaster/416.m3u8', source_type='hls', logo='https://i.imgur.com/QSi0YTS.png', notes='加澳精选（v0.86 实测 1219ms）', tvg_id='FEVATV.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-d2f17dc015', name='ICnet 1', provider='加澳精选', country='加拿大',
            language='英语', category='纪录科教', url='https://icnet1hls.wns.live/hls/stream.m3u8', source_type='hls', logo='https://i.imgur.com/aeS4Sjv.png', notes='加澳精选（v0.86 实测 1265ms）', tvg_id='ICnet1.ca@SD',
        ),
        LiveChannel(
            key='reg-ca_au-24c26706a4', name='INWILD (1080p)', provider='加澳精选', country='加拿大',
            language='英语', category='纪录科教', url='https://amg00861-terninternation-inwild-samsunguk-w5wic.amagi.tv/playlist/amg00861-terninternation-inwild-samsunguk/playlist.m3u8', source_type='hls', logo='https://cdn.uc.assets.prezly.com/92770c71-9d6f-400f-8311-38e9cfec52c2/InWild_landscape-green.png', notes='加澳精选（v0.86 实测 1265ms）', tvg_id='INWILD.nl@SD',
        ),
    ),
    "news": (
        LiveChannel(
            key='reg-news-cnn-intl', name='CNN International 1080P', provider='国际新闻', country='国际',
            language='英语', category='新闻', url='https://d3bp6dwmpbdajl.cloudfront.net/v1/master/3722c60a815c199d9c0ef36c5b73da68a62b09d1/cc-ury0meh5m4nzm/index.m3u8',
            source_type='hls', notes='CNN 国际频道 CloudFront 1080P（v0.83 滑窗实测）',
        ),
        LiveChannel(
            key='reg-news-cnn-intl-2', name='CNN International 线路2', provider='国际新闻', country='国际',
            language='英语', category='新闻', url='https://d2sybdl23b9psq.cloudfront.net/v1/master/3722c60a815c199d9c0ef36c5b73da68a62b09d1/cc-bocx3i7bjz0dg/CNNFAST_GB.m3u8',
            source_type='hls', notes='CNN 国际频道备用 1080P（v0.83 滑窗实测）',
        ),
        LiveChannel(
            key='reg-news-cnn18', name='CNN News 18 1080P', provider='国际新闻', country='国际',
            language='英语', category='新闻', url='https://n18syndication.akamaized.net/bpk-tv/CNN_News18_NW18_MOB/output01/master.m3u8',
            source_type='hls', notes='CNN News 18 Akamai 1080P（v0.83 滑窗实测 484ms）',
        ),
        LiveChannel(
            key='reg-news-cnn-br', name='CNN Brasil 1080P', provider='国际新闻', country='国际',
            language='葡萄牙语', category='新闻', url='https://d25usgadhphvwi.cloudfront.net/hls/main.m3u8',
            source_type='hls', notes='CNN 巴西 CloudFront 1080P（v0.83 滑窗实测 610ms）',
        ),
        LiveChannel(
            key='reg-news-euronews-3', name='Euronews 欧洲新闻 线路3', provider='国际新闻', country='国际',
            language='英语', category='新闻资讯', url='https://dash4.antik.sk/live/test_euronews/playlist.m3u8',
            source_type='hls', notes='Euronews 英语国际备用线 3（v1.0 实测 1515ms）', tvg_id='EuronewsEnglish.fr@SD',
        ),
        LiveChannel(
            key='reg-news-ajm', name='Al Jazeera Mubasher 1080P', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://live-hls-apps-ajm-fa.getaj.net/AJM/index.m3u8',
            source_type='hls', notes='半岛电视台直击频道官方流（v1.0 实测 1469ms）',
        ),
        LiveChannel(
            key='reg-news-aja-3', name='Al Jazeera 阿拉伯语 线路3', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://live-hls-web-aja2-gcp.thehlive.com/AJA2/index.m3u8',
            source_type='hls', notes='半岛电视台 GCP 备用线 3（v1.0 实测 1452ms）',
        ),
        LiveChannel(
            key='reg-news-skynews-intl', name='Sky News Extra (1080p)', provider='国际新闻', country='国际',
            language='英语', category='新闻资讯', url='https://skynewsau-live.akamaized.net/hls/live/2002690/skynewsau-extra2/master.m3u8',
            source_type='hls', notes='Sky News 国际直播备用流（v1.0 实测 1500ms）',
        ),
        LiveChannel(
            key='reg-news-s12-reuters', name='Reuters TV (1080p)', provider='国际新闻', country='国际',
            language='英语', category='新闻资讯', url='https://amg00453-reuters-amg00453c1-rakuten-uk-2110.playouts.now.amagi.tv/playlist/amg00453-reuters-reuters-rakutenuk/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/6eQ2nCJ.png', notes='路透社全球新闻 1080P 官方 Amagi 流（v1.1.0 实测 1406ms）', tvg_id='ReutersTV.us@SD',
        ),
        LiveChannel(
            key='reg-news-s12-cnbc-prime', name='CNBC TV18 Prime HD (1080p)', provider='国际新闻', country='国际',
            language='英语', category='财经商业', url='https://n18syndication.akamaized.net/bpk-tv/CNBC_Tv18_Prime_HD_NW18_MOB/output01/index.m3u8',
            source_type='hls', notes='CNBC 国际财经 1080P Akamai 流（v1.1.0 实测 407ms）', tvg_id='CNBCTV18PrimeHD.in@SD',
        ),
        LiveChannel(
            key='reg-news-s12-cnbc-18', name='CNBC TV18 (1080p)', provider='国际新闻', country='国际',
            language='英语', category='财经商业', url='https://n18syndication.akamaized.net/bpk-tv/CNBC_TV18_NW18_MOB/output01/index.m3u8',
            source_type='hls', notes='CNBC 商业新闻 1080P Akamai 流（v1.1.0 实测 608ms）', tvg_id='CNBCTV18.in@SD',
        ),
        LiveChannel(
            key='reg-news-s12-cnbc-awaaz', name='CNBC Awaaz (1080p)', provider='国际新闻', country='国际',
            language='英语 / 印地语', category='财经商业', url='https://n18syndication.akamaized.net/bpk-tv/CNBC_Awaaz_NW18_MOB/output01/master.m3u8',
            source_type='hls', notes='CNBC 市场频道 1080P Akamai 流（v1.1.0 实测 1139ms）', tvg_id='CNBCAwaaz.in@SD',
        ),
        LiveChannel(
            key='reg-news-s12-ndtv-profit', name='NDTV Profit (1080p)', provider='国际新闻', country='国际',
            language='英语', category='财经商业', url='https://ndtvprofit.akamaized.net/hls/live/2107404/ndtvprofit/chunklist_5.m3u8',
            source_type='hls', notes='NDTV Profit 财经商业 Akamai 流（v1.1.0 实测 687ms）', tvg_id='NDTVProfit.in@SD',
        ),
        LiveChannel(
            key='reg-news-s12-ajm-2', name='Al Jazeera Mubasher 线路2', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://live-hls-apps-ajm2-fa.getaj.net/AJM2/index.m3u8',
            source_type='hls', logo='https://i.imgur.com/nJmi6G6.png', notes='半岛电视台直击频道官方备用线 2（v1.1.0 实测 2250ms）', tvg_id='AlJazeeraMubasherBroadcast2.qa@SD',
        ),
        LiveChannel(
            key='reg-news-s12-alarabiya-en', name='Al Arabiya English (1080p)', provider='国际新闻', country='国际',
            language='英语', category='新闻资讯', url='https://live.alarabiya.net/alarabiapublish/english/playlist_dvr.m3u8',
            source_type='hls', notes='阿拉比亚英语国际新闻 1080P 官方流（v1.1.0 实测 1077ms）', tvg_id='AlArabiyaEnglish.sa@SD',
        ),
        LiveChannel(
            key='reg-news-s12-alarabiya-biz', name='Al Arabiya Business (1080p)', provider='国际新闻', country='国际',
            language='阿拉伯语', category='财经商业', url='https://live.alarabiya.net/alarabiapublish/aswaaq.smil/playlist.m3u8',
            source_type='hls', notes='阿拉比亚财经商业 1080P 官方流（v1.1.0 实测 1172ms）', tvg_id='AlArabiyaBusiness.ae@SD',
        ),
        LiveChannel(
            key='reg-news-s12-alarabiya', name='Al Arabiya (1080p)', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://live.alarabiya.net/alarabiapublish/alarabiya.smil/playlist.m3u8',
            source_type='hls', notes='阿拉比亚国际新闻 1080P 官方流（v1.1.0 实测 875ms）', tvg_id='Alarabiya.ae@SD',
        ),
        LiveChannel(
            key='reg-news-s12-alhadath', name='Al Hadath (1080p)', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://shd-gcp-live.edgenextcdn.net/live/bitmovin-hadath/2ff87ec4c2f3ede35295a20637d9f8fd/index.m3u8',
            source_type='hls', logo='https://i.imgur.com/De4SEWE.png', notes='Al Hadath 实时国际新闻 1080P 流（v1.1.0 实测 843ms）', tvg_id='AlHadath.sa@SD',
        ),
        LiveChannel(
            key='reg-news-s12-alaraby-1', name='Al Araby TV (1080p)', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://live.kwikmotion.com/alaraby1live/alaraby_abr/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/YMqWEe4.png', notes='Al Araby 国际新闻 1080P 官方流（v1.1.0 实测 1171ms）', tvg_id='AlArabyTV.qa@SD',
        ),
        LiveChannel(
            key='reg-news-s12-africanews', name='Africanews English (720p)', provider='国际新闻', country='国际',
            language='英语', category='新闻资讯', url='https://cdn-euronews.akamaized.net/live/eds/africanews-en/25049/index.m3u8',
            source_type='hls', logo='https://i.imgur.com/5UxU4zc.png', notes='Euronews 旗下非洲英语国际新闻 Akamai 流（v1.1.0 实测 687ms）', tvg_id='AfricanewsEnglish.fr@SD',
        ),
        LiveChannel(
            key='reg-news-s12-skynews-ex3', name='Sky News Extra 线路2', provider='国际新闻', country='国际',
            language='英语', category='新闻资讯', url='https://skynewsau-live.akamaized.net/hls/live/2002691/skynewsau-extra3/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/ZsPb8nL.png', notes='Sky News Extra 3 Akamai 备用流（v1.1.0 实测 1389ms）', tvg_id='SkyNewsExtra3.au@SD',
        ),
        LiveChannel(
            key='reg-news-s12-skynews-ar', name='Sky News Arabia (1080p)', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://live-stream.skynewsarabia.com/c-horizontal-channel/horizontal-stream/index.m3u8',
            source_type='hls', logo='https://i.imgur.com/SvjU4h6.png', notes='天空新闻阿拉伯台 1080P 官方流（v1.1.0 实测 937ms）', tvg_id='SkyNewsArabia.ae@HD',
        ),
        LiveChannel(
            key='reg-news-s12-skynews-ar-2', name='Sky News Arabia 线路2', provider='国际新闻', country='国际',
            language='阿拉伯语', category='新闻资讯', url='https://stream.skynewsarabia.com/ott/ott.m3u8',
            source_type='hls', logo='https://i.imgur.com/SvjU4h6.png', notes='天空新闻阿拉伯台 1080P 备用线 2（v1.1.0 实测 921ms）', tvg_id='SkyNewsArabia.ae@SD',
        ),
        LiveChannel(
            key='reg-news-s12-cctvplus2', name='CCTV+ 2 国际新闻信号', provider='国际新闻', country='国际',
            language='英语 / 多语言', category='新闻资讯', url='https://cd-live-stream.news.cctvplus.com/live/smil:CHANNEL2.smil/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/qSg862A.png', notes='CCTV+ 国际新闻直播信号流（v1.1.0 实测 531ms）', tvg_id='CCTVPlus2.cn@SD',
        ),
    ),
    "documentary": (
        LiveChannel(
            key='reg-doc-animal-1', name='Animal Planet HD', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://23.237.104.106:8080/USA_ANIMAL_PLANET/index.m3u8',
            source_type='hls', notes='动物星球高清纪录频道（v1.0 实测 655ms）',
        ),
        LiveChannel(
            key='reg-doc-animal-2', name='Animal Planet 线路2', provider='全球纪录片', country='国际',
            language='英语 / 西语', category='纪录科教', url='http://15.204.246.24:8080/AnimalPlanetHD/index.m3u8',
            source_type='hls', notes='动物星球高清备用线路 2（v1.0 实测 703ms）',
        ),
        LiveChannel(
            key='reg-doc-history-1', name='History Channel HD', provider='全球纪录片', country='国际',
            language='英语 / 西语', category='纪录科教', url='http://15.204.246.24:8080/HistoryHD/index.m3u8',
            source_type='hls', notes='历史频道 1080P 纪录流（v1.0 实测 655ms）',
        ),
        LiveChannel(
            key='reg-doc-history-2', name='History Channel 线路2', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.15.50/live/test_history/playlist.m3u8',
            source_type='hls', notes='历史频道欧洲备用线路 2（v1.0 实测 734ms）',
        ),
        LiveChannel(
            key='reg-doc-getfactual', name='Get.factual (720p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://d1nhni5l2n8hjt.cloudfront.net/gf.m3u8',
            source_type='hls', notes='纪实探索公开流（v1.0 实测 438ms）',
        ),
        LiveChannel(
            key='reg-doc-lawcrime', name='Law & Crime (720p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://a-cdn.klowdtv.com/live3/law_720p/playlist.m3u8',
            source_type='hls', notes='法治与纪实公开流（v1.0 实测 516ms）',
        ),
        LiveChannel(
            key='reg-doc-heroes', name='American Heroes Channel (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://23.237.104.106:8080/USA_AMERICAN_HEROES/index.m3u8',
            source_type='hls', notes='历史与人物纪实频道（v1.0 实测 657ms）',
        ),
        LiveChannel(
            key='reg-doc-cctv-gfjs', name='CCTV 国防科技 (1080p)', provider='全球纪录片', country='中国大陆',
            language='中文', category='纪录科教', url='http://38.75.136.137:98/gslb/dsdqpub/gfjs.m3u8?auth=testpub',
            source_type='hls', notes='国防科技科教频道（v1.0 实测 671ms）',
        ),
        LiveChannel(
            key='reg-doc-s12-nasa', name='NASA TV (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://stream.nasatv.com.mk/hls/nasatv_live.m3u8',
            source_type='hls', logo='https://i.imgur.com/9rB4VZy.png', notes='NASA 太空与科学探索 1080P 公开流（v1.1.0 实测）', tvg_id='NasaTV.mk@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-outersphere', name='OuterSphere 太空探索 (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://d3o593mz1glx8d.cloudfront.net/OuterSphere_US.m3u8',
            source_type='hls', notes='宇宙天文与太空科普 1080P CloudFront 流（v1.1.0 实测 500ms）', tvg_id='OuterSphere.us@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-lovenature-4k', name='Love Nature 4K', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.15.50/live/test_love_nature_uhd_atktv/playlist.m3u8',
            source_type='hls', notes='Love Nature 4K UHD 自然野生动物超高清流（v1.1.0 实测 812ms）', tvg_id='LoveNature.ca@4KCzechia',
        ),
        LiveChannel(
            key='reg-doc-s12-lovenature-1', name='Love Nature HD (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://mumbai-edge.smartplaytv.in/LoveNature/index.m3u8',
            source_type='hls', notes='Love Nature 1080P 自然生态纪录台（v1.1.0 实测 1093ms）', tvg_id='LoveNature.ca@HD',
        ),
        LiveChannel(
            key='reg-doc-s12-lovenature-2', name='Love Nature 线路2', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.15.50/live/test_lovenature/playlist.m3u8',
            source_type='hls', notes='Love Nature 自然纪录片备用线路 2（v1.1.0 实测 750ms）', tvg_id='LoveNature.ca@Czechia',
        ),
        LiveChannel(
            key='reg-doc-s12-travelxp-4k', name='Travelxp 4K', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.7.14/live/travel_xp_4k/index.m3u8',
            source_type='hls', notes='Travelxp 4K UHD 环球人文地理超高清台（v1.1.0 实测 813ms）', tvg_id='Travelxp.in@4KCzechia',
        ),
        LiveChannel(
            key='reg-doc-s12-home-4k', name='Home 4K 自然慢直播', provider='全球纪录片', country='国际',
            language='纯自然声 / 英语', category='纪录科教', url='http://88.212.7.14/live/test_home_uhd_tizen/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/3UXk7JR.png', notes='Home 4K UHD 全球森林海洋慢直播超高清台（v1.1.0 实测 718ms）', tvg_id='Home4K.ru@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-public-4k', name='Public 4K TV HD', provider='全球纪录片', country='国际',
            language='英语', category='综合频道', url='http://103.180.240.141:8080/hls/main1/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/JxEzgDP.png', notes='Public 4K 超高清综合公开台（v1.1.0 实测 500ms）', tvg_id='Public4KTV.np@HD',
        ),
        LiveChannel(
            key='reg-doc-s12-eurosport-4k', name='Eurosport 4K', provider='全球纪录片', country='国际',
            language='英语', category='体育赛事', url='http://88.212.15.50/live/esp_4k_atk/playlist.m3u8',
            source_type='hls', notes='Eurosport 4K UHD 超高清体育频道（v1.1.0 实测 781ms）', tvg_id='Eurosport4KCzechia.cz@UHD',
        ),
        LiveChannel(
            key='reg-doc-s12-bbcearth-1', name='BBC Earth (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://amg00793-amg00793c6-vizio-us-2670.playouts.now.amagi.tv/playlist/amg00793-bbcstudios-bbcearthaall-vizious/playlist.m3u8',
            source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/7/7e/BBC_Earth_2023.svg', notes='BBC Earth 1080P 自然科学旗舰纪录台（v1.1.0 实测 1890ms）', tvg_id='BBCEarth.uk@US',
        ),
        LiveChannel(
            key='reg-doc-s12-bbcearth-2', name='BBC Earth 线路2', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.7.14/live/test_bbc_eartch_hevc/playlist.m3u8',
            source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/7/7e/BBC_Earth_2023.svg', notes='BBC Earth HEVC 备用线 2（v1.1.0 实测 750ms）', tvg_id='BBCEarth.uk@Czechia',
        ),
        LiveChannel(
            key='reg-doc-s12-bbcearth-3', name='BBC Earth 线路3', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.7.14/live/bbce_hun/index.m3u8',
            source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/7/7e/BBC_Earth_2023.svg', notes='BBC Earth 欧洲备用线 3（v1.1.0 实测 812ms）', tvg_id='BBCEarth.uk@Hungary',
        ),
        LiveChannel(
            key='reg-doc-s12-natgeo-1', name='National Geographic HD (1080p)', provider='全球纪录片', country='国际',
            language='英语 / 西语', category='纪录科教', url='http://138.121.15.230:9002/NAT-GEO/index.m3u8',
            source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/f/fc/Natgeologo.svg/960px-Natgeologo.svg.png', notes='国家地理频道 1080P 高清流（v1.1.0 实测 843ms）', tvg_id='NationalGeographic.mx@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-natgeo-2', name='National Geographic 线路2', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.15.50/live/test_ngc/playlist.m3u8',
            source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/f/fc/Natgeologo.svg/960px-Natgeologo.svg.png', notes='国家地理频道欧洲备用线 2（v1.1.0 实测 750ms）', tvg_id='NationalGeographic.cz@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-natgeo-3', name='National Geographic 线路3', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='http://88.212.7.14/live/ngc_hun/index.m3u8',
            source_type='hls', logo='https://upload.wikimedia.org/wikipedia/commons/thumb/f/fc/Natgeologo.svg/960px-Natgeologo.svg.png', notes='国家地理频道欧洲备用线 3（v1.1.0 实测 718ms）', tvg_id='NationalGeographic.hu@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-curiosity', name='Curiosity NOW (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://eafbca58.wurl.com/master/319dc4325e352117ff2ba16d22f2fb8968990c39/U2VsZWN0VFZfQ3VyaW9zaXR5Tk9XVVNfSExT/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/gJ9eMaG.png', notes='CuriosityStream 科学探索 1080P 公开流（v1.1.0 实测 1171ms）', tvg_id='CuriosityNOW.de@EN',
        ),
        LiveChannel(
            key='reg-doc-s12-docplus', name='Documentary+ (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://ef79b15c8c7c46c7a9de9d33001dbd07.mediatailor.us-west-2.amazonaws.com/v1/master/ba62fe743df0fe93366eba3a257d792884136c7f/LINEAR-859-DOCUMENTARYPLUS-DOCUMENTARYPLUS/mt/documentaryplus/859/hls/master/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/x57klfS.png', notes='Documentary+ 获奖纪录电影 24h 频道（v1.1.0 实测 750ms）', tvg_id='DocumentaryPlus.us@US',
        ),
        LiveChannel(
            key='reg-doc-s12-disc-sci', name='Discovery Science (1080p)', provider='全球纪录片', country='国际',
            language='英语 / 西语', category='纪录科教', url='https://cdnbarinas.tvzamora.com/dscience/index.m3u8',
            source_type='hls', notes='探索科学频道 1080P 流（v1.1.0 实测 1858ms）', tvg_id='DiscoveryScienceLatinAmerica.us@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-scivie', name='Science & Vie TV (720p)', provider='全球纪录片', country='国际',
            language='法语', category='纪录科教', url='https://r.eu.cdn-redge.media/livehls/oeu/mt/live/science_et_vie/live.livx/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/9ELsSMI.png', notes='法国科学与生活科普频道（v1.1.0 实测）', tvg_id='ScienceVieTV.fr@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-inwonder', name='InWonder 科普探索 (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://amg00861-terninternation-inwonder-samsungau-1k63k.amagi.tv/playlist/amg00861-terninternation-inwonder-samsungau/playlist.m3u8',
            source_type='hls', notes='工程科技与自然科学 1080P 官方流（v1.1.0 实测）', tvg_id='InWonder.nl@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-wonder', name='Wonder 科学探索 (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://lds-wonder-rakuten.amagi.tv/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/LquGNbh.png', notes='Wonder 科技与工程纪实 1080P 流（v1.1.0 实测）', tvg_id='Wonder.uk@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-historyhit', name='History Hit (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://lds-timeline-rakuten.amagi.tv/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/ulHoqlP.png', notes='History Hit 世界历史纪录片 1080P 流（v1.1.0 实测 1157ms）', tvg_id='HistoryHit.uk@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-historyasia', name='History Asia (720p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://freem3u.xyz/api/live/play.m3u8?vid=9856',
            source_type='hls', notes='历史频道亚洲版公开流（v1.1.0 实测 983ms）', tvg_id='HistoryAsia.us@SD',
        ),
        LiveChannel(
            key='reg-doc-s12-adv-earth', name='Adventure Earth (1080p)', provider='全球纪录片', country='国际',
            language='英语', category='纪录科教', url='https://a57e9c69976649b582a8d7604c00e69a.mediatailor.us-east-1.amazonaws.com/v1/master/44f73ba4d03e9607dcd9bebdcb8494d86964f1d8/RlaxxTV-eu_AdventureEarth/playlist.m3u8',
            source_type='hls', notes='地球自然探险 1080P 纪录台（v1.1.0 实测 1391ms）', tvg_id='AdventureEarth.de@SD',
        ),
    ),
    "movies": (
        LiveChannel(
            key='reg-mov-s12-24hfree', name='24 Hour Free Movies (720p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://d1j2u714xk898n.cloudfront.net/scheduler/scheduleMaster/145.m3u8',
            source_type='hls', logo='https://i.imgur.com/iSVnzR1.png', notes='24 小时公版经典电影轮播 CloudFront 流（v1.1.0 实测 686ms）', tvg_id='24HourFreeMovies.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-artflix', name='ARTFLIX Movie Classics (720p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://amogonetworx-artflix-1-nl.samsung.wurl.tv/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/5pOZQB4.png', notes='ARTFLIX 影史经典电影 24h 轮播台（v1.1.0 实测 1093ms）', tvg_id='ARTFLIXMovieClassics.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-30aclassic', name='30A TV Classic Movies (720p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://30a-tv.com/feeds/pzaz/30atvmovies.m3u8',
            source_type='hls', notes='经典黑白与黄金时代电影 24h 轮播台（v1.1.0 实测）', tvg_id='30ATVClassicMovies.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-hallmark', name='Hallmark Movies & More (1080p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://dbrb49pjoymg4.cloudfront.net/v1/master/3fec3e5cac39a52b2132f9c66c83dae043dc17d4/prod_default_xumo-ams-aws/master.m3u8?ads.xumo_channelId=99991709',
            source_type='hls', notes='Hallmark 家庭与剧情电影 24h 轮播（v1.1.0 实测 656ms）', tvg_id='HallmarkMoviesMore.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-amc-thriller', name='AMC Thrillers (1080p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://amc-rushbyamc-1-us.vizio.wurl.tv/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/EVD0aIt.png', notes='AMC 悬疑惊悚电影 1080P 24h 轮播（v1.1.0 实测 1016ms）', tvg_id='AMCThrillers.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-amc-eu-1', name='AMC Europe', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='http://88.212.7.14/live/amc_hun/index.m3u8',
            source_type='hls', notes='AMC 欧洲电影剧场主线（v1.1.0 实测 718ms）', tvg_id='AMCEurope.uk@Hungary',
        ),
        LiveChannel(
            key='reg-mov-s12-amc-eu-2', name='AMC Europe 线路2', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='http://88.212.7.14/live/test_amc_25p/playlist.m3u8',
            source_type='hls', notes='AMC 欧洲电影剧场备用线 2（v1.1.0 实测 733ms）', tvg_id='AMCEurope.uk@CzechRepublic',
        ),
        LiveChannel(
            key='reg-mov-s12-bbc-drama-1', name='BBC Drama (1080p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://linear-938.frequency.stream/mt/vizio/938/hls/master/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/HctHhLL.png', notes='BBC 经典英剧 1080P 24h 剧场（v1.1.0 实测 718ms）', tvg_id='BBCDrama.uk@US',
        ),
        LiveChannel(
            key='reg-mov-s12-bbc-drama-2', name='BBC Drama 线路2', provider='24h电影轮播', country='国际',
            language='英语 / 西语', category='影视剧场', url='https://amg00793-amg00793c40-rakuten-es-5444.playouts.now.amagi.tv/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/HctHhLL.png', notes='BBC Drama Amagi 1080P 备用线 2（v1.1.0 实测 1639ms）', tvg_id='BBCDrama.uk@Spain',
        ),
        LiveChannel(
            key='reg-mov-s12-western-1', name='Cine Western 经典西部片 (1080p)', provider='24h电影轮播', country='国际',
            language='英语 / 法语', category='影视剧场', url='https://amg00711-zylo-amg00711c8-rakuten-uk-2686.playouts.now.amagi.tv/playlist/amg00711-zylofast-cinewestern-rakutenuk/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/tteOFkL.png', notes='经典西部电影 1080P 24h 轮播（v1.1.0 实测 1625ms）', tvg_id='CineWestern.fr@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-western-2', name='Cine Western 经典西部片 线路2', provider='24h电影轮播', country='国际',
            language='英语 / 西语', category='影视剧场', url='https://d2nq34q0i1r3la.cloudfront.net/v1/master/3722c60a815c199d9c0ef36c5b73da68a62b09d1/cc-awohw8g217ho8/CineWestern_ES.m3u8',
            source_type='hls', logo='https://i.imgur.com/2UROzSc.png', notes='经典西部电影 CloudFront 备用线 2（v1.1.0 实测 1733ms）', tvg_id='CineWestern.es@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-midnightpulp', name='Midnight Pulp 午夜剧场 (1080p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='https://linear-897.frequency.stream/dist/cineverse/897/hls/master/playlist.m3u8',
            source_type='hls', notes='Cineverse 经典类型片与科幻动作 1080P 轮播（v1.1.0 实测 546ms）', tvg_id='MidnightPulp.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-axn-movies', name='AXN Movies (720p)', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='http://50.7.120.34:8080/AXN_BLACK/index.m3u8',
            source_type='hls', logo='https://i.imgur.com/tJQckal.png', notes='AXN 动作电影剧场（v1.1.0 实测 938ms）', tvg_id='AXNMovies.pt@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-axn-crime', name='AXN Crime', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='http://88.212.7.14/live/viasat_film/index.m3u8',
            source_type='hls', notes='AXN 悬疑罪案影剧轮播（v1.1.0 实测 718ms）', tvg_id='AXNCrime.us@SD',
        ),
        LiveChannel(
            key='reg-mov-s12-axn-cee-1', name='AXN CEE', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='http://88.212.15.50/live/axn_hun/index.m3u8',
            source_type='hls', notes='AXN 欧洲剧场主线（v1.1.0 实测 811ms）', tvg_id='AXNCEE.es@Hungary',
        ),
        LiveChannel(
            key='reg-mov-s12-axn-cee-2', name='AXN CEE 线路2', provider='24h电影轮播', country='国际',
            language='英语', category='影视剧场', url='http://88.212.15.50/live/test_axn/playlist.m3u8',
            source_type='hls', notes='AXN 欧洲剧场备用线 2（v1.1.0 实测 812ms）', tvg_id='AXNCEE.es@CzechRepublic',
        ),
        LiveChannel(
            key='reg-mov-s12-viki', name='Rakuten Viki 亚洲剧场 (720p)', provider='24h电影轮播', country='国际',
            language='多语言', category='影视剧场', url='https://fd18f1cadd404894a31a3362c5f319bd.mediatailor.us-east-1.amazonaws.com/v1/master/04fd913bb278d8775298c26fdca9d9841f37601f/RakutenTV-eu_RakutenViki-1/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/pbyd1g2.png', notes='Rakuten Viki 24h 剧集轮播台（v1.1.0 实测 1297ms）', tvg_id='RakutenViki.us@Poland',
        ),
    ),
    "music": (
        LiveChannel(
            key='reg-mus-deluxe-1', name='Deluxe Music (720p)', provider='全球音乐', country='德国',
            language='德语 / 英语', category='音乐生活', url='https://sdn-global-live-streaming-packager-cache.3qsdn.com/13456/13456_264_live.m3u8',
            source_type='hls', notes='Deluxe Music 官方音乐流（v1.0 实测 2250ms）',
        ),
        LiveChannel(
            key='reg-mus-deluxe-2', name='Deluxe Music 线路2', provider='全球音乐', country='德国',
            language='德语 / 英语', category='音乐生活', url='https://sdn-global-live-streaming-packager-cache.3qsdn.com/64733/64733_264_live.m3u8',
            source_type='hls', notes='Deluxe Music Dance 1080P 备用流（v1.0 实测 2125ms）',
        ),
        LiveChannel(
            key='reg-mus-deluxe-rap', name='Deluxe Music Rap (1080p)', provider='全球音乐', country='德国',
            language='英语 / 德语', category='音乐生活', url='https://sdn-global-live-streaming-packager-cache.3qsdn.com/65183/65183_264_live.m3u8',
            source_type='hls', notes='Deluxe Music Rap 1080P 官方流（v1.0 实测 2063ms）',
        ),
        LiveChannel(
            key='reg-mus-360tunebox', name='360TuneBox (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://dash3.antik.sk/live/test_360_tunebox_medium_atk/playlist.m3u8',
            source_type='hls', notes='360TuneBox 独立与流行音乐台（v1.0 实测 952ms）',
        ),
        LiveChannel(
            key='reg-mus-axs', name='AXS TV Music', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://tvsen3.aynaott.com/P2fJzfsg/index.m3u8',
            source_type='hls', notes='AXS TV 现场音乐与演出频道（v1.0 实测 858ms）',
        ),
        LiveChannel(
            key='reg-mus-bridge-1', name='BRIDGE Music', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='http://178.134.1.158:8081/BRIDGE/index.m3u8',
            source_type='hls', notes='BRIDGE 流行音乐频道（v1.0 实测 1172ms）',
        ),
        LiveChannel(
            key='reg-mus-bridge-2', name='BRIDGE Music 线路2', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='http://178.134.1.158:8081/BRIDGEROCK/index.m3u8',
            source_type='hls', notes='BRIDGE Rock 摇滚备用线路（v1.0 实测 1171ms）',
        ),
        LiveChannel(
            key='reg-mus-9xm', name='9XM Music (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://wiselp.wiseplayout.com/9XM/master.m3u8',
            source_type='hls', notes='9XM 1080P 音乐频道（v1.0 实测 890ms）',
        ),
        LiveChannel(
            key='reg-mus-s12-qello', name='Qello Concerts by Stingray (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://lotus.stingray.com/manifest/qello-qello001-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/IRyFTWq.png', notes='Qello 24h 世界巡回演唱会与音乐节现场 1080P（v1.1.0 实测 1078ms）', tvg_id='QelloConcertsbyStingray.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-classica', name='Stingray Classica 古典现场 (1080p)', provider='全球音乐', country='国际',
            language='无词 / 英语', category='音乐生活', url='https://lotus.stingray.com/manifest/classica-cla008-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/nh1k5RC.png', notes='Stingray Classica 交响乐、歌剧与芭蕾现场 1080P（v1.1.0 实测 983ms）', tvg_id='StingrayClassica.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-djazz', name='Stingray DJAZZ 爵士现场 (1080p)', provider='全球音乐', country='国际',
            language='无词 / 英语', category='音乐生活', url='https://lotus.stingray.com/manifest/djazz-djaads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', notes='Stingray DJAZZ 国际爵士音乐节现场 1080P（v1.1.0 实测 843ms）', tvg_id='StingrayDJAZZ.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-smoothjazz', name='Stingray Smooth Jazz (1080p)', provider='全球音乐', country='国际',
            language='纯音乐', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-140ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/h1DsOzH.png', notes='Stingray 舒缓爵士高码率频道 1080P（v1.1.0 实测 983ms）', tvg_id='StingraySmoothJazz.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-classicrock', name='Stingray Classic Rock (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-101ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/FBgu8yB.png', notes='Stingray 经典摇滚现场频道 1080P（v1.1.0 实测 844ms）', tvg_id='StingrayClassicRock.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-rockalt', name='Stingray Rock Alternative (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-102ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/mt8ulVX.png', notes='Stingray 独立另类摇滚频道 1080P（v1.1.0 实测 937ms）', tvg_id='StingrayRockAlternative.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-hitlist', name='Stingray Hit List (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-107ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/lgpIwId.png', notes='Stingray 全球流行热榜频道 1080P（v1.1.0 实测 889ms）', tvg_id='StingrayHitList.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-kpop', name="Stingray Today's K-Pop (1080p)", provider='全球音乐', country='国际',
            language='韩语 / 英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-317ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/mMbntB5.png', notes='Stingray K-Pop 现场舞台与 MV 1080P（v1.1.0 实测 968ms）', tvg_id='StingrayTodaysKPop.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-70s', name="Stingray Flashback 70's (1080p)", provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-115ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/jf5C9QF.png', notes='Stingray 70 年代黄金金曲 1080P（v1.1.0 实测 875ms）', tvg_id='StingrayFlashback70s.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-80s', name='Stingray Remember the 80s', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://d39g1vxj2ef6in.cloudfront.net/v1/manifest/3fec3e5cac39a52b2132f9c66c83dae043dc17d4/prod-rakuten-stitched/68cc5f97-cf6c-4ff7-9125-f56f272dbcb6/1.m3u8',
            source_type='hls', logo='https://i.imgur.com/duwc8E8.png', notes='Stingray 80 年代怀旧金曲 CloudFront 流（v1.1.0 实测 906ms）', tvg_id='StingrayRememberthe80s.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-90s', name="Stingray Nothin' But 90s (1080p)", provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-142ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/Tq3I0po.png', notes='Stingray 90 年代经典金曲 1080P（v1.1.0 实测 1000ms）', tvg_id='StingrayNothinBut90s.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-easylisten', name='Stingray Easy Listening (1080p)', provider='全球音乐', country='国际',
            language='纯音乐 / 英语', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-137ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', notes='Stingray 轻音乐纯享 1080P（v1.1.0 实测 750ms）', tvg_id='StingrayEasyListening.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-thespa', name='Stingray The Spa (1080p)', provider='全球音乐', country='国际',
            language='纯音乐', category='音乐生活', url='https://lotus.stingray.com/manifest/ose-122ads-montreal/samsungtvplus/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/ywAN923.png', notes='Stingray 环境冥想纯音乐 1080P（v1.1.0 实测 921ms）', tvg_id='StingrayTheSpa.ca@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-zenlife', name='ZenLIFE by Stingray (1080p)', provider='全球音乐', country='国际',
            language='纯音乐', category='音乐生活', url='https://lotus.stingray.com/manifest/zenlife-zen001-montreal/samsungtvplus/master.m3u8',
            source_type='hls', notes='ZenLIFE 自然风光与治愈白噪音 1080P（v1.1.0 实测 843ms）', tvg_id='ZenLIFEbyStingray.ca@HD',
        ),
        LiveChannel(
            key='reg-mus-s12-holidayscapes', name='Stingray Naturescapes (1080p)', provider='全球音乐', country='国际',
            language='纯音乐', category='音乐生活', url='https://d10cyxntpn0bwm.cloudfront.net/master.m3u8',
            source_type='hls', notes='Stingray 1080P 风景氛围音乐台 CloudFront 流（v1.1.0 实测 514ms）', tvg_id='StingrayHolidayscapes.ca@HD',
        ),
        LiveChannel(
            key='reg-mus-s12-cmc', name='California Music Channel (1080p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://cmc-cmctv-cineverse.amagi.tv/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/FyNot5W.png', notes='加州音乐电视台 CMC 1080P Amagi 流（v1.1.0 实测 1516ms）', tvg_id='CaliforniaMusicChannel.us@SD',
        ),
        LiveChannel(
            key='reg-mus-s12-clubbing', name='Clubbing TV UK (720p)', provider='全球音乐', country='国际',
            language='英语', category='音乐生活', url='https://a-cdn.klowdtv.com/live3/clubbingtv_720p/playlist.m3u8',
            source_type='hls', logo='https://i.imgur.com/MyiA92q.png', notes='Clubbing TV 电子音乐节现场（v1.1.0 实测 1187ms）', tvg_id='ClubbingTV.us@UK',
        ),
        LiveChannel(
            key='reg-mus-s12-classicarts', name='Classic Arts Showcase (720p)', provider='全球音乐', country='国际',
            language='无词 / 英语', category='音乐生活', url='https://classicarts.akamaized.net/hls/live/1024257/CAS/master.m3u8',
            source_type='hls', logo='https://i.imgur.com/M6FFkc3.png', notes='古典音乐、歌剧与舞台艺术 24h 公益台 Akamai 流（v1.1.0 实测）', tvg_id='ClassicArtsShowcase.us@SD',
        ),
    ),
}

FEATURED_LIVE_CHANNELS: tuple[LiveChannel, ...] = (
    # ---- 台湾 ----
    LiveChannel(
        key="feat-tw-ftv-news", name="民视新闻台", provider="精选直连", country="台湾",
        language="中文", category="新闻", url="http://38.64.72.148/hls/modn/list/4012/chunklist0.m3u8",
        source_type="hls", notes="台湾24小时实时新闻直播",
    ),
    LiveChannel(
        key="feat-tw-ttv", name="台视综合", provider="精选直连", country="台湾",
        language="中文", category="综合", url="http://38.64.72.148/hls/modn/list/4013/chunklist0.m3u8",
        source_type="hls", notes="台湾电视公司综合频道",
    ),
    LiveChannel(
        key="feat-tw-tvbs-asia", name="TVBS-Asia 1080P", provider="精选直连", country="台湾",
        language="中文", category="综合", url="http://38.64.72.148/hls/modn/list/4005/playlist.m3u8",
        source_type="hls", notes="TVBS 亚洲高清频道",
    ),
    LiveChannel(
        key="feat-tw-tvbs-asia-2", name="TVBS-Asia 线路2", provider="精选直连", country="台湾",
        language="中文", category="综合", url="http://38.64.72.148/hls/modn/list/4005/chunklist1.m3u8",
        source_type="hls", notes="TVBS 亚洲高清备用线路",
    ),
    LiveChannel(
        key="feat-tw-ebc-super", name="东森超视", provider="精选直连", country="台湾",
        language="中文", category="综合", url="http://38.64.72.148:80/hls/modn/list/2013/chunklist1.m3u8",
        source_type="hls", notes="东森超级电视台",
    ),
    LiveChannel(
        key="feat-tw-ebc-us", name="东森美洲", provider="精选直连", country="台湾",
        language="中文", category="综合", url="http://38.64.72.148:80/hls/modn/list/2015/chunklist0.m3u8",
        source_type="hls", notes="东森美洲台",
    ),
    LiveChannel(
        key="feat-tw-bltv", name="人间卫视 Beautiful Life", provider="精选直连", country="台湾",
        language="中文", category="文化", url="https://5ddce30eb4b55.streamlock.net/bltvhd/bltv1/playlist.m3u8",
        source_type="hls", notes="台湾官方高清公开流",
    ),
    LiveChannel(
        key="feat-tw-cgntv", name="CGNTV 中文台 1080P", provider="精选直连", country="台湾",
        language="中文", category="文化", url="https://d3e05csss9c272.cloudfront.net/out/v1/f0bf71c57581470fb9379f603e8f5d83/CGNWebLiveCN.m3u8",
        source_type="hls", notes="CloudFront 高清公开流",
    ),
    # ---- 香港 · 澳门 ----
    LiveChannel(
        key="feat-hk-jade-1", name="翡翠台 线路1", provider="精选直连", country="香港",
        language="粤语", category="综合", url="http://r.jdshipin.com/qClQf",
        source_type="stream", notes="香港翡翠台高清线路 1（v0.81 滑窗实测推进）",
    ),
    LiveChannel(
        key="feat-hk-jade-3", name="翡翠台 线路3", provider="精选直连", country="香港",
        language="粤语", category="综合", url="http://r.jdshipin.com/62WM7",
        source_type="stream", notes="香港翡翠台高清备用线路 3（v0.81 滑窗实测推进）",
    ),
    LiveChannel(
        key="feat-hk-rthk31", name="港台电视 31 (RTHK 1080P)", provider="精选直连", country="香港",
        language="粤语", category="综合", url="https://rthktv31-live.akamaized.net/hls/live/2036818/RTHKTV31/master.m3u8",
        source_type="hls", notes="香港电台官方 1080P 公共广播流（滑窗推进较慢，作备用线）",
    ),
    LiveChannel(
        key="feat-hk-phoenix-info", name="凤凰资讯", provider="精选直连", country="香港",
        language="中文", category="新闻", url="http://r.jdshipin.com/0Rp07",
        source_type="stream", notes="凤凰卫视资讯台（v0.81 滑窗实测推进）",
    ),
    LiveChannel(
        key="feat-hk-rightnow", name="Right Now TV 720P", provider="精选直连", country="香港",
        language="英语", category="综合", url="https://a-cdn.klowdtv.com/live2/rightnowtv_720p/playlist.m3u8",
        source_type="hls", notes="香港英文公开频道",
    ),
    # ---- 新加坡 · 亚洲与国际精选 ----
    LiveChannel(
        key="feat-sg-ch8", name="新传媒 8频道", provider="精选直连", country="新加坡",
        language="中文", category="综合", url="https://cdn.qd.je/163189/ch8",
        source_type="hls", notes="新加坡华语综合频道（v0.81 滑窗实测推进）",
    ),
    LiveChannel(
        key="feat-sg-cna", name="CNA 亚洲新闻台", provider="精选直连", country="新加坡",
        language="英语", category="新闻", url="https://d2e1asnsl7br7b.cloudfront.net/7782e205e72f43aeb4a48ec97f66ebbe/index.m3u8",
        source_type="hls", notes="Channel NewsAsia 官方 CloudFront 公开流（v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-sg-cna-2", name="CNA 亚洲新闻台 线路2", provider="精选直连", country="新加坡",
        language="英语", category="新闻", url="https://d2e1asnsl7br7b.cloudfront.net/7782e205e72f43aeb4a48ec97f66ebbe/index_5.m3u8",
        source_type="hls", notes="CNA CloudFront 1080P 高码率线路（v0.82 滑窗实测 218ms）",
    ),
    LiveChannel(
        key="feat-sg-cna-3", name="CNA 亚洲新闻台 线路3", provider="精选直连", country="新加坡",
        language="英语", category="新闻", url="https://amg01082-cna-amg01082c1-rlaxx-us-11304.playouts.now.amagi.tv/playlist.m3u8",
        source_type="hls", notes="CNA 国际公开备用线路（Amagi，v0.81 滑窗实测）",
    ),
    # ---- 日本（v0.81/v0.82 滑窗实测严选） ----
    LiveChannel(
        key="feat-jp-nhkworld", name="NHK WORLD-JAPAN", provider="精选直连", country="日本",
        language="英语 / 多语言", category="新闻 · 纪录片", url="https://media-osa.hls.nhkworld.jp/hls/w/live/master.m3u8",
        source_type="hls", notes="NHK 国际频道官方 HLS（v0.81 滑窗实测 235ms）",
    ),
    LiveChannel(
        key="feat-jp-news24", name="日テレNEWS24", provider="精选直连", country="日本",
        language="日语", category="新闻", url="https://cdn-apne1.tsv2.amagi.tv/linear/amg01287-rakutentvjapan-news1hlscmaf-rakutenjp/playlist.m3u8",
        source_type="hls", notes="日本电视台新闻频道公开流（v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-jp-qvc", name="QVC 日本 1080P", provider="精选直连", country="日本",
        language="日语", category="生活 · 购物", url="https://d1flvb4iqlercm.cloudfront.net/live/live_1080p_2nd.m3u8",
        source_type="hls", notes="QVC 日本官方 1080P CloudFront 流（v0.82 滑窗实测 359ms）",
    ),
    LiveChannel(
        key="feat-jp-fnn", name="FNN  Prime Online", provider="精选直连", country="日本",
        language="日语", category="新闻", url="https://cdn-uw2-prod.tsv2.amagi.tv/linear/amg01287-rakutentvjapan-news4-cmaf-rakutenjp/playlist.m3u8",
        source_type="hls", notes="富士新闻网公开流（v0.81 滑窗实测 283ms）",
    ),
    LiveChannel(
        key="feat-jp-mbs", name="MBS 新闻", provider="精选直连", country="日本",
        language="日语", category="新闻", url="https://cdn-uw2-prod.tsv2.amagi.tv/linear/amg01287-rakutentvjapan-news5-cmaf-rakutenjp/playlist.m3u8",
        source_type="hls", notes="每日放送新闻公开流（v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-jp-weather", name="Weathernews 气象", provider="精选直连", country="日本",
        language="日语", category="生活 · 气象", url="https://rch01e-alive-hls.akamaized.net/38fb45b25cdb05a1/out/v1/4e907bfabc684a1dae10df8431a84d21/index.m3u8",
        source_type="hls", notes="Weathernews 官方气象直播（v0.81 滑窗实测 233ms）",
    ),
    LiveChannel(
        key="feat-jp-cgntv", name="CGNTV 日本台 1080P", provider="精选直连", country="日本",
        language="日语", category="文化", url="https://d2p4mrcwl6ly4.cloudfront.net/out/v1/8d50f69fdbbf411a8d302743e4263716/CGNWebLiveJP.m3u8",
        source_type="hls", notes="CloudFront 高清公开流（v0.81 滑窗实测）",
    ),
    # ---- 韩国（v0.81/v0.82 滑窗实测严选） ----
    LiveChannel(
        key="feat-kr-arirang", name="Arirang TV 阿里郎", provider="精选直连", country="韩国",
        language="英语", category="新闻 · 文化", url="https://amdlive-ch01-ctnd-com.akamaized.net/arirang_1ch/smil:arirang_1ch.smil/playlist.m3u8",
        source_type="hls", notes="阿里郎国际频道官方 Akamai 流（v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-kr-arirang-2", name="Arirang TV 线路2", provider="精选直连", country="韩国",
        language="英语", category="新闻 · 文化", url="http://amdlive.ctnd.com.edgesuite.net/arirang_1ch/smil:arirang_1ch.smil/playlist.m3u8",
        source_type="hls", notes="阿里郎备用线路（EdgeSuite，v0.81 滑窗实测 193ms）",
    ),
    LiveChannel(
        key="feat-kr-arirang-3", name="Arirang TV 线路3", provider="精选直连", country="韩国",
        language="英语", category="新闻 · 文化", url="http://amdlive-ch01.ctnd.com.edgesuite.net/arirang_1ch/smil:arirang_1ch.smil/playlist.m3u8",
        source_type="hls", notes="阿里郎备用线路 3（EdgeSuite ch01，v0.82 滑窗实测 156ms）",
    ),
    LiveChannel(
        key="feat-kr-bbs", name="BBS 佛教放送 1080P", provider="精选直连", country="韩国",
        language="韩语", category="文化 · 生活", url="http://bbstv.clouducs.com:1935/bbstv-live/livestream/playlist.m3u8",
        source_type="hls", notes="BBS 韩国公开高清流（v0.81 滑窗实测 206ms）",
    ),
    LiveChannel(
        key="feat-kr-ebs1", name="EBS 1TV", provider="精选直连", country="韩国",
        language="韩语", category="教育 · 少儿", url="https://ebsonair.ebs.co.kr/ebs1familypc/familypc1m/playlist.m3u8",
        source_type="hls", notes="EBS 官方教育频道（400p，非 24 小时；v0.81 滑窗实测）",
    ),
    # ---- 全球新闻与国际（v0.81/v0.82 滑窗实测严选） ----
    LiveChannel(
        key="feat-news-aje", name="Al Jazeera English 1080P", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://live-hls-apps-aje-fa.getaj.net/AJE/index.m3u8",
        source_type="hls", notes="半岛电视台英语频道官方流（v0.81 滑窗实测 545ms）",
        tvg_id="AlJazeera.qa@English",
    ),
    LiveChannel(
        key="feat-news-aja", name="Al Jazeera 阿拉伯语", provider="精选直连", country="国际",
        language="阿拉伯语", category="新闻", url="https://live-hls-web-aja.getaj.net/AJA/index.m3u8",
        source_type="hls", notes="半岛电视台官方备用线路（v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-news-abc-au", name="ABC News 澳大利亚 720P", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://abc-news-dmd-streams-1.akamaized.net/out/v1/701126012d044971b3fa89406a440133/index.m3u8",
        source_type="hls", notes="澳大利亚广播公司新闻官方流（v0.81 滑窗实测 187ms）",
        tvg_id="ABCNews.au@Sydney",
    ),
    LiveChannel(
        key="feat-news-abc-live", name="ABC News Live 1080P", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://abcnews-livestreams.akamaized.net/out/v1/42a9b78d0a1f4b6599bbdfb1ae512bc4/abcn-live-01-cmaf-manifest/abcn-live-01-index.m3u8",
        source_type="hls", notes="ABC News Live 官方 CMAF 流（v0.82 滑窗实测 360ms）",
        tvg_id="ABCNewsLive.us@SD",
    ),
    LiveChannel(
        key="feat-news-nbc", name="NBC News NOW 1080P", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://d1si3n1st4nkgb.cloudfront.net/10502/88896001/hls/master.m3u8?ads.xumo_channelId=88896001",
        source_type="hls", notes="NBC 新闻公开流（v0.81 滑窗实测）",
        tvg_id="NBCNewsNOW.us@SD",
    ),
    LiveChannel(
        key="feat-news-euronews", name="Euronews 欧洲新闻 720P", provider="精选直连", country="国际",
        language="多语言", category="新闻", url="https://cdn-euronews.akamaized.net/live/eds/euronews-pl/26382/index.m3u8",
        source_type="hls", notes="Euronews 官方 Akamai 流（v0.81 滑窗实测）",
        tvg_id="EuronewsEnglish.fr@SD",
    ),
    LiveChannel(
        key="feat-news-euronews-2", name="Euronews 欧洲新闻 线路2", provider="精选直连", country="国际",
        language="多语言", category="新闻", url="https://cdn-euronews.akamaized.net/live/eds/euronews-hu/25075/index.m3u8",
        source_type="hls", notes="Euronews 官方 Akamai 备用线路（v0.82 滑窗实测 436ms）",
        tvg_id="EuronewsEnglish.fr@SD",
    ),
    LiveChannel(
        key="feat-news-fr24", name="France 24 西语 1080P", provider="精选直连", country="国际",
        language="西班牙语", category="新闻", url="https://live.france24.com/hls/live/2037220-b/F24_ES_HI_HLS/master_5000.m3u8",
        source_type="hls", notes="法国 24 台官方公开流（v0.81 滑窗实测）",
        tvg_id="France24.fr@English",
    ),
    LiveChannel(
        key="feat-news-dw", name="DW 德国之声", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://dwamdstream102.akamaized.net/hls/live/2015525/dwstream102/index.m3u8",
        source_type="hls", notes="德国之声英语国际台官方 Akamai 流（v0.82 滑窗实测 531ms）",
    ),
    LiveChannel(
        key="feat-hk-petclub", name="Pet Club TV 1080P", provider="精选直连", country="香港",
        language="英语", category="生活 · 宠物", url="https://petclub-samsungaus.amagi.tv/playlist.m3u8",
        source_type="hls", notes="香港宠物俱乐部公开高清流（v0.81 滑窗实测 556ms）",
    ),
    LiveChannel(
        key="feat-tw-ttv-news", name="台视新闻台", provider="精选直连", country="台湾",
        language="中文", category="新闻", url="http://38.64.72.148/hls/modn/list/4013/playlist.m3u8",
        source_type="hls", notes="台视新闻 1080P 公开流（v1.0 实测 844ms）",
    ),
    LiveChannel(
        key="feat-tw-hakka", name="客家电视台", provider="精选直连", country="台湾",
        language="中文 / 客家话", category="综合 · 文化", url="https://h5cul1yar48um3t.wcetv.com/hls/hakkatv.m3u8",
        source_type="hls", notes="客家电视公开流（v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-tw-goodtv", name="好消息 GOOD TV", provider="精选直连", country="台湾",
        language="中文", category="文化 · 生活", url="https://live.streamingfast.net/osmflivech1.m3u8",
        source_type="hls", notes="好消息电视台公开流（非 24 小时；v0.81 滑窗实测）",
    ),
    LiveChannel(
        key="feat-tw-good2", name="好消息 GOOD 2", provider="精选直连", country="台湾",
        language="中文", category="文化 · 生活", url="https://live.streamingfast.net/osmflivech2.m3u8",
        source_type="hls", notes="好消息二台公开流（v0.81 滑窗实测）",
    ),
    # ---- v0.83 滑窗实测扩充（大陆/台港澳/日韩/新加坡/国际） ----
    LiveChannel(
        key="feat-cn-cctv1", name="CCTV-1 综合", provider="精选直连", country="中国大陆",
        language="中文", category="综合", url="http://38.75.136.137:98/gslb/dsdqbv/cctv1hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视一套高清（v0.83 滑窗实测 531ms）",
    ),
    LiveChannel(
        key="feat-cn-cctv13", name="CCTV-13 新闻", provider="精选直连", country="中国大陆",
        language="中文", category="新闻", url="http://38.75.136.137:98/gslb/dsdqbv/cctv13hd.m3u8?auth=test20251009",
        source_type="hls", notes="央视新闻频道高清（v0.83 滑窗实测 563ms）",
    ),
    LiveChannel(
        key="feat-cn-dragon-4k", name="东方卫视 4K", provider="精选直连", country="中国大陆",
        language="中文", category="卫视", url="http://bp-resource-dfl.bestv.cn/148/3/video.m3u8",
        source_type="hls", notes="上海东方卫视 4K 百视通源（v0.83 滑窗实测 360ms） | 原名: Dragon TV",
    ),
    LiveChannel(
        key="feat-cn-guangdong", name="广东卫视", provider="精选直连", country="中国大陆",
        language="中文", category="卫视", url="https://h5cul1yar48um3t.wcetv.com/hls/gdsatellite.m3u8",
        source_type="hls", notes="广东卫视高清流（v0.83 滑窗实测 547ms） | 原名: Guangdong Satellite TV",
    ),
    LiveChannel(
        key="feat-hk-phoenix-cn", name="凤凰中文", provider="精选直连", country="香港",
        language="中文", category="综合", url="http://php.jdshipin.com/TVOD/iptv.php?id=fhzw",
        source_type="hls", notes="凤凰卫视中文台（v0.83 滑窗实测） | 原名: Phoenix Chinese",
    ),
    LiveChannel(
        key="feat-tw-tvbs-asia-3", name="TVBS-Asia 线路3", provider="精选直连", country="台湾",
        language="中文", category="综合", url="http://38.64.72.148/hls/modn/list/4005/chunklist0.m3u8",
        source_type="hls", notes="TVBS 亚洲高清备用线 3（v0.83 滑窗实测 234ms）",
    ),
    LiveChannel(
        key="feat-tw-ttv-news-2", name="台视新闻台 线路2", provider="精选直连", country="台湾",
        language="中文", category="新闻", url="http://38.64.72.148/hls/modn/list/4013/chunklist1.m3u8",
        source_type="hls", notes="台视新闻备用线路 2（v0.83 滑窗实测 234ms）",
    ),
    LiveChannel(
        key="feat-hk-jade-2", name="翡翠台 线路2", provider="精选直连", country="香港",
        language="粤语", category="综合", url="http://r.jdshipin.com/GeWKr",
        source_type="hls", notes="香港翡翠台高码率备用线 2（v0.83 滑窗实测）",
    ),
    LiveChannel(
        key="feat-hk-jade-na", name="翡翠台北美版", provider="精选直连", country="香港",
        language="粤语", category="综合", url="http://php.jdshipin.com:8880/TVOD/iptv.php?id=j1",
        source_type="hls", notes="TVB 翡翠台北美版（v0.83 滑窗实测 671ms）",
    ),
    LiveChannel(
        key="feat-hk-phoenix-info-2", name="凤凰资讯 线路2", provider="精选直连", country="香港",
        language="中文", category="新闻", url="http://php.jdshipin.com/TVOD/iptv.php?id=fhzx",
        source_type="hls", notes="凤凰卫视资讯台备用线路 2（v0.83 滑窗实测）",
    ),
    LiveChannel(
        key="feat-sg-cna-4", name="CNA 亚洲新闻台 线路4", provider="精选直连", country="新加坡",
        language="英语", category="新闻", url="https://d2e1asnsl7br7b.cloudfront.net/7782e205e72f43aeb4a48ec97f66ebbe/index_4.m3u8",
        source_type="hls", notes="CNA CloudFront 720P 线路（v0.83 滑窗实测 281ms）",
    ),
    LiveChannel(
        key="feat-kr-arirang-4", name="Arirang TV 线路4", provider="精选直连", country="韩国",
        language="英语", category="新闻 · 文化", url="https://amdlive-ch01-ctnd-com.akamaized.net/arirang_1ch/smil:arirang_1ch.smil/chunklist_b3256000_sleng.m3u8",
        source_type="hls", notes="阿里郎 Akamai 高码率直链（v0.83 滑窗实测 390ms）",
    ),
    LiveChannel(
        key="feat-kr-arirang-5", name="Arirang TV 线路5", provider="精选直连", country="韩国",
        language="英语", category="新闻 · 文化", url="https://amdlive-ch01-ctnd-com.akamaized.net/arirang_1ch/smil:arirang_1ch.smil/chunklist_b2256000_sleng.m3u8",
        source_type="hls", notes="阿里郎 Akamai 中码率直链（v0.83 滑窗实测 328ms）",
    ),
    LiveChannel(
        key="feat-news-abc-live-6", name="ABC News Live 6 1080P", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://abcnews-livestreams.akamaized.net/out/v1/9a9ee355c85a41139f57059aa69e2dbb/abcn-live-06-cmaf-manifest/abcn-live-06-index.m3u8",
        source_type="hls", notes="ABC News Live 官方 6 频道 CMAF 流（v0.83 滑窗实测 547ms）",
        tvg_id="ABCNewsLive.us@SD",
    ),
    LiveChannel(
        key="feat-news-abc-live-7", name="ABC News Live 7 1080P", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://abcnews-livestreams.akamaized.net/out/v1/154d2c2958f641ebaff682b130320ea5/abcn-live-07-cmaf-manifest/abcn-live-07-index.m3u8",
        source_type="hls", notes="ABC News Live 官方 7 频道 CMAF 流（v0.83 滑窗实测 343ms）",
        tvg_id="ABCNewsLive.us@SD",
    ),
    LiveChannel(
        key="feat-news-aja-2", name="Al Jazeera 阿拉伯语 线路2", provider="精选直连", country="国际",
        language="阿拉伯语", category="新闻", url="https://live-hls-apps-aja-fa.getaj.net/AJA/01.m3u8",
        source_type="hls", notes="半岛电视台 1080P 官方流（v0.83 滑窗实测 485ms）",
    ),
    LiveChannel(
        key="feat-news-dw-es", name="DW 德国之声 西语 1080P", provider="精选直连", country="国际",
        language="西班牙语", category="新闻", url="https://dwamdstream104.akamaized.net/hls/live/2015530/dwstream104/master.m3u8",
        source_type="hls", notes="德国之声西语 1080P 官方 Akamai 流（v0.83 滑窗实测 483ms）",
    ),
    LiveChannel(
        key="feat-news-dw-ru", name="DW 德国之声 俄语 1080P", provider="精选直连", country="国际",
        language="俄语", category="新闻", url="https://dwamdstream110.akamaized.net/hls/live/2017971/dwstream110/master.m3u8",
        source_type="hls", notes="德国之声俄语 1080P 官方 Akamai 流（v0.83 滑窗实测 514ms）",
    ),
    LiveChannel(
        key="feat-news-dw-ar", name="DW 德国之声 阿语 1080P", provider="精选直连", country="国际",
        language="阿拉伯语", category="新闻", url="https://dwamdstream103.akamaized.net/hls/live/2015526/dwstream103/master.m3u8",
        source_type="hls", notes="德国之声阿语 1080P 官方 Akamai 流（v0.83 滑窗实测 577ms）",
    ),
    LiveChannel(
        key="feat-s12-nhkworld-4", name="NHK WORLD-JAPAN 线路4", provider="精选直连", country="日本",
        language="英语 / 多语言", category="新闻", url="https://cdn.pishow.tv/ott/live/455/master.m3u8",
        source_type="hls", notes="NHK WORLD-JAPAN 1080P 备用线 4（v1.1.0 实测 671ms）",
        tvg_id="NHKWorldJapan.jp@SD",
    ),
    LiveChannel(
        key="feat-s12-dw-en-2", name="DW 德国之声 线路2", provider="精选直连", country="国际",
        language="英语", category="新闻", url="https://amg01644-amg01644c1-amgplt0343.playout.now3.amagi.tv/ts-eu-w1-n2/playlist/amg01644-amg01644c1-amgplt0343/playlist.m3u8",
        source_type="hls", notes="德国之声英语 1080P 官方 Amagi 备用流（v1.1.0 实测 1468ms）",
        tvg_id="DW.de@English",
    ),
)

RADIO_COMPANION_CHANNELS: tuple[LiveChannel, ...] = (
    LiveChannel(
        key="radio-nhk-world-en", name="NHK World Radio Japan (英语)", provider="全球电台 · 24h陪伴", country="日本",
        language="英语", category="电台 · 新闻", url="https://media-tyo.hls.nhkworld.jp/hls/w/live/master.m3u8",
        source_type="hls", notes="NHK World 24小时国际广播流，支持纯音频省流陪伴。",
    ),
    LiveChannel(
        key="radio-bbc-ws", name="BBC World Service", provider="全球电台 · 24h陪伴", country="英国",
        language="英语", category="电台 · 新闻", url="https://lsn.lv/bbcradio.m3u8?station=bbc_world_service&bitrate=96000",
        source_type="hls", notes="BBC 全球新闻广播公开音频流（24h）。",
    ),
    LiveChannel(
        key="radio-bbc-ws-2", name="BBC World Service 线路2", provider="全球电台 · 24h陪伴", country="英国",
        language="英语", category="电台 · 新闻", url="http://as-hls-ww-live.akamaized.net/pool_87948813/live/ww/bbc_world_service/bbc_world_service.isml/bbc_world_service-audio%3d96000.norewind.m3u8",
        source_type="hls", notes="BBC World Service Akamai 官方备用音频流（24h）。",
    ),
    LiveChannel(
        key="radio-rthk-1", name="香港电台第一台 RTHK Radio 1", provider="全球电台 · 24h陪伴", country="香港",
        language="粤语", category="电台 · 综合", url="https://rthkaudio1-lh.akamaihd.net/i/radio1_1@355864/master.m3u8",
        source_type="hls", notes="香港电台第一台（新闻、时事及公共广播）。",
    ),
    LiveChannel(
        key="radio-rthk-2", name="香港电台第二台 RTHK Radio 2", provider="全球电台 · 24h陪伴", country="香港",
        language="粤语", category="电台 · 音乐", url="https://rthkaudio2-lh.akamaihd.net/i/radio2_1@355865/master.m3u8",
        source_type="hls", notes="香港电台第二台（流行音乐与青年陪伴）。",
    ),
    LiveChannel(
        key="radio-rthk-3", name="香港电台第三台 RTHK Radio 3", provider="全球电台 · 24h陪伴", country="香港",
        language="英语", category="电台 · 新闻", url="https://rthkaudio3-lh.akamaihd.net/i/radio3_1@355866/master.m3u8",
        source_type="hls", notes="香港电台第三台（英语新闻与综合公共广播）。",
    ),
    LiveChannel(
        key="radio-rthk-4", name="香港电台第四台 RTHK Radio 4 (古典)", provider="全球电台 · 24h陪伴", country="香港",
        language="粤语 / 英语", category="电台 · 古典", url="https://rthkaudio4-lh.akamaihd.net/i/radio4_1@355867/master.m3u8",
        source_type="hls", notes="香港电台第四台 24h 古典与美乐广播。",
    ),
    LiveChannel(
        key="radio-rthk-5", name="香港电台第五台 RTHK Radio 5", provider="全球电台 · 24h陪伴", country="香港",
        language="粤语", category="电台 · 文化", url="https://rthkaudio5-lh.akamaihd.net/i/radio5_1@355868/master.m3u8",
        source_type="hls", notes="香港电台第五台（文化、戏曲与长者公共广播）。",
    ),
    LiveChannel(
        key="radio-swiss-classic", name="Radio Swiss Classic (古典音乐)", provider="全球电台 · 24h陪伴", country="国际",
        language="无词 / 英语", category="电台 · 古典", url="https://stream.srg-ssr.ch/m/rsc_de/mp3_128",
        source_type="stream", notes="瑞士公共广播 24h 纯古典音乐陪伴电台。",
    ),
    LiveChannel(
        key="radio-swiss-classic-2", name="Radio Swiss Classic 线路2", provider="全球电台 · 24h陪伴", country="国际",
        language="无词 / 法语", category="电台 · 古典", url="https://stream.srg-ssr.ch/m/rsc_fr/mp3_128",
        source_type="stream", notes="瑞士公共广播法语区古典音乐备用流。",
    ),
    LiveChannel(
        key="radio-swiss-jazz", name="Radio Swiss Jazz (爵士乐)", provider="全球电台 · 24h陪伴", country="国际",
        language="无词 / 英语", category="电台 · 爵士", url="https://stream.srg-ssr.ch/m/rsj/mp3_128",
        source_type="stream", notes="瑞士公共广播 24h 爵士与灵魂乐电台。",
    ),
    LiveChannel(
        key="radio-swiss-pop", name="Radio Swiss Pop (流行纯享)", provider="全球电台 · 24h陪伴", country="国际",
        language="英语", category="电台 · 音乐", url="https://stream.srg-ssr.ch/m/rsp/mp3_128",
        source_type="stream", notes="瑞士公共广播 24h 无广告流行音乐电台。",
    ),
    LiveChannel(
        key="radio-somafm-groovesalad", name="SomaFM Groove Salad (24h Lo-Fi / Chill)", provider="全球电台 · 24h陪伴", country="美国",
        language="纯音乐", category="电台 · Lo-Fi", url="https://ice2.somafm.com/groovesalad-128-mp3",
        source_type="stream", notes="经典 24h 环境电子与学习专注 Lo-Fi 电台。",
    ),
    LiveChannel(
        key="radio-somafm-groovesalad-2", name="SomaFM Groove Salad 线路2", provider="全球电台 · 24h陪伴", country="美国",
        language="纯音乐", category="电台 · Lo-Fi", url="https://ice4.somafm.com/groovesalad-128-mp3",
        source_type="stream", notes="SomaFM Groove Salad 备用音频线路。",
    ),
    LiveChannel(
        key="radio-somafm-dronezone", name="SomaFM Drone Zone (24h 氛围白噪音)", provider="全球电台 · 24h陪伴", country="美国",
        language="纯音乐", category="电台 · Lo-Fi", url="https://ice2.somafm.com/dronezone-128-mp3",
        source_type="stream", notes="深空氛围音乐，适合深夜阅读与冥想。",
    ),
    LiveChannel(
        key="radio-somafm-dronezone-2", name="SomaFM Drone Zone 线路2", provider="全球电台 · 24h陪伴", country="美国",
        language="纯音乐", category="电台 · Lo-Fi", url="https://ice4.somafm.com/dronezone-128-mp3",
        source_type="stream", notes="SomaFM Drone Zone 备用音频线路。",
    ),
    LiveChannel(
        key="radio-somafm-spacestation", name="SomaFM Space Station (24h 太空电子)", provider="全球电台 · 24h陪伴", country="美国",
        language="纯音乐", category="电台 · Lo-Fi", url="https://ice2.somafm.com/spacestation-128-mp3",
        source_type="stream", notes="24h 中速环境电子与夜航专注电台。",
    ),
    LiveChannel(
        key="radio-somafm-lush", name="SomaFM Lush (24h 舒缓人声)", provider="全球电台 · 24h陪伴", country="美国",
        language="英语", category="电台 · Lo-Fi", url="https://ice2.somafm.com/lush-128-mp3",
        source_type="stream", notes="24h 舒缓电子与女声陪伴电台。",
    ),
    LiveChannel(
        key="radio-somafm-defcon", name="SomaFM DEF CON Radio (24h 电子极客)", provider="全球电台 · 24h陪伴", country="美国",
        language="纯音乐", category="电台 · Lo-Fi", url="https://ice2.somafm.com/defcon-128-mp3",
        source_type="stream", notes="24h 编程专注电子音乐电台。",
    ),
    LiveChannel(
        key="radio-s12-rp-main-flac", name="Radio Paradise Main Mix (FLAC 无损)", provider="全球电台 · 24h陪伴", country="美国",
        language="英语 / 纯音乐", category="广播电台", url="https://stream.radioparadise.com/flacm",
        source_type="stream", notes="Radio Paradise 主频道 16-bit/44.1kHz Ogg/FLAC 无损音频流（v1.1.0 实测 656ms）。",
    ),
    LiveChannel(
        key="radio-s12-rp-mellow-flac", name="Radio Paradise Mellow Mix (FLAC 无损)", provider="全球电台 · 24h陪伴", country="美国",
        language="英语 / 纯音乐", category="广播电台", url="https://stream.radioparadise.com/mellow-flacm",
        source_type="stream", notes="Radio Paradise 舒缓混音 Ogg/FLAC 无损音频流（v1.1.0 实测 639ms）。",
    ),
    LiveChannel(
        key="radio-s12-rp-rock-flac", name="Radio Paradise Rock Mix (FLAC 无损)", provider="全球电台 · 24h陪伴", country="美国",
        language="英语", category="广播电台", url="https://stream.radioparadise.com/rock-flacm",
        source_type="stream", notes="Radio Paradise 摇滚混音 Ogg/FLAC 无损音频流（v1.1.0 实测 625ms）。",
    ),
    LiveChannel(
        key="radio-s12-rp-global-flac", name="Radio Paradise Global Mix (FLAC 无损)", provider="全球电台 · 24h陪伴", country="美国",
        language="多语言 / 纯音乐", category="广播电台", url="https://stream.radioparadise.com/global-flacm",
        source_type="stream", notes="Radio Paradise 世界音乐 Ogg/FLAC 无损音频流（v1.1.0 实测 625ms）。",
    ),
)

GLOBAL_PUBLIC_SOURCES = (
    LiveSource(
        "featured", "推荐频道", "推荐",
        "台港澳、日韩、新加坡及全球新闻频道。",
        "https://iptv-org.github.io/iptv/countries/tw.m3u",
        "https://github.com/iptv-org/iptv", "台湾",
    ),
    LiveSource(
        "tw", "台湾", "港台",
        "聚合台湾公开直连流（民视新闻、台视、TVBS-Asia、东森、人间卫视、大爱等）。",
        "https://iptv-org.github.io/iptv/countries/tw.m3u",
        "https://github.com/iptv-org/iptv", "台湾",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/tw.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_taiwan.m3u8",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/tw.m3u",
        ),
    ),
    LiveSource(
        "hk", "香港", "港台",
        "聚合香港及粤语公开频道（翡翠台、明珠台、港台电视 RTHK 31/32、凤凰系列、ViuTV 等）。",
        "https://iptv-org.github.io/iptv/countries/hk.m3u",
        "https://github.com/Free-TV/IPTV", "香港",
        playlist_urls=(
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_hong_kong.m3u8",
            "https://iptv-org.github.io/iptv/countries/hk.m3u",
            "https://iptv-org.github.io/iptv/languages/yue.m3u",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/hk.m3u",
        ),
    ),
    LiveSource(
        "mo", "澳门", "港台",
        "聚合澳门公开电视频道（澳广视 TDM、澳视澳门、澳门资讯、澳门卫视等）。",
        "https://iptv-org.github.io/iptv/countries/mo.m3u",
        "https://github.com/iptv-org/iptv", "澳门",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/mo.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_macau.m3u8",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/mo.m3u",
        ),
    ),
    LiveSource(
        "cn", "中国大陆 · 卫视", "华语",
        "聚合央视、各省高清/4K 卫视与自动更新国内公开频道。",
        "https://iptv-org.github.io/iptv/countries/cn.m3u",
        "https://github.com/hujingguang/ChinaIPTV", "中国大陆",
        playlist_urls=(
            "https://raw.githubusercontent.com/hujingguang/ChinaIPTV/main/cnTV_AutoUpdate.m3u8",
            "https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u",
            "https://live.zbds.top/tv/iptv4.m3u",
            "https://iptv-org.github.io/iptv/countries/cn.m3u",
        ),
    ),
    LiveSource(
        "zho", "全球华语", "华语",
        "全球华语公开频道合集（覆盖海峡两岸、港澳、新马及海外华语台）。",
        "https://iptv-org.github.io/iptv/languages/zho.m3u",
        "https://github.com/iptv-org/iptv", "华语",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/languages/zho.m3u",
            "https://raw.githubusercontent.com/cs3306/IPTV-Sources/main/data/output/iptv_collection.m3u",
        ),
    ),
    LiveSource(
        "jp", "日本公开频道", "亚洲",
        "聚合日本公开 M3U 与 Free-TV 日本频道（NHK、日テレNEWS、GSTV、CGNTV 日本等）。",
        "https://iptv-org.github.io/iptv/countries/jp.m3u",
        "https://github.com/iptv-org/iptv", "日本",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/jp.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_japan.m3u8",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/jp.m3u",
        ),
    ),
    LiveSource(
        "kr", "韩国公开频道", "亚洲",
        "聚合韩国公开电视频道（EBS 1/2、KBS World、MBC、KBC、UBC 等）。",
        "https://iptv-org.github.io/iptv/countries/kr.m3u",
        "https://github.com/Free-TV/IPTV", "韩国",
        playlist_urls=(
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_korea.m3u8",
            "https://iptv-org.github.io/iptv/countries/kr.m3u",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/kr.m3u",
        ),
    ),
    LiveSource(
        "sg", "新加坡 · 马来西亚", "亚洲",
        "聚合新加坡新传媒 5/8/U 频道、CNA 与马来西亚公开台。",
        "https://iptv-org.github.io/iptv/countries/sg.m3u",
        "https://github.com/iptv-org/iptv", "新加坡",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/sg.m3u",
            "https://iptv-org.github.io/iptv/countries/my.m3u",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/sg.m3u",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/my.m3u",
        ),
    ),
    LiveSource(
        "sea", "泰国 · 越南", "亚洲",
        "聚合东南亚公开电视频道目录。",
        "https://iptv-org.github.io/iptv/countries/th.m3u",
        "https://github.com/iptv-org/iptv", "东南亚",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/th.m3u",
            "https://iptv-org.github.io/iptv/countries/vn.m3u",
        ),
    ),
    LiveSource(
        "us", "美国公开频道", "欧美",
        "聚合美国公开新闻、财经与公共频道（Bloomberg、NBC News、ABC News 等）。",
        "https://iptv-org.github.io/iptv/countries/us.m3u",
        "https://github.com/Free-TV/IPTV", "美国",
        playlist_urls=(
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_usa.m3u8",
            "https://iptv-org.github.io/iptv/countries/us.m3u",
        ),
    ),
    LiveSource(
        "gb", "英国公开频道", "欧美",
        "聚合英国免费公共电视频道（BBC News、Sky News、GB News 等）。",
        "https://iptv-org.github.io/iptv/countries/uk.m3u",
        "https://github.com/Free-TV/IPTV", "英国",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/uk.m3u",
            "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/uk.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_uk.m3u8",
        ),
    ),
    LiveSource(
        "eu", "欧洲（法 · 德）", "欧美",
        "聚合法国与德国免费公共电视（France 24、DW、ARD、3sat、KiKA 等）。",
        "https://iptv-org.github.io/iptv/countries/fr.m3u",
        "https://github.com/iptv-org/iptv", "欧洲",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/fr.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_france.m3u8",
            "https://iptv-org.github.io/iptv/countries/de.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_germany.m3u8",
        ),
    ),
    LiveSource(
        "ca_au", "加拿大 · 澳洲", "欧美",
        "聚合加拿大与澳大利亚公开电视频道。",
        "https://iptv-org.github.io/iptv/countries/ca.m3u",
        "https://github.com/iptv-org/iptv", "加澳",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/countries/ca.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_canada.m3u8",
            "https://iptv-org.github.io/iptv/countries/au.m3u",
            "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_australia.m3u8",
        ),
    ),
    LiveSource(
        "news", "全球新闻", "分类",
        "按新闻分类的全球公开频道目录。",
        "https://iptv-org.github.io/iptv/categories/news.m3u",
        "https://github.com/iptv-org/iptv",
        playlist_urls=("https://iptv-org.github.io/iptv/categories/news.m3u",),
    ),
    LiveSource(
        "sports", "全球体育", "分类",
        "按体育分类的全球公开频道目录。",
        "https://iptv-org.github.io/iptv/categories/sports.m3u",
        "https://github.com/iptv-org/iptv",
        playlist_urls=("https://iptv-org.github.io/iptv/categories/sports.m3u",),
    ),
    LiveSource(
        "documentary", "全球纪录片", "分类",
        "按纪录频道分类的全球公开目录。",
        "https://iptv-org.github.io/iptv/categories/documentary.m3u",
        "https://github.com/iptv-org/iptv",
        playlist_urls=("https://iptv-org.github.io/iptv/categories/documentary.m3u",),
    ),
    LiveSource(
        "music", "全球音乐", "分类",
        "按音乐分类的全球公开频道目录。",
        "https://iptv-org.github.io/iptv/categories/music.m3u",
        "https://github.com/iptv-org/iptv",
        playlist_urls=("https://iptv-org.github.io/iptv/categories/music.m3u",),
    ),
    LiveSource(
        "radio", "全球电台 · 24h陪伴", "音频",
        "精选 NHK World、BBC World Service、香港电台 RTHK、古典、爵士与 24h Lo-Fi 公开音频流，支持纯音频省流后台陪伴。",
        "https://iptv-org.github.io/iptv/categories/music.m3u",
        "https://github.com/iptv-org/iptv", "国际",
    ),
    LiveSource("world-all", "全球公开总表", "全球", "iptv-org 维护的公开频道总目录，加载后可按国家、分类和语言筛选。", "https://iptv-org.github.io/iptv/index.m3u", "https://github.com/iptv-org/iptv"),
    LiveSource(
        "movies", "24h电影轮播", "分类",
        "iptv-org 按电影剧场分类的 24h 经典电影轮播公开频道目录。",
        "https://iptv-org.github.io/iptv/categories/movies.m3u",
        "https://github.com/iptv-org/iptv", "国际",
        playlist_urls=("https://iptv-org.github.io/iptv/categories/movies.m3u",),
    ),
    LiveSource(
        "science", "科普 · 自然探索", "分类",
        "iptv-org 按自然科学、NASA 太空探索与纪录科教分类的公开频道目录。",
        "https://iptv-org.github.io/iptv/categories/science.m3u",
        "https://github.com/iptv-org/iptv", "国际",
        playlist_urls=(
            "https://iptv-org.github.io/iptv/categories/science.m3u",
            "https://iptv-org.github.io/iptv/categories/documentary.m3u",
        ),
    ),
    LiveSource(
        "business", "国际财经商业", "分类",
        "iptv-org 按全球财经、金融市场与商业新闻分类的公开频道目录。",
        "https://iptv-org.github.io/iptv/categories/business.m3u",
        "https://github.com/iptv-org/iptv", "国际",
        playlist_urls=("https://iptv-org.github.io/iptv/categories/business.m3u",),
    ),
    LiveSource(
        "famelack-tv", "全球电视全库 · 29分类", "全球电视",
        "收录全球 175 国 7,392 个公开电视频道，支持按综合、新闻、电影、剧集、体育、纪录片、动漫等 29 大分类筛选。",
        "https://data.famelack.com/tv/categories/all.json",
        "https://famelack.com/tv/cn", "国际",
        playlist_urls=("https://data.famelack.com/tv/categories/all.json",),
    ),
    LiveSource(
        "famelack-radio", "全球电台全库 · 29分类", "全球电台",
        "收录全球 227 国 26,498 个公开广播电台，支持按流行、热歌、谈话、新闻、摇滚、爵士、古典等 29 大分类筛选。",
        "https://data.famelack.com/radio/categories/all.json",
        "https://famelack.com/radio/cn", "国际",
        playlist_urls=("https://data.famelack.com/radio/categories/all.json",),
    ),
    LiveSource(
        "famelack-webcams", "全球实景镜头 · 20分类", "实景镜头",
        "收录全球 93 国 3,812 路公开实景摄像头，支持按自然风光、城市街景、海滩、港口、动物、铁路、太空等 20 大分类筛选。",
        "https://data.famelack.com/webcams/categories/all.json",
        "https://famelack.com/webcam/cn", "国际",
        playlist_urls=("https://data.famelack.com/webcams/categories/all.json",),
    ),
)


STANDARD_LIVE_CATEGORIES: tuple[str, ...] = (
    "新闻资讯",
    "综合频道",
    "影视剧场",
    "综艺娱乐",
    "体育赛事",
    "动漫少儿",
    "纪录科教",
    "财经商业",
    "音乐生活",
    "广播电台",
    "购物其他",
)

_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("广播电台", (
        "radio", "fm", "am ", "电台", "广播", "音频", "lo-fi", "lofi", "podcast", "audio",
    )),
    ("新闻资讯", (
        "news", "新闻", "新聞", "资讯", "資訊", "时事", "時事", "weather", "气象", "氣象",
        "cnn", "bbc", "nhk world", "cna", "euronews", "france 24", "al jazeera", "ytn",
        "yonhap", "fnn", "annnews", "news24", "tvbs新闻", "东森新闻", "民视新闻", "中天新闻",
        "三立新闻", "华视新闻", "公视新闻", "镜新闻", "台视新闻", "凤凰资讯", "cctv-13", "cgtn",
    )),
    ("财经商业", (
        "business", "finance", "financial", "economy", "market", "stock", "bloomberg", "cnbc",
        "财经", "財經", "商业", "商業", "经济", "經濟", "金融", "股市", "テレ東biz", "cctv-2",
    )),
    ("体育赛事", (
        "sport", "sports", "football", "soccer", "basketball", "tennis", "golf", "racing",
        "espn", "nba", "fifa", "olympic", "体育", "體育", "赛事", "賽事", "奥林匹克", "cctv-5", "cctv-16",
    )),
    ("动漫少儿", (
        "kids", "children", "child", "cartoon", "animation", "anime", "family", "disney",
        "nick", "boomerang", "cartoonito", "animax", "baby", "junior",
        "动漫", "動漫", "动画", "動畫", "少儿", "少兒", "儿童", "兒童", "卡通", "亲子", "親子", "cctv-14",
    )),
    ("影视剧场", (
        "movie", "movies", "cinema", "film", "drama", "series", "classic", "action", "thriller",
        "hbo", "axn", "hollywood", "影视", "影視", "电影", "電影", "剧场", "劇場", "电视剧", "電視劇", "影院", "cctv-6", "cctv-8",
    )),
    ("纪录科教", (
        "documentary", "science", "education", "educational", "history", "nature", "discovery",
        "national geographic", "natgeo", "tech", "military", "culture", "religious", "religion",
        "纪录", "紀錄", "科教", "教育", "探索", "历史", "歷史", "自然", "文化", "军事", "軍事",
        "农业", "農業", "社会与法", "人文", "佛教", "宗教", "ebs", "cctv-7", "cctv-9", "cctv-10", "cctv-12", "cctv-17",
    )),
    ("综艺娱乐", (
        "entertainment", "variety", "comedy", "show", "game", "reality", "arts", "opera",
        "综艺", "綜藝", "娱乐", "娛樂", "文艺", "文藝", "戏曲", "戲曲", "搞笑", "表演", "cctv-3", "cctv-11",
    )),
    ("音乐生活", (
        "music", "mtv", "concert", "lifestyle", "life", "cooking", "food", "travel", "fashion",
        "health", "outdoor", "pet", "home", "garden", "auto", "car",
        "音乐", "音樂", "生活", "美食", "旅游", "旅遊", "时尚", "時尚", "宠物", "寵物", "健康", "汽车", "汽車", "cctv-15",
    )),
    ("购物其他", (
        "shop", "shopping", "qvc", "gstv", "home shopping", "lotte", "gsshop", "mall", "other", "misc",
        "购物", "購物", "商城", "导购", "其他",
    )),
    ("综合频道", (
        "general", "public", "national", "regional", "local", "satellite", "tv", "channel",
        "综合", "綜合", "卫视", "衛視", "央视", "央視", "公共", "民放", "直播", "高清", "翡翠", "明珠", "港台",
    )),
)


def normalize_live_category(raw_category: str, channel_name: str = "") -> str:
    """Map raw M3U group-title / category and channel name hints into STANDARD_LIVE_CATEGORIES."""
    raw = str(raw_category or "").strip()
    if raw in STANDARD_LIVE_CATEGORIES:
        return raw
    cat_hay = raw.casefold()
    name_hay = str(channel_name or "").strip().casefold()
    # 1. Check explicit raw category first (higher precision)
    if cat_hay:
        for std_cat, keywords in _CATEGORY_RULES:
            if any(kw in cat_hay for kw in keywords):
                return std_cat
    # 2. Fall back to channel name hints
    if name_hay:
        for std_cat, keywords in _CATEGORY_RULES:
            if std_cat == "综合频道":
                continue
            if any(kw in name_hay for kw in keywords):
                return std_cat
    return "综合频道"


def _clean(value, limit=512):
    text = " ".join(str(value or "").replace("\xa0", " ").split())
    return text[:limit]


def _http_url(value):
    try:
        return validate_public_http_url(value, resolve_dns=False)
    except PublicHTTPURLError:
        return ""


def _split_display(line):
    quoted = False
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            return line[index + 1:].strip()
    return line.strip()


def _attributes(line):
    return {match.group(1).lower(): match.group(2) for match in _ATTRIBUTE.finditer(line)}


def _channel_key(provider, url):
    digest = hashlib.sha256((provider + "\n" + url).encode("utf-8")).hexdigest()[:20]
    return "live-" + digest


def _classify_stream_source(stream_url: str, geo_hint: str = "") -> tuple[str | None, str]:
    """Classify a playlist stream URL as native ``hls``/``stream``/``youtube_live``, or ``None`` to drop web wrappers."""
    from .live_youtube_resolver import is_youtube_live_url

    if is_youtube_live_url(stream_url):
        notes = f"YouTube 原生直播 | {geo_hint}" if geo_hint else "YouTube 原生直播"
        return "youtube_live", notes
    stream_host = (urlsplit(stream_url).hostname or "").lower().rstrip(".")
    if stream_host in _WEB_LIVE_HOSTS:
        return None, ""
    low = stream_url.lower()
    source_type = "hls" if (".m3u8" in low or "manifest" in low) else "stream"
    return source_type, geo_hint


def parse_m3u(text: str, *, provider: str, default_country: str = "国际") -> tuple[LiveChannel, ...]:
    if not isinstance(text, str) or not text.strip():
        raise LiveCatalogError("播放列表为空")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    channels = []
    pending = None
    options = {}

    def finish(url):
        nonlocal pending, options
        if pending is None:
            return
        stream = _http_url(url)
        if not stream:
            pending = None
            options = {}
            return
        attrs = pending
        raw_name = _clean(attrs.get("name") or attrs.get("tvg-name") or "未命名频道", 256)
        geo_hint = "可能存在地区限制（需代理）" if ("[geo-blocked]" in raw_name.lower() or "Ⓖ" in raw_name) else ""
        cleaned_name = _clean(_NOISE_TAG_RE.sub(" ", raw_name), 256) or raw_name
        country = normalize_region_name(_clean(attrs.get("tvg-country") or default_country, 64)) or "国际"
        name = localize_channel_name(cleaned_name, country) or cleaned_name
        orig_hint = f"原名: {cleaned_name}" if name != cleaned_name else ""
        group = _clean(attrs.get("group-title") or attrs.get("group"), 128)
        category = _clean(group.split(";")[0] if group else "直播", 64) or "直播"
        logo = _http_url(attrs.get("tvg-logo") or attrs.get("logo"))
        tvg_id = _clean(attrs.get("tvg-id"), 128)
        referrer = _http_url(options.get("http-referrer") or attrs.get("http-referrer"))
        source_type, notes = _classify_stream_source(stream, geo_hint)
        if source_type is None:
            pending = None
            options = {}
            return
        if orig_hint:
            notes = f"{notes} | {orig_hint}" if notes else orig_hint
        channels.append(LiveChannel(
            key=_channel_key(provider, stream),
            name=name,
            provider=_clean(provider, 128) or "M3U",
            country=country,
            language=_clean(attrs.get("tvg-language") or "未知", 64) or "未知",
            category=category,
            url=stream,
            source_type=source_type,
            logo=logo,
            group=group,
            notes=notes,
            referrer=referrer,
            user_agent=_clean(options.get("http-user-agent") or attrs.get("http-user-agent"), 512),
            tvg_id=tvg_id,
        ))
        pending = None
        options = {}

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF:"):
            if len(channels) >= MAX_CHANNELS:
                break
            attrs = _attributes(line)
            attrs["name"] = _split_display(line)
            pending = attrs
            options = {}
            continue
        if line.startswith("#"):
            if pending is not None and line.upper().startswith("#EXTVLCOPT:"):
                key, separator, value = line[len("#EXTVLCOPT:"):].partition("=")
                if separator:
                    options[key.strip().lower()] = value.strip()
            continue
        if pending is not None:
            finish(line)
    if not channels:
        raise LiveCatalogError("没有解析到可播放的 HTTP(S) 频道")
    return tuple(channels)


_TXT_BACKUP_SPLIT_RE = re.compile(r"#(?=https?://)", re.IGNORECASE)
_TXT_CHANNEL_LINE_RE = re.compile(r"^[^,\r\n]+,\s*https?://", re.IGNORECASE | re.MULTILINE)


def parse_txt_playlist(text: str, *, provider: str, default_country: str = "国际") -> tuple[LiveChannel, ...]:
    """Parse Chinese IPTV / TVBox .txt playlists ('分组名,#genre#' + '频道名,http(s)://...#backup')."""
    if not isinstance(text, str) or not text.strip():
        raise LiveCatalogError("播放列表为空")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    channels: list[LiveChannel] = []
    seen_urls: set[str] = set()
    current_group = "直播"
    clean_provider = _clean(provider, 128) or "TXT"
    country = normalize_region_name(_clean(default_country, 64)) or "国际"

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        if "," not in line:
            continue
        left, right = line.split(",", 1)
        left = left.strip()
        right = right.strip()
        if not left or not right:
            continue
        if right.casefold() == "#genre#":
            current_group = _clean(left, 64) or "直播"
            continue

        # Support multiple backup URLs separated by '#' on a single channel line
        raw_urls = _TXT_BACKUP_SPLIT_RE.split(right)
        valid_streams: list[tuple[str, str]] = []
        for candidate in raw_urls:
            part = candidate.strip()
            if not part:
                continue
            label = ""
            if "$" in part:
                url_part, label_part = part.split("$", 1)
                part = url_part.strip()
                label = _clean(label_part, 32)
            stream = _http_url(part)
            if not stream or stream in seen_urls:
                continue
            valid_streams.append((stream, label))

        if not valid_streams:
            continue

        raw_name = _clean(left, 256) or "未命名频道"
        geo_hint = "可能存在地区限制（需代理）" if ("[geo-blocked]" in raw_name.lower() or "Ⓖ" in raw_name) else ""
        cleaned_name = _clean(_NOISE_TAG_RE.sub(" ", raw_name), 256) or raw_name
        base_name = localize_channel_name(cleaned_name, country) or cleaned_name
        orig_hint = f"原名: {cleaned_name}" if base_name != cleaned_name else ""

        for idx, (stream, label) in enumerate(valid_streams):
            if len(channels) >= MAX_CHANNELS:
                break
            seen_urls.add(stream)
            if len(valid_streams) > 1 and idx > 0:
                ch_name = f"{base_name} {label}" if label else f"{base_name} 线路{idx + 1}"
            else:
                ch_name = base_name
            source_type, notes = _classify_stream_source(stream, geo_hint)
            if source_type is None:
                continue
            if orig_hint:
                notes = f"{notes} | {orig_hint}" if notes else orig_hint
            channels.append(LiveChannel(
                key=_channel_key(clean_provider, stream),
                name=ch_name,
                provider=clean_provider,
                country=country,
                language="中文" if country in {"中国大陆", "台湾", "香港", "澳门", "华语"} else "未知",
                category=current_group,
                url=stream,
                source_type=source_type,
                group=current_group,
                notes=notes,
            ))
        if len(channels) >= MAX_CHANNELS:
            break

    if not channels:
        raise LiveCatalogError("没有解析到可播放的 HTTP(S) 频道")
    return tuple(channels)


def parse_playlist_auto(text: str, *, provider: str, default_country: str = "国际") -> tuple[LiveChannel, ...]:
    """Auto-detect and parse either #EXTM3U/#EXTINF or TVBox .txt (#genre#) playlists."""
    if not isinstance(text, str) or not text.strip():
        raise LiveCatalogError("播放列表为空")
    head = text[:8192]
    upper_head = head.upper()
    if "#EXTM3U" in upper_head or "#EXTINF:" in upper_head:
        return parse_m3u(text, provider=provider, default_country=default_country)
    if "#GENRE#" in upper_head or _TXT_CHANNEL_LINE_RE.search(head):
        return parse_txt_playlist(text, provider=provider, default_country=default_country)
    try:
        return parse_m3u(text, provider=provider, default_country=default_country)
    except LiveCatalogError:
        return parse_txt_playlist(text, provider=provider, default_country=default_country)


def load_local_playlist(
    path: str | os.PathLike[str],
    *,
    provider: str = "",
    default_country: str = "国际",
) -> tuple[LiveChannel, ...]:
    """Read a local .m3u / .m3u8 / .txt file (bounded to MAX_PLAYLIST_BYTES) and parse it safely."""
    file_path = os.fspath(path)
    if not file_path or not os.path.isfile(file_path):
        raise LiveCatalogError("本地播放列表文件不存在")
    size = os.path.getsize(file_path)
    if size > MAX_PLAYLIST_BYTES:
        raise LiveCatalogError("本地播放列表文件超过 4 MB 上限")
    with open(file_path, "rb") as fh:
        body = fh.read(MAX_PLAYLIST_BYTES)
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = body.decode("gb18030", errors="replace")
    label = provider or os.path.splitext(os.path.basename(file_path))[0] or "本地源"
    return parse_playlist_auto(text, provider=label, default_country=default_country)


def load_m3u(url: str, *, provider: str, default_country: str = "国际", cancel=None, timeout=20) -> tuple[LiveChannel, ...]:
    target = _http_url(url)
    if not target:
        raise LiveCatalogError("请输入有效的 HTTP(S) M3U 地址")
    try:
        response = _runtime_fetch_document(
            target,
            cancel=cancel,
            timeout=timeout,
            max_bytes=MAX_PLAYLIST_BYTES,
            user_agent=_USER_AGENT,
        )
    except Exception as error:
        if cancel and cancel():
            raise LiveCatalogError("已取消加载") from None
        raise LiveCatalogError("播放列表连接失败（%s）" % type(error).__name__) from None
    if getattr(response, "status", 0) != 200:
        raise LiveCatalogError("播放列表返回 HTTP %s" % getattr(response, "status", "错误"))
    body = getattr(response, "body", b"") or b""
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = body.decode("gb18030", errors="replace")
    return parse_playlist_auto(text, provider=provider, default_country=default_country)


def load_source(source: LiveSource, *, cancel=None, timeout=8.0) -> tuple[LiveChannel, ...]:
    """Load one or more merged M3U mirrors for a LiveSource in parallel, prepending verified regional seeds."""
    if source.key == "featured":
        return FEATURED_LIVE_CHANNELS
    if source.key == "radio":
        return RADIO_COMPANION_CHANNELS
    if source.key.startswith(("famelack-", "fl-")):
        from .famelack_catalog import load_famelack_source, parse_famelack_source_key

        parsed = parse_famelack_source_key(source.key)
        if parsed is not None:
            mode, slug = parsed
            return load_famelack_source(mode, slug, online=True, cancel=cancel, timeout=timeout)
    seed_map = {
        "tw": ("台湾",),
        "hk": ("香港",),
        "mo": ("澳门",),
        "cn": ("中国大陆",),
        "sg": ("新加坡", "马来西亚"),
        "jp": ("日本",),
        "kr": ("韩国",),
        "us": ("美国",),
        "gb": ("英国",),
        "uk": ("英国",),
        "news": ("国际",),
    }
    merged: list[LiveChannel] = []
    seen_urls: set[str] = set()
    if source.key == "cn":
        for ch in MAINLAND_VERIFIED_CHANNELS:
            if ch.url not in seen_urls:
                seen_urls.add(ch.url)
                merged.append(ch)
    reg_key = "gb" if source.key == "uk" else source.key
    for ch in REGIONAL_VERIFIED_CHANNELS.get(reg_key, ()):
        if ch.url not in seen_urls:
            seen_urls.add(ch.url)
            merged.append(ch)
    if source.key == "science":
        for ch in REGIONAL_VERIFIED_CHANNELS.get("documentary", ()):
            if ch.url not in seen_urls:
                seen_urls.add(ch.url)
                merged.append(ch)
    if source.key == "business":
        for ch in all_builtin_live_channels(include_official_web=False):
            if normalize_live_category(ch.category, ch.name) == "财经商业" and ch.url not in seen_urls:
                seen_urls.add(ch.url)
                merged.append(ch)
    if source.key == "sg":
        for ch in REGIONAL_VERIFIED_CHANNELS.get("my", ()):
            if ch.url not in seen_urls:
                seen_urls.add(ch.url)
                merged.append(ch)
    wanted_countries = seed_map.get(source.key, ())
    if wanted_countries:
        for ch in FEATURED_LIVE_CHANNELS:
            if ch.country in wanted_countries and ch.url not in seen_urls:
                seen_urls.add(ch.url)
                merged.append(ch)
    ipv6_ok = has_public_ipv6_egress()
    last_error: Exception | None = None
    urls = tuple(source.urls)
    if cancel and cancel():
        raise LiveCatalogError("已取消加载")

    def _fetch_one(playlist_url: str) -> tuple[tuple[LiveChannel, ...] | None, Exception | None]:
        if cancel and cancel():
            return None, LiveCatalogError("已取消加载")
        try:
            loaded = load_m3u(
                playlist_url,
                provider=source.name,
                default_country=source.default_country,
                cancel=cancel,
                timeout=timeout,
            )
            return loaded, None
        except Exception as exc:
            return None, exc

    results: list[tuple[tuple[LiveChannel, ...] | None, Exception | None]] = []
    if len(urls) <= 1:
        results = [_fetch_one(u) for u in urls]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(urls)), thread_name_prefix="og-live-src") as pool:
            futures = [pool.submit(_fetch_one, u) for u in urls]
            results = [fut.result() for fut in futures]

    if cancel and cancel():
        raise LiveCatalogError("已取消加载")

    for loaded, exc in results:
        if exc is not None or loaded is None:
            if exc is not None:
                last_error = exc
            continue
        for ch in loaded:
            if ch.url in seen_urls:
                continue
            if _is_junk_live_channel(ch.name, ch.group):
                continue
            if not ipv6_ok and _is_literal_ipv6_url(ch.url):
                continue
            if source.filter_keywords:
                hay = f"{ch.name} {ch.group} {ch.country}".casefold()
                if not any(kw.casefold() in hay for kw in source.filter_keywords):
                    continue
            seen_urls.add(ch.url)
            merged.append(ch)
            if len(merged) >= MAX_CHANNELS:
                break
        if len(merged) >= MAX_CHANNELS:
            break
    if not merged:
        if last_error is not None:
            raise LiveCatalogError(str(last_error)) from None
        raise LiveCatalogError("没有解析到可播放的公开频道")
    return tuple(merged)


# ---------------------------------------------------------------------------
# Built-in Verified Inventory Enumeration & Multi-Line Failover Grouping
# ---------------------------------------------------------------------------

_LOGICAL_TRAD_TO_SIMP = str.maketrans({
    "視": "视", "電": "电", "臺": "台", "衛": "卫", "衞": "卫", "鳳": "凤", "資": "资", "訊": "讯",
    "聞": "闻", "綜": "综", "頻": "频", "國": "国", "際": "际", "華": "华", "語": "语", "粵": "粤",
    "東": "东", "亞": "亚", "財": "财", "經": "经", "體": "体", "娛": "娱", "樂": "乐", "戲": "戏",
    "劇": "剧", "動": "动", "廣": "广", "門": "门", "蓮": "莲", "韓": "韩", "島": "岛", "歐": "欧",
    "灣": "湾", "陸": "陆", "線": "线", "綫": "线", "無": "无", "愛": "爱", "實": "实", "兒": "儿",
    "藝": "艺", "紀": "纪", "錄": "录", "農": "农", "奧": "奥", "軍": "军", "醫": "医", "購": "购",
    "鏡": "镜", "緯": "纬", "來": "来",
})
_LOGICAL_PAREN_NOISE_RE = re.compile(
    r"\s*(?:\([^()]*\)|（[^（）]*）|\[[^\[\]]*\]|【[^【】]*】)\s*",
    re.IGNORECASE,
)
_LOGICAL_TRAIL_LINE_RE = re.compile(
    r"(?:[\s\-—–_·•:：/]+|^)"
    r"(?:线路\s*\d+|备用(?:\s*线(?:路)?)?\s*\d*|主线|二线|三线|line\s*\d+|route\s*\d+|backup\s*\d*"
    r"|\d{3,4}[pi]|8k|4k|uhd|fhd|hd|sd|hevc|h\.?26[45])\s*$",
    re.IGNORECASE,
)
_LOGICAL_PUNCT_RE = re.compile(r"[\s\-—–_·•:：/\\()（）\[\]【】'\"`]+")
_LOGICAL_STATION_SYNONYMS: dict[str, str] = {
    "tvb翡翠台": "翡翠台",
    "无线新闻台": "无线新闻",
    "凤凰中文台": "凤凰中文",
    "凤凰卫视中文台": "凤凰中文",
    "凤凰资讯台": "凤凰资讯",
    "凤凰卫视资讯台": "凤凰资讯",
    "凤凰香港台": "凤凰香港",
    "凤凰卫视香港台": "凤凰香港",
    "人间卫视beautifullife": "人间卫视",
    "arirangtv阿里郎": "arirangtv",
    "cna": "cna亚洲新闻台",
    "dwenglish": "dw德国之声",
    "france24english": "france24英语",
    "france24arabic": "france24阿语",
    "france24spanish": "france24西语",
}


def all_builtin_live_channels(
    *,
    include_official_web: bool = False,  # noqa: ARG001 - kept for backward-compat callers; built-in pool is 100% native
    deduplicate_urls: bool = False,
) -> tuple[LiveChannel, ...]:
    """Return all built-in pure-native LiveChannel entries across mainland, regional, featured, and radio."""
    ordered: list[LiveChannel] = []
    seen_urls: set[str] = set()

    def _extend(items) -> None:
        for ch in items:
            if deduplicate_urls:
                if ch.url in seen_urls:
                    continue
                seen_urls.add(ch.url)
            ordered.append(ch)

    _extend(MAINLAND_VERIFIED_CHANNELS)
    for pool in REGIONAL_VERIFIED_CHANNELS.values():
        _extend(pool)
    _extend(FEATURED_LIVE_CHANNELS)
    _extend(RADIO_COMPANION_CHANNELS)
    return tuple(ordered)


builtin_live_channels = all_builtin_live_channels


def normalize_logical_channel_name(name: str, country: str = "") -> str:
    """Normalize a channel display name to a canonical logical station identifier across backup lines."""
    raw = _clean(_NOISE_TAG_RE.sub(" ", str(name or "")), 256)
    if not raw:
        return ""
    localized = localize_channel_name(raw, country) or raw
    text = localized.translate(_LOGICAL_TRAD_TO_SIMP)
    stripped_paren = _LOGICAL_PAREN_NOISE_RE.sub(" ", text).strip()
    if stripped_paren:
        text = stripped_paren
    while True:
        updated = _LOGICAL_TRAIL_LINE_RE.sub("", text).strip()
        if not updated or updated == text:
            break
        text = updated
    # Re-apply bilingual localization in case stripping "线路2" / "(1080p)" exposed an English station title
    relocalized = localize_channel_name(text, country)
    if relocalized and relocalized != text:
        text = relocalized.translate(_LOGICAL_TRAD_TO_SIMP)
        while True:
            updated = _LOGICAL_TRAIL_LINE_RE.sub("", text).strip()
            if not updated or updated == text:
                break
            text = updated
    compact = _LOGICAL_PUNCT_RE.sub("", text.casefold())
    return _LOGICAL_STATION_SYNONYMS.get(compact, compact)


def logical_channel_group_key(channel: LiveChannel) -> tuple[str, str]:
    """Return ``(normalized_station, normalized_region)`` for multi-line logical station grouping."""
    station = normalize_logical_channel_name(getattr(channel, "name", ""), getattr(channel, "country", ""))
    region = normalize_region_name(str(getattr(channel, "country", "") or "")).casefold()
    return station, region


def _is_direct_playable_candidate(channel: LiveChannel) -> bool:
    if getattr(channel, "source_type", "") not in {"hls", "stream"}:
        return False
    if getattr(channel, "auth_required", False) or getattr(channel, "premium", False):
        return False
    if str(getattr(channel, "availability", "") or "").casefold() in {"protected", "needs_auth", "auth_required"}:
        return False
    return bool(_http_url(getattr(channel, "url", "")))


def _regions_compatible(region_a: str, region_b: str) -> bool:
    if not region_a or not region_b or region_a == region_b:
        return True
    return region_a in {"国际", "华语"} or region_b in {"国际", "华语"}


def _best_health_for_keys(health_store, keys: list[str], url: str) -> LiveHealth:
    best: LiveHealth | None = None
    best_stamp = -1.0
    lookup_keys = list(keys)
    if url:
        lookup_keys.append(url)
    for key in lookup_keys:
        if not key:
            continue
        rec = health_store.get(key)
        if not isinstance(rec, LiveHealth):
            continue
        if rec.status == LiveHealthStatus.UNKNOWN and rec.checked_at <= 0 and (rec.tested_at or 0) <= 0:
            continue
        stamp = max(float(rec.checked_at or 0.0), float(rec.tested_at or 0.0))
        if best is None or stamp > best_stamp:
            best = rec
            best_stamp = stamp
    if best is not None:
        return best
    fallback_key = keys[0] if keys else url
    return LiveHealth(key=str(fallback_key or ""))


def ordered_backup_channels_for_channel(
    channel: LiveChannel | str | tuple[LiveChannel, ...] | list[LiveChannel],
    health_store=None,
    *,
    channels=None,
    catalog=None,
    include_primary: bool = True,
    now: float | None = None,
) -> tuple[LiveChannel, ...]:
    """Return deduplicated direct-stream sibling ``LiveChannel`` lines ordered by lowest measured latency, dead last."""
    explicit_pool = channels if channels is not None else catalog
    primary: LiveChannel | None = None
    if isinstance(channel, (list, tuple)):
        if not channel:
            return ()
        primary = channel[0]
        raw_pool = tuple(channel) if explicit_pool is None else (*channel, *explicit_pool)
        target_station, target_region = logical_channel_group_key(primary)
    elif isinstance(channel, LiveChannel):
        primary = channel
        base_pool = tuple(explicit_pool) if explicit_pool is not None else all_builtin_live_channels(include_official_web=False)
        raw_pool = (channel, *base_pool)
        target_station, target_region = logical_channel_group_key(channel)
    else:
        target_station = normalize_logical_channel_name(str(channel or ""))
        target_region = ""
        raw_pool = tuple(explicit_pool) if explicit_pool is not None else all_builtin_live_channels(include_official_web=False)

    if not target_station:
        return ()

    primary_url = _http_url(primary.url) if (primary is not None and _is_direct_playable_candidate(primary)) else ""
    by_url_channel: dict[str, LiveChannel] = {}
    by_url_order: dict[str, int] = {}
    by_url_keys: dict[str, list[str]] = {}
    next_order = 0

    for cand in raw_pool:
        if not isinstance(cand, LiveChannel) or not _is_direct_playable_candidate(cand):
            continue
        clean_url = _http_url(cand.url)
        if not clean_url:
            continue
        if not include_primary and primary_url and clean_url == primary_url:
            continue
        cand_station, cand_region = logical_channel_group_key(cand)
        if cand_station != target_station or not _regions_compatible(target_region, cand_region):
            continue
        if clean_url not in by_url_channel:
            by_url_channel[clean_url] = cand
            by_url_order[clean_url] = next_order
            next_order += 1
            by_url_keys[clean_url] = []
        if cand.key and cand.key not in by_url_keys[clean_url]:
            by_url_keys[clean_url].append(cand.key)

    if not by_url_channel:
        return ()
    if health_store is None:
        return tuple(by_url_channel[u] for u in sorted(by_url_channel, key=lambda u: by_url_order[u]))

    def _url_rank(u: str) -> tuple[int, int, int, int, int]:
        rec = _best_health_for_keys(health_store, by_url_keys[u], u)
        return rec.failover_sort_key(now=now, default_order=by_url_order[u])

    ranked_urls = sorted(by_url_channel, key=_url_rank)
    return tuple(by_url_channel[u] for u in ranked_urls)


def ordered_backup_urls_for_channel(
    channel: LiveChannel | str | tuple[LiveChannel, ...] | list[LiveChannel],
    health_store=None,
    *,
    channels=None,
    catalog=None,
    include_primary: bool = True,
    now: float | None = None,
) -> tuple[str, ...]:
    """Return deduplicated public HTTP(S) URLs for ``channel`` ordered by lowest healthy latency, dead links last."""
    ordered_channels = ordered_backup_channels_for_channel(
        channel,
        health_store=health_store,
        channels=channels,
        catalog=catalog,
        include_primary=include_primary,
        now=now,
    )
    return tuple(ch.url for ch in ordered_channels)


def filter_active_category_channels(
    channels,
    category: str = "",
    *,
    direct_only: bool = True,
) -> tuple[LiveChannel, ...]:
    """Select channels belonging to *category* (empty/'全部'/'all' selects all) while preserving order."""
    target = str(category or "").strip()
    target_cf = target.casefold()
    match_all = not target or target_cf in {"all", "全部", "全部分类"}
    target_is_standard = target in STANDARD_LIVE_CATEGORIES
    selected: list[LiveChannel] = []
    for ch in channels:
        if not isinstance(ch, LiveChannel):
            continue
        if direct_only:
            if getattr(ch, "source_type", "") not in {"hls", "stream"}:
                continue
            if getattr(ch, "auth_required", False) or getattr(ch, "premium", False):
                continue
            avail = str(getattr(ch, "availability", "") or "").casefold()
            if avail in {"protected", "needs_auth", "auth_required"}:
                continue
        if not match_all:
            raw_cat = str(getattr(ch, "category", "") or "").strip()
            raw_grp = str(getattr(ch, "group", "") or "").strip()
            cat_match = raw_cat.casefold() == target_cf or raw_grp.casefold() == target_cf
            if not cat_match and target_is_standard:
                cat_match = normalize_live_category(raw_cat, getattr(ch, "name", "")) == target
            if not cat_match:
                continue
        selected.append(ch)
    return tuple(selected)


def _lookup_channel_health(
    channel: LiveChannel,
    health_store=None,
    health_map: dict[str, LiveHealth] | None = None,
) -> LiveHealth:
    key = str(getattr(channel, "key", "") or "")
    url = str(getattr(channel, "url", "") or "")
    if health_map:
        for lookup in (key, url):
            if lookup and lookup in health_map:
                rec = health_map[lookup]
                if isinstance(rec, LiveHealth):
                    return rec
    if health_store is not None:
        return _best_health_for_keys(health_store, [key] if key else [], url)
    return LiveHealth(key=key)


def rank_channels_by_health(
    channels,
    health_store=None,
    *,
    health_map: dict[str, LiveHealth] | None = None,
    now: float | None = None,
) -> tuple[LiveChannel, ...]:
    """Rank channels so fastest reachable streams/mirrors float up and unreachable ones demote cleanly."""
    items = tuple(ch for ch in channels if isinstance(ch, LiveChannel))
    if not items:
        return ()
    if health_store is None and not health_map:
        return items
    indexed = list(enumerate(items))
    indexed.sort(
        key=lambda pair: _lookup_channel_health(
            pair[1], health_store=health_store, health_map=health_map
        ).failover_sort_key(now=now, default_order=pair[0])
    )
    return tuple(ch for _idx, ch in indexed)


def best_mirror_for_channel(
    channel: LiveChannel,
    health_store=None,
    *,
    channels=None,
    now: float | None = None,
) -> LiveChannel:
    """Return the fastest healthy sibling mirror for *channel* (or *channel* if none found)."""
    ranked = ordered_backup_channels_for_channel(
        channel,
        health_store=health_store,
        channels=channels,
        include_primary=True,
        now=now,
    )
    return ranked[0] if ranked else channel


# ---------------------------------------------------------------------------
# Asynchronous Background Search Index Builder (37,702-Channel Global Catalog)
# ---------------------------------------------------------------------------

_INDEX_COMPACT_RE = re.compile(r"[\s\-_·.]+")
_INDEX_TOKEN_SPLIT_RE = re.compile(r"[\s\-_·./:|()\[\],;+&]+")
_INDEX_GB2312_PINYIN_BOUNDS: tuple[bytes, ...] = (
    b"\xb0\xa1", b"\xb0\xc5", b"\xb2\xc1", b"\xb4\xee", b"\xb6\xea", b"\xb7\xa2",
    b"\xb8\xc1", b"\xb9\xfe", b"\xbb\xf7", b"\xbf\xa6", b"\xc0\xac", b"\xc2\xe8",
    b"\xc4\xc3", b"\xc5\xb6", b"\xc5\xbe", b"\xc6\xda", b"\xc8\xbb", b"\xc8\xf6",
    b"\xcb\xfa", b"\xcd\xda", b"\xce\xf4", b"\xd1\xb9", b"\xd4\xd1",
)
_INDEX_GB2312_PINYIN_LETTERS = "abcdefghjklmnopqrstwxyz"
_INDEX_EXTRA_HANZI_INITIALS: dict[str, str] = {
    "亞": "y", "児": "e", "兒": "e", "國": "g", "圳": "z", "売": "m", "尋": "x", "島": "d",
    "嵊": "s", "幫": "b", "廣": "g", "愛": "a", "戲": "x", "揚": "y", "斐": "f", "東": "d",
    "梵": "f", "業": "y", "樂": "l", "漁": "y", "濟": "j", "灣": "w", "熱": "r", "環": "h",
    "祉": "z", "粵": "y", "經": "j", "綜": "z", "網": "w", "線": "x", "翡": "f", "聖": "s",
    "聞": "w", "聯": "l", "聲": "s", "臺": "t", "蓮": "l", "蕭": "x", "藝": "y", "蘭": "l",
    "視": "s", "親": "q", "訊": "x", "語": "y", "読": "d", "調": "d", "講": "j", "資": "z",
    "購": "g", "蹤": "z", "輕": "q", "農": "n", "遊": "y", "鄉": "x", "鏡": "j", "門": "m",
    "陸": "l", "電": "d", "領": "l", "頻": "p", "飛": "f", "飢": "j", "餓": "e", "餘": "y",
    "鬆": "s", "鳳": "f", "衛": "w", "體": "t", "劇": "j", "場": "c", "紀": "j", "錄": "l",
    "財": "c", "動": "d", "際": "j", "華": "h", "凰": "h", "關": "g", "實": "s", "頭": "t",
    "閩": "m", "滬": "h", "廈": "x", "蘇": "s", "浙": "z", "贛": "g", "魯": "l", "晉": "j",
    "陝": "s", "隴": "l", "遼": "l", "寧": "n", "雲": "y", "貴": "g", "瓊": "q", "歐": "o",
    "韓": "h", "鐵": "t", "學": "x", "歷": "l", "氣": "q", "運": "y", "節": "j", "專": "z",
    "題": "t", "訪": "f", "談": "t", "評": "p", "論": "l", "報": "b", "導": "d", "總": "z",
    "區": "q", "雙": "s", "無": "w", "標": "b", "畫": "h", "質": "z", "時": "s", "龍": "l",
    "歡": "h", "園": "y", "館": "g", "務": "w", "銀": "y", "寶": "b", "麗": "l", "誕": "d",
    "懷": "h", "舊": "j", "說": "s", "藍": "l", "搖": "y", "滾": "g", "獨": "d", "靈": "l",
    "檔": "d", "議": "y", "會": "h", "觀": "g", "測": "c", "車": "c", "碼": "m", "灘": "t",
    "機": "j", "寵": "c", "點": "d", "開": "k", "漢": "h", "號": "h", "間": "j", "萬": "w",
    "來": "l", "發": "f", "現": "x", "絡": "l", "優": "y", "選": "x", "連": "l", "通": "t",
    "達": "d",
}


@functools.lru_cache(maxsize=8192)
def _index_hanzi_pinyin_initial(ch: str) -> str:
    if not ch or not ("\u4e00" <= ch <= "\u9fff"):
        return ""
    extra = _INDEX_EXTRA_HANZI_INITIALS.get(ch)
    if extra:
        return extra
    try:
        encoded = ch.encode("gb2312")
    except UnicodeEncodeError:
        return ""
    if len(encoded) == 2 and b"\xb0\xa1" <= encoded <= b"\xd7\xf9":
        idx = bisect.bisect_right(_INDEX_GB2312_PINYIN_BOUNDS, encoded) - 1
        if 0 <= idx < len(_INDEX_GB2312_PINYIN_LETTERS):
            return _INDEX_GB2312_PINYIN_LETTERS[idx]
    return ""


def _extract_catalog_search_initials(text: str) -> tuple[str, str]:
    raw = str(text or "")
    if not raw:
        return "", ""
    acr: list[str] = []
    hz: list[str] = []
    for tok in _INDEX_TOKEN_SPLIT_RE.split(raw):
        if not tok:
            continue
        i = 0
        n = len(tok)
        while i < n:
            c = tok[i]
            if "\u4e00" <= c <= "\u9fff":
                ini = _index_hanzi_pinyin_initial(c)
                if ini:
                    acr.append(ini)
                    hz.append(ini)
                i += 1
            elif c.isalnum():
                acr.append(c.lower())
                prev_lower = c.islower()
                prev_alpha = c.isalpha()
                i += 1
                while i < n and tok[i].isalnum() and not ("\u4e00" <= tok[i] <= "\u9fff"):
                    cur = tok[i]
                    if (
                        (prev_lower and cur.isupper())
                        or (prev_alpha and cur.isdigit())
                        or (not prev_alpha and cur.isalpha())
                    ):
                        acr.append(cur.lower())
                    prev_lower = cur.islower()
                    prev_alpha = cur.isalpha()
                    i += 1
            else:
                i += 1
    return "".join(acr), "".join(hz)


class LiveCatalogSearchIndex:
    """Immutable, thread-safe pre-indexed snapshot supporting <16ms queries over 37,702+ channels."""

    def __init__(
        self,
        channels: Sequence[LiveChannel],
        *,
        build_ms: float = 0.0,
        built_at: float | None = None,
    ) -> None:
        t0 = time.monotonic()
        items = tuple(channels)
        self.channels: tuple[LiveChannel, ...] = items
        self.built_at: float = time.time() if built_at is None else float(built_at)

        blobs: list[str] = []
        by_country: dict[str, list[int]] = {}
        by_category: dict[str, list[int]] = {}
        key_to_indices: dict[str, list[int]] = {}
        norm_cats: list[str] = []

        for idx, ch in enumerate(items):
            key = str(getattr(ch, "key", "") or "")
            name = str(getattr(ch, "name", "") or "")
            country = str(getattr(ch, "country", "") or "")
            language = str(getattr(ch, "language", "") or "")
            category = str(getattr(ch, "category", "") or "")
            group = str(getattr(ch, "group", "") or "")
            provider = str(getattr(ch, "provider", "") or "")
            notes = str(getattr(ch, "notes", "") or "")
            is_fl = key.startswith("fl-")

            norm_cat = category if is_fl else normalize_live_category(category, name)
            norm_cats.append(norm_cat)
            if key:
                key_to_indices.setdefault(key, []).append(idx)
            if country:
                by_country.setdefault(country, []).append(idx)

            if is_fl:
                seen_cats: set[str] = set()
                if category:
                    seen_cats.add(category)
                if group:
                    for part in group.split(";"):
                        p = part.strip()
                        if p:
                            seen_cats.add(p)
                for cat_tok in seen_cats:
                    by_category.setdefault(cat_tok, []).append(idx)
            elif norm_cat:
                by_category.setdefault(norm_cat, []).append(idx)

            folded = f"{name} {country} {language} {category} {norm_cat} {group} {provider} {notes}".casefold()
            compact = _INDEX_COMPACT_RE.sub("", folded)
            name_acr, name_hz = _extract_catalog_search_initials(name)
            _, meta_hz = _extract_catalog_search_initials(f"{country} {category} {norm_cat}")
            blobs.append(f"{folded}\x00{compact}\x00{name_acr}\x00{name_hz}\x00{meta_hz}")

        self._blobs: tuple[str, ...] = tuple(blobs)
        self._norm_cats: tuple[str, ...] = tuple(norm_cats)
        self._by_country: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in by_country.items()}
        self._by_category: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in by_category.items()}
        self._key_to_indices: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in key_to_indices.items()}
        self._all_indices: tuple[int, ...] = tuple(range(len(items)))

        bigrams: dict[str, tuple[int, ...]] | None = None
        if len(items) >= 256:
            bg_lists: dict[str, list[int]] = {}
            for idx, blob in enumerate(blobs):
                seen_bg: set[str] = set()
                for part in blob.split("\x00")[1:]:
                    plen = len(part)
                    if plen >= 2:
                        for pos in range(plen - 1):
                            bg = part[pos : pos + 2]
                            if bg not in seen_bg:
                                seen_bg.add(bg)
                                lst = bg_lists.get(bg)
                                if lst is None:
                                    bg_lists[bg] = [idx]
                                else:
                                    lst.append(idx)
            bigrams = {bg: tuple(idxs) for bg, idxs in bg_lists.items()}
        self._bigrams: dict[str, tuple[int, ...]] | None = bigrams
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.build_ms: float = float(build_ms) if build_ms > 0.0 else elapsed_ms

    def __len__(self) -> int:
        return len(self.channels)

    @property
    def total_channels(self) -> int:
        return len(self.channels)

    @property
    def countries(self) -> tuple[str, ...]:
        return tuple(self._by_country.keys())

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(self._by_category.keys())

    @property
    def by_country(self) -> dict[str, tuple[int, ...]]:
        return self._by_country

    @property
    def by_category(self) -> dict[str, tuple[int, ...]]:
        return self._by_category

    @property
    def key_to_indices(self) -> dict[str, tuple[int, ...]]:
        return self._key_to_indices

    def query_indices(
        self,
        keyword: str = "",
        *,
        country: str = "",
        category: str = "",
        allowed_keys: set[str] | frozenset[str] | None = None,
    ) -> list[int]:
        """Thread-safe stateless index query returning matching channel indices in catalog order."""
        n = len(self.channels)
        if n == 0:
            return []

        qf = str(keyword or "").strip().casefold()
        qc = _INDEX_COMPACT_RE.sub("", qf) if qf else ""
        tokens = tuple(t for t in qf.split() if t) if (" " in qf) else ()

        candidates: Sequence[int] | None = None
        if allowed_keys is not None:
            if not allowed_keys:
                return []
            idxs: list[int] = []
            kmap = self._key_to_indices
            for k in allowed_keys:
                hit = kmap.get(k)
                if hit:
                    idxs.extend(hit)
            if not idxs:
                return []
            idxs.sort()
            candidates = idxs

        if country:
            c_idxs = self._by_country.get(country)
            if not c_idxs:
                return []
            if candidates is None:
                candidates = c_idxs
            else:
                c_set = set(c_idxs)
                candidates = [i for i in candidates if i in c_set]
                if not candidates:
                    return []

        if category:
            cat_idxs = self._by_category.get(category)
            if not cat_idxs:
                return []
            if candidates is None:
                candidates = cat_idxs
            else:
                cat_set = set(cat_idxs)
                candidates = [i for i in candidates if i in cat_set]
                if not candidates:
                    return []

        if not qf:
            return list(self._all_indices) if candidates is None else list(candidates)

        blobs = self._blobs
        if self._bigrams is not None:
            bg_probe = ""
            if not tokens:
                bg_probe = qc
            else:
                long_toks = [ct for ct in (_INDEX_COMPACT_RE.sub("", t) for t in tokens) if len(ct) >= 2]
                if long_toks:
                    bg_probe = max(long_toks, key=len)
            if len(bg_probe) >= 2:
                bmap = self._bigrams
                rarest: tuple[int, ...] | None = None
                rarest_len = n + 1
                for pos in range(len(bg_probe) - 1):
                    lst = bmap.get(bg_probe[pos : pos + 2])
                    if lst is None:
                        return []
                    llen = len(lst)
                    if llen < rarest_len:
                        rarest = lst
                        rarest_len = llen
                if rarest is not None:
                    if candidates is None:
                        candidates = rarest
                    elif rarest_len < len(candidates):
                        cand_set = set(candidates)
                        candidates = [i for i in rarest if i in cand_set]
                    else:
                        rare_set = set(rarest)
                        candidates = [i for i in candidates if i in rare_set]
                    if not candidates:
                        return []

        if candidates is None:
            if not tokens and (not qc or qc == qf):
                return [i for i, b in enumerate(blobs) if qf in b]
            if not tokens:
                return [i for i, b in enumerate(blobs) if qf in b or qc in b]
            return [
                i
                for i, b in enumerate(blobs)
                if qf in b or (qc and qc in b) or all(t in b for t in tokens)
            ]

        if not tokens and (not qc or qc == qf):
            return [i for i in candidates if qf in blobs[i]]
        if not tokens:
            return [i for i in candidates if qf in blobs[i] or qc in blobs[i]]
        return [
            i
            for i in candidates
            if qf in blobs[i] or (qc and qc in blobs[i]) or all(t in blobs[i] for t in tokens)
        ]

    def search(
        self,
        keyword: str = "",
        *,
        country: str = "",
        category: str = "",
        allowed_keys: set[str] | frozenset[str] | None = None,
        limit: int | None = None,
    ) -> tuple[LiveChannel, ...]:
        """Return matching ``LiveChannel`` entries in catalog order (optionally bounded by ``limit``)."""
        indices = self.query_indices(
            keyword,
            country=country,
            category=category,
            allowed_keys=allowed_keys,
        )
        if limit is not None:
            cap = max(0, int(limit))
            indices = indices[:cap]
        chs = self.channels
        return tuple(chs[i] for i in indices)


_DEFAULT_INDEX_MODES: tuple[str, ...] = ("tv", "radio", "webcams")
_SEARCH_INDEX_CACHE_MAX = 4
_SEARCH_INDEX_LOCK = threading.Lock()
_SEARCH_INDEX_FUTURES: OrderedDict[tuple, Future[LiveCatalogSearchIndex]] = OrderedDict()
_SEARCH_INDEX_SNAPSHOTS: OrderedDict[tuple, LiveCatalogSearchIndex] = OrderedDict()


def _search_index_lru_get_locked(cache: OrderedDict, key: tuple):
    val = cache.get(key)
    if val is not None:
        cache.move_to_end(key)
    return val


def _search_index_lru_put_locked(
    cache: OrderedDict,
    key: tuple,
    value,
    *,
    max_size: int = _SEARCH_INDEX_CACHE_MAX,
) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


def _normalize_index_modes(modes: Sequence[str] | None) -> tuple[str, ...]:
    if not modes:
        return _DEFAULT_INDEX_MODES
    cleaned = tuple(str(m or "").strip().lower() for m in modes if str(m or "").strip())
    return cleaned or _DEFAULT_INDEX_MODES


def _load_default_index_channels(
    modes: tuple[str, ...] = _DEFAULT_INDEX_MODES,
    *,
    include_builtin: bool = False,
) -> tuple[LiveChannel, ...]:
    from .famelack_catalog import get_famelack_channels

    collected: list[LiveChannel] = []
    for mode in modes:
        collected.extend(get_famelack_channels(mode, "all"))
    if include_builtin:
        seen_urls = {ch.url for ch in collected}
        for ch in all_builtin_live_channels(include_official_web=False):
            if ch.url not in seen_urls:
                seen_urls.add(ch.url)
                collected.append(ch)
    return tuple(collected)


def _snapshot_key(channels: Sequence[LiveChannel]) -> tuple:
    items = channels if isinstance(channels, tuple) else tuple(channels)
    n = len(items)
    if n == 0:
        return ("channels", 0, "")
    try:
        raw = "\x1e".join(f"{ch.key}\x1f{ch.name}\x1f{ch.group}\x1f{ch.url}" for ch in items)
    except AttributeError:
        raw = "\x1e".join(
            f"{getattr(ch, 'key', '')}\x1f{getattr(ch, 'name', '')}\x1f"
            f"{getattr(ch, 'group', '')}\x1f{getattr(ch, 'url', '')}"
            for ch in items
        )
    digest = hashlib.blake2b(raw.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()
    return ("channels", n, digest)


def _search_index_cache_key(
    channels: Sequence[LiveChannel] | None,
    modes: tuple[str, ...],
    include_builtin: bool,
) -> tuple:
    if channels is None:
        return ("bundled", modes, bool(include_builtin))
    return _snapshot_key(channels)


def get_cached_search_index(
    *,
    modes: Sequence[str] = _DEFAULT_INDEX_MODES,
    include_builtin: bool = False,
) -> LiveCatalogSearchIndex | None:
    """Return the cached search index snapshot if already built, or None without blocking."""
    norm_modes = _normalize_index_modes(modes)
    key = ("bundled", norm_modes, bool(include_builtin))
    with _SEARCH_INDEX_LOCK:
        return _search_index_lru_get_locked(_SEARCH_INDEX_SNAPSHOTS, key)


def clear_search_index_cache() -> None:
    """Clear cached background search index futures and snapshots."""
    with _SEARCH_INDEX_LOCK:
        _SEARCH_INDEX_FUTURES.clear()
        _SEARCH_INDEX_SNAPSHOTS.clear()


def build_search_index_async(
    channels: Sequence[LiveChannel] | None = None,
    *,
    modes: Sequence[str] = _DEFAULT_INDEX_MODES,
    include_builtin: bool = False,
    force_rebuild: bool = False,
    use_cache: bool = True,
    on_done: Callable[[LiveCatalogSearchIndex], object] | None = None,
) -> Future[LiveCatalogSearchIndex]:
    """Build the 37,702-channel catalog search index asynchronously on a background daemon thread.

    Returns a :class:`concurrent.futures.Future` immediately without blocking the caller/UI thread,
    deduplicating concurrent builds and publishing an immutable cached snapshot once complete.
    """
    norm_modes = _normalize_index_modes(modes)
    explicit_channels = tuple(channels) if channels is not None else None
    cache_key = _search_index_cache_key(explicit_channels, norm_modes, include_builtin) if use_cache else None

    def _attach_callback(target_fut: Future[LiveCatalogSearchIndex]) -> None:
        if not callable(on_done):
            return

        def _dispatch(done_fut: Future[LiveCatalogSearchIndex]) -> None:
            if done_fut.cancelled():
                return
            if done_fut.exception() is not None:
                return
            try:
                on_done(done_fut.result())
            except Exception:
                pass

        target_fut.add_done_callback(_dispatch)

    fut: Future[LiveCatalogSearchIndex]
    spawn = True
    with _SEARCH_INDEX_LOCK:
        if use_cache and not force_rebuild and cache_key is not None:
            existing_fut = _search_index_lru_get_locked(_SEARCH_INDEX_FUTURES, cache_key)
            if existing_fut is not None and not existing_fut.cancelled():
                if not existing_fut.done() or existing_fut.exception() is None:
                    if cache_key in _SEARCH_INDEX_SNAPSHOTS:
                        _SEARCH_INDEX_SNAPSHOTS.move_to_end(cache_key)
                    fut = existing_fut
                    spawn = False
            if spawn:
                cached_snap = _search_index_lru_get_locked(_SEARCH_INDEX_SNAPSHOTS, cache_key)
                if cached_snap is not None:
                    ready_fut: Future[LiveCatalogSearchIndex] = Future()
                    ready_fut.set_result(cached_snap)
                    _search_index_lru_put_locked(_SEARCH_INDEX_FUTURES, cache_key, ready_fut)
                    fut = ready_fut
                    spawn = False

        if spawn:
            fut = Future()
            if use_cache and cache_key is not None:
                _search_index_lru_put_locked(_SEARCH_INDEX_FUTURES, cache_key, fut)

    _attach_callback(fut)
    if not spawn:
        return fut

    def _builder() -> None:
        t0 = time.monotonic()
        try:
            target_channels = (
                explicit_channels
                if explicit_channels is not None
                else _load_default_index_channels(norm_modes, include_builtin=include_builtin)
            )
            snapshot = LiveCatalogSearchIndex(
                target_channels,
                build_ms=(time.monotonic() - t0) * 1000.0,
            )
        except BaseException as exc:  # noqa: BLE001 - forwarded to Future
            if use_cache and cache_key is not None:
                with _SEARCH_INDEX_LOCK:
                    if _SEARCH_INDEX_FUTURES.get(cache_key) is fut:
                        _SEARCH_INDEX_FUTURES.pop(cache_key, None)
            fut.set_exception(exc)
            return
        if use_cache and cache_key is not None:
            with _SEARCH_INDEX_LOCK:
                if _SEARCH_INDEX_FUTURES.get(cache_key) is fut:
                    _SEARCH_INDEX_FUTURES.move_to_end(cache_key)
                    _search_index_lru_put_locked(_SEARCH_INDEX_SNAPSHOTS, cache_key, snapshot)
        fut.set_result(snapshot)

    worker = threading.Thread(target=_builder, name="og-catalog-index", daemon=True)
    worker.start()
    return fut


def build_search_index(
    channels: Sequence[LiveChannel] | None = None,
    *,
    modes: Sequence[str] = _DEFAULT_INDEX_MODES,
    include_builtin: bool = False,
    force_rebuild: bool = False,
    use_cache: bool = True,
) -> LiveCatalogSearchIndex:
    """Build or return the cached :class:`LiveCatalogSearchIndex` synchronously."""
    norm_modes = _normalize_index_modes(modes)
    explicit_channels = tuple(channels) if channels is not None else None
    cache_key = _search_index_cache_key(explicit_channels, norm_modes, include_builtin) if use_cache else None

    if use_cache and not force_rebuild and cache_key is not None:
        with _SEARCH_INDEX_LOCK:
            cached = _search_index_lru_get_locked(_SEARCH_INDEX_SNAPSHOTS, cache_key)
            if cached is not None:
                if cache_key in _SEARCH_INDEX_FUTURES:
                    _SEARCH_INDEX_FUTURES.move_to_end(cache_key)
                return cached
            inflight = _search_index_lru_get_locked(_SEARCH_INDEX_FUTURES, cache_key)
        if inflight is not None and not inflight.cancelled():
            try:
                return inflight.result()
            except Exception:
                pass

    t0 = time.monotonic()
    target_channels = (
        explicit_channels
        if explicit_channels is not None
        else _load_default_index_channels(norm_modes, include_builtin=include_builtin)
    )
    snapshot = LiveCatalogSearchIndex(
        target_channels,
        build_ms=(time.monotonic() - t0) * 1000.0,
    )
    if use_cache and cache_key is not None:
        ready_fut: Future[LiveCatalogSearchIndex] = Future()
        ready_fut.set_result(snapshot)
        with _SEARCH_INDEX_LOCK:
            _search_index_lru_put_locked(_SEARCH_INDEX_SNAPSHOTS, cache_key, snapshot)
            _search_index_lru_put_locked(_SEARCH_INDEX_FUTURES, cache_key, ready_fut)
    return snapshot
