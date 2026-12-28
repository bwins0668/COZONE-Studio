"""Online streaming chapter reader, sliding-window prefetcher, cover cache, and offline downloader."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import errno
import hashlib
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sys
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

import requests

from . import durable, ebook_validation, settings
from .ebook_ast import BookDocument, BookMetadata, ChapterNode

if TYPE_CHECKING:
    from .ebook_legado_engine import LegadoChapterRef, LegadoSourceEngine
    from .ebook_store import EbookStore

_log = logging.getLogger("cozone.ebook_stream")

COVER_MIN_BYTES = 600
MAX_COVER_BYTES = 16 * 1024 * 1024
MAX_REDIRECT_HOPS = 5
STREAM_CHUNK_BYTES = 65536
MIN_NOVEL_CHAPTER_WORDS = 120
MIN_PROLOGUE_CHAPTER_WORDS = 20
NOVEL_TOC_THRESHOLD = 5
LIVE_PRIMARY_CHAPTER_TIMEOUT_S = 4.5
ALT_HEAL_TIMEOUT_S = 3.5
ALT_HEAL_MAX_WORKERS = 3
PRIMARY_FAIL_STREAK_THRESHOLD = 2
BATCH_PERSIST_SIZE = 8
DEFAULT_PREFETCH_WINDOW = 3
DEFAULT_MEMORY_CACHE_CAPACITY = 16
DEFAULT_MEMORY_CACHE_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_HOST_DELAY_S = 0.25
FULL_CACHE_MAX_WORKERS_PER_HOST = 3
FULL_CACHE_DEFAULT_RETRIES = 2
WIN32_CREATE_NO_WINDOW = 0x08000000
ZERO_VISIBLE_SUBPROCESS_WINDOW = True
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_PLACEHOLDER_COVER_RE = re.compile(
    r"(?:^|/)(?:no[-_]?cover|default(?:[-_]?cover)?|nopic|no[-_]?img|no[-_]?image|blank|empty)"
    r"\.(?:jpe?g|png|gif|webp|bmp|svg)$",
    re.IGNORECASE,
)
_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".arpa", ".localhost", ".home.arpa")
_BLOCKED_HOSTS = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_FILENAME_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WS_RE = re.compile(r"\s+")
_TITLE_PUNCT_RE = re.compile(
    r"[\s\u3000·•:：,，.。!！?？;；\-—_~～()（）\[\]【】「」『』《》<>\"'‘’“”/\\|]+"
)
_CHAPTER_PREFIX_RE = re.compile(
    r"^\s*(?:正文\s*)?第\s*([零一二三四五六七八九十百千万〇两0-9]+)\s*[章节回卷集部篇]\s*(.*)$"
)
_LEADING_NUM_RE = re.compile(r"^\s*0*([0-9]{1,6})(?:[\s.、:：\-—_]+)(.+)$")
_PROLOGUE_TITLE_RE = re.compile(
    r"(?:序[章言篇]?|楔子|前言|引子|导读|内容简介|作品相关|说明|致读者)"
)
_VALIDATION_SUPPORTED_FORMATS = frozenset({"pdf", "epub", "txt", "mobi", "azw3", "djvu"})

_TRIAL_MARKERS: tuple[str, ...] = (
    "试读结束",
    "试读已结束",
    "请登录阅读",
    "登录后继续阅读",
    "请登录后阅读",
    "订阅本章",
    "购买本章",
    "本章为VIP",
    "VIP章节",
    "付费章节",
    "需要订阅",
    "请下载APP继续阅读",
    "打开APP阅读全文",
    "未完待续，请下载",
    "章节内容正在手打中",
    "正在手打中，请稍等片刻",
)

_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000, "万": 10000}


class EbookStreamError(RuntimeError):
    """Raised when an online ebook chapter or file transfer cannot be completed."""


class EbookStreamCancelled(EbookStreamError):
    """Raised when an online ebook read, prefetch, or download is cancelled."""


def hidden_subprocess_kwargs(
    kwargs: Mapping[str, Any] | None = None,
    *,
    existing_flags: int = 0,
    target_fn: Any = None,
) -> dict[str, Any]:
    """Enforce ``CREATE_NO_WINDOW`` + hidden ``STARTUPINFO`` for any Windows helper process call."""
    try:
        from .ebook_legado_engine import hidden_subprocess_kwargs as _legado_hidden_kwargs

        return _legado_hidden_kwargs(kwargs, existing_flags=existing_flags, target_fn=target_fn)
    except ImportError:
        out: dict[str, Any] = dict(kwargs or {})
        merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
        if sys.platform == "win32":
            import subprocess as _sp

            merged |= int(getattr(_sp, "CREATE_NO_WINDOW", WIN32_CREATE_NO_WINDOW))
            out["creationflags"] = merged
            si_cls = getattr(_sp, "STARTUPINFO", None)
            if callable(si_cls):
                si = out.get("startupinfo") or si_cls()
                si.dwFlags = int(getattr(si, "dwFlags", 0) or 0) | int(getattr(_sp, "STARTF_USESHOWWINDOW", 1))
                si.wShowWindow = int(getattr(_sp, "SW_HIDE", 0))
                out["startupinfo"] = si
            out.setdefault("stdin", _sp.DEVNULL)
        elif merged:
            out["creationflags"] = merged
        return out


def _estimate_chapter_bytes(node: ChapterNode) -> int:
    total = 256
    total += len(node.title or "") * 2
    total += len(node.content_text or "") * 2
    total += len(node.content_html or "") * 2
    if node.blocks:
        total += sum(len(getattr(b, "text", "") or "") * 2 + 64 for b in node.blocks)
    return max(256, total)


def _coerce_cancel_fn(cancel: Callable[[], bool] | threading.Event | Any | None) -> Callable[[], bool] | None:
    if cancel is None:
        return None
    if callable(cancel):
        return lambda: bool(cancel())
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return lambda: bool(is_set())
    return None


def _check_cancel(cancel: Callable[[], bool] | threading.Event | Any | None) -> None:
    fn = _coerce_cancel_fn(cancel)
    if fn is not None and fn():
        raise EbookStreamCancelled("电子书任务已取消")


def _accepts_kwarg(fn: Any, kw_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kw_name:
            return True
    return False


def _call_fetch_chapter(
    engine: Any,
    url: str,
    *,
    index: int,
    title: str,
    cancel: Callable[[], bool] | None = None,
    timeout: float | None = None,
) -> ChapterNode | None:
    fn = engine.fetch_chapter_content
    kwargs: dict[str, Any] = {
        "index": index,
        "title": title,
        "cancel": cancel,
    }
    if timeout is not None and _accepts_kwarg(fn, "timeout"):
        kwargs["timeout"] = timeout
    return fn(url, **kwargs)


def _is_global_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
    )


def validate_public_http_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate that ``url`` is an anonymous public HTTP/HTTPS URL with global DNS IPs."""
    if not isinstance(url, str):
        raise ValueError("网络地址无效")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 8192 or any(ord(ch) < 33 for ch in cleaned):
        raise ValueError("网络地址格式无效")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("网络地址解析失败") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("仅支持公开 HTTP/HTTPS 地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("不支持携带凭据的网络地址")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("网络地址端口无效")

    hostname = parsed.hostname.strip().lower().rstrip(".")
    if not hostname or hostname in _BLOCKED_HOSTS or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
        raise ValueError("不允许访问本地或内网主机地址")

    try:
        literal_ip = ipaddress.ip_address(hostname.split("%", 1)[0])
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_global_ip(literal_ip):
            raise ValueError("不允许访问私有或保留网段地址")
        return cleaned

    if resolve_dns:
        try:
            from . import ebook_legado_engine as _legado_mod
        except ImportError:
            _legado_mod = None  # type: ignore[assignment]
        if _legado_mod is not None and hasattr(_legado_mod, "validate_public_http_url"):
            cleaned = _legado_mod.validate_public_http_url(cleaned)

        target_port = port or (443 if scheme == "https" else 80)
        try:
            addr_infos = socket.getaddrinfo(hostname, target_port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"域名解析失败: {hostname}") from exc
        if not addr_infos:
            raise ValueError(f"域名无可用公网地址: {hostname}")
        for info in addr_infos:
            raw_ip = str(info[4][0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(raw_ip)
            except ValueError as exc:
                raise ValueError("解析到的 IP 地址无效") from exc
            if not _is_global_ip(resolved_ip):
                raise ValueError("域名解析命中非公网地址，已拒绝连接")
    return cleaned


def _same_origin_referer(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc}/"
    return ""


def _host_key(url: str) -> str:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return (host or "default").strip().lower() or "default"


def cover_cache_dir(custom_dir: Path | None = None) -> Path:
    """Return ``settings.cache_dir() / 'ebook_covers'``, creating it if needed."""
    target = Path(custom_dir) if custom_dir is not None else settings.cache_dir() / "ebook_covers"
    target.mkdir(parents=True, exist_ok=True)
    return target


def ebook_temp_cache_dir(custom_dir: Path | None = None) -> Path:
    """Return ``settings.cache_dir() / 'ebook_cache'``, creating it if needed."""
    target = Path(custom_dir) if custom_dir is not None else settings.cache_dir() / "ebook_cache"
    target.mkdir(parents=True, exist_ok=True)
    return target


def chapter_cache_dir(book_id: str, *, cache_dir: Path | None = None, create: bool = False) -> Path:
    """Return per-book chapter body disk cache directory under ``ebook_cache/chapters``."""
    base = Path(cache_dir) if cache_dir is not None else settings.cache_dir() / "ebook_cache"
    book_key = hashlib.sha256(str(book_id or "").encode("utf-8", errors="surrogatepass")).hexdigest()[:24]
    target = base / "chapters" / book_key
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def chapter_cache_path(book_id: str, chapter_index: int, *, cache_dir: Path | None = None) -> Path:
    """Build deterministic disk cache path for a chapter body JSON file."""
    return chapter_cache_dir(book_id, cache_dir=cache_dir, create=False) / f"ch_{max(0, int(chapter_index)):05d}.json"


def cover_cache_filename(key: str) -> str:
    """Build deterministic ``sha256(key)[:24].img`` cache filename."""
    digest = hashlib.sha256(key.encode("utf-8", errors="surrogatepass")).hexdigest()[:24]
    return f"{digest}.img"


def detect_image_mime(data: bytes) -> str:
    """Detect supported cover magic bytes (JPEG, PNG, WebP, GIF)."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 6:
        return ""
    head = bytes(data[:16])
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\x89PNG"):
        return "image/png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return ""


def is_valid_cover_bytes(data: bytes, *, min_bytes: int = COVER_MIN_BYTES) -> bool:
    """Verify image magic bytes (JPEG, PNG, WebP, GIF) and minimum payload size."""
    if not isinstance(data, (bytes, bytearray)):
        return False
    if len(data) < min_bytes or len(data) > MAX_COVER_BYTES:
        return False
    return bool(detect_image_mime(bytes(data[:16])))


def is_placeholder_cover_url(url: str) -> bool:
    """Return True if ``url`` is empty or points to a generic placeholder image."""
    if not isinstance(url, str):
        return True
    cleaned = url.strip()
    if not cleaned:
        return True
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return True
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return True
    path_lower = parsed.path.strip().lower()
    if path_lower.endswith(("nocover.jpg", "default.jpg", "nopic.gif")):
        return True
    return bool(_PLACEHOLDER_COVER_RE.search(path_lower))


def _atomic_write_bytes(target: Path, data: bytes) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            durable._sync(fh.fileno())
        durable._replace(tmp_path, target, durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _invoke_fetch_fn(
    fetch_fn: Callable[..., Any],
    url: str,
    headers: dict[str, str],
    timeout: float,
    proxy: str | None,
) -> tuple[int, str, bytes, Mapping[str, str]]:
    """Invoke an injected ``fetch_fn`` supporting both 6-arg Legado and 1-arg test callables."""
    try:
        sig = inspect.signature(fetch_fn)
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
    except (TypeError, ValueError):
        accepts_varargs = True
        pos_count = 6

    if accepts_varargs or pos_count >= 6:
        raw_res = fetch_fn(url, "GET", headers, None, timeout, proxy)
    elif pos_count == 2:
        raw_res = fetch_fn(url, headers)
    else:
        raw_res = fetch_fn(url)

    if isinstance(raw_res, (bytes, bytearray)):
        return 200, url, bytes(raw_res), {}
    if isinstance(raw_res, tuple) and len(raw_res) == 4:
        status, final_url, body, resp_headers = raw_res
        return int(status), str(final_url or url), bytes(body or b""), resp_headers or {}
    raise ValueError("自定义 fetch_fn 返回值格式无效")


def _fetch_http_bytes(
    url: str,
    *,
    referer: str = "",
    proxy: str | None = None,
    max_bytes: int = MAX_COVER_BYTES,
    fetch_fn: Callable[..., Any] | None = None,
    cancel: Callable[[], bool] | None = None,
    timeout: float = 10.0,
) -> bytes:
    """Public-IP-validated HTTP/HTTPS GET with manual redirect verification and size cap."""
    _check_cancel(cancel)
    current_url = validate_public_http_url(url, resolve_dns=(fetch_fn is None))
    eff_referer = referer.strip() or _same_origin_referer(current_url)
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if eff_referer:
        headers["Referer"] = eff_referer

    if fetch_fn is not None:
        for _ in range(MAX_REDIRECT_HOPS + 1):
            _check_cancel(cancel)
            status, _final, body, resp_headers = _invoke_fetch_fn(
                fetch_fn, current_url, dict(headers), timeout, proxy
            )
            if status in (301, 302, 303, 307, 308):
                loc = ""
                for k, v in resp_headers.items():
                    if k.lower() == "location":
                        loc = str(v).strip()
                        break
                if not loc:
                    return b""
                current_url = validate_public_http_url(
                    urljoin(current_url, loc), resolve_dns=False
                )
                continue
            if status != 200 or len(body) > max_bytes:
                return b""
            return body
        return b""

    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        from .ebook_legado_engine import get_pooled_http_session as _get_pooled_sess
    except ImportError:
        _get_pooled_sess = None  # type: ignore[assignment]

    for _ in range(MAX_REDIRECT_HOPS + 1):
        _check_cancel(cancel)
        current_url = validate_public_http_url(current_url, resolve_dns=True)
        sess = _get_pooled_sess(current_url, proxy=proxy) if _get_pooled_sess is not None else None
        owns_sess = sess is None
        if sess is None:
            sess = requests.Session()
            sess.trust_env = False
        try:
            with sess.get(
                current_url,
                headers=headers,
                proxies=proxies,
                timeout=timeout,
                stream=True,
                allow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("Location") or "").strip()
                    if not loc:
                        return b""
                    current_url = urljoin(current_url, loc)
                    continue
                if resp.status_code != 200:
                    return b""
                cl_raw = (resp.headers.get("Content-Length") or "").strip()
                if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                    return b""
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=STREAM_CHUNK_BYTES):
                    _check_cancel(cancel)
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        return b""
                    chunks.append(chunk)
                return b"".join(chunks)
        finally:
            if owns_sess:
                sess.close()
    return b""


def _coerce_cover_meta(meta: BookMetadata | Mapping[str, Any]) -> BookMetadata:
    if isinstance(meta, BookMetadata):
        return meta
    if isinstance(meta, Mapping):
        raw_authors = meta.get("authors")
        if raw_authors is None:
            single = str(meta.get("author") or meta.get("primary_author") or "").strip()
            authors: tuple[str, ...] = (single,) if single else ()
        elif isinstance(raw_authors, str):
            authors = (raw_authors.strip(),) if raw_authors.strip() else ()
        else:
            authors = tuple(str(a).strip() for a in raw_authors if a and str(a).strip())
        raw_bytes = meta.get("cover_bytes") or b""
        return BookMetadata(
            title=str(meta.get("title") or "").strip(),
            authors=authors,
            book_id=str(meta.get("book_id") or "").strip(),
            category=str(meta.get("category") or meta.get("kind") or "").strip(),
            description=str(meta.get("description") or meta.get("intro") or "").strip(),
            source_id=str(meta.get("source_id") or "").strip(),
            source_name=str(meta.get("source_name") or "").strip(),
            source_url=str(meta.get("source_url") or meta.get("book_url") or "").strip(),
            cover_url=str(meta.get("cover_url") or "").strip(),
            cover_bytes=bytes(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else b"",
        )
    raise TypeError("meta 必须为 BookMetadata 或字典")


def _record_cover_in_store(store: Any | None, book_id: str, cache_path: Path, size_bytes: int) -> None:
    if store is None:
        return
    try:
        if hasattr(store, "record_cache_entry"):
            store.record_cache_entry(
                f"cover:{cache_path.stem}",
                str(cache_path),
                size_bytes,
                book_id=book_id,
            )
        if book_id and hasattr(store, "get_book") and hasattr(store, "set_book_cover_path"):
            if store.get_book(book_id) is not None:
                store.set_book_cover_path(book_id, str(cache_path))
    except Exception as exc:
        _log.debug("记录封面缓存信息失败: %s", exc)


def _invoke_fallback_cover_finder(
    finder: Callable[..., Any],
    title: str,
    primary_author: str,
    meta: BookMetadata,
) -> Any:
    try:
        sig = inspect.signature(finder)
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
    except (TypeError, ValueError):
        accepts_varargs = True
        pos_count = 2

    if accepts_varargs or pos_count >= 2:
        return finder(title, primary_author)
    if pos_count == 1:
        return finder(meta)
    return finder()


def resolve_and_cache_cover(
    meta: BookMetadata | Mapping[str, Any],
    *,
    engine: LegadoSourceEngine | Any | None = None,
    fallback_cover_finder: Callable[..., Any] | None = None,
    store: EbookStore | Any | None = None,
    referer: str = "",
    proxy: str | None = None,
    fetch_fn: Callable[..., Any] | None = None,
    cache_dir: Path | None = None,
    cancel: Callable[[], bool] | None = None,
    timeout: float = 10.0,
) -> Path | None:
    """Resolve book cover via 3-stage pipeline and persist into ``ebook_covers`` cache.

    Stage A: Use ``meta.cover_bytes`` directly when already populated (``len >= 600``).
    Stage B: Fetch ``meta.cover_url`` (rejecting placeholder URLs and verifying image magic bytes).
    Stage C: Query ``fallback_cover_finder(title, primary_author)`` for cross-source enrichment.
    Returns cached ``Path`` (``sha256(key)[:24].img``) or ``None`` when no real cover is available.
    """
    _check_cancel(cancel)
    info = _coerce_cover_meta(meta)
    target_dir = cover_cache_dir(cache_dir)
    book_id = (info.book_id or "").strip()

    # Stage A: Embedded cover bytes already present on BookMetadata
    if info.cover_bytes and len(info.cover_bytes) >= COVER_MIN_BYTES:
        if info.cover_url and not is_placeholder_cover_url(info.cover_url):
            key_a = f"url:{info.cover_url.strip()}"
        elif book_id:
            key_a = f"book:{book_id}"
        else:
            digest = hashlib.sha256(info.cover_bytes).hexdigest()[:32]
            key_a = f"bytes:{digest}"
        path_a = target_dir / cover_cache_filename(key_a)
        _atomic_write_bytes(path_a, bytes(info.cover_bytes))
        _record_cover_in_store(store, book_id, path_a, len(info.cover_bytes))
        return path_a

    # Stage B: Fetch from primary cover_url
    cover_url = (info.cover_url or "").strip()
    if cover_url and not is_placeholder_cover_url(cover_url):
        key_b = f"url:{cover_url}"
        path_b = target_dir / cover_cache_filename(key_b)
        if path_b.is_file():
            try:
                cached_raw = path_b.read_bytes()
                if is_valid_cover_bytes(cached_raw):
                    _record_cover_in_store(store, book_id, path_b, len(cached_raw))
                    return path_b
            except OSError:
                pass

        _check_cancel(cancel)
        eff_referer = referer.strip() or _same_origin_referer(cover_url) or _same_origin_referer(info.source_url)
        fetched_b = b""
        try:
            if engine is not None and hasattr(engine, "fetch_cover_bytes") and fetch_fn is None:
                fetched_b = bytes(
                    engine.fetch_cover_bytes(
                        cover_url,
                        referer=eff_referer,
                        cancel=cancel,
                        timeout=timeout,
                    )
                    or b""
                )
            else:
                fetched_b = _fetch_http_bytes(
                    cover_url,
                    referer=eff_referer,
                    proxy=proxy,
                    max_bytes=MAX_COVER_BYTES,
                    fetch_fn=fetch_fn,
                    cancel=cancel,
                    timeout=timeout,
                )
        except EbookStreamCancelled:
            raise
        except Exception as exc:
            if cancel is not None and cancel():
                raise EbookStreamCancelled("电子书封面获取已取消") from exc
            _log.debug("主书源封面获取失败 (%s): %s", info.title, exc)
            fetched_b = b""

        if is_valid_cover_bytes(fetched_b):
            _atomic_write_bytes(path_b, fetched_b)
            _record_cover_in_store(store, book_id, path_b, len(fetched_b))
            return path_b

    # Stage C: Cross-source cover enrichment via fallback_cover_finder
    if fallback_cover_finder is None:
        return None

    _check_cancel(cancel)
    title = (info.title or "").strip()
    primary_author = info.primary_author.strip()
    fb_identity_key = f"fallback:{title.lower()}|{primary_author.lower()}"
    fb_cached_path = target_dir / cover_cache_filename(fb_identity_key)
    if title and fb_cached_path.is_file():
        try:
            existing_fb = fb_cached_path.read_bytes()
            if is_valid_cover_bytes(existing_fb):
                _record_cover_in_store(store, book_id, fb_cached_path, len(existing_fb))
                return fb_cached_path
        except OSError:
            pass

    try:
        candidate = _invoke_fallback_cover_finder(
            fallback_cover_finder, title, primary_author, info
        )
    except EbookStreamCancelled:
        raise
    except Exception as exc:
        if cancel is not None and cancel():
            raise EbookStreamCancelled("电子书封面补全已取消") from exc
        _log.debug("跨源封面查询失败 (%s): %s", title, exc)
        return None

    if not candidate:
        return None

    fb_referer = ""
    fb_bytes = b""
    fb_url = ""

    if isinstance(candidate, tuple) and len(candidate) >= 2:
        first, second = candidate[0], str(candidate[1] or "")
        fb_referer = second
        candidate = first

    if isinstance(candidate, Mapping):
        raw_cb = candidate.get("cover_bytes")
        if isinstance(raw_cb, (bytes, bytearray)):
            fb_bytes = bytes(raw_cb)
        fb_url = str(candidate.get("cover_url") or candidate.get("url") or "").strip()
        fb_referer = str(candidate.get("referer") or fb_referer).strip()
    elif isinstance(candidate, (bytes, bytearray)):
        fb_bytes = bytes(candidate)
    elif isinstance(candidate, Path):
        try:
            if candidate.is_file():
                fb_bytes = candidate.read_bytes()
        except OSError:
            fb_bytes = b""
    elif isinstance(candidate, str):
        fb_url = candidate.strip()

    if fb_bytes and is_valid_cover_bytes(fb_bytes):
        _atomic_write_bytes(fb_cached_path, fb_bytes)
        _record_cover_in_store(store, book_id, fb_cached_path, len(fb_bytes))
        return fb_cached_path

    if fb_url and not is_placeholder_cover_url(fb_url):
        path_c = target_dir / cover_cache_filename(f"url:{fb_url}")
        if path_c.is_file():
            try:
                existing_c = path_c.read_bytes()
                if is_valid_cover_bytes(existing_c):
                    _record_cover_in_store(store, book_id, path_c, len(existing_c))
                    return path_c
            except OSError:
                pass
        try:
            eff_fb_ref = fb_referer or _same_origin_referer(fb_url)
            fetched_c = _fetch_http_bytes(
                fb_url,
                referer=eff_fb_ref,
                proxy=proxy,
                max_bytes=MAX_COVER_BYTES,
                fetch_fn=fetch_fn,
                cancel=cancel,
                timeout=timeout,
            )
        except EbookStreamCancelled:
            raise
        except Exception as exc:
            if cancel is not None and cancel():
                raise EbookStreamCancelled("电子书封面补全已取消") from exc
            _log.debug("跨源封面下载失败 (%s): %s", fb_url, exc)
            return None

        if is_valid_cover_bytes(fetched_c):
            _atomic_write_bytes(path_c, fetched_c)
            if title and path_c != fb_cached_path:
                try:
                    _atomic_write_bytes(fb_cached_path, fetched_c)
                except OSError:
                    pass
            _record_cover_in_store(store, book_id, path_c, len(fetched_c))
            return path_c

    return None


def is_trial_or_truncated_text(text: str) -> bool:
    """Detect PUA font-obfuscated garble or paywall/trial truncation snippets."""
    if not text or not text.strip():
        return True

    try:
        from . import ebook_legado_engine as _legado_mod
    except ImportError:
        _legado_mod = None  # type: ignore[assignment]

    if _legado_mod is not None and hasattr(_legado_mod, "is_trial_or_truncated_text"):
        try:
            if _legado_mod.is_trial_or_truncated_text(text):
                return True
        except Exception:
            pass

    non_ws_chars = [ch for ch in text if not ch.isspace()]
    if not non_ws_chars:
        return True

    pua_count = sum(1 for ch in non_ws_chars if "\ue000" <= ch <= "\uf8ff")
    if pua_count >= 3 or (pua_count / len(non_ws_chars)) > 0.01:
        return True

    compact = "".join(non_ws_chars)
    tail = compact[-280:]
    for marker in _TRIAL_MARKERS:
        clean_marker = _WS_RE.sub("", marker)
        if len(compact) < 900 and clean_marker in compact:
            return True
        if clean_marker in tail:
            return True
    return False


def _parse_cn_number(raw: str) -> int | None:
    token = raw.strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    total = 0
    section = 0
    current = 0
    for ch in token:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                section = (section + current) * unit
                total += section
                section = 0
                current = 0
            else:
                if current == 0:
                    current = 1
                section += current * unit
                current = 0
        else:
            return None
    return total + section + current


def normalize_chapter_title(title: str) -> str:
    """Normalize a chapter title for cross-source TOC matching."""
    num, core, full_clean = _parse_chapter_heading(title)
    if num is not None and core:
        return f"#{num}:{core}"
    if num is not None:
        return f"#{num}"
    return full_clean


def _parse_chapter_heading(title: str) -> tuple[int | None, str, str]:
    raw = (title or "").strip()
    if not raw:
        return None, "", ""
    m_ch = _CHAPTER_PREFIX_RE.match(raw)
    if m_ch:
        num = _parse_cn_number(m_ch.group(1))
        core = _TITLE_PUNCT_RE.sub("", m_ch.group(2)).lower()
        full = _TITLE_PUNCT_RE.sub("", raw).lower()
        return num, core, full
    m_num = _LEADING_NUM_RE.match(raw)
    if m_num:
        num = int(m_num.group(1))
        core = _TITLE_PUNCT_RE.sub("", m_num.group(2)).lower()
        full = _TITLE_PUNCT_RE.sub("", raw).lower()
        return num, core, full
    cleaned = _TITLE_PUNCT_RE.sub("", raw).lower()
    return None, cleaned, cleaned


def _chapter_plain_text(node: ChapterNode | None) -> str:
    if node is None:
        return ""
    if node.content_text and node.content_text.strip():
        return node.content_text
    paragraphs = node.plain_paragraphs()
    return "\n".join(paragraphs)


def _chapter_word_count(node: ChapterNode | None) -> int:
    if node is None:
        return 0
    if node.word_count > 0:
        return node.word_count
    text = _chapter_plain_text(node)
    return len(_WS_RE.sub("", text))


def _chapter_has_content(node: ChapterNode | None) -> bool:
    if node is None:
        return False
    return bool((node.content_text and node.content_text.strip()) or (node.content_html and node.content_html.strip()))


def _check_invalid_shell(text: str, html_content: str = "") -> tuple[bool, str]:
    try:
        from . import ebook_legado_engine as _legado_mod
    except ImportError:
        _legado_mod = None  # type: ignore[assignment]

    if _legado_mod is not None and hasattr(_legado_mod, "is_invalid_chapter_content"):
        invalid, reason = _legado_mod.is_invalid_chapter_content(text, html_content)
        if invalid:
            return True, reason
    if _legado_mod is not None and hasattr(_legado_mod, "is_antibot_challenge_html") and html_content:
        if _legado_mod.is_antibot_challenge_html(html_content):
            return True, "检测到反爬或安全验证页面"

    non_ws = _WS_RE.sub("", text or "")
    if not non_ws:
        return True, "章节正文为空"
    return False, ""


def validate_chapter_body(
    node: ChapterNode | str | None,
    *,
    content_html: str = "",
) -> tuple[bool, str]:
    """Validate chapter body content before caching or trusting a cached chapter.

    Rejects empty shells, Cloudflare/anti-bot challenge HTML or interstitial text,
    HTTP error shells, and paywall/trial/PUA garble so failed fetches can retry cleanly.
    """
    if node is None:
        return False, "章节对象为空"
    if isinstance(node, ChapterNode):
        text = _chapter_plain_text(node)
        html_body = str(node.content_html or "")
    else:
        text = str(node or "")
        html_body = str(content_html or "")

    invalid_shell, reason = _check_invalid_shell(text, html_body)
    if invalid_shell:
        return False, reason
    if is_trial_or_truncated_text(text):
        return False, "章节为试读截断或乱码"
    return True, ""


def is_valid_chapter_body(
    node: ChapterNode | str | None,
    *,
    content_html: str = "",
) -> bool:
    """Return True iff ``node`` holds a valid, cache-worthy chapter body."""
    return validate_chapter_body(node, content_html=content_html)[0]


def write_chapter_disk_cache(
    book_id: str,
    chapter: ChapterNode,
    *,
    cache_dir: Path | None = None,
) -> Path | None:
    """Validate and atomically persist a chapter body JSON file via same-dir temp + ``os.replace``.

    Returns the written ``Path`` on success, or ``None`` (writing nothing) if validation fails.
    """
    bid = str(book_id or "").strip()
    if not bid or chapter is None:
        return None
    ok, _reason = validate_chapter_body(chapter)
    if not ok:
        return None

    target = chapter_cache_path(bid, chapter.index, cache_dir=cache_dir)
    payload = {
        "version": 1,
        "book_id": bid,
        "index": max(0, int(chapter.index)),
        "title": str(chapter.title or ""),
        "content_text": str(chapter.content_text or ""),
        "content_html": str(chapter.content_html or ""),
        "level": max(1, int(chapter.level or 1)),
        "source_url": str(chapter.source_url or ""),
        "href": str(chapter.href or ""),
        "word_count": _chapter_word_count(chapter),
        "cached_at": time.time(),
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _atomic_write_bytes(target, raw)


def read_chapter_disk_cache(
    book_id: str,
    chapter_index: int,
    *,
    cache_dir: Path | None = None,
) -> ChapterNode | None:
    """Load and validate a cached chapter body from disk, ignoring corrupt or poisoned files."""
    bid = str(book_id or "").strip()
    if not bid:
        return None
    target = chapter_cache_path(bid, chapter_index, cache_dir=cache_dir)
    try:
        if not target.is_file():
            return None
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(loaded, Mapping):
        return None
    if str(loaded.get("book_id") or "").strip() != bid:
        return None
    try:
        idx = int(loaded.get("index", -1))
    except (TypeError, ValueError):
        return None
    if idx != int(chapter_index):
        return None

    node = ChapterNode(
        index=idx,
        title=str(loaded.get("title") or ""),
        content_text=str(loaded.get("content_text") or ""),
        content_html=str(loaded.get("content_html") or ""),
        level=max(1, int(loaded.get("level") or 1)),
        source_url=str(loaded.get("source_url") or ""),
        href=str(loaded.get("href") or ""),
        word_count=max(0, int(loaded.get("word_count") or 0)),
    )
    if not is_valid_chapter_body(node):
        return None
    return node


class _HostPacer:
    """Thread-safe per-host semaphore and polite minimum-interval pacer."""

    def __init__(
        self,
        *,
        min_interval_s: float = DEFAULT_HOST_DELAY_S,
        max_per_host: int = 3,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._default_interval = max(0.0, float(min_interval_s))
        self._max_per_host = max(1, int(max_per_host))
        self._stop_event = stop_event or threading.Event()
        self._guard = threading.Lock()
        self._semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._rate_locks: dict[str, threading.Lock] = {}
        self._next_allowed: dict[str, float] = {}

    def _host_primitives(self, host: str) -> tuple[threading.BoundedSemaphore, threading.Lock]:
        with self._guard:
            sem = self._semaphores.get(host)
            if sem is None:
                sem = threading.BoundedSemaphore(self._max_per_host)
                self._semaphores[host] = sem
            rlock = self._rate_locks.get(host)
            if rlock is None:
                rlock = threading.Lock()
                self._rate_locks[host] = rlock
            return sem, rlock

    def touch(self, url: str) -> None:
        host = _host_key(url)
        with self._guard:
            self._next_allowed[host] = time.monotonic() + self._default_interval

    def wait_cancellable(
        self,
        duration_s: float,
        cancel: Callable[[], bool] | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if duration_s <= 0:
            _check_cancel(cancel)
            if cancel_event is not None and cancel_event.is_set():
                raise EbookStreamCancelled("电子书任务已取消")
            return
        deadline = time.monotonic() + duration_s
        while True:
            _check_cancel(cancel)
            if cancel_event is not None and cancel_event.is_set():
                raise EbookStreamCancelled("电子书任务已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if cancel_event is not None:
                if cancel_event.wait(timeout=min(remaining, 0.02)):
                    raise EbookStreamCancelled("电子书任务已取消")
                if self._stop_event.is_set():
                    _check_cancel(cancel)
                    return
            elif self._stop_event.wait(timeout=min(remaining, 0.05)):
                _check_cancel(cancel)
                return

    @contextmanager
    def slot(
        self,
        url: str,
        *,
        pace: bool = True,
        interval_s: float | None = None,
        cancel: Callable[[], bool] | None = None,
        cancel_event: threading.Event | None = None,
    ):
        host = _host_key(url)
        sem, rlock = self._host_primitives(host)
        while not sem.acquire(timeout=0.02 if cancel_event is not None else 0.05):
            _check_cancel(cancel)
            if cancel_event is not None and cancel_event.is_set():
                raise EbookStreamCancelled("电子书任务已取消")
            if self._stop_event.is_set():
                _check_cancel(cancel)
                break
        else:
            try:
                eff_interval = self._default_interval if interval_s is None else max(0.0, float(interval_s))
                if pace and eff_interval > 0:
                    with rlock:
                        now = time.monotonic()
                        target = self._next_allowed.get(host, 0.0)
                        wait_s = max(0.0, target - now)
                        self._next_allowed[host] = max(now, target) + eff_interval
                    if wait_s > 0:
                        self.wait_cancellable(wait_s, cancel=cancel, cancel_event=cancel_event)
                else:
                    with rlock:
                        self._next_allowed[host] = time.monotonic() + eff_interval
                _check_cancel(cancel)
                if cancel_event is not None and cancel_event.is_set():
                    raise EbookStreamCancelled("电子书任务已取消")
                yield
            finally:
                sem.release()
            return

        # Reached only if stop_event tripped before semaphore acquire completed.
        _check_cancel(cancel)
        raise EbookStreamCancelled("电子书连接池已关闭")


class EbookStreamSession:
    """Online streaming chapter session with bounded LRU memory prefetch and cross-source healing."""

    def __init__(
        self,
        engine: LegadoSourceEngine | Any,
        toc: Sequence[LegadoChapterRef | Any],
        metadata: BookMetadata | None = None,
        store: EbookStore | Any | None = None,
        *,
        meta: BookMetadata | None = None,
        alternative_engines_fn: Callable[
            [], Sequence[tuple[LegadoSourceEngine | Any, Sequence[LegadoChapterRef | Any]]]
        ]
        | None = None,
        fallback_cover_finder: Callable[..., Any] | None = None,
        host_delay_s: float = DEFAULT_HOST_DELAY_S,
        chapter_cache_root: Path | None = None,
        memory_cache_capacity: int = DEFAULT_MEMORY_CACHE_CAPACITY,
        memory_cache_max_bytes: int = DEFAULT_MEMORY_CACHE_MAX_BYTES,
    ) -> None:
        resolved_meta = metadata if metadata is not None else meta
        if resolved_meta is None:
            raise ValueError("EbookStreamSession 需要提供 BookMetadata")
        if store is None:
            raise ValueError("EbookStreamSession 需要提供 EbookStore")

        self.engine = engine
        self.toc: list[Any] = list(toc)
        self.metadata: BookMetadata = resolved_meta
        self.store = store
        self._alternative_engines_fn = alternative_engines_fn
        self._fallback_cover_finder = fallback_cover_finder
        self._host_delay_s = max(0.0, float(host_delay_s))
        self._chapter_cache_root: Path | None = Path(chapter_cache_root) if chapter_cache_root is not None else None
        self._memory_cache_capacity: int = max(1, int(memory_cache_capacity))
        self._memory_cache_max_bytes: int = max(1024, int(memory_cache_max_bytes))

        self._lock = threading.RLock()
        self._alt_lock = threading.Lock()
        self._alt_sources_cache: list[tuple[Any, list[Any]]] | None = None
        self._primary_fail_streak: int = 0
        self._preferred_alt_pair: tuple[Any, list[Any]] | None = None
        self._book_id: str = ""
        self._registered: bool = False
        self._generation_id: int = 0
        self._prefetch_generation: int = 0
        self._prefetch_cancel_event: threading.Event = threading.Event()
        self._closed: bool = False
        self._stop_event = threading.Event()
        self._prefetch_threads: list[threading.Thread] = []
        self._prefetch_inflight: dict[int, int] = {}
        self._memory_cache: OrderedDict[int, ChapterNode] = OrderedDict()
        self._memory_cache_sizes: dict[int, int] = {}
        self._memory_cache_bytes: int = 0
        self._pacer = _HostPacer(
            min_interval_s=self._host_delay_s,
            max_per_host=3,
            stop_event=self._stop_event,
        )

    @property
    def meta(self) -> BookMetadata:
        return self.metadata

    @property
    def total_chapters(self) -> int:
        return len(self.toc)

    @property
    def generation_id(self) -> int:
        return self._generation_id

    @property
    def prefetch_generation(self) -> int:
        return self._prefetch_generation

    @property
    def memory_cache_capacity(self) -> int:
        return self._memory_cache_capacity

    @property
    def memory_cache_max_bytes(self) -> int:
        return self._memory_cache_max_bytes

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def book_id(self) -> str:
        return self._book_id or self.ensure_registered()

    def _put_memory_cache_locked(self, index: int, node: ChapterNode) -> bool:
        if self._closed or node is None or not is_valid_chapter_body(node):
            return False
        idx = int(index)
        new_bytes = _estimate_chapter_bytes(node)
        if idx in self._memory_cache:
            old_bytes = self._memory_cache_sizes.get(idx, 0)
            self._memory_cache_bytes = max(0, self._memory_cache_bytes - old_bytes)
            self._memory_cache[idx] = node
            self._memory_cache.move_to_end(idx)
        else:
            self._memory_cache[idx] = node
        self._memory_cache_sizes[idx] = new_bytes
        self._memory_cache_bytes += new_bytes

        while len(self._memory_cache) > self._memory_cache_capacity or (
            len(self._memory_cache) > 1 and self._memory_cache_bytes > self._memory_cache_max_bytes
        ):
            evicted_idx, _ = self._memory_cache.popitem(last=False)
            evicted_bytes = self._memory_cache_sizes.pop(evicted_idx, 0)
            self._memory_cache_bytes = max(0, self._memory_cache_bytes - evicted_bytes)
        return True

    def get_cached_chapter(self, index: int) -> ChapterNode | None:
        """Return a valid chapter from the bounded in-memory LRU cache (updating recency), or None."""
        idx = int(index)
        with self._lock:
            node = self._memory_cache.get(idx)
            if node is None:
                return None
            if not is_valid_chapter_body(node):
                self._memory_cache.pop(idx, None)
                evicted_bytes = self._memory_cache_sizes.pop(idx, 0)
                self._memory_cache_bytes = max(0, self._memory_cache_bytes - evicted_bytes)
                return None
            self._memory_cache.move_to_end(idx)
            return node

    def peek_cached_chapter(self, index: int) -> ChapterNode | None:
        """Inspect whether chapter ``index`` is currently hot in the bounded in-memory LRU cache."""
        idx = int(index)
        with self._lock:
            node = self._memory_cache.get(idx)
            if node is None or not is_valid_chapter_body(node):
                return None
            return node

    def memory_cache_indices(self) -> list[int]:
        """Return chapter indices currently held in the bounded LRU cache (oldest -> newest)."""
        with self._lock:
            return list(self._memory_cache.keys())

    def memory_cache_size(self) -> int:
        """Return current number of chapters stored in the bounded in-memory LRU cache."""
        with self._lock:
            return len(self._memory_cache)

    def memory_cache_bytes(self) -> int:
        """Return estimated memory footprint in bytes of the bounded in-memory LRU cache."""
        with self._lock:
            return self._memory_cache_bytes

    def clear_memory_cache(self) -> None:
        """Release all chapter bodies from the bounded in-memory LRU cache."""
        with self._lock:
            self._memory_cache.clear()
            self._memory_cache_sizes.clear()
            self._memory_cache_bytes = 0

    def _cancel_prefetch_locked(self) -> int:
        self._prefetch_generation += 1
        self._prefetch_cancel_event.set()
        self._prefetch_cancel_event = threading.Event()
        self._prefetch_inflight.clear()
        return self._prefetch_generation

    def cancel_prefetch(self) -> int:
        """Immediately cancel any active background prefetch workers and return the new prefetch generation."""
        with self._lock:
            return self._cancel_prefetch_locked()

    def __enter__(self) -> EbookStreamSession:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def ensure_registered(self) -> str:
        """Register or upsert ``BookMetadata`` in ``EbookStore`` and return ``book_id``."""
        with self._lock:
            if self._registered and self._book_id:
                return self._book_id

            candidate_id = self.metadata.stable_book_id()
            status = "ready"
            if hasattr(self.store, "get_book"):
                try:
                    existing = self.store.get_book(candidate_id)
                    if isinstance(existing, Mapping) and existing.get("status") == "offline":
                        status = "offline"
                except Exception:
                    pass

            book_id = str(
                self.store.upsert_book(
                    self.metadata,
                    source_type="online",
                    format_name="stream",
                    total_chapters=len(self.toc),
                    status=status,
                )
            )
            self._book_id = book_id
            self._registered = True
            if self.metadata.book_id != book_id:
                self.metadata = replace(self.metadata, book_id=book_id)
            return book_id

    def _needs_healing(self, node: ChapterNode | None) -> bool:
        if node is None or not _chapter_has_content(node):
            return True
        ok, _reason = validate_chapter_body(node)
        if not ok:
            return True
        if len(self.toc) > NOVEL_TOC_THRESHOLD:
            wc = _chapter_word_count(node)
            if wc < MIN_NOVEL_CHAPTER_WORDS:
                body = _chapter_plain_text(node)
                if not is_trial_or_truncated_text(body):
                    node_title = str(getattr(node, "title", "") or "").strip()
                    toc_title = ""
                    idx = getattr(node, "index", -1)
                    if isinstance(idx, int) and 0 <= idx < len(self.toc):
                        toc_title = str(getattr(self.toc[idx], "title", "") or "").strip()
                    is_short_intro = (
                        idx == 0
                        or bool(_PROLOGUE_TITLE_RE.search(node_title))
                        or bool(_PROLOGUE_TITLE_RE.search(toc_title))
                    )
                    if is_short_intro and wc >= MIN_PROLOGUE_CHAPTER_WORDS:
                        return False
                return True
        return False

    def _persist_chapter(self, book_id: str, node: ChapterNode) -> bool:
        ok, reason = validate_chapter_body(node)
        if not ok:
            _log.debug("拒绝持久化无效章节 (%s #%d): %s", book_id, getattr(node, "index", -1), reason)
            return False
        try:
            write_chapter_disk_cache(book_id, node, cache_dir=self._chapter_cache_root)
        except OSError as exc:
            _log.debug("原子写入章节磁盘缓存失败 (%s #%d): %s", book_id, node.index, exc)
        self.store.save_single_chapter(book_id, node)
        return True

    def _persist_chapter_batch(self, book_id: str, nodes: Sequence[ChapterNode]) -> list[ChapterNode]:
        valid_nodes: list[ChapterNode] = []
        for node in nodes:
            if not is_valid_chapter_body(node):
                continue
            try:
                write_chapter_disk_cache(book_id, node, cache_dir=self._chapter_cache_root)
            except OSError as exc:
                _log.debug("批量原子写入章节磁盘缓存失败 (%s #%d): %s", book_id, node.index, exc)
            valid_nodes.append(node)
        if valid_nodes:
            self.store.save_chapters(book_id, valid_nodes)
        return valid_nodes

    def _get_alternative_sources(self) -> list[tuple[Any, list[Any]]]:
        if self._alternative_engines_fn is None:
            return []
        with self._alt_lock:
            if self._alt_sources_cache is not None:
                return self._alt_sources_cache
            try:
                raw_pairs = self._alternative_engines_fn() or ()
                resolved: list[tuple[Any, list[Any]]] = []
                for pair in raw_pairs:
                    if not isinstance(pair, (tuple, list)) or len(pair) < 2:
                        continue
                    alt_eng, alt_toc = pair[0], list(pair[1] or ())
                    if alt_eng is not None and alt_toc:
                        resolved.append((alt_eng, alt_toc))
                self._alt_sources_cache = resolved
            except Exception as exc:
                _log.debug("加载备用书源目录失败: %s", exc)
                self._alt_sources_cache = []
            return self._alt_sources_cache

    def _match_alternative_chapters(self, index: int, target_title: str, alt_toc: list[Any]) -> list[Any]:
        """Return ordered candidate ``LegadoChapterRef``s from ``alt_toc`` matching ``index`` or title."""
        if not alt_toc:
            return []
        target_num, target_core, target_full = _parse_chapter_heading(target_title)
        target_norm = normalize_chapter_title(target_title)
        radius = max(15, len(self.toc) // 10)

        exact_norm_hits: list[tuple[int, Any]] = []
        num_core_hits: list[tuple[int, Any]] = []
        core_only_hits: list[tuple[int, Any]] = []
        num_only_hits: list[tuple[int, Any]] = []

        for pos, ref in enumerate(alt_toc):
            alt_title = str(getattr(ref, "title", "") or "")
            if not alt_title:
                continue
            dist = abs(pos - index)
            if target_norm and normalize_chapter_title(alt_title) == target_norm:
                exact_norm_hits.append((dist, ref))
                continue
            alt_num, alt_core, alt_full = _parse_chapter_heading(alt_title)
            if target_full and alt_full == target_full:
                exact_norm_hits.append((dist, ref))
            elif (
                target_num is not None
                and alt_num == target_num
                and target_core
                and alt_core
                and (target_core == alt_core or target_core in alt_core or alt_core in target_core)
            ):
                num_core_hits.append((dist, ref))
            elif len(target_core) >= 2 and alt_core == target_core and dist <= radius:
                core_only_hits.append((dist, ref))
            elif target_num is not None and alt_num == target_num and dist <= 10:
                num_only_hits.append((dist, ref))

        candidates: list[Any] = []
        seen_urls: set[str] = set()

        def _push(items: list[tuple[int, Any]]) -> None:
            for _, item in sorted(items, key=lambda pair: pair[0]):
                u = str(getattr(item, "url", "") or id(item))
                if u not in seen_urls:
                    seen_urls.add(u)
                    candidates.append(item)

        _push(exact_norm_hits)
        _push(num_core_hits)
        _push(core_only_hits)
        if 0 <= index < len(alt_toc):
            idx_ref = alt_toc[index]
            u_idx = str(getattr(idx_ref, "url", "") or id(idx_ref))
            if u_idx not in seen_urls:
                seen_urls.add(u_idx)
                candidates.append(idx_ref)
        _push(num_only_hits)
        return candidates[:2]

    def _normalize_fetched_node(self, node: ChapterNode, index: int, default_title: str, url: str) -> ChapterNode:
        final_title = (default_title or node.title or f"第{index + 1}章").strip()
        final_url = (node.source_url or url or "").strip()
        if node.index != index or node.title != final_title or node.source_url != final_url:
            return ChapterNode(
                index=index,
                title=final_title,
                content_text=node.content_text,
                content_html=node.content_html,
                level=node.level,
                source_url=final_url,
                href=node.href,
                word_count=0,
                blocks=list(node.blocks),
            )
        return node

    def _live_primary_timeout(self) -> float | None:
        if getattr(self.engine, "_fetch_fn", None) is None and not os.environ.get("PYTEST_CURRENT_TEST"):
            return LIVE_PRIMARY_CHAPTER_TIMEOUT_S
        return None

    def _try_single_alt_source(
        self,
        alt_engine: Any,
        candidates: list[Any],
        *,
        index: int,
        ch_title: str,
        pace: bool,
        pace_interval_s: float | None,
        cancel: Callable[[], bool] | None,
        cancel_event: threading.Event | None,
        timeout: float | None,
    ) -> ChapterNode | None:
        local_best: ChapterNode | None = None
        local_best_wc = -1
        for alt_ref in candidates:
            _check_cancel(cancel)
            if cancel_event is not None and cancel_event.is_set():
                raise EbookStreamCancelled("电子书跨源修复已取消")
            alt_url = str(getattr(alt_ref, "url", "") or "").strip()
            if not alt_url:
                continue
            try:
                with self._pacer.slot(
                    alt_url,
                    pace=pace,
                    interval_s=pace_interval_s,
                    cancel=cancel,
                    cancel_event=cancel_event,
                ):
                    alt_fetched = _call_fetch_chapter(
                        alt_engine,
                        alt_url,
                        index=index,
                        title=ch_title,
                        cancel=cancel,
                        timeout=timeout,
                    )
                if alt_fetched is not None:
                    healed = self._normalize_fetched_node(alt_fetched, index, ch_title, alt_url)
                    if not _chapter_has_content(healed):
                        continue
                    valid_ok, _ = validate_chapter_body(healed)
                    if not valid_ok:
                        continue
                    if not self._needs_healing(healed):
                        return healed
                    wc = _chapter_word_count(healed)
                    if wc > local_best_wc:
                        local_best_wc = wc
                        local_best = healed
            except EbookStreamCancelled:
                raise
            except Exception as exc:
                if (cancel is not None and cancel()) or (cancel_event is not None and cancel_event.is_set()):
                    raise EbookStreamCancelled("电子书跨源修复已取消") from exc
                _log.debug("备用书源章节修复尝试失败 (%s): %s", ch_title, exc)
        return local_best

    def _race_alt_sources(
        self,
        matched_pairs: list[tuple[Any, list[Any], list[Any]]],
        *,
        index: int,
        ch_title: str,
        pace: bool,
        pace_interval_s: float | None,
        cancel: Callable[[], bool] | None,
        cancel_event: threading.Event | None,
        consider_candidate: Callable[[ChapterNode | None], bool],
    ) -> tuple[ChapterNode | None, tuple[Any, list[Any]] | None]:
        race_cancel_ev = threading.Event()

        def _race_cancelled() -> bool:
            return (
                race_cancel_ev.is_set()
                or self._closed
                or self._stop_event.is_set()
                or (cancel_event is not None and cancel_event.is_set())
                or (cancel is not None and bool(cancel()))
            )

        def _worker(
            alt_engine: Any,
            alt_toc: list[Any],
            candidates: list[Any],
        ) -> tuple[ChapterNode | None, tuple[Any, list[Any]]]:
            try:
                node = self._try_single_alt_source(
                    alt_engine,
                    candidates,
                    index=index,
                    ch_title=ch_title,
                    pace=pace,
                    pace_interval_s=pace_interval_s,
                    cancel=_race_cancelled,
                    cancel_event=race_cancel_ev,
                    timeout=ALT_HEAL_TIMEOUT_S,
                )
            except EbookStreamCancelled:
                return None, (alt_engine, alt_toc)
            return node, (alt_engine, alt_toc)

        worker_count = max(1, min(ALT_HEAL_MAX_WORKERS, len(matched_pairs)))
        executor = ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="ebook-heal")
        try:
            pending = {
                executor.submit(_worker, alt_eng, alt_toc, cands)
                for alt_eng, alt_toc, cands in matched_pairs
            }
            deadline = time.monotonic() + ALT_HEAL_TIMEOUT_S
            while pending:
                _check_cancel(cancel)
                if cancel_event is not None and cancel_event.is_set():
                    raise EbookStreamCancelled("电子书跨源修复已取消")
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                done, pending = wait(
                    pending,
                    timeout=min(remaining, 0.1),
                    return_when=FIRST_COMPLETED,
                )
                for fut in done:
                    try:
                        healed_node, pair = fut.result()
                    except EbookStreamCancelled:
                        continue
                    except Exception as exc:
                        _log.debug("备用书源并发修复失败 (%s): %s", ch_title, exc)
                        continue
                    if healed_node is not None and consider_candidate(healed_node):
                        return healed_node, pair
        finally:
            race_cancel_ev.set()
            executor.shutdown(wait=False, cancel_futures=True)
        return None, None

    def _fetch_and_heal_chapter(
        self,
        index: int,
        *,
        retries: int = 0,
        pace: bool = False,
        pace_interval_s: float | None = None,
        cancel: Callable[[], bool] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ChapterNode:
        ref = self.toc[index]
        ch_url = str(getattr(ref, "url", "") or "")
        ch_title = str(getattr(ref, "title", "") or f"第{index + 1}章")

        primary_error: Exception | None = None
        invalid_reason: str = ""
        best_fallback: ChapterNode | None = None
        best_score: tuple[int, int] = (-1, -1)  # (is_valid_body, word_count)

        def _consider_candidate(candidate: ChapterNode | None) -> bool:
            nonlocal best_fallback, best_score, invalid_reason
            if candidate is None or not _chapter_has_content(candidate):
                invalid_reason = invalid_reason or "章节正文为空"
                return False
            valid_ok, reason = validate_chapter_body(candidate)
            if not valid_ok:
                invalid_reason = reason or invalid_reason
                return False
            wc = _chapter_word_count(candidate)
            score = (1, wc)
            if score > best_score:
                best_score = score
                best_fallback = candidate
            return not self._needs_healing(candidate)

        # If a healthy mirror was promoted after >= 2 consecutive primary failures, try it FIRST.
        with self._lock:
            pref_pair = self._preferred_alt_pair

        tried_pref_pair: tuple[Any, list[Any]] | None = None
        if pref_pair is not None:
            pref_engine, pref_toc = pref_pair
            tried_pref_pair = pref_pair
            pref_candidates = [
                ref_c
                for ref_c in self._match_alternative_chapters(index, ch_title, pref_toc)
                if str(getattr(ref_c, "url", "") or "").strip()
            ]
            pref_healed = (
                self._try_single_alt_source(
                    pref_engine,
                    pref_candidates,
                    index=index,
                    ch_title=ch_title,
                    pace=pace,
                    pace_interval_s=pace_interval_s,
                    cancel=cancel,
                    cancel_event=cancel_event,
                    timeout=ALT_HEAL_TIMEOUT_S,
                )
                if pref_candidates
                else None
            )
            if pref_healed is not None and _consider_candidate(pref_healed):
                return pref_healed
            with self._lock:
                if self._preferred_alt_pair is pref_pair:
                    self._preferred_alt_pair = None

        live_primary_timeout = self._live_primary_timeout()
        attempts = max(1, int(retries) + 1)
        for attempt in range(attempts):
            _check_cancel(cancel)
            if cancel_event is not None and cancel_event.is_set():
                raise EbookStreamCancelled("电子书章节获取已取消")
            if attempt > 0:
                self._pacer.wait_cancellable(0.15 * attempt, cancel=cancel, cancel_event=cancel_event)
            try:
                use_pace = pace or (attempt > 0)
                with self._pacer.slot(
                    ch_url,
                    pace=use_pace,
                    interval_s=pace_interval_s,
                    cancel=cancel,
                    cancel_event=cancel_event,
                ):
                    fetched = _call_fetch_chapter(
                        self.engine,
                        ch_url,
                        index=index,
                        title=ch_title,
                        cancel=cancel,
                        timeout=live_primary_timeout,
                    )
                if fetched is not None:
                    normalized = self._normalize_fetched_node(fetched, index, ch_title, ch_url)
                    if _consider_candidate(normalized):
                        with self._lock:
                            self._primary_fail_streak = 0
                        return normalized
            except EbookStreamCancelled:
                raise
            except Exception as exc:
                if (cancel is not None and cancel()) or (cancel_event is not None and cancel_event.is_set()):
                    raise EbookStreamCancelled("电子书章节获取已取消") from exc
                primary_error = exc

        with self._lock:
            self._primary_fail_streak += 1
            streak_after_fail = self._primary_fail_streak

        # Cross-source chapter self-healing across alternative built-in sources
        alt_sources = [
            pair
            for pair in self._get_alternative_sources()
            if tried_pref_pair is None
            or not (pair[0] is tried_pref_pair[0] and pair[1] is tried_pref_pair[1])
        ]
        matched_pairs: list[tuple[Any, list[Any], list[Any]]] = []
        for alt_engine, alt_toc in alt_sources:
            _check_cancel(cancel)
            if cancel_event is not None and cancel_event.is_set():
                raise EbookStreamCancelled("电子书跨源修复已取消")
            candidates = [
                ref_c
                for ref_c in self._match_alternative_chapters(index, ch_title, alt_toc)
                if str(getattr(ref_c, "url", "") or "").strip()
            ]
            if candidates:
                matched_pairs.append((alt_engine, alt_toc, candidates))

        healed_node: ChapterNode | None = None
        winning_pair: tuple[Any, list[Any]] | None = None
        if len(matched_pairs) == 1:
            alt_eng, alt_toc_list, candidates = matched_pairs[0]
            cand_node = self._try_single_alt_source(
                alt_eng,
                candidates,
                index=index,
                ch_title=ch_title,
                pace=pace,
                pace_interval_s=pace_interval_s,
                cancel=cancel,
                cancel_event=cancel_event,
                timeout=ALT_HEAL_TIMEOUT_S,
            )
            if cand_node is not None and _consider_candidate(cand_node):
                healed_node = cand_node
                winning_pair = (alt_eng, alt_toc_list)
        elif len(matched_pairs) > 1:
            healed_node, winning_pair = self._race_alt_sources(
                matched_pairs,
                index=index,
                ch_title=ch_title,
                pace=pace,
                pace_interval_s=pace_interval_s,
                cancel=cancel,
                cancel_event=cancel_event,
                consider_candidate=_consider_candidate,
            )

        if healed_node is not None:
            if winning_pair is not None and streak_after_fail >= PRIMARY_FAIL_STREAK_THRESHOLD:
                with self._lock:
                    if self._primary_fail_streak >= PRIMARY_FAIL_STREAK_THRESHOLD:
                        self._preferred_alt_pair = winning_pair
            return healed_node

        if best_fallback is not None:
            return best_fallback
        if primary_error is not None:
            raise EbookStreamError(f"章节获取失败（{ch_title}）：{primary_error}") from primary_error
        if invalid_reason:
            raise EbookStreamError(f"章节内容无效（{ch_title}）：{invalid_reason}")
        raise EbookStreamError(f"章节内容为空或无法读取：{ch_title}")

    def _spawn_prefetch(
        self,
        book_id: str,
        next_start: int,
        prefetch_ahead: int,
        gen: int,
        *,
        cancel: Callable[[], bool] | threading.Event | Any | None = None,
        cancel_previous: bool = False,
    ) -> list[int]:
        if self._closed or prefetch_ahead <= 0 or next_start >= len(self.toc):
            return []
        start_idx = max(0, int(next_start))
        end_idx = min(len(self.toc), start_idx + int(prefetch_ahead))
        indices = list(range(start_idx, end_idx))
        if not indices:
            return []

        ext_cancel_fn = _coerce_cancel_fn(cancel)
        if ext_cancel_fn is not None and ext_cancel_fn():
            return []

        with self._lock:
            if self._closed or self._generation_id != gen:
                return []
            if cancel_previous:
                self._cancel_prefetch_locked()
            pgen = self._prefetch_generation
            wave_cancel_ev = self._prefetch_cancel_event

        def _is_stale() -> bool:
            return (
                self._closed
                or self._stop_event.is_set()
                or wave_cancel_ev.is_set()
                or self._generation_id != gen
                or self._prefetch_generation != pgen
                or (ext_cancel_fn is not None and ext_cancel_fn())
            )

        def _worker() -> None:
            for idx in indices:
                if _is_stale():
                    return
                with self._lock:
                    if _is_stale():
                        return
                    if self._prefetch_inflight.get(idx) == pgen:
                        continue
                    self._prefetch_inflight[idx] = pgen
                try:
                    with self._lock:
                        mem_hit = self._memory_cache.get(idx)
                    if mem_hit is not None and is_valid_chapter_body(mem_hit):
                        continue
                    try:
                        cached = self.store.get_chapter(book_id, idx)
                    except Exception:
                        cached = None
                    if cached is not None and is_valid_chapter_body(cached):
                        if read_chapter_disk_cache(book_id, idx, cache_dir=self._chapter_cache_root) is None:
                            try:
                                write_chapter_disk_cache(book_id, cached, cache_dir=self._chapter_cache_root)
                            except OSError:
                                pass
                        with self._lock:
                            if not _is_stale():
                                self._put_memory_cache_locked(idx, cached)
                        continue
                    if _is_stale():
                        return
                    disk_cached = read_chapter_disk_cache(book_id, idx, cache_dir=self._chapter_cache_root)
                    if disk_cached is not None:
                        if not _is_stale():
                            self.store.save_single_chapter(book_id, disk_cached)
                            with self._lock:
                                if not _is_stale():
                                    self._put_memory_cache_locked(idx, disk_cached)
                        continue
                    node = self._fetch_and_heal_chapter(
                        idx,
                        retries=1,
                        pace=True,
                        pace_interval_s=self._host_delay_s,
                        cancel=_is_stale,
                        cancel_event=wave_cancel_ev,
                    )
                    if _is_stale():
                        return
                    if is_valid_chapter_body(node):
                        self._persist_chapter(book_id, node)
                        with self._lock:
                            if not _is_stale():
                                self._put_memory_cache_locked(idx, node)
                except EbookStreamCancelled:
                    return
                except Exception as exc:
                    _log.debug("后台预取章节 #%d 跳过（不写入缓存）: %s", idx, exc)
                    continue
                finally:
                    with self._lock:
                        if self._prefetch_inflight.get(idx) == pgen:
                            self._prefetch_inflight.pop(idx, None)

        with self._lock:
            if self._closed or self._generation_id != gen or self._prefetch_generation != pgen:
                return []
            self._prefetch_threads = [t for t in self._prefetch_threads if t.is_alive()]
            worker_thread = threading.Thread(
                target=_worker,
                name=f"ebook-prefetch-{gen}-{pgen}",
                daemon=True,
            )
            self._prefetch_threads.append(worker_thread)
            worker_thread.start()
        return indices

    def prefetch_upcoming_chapters(
        self,
        current_index: int,
        window: int = DEFAULT_PREFETCH_WINDOW,
        *,
        cancel: Callable[[], bool] | threading.Event | Any | None = None,
    ) -> list[int]:
        """Non-blocking background sliding-window prefetch for chapters ``current_index + 1 .. + window``.

        Cancels any prior chapter's in-flight prefetch wave immediately, bounds in-memory chapters via
        an LRU cache, rejects Cloudflare/anti-bot challenge HTML, HTTP error shells, and truncated trial
        snippets before persistence, and aborts immediately when ``cancel`` fires or chapters switch.
        """
        win = int(window)
        if self._closed or win <= 0:
            return []
        ext_cancel_fn = _coerce_cancel_fn(cancel)
        if ext_cancel_fn is not None and ext_cancel_fn():
            return []
        next_start = max(0, int(current_index) + 1)
        if next_start >= len(self.toc):
            return []
        book_id = self.ensure_registered()
        with self._lock:
            gen = self._generation_id
        return self._spawn_prefetch(
            book_id,
            next_start,
            win,
            gen,
            cancel=ext_cancel_fn,
            cancel_previous=True,
        )

    def wait_for_prefetch(self, timeout: float = 5.0) -> bool:
        """Wait up to ``timeout`` seconds for currently spawned background prefetch workers to finish."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            threads = list(self._prefetch_threads)
        current = threading.current_thread()
        all_done = True
        for th in threads:
            if th is current or not th.is_alive():
                continue
            rem = max(0.0, deadline - time.monotonic())
            th.join(timeout=rem)
            if th.is_alive():
                all_done = False
        return all_done

    def get_chapter(
        self,
        index: int,
        *,
        prefetch_ahead: int = DEFAULT_PREFETCH_WINDOW,
        cancel: Callable[[], bool] | None = None,
    ) -> ChapterNode:
        """Return chapter ``index`` (< 5ms from bounded LRU / SQLite / disk cache), then prefetch ahead."""
        if not (0 <= index < len(self.toc)):
            raise IndexError(f"章节索引越界: {index} (共 {len(self.toc)} 章)")
        _check_cancel(cancel)
        if self._closed:
            raise EbookStreamError("电子书阅读会话已关闭")

        book_id = self.ensure_registered()
        with self._lock:
            self._generation_id += 1
            gen = self._generation_id
            self._cancel_prefetch_locked()
            mem_cached = self._memory_cache.get(index)
            if mem_cached is not None:
                if is_valid_chapter_body(mem_cached):
                    self._memory_cache.move_to_end(index)
                else:
                    self._memory_cache.pop(index, None)
                    evicted_bytes = self._memory_cache_sizes.pop(index, 0)
                    self._memory_cache_bytes = max(0, self._memory_cache_bytes - evicted_bytes)
                    mem_cached = None

        if mem_cached is not None:
            self._spawn_prefetch(book_id, index + 1, prefetch_ahead, gen, cancel_previous=False)
            return mem_cached

        cached = self.store.get_chapter(book_id, index)
        if cached is not None and is_valid_chapter_body(cached):
            with self._lock:
                self._put_memory_cache_locked(index, cached)
            self._spawn_prefetch(book_id, index + 1, prefetch_ahead, gen, cancel_previous=False)
            return cached

        disk_cached = read_chapter_disk_cache(book_id, index, cache_dir=self._chapter_cache_root)
        if disk_cached is not None:
            self.store.save_single_chapter(book_id, disk_cached)
            with self._lock:
                self._put_memory_cache_locked(index, disk_cached)
            self._spawn_prefetch(book_id, index + 1, prefetch_ahead, gen, cancel_previous=False)
            return disk_cached

        node = self._fetch_and_heal_chapter(
            index,
            retries=0,
            pace=False,
            cancel=cancel,
        )
        ok, reason = validate_chapter_body(node)
        if not ok:
            raise EbookStreamError(f"章节内容未通过校验（{node.title}）：{reason}")
        self._persist_chapter(book_id, node)
        with self._lock:
            self._put_memory_cache_locked(index, node)
        self._spawn_prefetch(book_id, index + 1, prefetch_ahead, gen, cancel_previous=False)
        return node

    def download_full_book(
        self,
        *,
        max_workers: int = 6,
        progress_cb: Callable[[int, int, str], Any] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> BookDocument:
        """Download all uncached chapters concurrently with 2x retry & cross-source healing."""
        _check_cancel(cancel)
        if self._closed:
            raise EbookStreamError("电子书阅读会话已关闭")

        with self._lock:
            self._generation_id += 1
            self._cancel_prefetch_locked()

        book_id = self.ensure_registered()
        total_count = len(self.toc)
        raw_cached = self.store.cached_chapter_indices(book_id)
        cached_indices = {int(idx) for idx in raw_cached if 0 <= int(idx) < total_count}
        missing_indices = [idx for idx in range(total_count) if idx not in cached_indices]
        done_count = total_count - len(missing_indices)

        if missing_indices:
            worker_count = max(1, min(int(max_workers or 6), 24, len(missing_indices)))
            abort_event = threading.Event()
            dl_pace_s = min(self._host_delay_s, 0.12)

            def _dl_cancel() -> bool:
                return (
                    self._closed
                    or self._stop_event.is_set()
                    or abort_event.is_set()
                    or (cancel is not None and bool(cancel()))
                )

            def _fetch_task(ch_idx: int) -> ChapterNode:
                _check_cancel(_dl_cancel)
                return self._fetch_and_heal_chapter(
                    ch_idx,
                    retries=2,
                    pace=True,
                    pace_interval_s=dl_pace_s,
                    cancel=_dl_cancel,
                )

            batch: list[ChapterNode] = []
            executor = ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="ebook-dl")
            try:
                future_map = {executor.submit(_fetch_task, idx): idx for idx in missing_indices}
                for fut in as_completed(future_map):
                    _check_cancel(_dl_cancel)
                    node = fut.result()
                    batch.append(node)
                    done_count += 1
                    if len(batch) >= BATCH_PERSIST_SIZE:
                        self._persist_chapter_batch(book_id, list(batch))
                        batch.clear()
                    if progress_cb is not None:
                        progress_cb(done_count, total_count, node.title)
                if batch:
                    self._persist_chapter_batch(book_id, list(batch))
                    batch.clear()
            except Exception:
                abort_event.set()
                if batch:
                    try:
                        self._persist_chapter_batch(book_id, list(batch))
                    except Exception:
                        pass
                    batch.clear()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                executor.shutdown(wait=True)
        elif progress_cb is not None:
            final_title = str(getattr(self.toc[-1], "title", "") if self.toc else self.metadata.title)
            progress_cb(total_count, total_count, final_title)

        _check_cancel(cancel)

        cover_bytes = self.metadata.cover_bytes
        try:
            cover_path = resolve_and_cache_cover(
                self.metadata,
                engine=self.engine,
                fallback_cover_finder=self._fallback_cover_finder,
                store=self.store,
                cancel=cancel,
            )
            if cover_path is not None and cover_path.is_file() and not cover_bytes:
                cover_bytes = cover_path.read_bytes()
        except EbookStreamCancelled:
            raise
        except Exception as exc:
            _log.debug("全本缓存封面阶段跳过: %s", exc)

        self.store.set_book_status(book_id, "offline", total_chapters=total_count)
        stored_chapters = list(self.store.list_chapters(book_id, include_content=True))
        stored_chapters.sort(key=lambda ch: ch.index)

        cover_mime = detect_image_mime(cover_bytes) if cover_bytes else self.metadata.cover_mime
        doc_meta = replace(
            self.metadata,
            book_id=book_id,
            cover_bytes=cover_bytes,
            cover_mime=cover_mime or "image/jpeg",
        )
        return BookDocument(metadata=doc_meta, chapters=stored_chapters)

    def close(self) -> None:
        """Increment ``generation_id``, stop all background prefetch workers, and release LRU memory cleanly."""
        with self._lock:
            self._closed = True
            self._generation_id += 1
            self._cancel_prefetch_locked()
            self._stop_event.set()
            self._memory_cache.clear()
            self._memory_cache_sizes.clear()
            self._memory_cache_bytes = 0
            threads = list(self._prefetch_threads)
            self._prefetch_threads.clear()

        current = threading.current_thread()
        for t in threads:
            if t is not current and t.is_alive():
                t.join(timeout=1.0)


def _normalize_download_format(fmt: str, meta: BookMetadata, url: str) -> str:
    raw = (fmt or "").strip().lower().removeprefix(".")
    if raw == "kepub.epub":
        return "epub"
    if raw in ("markdown",):
        return "md"
    if raw in ("htm",):
        return "html"
    if raw:
        return raw
    hint = (meta.format_hint or "").strip().lower().removeprefix(".")
    if hint:
        return "epub" if hint == "kepub.epub" else hint
    path_ext = Path(urlsplit(url).path).suffix.lower().removeprefix(".")
    return path_ext or "epub"


def _file_size_budget(norm_fmt: str) -> int:
    if norm_fmt in _VALIDATION_SUPPORTED_FORMATS:
        return ebook_validation.ebook_file_size_limit(norm_fmt)
    if norm_fmt in ("fb2", "md", "html"):
        return ebook_validation.MAX_TXT_FILE_BYTES
    raise ValueError(f"不支持的整书下载格式: {norm_fmt}")


def _validate_downloaded_ebook(temp_path: Path, norm_fmt: str, *, cancel=None) -> str:
    """Validate structural integrity & magic bytes of a newly downloaded ebook file."""
    _check_cancel(cancel)
    if norm_fmt in _VALIDATION_SUPPORTED_FORMATS:
        return ebook_validation.validate_ebook_file(temp_path, norm_fmt, cancel=cancel)

    size = temp_path.stat().st_size
    budget = _file_size_budget(norm_fmt)
    if not (16 <= size <= budget):
        raise ValueError("电子书文件校验失败：文件为空或超过大小上限")

    head = temp_path.read_bytes()[:65536]
    if norm_fmt == "fb2":
        if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", head.replace(b"\0", b""), re.IGNORECASE):
            raise ValueError("电子书文件校验失败：FB2 不接受外部实体或 DTD")
        if b"<FictionBook" not in head:
            raise ValueError("电子书文件校验失败：不是有效的 FictionBook 2.0 文件")
        return ".fb2"

    if norm_fmt in ("md", "html"):
        try:
            sample = head[:4096].decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError:
            try:
                sample = head[:4096].decode("gb18030", errors="strict")
            except UnicodeDecodeError as exc:
                raise ValueError("电子书文件校验失败：文本编码无法识别") from exc
        if not sample.strip():
            raise ValueError("电子书文件校验失败：文本内容为空")
        return f".{norm_fmt}"

    raise ValueError(f"不支持的整书校验格式: {norm_fmt}")


def _resolve_ebooks_out_dir(custom_out_dir: Path | str | None = None) -> Path:
    if custom_out_dir is not None:
        target = Path(custom_out_dir)
    else:
        raw_out = ""
        try:
            loaded = settings.Settings.load()
            raw_out = (loaded.out_dir or "").strip()
        except Exception:
            raw_out = ""
        base = Path(raw_out) if raw_out else settings.default_download_dir()
        target = base / "Ebooks"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _safe_ebook_stem(meta: BookMetadata, sha256_hex: str) -> str:
    title = _FILENAME_FORBIDDEN_RE.sub(" ", (meta.title or "").strip())
    title = _WS_RE.sub(" ", title).strip(" .")
    author = _FILENAME_FORBIDDEN_RE.sub(" ", meta.primary_author.strip())
    author = _WS_RE.sub(" ", author).strip(" .")

    if title and author and author != "佚名":
        stem = f"{title} - {author}"
    elif title:
        stem = title
    else:
        stem = f"ebook_{sha256_hex[:12]}"

    stem = stem[:120].strip(" .")
    if not stem or stem.upper().split(".", 1)[0] in _WINDOWS_RESERVED_NAMES:
        stem = f"ebook_{sha256_hex[:12]}"
    return stem


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(STREAM_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


def _atomic_move_file(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        durable._replace(src, dst, durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
        return dst
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise

    sibling_tmp = dst.parent / f".{dst.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        with src.open("rb") as rfh, sibling_tmp.open("wb") as wfh:
            shutil.copyfileobj(rfh, wfh, length=STREAM_CHUNK_BYTES)
            wfh.flush()
            durable._sync(wfh.fileno())
        durable._replace(sibling_tmp, dst, durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
    except BaseException:
        try:
            sibling_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        src.unlink(missing_ok=True)
    except OSError:
        pass
    return dst


def _stream_download_to_temp(
    url: str,
    temp_path: Path,
    *,
    max_bytes: int,
    title: str,
    referer: str = "",
    proxy: str | None = None,
    progress_cb: Callable[[int, int, str], Any] | None = None,
    cancel: Callable[[], bool] | None = None,
    fetch_fn: Callable[..., Any] | None = None,
    timeout: float = 60.0,
) -> tuple[str, int]:
    """Stream ``url`` into ``temp_path`` with SSRF validation on every hop, returning (sha256, size)."""
    _check_cancel(cancel)
    current_url = validate_public_http_url(url, resolve_dns=(fetch_fn is None))
    eff_referer = referer.strip() or _same_origin_referer(current_url)
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/epub+zip,application/pdf,application/octet-stream,*/*;q=0.8",
    }
    if eff_referer:
        headers["Referer"] = eff_referer

    if fetch_fn is not None:
        for _ in range(MAX_REDIRECT_HOPS + 1):
            _check_cancel(cancel)
            status, _final, body, resp_headers = _invoke_fetch_fn(
                fetch_fn, current_url, dict(headers), timeout, proxy
            )
            if status in (301, 302, 303, 307, 308):
                loc = ""
                for k, v in resp_headers.items():
                    if k.lower() == "location":
                        loc = str(v).strip()
                        break
                if not loc:
                    raise EbookStreamError("整书下载重定向缺少目标地址")
                current_url = validate_public_http_url(
                    urljoin(current_url, loc), resolve_dns=False
                )
                continue
            if status != 200:
                raise EbookStreamError(f"整书下载失败，状态码：{status}")
            if len(body) > max_bytes:
                raise ValueError("电子书文件超过大小预算")
            digest = hashlib.sha256(body).hexdigest()
            with temp_path.open("wb") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            if progress_cb is not None:
                progress_cb(len(body), len(body), title)
            return digest, len(body)
        raise EbookStreamError("整书下载重定向次数过多")

    proxies = {"http": proxy, "https": proxy} if proxy else None
    with requests.Session() as sess:
        sess.trust_env = False
        for _ in range(MAX_REDIRECT_HOPS + 1):
            _check_cancel(cancel)
            current_url = validate_public_http_url(current_url, resolve_dns=True)
            with sess.get(
                current_url,
                headers=headers,
                proxies=proxies,
                timeout=timeout,
                stream=True,
                allow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("Location") or "").strip()
                    if not loc:
                        raise EbookStreamError("整书下载重定向缺少目标地址")
                    current_url = urljoin(current_url, loc)
                    continue
                if resp.status_code != 200:
                    raise EbookStreamError(f"整书下载失败，HTTP {resp.status_code}")

                cl_header = (resp.headers.get("Content-Length") or "").strip()
                expected_total = int(cl_header) if cl_header.isdigit() else 0
                if expected_total > max_bytes:
                    raise ValueError("电子书文件超过允许的最大体积")

                hasher = hashlib.sha256()
                written = 0
                with temp_path.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=STREAM_CHUNK_BYTES):
                        _check_cancel(cancel)
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > max_bytes:
                            raise ValueError("电子书下载流超过允许的最大体积")
                        hasher.update(chunk)
                        fh.write(chunk)
                        if progress_cb is not None:
                            progress_cb(written, expected_total or written, title)
                    fh.flush()
                    os.fsync(fh.fileno())
                return hasher.hexdigest(), written
    raise EbookStreamError("整书下载重定向次数超过上限")


def download_whole_file_book(
    url: str,
    meta: BookMetadata,
    store: EbookStore | Any,
    *,
    fmt: str = "epub",
    referer: str = "",
    proxy: str | None = None,
    progress_cb: Callable[[int, int, str], Any] | None = None,
    cancel: Callable[[], bool] | None = None,
    out_dir: Path | str | None = None,
    fetch_fn: Callable[..., Any] | None = None,
    timeout: float = 60.0,
) -> tuple[str, Path]:
    """Download, validate, and atomically publish a direct-file public-domain ebook.

    Stages payload in ``settings.cache_dir() / 'ebook_cache'``, validates structure & magic
    bytes via ``ebook_validation``, moves atomically into ``<settings.out_dir>/Ebooks/``,
    upserts in ``EbookStore`` with ``status='offline'``, records cache/file metadata, and
    returns ``(book_id, final_path)``.
    """
    if store is None:
        raise ValueError("download_whole_file_book 需要提供 EbookStore")
    _check_cancel(cancel)

    norm_fmt = _normalize_download_format(fmt, meta, url)
    max_bytes = _file_size_budget(norm_fmt)
    staging_dir = ebook_temp_cache_dir()
    temp_path = staging_dir / f".whole_{os.getpid()}_{secrets.token_hex(8)}.{norm_fmt}.part"

    try:
        content_sha256, file_size = _stream_download_to_temp(
            url,
            temp_path,
            max_bytes=max_bytes,
            title=meta.title or "电子书",
            referer=referer,
            proxy=proxy,
            progress_cb=progress_cb,
            cancel=cancel,
            fetch_fn=fetch_fn,
            timeout=timeout,
        )
        validated_ext = _validate_downloaded_ebook(temp_path, norm_fmt, cancel=cancel)
        target_dir = _resolve_ebooks_out_dir(out_dir)
        stem = _safe_ebook_stem(meta, content_sha256)
        candidate_dst = target_dir / f"{stem}{validated_ext}"
        if candidate_dst.exists():
            try:
                same_payload = (
                    candidate_dst.is_file()
                    and candidate_dst.stat().st_size == file_size
                    and _file_sha256(candidate_dst) == content_sha256
                )
            except OSError:
                same_payload = False
            if not same_payload:
                candidate_dst = target_dir / f"{stem}_{content_sha256[:8]}{validated_ext}"

        final_path = _atomic_move_file(temp_path, candidate_dst)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass

    meta_for_store = meta
    if not meta_for_store.source_url:
        meta_for_store = replace(meta_for_store, source_url=url)
    if not meta_for_store.book_id and hasattr(store, "find_book_by_sha256"):
        try:
            existing_row = store.find_book_by_sha256(content_sha256)
            if isinstance(existing_row, Mapping) and existing_row.get("book_id"):
                meta_for_store = replace(meta_for_store, book_id=str(existing_row["book_id"]))
        except Exception:
            pass

    cover_path_str = ""
    try:
        cover_file = resolve_and_cache_cover(
            meta_for_store,
            store=store,
            referer=referer or _same_origin_referer(url),
            proxy=proxy,
            fetch_fn=fetch_fn,
            cancel=cancel,
        )
        if cover_file is not None:
            cover_path_str = str(cover_file)
    except EbookStreamCancelled:
        raise
    except Exception as exc:
        _log.debug("整书下载封面缓存阶段跳过: %s", exc)

    clean_fmt = validated_ext.lstrip(".") or norm_fmt
    book_id = str(
        store.upsert_book(
            meta_for_store,
            source_type="online",
            format_name=clean_fmt,
            file_path=str(final_path),
            file_size=file_size,
            content_sha256=content_sha256,
            cover_path=cover_path_str,
            status="offline",
        )
    )

    if hasattr(store, "record_cache_entry"):
        try:
            receipt_path = staging_dir / f"{content_sha256[:24]}.meta.json"
            receipt_bytes = json.dumps(
                {
                    "book_id": book_id,
                    "title": meta_for_store.title,
                    "format": clean_fmt,
                    "final_path": str(final_path),
                    "size_bytes": file_size,
                    "sha256": content_sha256,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            _atomic_write_bytes(receipt_path, receipt_bytes)
            store.record_cache_entry(
                f"whole:{content_sha256[:24]}",
                str(receipt_path),
                len(receipt_bytes),
                book_id=book_id,
            )
        except Exception as exc:
            _log.debug("记录整书下载缓存元数据失败: %s", exc)

    return book_id, final_path


def prefetch_upcoming_chapters(
    session: EbookStreamSession,
    current_index: int,
    window: int = DEFAULT_PREFETCH_WINDOW,
    *,
    cancel: Callable[[], bool] | threading.Event | Any | None = None,
) -> list[int]:
    """Schedule non-blocking sliding-window prefetch of ``N+1..N+window`` on ``session``."""
    if not isinstance(session, EbookStreamSession):
        raise TypeError("session 必须为 EbookStreamSession 实例")
    return session.prefetch_upcoming_chapters(current_index, window=window, cancel=cancel)


@dataclass(frozen=True)
class FullBookCacheProgress:
    """Immutable progress snapshot for full-book offline caching."""

    book_id: str
    cached_count: int
    total_count: int
    failed_indices: tuple[int, ...] = ()
    state: str = "idle"
    current_chapter_title: str = ""
    last_error: str = ""

    @property
    def remaining_count(self) -> int:
        return max(0, int(self.total_count) - int(self.cached_count))

    @property
    def is_complete(self) -> bool:
        return self.total_count > 0 and self.cached_count >= self.total_count and not self.failed_indices

    @property
    def progress_tuple(self) -> tuple[int, int, tuple[int, ...]]:
        return (int(self.cached_count), int(self.total_count), tuple(self.failed_indices))


@dataclass
class _BookCacheTask:
    book_id: str
    generation: int
    pause_event: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    progress: FullBookCacheProgress = field(
        default_factory=lambda: FullBookCacheProgress(book_id="", cached_count=0, total_count=0)
    )
    session: Any | None = None
    owns_session: bool = False
    thread: threading.Thread | None = None


class FullBookCacheManager:
    """Polite, bounded-concurrency (``max_workers<=3`` per host), cancellable full-book offline cache manager.

    - Downloads uncached chapters of an online book using a shared per-host semaphore & polite delay pacer.
    - Persists every verified non-empty chapter atomically to both disk cache (temp + fsync + replace) and
      ``EbookStore`` SQLite WAL storage.
    - Tracks ``(cached_count, total_count, failed_indices)`` live and persists resume state across restarts.
    - Skips all already-cached chapters on incremental resume after pause, cancellation, or restart.
    - Enables offline reading and multi-format export with zero network calls once cached.
    """

    DEFAULT_MAX_WORKERS_PER_HOST = FULL_CACHE_MAX_WORKERS_PER_HOST
    DEFAULT_HOST_DELAY_S = DEFAULT_HOST_DELAY_S
    DEFAULT_MAX_RETRIES = FULL_CACHE_DEFAULT_RETRIES

    def __init__(
        self,
        store: EbookStore | Any | None = None,
        *,
        max_workers: int = FULL_CACHE_MAX_WORKERS_PER_HOST,
        max_workers_per_host: int | None = None,
        host_delay_s: float = DEFAULT_HOST_DELAY_S,
        max_retries: int = FULL_CACHE_DEFAULT_RETRIES,
        chapter_cache_root: Path | None = None,
        session_factory: Callable[[str], Any] | None = None,
    ) -> None:
        raw_per_host = max_workers_per_host if max_workers_per_host is not None else max_workers
        self._max_workers_per_host: int = max(
            1,
            min(int(raw_per_host or FULL_CACHE_MAX_WORKERS_PER_HOST), FULL_CACHE_MAX_WORKERS_PER_HOST),
        )
        self._max_workers: int = max(
            1,
            min(int(max_workers or self._max_workers_per_host), FULL_CACHE_MAX_WORKERS_PER_HOST * 3),
        )
        self._host_delay_s: float = max(0.0, float(host_delay_s))
        self._max_retries: int = max(0, int(max_retries))
        self._store = store
        self._chapter_cache_root: Path | None = (
            Path(chapter_cache_root) if chapter_cache_root is not None else None
        )
        self._session_factory = session_factory

        self._lock = threading.RLock()
        self._shutdown_event = threading.Event()
        self._closed: bool = False
        self._generation_counter: int = 0
        self._tasks: dict[str, _BookCacheTask] = {}
        self._listeners: list[Callable[[FullBookCacheProgress], Any]] = []
        self._pacer = _HostPacer(
            min_interval_s=self._host_delay_s,
            max_per_host=self._max_workers_per_host,
            stop_event=self._shutdown_event,
        )

    @property
    def max_workers_per_host(self) -> int:
        return self._max_workers_per_host

    @property
    def host_delay_s(self) -> float:
        return self._host_delay_s

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> FullBookCacheManager:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def add_listener(self, callback: Callable[[FullBookCacheProgress], Any]) -> None:
        if not callable(callback):
            return
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[FullBookCacheProgress], Any]) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not callback]

    def _emit_progress(
        self,
        progress: FullBookCacheProgress,
        progress_cb: Callable[[FullBookCacheProgress], Any] | None = None,
    ) -> None:
        if progress_cb is not None:
            try:
                progress_cb(progress)
            except Exception as exc:
                _log.debug("全本缓存进度回调异常 (%s): %s", progress.book_id, exc)
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(progress)
            except Exception as exc:
                _log.debug("全本缓存监听回调异常 (%s): %s", progress.book_id, exc)

    def _hydrate_disk_cache_to_store(
        self,
        eff_store: Any,
        book_id: str,
        *,
        total_count: int = 0,
        cache_root: Path | None = None,
    ) -> set[int]:
        """Collect all verified cached chapter indices from SQLite and atomic disk cache."""
        cached_set: set[int] = set()
        existing_by_idx: dict[int, ChapterNode] = {}
        if eff_store is not None and hasattr(eff_store, "list_chapters"):
            try:
                for ch in eff_store.list_chapters(book_id, include_content=True):
                    existing_by_idx[int(ch.index)] = ch
            except Exception as exc:
                _log.debug("读取已缓存章节列表失败 (%s): %s", book_id, exc)

        for idx, ch in existing_by_idx.items():
            if (total_count <= 0 or 0 <= idx < total_count) and is_valid_chapter_body(ch):
                cached_set.add(idx)

        disk_dir = chapter_cache_dir(book_id, cache_dir=cache_root, create=False)
        if disk_dir.is_dir():
            indices_to_check: Iterable[int]
            if total_count > 0:
                indices_to_check = (i for i in range(total_count) if i not in cached_set)
            else:
                found: list[int] = []
                try:
                    for fp in sorted(disk_dir.glob("ch_*.json")):
                        stem = fp.stem
                        if stem.startswith("ch_") and stem[3:].isdigit():
                            iv = int(stem[3:])
                            if iv not in cached_set:
                                found.append(iv)
                except OSError:
                    found = []
                indices_to_check = found

            for idx in indices_to_check:
                disk_node = read_chapter_disk_cache(book_id, idx, cache_dir=cache_root)
                if disk_node is None:
                    continue
                if eff_store is not None:
                    try:
                        if hasattr(eff_store, "save_chapter_atomic"):
                            eff_store.save_chapter_atomic(book_id, disk_node)
                        elif hasattr(eff_store, "save_single_chapter"):
                            eff_store.save_single_chapter(book_id, disk_node)
                    except Exception as exc:
                        _log.debug("回填磁盘缓存章节失败 (%s #%d): %s", book_id, idx, exc)
                cached_set.add(idx)
        return cached_set

    @staticmethod
    def _persist_verified_chapter(
        eff_store: Any,
        book_id: str,
        node: ChapterNode | None,
        *,
        cache_root: Path | None = None,
    ) -> bool:
        if node is None:
            return False
        ok, _reason = validate_chapter_body(node)
        if not ok:
            return False
        written = write_chapter_disk_cache(book_id, node, cache_dir=cache_root)
        if written is None:
            return False
        if eff_store is not None:
            if hasattr(eff_store, "save_chapter_atomic"):
                if not eff_store.save_chapter_atomic(book_id, node):
                    return False
            elif hasattr(eff_store, "save_single_chapter"):
                eff_store.save_single_chapter(book_id, node)
        return True

    @staticmethod
    def _save_store_state(eff_store: Any, progress: FullBookCacheProgress) -> None:
        if eff_store is None or not progress.book_id:
            return
        try:
            if hasattr(eff_store, "save_book_cache_state"):
                eff_store.save_book_cache_state(
                    progress.book_id,
                    state=progress.state,
                    cached_count=progress.cached_count,
                    total_count=progress.total_count,
                    failed_indices=progress.failed_indices,
                    last_error=progress.last_error,
                )
            elif progress.is_complete and hasattr(eff_store, "set_book_status"):
                eff_store.set_book_status(
                    progress.book_id,
                    "offline",
                    total_chapters=progress.total_count,
                )
        except Exception as exc:
            _log.debug("保存全本缓存进度状态失败 (%s): %s", progress.book_id, exc)

    def _fetch_single_chapter(
        self,
        session: Any,
        ch_idx: int,
        ch_url: str,
        ch_title: str,
        *,
        retries: int,
        is_stopped: Callable[[], bool],
        stop_event: threading.Event,
    ) -> tuple[ChapterNode | None, str]:
        last_err = ""
        attempts = max(1, int(retries) + 1)
        has_heal = hasattr(session, "_fetch_and_heal_chapter")
        for attempt in range(attempts):
            if is_stopped():
                raise EbookStreamCancelled("全本缓存已暂停或取消")
            if attempt > 0 and self._host_delay_s > 0.0:
                backoff = min(0.25 * attempt, max(self._host_delay_s, 0.05))
                self._pacer.wait_cancellable(backoff, cancel=is_stopped, cancel_event=stop_event)
            try:
                with self._pacer.slot(
                    ch_url,
                    pace=(self._host_delay_s > 0.0),
                    interval_s=self._host_delay_s,
                    cancel=is_stopped,
                    cancel_event=stop_event,
                ):
                    if has_heal:
                        node = session._fetch_and_heal_chapter(
                            ch_idx,
                            retries=0,
                            pace=False,
                            pace_interval_s=0.0,
                            cancel=is_stopped,
                            cancel_event=stop_event,
                        )
                    else:
                        node = session.get_chapter(ch_idx, prefetch_ahead=0, cancel=is_stopped)
                if node is not None:
                    ok, reason = validate_chapter_body(node)
                    if ok:
                        return node, ""
                    last_err = reason or "章节正文校验未通过"
                else:
                    last_err = "章节正文为空"
            except EbookStreamCancelled:
                raise
            except Exception as exc:
                if is_stopped():
                    raise EbookStreamCancelled("全本缓存已暂停或取消") from exc
                last_err = str(exc) or f"章节获取失败（{ch_title}）"
        return None, last_err or f"章节获取失败（{ch_title}）"

    def cache_book(
        self,
        session: EbookStreamSession | Any,
        *,
        max_workers: int | None = None,
        progress_cb: Callable[[FullBookCacheProgress], Any] | None = None,
        cancel: Callable[[], bool] | threading.Event | Any | None = None,
        retries: int | None = None,
        cache_cover: bool = True,
        _task: _BookCacheTask | None = None,
    ) -> FullBookCacheProgress:
        """Synchronously download and atomically persist all uncached chapters of ``session``."""
        if self._closed or self._shutdown_event.is_set():
            raise EbookStreamCancelled("全本缓存管理器已关闭")

        eff_store = self._store if self._store is not None else getattr(session, "store", None)
        if hasattr(session, "ensure_registered") and callable(session.ensure_registered):
            book_id = str(session.ensure_registered() or "").strip()
        else:
            book_id = str(getattr(session, "book_id", "") or "").strip()
        if not book_id:
            raise ValueError("无法确定书籍 book_id")

        toc = list(getattr(session, "toc", ()) or ())
        total_count = len(toc)
        eff_cache_root = self._chapter_cache_root or getattr(session, "_chapter_cache_root", None)
        ext_cancel_fn = _coerce_cancel_fn(cancel)
        eff_retries = self._max_retries if retries is None else max(0, int(retries))

        if _task is None:
            with self._lock:
                self._generation_counter += 1
                gen = self._generation_counter
                task = _BookCacheTask(
                    book_id=book_id,
                    generation=gen,
                    session=session,
                    owns_session=False,
                    progress=FullBookCacheProgress(
                        book_id=book_id,
                        cached_count=0,
                        total_count=total_count,
                        state="caching",
                    ),
                )
                self._tasks[book_id] = task
        else:
            task = _task

        def _is_paused() -> bool:
            return task.pause_event.is_set()

        def _is_stopped() -> bool:
            return (
                self._closed
                or self._shutdown_event.is_set()
                or task.pause_event.is_set()
                or task.cancel_event.is_set()
                or bool(getattr(session, "closed", False))
                or (ext_cancel_fn is not None and ext_cancel_fn())
            )

        # Cancel any background sliding-window prefetch on the session to avoid duplicate host traffic.
        cancel_pf = getattr(session, "cancel_prefetch", None)
        if callable(cancel_pf):
            try:
                cancel_pf()
            except Exception:
                pass

        cached_set = self._hydrate_disk_cache_to_store(
            eff_store,
            book_id,
            total_count=total_count,
            cache_root=eff_cache_root,
        )
        missing_indices = [idx for idx in range(total_count) if idx not in cached_set]
        failed_set: set[int] = set()
        last_error = ""

        # Already 100% cached -> zero network calls!
        if total_count > 0 and not missing_indices:
            done_prog = FullBookCacheProgress(
                book_id=book_id,
                cached_count=len(cached_set),
                total_count=total_count,
                failed_indices=(),
                state="completed",
                current_chapter_title=str(getattr(toc[-1], "title", "") or ""),
            )
            with self._lock:
                task.progress = done_prog
            self._save_store_state(eff_store, done_prog)
            self._emit_progress(done_prog, progress_cb)
            task.done_event.set()
            return done_prog

        if _is_stopped():
            stop_state = "paused" if _is_paused() else "cancelled"
            stop_prog = FullBookCacheProgress(
                book_id=book_id,
                cached_count=len(cached_set),
                total_count=total_count,
                failed_indices=(),
                state=stop_state,
            )
            with self._lock:
                task.progress = stop_prog
            self._save_store_state(eff_store, stop_prog)
            self._emit_progress(stop_prog, progress_cb)
            task.done_event.set()
            return stop_prog

        init_prog = FullBookCacheProgress(
            book_id=book_id,
            cached_count=len(cached_set),
            total_count=total_count,
            failed_indices=(),
            state="caching",
        )
        with self._lock:
            task.progress = init_prog
        self._save_store_state(eff_store, init_prog)
        self._emit_progress(init_prog, progress_cb)

        # Bound thread pool size strictly to max_workers_per_host per distinct host
        distinct_hosts = {
            _host_key(str(getattr(toc[idx], "url", "") or ""))
            for idx in missing_indices
        } or {"default"}
        host_cap = self._max_workers_per_host * max(1, len(distinct_hosts))
        req_workers = self._max_workers if max_workers is None else max(1, int(max_workers))
        worker_count = max(1, min(req_workers, host_cap, len(missing_indices)))

        stop_event = task.cancel_event
        if _is_stopped():
            stop_event.set()

        def _sync_stop_event() -> bool:
            if _is_stopped():
                stop_event.set()
                return True
            return False

        def _worker(ch_idx: int) -> tuple[int, ChapterNode | None, str]:
            ref = toc[ch_idx]
            ch_url = str(getattr(ref, "url", "") or "")
            ch_title = str(getattr(ref, "title", "") or f"第{ch_idx + 1}章")
            node, err = self._fetch_single_chapter(
                session,
                ch_idx,
                ch_url,
                ch_title,
                retries=eff_retries,
                is_stopped=_sync_stop_event,
                stop_event=stop_event,
            )
            return ch_idx, node, err

        executor = ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="ebook-fullcache")
        missing_iter = iter(missing_indices)
        pending: dict[Any, int] = {}

        def _fill_pending() -> None:
            while len(pending) < worker_count and not _sync_stop_event():
                try:
                    next_idx = next(missing_iter)
                except StopIteration:
                    break
                fut = executor.submit(_worker, next_idx)
                pending[fut] = next_idx

        try:
            _fill_pending()
            while pending:
                if _sync_stop_event():
                    break
                done_futs, _ = wait(
                    tuple(pending.keys()),
                    timeout=0.04,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    ch_idx = pending.pop(fut)
                    ch_title = str(getattr(toc[ch_idx], "title", "") or f"第{ch_idx + 1}章")
                    try:
                        _idx, node, err = fut.result()
                    except EbookStreamCancelled:
                        continue
                    except Exception as exc:
                        node = None
                        err = str(exc) or f"章节获取失败（{ch_title}）"

                    if node is not None and self._persist_verified_chapter(
                        eff_store,
                        book_id,
                        node,
                        cache_root=eff_cache_root,
                    ):
                        cached_set.add(ch_idx)
                        failed_set.discard(ch_idx)
                    else:
                        failed_set.add(ch_idx)
                        if err:
                            last_error = err

                    cur_state = "paused" if _is_paused() else ("cancelled" if _sync_stop_event() else "caching")
                    snap = FullBookCacheProgress(
                        book_id=book_id,
                        cached_count=len(cached_set),
                        total_count=total_count,
                        failed_indices=tuple(sorted(failed_set)),
                        state=cur_state,
                        current_chapter_title=ch_title,
                        last_error=last_error,
                    )
                    with self._lock:
                        task.progress = snap
                    self._save_store_state(eff_store, snap)
                    self._emit_progress(snap, progress_cb)

                if not _sync_stop_event():
                    _fill_pending()
        finally:
            if pending:
                stop_event.set()
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=True)

        # Finalize state
        if _is_paused():
            final_state = "paused"
        elif _sync_stop_event():
            final_state = "cancelled"
        elif total_count > 0 and len(cached_set) >= total_count and not failed_set:
            if cache_cover:
                meta = getattr(session, "metadata", None)
                need_cover = False
                if isinstance(meta, BookMetadata):
                    existing_book = eff_store.get_book(book_id) if (eff_store and hasattr(eff_store, "get_book")) else None
                    cov_p = str((existing_book or {}).get("cover_path") or "").strip()
                    need_cover = not (cov_p and Path(cov_p).is_file()) and bool(
                        meta.cover_bytes or (meta.cover_url and not is_placeholder_cover_url(meta.cover_url))
                    )
                if need_cover and isinstance(meta, BookMetadata):
                    try:
                        resolve_and_cache_cover(
                            meta,
                            engine=getattr(session, "engine", None),
                            fallback_cover_finder=getattr(session, "_fallback_cover_finder", None),
                            store=eff_store,
                            cancel=_sync_stop_event,
                        )
                    except EbookStreamCancelled:
                        pass
                    except Exception as exc:
                        _log.debug("全本缓存封面阶段跳过 (%s): %s", book_id, exc)
            final_state = "completed"
        elif cached_set and failed_set:
            final_state = "partial"
        elif total_count == 0:
            final_state = "failed"
            last_error = last_error or "章节目录为空"
        else:
            final_state = "failed"

        final_prog = FullBookCacheProgress(
            book_id=book_id,
            cached_count=len(cached_set),
            total_count=total_count,
            failed_indices=tuple(sorted(failed_set)),
            state=final_state,
            current_chapter_title=(
                str(getattr(toc[-1], "title", "") or "") if final_state == "completed" and toc else ""
            ),
            last_error=last_error,
        )
        with self._lock:
            task.progress = final_prog
        self._save_store_state(eff_store, final_prog)
        self._emit_progress(final_prog, progress_cb)
        task.done_event.set()
        return final_prog

    def start(
        self,
        session_or_book_id: EbookStreamSession | Any | str,
        *,
        max_workers: int | None = None,
        progress_cb: Callable[[FullBookCacheProgress], Any] | None = None,
        retries: int | None = None,
        cache_cover: bool = True,
    ) -> FullBookCacheProgress:
        """Start or incrementally resume full-book offline caching in a bounded background worker."""
        if self._closed or self._shutdown_event.is_set():
            raise EbookStreamCancelled("全本缓存管理器已关闭")

        given_session: Any | None = None
        if isinstance(session_or_book_id, str):
            book_id = session_or_book_id.strip()
        else:
            given_session = session_or_book_id
            if hasattr(given_session, "ensure_registered") and callable(given_session.ensure_registered):
                book_id = str(given_session.ensure_registered() or "").strip()
            else:
                book_id = str(getattr(given_session, "book_id", "") or "").strip()

        if not book_id:
            raise ValueError("book_id 不能为空")

        # Fast-path: already 100% cached in store -> zero network calls, no session open needed!
        if given_session is None and self._store is not None and hasattr(self._store, "is_book_fully_cached"):
            if self._store.is_book_fully_cached(book_id):
                st = self._store.get_book_cache_state(book_id)
                done_prog = FullBookCacheProgress(
                    book_id=book_id,
                    cached_count=int(st["cached_count"]),
                    total_count=int(st["total_count"]),
                    failed_indices=(),
                    state="completed",
                )
                with self._lock:
                    existing_t = self._tasks.get(book_id)
                    if existing_t is not None:
                        existing_t.progress = done_prog
                        existing_t.done_event.set()
                self._emit_progress(done_prog, progress_cb)
                return done_prog

        with self._lock:
            prev = self._tasks.get(book_id)
            if prev is not None and prev.thread is not None and prev.thread.is_alive():
                if not prev.pause_event.is_set() and not prev.cancel_event.is_set():
                    return prev.progress
            reusable_session = given_session if given_session is not None else (
                prev.session if (prev is not None and prev.session is not None and not getattr(prev.session, "closed", False)) else None
            )
            if reusable_session is None and self._session_factory is None:
                raise ValueError("FullBookCacheManager 未配置 session_factory，请传入 EbookStreamSession")

            # Seed initial cached/total counts from store so UI immediately shows accurate X/Y
            init_cached = 0
            init_total = len(getattr(reusable_session, "toc", ()) or ()) if reusable_session is not None else 0
            if self._store is not None and hasattr(self._store, "get_book_cache_state"):
                st = self._store.get_book_cache_state(book_id)
                init_cached = int(st["cached_count"])
                init_total = max(init_total, int(st["total_count"]))

            self._generation_counter += 1
            gen = self._generation_counter
            init_prog = FullBookCacheProgress(
                book_id=book_id,
                cached_count=init_cached,
                total_count=init_total,
                failed_indices=(),
                state="caching",
            )
            task = _BookCacheTask(
                book_id=book_id,
                generation=gen,
                session=reusable_session,
                owns_session=(reusable_session is None),
                progress=init_prog,
            )
            self._tasks[book_id] = task

        self._emit_progress(init_prog, progress_cb)

        def _bg_runner() -> None:
            sess = task.session
            opened_here = False
            try:
                if sess is None:
                    if task.pause_event.is_set() or task.cancel_event.is_set() or self._shutdown_event.is_set():
                        stop_state = "paused" if task.pause_event.is_set() else "cancelled"
                        stopped = replace(task.progress, state=stop_state)
                        with self._lock:
                            task.progress = stopped
                        self._save_store_state(self._store, stopped)
                        self._emit_progress(stopped, progress_cb)
                        return
                    assert self._session_factory is not None
                    sess = self._session_factory(book_id)
                    opened_here = True
                    with self._lock:
                        task.session = sess
                        task.owns_session = True
                self.cache_book(
                    sess,
                    max_workers=max_workers,
                    progress_cb=progress_cb,
                    retries=retries,
                    cache_cover=cache_cover,
                    _task=task,
                )
            except EbookStreamCancelled:
                stop_state = "paused" if task.pause_event.is_set() else "cancelled"
                stopped = replace(task.progress, state=stop_state)
                with self._lock:
                    task.progress = stopped
                self._save_store_state(self._store, stopped)
                self._emit_progress(stopped, progress_cb)
            except Exception as exc:
                err_msg = str(exc) or "全本缓存失败"
                failed = replace(task.progress, state="failed", last_error=err_msg)
                with self._lock:
                    task.progress = failed
                self._save_store_state(self._store, failed)
                self._emit_progress(failed, progress_cb)
            finally:
                if opened_here and sess is not None and hasattr(sess, "close"):
                    try:
                        sess.close()
                    except Exception:
                        pass
                    with self._lock:
                        if task.session is sess:
                            task.session = None
                task.done_event.set()

        th = threading.Thread(
            target=_bg_runner,
            name=f"ebook-cache-mgr-{gen}",
            daemon=True,
        )
        with self._lock:
            task.thread = th
        th.start()
        return init_prog

    def pause(self, book_id: str) -> FullBookCacheProgress:
        """Pause an active full-book cache job, keeping all atomically persisted chapters intact."""
        bid = str(book_id or "").strip()
        if not bid:
            return FullBookCacheProgress(book_id="", cached_count=0, total_count=0, state="idle")
        with self._lock:
            task = self._tasks.get(bid)
            if task is None:
                return self.get_progress(bid)
            task.pause_event.set()
            task.cancel_event.set()
            if task.progress.state == "caching":
                task.progress = replace(task.progress, state="paused")
            snap = task.progress
        self._save_store_state(self._store, snap)
        self._emit_progress(snap)
        return snap

    def resume(
        self,
        book_id: str,
        session: EbookStreamSession | Any | None = None,
        *,
        max_workers: int | None = None,
        progress_cb: Callable[[FullBookCacheProgress], Any] | None = None,
        retries: int | None = None,
        cache_cover: bool = True,
    ) -> FullBookCacheProgress:
        """Incrementally resume caching for ``book_id``, skipping all already-cached chapters."""
        bid = str(book_id or "").strip()
        if not bid:
            raise ValueError("book_id 不能为空")
        # Wait briefly if a previous pausing worker thread is winding down
        prev_thread: threading.Thread | None = None
        with self._lock:
            prev = self._tasks.get(bid)
            if prev is not None and prev.thread is not None and prev.thread.is_alive():
                if prev.pause_event.is_set() or prev.cancel_event.is_set():
                    prev_thread = prev.thread
        if prev_thread is not None and prev_thread is not threading.current_thread():
            prev_thread.join(timeout=1.0)
        target: Any = session if session is not None else bid
        return self.start(
            target,
            max_workers=max_workers,
            progress_cb=progress_cb,
            retries=retries,
            cache_cover=cache_cover,
        )

    def cancel(self, book_id: str) -> FullBookCacheProgress:
        """Cancel an active full-book cache job without discarding already-cached chapters."""
        bid = str(book_id or "").strip()
        if not bid:
            return FullBookCacheProgress(book_id="", cached_count=0, total_count=0, state="idle")
        with self._lock:
            task = self._tasks.get(bid)
            if task is None:
                return self.get_progress(bid)
            task.cancel_event.set()
            if task.progress.state == "caching":
                task.progress = replace(task.progress, state="cancelled")
            snap = task.progress
        self._save_store_state(self._store, snap)
        self._emit_progress(snap)
        return snap

    def cancel_all(self) -> None:
        with self._lock:
            book_ids = list(self._tasks.keys())
        for bid in book_ids:
            self.cancel(bid)

    def is_active(self, book_id: str) -> bool:
        bid = str(book_id or "").strip()
        with self._lock:
            task = self._tasks.get(bid)
            return bool(
                task is not None
                and task.thread is not None
                and task.thread.is_alive()
                and not task.pause_event.is_set()
                and not task.cancel_event.is_set()
            )

    def wait(self, book_id: str, timeout: float | None = None) -> FullBookCacheProgress:
        """Block until the background cache task for ``book_id`` completes or ``timeout`` elapses."""
        bid = str(book_id or "").strip()
        with self._lock:
            task = self._tasks.get(bid)
        if task is None:
            return self.get_progress(bid)
        task.done_event.wait(timeout=timeout)
        if task.thread is not None and task.thread is not threading.current_thread():
            task.thread.join(timeout=0.05 if timeout is not None else 1.0)
        with self._lock:
            return task.progress

    def get_progress(self, book_id: str) -> FullBookCacheProgress:
        """Return live in-memory progress or persisted SQLite cache progress after restart."""
        bid = str(book_id or "").strip()
        if not bid:
            return FullBookCacheProgress(book_id="", cached_count=0, total_count=0, state="idle")
        with self._lock:
            task = self._tasks.get(bid)
            if task is not None:
                return task.progress
        if self._store is not None and hasattr(self._store, "get_book_cache_state"):
            st = self._store.get_book_cache_state(bid)
            state_val = str(st.get("state") or "idle")
            if state_val == "caching":
                state_val = "paused"
            return FullBookCacheProgress(
                book_id=bid,
                cached_count=int(st.get("cached_count") or 0),
                total_count=int(st.get("total_count") or 0),
                failed_indices=tuple(int(i) for i in (st.get("failed_indices") or ())),
                state=state_val,
                last_error=str(st.get("last_error") or ""),
            )
        return FullBookCacheProgress(book_id=bid, cached_count=0, total_count=0, state="idle")

    def load_offline_document(self, book_id: str) -> BookDocument | None:
        """Load a cached book strictly from local SQLite / atomic disk cache with zero network calls."""
        bid = str(book_id or "").strip()
        if not bid or self._store is None:
            return None
        self._hydrate_disk_cache_to_store(
            self._store,
            bid,
            total_count=0,
            cache_root=self._chapter_cache_root,
        )
        return self._store.load_book_document(bid)

    def export_offline_book(
        self,
        book_id: str,
        out_path: Path | str,
        *,
        fmt: str | None = None,
        options: Any = None,
        cancel: Any = None,
    ) -> Path:
        """Export an offline-cached book to any supported format with zero network calls."""
        doc = self.load_offline_document(book_id)
        if doc is None or not doc.chapters:
            raise EbookStreamError("书籍尚未离线缓存，无法离线导出")
        from .ebook_ast import ExportOptions
        from .ebook_exporter import export_book

        eff_options = options
        if eff_options is None and fmt:
            eff_options = ExportOptions(fmt=str(fmt).strip().lower().lstrip("."))
        return export_book(doc, out_path, options=eff_options, cancel=cancel)

    def close(self, timeout: float = 2.0) -> None:
        """Cancel all running jobs and wait briefly for background threads to exit cleanly."""
        with self._lock:
            self._closed = True
            self._shutdown_event.set()
            tasks = list(self._tasks.values())
            for t in tasks:
                t.cancel_event.set()
            self._listeners.clear()

        deadline = time.monotonic() + max(0.0, float(timeout))
        current = threading.current_thread()
        for t in tasks:
            th = t.thread
            if th is not None and th is not current and th.is_alive():
                rem = max(0.0, deadline - time.monotonic())
                th.join(timeout=rem)


__all__ = [
    "COVER_MIN_BYTES",
    "DEFAULT_MEMORY_CACHE_CAPACITY",
    "DEFAULT_MEMORY_CACHE_MAX_BYTES",
    "DEFAULT_PREFETCH_WINDOW",
    "EbookStreamCancelled",
    "EbookStreamError",
    "EbookStreamSession",
    "FULL_CACHE_DEFAULT_RETRIES",
    "FULL_CACHE_MAX_WORKERS_PER_HOST",
    "FullBookCacheManager",
    "FullBookCacheProgress",
    "chapter_cache_dir",
    "chapter_cache_path",
    "cover_cache_dir",
    "cover_cache_filename",
    "detect_image_mime",
    "download_whole_file_book",
    "ebook_temp_cache_dir",
    "hidden_subprocess_kwargs",
    "is_placeholder_cover_url",
    "is_trial_or_truncated_text",
    "is_valid_chapter_body",
    "is_valid_cover_bytes",
    "normalize_chapter_title",
    "prefetch_upcoming_chapters",
    "read_chapter_disk_cache",
    "resolve_and_cache_cover",
    "validate_chapter_body",
    "validate_public_http_url",
    "write_chapter_disk_cache",
]
